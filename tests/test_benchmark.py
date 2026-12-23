import asyncio
import sqlite3
from collections import Counter
from contextlib import closing

import pytest

from benchmark import Send, can_start, read_socket, reconcile, summarize


@pytest.mark.parametrize(
    ("now", "busy", "end", "expected"),
    [
        (100, False, 102, True),
        (100.99, True, 102, False),
        (101, False, 102, False),
        (100.41, False, 100.41, False),
        (99.99, False, 102, False),
    ],
)
def test_slot_admission(now, busy, end, expected):
    assert can_start(100, now, end, busy) is expected


@pytest.mark.parametrize(
    ("ack", "receipt", "classification"),
    [
        (1.5, 1.9, "confirmed"),
        (1.9, 1.5, "confirmed"),
        (2.0, 2.1, "confirmed"),
        (2.2, 2.1, "late"),
        (2.0, 2.2, "late"),
    ],
)
def test_confirmation_boundaries(ack, receipt, classification):
    # Measurement has ended by 2.0. The observation cutoff is 2.1.
    send = Send(0, "c", 1, True, "ack", (42, ack), {1: [(42, receipt)]})
    record = summarize(2, 2, 1, {"payload": send}, 2.1)
    assert record[classification] == 1
    assert record["confirmed"] + record["late"] + record["unresolved"] == record["started"]
    assert record["p95_ms"] is None


def test_missing_connections_and_zero_denominators():
    result = summarize(6, 2, 15, {}, 5)
    assert result["connection_failures"] == 4
    assert result["scheduled"] == result["skipped"] == 15
    assert result["workload_attainment"] == result["workload_fulfillment"] == 0
    assert result["confirmation_rate"] is None
    assert result["median_ms"] is None and result["latency_n"] == 0
    empty = summarize(0, 0, 0, {}, 5)
    assert empty["connection_success"] is empty["workload_attainment"] is None


def test_duplicates_mismatched_id_timeouts_and_unintended_delivery():
    timed = Send(0, "a", 2, True, "timeout", receipts={1: [(1, 3)]})
    other = Send(2, "b", 2, True, "ack", (2, 4), {3: [(9, 3), (2, 3.5)], 0: [(2, 3)]})
    mismatch = Send(2, "b", 2, True, "ack", (3, 4), {3: [(4, 3)]})
    warm = Send(0, "a", 1, False, "ack", (6, 2), {1: [(6, 2)]})
    result = summarize(4, 4, 4, {"timed": timed, "other": other, "mismatch": mismatch, "warm": warm}, 5)
    assert result["started"] == 3 and result["skipped"] == 1
    assert result["http_timeout"] == 1 and result["http_ack"] == 2
    assert result["peer_receipts"] == 3 and result["confirmed"] == 1 and result["unresolved"] == 2
    assert result["duplicate_observations"] == 1 and result["unintended_recipients"] == 1


def test_database_reconciliation_recovers_timed_out_commit(tmp_path):
    file = tmp_path / "trial.sqlite3"
    with closing(sqlite3.connect(file)) as conn, conn:
        conn.execute("CREATE TABLE messages(id INTEGER, conversation TEXT, sender TEXT, text TEXT)")
        conn.execute("INSERT INTO messages VALUES(81, 'room', 'first', 'sent')")
    sends = {
        "sent": Send(0, "room", 4, True, "timeout", receipts={1: [(81, 6)]}),
        "absent": Send(0, "room", 4, True, "failure"),
    }
    assert reconcile(file, sends, {0: "first"}, 7) == {
        "persisted": 1,
        "timeout_persisted": 1,
        "persisted_without_ack_by_cutoff": 1,
    }


@pytest.mark.parametrize("invalid", [False, True])
def test_reader_disconnect_and_failure(invalid):
    class Socket:
        async def __aiter__(self):
            yield '{"type":"message","message":{"text":"record","id":5}}'
            if invalid:
                yield "invalid JSON"

    send = Send(0, "room", 0, True)
    disconnected, failures = set(), Counter()
    asyncio.run(read_socket(1, Socket(), {"record": send}, disconnected, failures, lambda: True))
    assert send.receipts[1][0][0] == 5
    assert disconnected == {1}
    assert failures["JSONDecodeError"] == int(invalid)

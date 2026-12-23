"""Bounded scheduled loopback delivery, with a fresh worker and database per trial."""

import argparse
import asyncio
import json
import os
import platform
import random
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
from collections import Counter
from contextlib import closing, suppress
from dataclasses import dataclass, field
from importlib.metadata import version
from pathlib import Path

import httpx2 as httpx
import psutil
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, WebSocketException

from app import Settings, create_app
from identity import CONTEXT_HEADER, SESSION, LocalIdentity

WARMUP = 3
DURATION = 12
GRACE = 2
CLEANUP = 6
HTTP_TIMEOUT = 5
CONNECT_TIMEOUT = 8
PAYLOAD = 96
COUNTS = (10, 50, 100, 250)
MODEL = "bounded scheduled, at most one in-flight request per pair"


@dataclass
class Send:
    sender: int
    channel: str
    started: float
    measured: bool
    http: str = "pending"
    ack: tuple[int, float] | None = None
    receipts: dict[int, list[tuple[int, float]]] = field(default_factory=dict)


def ratio(numerator, denominator):
    return round(numerator / denominator, 6) if denominator else None


def can_start(slot, now, phase_end, busy):
    return not busy and slot <= now < min(slot + 1, phase_end)


def summarize(requested, ready, scheduled, sends, cutoff):
    outcomes = Counter()
    delays = []
    duplicate = unintended = 0
    measured = [send for send in sends.values() if send.measured]
    for send in measured:
        peer = send.sender ^ 1
        arrivals = send.receipts.get(peer, [])
        duplicate += sum(len(seen) - 1 for seen in send.receipts.values())
        unintended += sum(
            len(seen) for index, seen in send.receipts.items() if index not in {send.sender, peer}
        )
        outcomes["http_" + send.http] += 1
        outcomes["peer_receipts"] += bool(arrivals)
        matched = next((arrival for ID, arrival in arrivals if send.ack and ID == send.ack[0]), None)
        if matched is not None and send.ack:
            if max(send.ack[1], matched) <= cutoff:
                outcomes["confirmed"] += 1
                delays.append(1000 * (matched - send.started))
            else:
                outcomes["late"] += 1
        else:
            outcomes["unresolved"] += 1
    started, confirmed = len(measured), outcomes["confirmed"]
    delays.sort()
    return {
        "requested_clients": requested,
        "ready_clients": ready,
        "connection_failures": requested - ready,
        "scheduled": scheduled,
        "started": started,
        "skipped": scheduled - started,
        **{
            name: outcomes[name]
            for name in (
                "http_ack",
                "http_failure",
                "http_timeout",
                "http_transport",
                "http_pending",
                "peer_receipts",
                "confirmed",
                "late",
                "unresolved",
            )
        },
        "duplicate_observations": duplicate,
        "unintended_recipients": unintended,
        "connection_success": ratio(ready, requested),
        "workload_attainment": ratio(started, scheduled),
        "confirmation_rate": ratio(confirmed, started),
        "workload_fulfillment": ratio(confirmed, scheduled),
        "throughput": ratio(confirmed, DURATION),
        "latency_n": len(delays),
        "median_ms": round(statistics.median(delays), 2) if delays else None,
        "p95_ms": round(delays[(95 * len(delays) + 99) // 100 - 1], 2) if len(delays) >= 20 else None,
    }


def reconcile(file, sends, user_ids, cutoff):
    with closing(sqlite3.connect(file)) as connection:
        rows = {}
        for ID, channel, sender, text in connection.execute(
            "SELECT id, conversation, sender, text FROM messages"
        ):
            rows.setdefault(text, []).append((ID, channel, sender))
    persisted = timeout_persisted = unanswered_persisted = 0
    for text, send in sends.items():
        entries = rows.pop(text, [])
        if entries:
            [(ID, channel, sender)] = entries
            assert (channel, sender) == (send.channel, user_ids[send.sender])
            if send.ack:
                assert send.ack[0] == ID
            for observations in send.receipts.values():
                assert all(message_id == ID for message_id, _ in observations)
            if send.measured:
                persisted += 1
                timeout_persisted += send.http == "timeout"
                unanswered_persisted += send.ack is None or send.ack[1] > cutoff
        else:
            assert not send.ack and not send.receipts
    assert not rows
    return {
        "persisted": persisted,
        "timeout_persisted": timeout_persisted,
        "persisted_without_ack_by_cutoff": unanswered_persisted,
    }


def serve(count, port, file):
    import uvicorn

    class Cohort(LocalIdentity):
        local_names = tuple(f"Benchmark {index}" for index in range(count))

    uvicorn.run(
        create_app(Settings(f"http://127.0.0.1:{port}", Path(file)), identity_provider=Cohort()),
        host="127.0.0.1",
        port=port,
        access_log=False,
        log_level="warning",
        proxy_headers=False,
        ws_max_size=4096,
        ws_max_queue=4,
    )


async def read_socket(index, socket, sends, disconnected, reader_errors, observing):
    try:
        async for raw in socket:
            event = json.loads(raw)
            if event["type"] == "message":
                message = event["message"]
                send = sends.get(message["text"])
                if send is None:
                    reader_errors["unknown_message"] += 1
                else:
                    send.receipts.setdefault(index, []).append((message["id"], time.perf_counter()))
    except ConnectionClosed as error:
        if observing():
            reader_errors["close:" + str(error.rcvd.code if error.rcvd else 1006)] += 1
    except (ValueError, TypeError, KeyError, OSError) as error:
        reader_errors[type(error).__name__] += 1
    finally:
        if observing():
            disconnected.add(index)


async def trial(count, origin, process, seed):
    lock = asyncio.Semaphore(12)
    sockets, readers, sends, ids = {}, {}, {}, {}
    connection_errors, transport_errors, disconnected, reader_errors = {}, Counter(), set(), Counter()
    timings, active = [], []
    finished = False
    worker = process

    async def setup(index):
        async with lock:
            client = clients[index]
            try:
                (await client.post("/auth/local", json={"name": f"Benchmark {index}"})).raise_for_status()
                response = await client.get("/api/me")
                response.raise_for_status()
                client.headers[CONTEXT_HEADER] = response.headers[CONTEXT_HEADER]
                ids[index] = response.json()["id"]
            except (httpx.HTTPError, KeyError, ValueError) as error:
                connection_errors[index] = "setup:" + type(error).__name__

    async def attach(index):
        started = time.perf_counter()
        try:
            client = clients[index]
            socket = await connect(
                origin.replace("http:", "ws:", 1) + "/live",
                origin=origin,
                open_timeout=CONNECT_TIMEOUT,
                close_timeout=2,
                proxy=None,
                additional_headers={"Cookie": f"{SESSION}={client.cookies[SESSION]}"},
            )
            sockets[index] = socket
            await socket.send(client.headers[CONTEXT_HEADER])
            if json.loads(await asyncio.wait_for(socket.recv(), CONNECT_TIMEOUT)) != {"type": "ready"}:
                raise ValueError("Expected ready")
        except (WebSocketException, OSError, TimeoutError, ValueError, KeyError) as error:
            connection_errors[index] = "socket:" + type(error).__name__
        else:
            timings.append(1000 * (time.perf_counter() - started))
            readers[index] = asyncio.create_task(
                read_socket(index, socket, sends, disconnected, reader_errors, lambda: not finished)
            )

    async def prepare(index):
        async with lock:
            try:
                reply = await clients[index].post("/api/conversations", json={"peer": ids[index + 1]})
                reply.raise_for_status()
                active.append((index, reply.json()["id"]))
            except (httpx.HTTPError, ValueError, KeyError) as error:
                transport_errors["pair:" + type(error).__name__] += 1

    async def post(index, channel, tick, measured, phase_end):
        began = time.perf_counter()
        if began >= phase_end:
            return
        sender = index + tick % 2
        text = f"{seed}:{index}:{tick}".ljust(PAYLOAD, ".")
        send = sends[text] = Send(sender, channel, began, measured)
        try:
            response = await clients[sender].post(
                f"/api/conversations/{channel}/messages", json={"text": text}
            )
            if response.is_success:
                send.ack = (response.json()["id"], time.perf_counter())
                send.http = "ack"
            else:
                send.http = "failure"
                transport_errors["HTTP " + str(response.status_code)] += 1
        except httpx.TimeoutException:
            send.http = "timeout"
        except (httpx.HTTPError, ValueError, KeyError) as error:
            send.http = "transport"
            transport_errors[type(error).__name__] += 1

    async def until(deadline):
        while (remaining := deadline - time.perf_counter()) > 0:
            await asyncio.sleep(max(remaining, 0.001))

    async def schedule(index, channel, offset):
        previous = None
        for tick in range(WARMUP + DURATION):
            target = warmup_start + tick + offset
            await until(target)
            measured = tick >= WARMUP
            phase_end = measurement_end if measured else measurement_start
            if can_start(
                target, time.perf_counter(), phase_end, previous is not None and not previous.done()
            ):
                previous = asyncio.create_task(
                    post(index, channel, tick, measured, min(phase_end, target + 1))
                )
        if previous:
            await previous

    async def profile():
        await until(measurement_start)
        began = time.perf_counter()
        cpu = sum(worker.cpu_times()[:2])
        peak = samples = 0
        while time.perf_counter() < measurement_end:
            peak = max(peak, worker.memory_info().rss)
            samples += 1
            await asyncio.sleep(0.1)
        elapsed = time.perf_counter() - began
        return {
            "worker_rss_mib": round(peak / 1024**2, 2) if samples else None,
            "worker_cpu_percent_one_core": round(100 * (sum(worker.cpu_times()[:2]) - cpu) / elapsed, 2)
            if samples
            else None,
            "resource_samples": samples,
        }

    clients = [
        httpx.AsyncClient(base_url=origin, headers={"Origin": origin}, timeout=HTTP_TIMEOUT, trust_env=False)
        for _ in range(count)
    ]
    try:
        for _ in range(80):
            try:
                if (await clients[0].get("/health")).is_success:
                    break
            except httpx.HTTPError:
                await asyncio.sleep(0.15)
        else:
            raise RuntimeError("Loopback worker did not become healthy.")
        children = [child for child in process.children(recursive=True) if "--server" in child.cmdline()]
        if children:
            worker = children[-1]
        await asyncio.gather(*(setup(index) for index in range(count)))
        await asyncio.gather(*(attach(index) for index in ids))
        await asyncio.gather(
            *(
                prepare(index)
                for index in range(0, count, 2)
                if index in readers
                and index + 1 in readers
                and not readers[index].done()
                and not readers[index + 1].done()
            )
        )
        rng = random.Random(seed)
        warmup_start = time.perf_counter() + 0.2
        measurement_start = warmup_start + WARMUP
        measurement_end = measurement_start + DURATION
        cutoff = measurement_end + GRACE
        cleanup_end = cutoff + CLEANUP
        sampler = asyncio.create_task(profile())
        await asyncio.gather(
            *(schedule(index, channel, rng.random() * 0.8) for index, channel in sorted(active))
        )
        # Keep observing sockets after the confirmation cutoff. No sends originate in this period.
        await until(cleanup_end)
        result = summarize(count, len(readers), count // 2 * DURATION, sends, cutoff)
        assert all(
            measurement_start <= send.started < measurement_end for send in sends.values() if send.measured
        )
        result.update(
            await sampler,
            seed=seed,
            usable_pairs=len(active),
            setup_to_ready_median_ms=round(statistics.median(timings), 2) if timings else None,
            disconnections=len(disconnected),
            reader_failures=dict(reader_errors),
            connection_errors=dict(Counter(connection_errors.values())),
            request_errors=dict(transport_errors),
        )
        return result, sends, ids, cutoff
    finally:
        finished = True
        await asyncio.gather(*(socket.close() for socket in sockets.values()), return_exceptions=True)
        await asyncio.gather(*readers.values(), return_exceptions=True)
        await asyncio.gather(*(client.aclose() for client in clients), return_exceptions=True)


def stop(process):
    with suppress(psutil.NoSuchProcess):
        children = psutil.Process(process.pid).children(recursive=True)
        for child in reversed(children):
            with suppress(psutil.NoSuchProcess):
                child.terminate()
        _, alive = psutil.wait_procs(children, timeout=5)
        for child in alive:
            with suppress(psutil.NoSuchProcess):
                child.kill()
        psutil.wait_procs(alive, timeout=5)
    process.terminate()
    process.wait(timeout=10)


def table(records):
    lines = [
        "| Clients | Ready | Scheduled | Started | Attainment | Confirmed | Confirmed / started | Median ms | p95 ms | Confirmed/s | Peak MiB | CPU % | Missing confirmation |",
        "| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for count in sorted({row["requested_clients"] for row in records}):
        group = [row for row in records if row["requested_clients"] == count]
        totals = {
            name: sum(row[name] for row in group)
            for name in ("ready_clients", "scheduled", "started", "confirmed")
        }

        def spread(name):
            values = [row[name] for row in group if row[name] is not None]
            return f"{min(values):.1f} to {max(values):.1f}" if values else "Unavailable"

        started, total, confirmed = totals["started"], totals["scheduled"], totals["confirmed"]
        attainment = f"{started / total:.1%}" if total else "Undefined"
        rate = f"{confirmed / started:.1%}" if started else "Undefined"
        lines.append(
            f"| {count} | {totals['ready_clients']}/{count * len(group)} | {total} | {started} | "
            f"{attainment} | {confirmed} | {rate} | {spread('median_ms')} | {spread('p95_ms')} | "
            f"{spread('throughput')} | {spread('worker_rss_mib')} | "
            f"{spread('worker_cpu_percent_one_core')} | {started - confirmed} |"
        )
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--trials", type=int, default=3)
    parser.add_argument("--counts", nargs="+", type=int, default=COUNTS, choices=COUNTS)
    parser.add_argument("--table", type=Path)
    parser.add_argument("--server", nargs=3, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.server:
        count, port, file = args.server
        serve(int(count), int(port), file)
        return
    if args.table:
        print(
            table([json.loads(line) for line in args.table.read_text(encoding="utf-8-sig").splitlines()[1:]])
        )
        return
    host = {
        "os": platform.platform(),
        "cpu": os.getenv("PROCESSOR_IDENTIFIER") or platform.processor(),
        "logical_cores": os.cpu_count(),
        "ram_mib": round(psutil.virtual_memory().total / 1024**2),
        "python": platform.python_version(),
        "sqlite": sqlite3.sqlite_version,
        "versions": {
            package: version(package)
            for package in ("fastapi", "sqlalchemy", "uvicorn", "websockets", "httpx2")
        },
        "model": MODEL,
        "payload_bytes": PAYLOAD,
        "warmup": WARMUP,
        "duration": DURATION,
        "grace": GRACE,
        "cleanup": CLEANUP,
        "http_timeout": HTTP_TIMEOUT,
        "connect_timeout": CONNECT_TIMEOUT,
    }
    print(json.dumps(host), flush=True)
    origin = f"http://127.0.0.1:{args.port}"
    for count in args.counts:
        for seed in range(1, args.trials + 1):
            with tempfile.TemporaryDirectory(prefix="interlink-bench-") as directory:
                file = Path(directory) / "trial.sqlite3"
                process = subprocess.Popen(
                    [sys.executable, __file__, "--server", str(count), str(args.port), str(file)]
                )
                try:
                    result, sends, ids, cutoff = asyncio.run(
                        trial(count, origin, psutil.Process(process.pid), seed)
                    )
                finally:
                    stop(process)
                result.update(reconcile(file, sends, ids, cutoff))
                print(json.dumps(result), flush=True)


if __name__ == "__main__":
    main()

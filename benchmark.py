"""Reproducible loopback WebSocket delivery trials in disposable SQLite databases."""

import argparse
import asyncio
import json
import os
import platform
import random
import statistics
import subprocess
import sys
import tempfile
import time
from contextlib import suppress
from importlib.metadata import version
from pathlib import Path

import httpx
import psutil
from websockets.asyncio.client import connect

from app import Settings, create_app
from identity import SESSION, LocalIdentity

WARMUP = 2
DURATION = 7
GRACE = 2
PAYLOAD = 96
COUNTS = (10, 50, 100, 250)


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
        ws_max_size=4096,
        ws_max_queue=4,
    )


async def trial(count, origin, process, seed):
    limit = asyncio.Semaphore(12)
    clients, sockets, readers = [], [], []
    sent, arrivals, errors = {}, {}, []
    timings = []
    duplicate_deliveries = 0
    worker = process

    async def setup(index, session):
        async with limit:
            reply = await session.post("/auth/local", json={"name": f"Benchmark {index}"})
            reply.raise_for_status()
            account = await session.get("/api/me")
            account.raise_for_status()
            return account.json()["id"]

    async def receive(index, socket):
        nonlocal duplicate_deliveries
        async for raw in socket:
            event = json.loads(raw)
            if event["type"] == "message":
                message = event["message"]
                seen = arrivals.setdefault(message["text"], {})
                if index in seen:
                    duplicate_deliveries += 1
                else:
                    seen[index] = (message["id"], time.perf_counter())

    async def attach(index, session):
        started = time.perf_counter()
        try:
            socket = await connect(
                origin.replace("http:", "ws:", 1) + "/live",
                origin=origin,
                open_timeout=8,
                additional_headers={"Cookie": f"{SESSION}={session.cookies[SESSION]}"},
            )
            sockets.append(socket)
            assert json.loads(await asyncio.wait_for(socket.recv(), 8)) == {"type": "ready"}
        except Exception as error:
            errors.append(("connect", type(error).__name__))
            return False
        timings.append(time.perf_counter() - started)
        readers.append(asyncio.create_task(receive(index, socket)))
        return True

    async def channel(index, ids):
        async with limit:
            response = await clients[index].post("/api/conversations", json={"peer": ids[index + 1]})
            response.raise_for_status()
            return response.json()["id"]

    async def produce(index, channel_id, start, offset):
        for tick in range(WARMUP + DURATION):
            await asyncio.sleep(max(0, start + tick + offset - time.perf_counter()))
            sender = index + tick % 2
            key = f"{seed}:{index}:{tick}".ljust(PAYLOAD, ".")
            record = [sender ^ 1, time.perf_counter(), None, tick >= WARMUP, None]
            sent[key] = record
            try:
                result = await clients[sender].post(
                    f"/api/conversations/{channel_id}/messages", json={"text": key}
                )
                result.raise_for_status()
                record[2] = result.json()["id"]
                record[4] = time.perf_counter()
            except (httpx.HTTPError, ValueError, KeyError) as error:
                errors.append(("send" if tick >= WARMUP else "warmup", type(error).__name__))

    def cpu_seconds():
        clock = worker.cpu_times()
        return clock.user + clock.system

    async def profile(start):
        await asyncio.sleep(max(0, start + WARMUP - time.perf_counter()))
        current = time.perf_counter()
        cpu = cpu_seconds()
        peak = 0
        while time.perf_counter() < start + WARMUP + DURATION:
            peak = max(peak, worker.memory_info().rss)
            await asyncio.sleep(0.1)
        return round(peak / 1024**2, 2), round(
            100 * (cpu_seconds() - cpu) / (time.perf_counter() - current), 2
        )

    try:
        clients = [
            httpx.AsyncClient(base_url=origin, headers={"Origin": origin}, timeout=5, trust_env=False)
            for _ in range(count)
        ]
        for _ in range(80):
            try:
                if (await clients[0].get("/health")).status_code == 200:
                    break
            except httpx.HTTPError:
                await asyncio.sleep(0.15)
        children = [child for child in process.children(recursive=True) if "--server" in child.cmdline()]
        if children:
            worker = children[-1]
        ids = await asyncio.gather(*(setup(index, client) for index, client in enumerate(clients)))
        ready = await asyncio.gather(*(attach(index, client) for index, client in enumerate(clients)))
        index_set = [index for index in range(0, count, 2) if ready[index] and ready[index + 1]]
        channels = await asyncio.gather(*(channel(index, ids) for index in index_set))
        rng = random.Random(seed)
        start = time.perf_counter() + 0.2
        sampler = asyncio.create_task(profile(start))
        await asyncio.gather(
            *(
                produce(index, key, start, rng.random() * 0.8)
                for index, key in zip(index_set, channels, strict=True)
            )
        )
        await asyncio.sleep(max(0, start + WARMUP + DURATION + GRACE - time.perf_counter()))
        rss, cpu = await sampler
        timings.sort()
        observed = []
        unexpected = 0
        cutoff = start + WARMUP + DURATION + GRACE
        for key, (recipient, began, identifier, measured, acknowledged) in sent.items():
            if not measured:
                continue
            sightings = arrivals.get(key, {})
            unexpected += len(sightings.keys() - {recipient, recipient ^ 1})
            arrival = sightings.get(recipient)
            if (
                identifier is not None
                and arrival
                and identifier == arrival[0]
                and max(arrival[1], acknowledged) <= cutoff
            ):
                observed.append(1000 * (arrival[1] - began))
        attempts = sum(record[3] for record in sent.values())
        return {
            "clients": count,
            "trial": seed,
            "connected": sum(ready),
            "connect_median_ms": round(1000 * statistics.median(timings), 2) if timings else None,
            "delivered": len(observed),
            "attempts": attempts,
            "failed": attempts - len(observed),
            "median_ms": round(statistics.median(observed), 2) if observed else None,
            "p95_ms": round(sorted(observed)[(95 * len(observed) + 99) // 100 - 1], 2) if observed else None,
            "deliveries_per_second": round(len(observed) / DURATION, 2),
            "unintended_recipients": unexpected,
            "duplicate_deliveries": duplicate_deliveries,
            "worker_child_of_launcher": worker.pid != process.pid,
            "server_rss_mib": rss,
            "server_cpu_percent_one_core": cpu,
            "errors": errors,
        }
    finally:
        for task in readers:
            task.cancel()
        await asyncio.gather(*readers, return_exceptions=True)
        await asyncio.gather(*(socket.close() for socket in sockets), return_exceptions=True)
        await asyncio.gather(*(client.aclose() for client in clients), return_exceptions=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--trials", type=int, default=3)
    parser.add_argument("--counts", nargs="+", type=int, default=COUNTS, choices=COUNTS)
    parser.add_argument("--server", nargs=3, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.server:
        count, port, file = args.server
        serve(int(count), int(port), file)
        return
    print(
        json.dumps(
            {
                "host": platform.platform(),
                "cpu": os.getenv("PROCESSOR_IDENTIFIER") or platform.processor(),
                "logical_cores": os.cpu_count(),
                "ram_mib": round(psutil.virtual_memory().total / 1024**2),
                "python": platform.python_version(),
                "versions": {
                    name: version(name) for name in ("fastapi", "sqlalchemy", "uvicorn", "websockets")
                },
                "sqlite": __import__("sqlite3").sqlite_version,
                "warmup": WARMUP,
                "duration": DURATION,
                "delivery_grace": GRACE,
                "message_bytes": PAYLOAD,
            }
        ),
        flush=True,
    )
    origin = f"http://127.0.0.1:{args.port}"
    for count in args.counts:
        for trial_no in range(1, args.trials + 1):
            with tempfile.TemporaryDirectory(prefix="interlink-bench-") as directory:
                process = subprocess.Popen(
                    [
                        sys.executable,
                        __file__,
                        "--server",
                        str(count),
                        str(args.port),
                        str(Path(directory) / "trial.sqlite3"),
                    ]
                )
                try:
                    print(
                        json.dumps(asyncio.run(trial(count, origin, psutil.Process(process.pid), trial_no))),
                        flush=True,
                    )
                finally:
                    owner = psutil.Process(process.pid)
                    children = owner.children(recursive=True)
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


if __name__ == "__main__":
    main()

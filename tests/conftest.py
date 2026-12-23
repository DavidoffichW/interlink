import os
import socket
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path

import httpx2 as httpx
import psutil
import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def live_server(tmp_path):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    origin = f"http://127.0.0.1:{port}"
    environment = os.environ | {
        "INTERLINK_ORIGIN": origin,
        "INTERLINK_IDENTITY": "local",
        "INTERLINK_CALENDAR": "ics",
        "INTERLINK_DATABASE": str(tmp_path / "browser.sqlite3"),
    }
    with (tmp_path / "server.log").open("w+", encoding="utf-8") as log:
        proc = subprocess.Popen(
            [sys.executable, str(ROOT / "app.py")], env=environment, stdout=log, stderr=log
        )
        try:
            for _ in range(100):
                try:
                    if httpx.get(origin + "/health", timeout=1, trust_env=False).status_code == 200:
                        break
                except httpx.TransportError:
                    time.sleep(0.1)
            else:
                log.seek(0)
                pytest.fail(log.read())
            yield origin
        finally:
            children = psutil.Process(proc.pid).children(recursive=True)
            for child in reversed(children):
                with suppress(psutil.NoSuchProcess):
                    child.terminate()
            psutil.wait_procs(children, timeout=5)
            proc.terminate()
            proc.wait(timeout=10)

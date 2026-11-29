# What a pod does when Kubernetes stops it (demo #279): a real uvicorn process,
# a real signal. The gitops repo adds a preStop sleep in front of this, because
# uvicorn closes its listening socket as soon as the signal arrives.
import http.client
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

from tests.shutdown_app import SLOW_CODE

BACKEND_DIR = Path(__file__).resolve().parents[1]
SETTING = "UVICORN_TIMEOUT_GRACEFUL_SHUTDOWN"
WINDOWS = sys.platform == "win32"
# Kubernetes sends SIGTERM. Windows has no equivalent that can be sent to a
# child; uvicorn treats CTRL_BREAK there the same way, so the tests run locally.
STOP_SIGNAL = signal.CTRL_BREAK_EVENT if WINDOWS else signal.SIGTERM


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_for(condition, timeout: float = 15.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if condition():
            return True
        time.sleep(0.05)
    return False


def healthy(port: int) -> bool:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
    try:
        conn.request("GET", "/healthz")
        return conn.getresponse().status == 200
    except OSError:
        return False
    finally:
        conn.close()


@contextmanager
def server(graceful_seconds: int):
    port = free_port()
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "tests.shutdown_app:app", "--port", str(port)],
        cwd=BACKEND_DIR,
        # Set through the environment, as the image does, to prove uvicorn reads it.
        env={**os.environ, "PYTHONPATH": str(BACKEND_DIR), SETTING: str(graceful_seconds)},
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if WINDOWS else 0,
    )
    lines: list[str] = []
    reader = threading.Thread(target=lambda: lines.extend(iter(proc.stdout.readline, "")))
    reader.daemon = True
    reader.start()
    try:
        assert wait_for(lambda: healthy(port)), "".join(lines)
        yield proc, port, lines
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=10)
        reader.join(timeout=5)


def logged(lines: list[str], text: str) -> bool:
    return any(text in line for line in lines)


def test_a_request_in_flight_is_answered_and_new_connections_are_refused():
    with server(graceful_seconds=10) as (proc, port, lines):
        answer: list[int] = []

        def request() -> None:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            conn.request("GET", f"/{SLOW_CODE}")
            answer.append(conn.getresponse().status)
            conn.close()

        client = threading.Thread(target=request, daemon=True)
        client.start()
        assert wait_for(lambda: logged(lines, "lookup started")), "".join(lines)

        proc.send_signal(STOP_SIGNAL)
        assert wait_for(lambda: logged(lines, "Shutting down")), "".join(lines)
        # Why the preStop sleep exists: a request routed here from now on fails.
        assert wait_for(lambda: not healthy(port), timeout=1.0)

        client.join(timeout=10)
        assert answer == [302], "".join(lines)
        proc.wait(timeout=10)
        assert wait_for(lambda: logged(lines, "Application shutdown complete")), "".join(lines)


def test_a_client_that_never_finishes_cannot_hold_the_process_open():
    with server(graceful_seconds=1) as (proc, port, lines):
        with socket.create_connection(("127.0.0.1", port), timeout=5) as stalled:
            # Headers promise 100 bytes of body; only one ever arrives.
            stalled.sendall(
                b"POST /api/links HTTP/1.1\r\nHost: test\r\n"
                b"Content-Type: application/json\r\nContent-Length: 100\r\n\r\n{"
            )
            time.sleep(0.5)
            proc.send_signal(STOP_SIGNAL)
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                pytest.fail("still running 8 s after the signal:\n" + "".join(lines))


def test_the_image_sets_a_timeout_that_fits_the_pod_grace_period():
    # The Deployment (gitops repo) allows 30 s in total: 5 s of preStop sleep,
    # then this timeout, then the app's own cleanup (pool and refresher threads).
    dockerfile = (BACKEND_DIR / "Dockerfile").read_text(encoding="utf-8")
    values = re.findall(rf"\b{SETTING}=(\d+)", dockerfile)
    assert len(values) == 1, f"the Dockerfile must set {SETTING} once"
    assert 0 < int(values[0]) <= 20

"""The PRD's two uvicorn probes (F32), replayed against a real server.

uvicorn advertises HTTP ASGI spec 2.3: it never cancels the application when the
client disconnects, ``send()`` on a closed connection silently returns, and the
only signal is ``receive()`` answering ``http.disconnect``. These tests guard
that real-server contract: a plain handler stops only under
``on_disconnect="cancel"``, an SSE producer always stops, and both run their
``finally`` blocks.
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from typing import Callable, Iterator

import pytest

pytest.importorskip("uvicorn")
httpx = pytest.importorskip("httpx")

pytestmark = pytest.mark.slow

REPO_ROOT = Path(__file__).resolve().parents[2]

APP_SOURCE = textwrap.dedent(
    """
    import asyncio
    import os

    from lauren import EventStream, LaurenFactory, controller, get, module

    LOG = os.environ["F32_LOG"]


    def log(line: str) -> None:
        with open(LOG, "a", encoding="utf-8") as handle:
            handle.write(line + "\\n")


    async def work(label: str) -> dict:
        log(f"{label}: started")
        try:
            for tick in range(30):
                log(f"{label}: tick {tick}")
                await asyncio.sleep(0.1)
        except asyncio.CancelledError:
            log(f"{label}: CANCELLED")
            raise
        finally:
            log(f"{label}: finally")
        log(f"{label}: finished")
        return {"ok": True}


    @controller("/d")
    class Disc:
        @get("/continue")
        async def keep_going(self) -> dict:
            return await work("continue")

        @get("/cancel", on_disconnect="cancel")
        async def cancelled(self) -> dict:
            return await work("cancel")

        @get("/sse")
        async def sse(self) -> EventStream:
            async def produce():
                try:
                    for index in range(40):
                        log(f"sse: produced {index}")
                        yield {"data": index}
                        await asyncio.sleep(0.1)
                    log("sse: producer finished normally")
                except asyncio.CancelledError:
                    log("sse: CANCELLED")
                    raise
                finally:
                    log("sse: producer finally")

            return EventStream(produce(), keep_alive=None)


    @module(controllers=[Disc])
    class AppModule:
        pass


    app = LaurenFactory.create(AppModule)
    """
)


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class Server:
    def __init__(self, port: int, log: Path) -> None:
        self.port = port
        self.log = log

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def lines(self, label: str) -> list[str]:
        if not self.log.exists():
            return []
        return [
            line.split(": ", 1)[1]
            for line in self.log.read_text(encoding="utf-8").splitlines()
            if line.startswith(f"{label}: ")
        ]

    def wait_for(
        self, label: str, predicate: Callable[[list[str]], bool], timeout: float = 20.0
    ) -> list[str]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            lines = self.lines(label)
            if predicate(lines):
                return lines
            time.sleep(0.05)
        raise AssertionError(f"timed out waiting on {label!r}; log so far: {self.lines(label)}")


@pytest.fixture(scope="module")
def server(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Server]:
    directory = tmp_path_factory.mktemp("f32-uvicorn")
    (directory / "app_disc.py").write_text(APP_SOURCE, encoding="utf-8")
    log = directory / "events.log"
    port = free_port()
    environment = {**os.environ, "F32_LOG": str(log), "PYTHONPATH": str(REPO_ROOT)}
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "app_disc:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--log-level",
            "warning",
            "--app-dir",
            str(directory),
        ],
        cwd=directory,
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    try:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if process.poll() is not None:
                output = process.stdout.read().decode("utf-8", "replace") if process.stdout else ""
                raise RuntimeError(f"uvicorn exited early:\n{output}")
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    break
            except OSError:
                time.sleep(0.1)
        else:
            raise RuntimeError("uvicorn did not start")
        yield Server(port, log)
    finally:
        process.terminate()
        try:
            process.wait(timeout=15)
        except subprocess.TimeoutExpired:  # pragma: no cover - a stuck server must not hang the suite
            process.kill()
            process.wait()


def abandon_request(server: Server, path: str) -> None:
    """Send a request and give up on it after half a second, as in the PRD's probe."""
    with pytest.raises(httpx.ReadTimeout):
        httpx.get(f"{server.url}{path}", timeout=0.5)


def test_plain_handler_stops_when_the_client_leaves_under_the_cancel_policy(server: Server) -> None:
    abandon_request(server, "/d/cancel")
    lines = server.wait_for("cancel", lambda seen: "finally" in seen)
    assert "CANCELLED" in lines
    assert "finished" not in lines
    assert sum(line.startswith("tick") for line in lines) < 15  # long before its 30 ticks


def test_plain_handler_keeps_running_by_default(server: Server) -> None:
    abandon_request(server, "/d/continue")
    lines = server.wait_for("continue", lambda seen: "finished" in seen)
    assert "CANCELLED" not in lines
    assert sum(line.startswith("tick") for line in lines) == 30  # the 1.x behaviour, unchanged


def test_sse_producer_is_cancelled_when_the_client_closes_the_connection(server: Server) -> None:
    with socket.create_connection(("127.0.0.1", server.port), timeout=10) as sock:
        sock.sendall(b"GET /d/sse HTTP/1.1\r\nHost: probe\r\nAccept: text/event-stream\r\n\r\n")
        received = b""
        while received.count(b"data:") < 3:
            chunk = sock.recv(4096)
            assert chunk, "the server closed the stream early"
            received += chunk
    # the client closed the connection after three events

    lines = server.wait_for("sse", lambda seen: "producer finally" in seen)
    assert "CANCELLED" in lines
    assert "producer finished normally" not in lines
    produced = sum(line.startswith("produced") for line in lines)
    assert 3 <= produced < 20  # nowhere near its 40 events

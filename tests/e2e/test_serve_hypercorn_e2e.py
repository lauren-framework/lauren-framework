"""``serve_hypercorn`` stops a real hypercorn with an open WebSocket and endless streams."""

from __future__ import annotations

import asyncio
import http.client
import os
import signal
import subprocess
import sys
import textwrap
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from .test_ws_shutdown_uvicorn_e2e import free_port, wait_until_listening

pytest.importorskip("hypercorn")
websockets = pytest.importorskip("websockets")

pytestmark = [
    pytest.mark.slow,
    pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals"),
]

REPO_ROOT = Path(__file__).resolve().parents[2]

RUNNER_SOURCE = textwrap.dedent(
    """
    import asyncio
    import sys

    from hypercorn.config import Config

    from lauren import (
        EventStream, LaurenFactory, WebSocket, WsShutdown, controller, get, module, on_disconnect,
        on_message, pre_destruct, ws_controller
    )
    from lauren.servers import serve_hypercorn


    def log(line):
        print("log:", line, flush=True)


    @ws_controller("/room")
    class Room:
        @on_message("hang")
        async def hang(self, ws: WebSocket):
            await ws.send_json({"event": "hanging"})
            await asyncio.sleep(3600)

        @on_disconnect
        async def goodbye(self, ws: WebSocket):
            log("on_disconnect")


    async def feed(name):
        try:
            yield "hello"
            await asyncio.sleep(3600)
        finally:
            log(f"{name} closed")


    @controller("/")
    class Streams:
        @get("/feed", on_shutdown="end")
        async def feed(self) -> EventStream:
            return EventStream(feed("feed"))

        @get("/undecided")
        async def undecided(self) -> EventStream:
            return EventStream(feed("undecided"))

        @get("/ping")
        async def ping(self) -> str:
            return "pong"

        @pre_destruct
        async def stop(self):
            await asyncio.sleep(0.05)
            log("stopped")


    @module(controllers=[Room, Streams])
    class AppModule:
        pass


    app = LaurenFactory.create(AppModule, ws_shutdown=WsShutdown(code=1012, reason="deploy", grace=60))
    config = Config()
    config.bind = [f"127.0.0.1:{sys.argv[1]}"]
    config.graceful_timeout = float(sys.argv[2])
    config.max_requests = int(sys.argv[3]) or None
    asyncio.run(serve_hypercorn(app, config))
    log("returned")
    """
)


class Server:
    def __init__(self, process: subprocess.Popen[bytes], port: int, output: Path) -> None:
        self.process, self.port, self.output = process, port, output

    def open_stream(self, path: str) -> http.client.HTTPResponse:
        client = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        client.request("GET", path)
        response = client.getresponse()
        assert response.readline() == b"data: hello\n"
        return response

    def log(self) -> list[str]:
        """What the app wrote, once it has exited without an error."""
        self.process.wait(timeout=40)
        text = self.output.read_text()
        assert self.process.returncode == 0, text
        assert "Traceback" not in text
        return [line[5:] for line in text.splitlines() if line.startswith("log: ")]


@contextmanager
def running(tmp_path: Path, *, graceful_timeout: float = 60, max_requests: int = 0) -> Iterator[Server]:
    runner, output, port = tmp_path / "runner.py", tmp_path / "output", free_port()
    runner.write_text(RUNNER_SOURCE, encoding="utf-8")
    command = [sys.executable, str(runner), str(port), str(graceful_timeout), str(max_requests)]
    with output.open("wb") as out:
        env = {**os.environ, "PYTHONPATH": str(REPO_ROOT)}
        process = subprocess.Popen(command, env=env, stdout=out, stderr=out)
        try:
            wait_until_listening(process, port, output)
            yield Server(process, port, output)
        finally:
            if process.poll() is None:
                process.kill()
            process.wait()


async def test_a_signal_ends_websockets_and_endless_streams(tmp_path: Path) -> None:
    with running(tmp_path) as server:
        stream = await asyncio.to_thread(server.open_stream, "/feed")
        async with websockets.connect(f"ws://127.0.0.1:{server.port}/room") as ws:
            server.process.send_signal(signal.SIGTERM)
            await asyncio.wait_for(ws.wait_closed(), 30)
        assert (ws.close_code, ws.close_reason) == (1012, "deploy")
        assert await asyncio.to_thread(stream.read) == b"\n"  # raises when the stream was cut
        log = server.log()

    assert sorted(log[:2]) == ["feed closed", "on_disconnect"]
    assert log[2:] == ["stopped", "returned"]


def test_graceful_timeout_bounds_an_undecided_stream(tmp_path: Path) -> None:
    """hypercorn 0.18 alone waits for it forever, from Python 3.12.1 on."""
    with running(tmp_path, graceful_timeout=0.5) as server:
        stream = server.open_stream("/undecided")
        server.process.send_signal(signal.SIGTERM)
        log = server.log()
        with pytest.raises((http.client.IncompleteRead, ConnectionError)):
            stream.read()  # the client can tell that it was cut off

    assert log == ["undecided closed", "stopped", "returned"]


async def test_a_second_signal_skips_the_waiting(tmp_path: Path) -> None:
    with running(tmp_path) as server:
        stream = await asyncio.to_thread(server.open_stream, "/undecided")
        async with websockets.connect(f"ws://127.0.0.1:{server.port}/room") as ws:
            await ws.send('{"event": "hang", "data": null}')
            await ws.recv()  # its handler holds up the shutdown for the grace of 60 seconds
            server.process.send_signal(signal.SIGTERM)
            await asyncio.sleep(1)
            assert server.process.poll() is None
            started = time.monotonic()
            server.process.send_signal(signal.SIGINT)
            log = await asyncio.to_thread(server.log)
            assert time.monotonic() - started < 25
        stream.close()

    assert sorted(log[:2]) == ["on_disconnect", "undecided closed"]
    assert log[2:] == ["stopped", "returned"]


def test_max_requests_ends_the_connections_too(tmp_path: Path) -> None:
    with running(tmp_path, max_requests=1) as server:
        stream = server.open_stream("/feed")
        for _ in range(3):
            client = http.client.HTTPConnection("127.0.0.1", server.port, timeout=30)
            try:
                client.request("GET", "/ping")
                client.getresponse().read()
            except (ConnectionError, http.client.HTTPException):
                break  # it has stopped already
        assert stream.read() == b"\n"
        assert server.log() == ["feed closed", "stopped", "returned"]

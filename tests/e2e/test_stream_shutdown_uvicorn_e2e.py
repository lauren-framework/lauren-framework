"""How HTTP clients see a real uvicorn stop while they read a stream.

uvicorn waits for every response before it sends ``lifespan.shutdown``, without a limit unless
``--timeout-graceful-shutdown`` is set. An endless event stream therefore keeps it running until
the app ends the stream, which ``install_signal_handlers(app, hand_over=True)`` does for one with
``on_shutdown="end"`` (or ``event_streams="end"``).
"""

from __future__ import annotations

import http.client
import signal
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from .test_ws_shutdown_uvicorn_e2e import uvicorn_running

pytestmark = [
    pytest.mark.slow,
    pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals"),
]

APP_SOURCE = textwrap.dedent(
    """
    import asyncio
    import os

    from lauren import EventStream, LaurenFactory, RequestContext, Response, StreamShutdown
    from lauren import controller, get, module
    from lauren.signals import ShutdownBegin, StartupComplete, install_signal_handlers


    def log(line):
        with open(os.environ["WS_LOG"], "a", encoding="utf-8") as handle:
            handle.write(line + "\\n")


    @controller("/")
    class Streams:
        @get("/events")
        async def events(self) -> EventStream:
            async def feed():
                try:
                    yield "hello"
                    await asyncio.sleep(3600)
                finally:
                    await asyncio.sleep(0.01)
                    log("cleaned up")

            return EventStream(feed())

        @get("/download")
        async def download(self) -> Response:
            async def parts():
                for _ in range(10):
                    yield b"part\\n"
                    await asyncio.sleep(0.1)

            return Response.stream(parts())


        @get("/answer", on_shutdown="finish")
        async def answer(self, ctx: RequestContext) -> EventStream:
            async def words():
                yield "hello"
                await ctx.wait_stopping()
                yield "resume later"

            return EventStream(words())


    @module(controllers=[Streams])
    class AppModule:
        pass


    app = LaurenFactory.create(AppModule, stream_shutdown=StreamShutdown(event_streams="end", spread=0.3))
    app.signals.on(ShutdownBegin)(lambda event: log("lifespan.shutdown"))


    @app.signals.on(StartupComplete)
    async def handle_signals(event):
        if os.environ["HANDLERS"] == "hand_over":
            install_signal_handlers(app, hand_over=True)
    """
)


def open_stream(port: int, path: str) -> tuple[http.client.HTTPConnection, http.client.HTTPResponse]:
    client = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
    client.request("GET", path)
    response = client.getresponse()
    response.readline()  # the producer is running
    return client, response


def test_event_streams_end_and_downloads_finish(tmp_path: Path) -> None:
    with uvicorn_running(tmp_path, "hand_over", APP_SOURCE) as (process, port):
        streams = [open_stream(port, path) for path in ("/events", "/events", "/download")]
        process.send_signal(signal.SIGTERM)
        # ``read()`` raises ``IncompleteRead`` when a response ends without its final chunk.
        rest = [response.read() for _, response in streams]
        for client, _ in streams:
            client.close()
        process.wait(timeout=30)

    assert rest == [b"\n", b"\n", b"part\n" * 9]
    output = (tmp_path / "output").read_text()
    assert (tmp_path / "log").read_text().splitlines() == ["cleaned up"] * 2 + ["lifespan.shutdown"], output


def test_a_stream_that_ends_itself_sends_its_last_event(tmp_path: Path) -> None:
    with uvicorn_running(tmp_path, "hand_over", APP_SOURCE) as (process, port):
        client, response = open_stream(port, "/answer")
        process.send_signal(signal.SIGTERM)
        assert response.read() == b"\ndata: resume later\n\n"
        client.close()
        process.wait(timeout=30)


def test_without_the_trigger_an_event_stream_keeps_uvicorn_running(tmp_path: Path) -> None:
    with uvicorn_running(tmp_path, "none", APP_SOURCE) as (process, port):
        client, _ = open_stream(port, "/events")
        process.send_signal(signal.SIGTERM)
        with pytest.raises(subprocess.TimeoutExpired):
            process.wait(timeout=1.5)
        client.close()  # the client leaves: now uvicorn stops
        process.wait(timeout=30)

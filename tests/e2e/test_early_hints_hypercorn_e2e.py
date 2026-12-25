"""``103 Early Hints`` on the wire: Hypercorn sends them over HTTP/2 and never over HTTP/1.1."""

from __future__ import annotations

import asyncio
import contextlib
import socket
from collections.abc import AsyncIterator
from typing import Any

import pytest

from lauren import LaurenFactory, Link, Request, controller, early_hints, get, module

pytest.importorskip("hypercorn")
h2_connection = pytest.importorskip("h2.connection")
h2_events = pytest.importorskip("h2.events")

from hypercorn.asyncio import serve  # noqa: E402
from hypercorn.config import Config  # noqa: E402

CSS = "</app.css>; rel=preload; as=style"
JS = "</app.js>; rel=preload; as=script; fetchpriority=high"


@controller("/")
class PageController:
    @get("/")
    @early_hints(Link.preload("/app.css", as_="style"))
    async def index(self, request: Request) -> dict:
        await request.send_early_hints(Link.preload("/app.js", as_="script", fetchpriority="high"))
        return {"ok": True}


@module(controllers=[PageController])
class AppModule: ...


@contextlib.asynccontextmanager
async def running() -> AsyncIterator[int]:
    listener = socket.create_server(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    config = Config()
    config.bind = [f"fd://{listener.detach()}"]  # Hypercorn closes it
    config.accesslog = config.errorlog = None
    stop = asyncio.Event()
    server = asyncio.create_task(
        serve(LaurenFactory.create(AppModule), config, shutdown_trigger=stop.wait)  # type: ignore[arg-type]
    )
    try:
        yield port
    finally:
        stop.set()
        await asyncio.wait_for(server, 10)


async def h2_get(port: int, method: str) -> list[tuple[str, dict[bytes, bytes]]]:
    """One HTTP/2 request (prior knowledge); the header blocks that came back, in order."""
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        client = h2_connection.H2Connection()
        client.initiate_connection()
        headers = [(":method", method), (":path", "/"), (":scheme", "http"), (":authority", "localhost")]
        client.send_headers(1, headers, end_stream=True)
        writer.write(client.data_to_send())
        blocks: list[tuple[str, Any]] = []
        while data := await reader.read(65536):
            for event in client.receive_data(data):
                if isinstance(event, h2_events.InformationalResponseReceived):
                    blocks.append(("hint", dict(event.headers)))
                elif isinstance(event, h2_events.ResponseReceived):
                    blocks.append(("final", dict(event.headers)))
                elif isinstance(event, h2_events.StreamEnded):
                    return blocks
            writer.write(client.data_to_send())
        return blocks
    finally:
        writer.close()


@pytest.mark.parametrize("method", ["GET", "HEAD"])
async def test_http2_gets_the_hints_before_the_response(method: str) -> None:
    async with running() as port:
        blocks = await asyncio.wait_for(h2_get(port, method), 10)
    assert [kind for kind, _ in blocks] == ["hint", "hint", "final"]
    assert blocks[0][1][b":status"] == b"103"
    assert blocks[0][1][b"link"] == CSS.encode()
    assert blocks[1][1][b"link"] == JS.encode()
    assert blocks[2][1][b":status"] == b"200"


async def test_http1_gets_only_the_response() -> None:
    async with running() as port:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(b"GET / HTTP/1.1\r\nhost: localhost\r\nconnection: close\r\n\r\n")
        raw = await asyncio.wait_for(reader.read(), 10)
        writer.close()
    assert raw.startswith(b"HTTP/1.1 200")
    assert b"rel=preload" not in raw

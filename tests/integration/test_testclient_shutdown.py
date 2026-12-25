"""``client.shutdown()``: what clients with an open WebSocket or stream see when the app stops."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from typing import Any

import pytest

from lauren import (
    EventStream,
    Lauren,
    LaurenFactory,
    Response,
    WebSocket,
    WsShutdown,
    controller,
    get,
    module,
    on_connect,
    on_disconnect,
    on_message,
    ws_controller,
)
from lauren.testing import AsyncTestClient, TestClient, WsTestClient

log: list[Any] = []


@pytest.fixture(autouse=True)
def _clear_log() -> None:
    log.clear()


@ws_controller("/room")
class Room:
    @on_connect
    async def hello(self, ws: WebSocket) -> None:
        await ws.accept()
        await ws.send_json({"event": "welcome", "data": None})

    @on_message("hang")
    async def hang(self) -> None:
        await asyncio.sleep(3600)

    @on_disconnect
    async def bye(self, ws: WebSocket) -> None:
        log.append(("left", ws.close_code))


async def feed() -> AsyncIterator[str]:
    try:
        yield "hello"
        await asyncio.sleep(3600)
    finally:
        log.append("feed closed")


@controller("/")
class Streams:
    @get("/feed", on_shutdown="end")
    async def feed(self) -> EventStream:
        return EventStream(feed())

    @get("/forgotten")
    async def forgotten(self) -> EventStream:
        return EventStream(feed())

    @get("/download")
    async def download(self) -> Response:
        async def parts() -> AsyncIterator[bytes]:
            for _ in range(100):  # more than the client buffers
                yield b"part "

        return Response.stream(parts())

    @get("/flood", on_shutdown="end")
    async def flood(self) -> Response:
        async def parts() -> AsyncIterator[bytes]:
            while True:  # never waits for anything
                yield b"x"

        return Response.stream(parts())

    @get("/slow")
    async def slow(self) -> str:
        log.append("slow started")
        await asyncio.sleep(3600)
        return "done"


@module(controllers=[Room, Streams])
class AppModule: ...


def test_open_connections_see_the_shutdown() -> None:
    app = LaurenFactory.create(AppModule, ws_shutdown=WsShutdown(code=1012, reason="deploy"))
    with TestClient(app) as client:
        with client.websocket_connect("/room") as ws, client.stream("GET", "/feed") as response:
            assert next(response.iter_sse()).data == "hello"
            client.shutdown()

            assert ws.wait_closed() == 1012
            assert ws.close_reason == "deploy"
            assert ws.receive_event()["event"] == "welcome"  # sent before
            assert ws.receive()["type"] == "websocket.close"
            response.read()
            assert response.aborted is False
            assert sorted(log, key=str) == [("left", 1012), "feed closed"]
    assert app.lifecycle_state.name == "STOPPED"


def test_a_stream_that_outlives_the_drain_timeout_is_aborted() -> None:
    with TestClient(LaurenFactory.create(AppModule)) as client:
        with client.stream("GET", "/forgotten") as response:
            next(response.iter_bytes())
            client.shutdown(drain_timeout=0.05)
            assert response.read() == b"data: hello\n\n"
            assert response.aborted is True
    assert log == ["feed closed"]


@pytest.mark.parametrize(("path", "length"), [("/download", 500), ("/flood", None)])
def test_a_stream_nobody_reads_meanwhile(path: str, length: int | None) -> None:
    """The client keeps receiving, although the test waits in ``shutdown()``."""
    with TestClient(LaurenFactory.create(AppModule)) as client:
        with client.stream("GET", path) as response:
            started = time.monotonic()
            client.shutdown()
            assert time.monotonic() - started < 5  # not the grace, nor ``drain_timeout``
            body = response.read()
            assert response.aborted is False
    assert body if length is None else len(body) == length


def test_a_connection_that_outlives_the_grace() -> None:
    app = LaurenFactory.create(AppModule, ws_shutdown=WsShutdown(grace=0.05))
    with TestClient(app) as client:
        with client.websocket_connect("/room") as ws:
            ws.send_event("hang")
            client.shutdown()
            assert ws.wait_closed() in (1001, 1006)


def test_wait_closed_gives_up() -> None:
    with TestClient(LaurenFactory.create(AppModule)) as client:
        with client.websocket_connect("/room", timeout=0.05) as ws:
            with pytest.raises(TimeoutError):
                ws.wait_closed()
            assert ws.receive_event()["event"] == "welcome"


def test_a_lauren_app_and_a_second_session() -> None:
    app = Lauren()
    app.include_module(AppModule)
    with TestClient(app) as client:
        other = client.new_session()
        with other.websocket_connect("/room") as ws:
            client.shutdown()
            assert ws.wait_closed() == 1001


def test_it_needs_a_lauren_app() -> None:
    async def app(scope: Any, receive: Any, send: Any) -> None: ...

    with TestClient(app, lifespan="off") as client:
        with pytest.raises(TypeError, match=r"shutdown\(\) needs a Lauren app"):
            client.shutdown()


async def test_the_async_client() -> None:
    async with AsyncTestClient(LaurenFactory.create(AppModule)) as client:
        async with client.websocket_connect("/room") as ws, client.stream("GET", "/feed") as response:
            assert (await anext(response.aiter_sse())).data == "hello"
            slow = asyncio.create_task(client.get("/slow"))
            while "slow started" not in log:
                await asyncio.sleep(0.01)
            await client.shutdown(drain_timeout=0.3)

            assert await ws.wait_closed() == 1001
            await response.aread()
            assert response.aborted is False
            cut_off = await slow
    assert (cut_off.aborted, cut_off.status_code) == (True, None)


async def test_wait_closed_of_the_websocket_client() -> None:
    app = LaurenFactory.create(AppModule)
    await app.startup()
    async with WsTestClient(app).connect("/room") as ws:
        await app.shutdown()
        assert await ws.wait_closed() == 1001
        assert await ws.wait_closed() == 1001


async def test_leaving_a_session_can_still_be_cancelled() -> None:
    """Only a connection that the shutdown cancelled is passed over in silence."""
    app = LaurenFactory.create(AppModule)
    await app.startup()

    async def visit() -> None:
        async with WsTestClient(app, timeout=30).connect("/room") as ws:
            await ws.receive_event()
            await ws.send_event("hang")
            log.append("leaving")

    visitor = asyncio.create_task(visit())
    while "leaving" not in log:
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.1)  # it waits for the handler now
    visitor.cancel()
    await asyncio.wait({visitor}, timeout=5)
    assert visitor.cancelled()
    await app.shutdown()


# -- As uvicorn does it (``tests/e2e/test_testclient_like_uvicorn_e2e.py`` compares the two) --


def test_uvicorn_cuts_websockets_and_waits_for_streams() -> None:
    app = LaurenFactory.create(AppModule, ws_shutdown=WsShutdown(code=1001, reason="deploy"))
    with TestClient(app) as client:
        with client.websocket_connect("/room") as ws, client.stream("GET", "/feed") as response:
            next(response.iter_sse())
            client.shutdown(server="uvicorn", drain_timeout=0.1)

            assert (ws.wait_closed(), ws.close_reason) == (1012, "")
            assert ws.receive_event()["event"] == "welcome"
            assert response.read() == b"data: hello\n\n"
            assert response.aborted is True  # its ``on_shutdown="end"`` came too late
    assert log == [("left", 1012), "feed closed"]


async def test_the_async_client_can_do_it_too() -> None:
    async with AsyncTestClient(LaurenFactory.create(AppModule)) as client:
        async with client.websocket_connect("/room") as ws, client.websocket_connect("/room") as left:
            await left.close()
            await client.shutdown(server="uvicorn")
            assert await ws.wait_closed() == 1012
    assert log == [("left", 1000), ("left", 1012)]


def test_no_other_server_is_known() -> None:
    with TestClient(LaurenFactory.create(AppModule)) as client:
        with pytest.raises(ValueError, match="server must be None or 'uvicorn', got 'gunicorn'"):
            client.shutdown(server="gunicorn")  # type: ignore[arg-type]
        assert client.get("/missing").status_code == 404  # still running

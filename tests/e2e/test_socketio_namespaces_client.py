"""``python-socketio``'s client in two namespaces of a real uvicorn server, over one WebSocket.

Skipped unless ``python-socketio``, ``aiohttp`` (its client transport), ``uvicorn`` and ``websockets``
are installed.
"""

from __future__ import annotations

import asyncio
import socket
from typing import Any

import pytest

from lauren import LaurenFactory, module, use_guards
from lauren.socketio import SocketIOAuth, SocketIOConnection, on_socketio_event, socketio_controller

pytestmark = pytest.mark.slow

socketio = pytest.importorskip("socketio")
pytest.importorskip("aiohttp")
pytest.importorskip("websockets")
uvicorn = pytest.importorskip("uvicorn")


class HasToken:
    async def can_activate(self, ctx: Any) -> bool:
        return ctx.request.state[SocketIOAuth].get("token") == "ok"


def _app(log: list[Any], transports: list[Any]) -> Any:
    @socketio_controller("/socket.io/")
    class Root:
        @on_socketio_event("connect")
        async def hello(self, conn: SocketIOConnection) -> None:
            transports.append(conn.websocket.client)

        @on_socketio_event("echo")
        async def echo(self, conn: SocketIOConnection, data: Any) -> Any:
            return {"/": data}

        @on_socketio_event("disconnect")
        async def bye(self, conn: SocketIOConnection) -> None:
            log.append("/")

    @use_guards(HasToken)
    @socketio_controller("/socket.io/", namespace="/admin")
    class Admin:
        @on_socketio_event("connect")
        async def hello(self, conn: SocketIOConnection) -> None:
            transports.append(conn.websocket.client)
            await conn.emit("welcome", conn.auth["token"])

        @on_socketio_event("echo")
        async def echo(self, conn: SocketIOConnection, data: Any) -> Any:
            return {"/admin": data}

        @on_socketio_event("disconnect")
        async def bye(self, conn: SocketIOConnection) -> None:
            log.append("/admin")

    @module(controllers=[Root, Admin])
    class AppModule: ...

    return LaurenFactory.create(AppModule)


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


async def _serve(app: Any, port: int) -> tuple[Any, asyncio.Task[None]]:
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    serving = asyncio.create_task(server.serve())
    async with asyncio.timeout(30):
        while not server.started:
            assert not serving.done()
            await asyncio.sleep(0.05)
    return server, serving


async def test_two_namespaces_over_one_connection() -> None:
    log: list[Any] = []
    transports: list[Any] = []
    port = _free_port()
    server, serving = await _serve(_app(log, transports), port)
    client = socketio.AsyncClient(reconnection=False)
    welcomed: asyncio.Future[str] = asyncio.get_running_loop().create_future()
    refused: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
    client.on("welcome", welcomed.set_result, namespace="/admin")
    client.on("connect_error", refused.set_result, namespace="/nope")
    try:
        async with asyncio.timeout(30):
            await client.connect(
                f"http://127.0.0.1:{port}",
                auth={"token": "ok"},
                namespaces=["/", "/admin", "/nope"],
                transports=["websocket"],
                wait=False,
            )
            assert await welcomed == "ok"
            assert (await refused)["message"] == "Invalid namespace"
            while "/" not in client.namespaces:
                await asyncio.sleep(0.01)
            assert await client.call("echo", {"n": b"\x01"}, namespace="/") == {"/": {"n": b"\x01"}}
            assert await client.call("echo", b"\xff", namespace="/admin") == {"/admin": b"\xff"}
            assert client.get_sid("/") != client.get_sid("/admin")
            assert len(transports) == 2 and transports[0] == transports[1]
            await client.disconnect()
            while len(log) < 2:
                await asyncio.sleep(0.01)
    finally:
        await client.shutdown()
        server.should_exit = True
        await serving
    assert sorted(log) == ["/", "/admin"]


async def test_the_client_reconnects_every_namespace_after_a_server_shutdown() -> None:
    log: list[Any] = []
    port = _free_port()
    app = _app(log, [])
    server, serving = await _serve(app, port)
    client = socketio.AsyncClient(reconnection_delay=0.1, reconnection_delay_max=0.2)
    joined: asyncio.Queue[str] = asyncio.Queue()
    client.on("connect", lambda: joined.put_nowait("/"), namespace="/")
    client.on("connect", lambda: joined.put_nowait("/admin"), namespace="/admin")
    try:
        async with asyncio.timeout(60):
            await client.connect(
                f"http://127.0.0.1:{port}",
                auth={"token": "ok"},
                namespaces=["/", "/admin"],
                transports=["websocket"],
            )
            assert {await joined.get(), await joined.get()} == {"/", "/admin"}

            await app.close_websockets()
            assert sorted(log) == ["/", "/admin"]
            server.should_exit = True
            await serving
            server, serving = await _serve(_app(log, []), port)

            assert {await joined.get(), await joined.get()} == {"/", "/admin"}
            assert await client.call("echo", 1, namespace="/admin") == {"/admin": 1}
    finally:
        await client.shutdown()
        server.should_exit = True
        await serving

"""Rich values, ``SocketIOConnection`` in groups, messages that cannot be encoded, and early leavers."""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import pytest

from lauren import LaurenFactory, WebSocket, module, on_message, ws_controller
from lauren.serialization import StdlibJSONEncoder
from lauren.socketio import SocketIOConnection, on_socketio_event, socketio_controller

from .test_socketio_broadcast import App, Client, settle


@dataclass
class Point:
    x: int
    at: datetime


class Custom:
    pass


WHEN = datetime(2026, 1, 2, 3, 4, 5)


@pytest.fixture(params=[False, True], ids=["one-process", "channels"])
def app(request: pytest.FixtureRequest) -> App:
    return App(request.param)


@pytest.mark.parametrize("namespace", ["/", "/admin"])
async def test_a_connection_sends_what_the_app_encoder_can_encode(namespace: str) -> None:
    conns: list[SocketIOConnection] = []

    @socketio_controller("/sio/", namespace=namespace)
    class Gateway:
        @on_socketio_event("connect")
        async def hello(self, conn: SocketIOConnection) -> None:
            conns.append(conn)

        @on_socketio_event("point")
        async def point(self, conn: SocketIOConnection) -> Point:
            return Point(3, WHEN)

    @module(controllers=[Gateway])
    class AppModule: ...

    def default(value: Any) -> Any:
        if isinstance(value, Custom):
            return "by the app"
        if isinstance(value, Point):
            return {"x": value.x, "at": value.at}
        if isinstance(value, datetime):
            return value.isoformat()
        raise TypeError(f"cannot encode {value!r}")

    app = LaurenFactory.create(AppModule, json_encoder=StdlibJSONEncoder(default=default))
    client = Client(app, "/sio/")
    prefix = "" if namespace == "/" else "/admin,"
    client.send("40" + prefix)
    await settle()
    conn = conns[0]

    await conn.emit("e", WHEN, [Point(1, WHEN)], Custom())
    await conn.emit("b", {"at": WHEN, "file": b"x"}, OrderedDict(tail=b"y"))
    await conn.send_ack(7, WHEN)
    client.send(f"42{prefix}8" + '["point"]')
    await settle()
    call = asyncio.create_task(conn.call("c", WHEN))
    await settle()
    client.send(f"43{prefix}1[true]")
    assert await call is True

    point = {"x": 1, "at": WHEN.isoformat()}
    texts = [f for f in client.frames if isinstance(f, str)]
    assert [json.loads(t[t.index("[") :]) for t in texts] == [
        ["e", WHEN.isoformat(), [point], "by the app"],
        [
            "b",
            {"at": WHEN.isoformat(), "file": {"_placeholder": True, "num": 0}},
            {"tail": {"_placeholder": True, "num": 1}},
        ],
        [WHEN.isoformat()],
        [{**point, "x": 3}],
        ["c", WHEN.isoformat()],
    ]
    assert [f for f in client.frames if isinstance(f, bytes)] == [b"x", b"y"]

    with pytest.raises(TypeError):
        await conn.emit("e", uuid.uuid4())
    assert conn.connected and len(client.frames) == 7
    client.disconnect()
    await client.task


async def test_a_group_takes_the_connection_itself(app: App) -> None:
    async with app.running():
        one, two = await app.join("/solo/"), await app.join("/sio/", "40/admin,")
        conn = app.sockets["/solo//"].state.get("__sio_conn__")
        other = app.sockets["/sio//admin"].state.get("__sio_conn__")
        assert isinstance(conn, SocketIOConnection)
        for _ in range(2):
            await app.rooms.subscribe("extra", conn)
        await app.rooms.subscribe("extra", other)
        await app.rooms.subscribe("extra", conn.websocket)  # the same member
        assert app.rooms.member_count("extra") == 2
        assert set(app.rooms.members("extra")) == {conn.websocket, other.websocket}
        assert await app.rooms.emit("extra", "n", 1) == 2
        assert await app.rooms.emit("extra", "n", b"x", exclude=conn) == 1
        assert await app.rooms.broadcast("extra", 3, exclude=conn) == 1
        await settle()
        assert one.frames == ['42["n",1]'] and len(two.frames) == 4
        await app.rooms.unsubscribe("extra", conn)
        assert app.rooms.members("extra") == [other.websocket]
        await app.rooms.unsubscribe_all(other)
        assert app.rooms.member_count("extra") == 0

        await app.rooms.subscribe("extra", conn)
        one.disconnect()
        await one.task
        assert app.rooms.member_count("extra") == 0


async def test_the_excluded_plain_member_does_not_refuse_binary_values(app: App) -> None:
    async with app.running():
        await app.join("/solo/")
        await app.join("/json")

        class Facade:
            websocket = app.sockets["/json"]

        assert await app.rooms.emit("room", "n", b"x", exclude=Facade()) == 1


@pytest.mark.parametrize("path", ["/json", "/raw", "/solo/"])
async def test_a_message_that_cannot_be_encoded_raises_and_removes_nobody(app: App, path: str) -> None:
    async with app.running():
        clients = [await app.join(path), await app.join(path)]
        loop: list[Any] = []
        loop.append(loop)
        for message in ({"x": {1, object()}, "y": object.__new__(object)}, loop):
            with pytest.raises((TypeError, ValueError, RecursionError)):
                await app.rooms.broadcast("room", message)
        with pytest.raises(TypeError, match="as_bytes"):
            await app.rooms.broadcast("room", "text", as_bytes=True)
        await settle()
        assert app.rooms.member_count("room") == 2
        assert [client.frames for client in clients] == [[], []]
        assert await app.rooms.broadcast("room", "ok") == 2


async def test_one_member_that_cannot_be_encoded_for_keeps_the_message_from_the_others() -> None:
    app = App(channels=False)
    async with app.running():
        clients = [await app.join(path) for path in ("/json", "/raw", "/solo/")]
        with pytest.raises(TypeError):
            await app.rooms.broadcast("room", {("a", "b"): 1})
        assert app.rooms.member_count("room") == 3
        assert [client.frames for client in clients] == [[], [], []]


async def test_members_of_two_apps_get_the_encoding_of_their_own_app() -> None:
    apps = [App(channels=False), App(channels=False)]
    async with apps[0].running(), apps[1].running():
        one, two = await apps[0].join("/json"), await apps[1].join("/json")
        rooms = apps[0].rooms
        await rooms.subscribe("room", apps[1].sockets["/json"])
        apps[1].sockets["/json"]._json_encoder = StdlibJSONEncoder(default=lambda value: "two")
        assert await rooms.broadcast("room", WHEN) == 2
        assert [json.loads(client.frames[0]) for client in (one, two)] == [WHEN.isoformat(), "two"]


async def test_a_broadcast_drops_dead_sockets_only() -> None:
    app = App(channels=False)
    async with app.running():
        alive, _ = await app.join("/solo/"), await app.join("/json")
        app.sockets["/json"]._state_code = WebSocket.STATE_CLOSED
        assert await app.rooms.broadcast("room", {"a": 1}) == 1
        assert app.rooms.members("room") == [app.sockets["/solo//"]] and len(alive.frames) == 1


class Gone(Client):
    """A client whose connection is gone when the server answers, as uvicorn reports it."""

    async def run(self) -> None:
        async def send(message: dict[str, Any]) -> None:
            if message["type"] == "websocket.close":
                raise OSError("client disconnected")
            self.sent.append(message)

        await self._app(self._scope, self.inbox.get, send)


@pytest.mark.parametrize("last", ["41", "1"], ids=["socket.io", "engine.io"])
@pytest.mark.parametrize("namespaces", [["/"], ["/", "/admin"]], ids=["root-only", "namespaces"])
async def test_a_client_that_says_goodbye_and_leaves_is_not_an_error(
    caplog: pytest.LogCaptureFixture, last: str, namespaces: list[str]
) -> None:
    left: list[str] = []

    def gateway(namespace: str) -> type:
        @socketio_controller("/sio/", namespace=namespace)
        class Gateway:
            @on_socketio_event("disconnect")
            async def bye(self, conn: SocketIOConnection) -> None:
                left.append(conn.namespace)

        return Gateway

    @module(controllers=[gateway(name) for name in namespaces])
    class AppModule: ...

    app = LaurenFactory.create(AppModule)
    await app.startup()
    client = Gone(app, "/sio/")
    client.send("40")
    await settle()
    with caplog.at_level(logging.WARNING):
        client.send(last)
        client.disconnect(1005)
        await asyncio.wait({client.task}, timeout=5)
    assert client.task.done() and client.task.exception() is None
    assert left == ["/"] and caplog.records == []


async def test_closing_a_websocket_whose_client_left_is_not_an_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    @ws_controller("/sio/")
    class Gateway:
        @on_message("bye")
        async def bye(self, ws: WebSocket) -> None:
            await ws.close(code=4001)
            assert ws.close_code == 4001 and not ws.connected

    @module(controllers=[Gateway])
    class AppModule: ...

    app = LaurenFactory.create(AppModule)
    await app.startup()
    client = Gone(app, "/sio/")
    client.event("bye")
    client.disconnect(1005)
    await asyncio.wait({client.task}, timeout=5)
    assert client.task.done() and client.task.exception() is None and caplog.records == []

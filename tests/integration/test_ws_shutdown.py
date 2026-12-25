"""How WebSocket connections end when the app shuts down (``ws_shutdown=``)."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

import pytest

from lauren import (
    AppLifecycleState,
    Lauren,
    LaurenFactory,
    WebSocket,
    WebSocketClosed,
    WsConcurrency,
    WsLimits,
    WsShutdown,
    module,
    on_connect,
    on_disconnect,
    on_message,
    ws_controller,
)
from lauren.channels import Channels, ChannelsModule
from lauren.socketio import SocketIOConnection, on_socketio_event, socketio_controller

from .test_ws_closed_event import Connection, settle

log: list[Any] = []
#: The connections whose slow handlers have started, one entry per handler.
running: list[WebSocket] = []


@pytest.fixture(autouse=True)
def _clear_logs() -> None:
    log.clear()
    running.clear()


async def until(condition: Callable[[], Any]) -> None:
    """Let the other tasks run until ``condition()`` holds."""
    async with asyncio.timeout(30):
        while not condition():
            await asyncio.sleep(0)


async def run_until_told_to_close(ws: WebSocket) -> None:
    """What a slow handler does here: it is still running when the shutdown reaches its connection."""
    running.append(ws)
    await until(lambda: ws._ending is not None)


class Hooks:
    @on_disconnect
    async def goodbye(self, ws: WebSocket) -> None:
        log.append(("on_disconnect", ws.close_code, ws.close_reason))

    @on_message("work")
    async def work(self, ws: WebSocket) -> None:
        await run_until_told_to_close(ws)
        await ws.emit("done")

    @on_message("hang")
    async def hang(self) -> None:
        await asyncio.sleep(60)


@ws_controller("/room")
class Room(Hooks): ...


@ws_controller("/limited", limits=WsLimits(idle_timeout=30))
class Limited(Hooks): ...


@ws_controller("/concurrent", concurrency=WsConcurrency(max_in_flight=4))
class Concurrent(Hooks): ...


@ws_controller("/slow-hello")
class SlowHello(Hooks):
    @on_connect
    async def hello(self, ws: WebSocket) -> None:
        await run_until_told_to_close(ws)


@module(controllers=[Room, Limited, Concurrent, SlowHello])
class AppModule: ...


@asynccontextmanager
async def connected(app: Any, *paths: str) -> AsyncIterator[list[Connection]]:
    """Started ``app`` with one connection per path; every task has ended on exit."""
    await app.startup()
    connections = [Connection(app, path) for path in paths]
    tasks = [asyncio.create_task(connection.run()) for connection in connections]
    await settle()
    yield connections
    _, pending = await asyncio.wait(tasks, timeout=5)
    assert not pending


def closes(connection: Connection) -> list[tuple[int, str]]:
    return [(m["code"], m["reason"]) for m in connection.sent if m["type"] == "websocket.close"]


@pytest.mark.parametrize("path", ["/room", "/limited", "/concurrent", "/slow-hello"])
async def test_shutdown_closes_connections_with_the_default(path: str) -> None:
    app = LaurenFactory.create(AppModule)
    closed: list[Any] = []
    app.signals.on(WebSocketClosed)(closed.append)
    async with connected(app, path) as (connection,):
        await app.shutdown()

    assert closes(connection) == [(1001, "server shutting down")]
    # With its code: nothing waited until a timeout cancelled the connection.
    assert log == [("on_disconnect", 1001, "server shutting down")]
    assert [event.close_code for event in closed] == [1001]
    assert app.lifecycle_state is AppLifecycleState.STOPPED


async def test_code_and_reason_are_configurable() -> None:
    app = LaurenFactory.create(AppModule, ws_shutdown=WsShutdown(code=1012, reason="deploy"))
    async with connected(app, "/room") as (connection,):
        await app.shutdown()

    assert closes(connection) == [(1012, "deploy")]


@pytest.mark.parametrize(("path", "answers"), [("/room", 1), ("/concurrent", 3)])
async def test_running_handlers_finish_first(path: str, answers: int) -> None:
    """One frame at a time: the others are not read any more. Concurrently: every frame read."""
    app = LaurenFactory.create(AppModule)
    async with connected(app, path) as (connection,):
        for _ in range(3):
            connection.event("work")
        await settle()
        assert len(running) == answers
        await app.shutdown()

    kinds = [message["type"] for message in connection.sent]
    assert kinds == ["websocket.accept", *["websocket.send"] * answers, "websocket.close"]


async def test_frames_waiting_for_a_free_slot_run_before_the_close() -> None:
    app = LaurenFactory.create(AppModule)
    async with connected(app, "/concurrent") as (connection,):
        for _ in range(7):  # four run, three wait
            connection.event("work")
        await settle()
        assert len(running) == 4
        await app.shutdown()

    kinds = [message["type"] for message in connection.sent]
    assert kinds == ["websocket.accept", *["websocket.send"] * 7, "websocket.close"]


async def test_a_handler_that_outlives_the_grace_is_cancelled() -> None:
    app = LaurenFactory.create(AppModule, ws_shutdown=WsShutdown(code=1012, reason="r", grace=0.05))
    async with connected(app, "/room") as (connection,):
        connection.event("hang")
        await settle()
        await app.shutdown()

    assert closes(connection) == [(1012, "r")]
    assert log == [("on_disconnect", None, "")]  # as for any cancelled connection


async def test_the_drain_timeout_bounds_spread_and_grace() -> None:
    app = LaurenFactory.create(AppModule, ws_shutdown=WsShutdown(grace=60, spread=60))
    async with connected(app, "/room", "/room") as connections:
        connections[1].event("hang")
        await settle()
        started = time.monotonic()
        await app.shutdown(drain_timeout=0.2)

    assert time.monotonic() - started < 30  # not the 60 seconds of either setting
    assert all(closes(connection) == [(1001, "server shutting down")] for connection in connections)


async def test_closes_are_spread() -> None:
    app = LaurenFactory.create(AppModule, ws_shutdown=WsShutdown(spread=0.4))
    times: list[float] = []
    app.signals.on(WebSocketClosed)(lambda _: times.append(time.monotonic()))
    async with connected(app, *["/room"] * 4):
        started = time.monotonic()
        await app.shutdown()

    offsets = [moment - started for moment in times]
    assert len(offsets) == 4
    # Never early; how late depends on the machine.
    assert all(offset >= index * 0.1 - 0.01 for index, offset in enumerate(offsets))


async def test_close_websockets_before_the_shutdown() -> None:
    """For a server that cuts connections before ``lifespan.shutdown``."""
    app = LaurenFactory.create(AppModule)
    async with connected(app, "/room") as (connection,):
        await app.close_websockets()

        assert closes(connection) == [(1001, "server shutting down")]
        assert app.lifecycle_state is AppLifecycleState.DRAINING

    late = Connection(app, "/room")
    await late.run()
    assert late.sent == [{"type": "websocket.close", "code": 1001}]

    capable = Connection(app, "/room")
    capable._scope["extensions"] = {"websocket.http.response": {}}
    await capable.run()
    assert capable.sent[0]["type"] == "websocket.http.response.start"
    assert capable.sent[0]["status"] == 503

    await app.shutdown()
    assert len(log) == 1


async def test_begin_draining_alone_leaves_connections_open() -> None:
    app = LaurenFactory.create(AppModule)
    async with connected(app, "/room") as (connection,):
        app.begin_draining()
        await settle()
        assert closes(connection) == []
        late = Connection(app, "/room")
        late.disconnect()
        await late.run()
        assert late.sent[0]["type"] == "websocket.accept"
        await app.shutdown()


@pytest.mark.parametrize("trigger", ["shutdown", "close_websockets"])
async def test_mounted_apps_are_included_with_their_own_settings(trigger: str) -> None:
    child = Lauren(ws_shutdown=WsShutdown(code=1012, reason="child"))
    child.include_module(AppModule)

    @module(controllers=[Room])
    class ParentModule: ...

    parent = LaurenFactory.create(ParentModule, mounts={"/child": child})
    async with connected(parent, "/child/room", "/room") as (inner, outer):
        await getattr(parent, trigger)()

    assert closes(inner) == [(1012, "child")]
    assert closes(outer) == [(1001, "server shutting down")]


@pytest.mark.parametrize("trigger", ["close_websockets", "close_connections"])
async def test_a_handler_may_close_the_connections(trigger: str) -> None:
    """The connection whose handler asks is not waited for; ``shutdown()`` ends it."""

    @ws_controller("/admin")
    class Admin(Hooks):
        @on_message("stop")
        async def stop(self) -> None:
            await getattr(app, trigger)()
            log.append("the others are closed")

    @module(controllers=[Room, Admin])
    class AdminModule: ...

    app = LaurenFactory.create(AdminModule, ws_shutdown=WsShutdown(grace=60))
    async with connected(app, "/room", "/admin") as (room, admin):
        admin.event("stop")
        await until(lambda: "the others are closed" in log)  # not after the grace of its own connection
        assert len(closes(room)) == 1
        assert closes(admin) == []
        await app.shutdown()

    assert len(closes(admin)) == 1


# -- Socket.IO and channels ----------------------------------------------------


async def test_socketio_connections() -> None:
    @socketio_controller("/socket.io/")
    class Chat:
        @on_socketio_event("disconnect")
        async def goodbye(self, conn: SocketIOConnection) -> None:
            log.append("goodbye")

        @on_socketio_event("echo")
        async def echo(self, conn: SocketIOConnection, payload: dict) -> None: ...

    @module(controllers=[Chat])
    class SocketModule: ...

    app = LaurenFactory.create(SocketModule, ws_shutdown=WsShutdown(code=1012, reason="deploy"))
    async with connected(app, "/socket.io/") as (connection,):
        connection.inbox.put_nowait({"type": "websocket.receive", "text": "40"})
        await settle()
        await app.shutdown()

    sent = [message["text"] for message in connection.sent if message["type"] == "websocket.send"]
    assert sent[0].startswith("0{") and sent[1].startswith("40{")
    # No Socket.IO "disconnect" packet (41): official clients would not reconnect after one.
    assert not any(text.startswith("41") for text in sent)
    assert closes(connection) == [(1012, "deploy")]
    assert log == ["goodbye"]


async def test_channel_members_leave_their_topics() -> None:
    @ws_controller("/feed")
    class Feed(Hooks):
        def __init__(self, channels: Channels) -> None:
            self._channels = channels

        @on_connect
        async def hello(self, ws: WebSocket) -> None:
            await ws.accept()
            await self._channels.join(ws, "news")

    @module(controllers=[Feed], imports=[ChannelsModule.for_root()])
    class FeedModule: ...

    app = LaurenFactory.create(FeedModule)
    async with connected(app, "/feed", "/feed") as connections:
        channels = await app.container.resolve(Channels)
        await channels.broadcast("news", {"n": 1})
        await settle()
        await app.close_websockets()
        assert await channels.broadcast("news", {"n": 2}) == 0

    for connection in connections:
        assert [m["type"] for m in connection.sent].count("websocket.send") >= 1
        assert closes(connection) == [(1001, "server shutting down")]
    await app.shutdown()

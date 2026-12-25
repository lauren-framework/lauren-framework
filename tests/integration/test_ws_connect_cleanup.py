"""A connection that ends before its message loop is cleaned up, whatever goes wrong on the way.

The client may be gone when the server tells it so: then ``send`` raises, in the middle of the
error handling. The groups, topics, presence and the request scope must still let go of the socket.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Any

import pytest

from lauren import (
    Header,
    LaurenFactory,
    Scope,
    StreamingResponse,
    WebSocket,
    WebSocketDisconnect,
    WsShutdown,
    controller,
    get,
    injectable,
    module,
    on_connect,
    on_disconnect,
    use_guards,
    ws_controller,
)
from lauren.channels import Channels, ChannelsModule, TopicPolicy
from lauren.socketio import SocketIOConnection, on_socketio_event, socketio_controller
from lauren.websockets import BroadcastGroup

ORIGINAL = "the error of the application"


@injectable(scope=Scope.SINGLETON)
class Log(list): ...


@injectable(scope=Scope.REQUEST)
class PerConnection:
    def __init__(self, log: Log) -> None:
        self._log = log
        log.append("setup")

    async def aclose(self) -> None:
        self._log.append("teardown")


@injectable(scope=Scope.REQUEST)
class Broken:
    def __init__(self, first: PerConnection) -> None:
        raise ValueError(ORIGINAL)


@injectable()
class Nobody(TopicPolicy):
    pattern = "secret"


class Base:
    def __init__(self, hub: Channels, per_connection: PerConnection, log: Log) -> None:
        self.hub = hub
        self.log = log

    async def join(self, ws: WebSocket) -> None:
        await self.hub.join(ws, "room")
        await self.hub.presence.track(ws, "room", key="ann")


@ws_controller("/joins")
class Joins(Base):
    @on_connect
    async def hello(self, ws: WebSocket) -> None:
        await self.join(ws)

    @on_disconnect
    async def goodbye(self) -> None:
        self.log.append("on_disconnect")


@ws_controller("/greets")
class Greets(Base):
    @on_connect
    async def hello(self, ws: WebSocket) -> None:
        await self.join(ws)
        await ws.accept()
        await ws.send_json({"hello": 1})


@ws_controller("/fails")
class Fails(Base):
    @on_connect
    async def hello(self, ws: WebSocket) -> None:
        await self.join(ws)
        raise ValueError(ORIGINAL)


@ws_controller("/closes-and-fails")
class ClosesAndFails(Base):
    @on_connect
    async def hello(self, ws: WebSocket) -> None:
        await self.join(ws)
        await ws.close(4000)
        raise ValueError(ORIGINAL)


@ws_controller("/forbidden")
class Forbidden(Base):
    @on_connect
    async def hello(self, ws: WebSocket) -> None:
        await self.join(ws)
        await self.hub.join(ws, "secret")


@ws_controller("/refuses")
class Refuses(Base):
    @on_connect
    async def hello(self, ws: WebSocket) -> None:
        await self.join(ws)
        raise WebSocketDisconnect("no", close_code=4003)


@ws_controller("/extracts")
class Extracts(Base):
    @on_connect
    async def hello(self, ws: WebSocket, x_token: Header[str]) -> None: ...


@injectable(scope=Scope.REQUEST)
class JoinsAndDenies:
    def __init__(self, hub: Channels, per_connection: PerConnection) -> None:
        self.hub = hub

    async def can_activate(self, ctx: Any) -> bool:
        await self.hub.join(ctx.connection, "room")
        return False


@injectable(scope=Scope.REQUEST)
class JoinsAndFails(JoinsAndDenies):
    async def can_activate(self, ctx: Any) -> bool:
        await super().can_activate(ctx)
        raise ValueError(ORIGINAL)


@use_guards(JoinsAndDenies)
@ws_controller("/guarded")
class Guarded(Base): ...


@use_guards(JoinsAndFails)
@ws_controller("/guard-fails")
class GuardFails(Base): ...


@ws_controller("/broken")
class BrokenGateway:
    def __init__(self, broken: Broken) -> None: ...


@ws_controller("/waits")
class Waits(Base):
    @on_connect
    async def hello(self, ws: WebSocket) -> None:
        await self.join(ws)
        await asyncio.sleep(60)


@socketio_controller("/socket.io/")
class Sio(Base):
    @on_socketio_event("connect")
    async def hello(self, conn: SocketIOConnection) -> None:
        await self.join(conn.websocket)
        await asyncio.sleep(0.01)


@controller("/")
class Streams:
    def __init__(self, log: Log) -> None:
        self.log = log

    @get("/stream")
    async def stream(self) -> StreamingResponse[int]:
        try:
            self.log.append("setup")
            yield 1
            yield 2
        finally:
            self.log.append("teardown")


GATEWAYS = [Joins, Greets, Fails, ClosesAndFails, Forbidden, Refuses, Extracts, Guarded, GuardFails]


@module(
    controllers=[*GATEWAYS, BrokenGateway, Waits, Sio, Streams],
    providers=[Log, PerConnection, Broken, JoinsAndDenies, JoinsAndFails],
    imports=[ChannelsModule.for_root(policies=[Nobody])],
)
class AppModule: ...


class Driver:
    """One connection; ``fail`` decides which messages of the server raise."""

    def __init__(self, fail: Callable[[dict[str, Any]], BaseException | None] = lambda _: None) -> None:
        self.app = LaurenFactory.create(AppModule, ws_shutdown=WsShutdown(grace=0.01))
        self.fail = fail
        self.sent: list[dict[str, Any]] = []
        self.inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

    async def start(self, path: str, kind: str = "websocket") -> asyncio.Task[None]:
        async def send(message: dict[str, Any]) -> None:
            self.sent.append(message)
            error = self.fail(message)
            if error is not None:
                raise error

        await self.app.startup()
        self.log = await self.app.container.resolve(Log)
        self.hub = await self.app.container.resolve(Channels)
        scope = {
            "type": kind,
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "ws" if kind == "websocket" else "http",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "root_path": "",
            "headers": [],
            "client": ("127.0.0.1", 1),
            "server": ("127.0.0.1", 80),
            "subprotocols": [],
        }
        if kind == "websocket":
            self.inbox.put_nowait({"type": "websocket.connect"})
        self.task = asyncio.create_task(self.app(scope, self.inbox.get, send))
        return self.task

    async def joined(self) -> None:
        async with asyncio.timeout(5):
            while not self.hub.local_count("room"):
                await asyncio.sleep(0)

    async def assert_released(self) -> None:
        done, _ = await asyncio.wait({self.task}, timeout=5)
        assert done, "the connection did not end"
        assert self.hub.local_topics() == []
        assert await self.hub.presence.list("room") == {}
        assert self.hub._connections == {}
        assert self.log.count("setup") == self.log.count("teardown") > 0


def client_is_gone(error: type[BaseException]) -> Callable[[dict[str, Any]], BaseException | None]:
    return lambda message: error("the client is gone")


@pytest.fixture(params=[RuntimeError, OSError, asyncio.CancelledError])
def gone(request: pytest.FixtureRequest) -> Callable[[dict[str, Any]], BaseException | None]:
    """What a server raises for a client that left, and a cancellation in that moment."""
    return client_is_gone(request.param)


@pytest.mark.parametrize("gateway", [*GATEWAYS, BrokenGateway], ids=lambda c: c.__name__)
async def test_nothing_is_left_when_the_client_is_gone(gateway: type, gone: Any) -> None:
    path = next(p for p, c in PATHS.items() if c is gateway)
    driver = Driver(gone)
    await driver.start(path)
    await driver.assert_released()


@pytest.mark.parametrize("gateway", [*GATEWAYS[2:], BrokenGateway], ids=lambda c: c.__name__)
async def test_nothing_is_left_when_the_client_is_told(gateway: type) -> None:
    path = next(p for p, c in PATHS.items() if c is gateway)
    driver = Driver()
    await driver.start(path)
    await driver.assert_released()
    assert [m["type"] for m in driver.sent] == ["websocket.close"]


@pytest.mark.parametrize("path", ["/fails", "/guard-fails", "/broken"])
async def test_the_log_shows_the_original_error(path: str, caplog: pytest.LogCaptureFixture) -> None:
    driver = Driver(client_is_gone(RuntimeError))
    with caplog.at_level(logging.ERROR, "lauren"):
        await driver.start(path)
        await driver.assert_released()
    errors = [r.exc_info[1] for r in caplog.records if r.exc_info]
    assert len(errors) == 1 and ORIGINAL in str(errors[0])


async def test_on_disconnect_runs_when_the_accept_fails() -> None:
    driver = Driver(client_is_gone(RuntimeError))
    await driver.start("/joins")
    await driver.assert_released()
    assert driver.log == ["setup", "on_disconnect", "teardown"]


@pytest.mark.parametrize("how", ["cancel", "shutdown"])
async def test_the_connection_is_interrupted_in_on_connect(how: str) -> None:
    driver = Driver(client_is_gone(RuntimeError))
    await driver.start("/waits")
    await driver.joined()
    if how == "cancel":
        driver.task.cancel()
    else:
        await driver.app.shutdown(drain_timeout=1)
    await asyncio.wait({driver.task}, timeout=5)
    assert driver.hub._connections == {}
    assert driver.log == ["setup", "teardown"]


@pytest.mark.parametrize("steps", range(8))
async def test_a_cancellation_during_the_cleanup_leaves_nobody_in_presence(steps: int) -> None:
    driver = Driver()
    await driver.start("/joins")
    await driver.joined()
    for _ in range(20):  # into the message loop
        await asyncio.sleep(0)
    driver.inbox.put_nowait({"type": "websocket.disconnect", "code": 1000})
    for _ in range(steps):
        await asyncio.sleep(0)
    driver.task.cancel()
    await asyncio.wait({driver.task}, timeout=5)
    async with asyncio.timeout(5):
        while await driver.hub.presence.list("room"):
            await asyncio.sleep(0.01)
    assert driver.hub._connections == {} and driver.hub.local_topics() == []


async def test_the_plain_group_lets_go_too() -> None:
    @ws_controller("/ws")
    class Room:
        def __init__(self, rooms: BroadcastGroup) -> None:
            self.rooms = rooms

        @on_connect
        async def hello(self, ws: WebSocket) -> None:
            await self.rooms.subscribe("room", ws)

    @module(controllers=[Room])
    class Plain: ...

    app = LaurenFactory.create(Plain)
    rooms = await app.container.resolve(BroadcastGroup)

    async def receive() -> dict[str, Any]:
        return {"type": "websocket.connect"}

    async def send(message: dict[str, Any]) -> None:
        raise RuntimeError("the client is gone")

    await app({"type": "websocket", "path": "/ws", "headers": []}, receive, send)
    assert rooms.member_count("room") == 0


async def test_a_socketio_client_leaves_in_on_connect(gone: Any) -> None:
    left = False
    driver = Driver(lambda message: gone(message) if left else None)
    await driver.start("/socket.io/")
    driver.inbox.put_nowait({"type": "websocket.receive", "text": "40"})
    await driver.joined()
    left = True
    driver.inbox.put_nowait({"type": "websocket.disconnect", "code": 1006})
    await driver.assert_released()


async def test_a_stream_is_closed_when_its_response_cannot_start(gone: Any) -> None:
    driver = Driver(gone)
    await driver.start("/stream", "http")
    driver.inbox.put_nowait({"type": "http.request", "body": b"", "more_body": False})
    await asyncio.wait({driver.task}, timeout=5)
    assert driver.log == ["setup", "teardown"]
    if not driver.task.cancelled():
        driver.task.exception()


PATHS: dict[str, type] = {
    "/joins": Joins,
    "/greets": Greets,
    "/fails": Fails,
    "/closes-and-fails": ClosesAndFails,
    "/forbidden": Forbidden,
    "/refuses": Refuses,
    "/extracts": Extracts,
    "/guarded": Guarded,
    "/guard-fails": GuardFails,
    "/broken": BrokenGateway,
}

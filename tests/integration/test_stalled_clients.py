"""Clients that stay connected but take nothing: ``send()`` then waits without a limit.

They must not hold up anybody else, nor outlive the timeouts that were configured for them.
"""

from __future__ import annotations

import asyncio
import functools
import json
import selectors
from typing import Any

import pytest

from lauren import (
    BroadcastGroup,
    EventStream,
    LaurenFactory,
    Response,
    WebSocket,
    WsLimits,
    controller,
    get,
    module,
    on_connect,
    on_disconnect,
    on_message,
    ws_controller,
)
from lauren.channels import Channels, ChannelsModule
from lauren.exceptions import StartupError
from lauren.websockets import JsonEnvelopeProtocol

from .test_socketio_recovery import Peer as SocketIOPeer
from .test_socketio_recovery import Server, settle


class _Idle(selectors.DefaultSelector):
    """Instead of waiting for the next timer, puts the clock forward to it."""

    now = 0.0

    def select(self, timeout: float | None = None) -> Any:
        ready = super().select(0 if timeout else timeout)
        if timeout and not ready:
            self.now += timeout
        return ready


class VirtualClock(asyncio.SelectorEventLoop):
    """Time passes only while everything waits, so a busy machine does not make a timer fire too early."""

    def __init__(self) -> None:
        self._idle = _Idle()
        super().__init__(self._idle)

    def time(self) -> float:
        return self._idle.now


def on_a_virtual_clock(test: Any) -> Any:
    """For tests in which nothing sends without a pause: how long they compute does not matter."""

    @functools.wraps(test)
    def run(**arguments: Any) -> None:
        with asyncio.Runner(loop_factory=VirtualClock) as runner:
            runner.run(test(**arguments))

    return run


class Rooms(BroadcastGroup):
    send_timeout = 0.2


class Client:
    """A WebSocket client over plain ASGI. While ``reading`` is cleared, the server's ``send()`` waits."""

    def __init__(self, app: Any, path: str = "/ws") -> None:
        self.sent: list[dict[str, Any]] = []
        self.inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.inbox.put_nowait({"type": "websocket.connect"})
        self.reading = asyncio.Event()
        self.reading.set()
        self.accepted = asyncio.Event()
        scope = {"type": "websocket", "path": path, "query_string": b"", "headers": []}
        self.task = asyncio.create_task(app(scope, self.inbox.get, self._send))

    async def _send(self, message: dict[str, Any]) -> None:
        await self.reading.wait()
        self.sent.append(message)
        if message["type"] == "websocket.accept":
            self.accepted.set()

    def say(self, event: str) -> None:
        self.inbox.put_nowait({"type": "websocket.receive", "text": json.dumps({"event": event})})

    @property
    def texts(self) -> list[str]:
        return [message["text"] for message in self.sent if message["type"] == "websocket.send"]


class App:
    """A room that every client joins, and what happened to its connections."""

    def __init__(self, rooms: BroadcastGroup, **options: Any) -> None:
        self.rooms = rooms
        self.closed: list[int | None] = []
        outer = self

        @ws_controller("/ws", **options)
        class Gateway:
            @on_connect
            async def joined(self, ws: WebSocket) -> None:
                await rooms.subscribe("room", ws)

            @on_message("flood")
            async def flood(self, ws: WebSocket) -> None:
                while True:
                    await ws.send_text("x")

            @on_disconnect
            async def left(self, ws: WebSocket) -> None:
                outer.closed.append(ws.close_code)

        @module(controllers=[Gateway])
        class AppModule: ...

        self.asgi = LaurenFactory.create(AppModule)

    async def clients(self, count: int) -> list[Client]:
        clients = [Client(self.asgi) for _ in range(count)]
        while self.rooms.member_count("room") < count:
            await asyncio.sleep(0)
        for client in clients:
            await client.accepted.wait()
        await asyncio.sleep(0.01)
        return clients


@pytest.mark.parametrize("send", ["broadcast", "emit"])
@on_a_virtual_clock
async def test_a_room_goes_on_without_a_member_that_takes_nothing(send: str) -> None:
    app = App(Rooms())
    clients = await app.clients(5)
    stuck = clients[1:3]
    for client in stuck:
        client.reading.clear()

    async def say(text: str) -> int:
        if send == "broadcast":
            return await app.rooms.broadcast("room", text)
        return await app.rooms.emit("room", "say", text)

    first = asyncio.create_task(say("one"))
    await asyncio.sleep(0.05)
    others = [client for client in clients if client not in stuck]
    assert all(len(client.texts) == 1 for client in others)  # although the call still waits
    assert not first.done()

    started = asyncio.get_running_loop().time()
    assert await first == 3
    assert (
        asyncio.get_running_loop().time() - started < 3
    )  # the limit is for all of them together, as is the close
    assert app.rooms.member_count("room") == 3
    for client in stuck:
        await asyncio.wait_for(client.task, 5)
    assert app.closed == [1013, 1013]

    assert await say("two") == 3
    assert all(len(client.texts) == 2 for client in others)


@on_a_virtual_clock
async def test_without_a_limit_a_broadcast_waits_for_every_member() -> None:
    class Patient(BroadcastGroup):
        send_timeout = None

    app = App(Patient())
    clients = await app.clients(2)
    clients[0].reading.clear()
    waiting = asyncio.create_task(app.rooms.broadcast("room", "late"))
    await asyncio.sleep(0.3)
    assert not waiting.done() and clients[1].texts == ["late"]
    clients[0].reading.set()
    assert await asyncio.wait_for(waiting, 5) == 2
    assert clients[0].texts == ["late"] and app.closed == []


@on_a_virtual_clock
async def test_a_slow_member_gets_every_message_in_order() -> None:
    app = App(BroadcastGroup())
    clients = await app.clients(3)
    clients[0].reading.clear()
    calls = [asyncio.create_task(app.rooms.broadcast("room", str(number))) for number in range(50)]
    await asyncio.sleep(0.05)
    clients[0].reading.set()
    assert await asyncio.gather(*calls) == [3] * 50
    for client in clients:
        assert client.texts == [str(number) for number in range(50)]


@on_a_virtual_clock
async def test_a_cancelled_broadcast_does_not_go_out_later() -> None:
    app = App(BroadcastGroup())
    clients = await app.clients(2)
    clients[0].reading.clear()
    calls = [asyncio.create_task(app.rooms.broadcast("room", text)) for text in ("kept", "cancelled")]
    await asyncio.sleep(0.05)
    calls[1].cancel()
    await asyncio.wait({calls[1]})
    clients[0].reading.set()
    assert await calls[0] == 2
    await asyncio.sleep(0.02)
    assert clients[0].texts == ["kept"]
    assert app.closed == []


async def test_a_handler_that_sends_to_a_dropped_client_ends() -> None:
    """Also where the server's connection cannot be ended, so that ``send()`` never returns."""
    app = App(Rooms())
    (client,) = await app.clients(1)
    client.say("flood")
    await asyncio.sleep(0.02)
    client.reading.clear()
    await app.rooms.broadcast("room", "x")
    await asyncio.wait_for(client.task, 5)
    assert app.closed == [1013]


@on_a_virtual_clock
async def test_an_idle_timeout_ends_a_connection_that_takes_no_close_frame() -> None:
    app = App(BroadcastGroup(), limits=WsLimits(idle_timeout=0.1))
    (client,) = await app.clients(1)
    client.reading.clear()
    await asyncio.wait_for(client.task, 5)
    assert app.closed == [1001]


@pytest.mark.parametrize("busy", [False, True])
async def test_a_heartbeat_that_is_not_taken_ends_the_connection(busy: bool) -> None:
    class Protocol(JsonEnvelopeProtocol):
        heartbeat_interval = 0.1
        heartbeat_timeout = 0.1

    app = App(BroadcastGroup(), protocol=Protocol())
    (client,) = await app.clients(1)
    if busy:
        client.say("flood")
        await asyncio.sleep(0.02)
    client.reading.clear()
    await asyncio.wait_for(client.task, 5)
    assert app.closed == [1001]


async def test_a_socketio_client_that_was_dropped_comes_back_to_what_it_missed() -> None:
    class Slow(SocketIOPeer):
        async def run(self) -> None:
            self.reading = asyncio.Event()
            self.reading.set()

            async def send(message: dict[str, Any]) -> None:
                await self.reading.wait()
                self.sent.append(message)

            await self._app(self._scope, self.inbox.get, send)

    server = Server()
    server.rooms = Rooms()

    async def setup(server: Any, conn: Any) -> None:
        if not conn.recovered:
            await server.rooms.subscribe("news", conn.websocket)

    server.on_connect = setup
    async with server.running(with_channels=False):
        client = await Slow(server.app).join()
        assert await server.rooms.emit("news", "n", 1) == 1
        client.reading.clear()
        calls = [asyncio.create_task(server.rooms.emit("news", "n", number)) for number in (2, 3, 4)]
        assert await asyncio.wait_for(asyncio.gather(*calls), 5) == [0, 0, 0]
        await asyncio.wait_for(client.task, 5)
        assert client.events == [1]
        await server.rooms.emit("news", "n", 5)

        back = await SocketIOPeer(server.app).join(**client.claim)
        assert back.events == [2, 3, 4, 5]
        assert await server.rooms.emit("news", "n", 6) == 1
        await settle()
        assert back.events == [2, 3, 4, 5, 6]


# ---------------------------------------------------------------------------------------
# HTTP streams
# ---------------------------------------------------------------------------------------


async def request(app: Any, path: str, send: Any, gone: asyncio.Event) -> None:
    messages = [{"type": "http.request", "body": b"", "more_body": False}]

    async def receive() -> dict[str, Any]:
        if messages:
            return messages.pop()
        await gone.wait()
        return {"type": "http.disconnect"}

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [],
        "client": ("127.0.0.1", 1),
        "server": ("127.0.0.1", 80),
    }
    await app(scope, receive, send)


@pytest.mark.parametrize("path", ["/events", "/endable", "/bytes"])
async def test_a_producer_that_never_waits_leaves_the_event_loop_its_turns(path: str) -> None:
    closed: list[str] = []
    sent = 0
    cut_short = True

    async def endless() -> Any:
        nonlocal cut_short
        try:
            for _ in range(3_000_000):  # not for ever, or a failure would never be reported
                yield "x"
            cut_short = False
        finally:
            closed.append(path)

    @controller("/")
    class Streams:
        @get("/events")
        async def events(self) -> EventStream:
            return EventStream(endless())

        @get("/endable", on_shutdown="end")
        async def endable(self) -> EventStream:
            return EventStream(endless())

        @get("/bytes")
        async def raw(self) -> Response:
            return Response.stream(endless())

    @module(controllers=[Streams])
    class AppModule: ...

    async def send(message: dict[str, Any]) -> None:
        nonlocal sent
        sent += 1

    gone = asyncio.Event()

    async def leave() -> None:
        while not sent:
            await asyncio.sleep(0)
        for _ in range(20):  # turns, which come at least after every 20 ms
            await asyncio.sleep(0)
        gone.set()

    leaving = asyncio.create_task(leave())
    await request(LaurenFactory.create(AppModule), path, send, gone)
    assert closed == [path]
    assert sent > 10
    assert leaving.done() and cut_short


async def test_a_websocket_handler_that_only_sends_leaves_the_event_loop_its_turns() -> None:
    app = App(BroadcastGroup())
    (client,) = await app.clients(1)
    ticks = 0

    async def tick() -> None:
        nonlocal ticks
        for ticks in range(5):
            await asyncio.sleep(0)
        client.task.cancel()

    client.say("flood")
    await asyncio.wait({asyncio.create_task(tick()), client.task}, timeout=5)
    assert ticks == 4
    assert client.task.done()


class Feed:
    """``channels.stream()`` behind a client that takes one message of the body, then what is allowed."""

    def __init__(self) -> None:
        outer = self
        self.closed = False
        self.allowed = asyncio.Semaphore(0)
        self.taken = 0

        @controller("/")
        class Streams:
            def __init__(self, channels: Channels) -> None:
                self.channels = channels

            @get("/feed")
            async def feed(self) -> EventStream:
                async def events() -> Any:
                    try:
                        async for event in self.channels.stream("news"):
                            yield event
                        for number in range(3):  # the response goes on without the topic
                            yield f"rest {number}"
                    finally:
                        outer.closed = True

                return EventStream(events())

        options = ChannelsModule.for_root(stream_buffer=2, send_timeout=0.2)

        @module(controllers=[Streams], imports=[options])
        class AppModule: ...

        self.app = LaurenFactory.create(AppModule)

    async def send(self, message: dict[str, Any]) -> None:
        if message["type"] == "http.response.body":
            await self.allowed.acquire()
            self.taken += 1

    async def overflow(self) -> asyncio.Task[None]:
        channels = await self.app.container.resolve(Channels)
        serving = asyncio.create_task(request(self.app, "/feed", self.send, asyncio.Event()))
        while not channels.local_count("news"):
            await asyncio.sleep(0.001)
        for number in range(20):
            await channels.broadcast("news", number)
            await asyncio.sleep(0.001)
        return serving


@on_a_virtual_clock
async def test_a_topic_stream_ends_when_its_client_takes_nothing() -> None:
    feed = Feed()
    serving = await feed.overflow()
    assert not serving.done()
    await asyncio.wait_for(serving, 5)
    assert feed.closed and feed.taken == 0


@on_a_virtual_clock
async def test_a_response_that_is_slow_but_read_goes_on_after_its_topic_stream_ended() -> None:
    feed = Feed()
    serving = await feed.overflow()
    while not serving.done():
        feed.allowed.release()
        await asyncio.sleep(0.12)  # the client needs far longer than the limit for all of it
    assert feed.taken >= 5


# ---------------------------------------------------------------------------------------
# ``send_timeout=`` of the app
# ---------------------------------------------------------------------------------------


def limited(seconds: float | None) -> tuple[Any, list[str]]:
    ended: list[str] = []

    async def chunks() -> Any:
        try:
            for _ in range(100):
                yield "x"
        finally:
            ended.append("producer")

    @controller("/")
    class Pages:
        @get("/events")
        async def events(self) -> EventStream:
            return EventStream(chunks())

        @get("/endable", on_shutdown="end")
        async def endable(self) -> EventStream:
            return EventStream(chunks())

        @get("/download")
        async def download(self) -> Response:
            return Response.stream(chunks())

        @get("/page")
        async def page(self) -> Response:
            return Response.text("x" * 1000)

    @ws_controller("/connect")
    class Connect:
        @on_connect
        async def talk(self, ws: WebSocket) -> None:
            await ws.accept()
            try:
                while True:
                    await ws.send_text("x")
            finally:
                ended.append("on_connect")

    @ws_controller("/message")
    class Message:
        @on_message("flood")
        async def talk(self, ws: WebSocket) -> None:
            try:
                while True:
                    await ws.send_text("x")
            finally:
                ended.append("on_message")

        @on_disconnect
        async def left(self, ws: WebSocket) -> None:
            ended.append(f"left {ws.close_code}")

    @module(controllers=[Pages, Connect, Message])
    class AppModule: ...

    return LaurenFactory.create(AppModule, send_timeout=seconds), ended


@pytest.mark.parametrize("path", ["/events", "/endable", "/download", "/page"])
@on_a_virtual_clock
async def test_a_response_ends_when_its_client_takes_nothing(path: str) -> None:
    app, ended = limited(0.2)
    sent = 0

    async def send(message: dict[str, Any]) -> None:
        nonlocal sent
        if message["type"] == "http.response.body":
            await asyncio.Event().wait()
        sent += 1

    serving = asyncio.create_task(request(app, path, send, asyncio.Event()))
    await asyncio.wait({serving}, timeout=5)
    assert serving.done()
    assert sent == 1
    assert ended == ([] if path == "/page" else ["producer"])


@pytest.mark.parametrize("path", ["/connect", "/message"])
async def test_a_websocket_handler_ends_when_its_client_takes_nothing(path: str) -> None:
    app, ended = limited(0.2)
    client = Client(app, path)
    await client.accepted.wait()
    client.say("flood")
    await asyncio.sleep(0.02)
    client.reading.clear()
    await asyncio.wait({client.task}, timeout=5)
    assert client.task.done()
    assert ended == (["on_connect"] if path == "/connect" else ["on_message", "left 1013"])


@on_a_virtual_clock
async def test_a_slow_client_and_one_without_a_limit_are_left_alone() -> None:
    for seconds, pause in ((0.2, 0.1), (None, 0.3)):
        app, ended = limited(seconds)
        sent: list[Any] = []

        async def send(message: dict[str, Any]) -> None:
            if len(sent) < 6:
                await asyncio.sleep(pause)
            sent.append(message)

        await asyncio.wait_for(request(app, "/download", send, asyncio.Event()), 10)
        assert sent[-1]["more_body"] is False and len(sent) == 102


@on_a_virtual_clock
async def test_a_cancellation_from_outside_is_not_mistaken_for_the_limit() -> None:
    app, ended = limited(5.0)

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.body":
            await asyncio.Event().wait()

    serving = asyncio.create_task(request(app, "/download", send, asyncio.Event()))
    await asyncio.sleep(0.05)
    serving.cancel()
    await asyncio.wait({serving}, timeout=5)
    assert serving.cancelled()
    assert ended == ["producer"]


@pytest.mark.parametrize("seconds", [0, -1, float("inf"), "5"])
def test_an_invalid_limit_is_refused_at_startup(seconds: Any) -> None:
    with pytest.raises(StartupError, match="send_timeout"):
        limited(seconds)

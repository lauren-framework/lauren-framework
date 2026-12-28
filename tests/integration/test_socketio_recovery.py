"""Socket.IO connection state recovery: ``@socketio_controller(recovery=SocketIORecovery())``."""

from __future__ import annotations

import asyncio
import gc
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

import pytest

from lauren import BroadcastGroup, LaurenFactory, WebSocket, module, use_guards
from lauren.channels import Channels, ChannelsModule, TopicPolicy
from lauren.exceptions import DecoratorUsageError
from lauren.socketio import (
    SocketIOConnection,
    SocketIOError,
    SocketIORecovery,
    on_socketio_event,
    socketio_controller,
)

from .test_ws_closed_event import Connection


async def settle() -> None:
    """Let every task run until it waits; no test needs near as many turns of the loop."""
    for _ in range(1000):
        await asyncio.sleep(0)


class Peer(Connection):
    """A client that remembers what the JS client does: the private id and the last offset."""

    def __init__(self, app: Any, headers: dict[str, str] | None = None) -> None:
        super().__init__(app, "/sio/")
        self._scope["headers"] += [(k.encode(), v.encode()) for k, v in (headers or {}).items()]
        self.task = asyncio.create_task(self.run())

    def send(self, packet: str) -> None:
        self.inbox.put_nowait({"type": "websocket.receive", "text": packet})

    async def join(self, prefix: str = "", **auth: Any) -> Peer:
        self.prefix = prefix
        self.send(f"40{prefix}{json.dumps(auth)}")
        await settle()
        return self

    @property
    def texts(self) -> list[str]:
        return [m["text"] for m in self.sent if m["type"] == "websocket.send" and m.get("text")]

    @property
    def hello(self) -> dict[str, Any]:
        head = f"40{self.prefix}"
        found = [json.loads(text[len(head) :]) for text in self.texts if text.startswith(head + "{")]
        assert len(found) == 1, self.texts
        return dict(found[0])

    @property
    def raw_events(self) -> list[list[Any]]:
        return [json.loads(t[t.index("[") :]) for t in self.texts if t.startswith(("42", "45"))]

    @property
    def events(self) -> list[Any]:
        """The first argument of every event, without the offset."""
        return [event[1] for event in self.raw_events]

    @property
    def claim(self) -> dict[str, Any]:
        offsets = [event[-1] for event in self.raw_events]
        return {"pid": self.hello["pid"], **({"offset": offsets[-1]} if offsets else {})}

    async def drop(self) -> dict[str, Any]:
        """Lose the connection; what the client sends when it is back."""
        self.disconnect(1006)
        await settle()
        assert self.task.done()
        return self.claim


class SlowPeer(Peer):
    """Takes no event until ``reading`` is set."""

    async def run(self) -> None:
        self.reading = asyncio.Event()

        async def send(message: dict[str, Any]) -> None:
            if message.get("text", "").startswith("42"):
                await self.reading.wait()
            self.sent.append(message)

        await self._app(self._scope, self.inbox.get, send)


Setup = Callable[["Server", SocketIOConnection], Awaitable[None]]


class Server:
    def __init__(self) -> None:
        self.log: list[Any] = []
        self.conn: Any = None
        self.conns: list[Any] = []
        self.on_connect: Setup | None = None
        self.on_disconnect: Setup | None = None
        self.app: Any = None
        #: A plain one: with ``ChannelsModule`` the app's own is made of topics.
        self.rooms = BroadcastGroup()
        self.channels: Any = None

    @property
    def stores(self) -> list[Any]:
        shared = next(iter(self.app._ws_gateways.values())).shared
        return [member.store for member in shared.endpoint.members.values()]

    @asynccontextmanager
    async def running(
        self,
        *,
        namespaces: tuple[str, ...] = ("/",),
        guards: tuple[type, ...] = (),
        policies: tuple[type, ...] = (),
        with_channels: bool = True,
        channel_options: dict[str, Any] | None = None,
        **options: Any,
    ) -> AsyncIterator[Server]:
        server = self

        def gateway(namespace: str) -> type:
            class Gateway:
                @on_socketio_event("connect")
                async def hello(self, conn: SocketIOConnection) -> None:
                    server.conn = conn
                    server.conns.append(conn)
                    server.log.append(("connect", conn.recovered))
                    if server.on_connect is not None:
                        await server.on_connect(server, conn)

                @on_socketio_event("auth")
                async def auth(self, conn: SocketIOConnection) -> Any:
                    return conn.auth

                @on_socketio_event("disconnect")
                async def bye(self, conn: SocketIOConnection) -> None:
                    server.log.append("disconnect")
                    if server.on_disconnect is not None:
                        await server.on_disconnect(server, conn)

            use_guards(*guards)(Gateway) if guards else None
            recovery = SocketIORecovery(**options)
            return socketio_controller("/sio/", namespace=namespace, recovery=recovery)(Gateway)

        imports: list[Any] = []
        if with_channels:
            imports.append(ChannelsModule.for_root(policies=list(policies), **(channel_options or {})))

        @module(controllers=[gateway(name) for name in namespaces], imports=imports)
        class AppModule: ...

        self.app = LaurenFactory.create(AppModule)
        await self.app.startup()
        if with_channels:
            self.channels = await self.app.container.resolve(Channels)
        try:
            yield self
        finally:
            await self.app.shutdown()
            for store in self.stores:
                assert len(store) == 0
            assert not self.rooms._away


@pytest.fixture
def server() -> Server:
    return Server()


async def test_a_client_that_comes_back_gets_what_it_missed(server: Server) -> None:
    async def setup(server: Server, conn: SocketIOConnection) -> None:
        if not conn.recovered:
            conn.websocket.state.set("name", "amy")
            await server.channels.join(conn, "news")
            await server.rooms.subscribe("raw", conn.websocket)
        await conn.emit("greeting", "again" if conn.recovered else "first")

    server.on_connect = setup
    async with server.running():
        first = await Peer(server.app).join()
        await server.channels.broadcast("news", "before")
        await settle()
        assert first.events == ["first", "before"]
        claim = await first.drop()

        old = server.conn
        assert not old.connected
        await server.channels.broadcast("news", 1)
        await old.emit("direct", 2)
        await old.emit("binary", b"\x01\x02")
        await server.rooms.broadcast("raw", '42["raw",4]')
        await server.channels.broadcast("other topic", "not for it")
        assert server.channels.local_count("news") == 0

        second = await Peer(server.app).join(**claim)
        assert second.events == [1, 2, {"_placeholder": True, "num": 0}, 4, "again"]
        assert [m["bytes"] for m in second.sent if m.get("bytes")] == [b"\x01\x02"]
        assert second.hello == first.hello  # the same sid, and the same private id
        assert server.conn.websocket.state.get("name") == "amy"
        assert server.log == [("connect", False), "disconnect", ("connect", True)]

        await server.channels.broadcast("news", "after")
        await server.rooms.broadcast("raw", '42["raw","after"]')
        await settle()
        assert second.events[-2:] == ["after", "after"]
        with pytest.raises(SocketIOError):
            await old.emit("direct", "through the old connection")
        await second.drop()


async def test_events_the_connection_swallowed_are_sent_again(server: Server) -> None:
    """The server wrote them, but the client never confirmed them: it reports an older offset."""
    async with server.running():
        first = await Peer(server.app).join()
        for n in range(5):
            await server.conn.emit("n", n)
        claim = await first.drop()
        claim["offset"] = first.raw_events[1][-1]

        second = await Peer(server.app).join(**claim)

        assert second.events == [2, 3, 4]


async def test_a_client_that_got_no_event_yet_is_restored_too(server: Server) -> None:
    async with server.running():
        claim = await (await Peer(server.app).join()).drop()
        await server.conn.emit("n", 1)
        assert "offset" not in claim
        # The JS client keeps the offset of an earlier session in that case.
        second = await Peer(server.app).join(**claim, offset="another-session.7")
        assert second.events == [1]


async def test_a_session_survives_several_losses(server: Server) -> None:
    async with server.running():
        peer = await Peer(server.app).join()
        for n in range(4):
            claim = await peer.drop()
            await server.conn.emit("n", n)
            peer = await Peer(server.app).join(**claim)
            assert peer.events == [n]
        assert server.log.count(("connect", True)) == 4


async def test_events_during_the_replay_come_after_it(server: Server) -> None:
    async def setup(server: Server, conn: SocketIOConnection) -> None:
        if not conn.recovered:
            await server.channels.join(conn, "news")

    server.on_connect = setup
    async with server.running():
        claim = await (await Peer(server.app).join()).drop()
        for n in range(50):
            await server.channels.broadcast("news", n)

        second = Peer(server.app)
        second.prefix = ""
        second.send("40" + json.dumps(claim))
        for n in range(50, 150):  # before, during and after the replay
            await server.channels.broadcast("news", n)
        await settle()

        assert second.events == list(range(150))
        numbers = [int(event[-1].rpartition(".")[2]) for event in second.raw_events]
        assert numbers == list(range(1, 151))


async def test_a_client_too_slow_for_its_own_replay_is_closed(server: Server) -> None:
    async def setup(server: Server, conn: SocketIOConnection) -> None:
        await server.channels.join(conn, "news")

    server.on_connect = setup
    async with server.running(max_events=5):
        claim = await (await Peer(server.app).join()).drop()
        await server.channels.broadcast("news", 0)
        second = SlowPeer(server.app)
        await second.join(**claim)
        for n in range(1, 10):
            await server.channels.broadcast("news", n)
        second.reading.set()
        await asyncio.wait({second.task}, timeout=5)
        assert second.close_frames == [1013]
        assert second.events == [0]  # and no gap


async def test_an_event_too_large_to_keep_leaves_no_silent_gap(server: Server) -> None:
    async def setup(server: Server, conn: SocketIOConnection) -> None:
        await server.channels.join(conn, "news")

    server.on_connect = setup
    async with server.running(max_bytes=100):
        claim = await (await Peer(server.app).join()).drop()
        await server.channels.broadcast("news", 0)
        second = SlowPeer(server.app)
        await second.join(**claim)
        await server.channels.broadcast("news", "x" * 200)
        second.reading.set()
        await asyncio.wait({second.task}, timeout=5)
        assert second.close_frames == [1013] and second.events == [0]


async def test_an_emit_stuck_on_the_old_connection_reaches_the_new_one(server: Server) -> None:
    async with server.running():
        first = await Peer(server.app).join()
        lock = server.conn._member.session.ws._send_lock
        await lock.acquire()
        stuck = asyncio.create_task(server.conn.emit("n", 1))
        await settle()
        second = await Peer(server.app).join(**await first.drop())
        assert second.events == []
        lock.release()
        await stuck
        assert second.events == [1]


async def test_leaving_for_good_while_the_rooms_are_restored(server: Server) -> None:
    release = asyncio.Event()
    release.set()

    class Slow(TopicPolicy):
        pattern = "room:{name}"

        async def can_join(self, ctx: Any, name: str) -> bool:
            await release.wait()
            return True

    async def setup(server: Server, conn: SocketIOConnection) -> None:
        if not conn.recovered:
            await server.channels.join(conn, "room:a")

    server.on_connect = setup
    async with server.running(policies=(Slow,)):
        claim = await (await Peer(server.app).join()).drop()
        release.clear()
        second = await Peer(server.app).join(**claim)
        second.send("41")
        await settle()
        assert not server.channels._topics
        release.set()
        await settle()
        assert not server.channels._topics and len(server.stores[0]) == 0
        third = await Peer(server.app).join(**claim)
        assert third.hello["pid"] != claim["pid"]


async def test_every_event_but_a_call_carries_an_offset(server: Server) -> None:
    async with server.running(namespaces=("/", "/admin")):
        peer = await Peer(server.app).join("/admin,")
        await server.conn.emit("a", 1)
        await server.conn.websocket.emit("b", 2)
        await server.conn.emit("bytes", b"x")
        waiting = asyncio.create_task(server.conn.call("ask", "last"))
        await settle()
        numbers = [event[-1].rpartition(".")[2] for event in peer.raw_events[:3]]
        assert numbers == ["1", "2", "3"]
        assert peer.raw_events[3] == ["ask", "last"]
        peer.send('43/admin,1["yes"]')
        assert await waiting == "yes"
        await peer.drop()


@pytest.mark.parametrize("how", ["client", "server", "close"])
async def test_who_leaves_on_purpose_does_not_come_back(server: Server, how: str) -> None:
    async def setup(server: Server, conn: SocketIOConnection) -> None:
        await server.channels.join(conn, "news")
        await server.rooms.subscribe("raw", conn.websocket)

    server.on_connect = setup
    async with server.running():
        first = await Peer(server.app).join()
        if how == "client":
            first.send("41")
        elif how == "server":
            await server.conn.disconnect()
        else:
            await server.conn.websocket.close()
        await settle()
        claim = await first.drop()
        assert not server.channels._topics and not server.rooms._away
        with pytest.raises(SocketIOError):
            await server.conn.emit("n", 1)

        second = await Peer(server.app).join(**claim)

        assert second.hello["pid"] != first.hello["pid"] and second.hello["sid"] != first.hello["sid"]
        assert server.log[-1] == ("connect", False)
        await second.drop()


async def test_a_private_id_is_good_for_one_return_only(server: Server) -> None:
    async with server.running():
        first = await Peer(server.app).join()
        # While the client is connected, and with an unknown id.
        for pid in (first.hello["pid"], first.hello["sid"], "guess", "", None, 7, ["x"]):
            other = await Peer(server.app).join(pid=pid, offset="x")
            assert other.hello["pid"] != first.hello["pid"]
            other.send("41")
            other.disconnect()
        claim = await first.drop()
        second = await Peer(server.app).join(**claim)
        thief = await Peer(server.app).join(**claim)
        assert second.hello["pid"] == first.hello["pid"]
        assert thief.hello["pid"] != first.hello["pid"]
        assert len({first.hello["pid"], first.hello["sid"]}) == 2 and len(first.hello["pid"]) >= 32


@pytest.mark.parametrize("what", ["auth", "cookie", "authorization"])
async def test_the_same_page_with_another_login_starts_afresh(server: Server, what: str) -> None:
    def login(user: str) -> tuple[dict[str, str], dict[str, str]]:
        return ({}, {"token": user}) if what == "auth" else ({what: user}, {})

    async with server.running():
        headers, auth = login("amy")
        claim = await (await Peer(server.app, headers).join(**auth)).drop()
        await server.conn.emit("secret", "for amy")

        headers, auth = login("bob")
        bob = await Peer(server.app, headers).join(**auth, **claim)
        assert bob.events == [] and server.log[-1] == ("connect", False)

        headers, auth = login("amy")
        amy = await Peer(server.app, headers).join(**auth, **claim)
        assert amy.events == ["for amy"]


async def test_guards_run_again_and_handlers_never_see_the_private_id(server: Server) -> None:
    allowed = [True, False]
    seen: list[Any] = []

    class Once:
        async def can_activate(self, ctx: Any) -> bool:
            seen.append(dict(ctx.request.state.get("socketio.auth")))
            return allowed.pop(0)

    async with server.running(guards=(Once,)):
        claim = await (await Peer(server.app).join(token="t")).drop()
        refused = await Peer(server.app).join(token="t", **claim)
        assert any(text.startswith("44") for text in refused.texts)
        assert not any(text.startswith("40") for text in refused.texts)
        assert seen == [{"token": "t"}] * 2


async def test_a_topic_policy_decides_again(server: Server) -> None:
    allowed = {"yes": True, "no": True}

    class Rooms(TopicPolicy):
        pattern = "room:{name}"

        async def can_join(self, ctx: Any, name: str) -> bool:
            return allowed[name]

    async def setup(server: Server, conn: SocketIOConnection) -> None:
        if not conn.recovered:
            await server.channels.join(conn, "room:yes")
            await server.channels.join(conn, "room:no")
            await server.channels.identify(conn, "amy")

    server.on_connect = setup
    async with server.running(policies=(Rooms,)):
        claim = await (await Peer(server.app).join()).drop()
        allowed["no"] = False
        second = await Peer(server.app).join(**claim)
        assert sorted(server.channels.local_topics()) == ["room:yes", "user:amy"]
        await server.channels.broadcast("room:no", "secret")
        await server.channels.send_to_user("amy", "hi")
        await settle()
        assert second.events == ["hi"]


@pytest.mark.parametrize("limit", [{"max_events": 10}, {"max_bytes": 200}])
async def test_a_client_that_would_miss_something_starts_afresh(
    server: Server, limit: dict[str, int]
) -> None:
    async def setup(server: Server, conn: SocketIOConnection) -> None:
        await server.channels.join(conn, "news")

    server.on_connect = setup
    async with server.running(**limit):
        first = await Peer(server.app).join()
        for n in range(30):  # it got these, so they do not count
            await server.channels.broadcast("news", n)
        await settle()
        claim = await first.drop()
        for n in range(8):
            await server.channels.broadcast("news", n)
        first = await Peer(server.app).join(**claim)
        assert first.events == list(range(8))

        claim = await first.drop()
        for n in range(20):
            await server.channels.broadcast("news", n)
        # Already given up: nothing is kept for somebody who cannot be restored.
        assert len(server.stores[0]) == 0 and not server.channels._topics
        second = await Peer(server.app).join(**claim)
        assert second.events == [] and server.log[-1] == ("connect", False)


async def join_both(server: Server, conn: SocketIOConnection) -> None:
    await server.channels.join(conn, "news")
    await server.rooms.subscribe("raw", conn.websocket)


async def test_the_number_of_absent_clients_is_limited(server: Server) -> None:
    server.on_connect = join_both
    async with server.running(max_sessions=2):
        claims = [await (await Peer(server.app).join()).drop() for _ in range(3)]
        assert len(server.stores[0]) == 2
        assert len(server.channels._topics["news"].away) == len(server.rooms._away["raw"]) == 2
        back = [(await Peer(server.app).join(**claim)).hello["pid"] == claim["pid"] for claim in claims]
        assert back == [False, True, True]


async def test_the_time_away_is_limited(server: Server) -> None:
    server.on_connect = join_both
    async with server.running(max_disconnection=0.05):
        claim = await (await Peer(server.app).join()).drop()
        async with asyncio.timeout(30):
            while len(server.stores[0]):
                await asyncio.sleep(0.02)
        assert not server.channels._topics and not server.rooms._away
        assert (await Peer(server.app).join(**claim)).hello["pid"] != claim["pid"]


async def test_the_disconnect_handler_ends_before_the_new_connect(server: Server) -> None:
    release = asyncio.Event()

    async def slow(server: Server, conn: SocketIOConnection) -> None:
        await release.wait()
        server.log.append("disconnected")

    async def setup(server: Server, conn: SocketIOConnection) -> None:
        if not conn.recovered:
            await server.channels.join(conn, "news")
            await server.rooms.subscribe("raw", conn.websocket)

    server.on_connect, server.on_disconnect = setup, slow
    async with server.running():
        first = await Peer(server.app).join()
        first.disconnect(1006)
        await settle()
        await server.channels.broadcast("news", "topic")  # it is not out of its rooms yet
        await server.rooms.broadcast("raw", '42["raw","group"]')
        second = await Peer(server.app).join(**first.claim)
        assert not [t for t in second.texts if t.startswith("40")]
        release.set()
        await settle()
        assert sorted(second.events) == ["group", "topic"]
        assert server.log == [("connect", False), "disconnect", "disconnected", ("connect", True)]
        server.on_disconnect = None


async def test_a_client_that_is_lost_again_while_it_comes_back(server: Server) -> None:
    release = asyncio.Event()

    async def slow(server: Server, conn: SocketIOConnection) -> None:
        await release.wait()

    server.on_disconnect = slow
    async with server.running():
        first = await Peer(server.app).join()
        first.disconnect(1006)
        await settle()
        await server.conn.emit("n", 1)
        second = await Peer(server.app).join(**first.claim)
        second.disconnect(1006)
        await settle()
        release.set()
        await settle()
        assert second.task.done()
        third = await Peer(server.app).join(**first.claim)
        assert third.events == [1] and server.log[-1] == ("connect", True)


async def test_a_missed_heartbeat_counts_as_a_lost_connection(server: Server) -> None:
    @socketio_controller("/sio/", recovery=SocketIORecovery(), ping_interval_ms=10, ping_timeout_ms=10)
    class Gateway:
        @on_socketio_event("connect")
        async def hello(self, conn: SocketIOConnection) -> None:
            server.log.append(conn.recovered)

    @module(controllers=[Gateway])
    class AppModule: ...

    app = LaurenFactory.create(AppModule)
    await app.startup()
    first = await Peer(app).join()
    await asyncio.wait({first.task}, timeout=10)
    assert first.close_frames == [1001]
    await Peer(app).join(**first.claim)
    assert server.log == [False, True]
    await app.shutdown()


async def test_a_cancelled_connection_and_a_shutdown_leave_nothing(server: Server) -> None:
    async def setup(server: Server, conn: SocketIOConnection) -> None:
        await server.channels.join(conn, "news")

    server.on_connect = setup
    async with server.running():
        cancelled = await Peer(server.app).join()
        cancelled.task.cancel()
        await settle()
        assert len(server.stores[0]) == 0 and not server.channels._topics
        await (await Peer(server.app).join()).drop()
        assert len(server.stores[0]) == 1
        connected = await Peer(server.app).join()
    # ``running`` checks that nothing is left.
    assert connected.close_frames and not [t for t in connected.texts if t.startswith("41")]
    assert (await Peer(server.app).join(**connected.claim)).hello["pid"] != connected.hello["pid"]


async def test_a_slow_consumer_that_lost_messages_starts_afresh(server: Server) -> None:
    async def setup(server: Server, conn: SocketIOConnection) -> None:
        await server.channels.join(conn, "news")

    server.on_connect = setup
    async with server.running(channel_options={"outbox_size": 2, "slow_consumer": "close"}):
        first = await Peer(server.app).join()
        hold = server.conn._member.session.ws._send_lock
        await hold.acquire()  # the client does not read
        for n in range(5):
            await server.channels.broadcast("news", n)
        hold.release()
        await settle()
        assert "41" in first.texts  # the server ended it, on a transport that stays
        await first.drop()
        assert len(server.stores[0]) == 0


async def test_presence_ends_with_the_connection(server: Server) -> None:
    async def setup(server: Server, conn: SocketIOConnection) -> None:
        await server.channels.join(conn, "news")
        await server.channels.presence.track(conn, "news", key="amy")

    server.on_connect = setup
    async with server.running(channel_options=None):
        claim = await (await Peer(server.app).join()).drop()
        assert await server.channels.presence.list("news") == {}
        await Peer(server.app).join(**claim)
        assert list(await server.channels.presence.list("news")) == ["amy"]


async def test_without_the_option_nothing_changes(server: Server) -> None:
    @socketio_controller("/sio/")
    class Gateway:
        @on_socketio_event("connect")
        async def hello(self, conn: SocketIOConnection) -> None:
            server.log.append(conn.recovered)
            await conn.emit("n", 1)

    @module(controllers=[Gateway])
    class AppModule: ...

    app = LaurenFactory.create(AppModule)
    peer = Peer(app)
    await settle()
    peer.prefix = ""
    assert list(peer.hello) == ["sid"]
    assert peer.raw_events == [["n", 1]]
    assert server.log == [False]
    peer.disconnect()
    await settle()


async def test_an_absent_client_keeps_no_connection_scope(server: Server) -> None:
    async with server.running(with_channels=False):
        await (await Peer(server.app).join()).drop()
        server.conns.clear()
        server.conn = None
        gc.collect()
        assert len(server.stores[0]) == 1
        sockets = [
            o
            for o in gc.get_objects()
            if issubclass(type(o), WebSocket)
            and o._scope.get("path") == "/sio/"  # no ``__class__`` of a proxy runs
        ]
        assert len(sockets) <= 2  # the transport and the namespace's own, which hold its state


@pytest.mark.parametrize(
    "options",
    [{"max_disconnection": 0}, {"max_disconnection": float("inf")}, {"max_events": 1.5}, {"max_bytes": True}],
)
def test_the_limits_are_validated(options: dict[str, Any]) -> None:
    with pytest.raises(DecoratorUsageError, match=next(iter(options))):
        SocketIORecovery(**options)


def test_the_option_must_be_a_recovery() -> None:
    with pytest.raises(DecoratorUsageError, match="SocketIORecovery"):
        socketio_controller("/sio/", recovery=True)(type("Gateway", (), {}))  # type: ignore[arg-type]

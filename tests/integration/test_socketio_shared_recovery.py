"""``SocketIORecovery(shared=True)``: a client that lost its connection comes back to another worker."""

from __future__ import annotations

import asyncio
import json
import logging
import random
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

import pytest

from lauren import BroadcastGroup, LaurenFactory, WebSocketDisconnect, module, use_guards
from lauren import _socketio_handover as handover
from lauren.channels import (
    ChannelMessage,
    Channels,
    ChannelsModule,
    HistoryConfig,
    InMemoryPubSub,
    TopicPolicy,
)
from lauren.exceptions import DecoratorUsageError, LifecycleViolationError, StartupError
from lauren.socketio import (
    SocketIOConnection,
    SocketIOError,
    SocketIORecovery,
    on_socketio_event,
    socketio_controller,
)
from lauren.stores import MemoryStore, StoresModule

from .test_socketio_recovery import Peer, settle

Hook = Callable[["Worker", SocketIOConnection], Awaitable[None]]


async def nothing(worker: Worker, conn: SocketIOConnection) -> None: ...


class Worker:
    """One app; several with linked backends behave like the workers of one."""

    def __init__(self, name: str, pubsub: Any, log: list[Any], **options: Any) -> None:
        self.name = name
        self.pubsub = pubsub
        self.conn: Any = None
        self.on_connect: Hook = options.pop("on_connect", nothing)
        self.on_disconnect: Hook = options.pop("on_disconnect", nothing)
        #: Exists in this process only.
        self.rooms = BroadcastGroup()
        guards = options.pop("guards", ())
        history = options.pop("history", None)
        policies = options.pop("policies", [])
        namespace = options.pop("namespace", "/")
        imports = options.pop("imports", [])
        worker = self

        @use_guards(*guards)
        @socketio_controller(
            "/sio/", namespace=namespace, recovery=SocketIORecovery(**{"shared": True, **options})
        )
        class Gateway:
            @on_socketio_event("connect")
            async def hello(self, conn: SocketIOConnection) -> None:
                worker.conn = conn
                log.append((name, "connect", conn.recovered))
                await worker.on_connect(worker, conn)

            @on_socketio_event("disconnect")
            async def bye(self, conn: SocketIOConnection) -> None:
                await worker.on_disconnect(worker, conn)
                log.append((name, "disconnect"))

        channels = ChannelsModule.for_root(pubsub=pubsub, history=history, policies=policies)

        @module(controllers=[Gateway], imports=[channels, *imports])
        class AppModule: ...

        self.app = LaurenFactory.create(AppModule)
        (gateway,) = self.app._ws_gateways.values()
        self.store = gateway.protocol.store

    async def start(self) -> None:
        await self.app.startup()
        self.channels: Any = await self.app.container.resolve(Channels)

    @property
    def handover(self) -> Any:
        return self.store.handover

    @property
    def away(self) -> int:
        return sum(len(topic.away) for topic in self.channels._topics.values())


class Cluster:
    def __init__(self) -> None:
        self.log: list[Any] = []

    @asynccontextmanager
    async def running(self, nodes: Any = None, **options: Any) -> AsyncIterator[list[Worker]]:
        nodes = nodes or InMemoryPubSub.cluster(2)
        workers = [Worker("abc"[n], node, self.log, **options) for n, node in enumerate(nodes)]
        for worker in workers:
            await worker.start()
        try:
            yield workers
            await settle()
            for worker in workers:
                assert worker.away == len(worker.store._away) == len(worker.handover._fetching) == 0
                assert not worker.handover._open and not worker.handover._unsent
        finally:
            for worker in workers:
                await worker.app.shutdown()
                assert not worker.store.known


@pytest.fixture
def cluster() -> Cluster:
    return Cluster()


async def join_news(worker: Worker, conn: SocketIOConnection) -> None:
    if not conn.recovered:
        conn.websocket.state.set("name", "amy")
        await worker.channels.join(conn, "news")


def start(worker: Worker, **auth: Any) -> Peer:
    """A client that connects, without waiting for it."""
    peer = Peer(worker.app)
    peer.prefix = ""
    peer.send("40" + json.dumps(auth))
    return peer


async def leave(*peers: Peer) -> None:
    for peer in peers:
        peer.send(f"41{peer.prefix}")
        await settle()
        peer.disconnect()
        await asyncio.wait({peer.task}, timeout=5)


async def test_a_client_comes_back_to_another_worker(cluster: Cluster) -> None:
    async def connected(worker: Worker, conn: SocketIOConnection) -> None:
        await join_news(worker, conn)
        await conn.emit("greeting", f"from {worker.name}")

    async with cluster.running(on_connect=connected) as (a, b):
        first = await Peer(a.app).join()
        await b.channels.broadcast("news", "before")
        await settle()
        assert first.events == ["from a", "before"]
        claim = await first.drop()
        old = a.conn
        await a.channels.broadcast("news", 1)
        await b.channels.broadcast("news", 2)
        await settle()
        await old.emit("direct", 3)
        await old.emit("binary", b"\x01\x02")

        second = await Peer(b.app).join(**claim)

        assert second.events == [1, 2, 3, {"_placeholder": True, "num": 0}, "from b"]
        assert [m["bytes"] for m in second.sent if m.get("bytes")] == [b"\x01\x02"]
        assert second.hello == first.hello  # what makes the official client say ``recovered``
        assert b.conn.websocket.state.get("name") == "amy"
        assert cluster.log == [("a", "connect", False), ("a", "disconnect"), ("b", "connect", True)]
        assert not a.store.known and a.away == 0
        with pytest.raises(SocketIOError):
            await old.emit("direct", "through the old connection")
        await a.channels.broadcast("news", "after")
        await b.channels.broadcast("news", "after")
        await settle()
        assert second.events[5:] == ["after", "after"]
        await leave(second)


async def test_a_client_goes_on_and_back(cluster: Cluster) -> None:
    async with cluster.running(InMemoryPubSub.cluster(3), on_connect=join_news) as (a, b, c):
        peer = await Peer(a.app).join()
        for n, worker in enumerate([b, c, c, a, c, b, a, a]):
            claim = await peer.drop()
            await a.channels.broadcast("news", n)
            await settle()
            peer = await Peer(worker.app).join(**claim)
            assert peer.events == [n]
        assert [entry for entry in cluster.log if entry[1] == "connect"][1:] == [
            (name, "connect", True) for name in "bccacbaa"
        ]
        await leave(peer)


async def test_the_old_worker_thinks_it_is_still_connected(cluster: Cluster) -> None:
    release = asyncio.Event()

    async def disconnected(worker: Worker, conn: SocketIOConnection) -> None:
        await conn.emit("news", "from the disconnect handler")
        await release.wait()
        conn.websocket.state.set("name", "changed")

    async def connected(worker: Worker, conn: SocketIOConnection) -> None:
        await join_news(worker, conn)
        cluster.log.append(conn.websocket.state.get("name"))

    async with cluster.running(on_connect=connected, on_disconnect=disconnected) as (a, b):
        first = await Peer(a.app).join()
        await a.channels.broadcast("news", "got it")
        await settle()
        claim = first.claim
        await a.channels.broadcast("news", "lost on the way")
        await settle()

        second = start(b, **claim)
        await settle()
        assert ("b", "connect", True) not in cluster.log  # waits for the handler
        await b.channels.broadcast("news", "meanwhile")
        await settle()
        release.set()
        await settle()

        assert first.task.done() and first.close_frames == [1001]
        assert second.events == ["lost on the way", "from the disconnect handler", "meanwhile"]
        assert cluster.log == [
            ("a", "connect", False),
            "amy",
            ("a", "disconnect"),
            ("b", "connect", True),
            "changed",
        ]
        await leave(second)


async def test_a_half_open_connection_on_the_same_worker(cluster: Cluster) -> None:
    async with cluster.running(on_connect=join_news) as (a, _):
        first = await Peer(a.app).join()
        await a.channels.broadcast("news", 1)
        await settle()
        second = await Peer(a.app).join(pid=first.hello["pid"])
        assert second.events == [1] and first.task.done()
        assert cluster.log == [("a", "connect", False), ("a", "disconnect"), ("a", "connect", True)]
        await leave(second)


async def test_two_workers_cannot_both_have_it(cluster: Cluster) -> None:
    async with cluster.running(InMemoryPubSub.cluster(3), on_connect=join_news) as (a, b, c):
        claim = await (await Peer(a.app).join()).drop()
        await a.channels.broadcast("news", 1)
        peers = [start(worker, **claim) for worker in (b, c, b)]
        await settle()
        assert sorted(peer.events for peer in peers) == [[], [], [1]]
        assert [entry[2] for entry in cluster.log if entry[1] == "connect"].count(True) == 1
        await leave(*peers)


async def test_somebody_else_cannot_take_it(cluster: Cluster) -> None:
    async with cluster.running(on_connect=join_news) as (a, b):
        cookie = {"cookie": "session=amy"}
        first = await Peer(a.app, cookie).join(token="amy")
        claim = first.claim
        for headers, auth in ((cookie, "eve"), ({"cookie": "session=eve"}, "amy"), ({}, "amy")):
            thief = await Peer(b.app, headers).join(token=auth, **claim)
            assert thief.hello["pid"] != claim["pid"]
            await leave(thief)
        assert not first.task.done()  # and its connection is not disturbed
        await first.drop()
        second = await Peer(b.app, cookie).join(token="amy", **claim)
        assert second.hello == first.hello
        await leave(second)


def published(nodes: list[InMemoryPubSub]) -> list[Any]:
    """What the nodes tell each other about recovery from now on."""
    messages: list[Any] = []
    for node in nodes:
        publish = node.publish

        async def record(message: Any, publish: Any = publish) -> str:
            if message.topic.startswith("$sio:"):
                messages.append(message)
            return str(await publish(message))

        node.publish = record  # type: ignore[method-assign]
    return messages


NAME, SECRET = "n" * 16, "s" * 32


async def test_a_made_up_id_costs_one_small_message(cluster: Cluster) -> None:
    nodes = InMemoryPubSub.cluster(2)
    async with cluster.running(nodes, ask_timeout=0.05) as (_, b):
        messages = published(nodes)
        malformed: list[Any] = [
            SECRET,
            f"{NAME}{SECRET}",
            f"{NAME}.{SECRET}\n",
            f"{NAME}.{SECRET}x",
            f"news:{NAME[5:]}.{SECRET}",
            f"{'é' * 16}.{SECRET}",
            f".{SECRET}",
            f"{b.handover.name}.{SECRET}",
            {"pid": 1},
            7,
            None,
        ]
        for pid in malformed:
            peer = await Peer(b.app).join(pid=pid, offset="x")
            assert peer.hello["pid"] != pid
            await leave(peer)
        assert messages == []

        peer = start(b, pid=f"{NAME}.{SECRET}", offset="x" * 100_000)
        await asyncio.sleep(0.2)
        await settle()
        assert peer.hello["pid"] != f"{NAME}.{SECRET}"
        (message,) = messages
        assert message.topic == f"$sio:{NAME}" and len(message.data) < 500
        await leave(peer)


async def test_a_flood_of_made_up_ids_keeps_few_waits_open(
    cluster: Cluster, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(handover, "_MAX_WAITING", 3)
    nodes = InMemoryPubSub.cluster(2)
    async with cluster.running(nodes, ask_timeout=60.0) as (_, b):
        messages = published(nodes)
        peers = [start(b, pid=f"{NAME}.{n:032}") for n in range(3)]
        await settle()
        assert len(b.handover._fetching) == 3 and len(messages) == 3
        for n in range(3, 10):
            late = await Peer(b.app).join(pid=f"{NAME}.{n:032}")
            assert late.hello  # connected at once, as new
            await leave(late)
        assert len(b.handover._fetching) == 3 and len(messages) == 3
        for question in list(b.handover._open.values()):
            question.set_result({})
        await settle()
        assert not b.handover._fetching
        await leave(*peers)


async def test_only_the_answer_to_an_open_question_counts(cluster: Cluster) -> None:
    async with cluster.running(on_connect=join_news) as (a, b):
        me = b.handover.name
        for body in (
            {"op": "answer", "id": "unknown", "worker": NAME, "topics": []},
            {"op": "answer", "id": ["list"]},
            {"op": "answer"},
            {"op": "ask", "to": "../elsewhere", "id": "1", "at": "/sio/"},
            {"op": "ask", "to": NAME, "id": "1", "at": "unknown"},
            {"op": "take", "to": NAME, "id": "1", "at": "/sio/", "pid": [], "who": "zz", "offset": 1},
        ):
            await a.handover._send(me, **body)
        for data in (b"[]", b"1", b'"text"', b"{", b"\xff"):
            await a.pubsub.publish(ChannelMessage(topic=f"$sio:{me}", event=None, data=data, origin_node="x"))
        await settle()

        # Every answer comes twice, and again later.
        send, sent = a.handover._send, []

        async def twice(worker: str, /, **body: Any) -> None:
            sent.append((worker, body))
            await send(worker, **body)
            await send(worker, **body)

        a.handover._send = twice
        claim = await (await Peer(a.app).join()).drop()
        await a.channels.broadcast("news", 1)
        second = await Peer(b.app).join(**claim)
        assert second.events == [1]
        assert [body["op"] for _, body in sent] == ["answer", "answer"]
        for worker, body in sent:
            await send(worker, **body)
        await settle()
        assert second.events == [1] and list(b.store.known) == [claim["pid"]]
        await leave(second)


async def test_the_old_worker_is_gone(cluster: Cluster) -> None:
    async with cluster.running(ask_timeout=0.05) as (a, b):
        claim = await (await Peer(a.app).join()).drop()
        await a.app.shutdown()
        peer = await Peer(b.app).join(**claim)
        await asyncio.sleep(0.2)
        await settle()
        assert peer.hello["pid"] != claim["pid"]
        assert cluster.log[-1] == ("b", "connect", False)
        await leave(peer)


@pytest.mark.parametrize("failure", ["down", "slow"])
@pytest.mark.parametrize("when", [0, 1, 2, 3], ids=["ask", "topics", "take", "session"])
async def test_the_backend_fails(cluster: Cluster, failure: str, when: int) -> None:
    nodes = InMemoryPubSub.cluster(2)
    async with cluster.running(nodes, ask_timeout=0.05, on_connect=join_news) as (a, b):
        claim = await (await Peer(a.app).join()).drop()
        count = 0
        never = asyncio.Event()
        for node in nodes:
            publish = node.publish

            async def failing(message: Any, publish: Any = publish) -> str:
                nonlocal count
                count += message.topic.startswith("$sio:")
                if message.topic.startswith("$sio:") and count == when + 1:
                    if failure == "down":
                        raise ConnectionError("backend down")
                    await never.wait()
                return str(await publish(message))

            node.publish = failing  # type: ignore[method-assign]
        # The second step may take as long as a ``disconnect`` handler.
        handover_wait, handover._OLD_CONNECTION_WAIT = handover._OLD_CONNECTION_WAIT, 0.05
        try:
            peer = await Peer(b.app).join(**claim)
            await asyncio.sleep(0.4)
            await settle()
        finally:
            handover._OLD_CONNECTION_WAIT = handover_wait
        assert peer.hello["pid"] != claim["pid"]
        assert cluster.log[-1] == ("b", "connect", False)
        assert b.away == 0
        never.set()
        await settle()
        await leave(peer)
        a.store.clear()


async def test_a_slow_disconnect_handler_does_not_hold_up_the_client_for_ever(
    cluster: Cluster, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(handover, "_OLD_CONNECTION_WAIT", 0.05)
    release = asyncio.Event()

    async def disconnected(worker: Worker, conn: SocketIOConnection) -> None:
        await release.wait()

    async with cluster.running(on_disconnect=disconnected) as (a, b):
        first = await Peer(a.app).join()
        second = await Peer(b.app).join(**first.claim)
        await asyncio.sleep(0.2)
        await settle()
        assert second.hello["pid"] != first.hello["pid"]
        release.set()
        await settle()
        await leave(second)


class Unknown:
    pass


@pytest.mark.parametrize(
    ("value", "moves"),
    [
        ({"a": [1, 2.5, None, "é"]}, True),
        ((1, 2), False),
        ({1: "integer key"}, False),
        (b"bytes", False),
        (Unknown(), False),
        ("x" * 1000, False),
    ],
    ids=["json", "tuple", "keys", "bytes", "object", "too large"],
)
async def test_the_state_goes_along_unchanged_or_not_at_all(
    cluster: Cluster, value: Any, moves: bool, caplog: pytest.LogCaptureFixture
) -> None:
    async def connected(worker: Worker, conn: SocketIOConnection) -> None:
        if not conn.recovered and worker.name == "a":
            conn.websocket.state.set("cart", value)

    async with cluster.running(on_connect=connected, max_bytes=500) as (a, b):
        claim = await (await Peer(a.app).join()).drop()
        with caplog.at_level(logging.WARNING, logger="lauren"):
            second = await Peer(b.app).join(**claim)
        assert b.conn.recovered is moves
        assert b.conn.websocket.state.get("cart", None) == (value if moves else None)
        warnings = [r.getMessage() for r in caplog.records if "connects as new" in r.getMessage()]
        assert len(warnings) == (not moves)
        assert moves or isinstance(value, str) or "'cart'" in warnings[0]
        await leave(second)


async def test_what_a_guard_sets_again_needs_no_json(cluster: Cluster) -> None:
    class Login:
        async def can_activate(self, ctx: Any) -> bool:
            ctx.request.state.set("user", Unknown())
            return True

    async with cluster.running(guards=(Login,)) as (a, b):
        claim = await (await Peer(a.app).join()).drop()
        second = await Peer(b.app).join(**claim)
        assert b.conn.recovered and isinstance(b.conn.websocket.state.get("user"), Unknown)
        await leave(second)


async def test_rooms_of_one_process_stay_behind(cluster: Cluster, caplog: pytest.LogCaptureFixture) -> None:
    async def connected(worker: Worker, conn: SocketIOConnection) -> None:
        if not conn.recovered:
            await worker.channels.join(conn, "news")
            await worker.rooms.subscribe("local", conn)

    async with cluster.running(on_connect=connected) as (a, b):
        for _ in range(2):
            claim = await (await Peer(a.app).join()).drop()
            second = await Peer(b.app).join(**claim)
            assert b.conn.recovered
            assert b.channels.local_count("news") == 1 and b.rooms.groups() == []
            assert not a.rooms._away and not a.rooms._members
            await leave(second)
        warnings = [r for r in caplog.records if "BroadcastGroup rooms" in r.getMessage()]
        assert len(warnings) == 1


async def test_identity_and_policies(cluster: Cluster) -> None:
    allowed = {"yes", "no"}

    class Rooms(TopicPolicy):
        pattern = "room:{name}"

        async def can_join(self, ctx: Any, name: str) -> bool:
            return name in allowed

    async def connected(worker: Worker, conn: SocketIOConnection) -> None:
        if not conn.recovered:
            await worker.channels.identify(conn, "amy")
            await worker.channels.join(conn, "room:yes")
            await worker.channels.join(conn, "room:no")

    async with cluster.running(on_connect=connected, policies=[Rooms]) as (a, b):
        claim = await (await Peer(a.app).join()).drop()
        allowed.remove("no")
        second = await Peer(b.app).join(**claim)
        assert b.channels.local_topics() == ["room:yes", "user:amy"]
        await a.channels.send_to_user("amy", "hello")
        await settle()
        assert second.events == ["hello"]
        await leave(second)
        assert b.channels.local_topics() == []


async def test_too_much_was_missed(cluster: Cluster) -> None:
    async with cluster.running(on_connect=join_news, max_events=5) as (a, b):
        claim = await (await Peer(a.app).join()).drop()
        for n in range(6):
            await b.channels.broadcast("news", n)
        await settle()
        second = await Peer(b.app).join(**claim)
        assert not b.conn.recovered and second.events == []
        await leave(second)


async def test_namespaces_do_not_mix(cluster: Cluster) -> None:
    async with cluster.running(namespace="/admin", ask_timeout=0.05) as (a, b):
        claim = await (await Peer(a.app).join("/admin,")).drop()
        b.store.key = "/another path"  # the id belongs to one namespace of one path
        second = await Peer(b.app).join("/admin,", **claim)
        await asyncio.sleep(0.2)
        await settle()
        assert not b.conn.recovered
        await leave(second)
        a.store.clear()


class LaggyPubSub(InMemoryPubSub):
    """Everything takes a while, but every subscription sees one order."""

    rng = random.Random(0)

    async def lag(self, *turns: int) -> None:
        for _ in range(self.rng.choice(turns or (0, 0, 1, 3, 10, 40))):
            await asyncio.sleep(0)

    async def publish(self, message: Any) -> str:
        await self.lag()
        message_id = await super().publish(message)
        await self.lag()
        return message_id

    async def publish_retained(self, message: Any, history: Any) -> str:
        await self.lag()
        message_id = await super().publish_retained(message, history)
        await self.lag()
        return message_id

    def subscribe(self, *topics: str, patterns: Any = ()) -> Any:
        subscription = super().subscribe(*topics, patterns=patterns)
        take, lag = type(subscription).__anext__, self.lag

        class Laggy(type(subscription)):  # type: ignore[misc]
            async def __anext__(self) -> Any:
                message = await take(self)
                await lag(*[0] * 15, 20)  # on average less than the time between two messages
                return message

        subscription.__class__ = Laggy
        return subscription


class SharedStore(MemoryStore):
    """One store for several workers, as a server would be; ``hook`` runs before each call."""

    def __init__(self, hook: Callable[[str], Awaitable[None]]) -> None:
        super().__init__(max_entries=20_000)
        self.hook = hook
        #: The names of the calls.
        self.calls: list[str] = []

    async def _called(self, name: str) -> None:
        self.calls.append(name)
        await self.hook(name)

    async def get(self, key: str) -> bytes | None:
        await self._called("get")
        return await super().get(key)

    async def set(self, key: str, value: bytes, *, ttl: float | None = None) -> None:
        await self._called("set")
        await super().set(key, value, ttl=ttl)

    async def delete_if_equal(self, key: str, expected: bytes) -> bool:
        await self._called("delete_if_equal")
        return await super().delete_if_equal(key, expected)


@pytest.mark.parametrize("mode", ["plain", "history", "restarts"])
@pytest.mark.parametrize("seed", range(5))
async def test_every_event_arrives_once_and_in_order(cluster: Cluster, seed: int, mode: str) -> None:
    """Three workers broadcast to two rooms, and one emits, while three clients move about.

    With ``restarts``, workers are also stopped and replaced all the time.
    """
    history = None if mode == "plain" else {"*": HistoryConfig(size=10 if mode == "history" else 5000)}
    conns: dict[int, SocketIOConnection] = {}

    async def connected(worker: Worker, conn: SocketIOConnection) -> None:
        conns[conn.auth["client"]] = conn
        if not conn.recovered:
            await worker.channels.join(conn, "one")
            await worker.channels.join(conn, "two")

    LaggyPubSub.rng = rng = random.Random(seed)
    # Beyond the default limits, some returns would rightly be new connections: this is about the others.
    options: dict[str, Any] = {"on_connect": connected, "history": history}
    options |= {"ask_timeout": 60.0, "max_events": 5000, "max_bytes": 10_000_000}
    nodes = LaggyPubSub.cluster(100)
    if mode == "restarts":
        entries = SharedStore(lambda name: nodes[0].lag())
        options |= {"store": "default", "save_timeout": 60.0}
        options["imports"] = [StoresModule.for_root(default=entries)]
    async with cluster.running(nodes[:3], **options) as workers:
        roaming = True

        async def pause(turns: int) -> None:
            for _ in range(rng.randrange(turns)):
                await asyncio.sleep(0)

        async def talk(worker: Worker, topic: str) -> list[Any]:
            sent: list[Any] = []
            while roaming:
                event = [worker.name, topic, len(sent)]
                try:
                    await worker.channels.broadcast(topic, event)
                except (RuntimeError, LifecycleViolationError):
                    break  # the worker was stopped
                sent.append(event)
                await pause(60)
            return sent

        async def emit(client: int) -> list[Any]:
            sent: list[Any] = []
            while roaming:
                event = ["emit", "", len(sent)]
                try:
                    await conns[client].emit("direct", event)
                    sent.append(event)  # accepted: the client gets it, on whichever worker
                except (SocketIOError, WebSocketDisconnect):
                    pass
                await pause(60)
            return sent

        async def arrive(client: int, claim: dict[str, Any]) -> Peer:
            while True:
                following = start(rng.choice(workers), client=client, **claim)
                async with asyncio.timeout(100):
                    while not following.texts[1:] and not following.task.done():
                        await asyncio.sleep(0)
                if following.texts[1:]:
                    return following
                await asyncio.sleep(0)  # that worker is shutting down

        async def roam(client: int, peer: Peer) -> tuple[Peer, list[Any]]:
            received: list[Any] = []
            for _ in range(10):
                await pause(400)
                claim, half_open = peer.claim, rng.random() < 0.4
                # What is sent from now on does not reach it, and neither did the last ones.
                got = len(peer.raw_events) - rng.choice((0, 0, 1, 5))
                if 0 < got < len(peer.raw_events):
                    claim["offset"] = peer.raw_events[got - 1][-1]
                received += peer.events[:got] if got > 0 else peer.events
                if not half_open:
                    peer.disconnect(1006)
                following = await arrive(client, claim)
                assert following.hello["pid"] == claim["pid"], cluster.log
                if not following.raw_events:
                    await settle()
                peer = following
            return peer, received

        async def restart() -> None:
            """Replace one worker after the other, as a rolling deploy does."""
            stopping = set()
            for number, node in enumerate(nodes[3:]):
                await pause(1500)
                if not roaming:
                    break
                new = Worker(f"{'abc'[number % 3]}{number}", node, cluster.log, **options)
                await new.start()
                talks.extend(asyncio.create_task(talk(new, topic)) for topic in ("one", "two"))
                old, workers[number % 3] = workers[number % 3], new
                stopping.add(asyncio.create_task(old.app.shutdown()))
            await asyncio.gather(*stopping)

        first = [await Peer(workers[n].app).join(client=n) for n in range(3)]
        emits = [asyncio.create_task(emit(n)) for n in range(3)]
        talks = [asyncio.create_task(talk(w, topic)) for w in workers for topic in ("one", "two")]
        last: list[Peer] = []
        restarts = asyncio.create_task(restart()) if mode == "restarts" else None
        try:
            stays = await asyncio.gather(*(roam(n, peer) for n, peer in enumerate(first)))
        finally:
            roaming = False
            if restarts is not None:
                await restarts
            rooms, direct = await asyncio.gather(*talks), await asyncio.gather(*emits)
        await settle()
        await settle()
        for n, (peer, received) in enumerate(stays):
            received += peer.events
            if peer.task.done():  # its worker was stopped at the end
                peer = await arrive(n, peer.claim)
                await settle()
                received += peer.events
                last.append(peer)
            for sent in filter(None, (*rooms, direct[n])):
                assert [event for event in received if event[:2] == sent[0][:2]] == sent
            assert len(received) == sum(map(len, rooms)) + len(direct[n])
        await leave(*last, *(peer for peer, _ in stays))


async def test_several_clients_return_at_once(cluster: Cluster) -> None:
    async with cluster.running(on_connect=join_news) as (a, b):
        claims = [await (await Peer(a.app).join()).drop() for _ in range(5)]
        await a.channels.broadcast("news", 1)
        peers = [start(b, **claim) for claim in claims for _ in range(2)]  # each of them twice
        await settle()
        assert [sum(p.hello["pid"] == c["pid"] for p in peers) for c in claims] == [1] * 5
        assert b.channels.local_count("news") == 10
        await b.channels.broadcast("news", 2)
        await settle()
        restored = {claim["pid"] for claim in claims}
        assert [p.events for p in peers if p.hello["pid"] in restored] == [[1, 2]] * 5
        await leave(*peers)


async def test_a_client_is_still_excluded_while_it_moves(cluster: Cluster) -> None:
    release = asyncio.Event()

    async def disconnected(worker: Worker, conn: SocketIOConnection) -> None:
        await release.wait()

    async with cluster.running(on_connect=join_news, on_disconnect=disconnected) as (a, b):
        first = await Peer(a.app).join()
        old = a.conn.websocket.connection_id
        second = start(b, **first.claim)
        await settle()
        await b.channels.broadcast("news", "its own", exclude=old)
        await b.channels.broadcast("news", "another")
        release.set()
        await settle()
        assert second.events == ["another"]
        await leave(second)


def test_it_needs_connected_workers() -> None:
    @socketio_controller("/sio/", recovery=SocketIORecovery(shared=True))
    class Gateway: ...

    for imports in ([], [ChannelsModule.for_root()]):
        app_module = module(controllers=[Gateway], imports=imports)(type("AppModule", (), {}))
        with pytest.raises(StartupError, match="ChannelsModule.for_root"):
            LaurenFactory.create(app_module)
    with pytest.raises(DecoratorUsageError, match="ask_timeout"):
        SocketIORecovery(shared=True, ask_timeout=0)

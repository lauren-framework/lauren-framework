"""Shared recovery when something goes wrong on the way to another worker: a plain new connection, nothing left over.

``cluster.running()`` checks at its end that no worker keeps a client, a question or a room of one.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from lauren import BroadcastGroup, LaurenFactory, WebSocket, module, on_connect, ws_controller
from lauren.channels import ChannelMessage, Channels, ChannelsModule, InMemoryPubSub
from lauren.socketio import (
    SocketIOConnection,
    SocketIOError,
    SocketIORecovery,
    on_socketio_event,
    socketio_controller,
)

from .test_socketio_deploy_recovery import SharedStore, at_once, joined, saving, warnings
from .test_socketio_recovery import Peer, SlowPeer, settle
from .test_socketio_shared_recovery import Cluster, Worker, join_news, leave, start
from .test_ws_closed_event import Connection


@pytest.fixture
def cluster() -> Cluster:
    return Cluster()


def before(worker: Worker, name: str, action: Callable[[], Awaitable[None]]) -> None:
    """Run ``action`` once, right before the worker's handover does step ``name``."""
    step, done = getattr(worker.handover, name), False

    async def with_action(*args: Any) -> Any:
        nonlocal done
        if not done:
            done = True
            await action()
        return await step(*args)

    setattr(worker.handover, name, with_action)


async def is_new(worker: Worker, claim: dict[str, Any]) -> None:
    """The client connects as a new one, and the next connection of it works as ever."""
    peer = start(worker, **claim)
    await joined(peer)
    assert peer.hello["pid"] != claim["pid"] and not worker.conn.recovered
    assert peer.events == []
    await worker.channels.broadcast("news", "new")
    await settle()
    assert peer.events == ["new"]
    await leave(peer)


async def test_messages_that_may_be_missing_make_it_a_new_connection(cluster: Cluster) -> None:
    """The subscription of the new worker broke while the session was on its way."""
    async with cluster.running(on_connect=join_news) as (a, b):
        claim = await (await Peer(a.app).join()).drop()

        async def breaks() -> None:
            old = b.channels._subscription
            await old.aclose()
            async with asyncio.timeout(5):
                while b.channels._subscription in (None, old):
                    await asyncio.sleep(0.01)

        before(b, "unpack", breaks)
        await is_new(b, claim)


@pytest.mark.parametrize("missed, meanwhile", [(0, 6), (3, 3)])
async def test_more_than_may_be_kept_arrives_during_the_move(
    cluster: Cluster, missed: int, meanwhile: int
) -> None:
    async with cluster.running(on_connect=join_news, max_events=5) as (a, b):
        claim = await (await Peer(a.app).join()).drop()
        for n in range(missed):
            await a.channels.broadcast("news", n)

        async def crowd() -> None:
            for n in range(meanwhile):
                await b.channels.broadcast("news", n)

        before(b, "unpack", crowd)
        await is_new(b, claim)


async def test_more_than_may_be_kept_arrives_before_the_old_worker_answers(cluster: Cluster) -> None:
    async with cluster.running(on_connect=join_news, max_events=5) as (a, b):
        claim = await (await Peer(a.app).join()).drop()

        async def crowd() -> None:
            for n in range(6):
                await a.channels.broadcast("news", n)

        before(a, "_settled", crowd)
        await is_new(b, claim)


async def test_a_worker_that_cannot_listen_for_the_client_does_not_take_it(
    cluster: Cluster, caplog: pytest.LogCaptureFixture
) -> None:
    """Another worker would ask in vain for a client nobody admits to have."""
    async with cluster.running(on_connect=join_news) as (a, b):
        claim = await (await Peer(a.app).join()).drop()
        sync = b.channels._sync_interest

        async def fails(topic: str) -> None:
            if topic == f"$sio:{a.handover.name}":
                raise ConnectionError("cannot subscribe")
            await sync(topic)

        b.channels._sync_interest = fails
        await is_new(b, claim)
        assert b.handover._adopted == {}
        assert "could not get a client" in warnings(caplog)[0]
        del b.channels._sync_interest


async def test_who_gives_up_during_the_takeover_leaves_nothing_behind(cluster: Cluster) -> None:
    """The old connection still ends when the new one goes away again."""
    release = asyncio.Event()

    async def slow(worker: Worker, conn: SocketIOConnection) -> None:
        await release.wait()

    async with cluster.running(on_connect=join_news, on_disconnect=slow) as (a, _):
        first = await Peer(a.app).join()
        second = start(a, **first.claim)
        await settle()
        assert first.close_frames == [1001] and not second.texts[1:]
        second.task.cancel()
        await asyncio.wait({second.task}, timeout=5)
        await settle()
        assert not a.store.known and a.away == 0
        release.set()
        await asyncio.wait({first.task}, timeout=5)
        await is_new(a, first.claim)


async def test_a_malformed_question_does_no_harm(cluster: Cluster, caplog: pytest.LogCaptureFixture) -> None:
    async with cluster.running(on_connect=join_news) as (a, b):
        claim = await (await Peer(a.app).join()).drop()
        question = {"op": "take", "id": "x", "to": b.handover.name, "at": a.store.key}
        question |= {"pid": claim["pid"], "offset": None, "who": "not hex"}
        topic = f"$sio:{a.handover.name}"
        await b.pubsub.publish(
            ChannelMessage(topic=topic, event=None, data=json.dumps(question).encode(), format="text")
        )
        await settle()
        assert ["could not hand over" in text for text in warnings(caplog)] == [True]
        second = await Peer(b.app).join(**claim)
        assert b.conn.recovered
        await leave(second)


async def test_a_worker_remembers_only_so_many_clients_that_moved_on(cluster: Cluster) -> None:
    async with cluster.running(on_connect=join_news, max_sessions=2) as (a, b):
        moved = []
        for _ in range(4):
            moved.append(await Peer(b.app).join(**await (await Peer(a.app).join()).drop()))
            assert b.conn.recovered
        assert list(a.handover._moved) == [peer.hello["pid"] for peer in moved[-2:]]
        await leave(*moved)


async def test_a_binary_broadcast_arrives_once(cluster: Cluster) -> None:
    """Also when both workers have it: the old one still kept it, and the new one already held it back."""
    async with cluster.running(on_connect=join_news) as (a, b):
        rooms = [await worker.app.container.resolve(BroadcastGroup) for worker in (a, b)]
        claim = await (await Peer(a.app).join()).drop()
        await rooms[0].emit("news", "file", b"\x01")
        await settle()

        async def meanwhile() -> None:
            await rooms[0].emit("news", "file", b"\x02")

        before(a, "_settled", meanwhile)
        second = await Peer(b.app).join(**claim)
        await rooms[1].emit("news", "file", b"\x03")
        await settle()
        assert b.conn.recovered
        assert [m["bytes"] for m in second.sent if m.get("bytes")] == [b"\x01", b"\x02", b"\x03"]
        await leave(second)


async def test_an_emit_that_waits_while_the_client_moves_is_not_lost_in_silence(cluster: Cluster) -> None:
    """The event is either on the other worker or the handler is told."""
    async with cluster.running(on_connect=join_news) as (a, b):
        first = await SlowPeer(a.app).join()
        old = a.conn
        emits = [asyncio.create_task(old.emit("direct", n)) for n in range(3)]
        await settle()
        second = await Peer(b.app).join(pid=first.hello["pid"])
        first.reading.set()
        await settle()
        assert b.conn.recovered
        results = await asyncio.gather(*emits, return_exceptions=True)
        told = {n for n, result in enumerate(results) if isinstance(result, (SocketIOError, ConnectionError))}
        assert set(second.events) | told == {0, 1, 2}
        await leave(second)


async def test_other_gateways_of_the_app_get_their_messages_unchanged() -> None:
    """A room of clients that may move, plain WebSocket clients and Socket.IO clients that cannot."""

    @ws_controller("/ws")
    class Plain:
        def __init__(self, channels: Channels) -> None:
            self.channels = channels

        @on_connect
        async def hello(self, ws: WebSocket) -> None:
            await self.channels.join(ws, "news")

    @socketio_controller("/sio/", recovery=SocketIORecovery(shared=True))
    class Movable:
        def __init__(self, channels: Channels) -> None:
            self.channels = channels

        @on_socketio_event("connect")
        async def hello(self, conn: SocketIOConnection) -> None:
            await self.channels.join(conn, "news")

    @module(
        controllers=[Plain, Movable], imports=[ChannelsModule.for_root(pubsub=InMemoryPubSub.cluster(1)[0])]
    )
    class AppModule: ...

    app = LaurenFactory.create(AppModule)
    await app.startup()
    plain = Connection(app, "/ws")
    task = asyncio.create_task(plain.run())
    peer = await Peer(app).join()
    hub: Any = await app.container.resolve(Channels)
    await hub.broadcast("news", {"n": 1}, event="score")
    await settle()
    assert [json.loads(m["text"]) for m in plain.sent if m.get("text")] == [
        {"event": "score", "data": {"n": 1}}
    ]
    assert peer.events == [{"n": 1}]
    plain.disconnect()
    await asyncio.wait({task}, timeout=5)
    await leave(peer)
    await app.shutdown()


async def test_a_backend_that_stops_after_the_clients_were_saved(
    cluster: Cluster, caplog: pytest.LogCaptureFixture
) -> None:
    """The last step of the shutdown fails, but who is in the store can come back."""
    store = SharedStore(at_once)

    async def alone(worker: Worker, conn: SocketIOConnection) -> None: ...

    async with cluster.running(**saving(store, on_connect=alone, ask_timeout=0.2)) as (a, b):
        first = await Peer(a.app).join()
        publish = a.pubsub.publish

        async def down(message: Any) -> Any:
            if message.topic.startswith("$sio:"):
                raise ConnectionError("backend down")
            return await publish(message)

        a.pubsub.publish = down
        await a.app.shutdown()
        (warning,) = warnings(caplog)
        assert "saved 1 of 1 clients" in warning and "backend down" in warning
        second = start(b, **first.claim)
        await joined(second)
        assert b.conn.recovered and second.hello == first.hello
        await leave(second)


async def test_more_than_may_be_kept_arrives_while_the_client_is_saved(cluster: Cluster) -> None:
    """Then it is not saved: it would come back without knowing what it missed."""
    store = SharedStore(at_once)
    async with cluster.running(**saving(store, max_events=5, ask_timeout=0.2)) as (a, b):
        first = await Peer(a.app).join()

        async def crowd() -> None:
            for n in range(6):
                await b.channels.broadcast("news", n)
            await settle()

        before(a, "_settled", crowd)
        await a.app.shutdown()
        assert len(store) == 0
        await is_new(b, first.claim)


async def test_somebody_else_cannot_take_it_on_the_same_worker(cluster: Cluster) -> None:
    async with cluster.running(on_connect=join_news) as (a, _):
        first = await Peer(a.app, {"cookie": "session=amy"}).join()
        thief = await Peer(a.app, {"cookie": "session=eve"}).join(**first.claim)
        assert thief.hello["pid"] != first.hello["pid"] and not a.conn.recovered
        assert not first.task.done()  # and its connection is not disturbed
        await a.channels.broadcast("news", 1)
        await settle()
        assert first.events == [1]
        await leave(first, thief)


async def test_a_disconnect_handler_that_does_not_end_is_named_at_shutdown(
    cluster: Cluster, caplog: pytest.LogCaptureFixture
) -> None:
    """What it may still change would be missing in the saved session."""
    store = SharedStore(at_once)

    async def endless(worker: Worker, conn: SocketIOConnection) -> None:
        if worker.name == "a":
            await asyncio.Event().wait()

    options = saving(store, on_disconnect=endless, ask_timeout=0.2)
    async with cluster.running(**options) as (a, b):
        first = await Peer(a.app).join()
        first.disconnect(1006)
        await settle()
        assert not first.task.done()
        async with asyncio.timeout(60):
            await a.app.shutdown()
        assert "saved 0 of 1 clients" in warnings(caplog)[-1]
        assert "a connection did not end in time" in warnings(caplog)[-1]
        assert len(store) == 0
        await is_new(b, first.claim)
        first.task.cancel()
        await asyncio.wait({first.task}, timeout=5)

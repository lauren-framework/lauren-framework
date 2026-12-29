"""Presence while the pub/sub backend or the store fails or hangs: no ghosts, and the heartbeat goes on."""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

import pytest

from lauren import LaurenFactory, WebSocket, module, on_connect, on_message, ws_controller
from lauren._channels import _presence
from lauren.channels import (
    ChannelMessage,
    Channels,
    ChannelsModule,
    InMemoryPresenceStore,
    InMemoryPubSub,
    PresenceConfig,
    PresenceEntry,
)
from lauren.scheduling import ManualClock
from lauren.testing import WsTestClient

TTL = 30.0


@ws_controller("/ws")
class Gateway:
    """``?user:topic+topic``: joins the topics and is tracked on them."""

    def __init__(self, channels: Channels) -> None:
        self.channels = channels

    @on_connect
    async def joined(self, ws: WebSocket) -> None:
        user, _, topics = ws.query_string.decode().partition(":")
        for topic in topics.split("+"):
            await self.channels.join(ws, topic)
            await self.channels.presence.track(ws, topic, key=user)

    @on_message("update")
    async def update(self, ws: WebSocket) -> None:
        await self.channels.presence.update(ws, "t1", meta={"new": True})

    @on_message("ping")
    async def ping(self) -> None: ...


class Backend(InMemoryPubSub):
    down = False

    deaf = False

    async def publish(self, message: ChannelMessage) -> str:
        if self.down:
            raise ConnectionError("pub/sub is down")
        return await super().publish(message)

    def subscribe(self, *topics: str, patterns: Any = ()) -> Any:
        if self.deaf:
            raise ConnectionError("pub/sub is down")
        return super().subscribe(*topics, patterns=patterns)


class Store(InMemoryPresenceStore):
    """Runs ``trouble(operation, *arguments)`` before each operation."""

    trouble: Callable[..., Any] | None = None

    async def _before(self, *call: Any) -> None:
        if self.trouble is not None:
            await self.trouble(*call)

    async def track(self, entry: Any, ttl: float) -> None:
        await self._before("track", entry.node_id, entry.topic)
        await super().track(entry, ttl)

    async def untrack(self, topic: str, node_id: str, connection_id: str) -> None:
        await self._before("untrack", node_id, topic)
        await super().untrack(topic, node_id, connection_id)

    async def touch_node(self, node_id: str, ttl: float) -> bool:
        await self._before("touch_node", node_id)
        return await super().touch_node(node_id, ttl)

    async def expire(self) -> Any:
        await self._before("expire")
        return await super().expire()


async def until(done: Callable[[], bool]) -> None:
    async with asyncio.timeout(5):
        while not done():
            await asyncio.sleep(0.01)


class Cluster:
    def __init__(self) -> None:
        self.clock = ManualClock()
        self.store = Store(clock=self.clock.monotonic, distributed=True)
        self.links: list[Any] = Backend.cluster(2)
        self.apps = []
        for link in self.links:
            presence = PresenceConfig(ttl=TTL, store=self.store, clock=self.clock)

            @module(imports=[ChannelsModule.for_root(pubsub=link, presence=presence)], controllers=[Gateway])
            class AppModule: ...

            self.apps.append(LaurenFactory.create(AppModule))
        self.hubs: list[Channels] = [app._channels for app in self.apps]

    def connect(self, worker: int, who: str) -> Any:
        return WsTestClient(self.apps[worker]).connect("/ws", query_string=who)

    @asynccontextmanager
    async def deaf(self, worker: int) -> AsyncIterator[None]:
        """The worker misses what the others publish."""
        hub, link = self.hubs[worker], self.links[worker]
        link.deaf = True
        await hub._subscription.aclose()
        await until(lambda: hub._subscription is None)
        yield
        link.deaf = False
        await until(lambda: hub._subscription is not None)

    async def kill(self, worker: int) -> None:
        """No cleanup and no more heartbeats."""
        for task in self.hubs[worker]._loops:
            task.cancel()
        await asyncio.gather(*self.hubs[worker]._loops, return_exceptions=True)

    async def listed(self, topic: str) -> set[str]:
        return set(await self.hubs[0].presence.list(topic))


@asynccontextmanager
async def running() -> AsyncIterator[Cluster]:
    cluster = Cluster()
    for app in cluster.apps:
        await app.startup()
    try:
        yield cluster
    finally:
        cluster.store.trouble = None
        for link in cluster.links:
            link.down = link.deaf = False
        for app in cluster.apps:
            await app.shutdown()


class Screen:
    """What a client shows that applies ``presence.state`` and ``presence.diff`` by ``ref``."""

    def __init__(self, cluster: Cluster, ws: Any) -> None:
        self.cluster, self.ws = cluster, ws
        self.shown: dict[str, str] = {}
        self.states = self.diffs = 0

    async def names(self) -> list[str]:
        await self.cluster.clock.advance()  # the other worker's messages are on their way
        await self.ws.request("ping")  # everything sent before the reply is here now
        while self.ws._inbox():
            frame = await self.ws.receive_event()
            if frame["event"] == "presence.state":
                self.states += 1
                self._apply(frame["data"], {})
            elif frame["event"] == "presence.diff":
                self.diffs += 1
                self._apply(**frame["data"])
        return sorted(self.shown.values())

    def _apply(self, joins: Any, leaves: Any) -> None:
        for value in leaves.values():
            for meta in value["metas"]:
                self.shown.pop(meta["ref"], None)
        for key, value in joins.items():
            self.shown.update((meta["ref"], key) for meta in value["metas"])


# -- a backend that fails ------------------------------------------------------------------


async def test_users_of_a_dead_worker_disappear_although_the_backend_was_down() -> None:
    """The store names them once: what could not be announced then is announced later."""
    async with running() as cluster, cluster.connect(0, "ann:t1+t2") as ann:
        screen = Screen(cluster, ann)
        async with cluster.connect(1, "bob:t1+t2"):
            assert await screen.names() == ["ann", "ann", "bob", "bob"]
            await cluster.kill(1)
            cluster.links[0].down = True
            for _ in range(5):
                await cluster.clock.advance(TTL / 3)
            assert await cluster.listed("t1") == {"ann"}
            cluster.links[0].down = False
            await cluster.clock.advance(TTL / 3)

            assert await screen.names() == ["ann", "ann"]


async def test_a_user_who_left_while_the_backend_was_down_disappears_elsewhere() -> None:
    async with running() as cluster, cluster.connect(1, "ann:t1") as ann:
        screen = Screen(cluster, ann)
        async with cluster.connect(0, "bob:t1"):
            assert await screen.names() == ["ann", "bob"]
            cluster.links[0].down = True
        await cluster.clock.advance(TTL / 3)
        assert await screen.names() == ["ann", "bob"]
        cluster.links[0].down = False
        await cluster.clock.advance(TTL / 3)

        assert await screen.names() == ["ann"]


async def test_an_update_the_backend_refused_leaves_one_entry_and_then_none() -> None:
    """Its new entry has a new ref; the old one must go from every screen, and a join must not follow a leave."""
    async with running() as cluster, cluster.connect(1, "ann:t1") as ann:
        screen = Screen(cluster, ann)
        async with cluster.connect(0, "bob:t1") as bob, cluster.connect(0, "eve:t1") as eve:
            assert await screen.names() == ["ann", "bob", "eve"]
            cluster.links[0].down = True
            for ws in (bob, eve):
                await ws.send_event("update")
            await cluster.clock.advance()
            await eve.close()
            cluster.links[0].down = False
            await cluster.clock.advance(TTL / 3)
            assert await screen.names() == ["ann", "bob"]

        assert await screen.names() == ["ann"]


async def test_one_entry_that_cannot_be_removed_does_not_stop_the_heartbeat() -> None:
    async def trouble(operation: str, *arguments: str) -> None:
        if operation == "untrack" and arguments[1] == "t1":
            raise ConnectionError("wrong shard")

    async with running() as cluster, cluster.connect(0, "ann:t2") as ann:
        screen = Screen(cluster, ann)
        cluster.store.trouble = trouble
        async with cluster.connect(0, "bob:t1"):
            pass
        for _ in range(6):
            await cluster.clock.advance(TTL / 3)

        assert await cluster.listed("t2") == {"ann"}
        assert await screen.names() == ["ann"]


async def test_a_forgotten_worker_registers_all_its_users_again_although_one_fails() -> None:
    calls = 0

    async def trouble(operation: str, *arguments: str) -> None:
        nonlocal calls
        calls += operation == "track"
        if operation == "track" and calls == 2:
            raise ConnectionError("still starting")

    async with (
        running() as cluster,
        cluster.connect(0, "ann:t1") as ann,
        cluster.connect(0, "bob:t1"),
        cluster.connect(0, "eve:t1"),
    ):
        screen = Screen(cluster, ann)
        cluster.store._nodes.clear()
        cluster.store._topics.clear()  # the store was restarted
        cluster.store.trouble = trouble
        for _ in range(3):
            await cluster.clock.advance(TTL / 3)

        assert await cluster.listed("t1") == {"ann", "bob", "eve"}
        assert await screen.names() == ["ann", "bob", "eve"]


# -- a store that hangs --------------------------------------------------------------------


def hanging(operation: str, *, times: int = 1_000) -> Any:
    """Calls of ``operation`` do not return, the first ``times`` of them."""
    calls = 0

    async def trouble(name: str, *arguments: str) -> None:
        nonlocal calls
        calls += name == operation
        if name == operation and calls <= times:
            await asyncio.Event().wait()

    return trouble


@pytest.mark.parametrize(("operation", "times"), [("touch_node", 1), ("expire", 1_000)])
async def test_a_call_that_hangs_does_not_stop_the_heartbeat(operation: str, times: int) -> None:
    async with running() as cluster, cluster.connect(0, "ann:t1") as ann:
        screen = Screen(cluster, ann)
        await cluster.kill(1)
        cluster.store.trouble = hanging(operation, times=times)
        for _ in range(12):
            await cluster.clock.advance(TTL / 6)
            assert await cluster.listed("t1") == {"ann"}
        assert await screen.names() == ["ann"]


async def test_the_janitor_works_again_after_a_call_that_hung() -> None:
    async with running() as cluster, cluster.connect(0, "ann:t1") as ann:
        screen = Screen(cluster, ann)
        async with cluster.connect(1, "bob:t1"):
            await cluster.kill(1)
            cluster.store.trouble = hanging("expire", times=1)
            for _ in range(8):
                await cluster.clock.advance(TTL / 3)

            assert await screen.names() == ["ann"]


async def test_an_answer_that_comes_late_still_names_the_users_who_are_gone() -> None:
    """``expire()`` has removed them by then: nobody else will hear of them."""
    late = asyncio.Event()

    async with running() as cluster, cluster.connect(0, "ann:t1") as ann:
        screen = Screen(cluster, ann)
        expire = cluster.store.expire

        async def slow() -> Any:
            gone = await expire()
            if gone:
                await late.wait()
            return gone

        cluster.store.expire = slow  # type: ignore[method-assign]
        async with cluster.connect(1, "bob:t1"):
            await cluster.kill(1)
            for _ in range(5):
                await cluster.clock.advance(TTL / 3)
            assert await screen.names() == ["ann", "bob"]
            late.set()
            await cluster.clock.advance(TTL / 3)

            assert await screen.names() == ["ann"]


async def test_a_user_who_leaves_while_the_store_hangs_is_gone_soon() -> None:
    async with running() as cluster, cluster.connect(1, "ann:t1") as ann:
        screen = Screen(cluster, ann)
        bob = cluster.connect(0, "bob:t1")
        await bob.__aenter__()
        assert await screen.names() == ["ann", "bob"]
        cluster.store.trouble = hanging("untrack", times=1)
        leaving = asyncio.ensure_future(bob.close())
        await cluster.clock.advance(TTL / 3)

        assert await screen.names() == ["ann"]
        await leaving
        await cluster.clock.advance(TTL / 3)
        assert await cluster.listed("t1") == {"ann"}


# -- limits, and a connection that is tracked again -------------------------------------------


async def test_all_visitors_whose_join_may_have_arrived_disappear() -> None:
    """The joins arrived, only the answers were lost. Then the backend is down while everybody leaves."""
    async with running() as cluster, cluster.connect(1, "ann:t1") as ann:
        screen, link = Screen(cluster, ann), cluster.links[0]
        hub, publish = cluster.hubs[0], link.publish

        async def lose_the_answer(message: ChannelMessage) -> str:
            await publish(message)
            raise ConnectionError("the answer was lost")

        left = [PresenceEntry("t1", f"visitor{n}", {}, f"ref{n}", hub.node_id, f"c{n}") for n in range(1_100)]
        link.publish = lose_the_answer
        assert not await hub.presence._tell("t1", joins=left)
        assert len(await screen.names()) == 1_101
        del link.publish
        link.down = True
        for entry in left:
            hub.presence._keep("t1", leaves=[entry])
        link.down = False
        await cluster.clock.advance(TTL / 3)

        assert await screen.names() == ["ann"]
        assert not hub.presence._unsent


async def test_a_visitor_whose_join_arrived_although_it_failed_disappears() -> None:
    async with running() as cluster, cluster.connect(1, "ann:t1") as ann:
        screen = Screen(cluster, ann)
        link = cluster.links[0]
        publish = link.publish

        async def lose_the_answer(message: ChannelMessage) -> str:
            await publish(message)
            if message.topic == "t1":
                raise ConnectionError("the answer was lost")
            return ""

        link.publish = lose_the_answer
        async with cluster.connect(0, "bob:t2"):
            hub = cluster.hubs[0]
            (bob,) = hub.local_members("t2")
            await hub.join(bob, "t1")
            with pytest.raises(ConnectionError):
                await hub.presence.track(bob, "t1", key="bob")
            assert await screen.names() == ["ann", "bob"]
            del link.publish
            link.down = True
        link.down = False
        await cluster.clock.advance(TTL / 3)

        assert await screen.names() == ["ann"]


async def test_many_changes_are_announced_in_parts(monkeypatch: pytest.MonkeyPatch) -> None:
    """A part that arrived is not sent again."""
    monkeypatch.setattr(_presence, "_MAX_CHANGES", 2)
    async with running() as cluster, cluster.connect(1, "ann:t1") as ann:
        screen = Screen(cluster, ann)
        visitors = [cluster.connect(0, f"v{n}:t1") for n in range(5)]
        for visitor in visitors:
            await visitor.__aenter__()
        await screen.names()
        link = cluster.links[0]
        link.down = True
        for visitor in visitors:
            await visitor.close()
        link.down = False
        sizes: list[int] = []
        publish = link.publish

        async def count(message: ChannelMessage) -> str:
            sizes.append(message.data.count(b'"ref"'))
            if len(sizes) == 2:
                raise ConnectionError("down again")
            return await publish(message)

        link.publish = count
        await cluster.clock.advance(TTL / 3)
        await cluster.clock.advance(TTL / 3)

        assert sizes == [2, 2, 2, 1]
        assert await screen.names() == ["ann"]


async def test_a_late_removal_does_not_take_away_a_new_entry() -> None:
    """The store refused to remove the entry; when that is tried again, the user has come back."""
    refused = False
    reached, go_on = asyncio.Event(), asyncio.Event()

    async def trouble(operation: str, *arguments: str) -> None:
        nonlocal refused
        if operation == "untrack" and arguments[1] == "t1":
            if not refused:
                refused = True
                raise ConnectionError("down")
            reached.set()
            await go_on.wait()

    async with running() as cluster, cluster.connect(0, "ann:t2"), cluster.connect(0, "bob:t1"):
        presence = cluster.hubs[0].presence
        (bob,) = cluster.hubs[0].local_members("t1")
        cluster.store.trouble = trouble
        await presence.untrack(bob, "t1")
        await cluster.clock.advance(TTL / 3)
        await asyncio.wait_for(reached.wait(), 5)
        back = asyncio.ensure_future(presence.track(bob, "t1", key="bob"))
        await asyncio.sleep(0)
        go_on.set()
        await back

        assert await cluster.listed("t1") == {"bob"}
        await cluster.clock.advance(TTL / 3)
        assert await cluster.listed("t1") == {"bob"}


async def test_who_leaves_while_the_join_is_announced_again_disappears() -> None:
    """The announcement of the join arrives, that of the leave does not."""
    async with running() as cluster, cluster.connect(1, "ann:t1") as ann:
        screen = Screen(cluster, ann)
        hub, link = cluster.hubs[0], cluster.links[0]
        async with cluster.connect(0, "bob:t2"):
            (bob,) = hub.local_members("t2")
            await hub.join(bob, "t1")
            link.down = True
            with pytest.raises(ConnectionError):
                await hub.presence.track(bob, "t1", key="bob")
            link.down = False
            publish, on_its_way, go_on = link.publish, asyncio.Event(), asyncio.Event()

            async def slow(message: ChannelMessage) -> str:
                on_its_way.set()
                await go_on.wait()
                return await publish(message)

            link.publish = slow
            await cluster.clock.advance(TTL / 3)
            await asyncio.wait_for(on_its_way.wait(), 5)
            del link.publish
            link.down = True
            await hub.leave(bob, "t1")
            link.down = False
            go_on.set()
            assert await screen.names() == ["ann", "bob"]
            await cluster.clock.advance(TTL / 3)
            assert await screen.names() == ["ann"]


async def test_a_user_whose_registration_arrived_although_it_failed_is_no_ghost() -> None:
    """The store has the entry, but its answer was lost, so the application was told that it failed."""
    async with running() as cluster, cluster.connect(0, "ann:t2"):
        hub = cluster.hubs[0]
        (ann,) = hub.local_members("t2")
        await hub.join(ann, "t1")
        track = InMemoryPresenceStore.track

        async def lose_the_answer(entry: Any, ttl: float) -> None:
            await track(cluster.store, entry, ttl)
            raise ConnectionError("the answer was lost")

        cluster.store.track = lose_the_answer  # type: ignore[method-assign]
        with pytest.raises(ConnectionError):
            await hub.presence.track(ann, "t1", key="ann")
        del cluster.store.track
        assert await cluster.listed("t1") == {"ann"}
        await cluster.clock.advance(TTL / 3)
        assert await cluster.listed("t1") == set()
        assert await cluster.listed("t2") == {"ann"}


async def test_who_leaves_while_others_are_registered_again_stays_away(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The store was restarted; the worker registers its users one after the other, and one leaves meanwhile."""
    async with running() as cluster, cluster.connect(0, "ann:t1"), cluster.connect(0, "bob:t1"):
        presence = cluster.hubs[0].presence
        users = {member.presence["t1"].key: member for member in cluster.hubs[0]._connections.values()}
        cluster.store._nodes.clear()
        cluster.store._topics.clear()
        left = False

        async def trouble(operation: str, *arguments: str) -> None:
            nonlocal left
            if operation == "track" and not left:
                left = True
                await presence.untrack(users["bob"].ws, "t1")

        cluster.store.trouble = trouble
        for _ in range(2):
            await cluster.clock.advance(TTL / 3)
        assert left and await cluster.listed("t1") == {"ann"}
        assert [record.getMessage() for record in caplog.records if "upkeep" in record.getMessage()] == []


async def test_a_join_that_was_replaced_before_it_was_announced_is_not_announced() -> None:
    """Nobody would ever announce that it left."""
    async with running() as cluster, cluster.connect(1, "ann:t1") as ann:
        screen, link = Screen(cluster, ann), cluster.links[0]
        async with cluster.connect(0, "bob:t2"):
            hub = cluster.hubs[0]
            (bob,) = hub.local_members("t2")
            await hub.join(bob, "t1")
            link.down = True
            with pytest.raises(ConnectionError):
                await hub.presence.track(bob, "t1", key="bob")
            link.down = False
            await hub.presence.update(bob, "t1", meta={"new": True})
            refs = dict(screen.shown)
            await cluster.clock.advance(TTL / 3)
            assert not hub.presence._unsent
            assert await screen.names() == ["ann", "bob"], refs
        assert await screen.names() == ["ann"]


# -- clients that come and go during an outage ------------------------------------------------


@pytest.mark.parametrize("failing", ["store", "backend"])
async def test_visitors_during_an_outage_do_not_fill_the_memory(
    failing: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Who was listed before the outage is still removed after it."""
    monkeypatch.setattr(_presence, "_MAX_DOUBTFUL", 5)

    async def refuse(*_: Any) -> None:
        raise ConnectionError("the store is down")

    async with running() as cluster, cluster.connect(1, "ann:t1") as ann:
        screen, presence = Screen(cluster, ann), cluster.hubs[0].presence
        async with cluster.connect(0, "bob:t1"), cluster.connect(0, "cat:t1"):
            assert await screen.names() == ["ann", "bob", "cat"]
            if failing == "store":
                cluster.store.trouble = refuse
            else:
                cluster.links[0].down = True
            for number in range(20):
                with contextlib.suppress(Exception):
                    async with cluster.connect(0, f"visitor{number}:t1"):
                        pass
        left = presence._pending if failing == "store" else presence._unsent["t1"][1]
        assert len(left) == 5 + 2

        cluster.store.trouble, cluster.links[0].down = None, False
        await cluster.clock.advance(TTL / 3)
        assert await screen.names() == ["ann"]
        assert await cluster.listed("t1") == {"ann"}
        assert not presence._pending and not presence._unsent and not presence._doubtful


async def test_a_new_visitor_does_not_hide_that_the_store_forgot_the_others() -> None:
    """The visitor registers the worker again before its next heartbeat, which then finds nothing missing."""
    async with running() as cluster, cluster.connect(1, "ann:t1") as ann, cluster.connect(0, "bob:t1"):
        screen = Screen(cluster, ann)
        assert await screen.names() == ["ann", "bob"]

        async def refuse(operation: str, node_id: str = "", *_: Any) -> None:
            if node_id == cluster.hubs[0].node_id:
                raise ConnectionError("no way to the store")

        cluster.store.trouble = refuse
        for _ in range(4):
            await cluster.clock.advance(TTL / 3)
        assert await screen.names() == ["ann"]

        cluster.store.trouble = None
        async with cluster.connect(0, "cat:t1"):
            await cluster.clock.advance(TTL / 3)
            assert await cluster.listed("t1") == {"ann", "bob", "cat"}
            assert await screen.names() == ["ann", "bob", "cat"]


async def test_users_come_back_after_a_quick_restart_of_a_store_that_lost_them() -> None:
    """Shorter than the time between two heartbeats: only a visitor met the failure."""
    async with running() as cluster, cluster.connect(0, "ann:t1") as ann, cluster.connect(0, "bob:t1"):
        screen = Screen(cluster, ann)

        async def refuse(*_: Any) -> None:
            raise ConnectionError("the store restarts")

        cluster.store.trouble = refuse
        with contextlib.suppress(Exception):
            async with cluster.connect(0, "eve:t1"):
                pass
        cluster.store._nodes.clear()
        cluster.store._topics.clear()
        cluster.store.trouble = None
        async with cluster.connect(0, "cat:t1"):
            await cluster.clock.advance(TTL / 3)
            assert await cluster.listed("t1") == {"ann", "bob", "cat"}
            assert await screen.names() == ["ann", "bob", "cat"]


# -- a subscription that was interrupted -------------------------------------------------------


async def test_clients_see_who_came_and_left_while_their_worker_was_not_subscribed() -> None:
    """Also one that is on two topics, whose events do not tell the topic."""
    async with (
        running() as cluster,
        cluster.connect(1, "ann:t1+t2") as ann,
        cluster.connect(1, "abe:t1") as abe,
    ):
        screens = [Screen(cluster, ann), Screen(cluster, abe)]
        async with cluster.connect(0, "bob:t1"), cluster.connect(0, "eve:t1"):
            assert await screens[0].names() == ["abe", "ann", "ann", "bob", "eve"]
            assert await screens[1].names() == ["abe", "ann", "bob", "eve"]
            async with cluster.deaf(1):
                cat = cluster.connect(0, "cat:t1")
                await cat.__aenter__()
                bob = next(c for c in cluster.hubs[0]._connections.values() if b"bob" in c.ws.query_string)
                await cluster.hubs[0].presence.untrack(bob.ws, "t1")
            assert await screens[1].names() == ["abe", "ann", "bob", "eve"]
            before = [(screen.states, screen.diffs) for screen in screens]
            for _ in range(3):
                await cluster.clock.advance(TTL / 3)
            assert await screens[0].names() == ["abe", "ann", "ann", "cat", "eve"]
            assert await screens[1].names() == ["abe", "ann", "cat", "eve"]
            # Two events, with the changes only: who came at once, who left when the store did not list them twice.
            assert [(s.states, s.diffs - 2) for s in screens] == before
            await cat.__aexit__(None, None, None)
        assert await screens[1].names() == ["abe", "ann"]
        assert set(cluster.hubs[1].presence._known["t1"]) == set(screens[1].shown)
    assert not cluster.hubs[1].presence._known and not cluster.hubs[0].presence._known


async def test_an_interruption_without_a_change_sends_nothing() -> None:
    async with running() as cluster, cluster.connect(1, "ann:t1") as ann, cluster.connect(0, "bob:t1"):
        screen = Screen(cluster, ann)
        assert await screen.names() == ["ann", "bob"]
        before = screen.states, screen.diffs
        async with cluster.deaf(1):
            pass
        await cluster.clock.advance(TTL / 3)
        assert await screen.names() == ["ann", "bob"]
        assert (screen.states, screen.diffs) == before


async def test_what_was_missed_waits_for_the_store() -> None:
    async def refuse(*_: Any) -> None:
        raise ConnectionError("the store is down")

    async with running() as cluster, cluster.connect(1, "ann:t1") as ann:
        screen, presence = Screen(cluster, ann), cluster.hubs[1].presence
        bob = cluster.connect(0, "bob:t1")
        await bob.__aenter__()
        assert await screen.names() == ["ann", "bob"]
        async with cluster.deaf(1):
            await bob.__aexit__(None, None, None)
        real, cluster.store.list = cluster.store.list, refuse  # type: ignore[method-assign]
        await cluster.clock.advance(TTL / 3)
        assert await screen.names() == ["ann", "bob"] and presence._stale
        cluster.store.list = real  # type: ignore[method-assign]
        for _ in range(2):
            await cluster.clock.advance(TTL / 3)
        assert await screen.names() == ["ann"]
        assert not presence._stale and not presence._readings


async def test_what_was_missed_does_not_undo_changes_that_come_while_it_is_read() -> None:
    async with running() as cluster, cluster.connect(1, "ann:t1") as ann:
        screen, presence = Screen(cluster, ann), cluster.hubs[1].presence
        real, reading, go_on = cluster.store.list, asyncio.Event(), asyncio.Event()

        async def slow(topic: str) -> Any:
            found = await real(topic)
            if presence._readings and not reading.is_set():
                reading.set()
                await go_on.wait()
            return found

        async with cluster.connect(0, "bob:t1"):
            assert await screen.names() == ["ann", "bob"]
            async with cluster.deaf(1):
                eve = cluster.connect(0, "eve:t1")
                await eve.__aenter__()
            cluster.store.list = slow  # type: ignore[method-assign]
            await cluster.clock.advance(TTL / 3)
            await reading.wait()
            await eve.__aexit__(None, None, None)
            async with cluster.connect(0, "dan:t1"):
                assert await screen.names() == ["ann", "bob", "dan"]
                go_on.set()
                await until(lambda: not presence._readings)
                assert await screen.names() == ["ann", "bob", "dan"]


async def test_many_changes_come_in_parts_that_stay_right(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_presence, "_MAX_CHANGES", 2)
    async with running() as cluster, cluster.connect(1, "ann:t1") as ann:
        screen = Screen(cluster, ann)
        old = [cluster.connect(0, f"old{n}:t1") for n in range(5)]
        new = [cluster.connect(0, f"new{n}:t1") for n in range(5)]
        for client in old:
            await client.__aenter__()
        assert len(await screen.names()) == 6
        async with cluster.deaf(1):
            for client in new:
                await client.__aenter__()
            for client in old:
                await client.__aexit__(None, None, None)
        await cluster.clock.advance(TTL / 3)
        assert len(await screen.names()) == 8 and "new4" not in screen.shown.values()
        await new[4].__aexit__(None, None, None)  # its join is still to come
        for _ in range(3):
            await cluster.clock.advance(_presence._CATCH_UP_PAUSE)
        assert len(await screen.names()) == 10 and "new4" not in screen.shown.values()
        await cluster.clock.advance(TTL / 3)
        for _ in range(3):
            await cluster.clock.advance(_presence._CATCH_UP_PAUSE)
        assert await screen.names() == ["ann", "new0", "new1", "new2", "new3"]
        for client in new[:4]:
            await client.__aexit__(None, None, None)
        assert await screen.names() == ["ann"]


async def test_users_of_a_worker_that_was_away_longer_than_the_ttl_come_back_on_every_screen() -> None:
    """Nobody removed them from the store, so only the worker itself can know."""

    async def refuse(operation: str, node_id: str = "", *_: Any) -> None:
        if operation == "expire" or node_id == cluster.hubs[0].node_id:
            raise ConnectionError("no way to the store")

    async with running() as cluster, cluster.connect(1, "ann:t1") as ann, cluster.connect(0, "bob:t1"):
        screen = Screen(cluster, ann)
        assert await screen.names() == ["ann", "bob"]
        async with cluster.deaf(1):
            cluster.store.trouble = refuse
            for _ in range(4):
                await cluster.clock.advance(TTL / 3)
        for _ in range(2):
            await cluster.clock.advance(TTL / 3)
        assert await screen.names() == ["ann"]

        async def refuse_expire(operation: str, *_: Any) -> None:
            if operation == "expire":
                raise ConnectionError("no way to the store")

        cluster.store.trouble = refuse_expire
        for _ in range(2):
            await cluster.clock.advance(TTL / 3)
        assert await cluster.listed("t1") == {"ann", "bob"}
        assert await screen.names() == ["ann", "bob"]


async def test_users_stay_on_the_screen_while_a_store_that_was_emptied_fills_again() -> None:
    """After a restart of Redis without its data, the other workers register their users one after the other."""
    async with running() as cluster, cluster.connect(1, "ann:t1") as ann, cluster.connect(0, "bob:t1"):
        screen, beat = Screen(cluster, ann), asyncio.Event()
        assert await screen.names() == ["ann", "bob"]

        async def late(operation: str, node_id: str = "", *_: Any) -> None:
            if operation == "touch_node" and node_id == cluster.hubs[0].node_id:
                await beat.wait()

        async with cluster.deaf(1):
            cluster.store._topics.clear()
            cluster.store._nodes.clear()
        cluster.store.trouble = late
        await cluster.clock.advance(TTL / 3)
        assert await cluster.listed("t1") == {"ann"}
        assert await screen.names() == ["ann", "bob"]
        beat.set()
        await until(lambda: len(cluster.store._topics["t1"]) == 2)
        for _ in range(3):
            assert await screen.names() == ["ann", "bob"]
            await cluster.clock.advance(TTL / 3)


async def test_after_an_outage_the_first_worker_waits_for_the_others() -> None:
    """All of them were silent for longer than the ttl. A worker that stays away is still removed."""
    async with running() as cluster, cluster.connect(1, "ann:t1") as ann, cluster.connect(0, "bob:t1"):
        screen, beat = Screen(cluster, ann), asyncio.Event()
        assert await screen.names() == ["ann", "bob"]

        async def refuse(*_: Any) -> None:
            raise ConnectionError("the store is down")

        async def late(operation: str, node_id: str = "", *_: Any) -> None:
            if operation == "touch_node" and node_id == cluster.hubs[0].node_id:
                await beat.wait()

        cluster.store.trouble = refuse
        for _ in range(4):
            await cluster.clock.advance(TTL / 3)
        cluster.store.trouble = late
        await cluster.clock.advance(TTL / 3)
        assert await screen.names() == ["ann", "bob"]
        beat.set()
        for _ in range(3):
            await cluster.clock.advance(TTL / 3)
            assert await screen.names() == ["ann", "bob"]

        await cluster.kill(0)
        for _ in range(4):
            await cluster.clock.advance(TTL / 3)
        assert await screen.names() == ["ann"]


async def test_a_page_reload_while_changes_are_sent_brings_nobody_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_presence, "_MAX_CHANGES", 1)
    async with running() as cluster:
        async with cluster.connect(1, "ann:t1"):
            async with cluster.deaf(1):
                new = [cluster.connect(0, f"new{n}:t1") for n in range(3)]
                for client in new:
                    await client.__aenter__()
            await cluster.clock.advance(TTL / 3)
        await new[2].__aexit__(None, None, None)  # nobody here hears it, and its join is still to come
        await until(lambda: len(cluster.store._topics["t1"]) == 2)
        async with cluster.connect(1, "ann:t1") as ann:
            for _ in range(4):
                await cluster.clock.advance(_presence._CATCH_UP_PAUSE)
            assert await Screen(cluster, ann).names() == ["ann", "new0", "new1"]
        for client in new[:2]:
            await client.__aexit__(None, None, None)


@pytest.mark.parametrize("deaf", [False, True])
async def test_changes_while_the_first_roster_of_a_topic_is_read(deaf: bool) -> None:
    async with running() as cluster:
        presence, real = cluster.hubs[1].presence, cluster.store.list
        reading, go_on = asyncio.Event(), asyncio.Event()

        async def slow(topic: str) -> Any:
            found = await real(topic)
            if presence._readings and not reading.is_set():
                reading.set()
                await go_on.wait()
            return found

        bob, eve = cluster.connect(0, "bob:t1"), cluster.connect(0, "eve:t1")
        await bob.__aenter__()
        cluster.store.list = slow  # type: ignore[method-assign]
        ann = cluster.connect(1, "ann:t1")
        async with cluster.deaf(1) if deaf else contextlib.nullcontext():
            opening = asyncio.create_task(ann.__aenter__())
            await reading.wait()
            await bob.__aexit__(None, None, None)
            await eve.__aenter__()
            await cluster.clock.advance()
        go_on.set()
        await opening
        screen = Screen(cluster, ann)
        for _ in range(2 if deaf else 0):
            await cluster.clock.advance(TTL / 3)
        assert await screen.names() == ["ann", "eve"]
        assert sorted(key for key, _ in presence._known["t1"].values()) == ["ann", "eve"]
        for client in (ann, eve):
            await client.__aexit__(None, None, None)


async def test_two_rosters_that_are_read_at_once_do_not_mix() -> None:
    async with running() as cluster:
        presence = cluster.hubs[0].presence
        first, second = presence._reading("t1"), presence._reading("t1")
        one = first.__enter__()
        other = second.__enter__()
        second.__exit__(None, None, None)
        presence._known["t1"] = {}
        leaves = {"bob": {"metas": [{"ref": "r1"}]}}
        presence._delivered(
            ChannelMessage("t1", "presence.diff", json.dumps({"joins": {}, "leaves": leaves}).encode())
        )
        first.__exit__(None, None, None)
        assert (one, other) == ({"r1"}, set())
        assert not presence._readings


# -- calls that hang, and what they leave ------------------------------------------------------


@pytest.mark.parametrize("operation", ["track", "list"])
async def test_a_store_that_hangs_does_not_keep_visitors(operation: str) -> None:
    async with running() as cluster:
        hub, idle = cluster.hubs[0], len(asyncio.all_tasks())
        if operation == "track":
            cluster.store.trouble = hanging("track")
        else:
            real, never = cluster.store.list, asyncio.Event()

            async def hang(_: str) -> Any:
                await never.wait()

            cluster.store.list = hang  # type: ignore[method-assign]

        async def visit(number: int) -> None:
            with contextlib.suppress(Exception):
                async with cluster.connect(0, f"visitor{number}:t1"):
                    pass

        visits = [asyncio.create_task(visit(number)) for number in range(10)]
        await until(lambda: len(hub._connections) == 10)
        await cluster.clock.advance(5)
        async with asyncio.timeout(5):
            await asyncio.gather(*visits)
        assert not hub._connections and len(asyncio.all_tasks()) <= idle
        if operation == "list":
            cluster.store.list = real  # type: ignore[method-assign]
        cluster.store.trouble = None
        for _ in range(2):
            await cluster.clock.advance(TTL / 3)
        assert not await cluster.listed("t1") and not hub.presence._pending


async def test_who_failed_but_was_seen_disappears_from_every_screen() -> None:
    """The entry arrived although the call failed, and a client that came then has it in its roster."""

    class Late(Exception): ...

    async with running() as cluster:
        real = cluster.store.track

        async def track(entry: PresenceEntry, ttl: float) -> None:
            await real(entry, ttl)
            if entry.key == "ghost":
                raise Late

        cluster.store.track = track  # type: ignore[method-assign]
        with contextlib.suppress(Exception):
            async with cluster.connect(0, "ghost:t1"):
                pass
        async with cluster.connect(1, "ann:t1") as ann:
            screen = Screen(cluster, ann)
            assert await screen.names() == ["ann", "ghost"]
            await cluster.clock.advance(TTL / 3)
            assert await screen.names() == ["ann"]


async def test_the_limit_is_logged_once_for_each_outage(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(_presence, "_MAX_DOUBTFUL", 3)

    async def refuse(*_: Any) -> None:
        raise ConnectionError("the store is down")

    def told() -> int:
        return sum("not remembered" in record.getMessage() for record in caplog.records)

    async with running() as cluster:
        for outage in (1, 2):
            cluster.store.trouble = refuse
            for number in range(8):
                with contextlib.suppress(Exception):
                    async with cluster.connect(0, f"visitor{number}:t1"):
                        pass
                if number > 4:
                    cluster.hubs[0].presence._pending.popitem()  # one comes back and fails again
            assert told() == outage
            await cluster.clock.advance(TTL / 3)
            assert told() == outage
            cluster.store.trouble = None
            await cluster.clock.advance(TTL / 3)

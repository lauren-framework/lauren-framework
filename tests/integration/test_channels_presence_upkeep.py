"""Presence while the pub/sub backend or the store fails or hangs: no ghosts, and the heartbeat goes on."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

from lauren import LaurenFactory, WebSocket, module, on_connect, on_message, ws_controller
from lauren.channels import (
    ChannelMessage,
    Channels,
    ChannelsModule,
    InMemoryPresenceStore,
    InMemoryPubSub,
    PresenceConfig,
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

    async def publish(self, message: ChannelMessage) -> str:
        if self.down:
            raise ConnectionError("pub/sub is down")
        return await super().publish(message)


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
            link.down = False
        for app in cluster.apps:
            await app.shutdown()


class Screen:
    """What a client shows that applies ``presence.state`` and ``presence.diff`` by ``ref``."""

    def __init__(self, cluster: Cluster, ws: Any) -> None:
        self.cluster, self.ws = cluster, ws
        self.shown: dict[str, str] = {}

    async def names(self) -> list[str]:
        await self.cluster.clock.advance()  # the other worker's messages are on their way
        await self.ws.request("ping")  # everything sent before the reply is here now
        while self.ws._inbox():
            frame = await self.ws.receive_event()
            if frame["event"] == "presence.state":
                self._apply(frame["data"], {})
            elif frame["event"] == "presence.diff":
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

"""Two application instances on one backplane, as two workers would be."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import pytest

from lauren import (
    BroadcastGroup,
    Json,
    LaurenFactory,
    WebSocket,
    module,
    on_connect,
    on_message,
    ws_controller,
)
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


@ws_controller("/ws")
class Gateway:
    def __init__(self, channels: Channels, rooms: BroadcastGroup) -> None:
        self.channels = channels
        self.rooms = rooms

    @on_connect
    async def joined(self, ws: WebSocket) -> None:
        await self.channels.identify(ws, ws.query_string.decode())
        await self.rooms.subscribe("room:1", ws)

    @on_message("say")
    async def say(self, ws: WebSocket, body: Json[dict]) -> None:
        await self.channels.broadcast("room:1", body["text"], event="said", exclude=ws)

    @on_message("raw")
    async def raw(self, ws: WebSocket, body: Json[dict]) -> None:
        await self.rooms.broadcast("room:1", body)

    @on_message("track")
    async def track(self, ws: WebSocket) -> None:
        await self.channels.presence.track(ws, "room:1", key=ws.query_string.decode())


class Cluster:
    def __init__(self) -> None:
        self.clock = ManualClock()
        self.nodes = InMemoryPubSub.cluster(2)
        store = InMemoryPresenceStore(clock=self.clock.monotonic, distributed=True)
        self.apps = [self._app(node, store) for node in self.nodes]
        self.clients = [WsTestClient(app) for app in self.apps]
        self.hubs: list[Channels] = [app._channels for app in self.apps]

    def _app(self, node: InMemoryPubSub, store: InMemoryPresenceStore) -> Any:
        @module(
            imports=[
                ChannelsModule.for_root(
                    pubsub=node, presence=PresenceConfig(ttl=30, store=store, clock=self.clock)
                )
            ],
            controllers=[Gateway],
        )
        class AppModule: ...

        return LaurenFactory.create(AppModule)


@pytest.fixture
async def cluster() -> AsyncIterator[Cluster]:
    cluster = Cluster()
    for app in cluster.apps:
        await app.startup()
    yield cluster
    for app in cluster.apps:
        await app.shutdown()


async def test_a_broadcast_crosses_workers_exactly_once(cluster: Cluster) -> None:
    one, two = cluster.clients
    async with one.connect("/ws", query_string="ann") as ann, two.connect("/ws", query_string="bob") as bob:
        await ann.request("say", {"text": "a"})
        await bob.request("say", {"text": "b"})
        await cluster.hubs[0].broadcast("room:1", "end")

        got = {
            name: [await ws.receive_event() for _ in range(2)] for name, ws in (("ann", ann), ("bob", bob))
        }

    assert got["bob"] == [{"event": "said", "data": "a"}, {"event": "message", "data": "end"}]
    assert got["ann"] == [{"event": "said", "data": "b"}, {"event": "message", "data": "end"}]


async def test_send_to_user_reaches_tabs_on_every_worker(cluster: Cluster) -> None:
    one, two = cluster.clients
    async with (
        one.connect("/ws", query_string="ann") as here,
        two.connect("/ws", query_string="ann") as there,
    ):
        assert await cluster.hubs[0].send_to_user("ann", 1) == 1  # counts this worker only

        for tab in (here, there):
            assert await tab.receive_event() == {"event": "message", "data": 1}


async def test_existing_broadcast_group_code_becomes_multi_worker(cluster: Cluster) -> None:
    one, two = cluster.clients
    async with one.connect("/ws", query_string="ann") as ann, two.connect("/ws", query_string="bob") as bob:
        await ann.send_event("raw", {"event": "x", "n": 1})

        for ws in (ann, bob):
            assert await ws.receive_event() == {"event": "x", "n": 1}


async def test_presence_spans_workers_and_survives_a_crash(cluster: Cluster) -> None:
    one, two = cluster.clients
    async with one.connect("/ws", query_string="ann") as ann:
        await ann.request("track")
        await ann.expect_event("presence.state")
        async with two.connect("/ws", query_string="bob") as bob:
            await bob.request("track")
            assert set(await bob.expect_event("presence.state")) == {"ann", "bob"}
            assert set((await ann.expect_event("presence.diff"))["joins"]) == {"bob"}

            # Worker 2 dies: no cleanup, no more heartbeats.
            for task in cluster.hubs[1]._loops:
                task.cancel()
            await asyncio.gather(*cluster.hubs[1]._loops, return_exceptions=True)
            for _ in range(5):
                await cluster.clock.advance(10)

            assert set((await ann.expect_event("presence.diff", timeout=5))["leaves"]) == {"bob"}
            assert set(await cluster.hubs[0].presence.list("room:1")) == {"ann"}


async def test_a_worker_reconnects_after_the_backend_dropped_its_subscription(cluster: Cluster) -> None:
    two = cluster.clients[1]
    async with two.connect("/ws", query_string="bob") as bob:
        lost = cluster.hubs[1]._subscription
        assert lost is not None
        await lost.aclose()
        async with asyncio.timeout(5):
            while cluster.hubs[1]._subscription in (None, lost):
                await asyncio.sleep(0.01)
        await cluster.hubs[0].broadcast("room:1", "back")

        assert await bob.receive_event() == {"event": "message", "data": "back"}


async def test_a_message_from_a_newer_worker_does_not_stop_delivery(cluster: Cluster) -> None:
    async with cluster.clients[1].connect("/ws", query_string="bob") as bob:
        await cluster.nodes[0].publish(ChannelMessage("room:1", "future", b"{}", headers={"new": "1"}))

        assert await bob.receive_event() == {"event": "future", "data": {}}

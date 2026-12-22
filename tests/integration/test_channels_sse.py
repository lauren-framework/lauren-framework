"""``channels.stream``: SSE subscribers, resuming with ``Last-Event-ID``, bounds and shutdown."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from lauren import EventStream, LaurenFactory, Path, Request, controller, get, last_event_id, module
from lauren.channels import Channels, ChannelsModule, HistoryConfig, TopicPolicy
from lauren.testing import AsyncTestClient, TestClient
from lauren.types import ExecutionContext


@controller("/feed")
class FeedController:
    def __init__(self, channels: Channels) -> None:
        self.channels = channels

    @get("/{topics}")
    async def feed(self, topics: Path[str], request: Request, ctx: ExecutionContext) -> EventStream:
        names = topics.split("+")
        for name in names:
            await self.channels.authorize(ctx, name)
        return EventStream(self.channels.stream(*names, last_event_id=last_event_id(request.headers)))


def make_app(**options: Any) -> Any:
    @module(imports=[ChannelsModule.for_root(**options)], controllers=[FeedController])
    class AppModule: ...

    return LaurenFactory.create(AppModule)


async def until(condition: Any) -> None:
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.001)


async def collect(events: Any, count: int) -> list[tuple[str | None, Any, str | None]]:
    """The next ``count`` events of ``hub.stream(...)`` as ``(event, data, id)``."""
    result = []
    async with asyncio.timeout(5):
        for _ in range(count):
            item = await anext(events)
            data = json.loads(item.data) if isinstance(item.data, str) else item.data
            result.append((item.event, data, item.id))
    return result


HISTORY = {"room:*": HistoryConfig(size=3)}


async def test_a_browser_receives_broadcasts_and_leaves_nothing_behind() -> None:
    app = make_app()
    hub = await app.container.resolve(Channels)
    async with AsyncTestClient(app) as client:
        async with client.stream("GET", "/feed/room:1") as response:
            await until(lambda: hub.local_count("room:1") == 1)
            await hub.broadcast("room:1", {"text": "é\n2"}, event="chat.new")
            await hub.broadcast("room:1", "plain")

            events = response.aiter_sse()
            first, second = await anext(events), await anext(events)
        await until(lambda: hub.local_topics() == [])

    assert (first.event, json.loads(first.data)) == ("chat.new", {"text": "é\n2"})
    assert (second.event, json.loads(second.data)) == (None, "plain")  # a browser calls this "message"
    assert not first.id


def test_a_head_request_subscribes_to_nothing() -> None:
    app = make_app()
    with TestClient(app) as client:
        assert client.head("/feed/room:1").status_code == 200
        assert app._channels.local_topics() == []


async def test_authorize_applies_the_policy_to_a_route() -> None:
    class Public(TopicPolicy):
        pattern = "room:{name}"

        def can_join(self, ctx: ExecutionContext, name: str) -> bool:
            return name == ctx.request.headers.get("x-room")

    async with AsyncTestClient(make_app(policies=[Public])) as client:
        assert (await client.get("/feed/room:1")).status_code == 403
        assert (await client.get("/feed/user:ann")).status_code == 403
        async with client.stream("GET", "/feed/room:1", headers={"x-room": "1"}) as response:
            assert response.status_code == 200


# -- resuming --------------------------------------------------------------------------


async def test_a_reconnecting_client_gets_what_it_missed_exactly_once() -> None:
    hub = make_app(history=HISTORY)._channels
    live = hub.stream("room:1")
    pending = asyncio.ensure_future(collect(live, 1))
    await until(lambda: hub.local_count("room:1"))
    await hub.broadcast("room:1", 1)
    ((_, _, seen),) = await pending
    await live.aclose()
    await hub.broadcast("room:1", 2)
    await hub.broadcast("room:1", 3)

    resumed = hub.stream("room:1", last_event_id=seen)
    missed = await collect(resumed, 2)
    await hub.broadcast("room:1", 4)
    later = await collect(resumed, 1)
    await resumed.aclose()

    assert [data for _, data, _ in missed + later] == [2, 3, 4]
    assert all(event_id for _, _, event_id in missed + later)


async def test_a_message_published_during_the_replay_is_not_duplicated() -> None:
    hub = make_app(history=HISTORY)._channels
    first = await hub._pubsub.publish_retained(_retained("room:1", b"0"), HISTORY["room:*"])
    real_replay = hub._pubsub.replay

    async def racing(topic: str, after: str) -> Any:
        await hub.broadcast("room:1", 1)  # reaches the live buffer and the history
        return await real_replay(topic, after)

    hub._pubsub.replay = racing
    stream = hub.stream("room:1", last_event_id=first)
    events = await collect(stream, 1)
    await hub.broadcast("room:1", 2)
    events += await collect(stream, 1)
    await stream.aclose()

    assert [data for _, data, _ in events] == [1, 2]


def _retained(topic: str, data: bytes) -> Any:
    from lauren.channels import ChannelMessage

    return ChannelMessage(topic=topic, event="message", data=data)


@pytest.mark.parametrize("bad", ["old", "nonsense", ",,,", "x" * 5000, "é"])
async def test_an_unknown_position_is_reported_as_a_gap(bad: str) -> None:
    hub = make_app(history=HISTORY)._channels
    if bad == "old":
        bad = await hub._pubsub.publish_retained(_retained("room:1", b"0"), HISTORY["room:*"])
        for index in range(5):
            await hub.broadcast("room:1", index)

    stream = hub.stream("room:1", last_event_id=bad)
    events = await collect(stream, 1)
    await stream.aclose()

    assert events == [("channels.gap", {"topic": "room:1"}, None)]


async def test_a_stream_of_several_topics_resumes_each_of_them() -> None:
    hub = make_app(history=HISTORY)._channels
    stream = hub.stream("room:1", "plain", "room:2")
    pending = asyncio.ensure_future(collect(stream, 3))
    await until(lambda: hub.local_count("room:2"))
    for topic in ("room:1", "room:2", "plain"):
        await hub.broadcast(topic, topic)
    seen = await pending
    await stream.aclose()
    assert seen[2][1:] == ("plain", None)
    await hub.broadcast("room:2", "missed 2")
    await hub.broadcast("room:1", "missed 1")

    resumed = hub.stream("room:1", "plain", "room:2", last_event_id=seen[1][2])
    missed = await collect(resumed, 2)
    await resumed.aclose()

    assert sorted(data for _, data, _ in missed) == ["missed 1", "missed 2"]


async def test_topics_without_history_ignore_last_event_id() -> None:
    hub = make_app()._channels
    stream = hub.stream("room:1", last_event_id="5")
    pending = asyncio.ensure_future(collect(stream, 1))
    await until(lambda: hub.local_count("room:1"))
    await hub.broadcast("room:1", 1)

    assert await pending == [(None, 1, None)]
    await stream.aclose()


# -- backpressure and shutdown ----------------------------------------------------------------


async def test_a_slow_subscriber_is_told_how_much_it_lost() -> None:
    hub = make_app(stream_buffer=4)._channels
    stream = hub.stream("t")
    pending = asyncio.ensure_future(collect(stream, 1))
    await until(lambda: hub.local_count("t"))
    await hub.broadcast("t", "first")
    await pending
    for index in range(6):
        await hub.broadcast("t", index)

    events = await collect(stream, 5)
    await stream.aclose()

    assert events[0] == ("channels.lagged", {"dropped": 2}, None)
    assert [data for _, data, _ in events[1:]] == [2, 3, 4, 5]


async def test_a_subscriber_that_never_reads_is_given_up_on() -> None:
    hub = make_app(stream_buffer=2)._channels
    stream = hub.stream("t")
    pending = asyncio.ensure_future(collect(stream, 1))
    await until(lambda: hub.local_count("t"))
    await hub.broadcast("t", "first")
    await pending
    for index in range(10):
        await hub.broadcast("t", index)

    rest = [(item.event, item.data) async for item in stream]

    assert len(rest) == 1 and rest[0][0] == "channels.lagged"
    assert hub.local_topics() == []


async def test_shutdown_ends_open_streams_instead_of_waiting_for_the_drain() -> None:
    app = make_app()
    async with AsyncTestClient(app) as client:
        async with client.stream("GET", "/feed/t") as response:
            await until(lambda: app._channels.local_count("t"))
            async with asyncio.timeout(3):
                await app.shutdown(drain_timeout=30)
                assert [event async for event in response.aiter_sse()] == []
    assert app._channels.local_topics() == []

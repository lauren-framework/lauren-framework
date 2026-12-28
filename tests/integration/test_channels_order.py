"""Topics with history: every subscriber gets the messages in the order of the history, or is told of a gap."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest

from lauren import LaurenFactory, module
from lauren._channels import _hub
from lauren.channels import Channels, ChannelsModule, HistoryConfig, HistoryPubSub, InMemoryPubSub

TOPIC = "room:1"


class Gate:
    """Open until a test closes it."""

    def __init__(self) -> None:
        self.open = asyncio.Event()
        self.open.set()
        self.waiting = asyncio.Event()

    async def passed(self) -> None:
        if not self.open.is_set():
            self.waiting.set()
            await self.open.wait()


class Link:
    """A backend whose answers and whose subscription can be held up, as a network does."""

    distributed = True

    def __init__(self, inner: InMemoryPubSub) -> None:
        self.inner = inner
        self.node_id = inner.node_id
        self.answers, self.incoming, self.connecting = Gate(), Gate(), Gate()
        self.loses_own = False
        for name in ("start", "close", "publish", "replay"):
            setattr(self, name, getattr(inner, name))

    async def publish_retained(self, message: Any, history: HistoryConfig) -> str:
        message_id = await self.inner.publish_retained(message, history)
        await self.answers.passed()
        return message_id

    def subscribe(self, *topics: str, patterns: Any = ()) -> Any:
        return LinkSubscription(self, self.inner.subscribe(*topics, patterns=patterns))


class LinkSubscription:
    def __init__(self, link: Link, inner: Any) -> None:
        self.link, self.inner = link, inner
        for name in ("add", "remove", "aclose"):
            setattr(self, name, getattr(inner, name))

    async def __aenter__(self) -> Any:
        await self.link.connecting.passed()
        await self.inner.__aenter__()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.inner.aclose()

    def __aiter__(self) -> Any:
        return self

    async def __anext__(self) -> Any:
        while True:
            message = await self.inner.__anext__()
            await self.link.incoming.passed()
            if not (self.link.loses_own and message.origin_node == self.link.node_id):
                return message


@asynccontextmanager
async def two_workers() -> AsyncIterator[tuple[Link, Channels, Channels]]:
    """The link of the first worker, and the hubs of both."""
    links = [Link(node) for node in InMemoryPubSub.cluster(2)]
    assert isinstance(links[0], HistoryPubSub)
    apps = []
    for link in links:

        @module(imports=[ChannelsModule.for_root(pubsub=link, history={"room:*": HistoryConfig()})])
        class AppModule: ...

        apps.append(LaurenFactory.create(AppModule))
    for app in apps:
        await app.startup()
    try:
        yield links[0], apps[0]._channels, apps[1]._channels
    finally:
        for link in links:
            for gate in (link.answers, link.incoming, link.connecting):
                gate.open.set()
        for app in apps:
            await app.shutdown()


class Client:
    """An SSE client that remembers its last event id, as a browser does."""

    def __init__(self, hub: Channels, last_id: str | None = None, topic: str = TOPIC) -> None:
        self.last_id = last_id
        self.events = hub.stream(topic, last_event_id=last_id)
        self.first = asyncio.ensure_future(anext(self.events))

    async def next(self) -> Any:
        async with asyncio.timeout(5):
            item = await (self.first if self.first is not None else anext(self.events))
        self.first = None  # type: ignore[assignment]
        self.last_id = item.id or self.last_id
        return item.event if item.event else json.loads(item.data)

    async def leave(self) -> None:
        if self.first is not None:
            self.first.cancel()
            await asyncio.wait({self.first})
        await self.events.aclose()  # type: ignore[attr-defined]


async def listening(hub: Channels, topic: str = TOPIC) -> Client:
    client = Client(hub, topic=topic)
    async with asyncio.timeout(5):
        while topic not in hub._interest:
            await asyncio.sleep(0)
    return client


async def soon(event: asyncio.Event) -> None:
    async with asyncio.timeout(5):
        await event.wait()


async def test_a_message_of_another_worker_does_not_overtake_an_own_one() -> None:
    """The answer to the own publish is on its way while the next message arrives."""
    async with two_workers() as (link, here, there):
        client = await listening(here)
        link.answers.open.clear()
        own = asyncio.ensure_future(here.broadcast(TOPIC, "own"))
        await soon(link.answers.waiting)
        await there.broadcast(TOPIC, "other")
        seen = [await client.next()]
        await client.leave()  # after one message, before the answer
        link.answers.open.set()
        await own

        again = Client(there, client.last_id)
        seen.append(await again.next())
        await again.leave()

    assert seen == ["own", "other"]


async def test_an_own_message_does_not_overtake_one_of_another_worker() -> None:
    """The other message is in the history already, but still on its way to this worker."""
    async with two_workers() as (link, here, there):
        client = await listening(here)
        link.incoming.open.clear()
        await there.broadcast(TOPIC, "other")
        await soon(link.incoming.waiting)
        own = asyncio.ensure_future(here.broadcast(TOPIC, "own"))
        for _ in range(20):
            await asyncio.sleep(0)
        link.incoming.open.set()
        seen = [await client.next()]
        await client.leave()
        await own

        again = Client(there, client.last_id)
        seen.append(await again.next())
        await again.leave()

    assert seen == ["other", "own"]


async def test_broadcast_returns_when_the_message_is_queued_here() -> None:
    async with two_workers() as (_, here, there):
        client, elsewhere = await listening(here), await listening(there)

        assert await here.broadcast(TOPIC, 1) == 1
        assert [await client.next(), await elsewhere.next()] == [1, 1]
        await here.broadcast(TOPIC, 2)
        assert [await client.next(), await elsewhere.next()] == [2, 2]  # each once
        await client.leave()
        await elsewhere.leave()
        assert await here.broadcast(TOPIC, 3) == 0
        assert not here._echoes


async def test_a_cancelled_broadcast_reaches_the_clients_here_too() -> None:
    async with two_workers() as (link, here, _):
        client = await listening(here)
        link.answers.open.clear()
        own = asyncio.ensure_future(here.broadcast(TOPIC, "own"))
        await soon(link.answers.waiting)
        own.cancel()
        await asyncio.wait({own})

        assert await client.next() == "own"
        await client.leave()


async def test_what_a_lost_subscription_missed_is_reported_and_can_be_replayed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_hub, "_BACKOFF_FIRST", 0.001)
    async with two_workers() as (link, here, there):
        client = await listening(here)
        await there.broadcast(TOPIC, 1)
        assert await client.next() == 1
        link.connecting.open.clear()
        await here._subscription.aclose()  # type: ignore[union-attr]
        await soon(link.connecting.waiting)
        await there.broadcast(TOPIC, "missed")
        assert await here.broadcast(TOPIC, "own") == 1  # clients here need not wait for the backend

        assert await client.next() == "own"
        left_now = Client(there, client.last_id)
        assert [await left_now.next(), await left_now.next()] == ["missed", "own"]
        await left_now.leave()

        link.connecting.open.set()
        assert await client.next() == "channels.gap"
        await there.broadcast(TOPIC, 2)
        assert await client.next() == 2
        await client.leave()


async def test_a_broadcast_does_not_wait_for_a_subscription_that_was_lost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_hub, "_BACKOFF_FIRST", 0.001)
    async with two_workers() as (link, here, _):
        client = await listening(here)
        link.loses_own = True
        own = asyncio.ensure_future(here.broadcast(TOPIC, "own"))
        async with asyncio.timeout(5):
            while not here._echoes:
                await asyncio.sleep(0)
        await here._subscription.aclose()  # type: ignore[union-attr]

        assert await asyncio.wait_for(own, 2) == 1
        assert await client.next() == "own"
        assert client.last_id is None  # its place among the others is not known
        await client.leave()


async def test_a_broadcast_does_not_wait_for_a_topic_that_everybody_left() -> None:
    async with two_workers() as (link, here, _):
        client = await listening(here)
        link.loses_own = True
        own = asyncio.ensure_future(here.broadcast(TOPIC, "own"))
        async with asyncio.timeout(5):
            while not here._echoes:
                await asyncio.sleep(0)
        await client.leave()

        assert await asyncio.wait_for(own, 2) == 0


async def test_a_message_the_subscription_dropped_is_delivered_all_the_same(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(_hub, "_ECHO_TIMEOUT", 0.01)
    async with two_workers() as (link, here, _):
        client = await listening(here)
        link.loses_own = True

        assert await here.broadcast(TOPIC, "own") == 1
        assert await client.next() == "own"
        assert client.last_id is None
        await client.leave()

    assert "did not come back" in caplog.text


async def test_a_cancelled_broadcast_counts_as_on_its_way_until_it_is_delivered() -> None:
    """Shared Socket.IO recovery waits for these before it gives a client away."""

    class Handover:
        def sending(self, message: Any) -> Any:
            self.sent = asyncio.get_running_loop().create_future()
            return message, self.sent

        def keyed(self, protocol: Any, frame: Any, message: Any) -> Any:
            return frame

    async with two_workers() as (link, here, _):
        client = await listening(here)
        here._handover = handover = Handover()
        link.incoming.open.clear()
        own = asyncio.ensure_future(here.broadcast(TOPIC, "own"))
        await soon(link.incoming.waiting)
        own.cancel()
        await asyncio.wait({own})
        assert not handover.sent.done()

        link.incoming.open.set()
        assert await client.next() == "own"
        async with asyncio.timeout(5):
            await handover.sent
        await client.leave()


# -- a publish that hangs or whose answer is lost ------------------------------------------


async def _hang(message: Any, history: HistoryConfig) -> str:
    await asyncio.Event().wait()
    raise AssertionError


async def test_cancelled_broadcasts_do_not_pile_up_when_the_backend_hangs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_hub, "_MAX_CANCELLED", 10)
    async with two_workers() as (link, here, _):
        client = await listening(here)
        link.publish_retained = _hang  # type: ignore[method-assign]

        async def give_up() -> None:
            own = asyncio.ensure_future(here.broadcast(TOPIC, "own"))
            await asyncio.sleep(0)
            own.cancel()
            await asyncio.wait({own})

        for _ in range(50):
            await give_up()
        await asyncio.sleep(0)
        assert len(here._cancelled) == len(here._echoes) == 10
        monkeypatch.setattr(_hub, "_CANCELLED_TIMEOUT", 0.01)
        for _ in range(10):
            await give_up()
        async with asyncio.timeout(5):
            while here._echoes or here._tasks or here._cancelled:
                await asyncio.sleep(0.01)
        await client.leave()


async def test_cancelled_broadcasts_do_not_pile_up_while_their_messages_are_on_the_way(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The backend has them all and only the way back is slow: nobody waits, and nothing is lost or doubled."""
    monkeypatch.setattr(_hub, "_MAX_CANCELLED", 2)
    async with two_workers() as (link, here, _):
        client = await listening(here)
        link.incoming.open.clear()
        for n in range(6):
            before = set(here._echoes)
            own = asyncio.ensure_future(here.broadcast(TOPIC, n))
            async with asyncio.timeout(5):
                while all(echo.sending for key, echo in here._echoes.items() if key not in before):
                    await asyncio.sleep(0)
            own.cancel()
            await asyncio.wait({own})
        async with asyncio.timeout(5):
            while len(here._echoes) > 2:
                await asyncio.sleep(0)
        assert len(here._cancelled) == 2
        link.incoming.open.set()
        await here.broadcast(TOPIC, "last")
        assert [await client.next() for _ in range(7)] == [0, 1, 2, 3, 4, 5, "last"]
        await client.leave()


async def test_only_so_many_early_deliveries_are_remembered(monkeypatch: pytest.MonkeyPatch) -> None:
    """A backend that never returns own messages must not fill the memory with what it still owes."""
    monkeypatch.setattr(_hub, "_MAX_AHEAD", 3)
    async with two_workers() as (link, here, _):
        client = await listening(here)
        link.loses_own = True
        monkeypatch.setattr(_hub, "_ECHO_TIMEOUT", 0.01)
        for n in range(8):
            await here.broadcast(TOPIC, n)
        assert [await client.next() for _ in range(8)] == list(range(8))
        assert len(here._ahead) == 3
        await client.leave()


async def test_a_subscription_that_was_replaced_meanwhile_is_left_alone() -> None:
    """The check for silence comes late, when the connection has been renewed for another reason."""
    async with two_workers() as (_, here, there):
        client = await listening(here)
        old = here._subscription
        await old.aclose()
        async with asyncio.timeout(5):
            while here._subscription in (None, old) or TOPIC not in here._interest:
                await asyncio.sleep(0.01)
        renewed = here._subscription
        here._replace(old, here._received)
        assert here._subscription is renewed
        await there.broadcast(TOPIC, "still here")
        assert [await client.next() for _ in range(2)] == ["channels.gap", "still here"]
        await client.leave()


async def test_a_burst_that_waits_for_connections_is_published_completely(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two connections for 60 broadcasts: together they take longer than any limit here."""
    monkeypatch.setattr(_hub, "_ECHO_TIMEOUT", 0.05)
    async with two_workers() as (link, here, there):
        client, elsewhere = await listening(here), await listening(there)
        pool = asyncio.Semaphore(2)

        async def publish(message: Any, history: HistoryConfig) -> str:
            async with pool:
                await asyncio.sleep(0.005)
                return await link.inner.publish_retained(message, history)

        link.publish_retained = publish  # type: ignore[method-assign]
        async with asyncio.timeout(20):
            assert await asyncio.gather(*(here.broadcast(TOPIC, n) for n in range(60))) == [1] * 60
        assert {await client.next() for _ in range(60)} == set(range(60))
        assert {await elsewhere.next() for _ in range(60)} == set(range(60))
        await client.leave()
        await elsewhere.leave()


async def test_a_late_subscription_loses_nothing(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """What is on its way to it still arrives, also on topics without history, where nobody hears of a gap."""
    async with two_workers() as (link, here, there):
        client, plain = await listening(here), await listening(here, "plain")
        await here.broadcast(TOPIC, "first")
        monkeypatch.setattr(_hub, "_ECHO_TIMEOUT", 0.01)
        subscription = here._subscription
        link.incoming.open.clear()
        for n in range(5):
            await there.broadcast("plain", n)
            await there.broadcast(TOPIC, f"other{n}")
            assert await here.broadcast(TOPIC, f"own{n}") == 1
        link.incoming.open.set()
        await there.broadcast(TOPIC, "last")

        assert [await plain.next() for _ in range(5)] == list(range(5))
        seen = [await client.next() for _ in range(12)]
        others = [f"other{n}" for n in range(5)]
        assert seen == ["first", *(f"own{n}" for n in range(5)), *others, "last"]
        assert here._subscription is subscription
        assert not here._ahead
        assert caplog.text.count("did not come back") == 1
        await client.leave()
        await plain.leave()


async def test_a_subscription_that_still_delivers_is_not_replaced(monkeypatch: pytest.MonkeyPatch) -> None:
    async with two_workers() as (link, here, there):
        client = await listening(here)
        await here.broadcast(TOPIC, "first")
        monkeypatch.setattr(_hub, "_ECHO_TIMEOUT", 0.01)
        monkeypatch.setattr(_hub, "_SILENCE_TIMEOUT", 0.05)
        subscription = here._subscription
        link.loses_own = True
        await here.broadcast(TOPIC, "own")
        assert here._silence is not None
        await there.broadcast(TOPIC, "other")
        async with asyncio.timeout(5):
            while here._silence is not None:
                await asyncio.sleep(0.01)
        assert here._subscription is subscription
        assert [await client.next() for _ in range(3)] == ["first", "own", "other"]
        await client.leave()


async def test_a_backend_that_never_returns_own_messages_loses_none(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """It worked before 1.17: one broadcast waits, one warning, and the subscription stays."""
    monkeypatch.setattr(_hub, "_ECHO_TIMEOUT", 0.01)
    monkeypatch.setattr(_hub, "_SILENCE_TIMEOUT", 0.02)
    async with two_workers() as (link, here, there):
        link.loses_own = True
        client, subscription = await listening(here), here._subscription
        assert await here.broadcast(TOPIC, 0) == 1
        monkeypatch.setattr(_hub, "_ECHO_TIMEOUT", 60)
        for n in range(1, 5):
            assert await asyncio.wait_for(here.broadcast(TOPIC, n), 5) == 1
        await asyncio.sleep(0.1)
        await there.broadcast(TOPIC, 5)

        assert [await client.next() for _ in range(6)] == list(range(6))
        assert here._subscription is subscription
        assert caplog.text.count("did not come back") == 1
        await client.leave()


async def test_a_broadcast_that_came_back_succeeded_although_the_answer_did_not_come(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_hub, "_ECHO_TIMEOUT", 0.05)
    async with two_workers() as (link, here, _):
        client = await listening(here)
        link.answers.open.clear()

        assert await asyncio.wait_for(here.broadcast(TOPIC, "own"), 5) == 1
        assert await client.next() == "own"
        await client.leave()


@pytest.mark.parametrize("cancelled", [False, True])
async def test_a_message_whose_broadcast_failed_is_delivered_when_it_was_published(cancelled: bool) -> None:
    async with two_workers() as (link, here, there):
        client = await listening(here)

        async def lose_the_answer(message: Any, history: HistoryConfig) -> str:
            await asyncio.sleep(0)
            await link.inner.publish_retained(message, history)
            raise ConnectionError("the answer was lost")

        link.publish_retained = lose_the_answer  # type: ignore[method-assign]
        own = asyncio.ensure_future(here.broadcast(TOPIC, "own"))
        await asyncio.sleep(0)
        if cancelled:
            own.cancel()
        with pytest.raises(asyncio.CancelledError if cancelled else ConnectionError):
            await own
        await there.broadcast(TOPIC, "other")

        assert [await client.next(), await client.next()] == ["own", "other"]
        await client.leave()


@pytest.mark.parametrize("fails", [False, True])
async def test_who_joined_during_a_broadcast_gets_it_in_its_place(fails: bool) -> None:
    """The broadcast does not wait for it to come back: nobody was here when it began."""
    async with two_workers() as (link, here, there):
        begun, joined, answer = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def publish(message: Any, history: HistoryConfig) -> str:
            begun.set()
            await joined.wait()
            message_id = await link.inner.publish_retained(message, history)
            await answer.wait()
            if fails:
                raise ConnectionError("the answer was lost")
            return message_id

        link.publish_retained = publish  # type: ignore[method-assign]
        own = asyncio.ensure_future(here.broadcast(TOPIC, "own"))
        await soon(begun)
        client = await listening(here)
        joined.set()
        await asyncio.sleep(0)
        await there.broadcast(TOPIC, "other")

        assert [await client.next(), await client.next()] == ["own", "other"]
        answer.set()
        assert await own == 1
        await there.broadcast(TOPIC, "last")
        assert await client.next() == "last"
        await client.leave()


async def test_a_subscription_that_went_silent_is_replaced(monkeypatch: pytest.MonkeyPatch) -> None:
    """Once: until an own message comes back over the new one, it is left alone."""
    monkeypatch.setattr(_hub, "_BACKOFF_FIRST", 0.001)
    async with two_workers() as (link, here, there):
        client = await listening(here)
        assert await here.broadcast(TOPIC, 0) == 1
        monkeypatch.setattr(_hub, "_ECHO_TIMEOUT", 0.01)
        monkeypatch.setattr(_hub, "_SILENCE_TIMEOUT", 0.03)
        silent = here._subscription
        link.loses_own = True
        assert await here.broadcast(TOPIC, 1) == 1
        assert [await client.next() for _ in range(3)] == [0, 1, "channels.gap"]
        replaced = here._subscription
        assert replaced is not silent

        assert await here.broadcast(TOPIC, 2) == 1
        assert here._silence is None
        assert here._subscription is replaced
        link.loses_own = False
        await here.broadcast(TOPIC, 3)
        await there.broadcast(TOPIC, 4)
        assert [await client.next() for _ in range(3)] == [2, 3, 4]
        assert here._returns_own
        await client.leave()


async def test_failed_broadcasts_during_an_outage_give_one_gap_afterwards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_hub, "_BACKOFF_FIRST", 0.001)
    async with two_workers() as (link, here, there):
        client = await listening(here)
        link.connecting.open.clear()
        await here._subscription.aclose()  # type: ignore[union-attr]
        await soon(link.connecting.waiting)

        async def refuse(message: Any, history: HistoryConfig) -> str:
            raise ConnectionError("down")

        link.publish_retained = refuse  # type: ignore[method-assign]
        for _ in range(3):
            with pytest.raises(ConnectionError):
                await here.broadcast(TOPIC, "own")
        link.connecting.open.set()
        assert await client.next() == "channels.gap"
        await there.broadcast(TOPIC, "other")
        assert await client.next() == "other"
        await client.leave()


async def test_a_message_that_comes_back_at_the_last_moment_is_delivered_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_hub, "_ECHO_TIMEOUT", 0.05)
    async with two_workers() as (link, here, there):
        client = await listening(here)
        subscription = here._subscription
        link.incoming.open.clear()
        own = asyncio.ensure_future(here.broadcast(TOPIC, "own"))
        await soon(link.incoming.waiting)
        link.incoming.open.set()
        time.sleep(0.1)  # the message and the end of the wait are due in the same step of the loop

        assert await own == 1
        assert here._subscription is subscription
        await there.broadcast(TOPIC, "other")
        assert [await client.next(), await client.next()] == ["own", "other"]
        await client.leave()

"""The ``PubSub`` backplane protocol and the in-memory backend (private module)."""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections import OrderedDict, deque
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import replace
from typing import Any, Protocol, runtime_checkable

from ._types import ChannelMessage, HistoryConfig, HistoryReplay, require_positive_int, split_glob

logger = logging.getLogger("lauren")


@runtime_checkable
class Subscription(Protocol):
    """An open interest in topics: an async iterator and an async context manager.

    Topics are active once ``__aenter__`` returned; a topic added later is active
    once :meth:`add` returned. Iteration ends after :meth:`aclose` and raises when
    the connection to the backend is lost (the hub then resubscribes). All
    methods are idempotent. A subscription buffers a bounded number of
    messages and drops the oldest beyond it.
    """

    def __aiter__(self) -> AsyncIterator[ChannelMessage]: ...
    async def __aenter__(self) -> Any: ...
    async def __aexit__(self, *exc: object) -> None: ...
    async def add(self, *topics: str) -> None: ...
    async def remove(self, *topics: str) -> None: ...
    async def aclose(self) -> None: ...


@runtime_checkable
class PubSub(Protocol):
    """A message backplane shared by every node (worker process) of an application.

    Delivery is at most once. Messages one publisher awaits one after another
    on one topic arrive in that order; nothing is promised across publishers
    (see :class:`HistoryPubSub` for retained messages).
    A node also receives its own messages back, with their ``headers``. ``publish`` never waits for subscribers and raises when
    the backend is unreachable. A backend that is not shared between processes
    sets ``distributed = False``.
    """

    node_id: str
    """Unique per instance; stamped on every message this node publishes."""

    async def start(self) -> None:
        """Open connections. Called once when the app starts, before any subscription."""

    async def close(self) -> None:
        """End every subscription and release connections. Called once at shutdown."""

    async def publish(self, message: ChannelMessage) -> str:
        """Send ``message`` to the subscribers of its topic; return the id it was given."""

    def subscribe(self, *topics: str, patterns: Sequence[str] = ()) -> Subscription:
        """Prepare a subscription to ``topics`` and to prefix ``patterns`` (``"room:*"``)."""


@runtime_checkable
class HistoryPubSub(PubSub, Protocol):
    """A backend that can also keep recent messages (needed for ``history=``).

    Ids are opaque printable ASCII without spaces, commas or newlines, and
    increase along the topic's stream.

    Every subscription receives the retained messages of a topic in the order of its
    history, whichever node published them, its own included. Append and publish in one
    atomic step (one Lua script on Redis): in two steps, messages of two nodes can swap
    in between, and a client that resumes after the second never gets the first.
    """

    async def publish_retained(self, message: ChannelMessage, history: HistoryConfig) -> str:
        """Append ``message`` to its topic's history, trim it to ``history``, and publish it."""

    async def replay(self, topic: str, after: str) -> HistoryReplay:
        """The retained messages after id ``after``, or a gap. ``after`` is untrusted input."""


# ---------------------------------------------------------------------------
# In-memory backend
# ---------------------------------------------------------------------------


class _Ring:
    """The retained tail of one topic."""

    __slots__ = ("items", "evicted")

    def __init__(self, evicted: int) -> None:
        #: ``(sequence, expires_at, message)``, oldest first.
        self.items: deque[tuple[int, float, ChannelMessage]] = deque()
        #: Highest sequence number that is no longer retained.
        self.evicted = evicted

    def trim(self, now: float, size: int | None = None) -> None:
        items = self.items
        while items and (items[0][1] <= now or (size is not None and len(items) > size)):
            self.evicted = items.popleft()[0]


class _MemoryBus:
    """What linked :class:`InMemoryPubSub` nodes share. Never a module global."""

    def __init__(self, clock: Callable[[], float], max_history_topics: int) -> None:
        self.clock = clock
        self.max_history_topics = max_history_topics
        self.epoch = uuid.uuid4().hex[:12]
        self.sequence = 0
        self.subscriptions: list[_MemorySubscription] = []
        self.rings: OrderedDict[str, _Ring] = OrderedDict()

    def publish(self, message: ChannelMessage, history: HistoryConfig | None) -> str:
        self.sequence += 1
        message = replace(message, id=f"{self.epoch}-{self.sequence}")
        if history is not None:
            self._retain(message, history)
        for subscription in self.subscriptions:
            subscription._offer(message)
        assert message.id is not None
        return message.id

    def _retain(self, message: ChannelMessage, history: HistoryConfig) -> None:
        now = self.clock()
        ring = self.rings.pop(message.topic, None) or _Ring(self.sequence - 1)
        self.rings[message.topic] = ring  # most recently used last
        ring.items.append(
            (self.sequence, float("inf") if history.ttl is None else now + history.ttl, message)
        )
        ring.trim(now, history.size)
        # Forget topics that fell silent: fully expired ones, then the least recently used.
        while len(self.rings) > 1:
            oldest = next(iter(self.rings))
            items = self.rings[oldest].items
            if len(self.rings) <= self.max_history_topics and items and items[-1][1] > now:
                break
            del self.rings[oldest]

    def replay(self, topic: str, after: str) -> HistoryReplay:
        epoch, _, number = after.rpartition("-")
        ring = self.rings.get(topic)
        if ring is None or epoch != self.epoch or not number.isdecimal() or len(number) > 20:
            return HistoryReplay(gap=True)
        ring.trim(self.clock())
        sequence = int(number)
        if not ring.evicted <= sequence <= self.sequence:
            return HistoryReplay(gap=True)
        return HistoryReplay(tuple(message for seq, _, message in ring.items if seq > sequence))


class _MemorySubscription:
    """A bounded buffer fed synchronously by the bus."""

    def __init__(self, bus: _MemoryBus, topics: Sequence[str], patterns: Sequence[str], buffer: int) -> None:
        self._bus = bus
        self._topics = set(topics)
        globs = [split_glob(pattern) for pattern in patterns]
        self._topics.update(literal for literal, wildcard in globs if not wildcard)
        self._prefixes = tuple(literal for literal, wildcard in globs if wildcard)
        self._buffer: deque[ChannelMessage] = deque(maxlen=buffer)
        self._wake = asyncio.Event()
        self._closed = False
        self._dropped = 0

    def _offer(self, message: ChannelMessage) -> None:
        if message.topic not in self._topics and not message.topic.startswith(self._prefixes or ("\0",)):
            return
        if len(self._buffer) == self._buffer.maxlen:
            if not self._dropped:
                logger.warning("InMemoryPubSub: a subscriber is falling behind; dropping its oldest messages")
            self._dropped += 1
        self._buffer.append(message)
        self._wake.set()

    async def __aenter__(self) -> _MemorySubscription:
        if not self._closed and self not in self._bus.subscriptions:
            self._bus.subscriptions.append(self)
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    def __aiter__(self) -> _MemorySubscription:
        return self

    async def __anext__(self) -> ChannelMessage:
        while not self._buffer:
            if self._closed:
                raise StopAsyncIteration
            self._dropped = 0
            self._wake.clear()
            await self._wake.wait()
        return self._buffer.popleft()

    async def add(self, *topics: str) -> None:
        self._topics.update(topics)

    async def remove(self, *topics: str) -> None:
        self._topics.difference_update(topics)

    async def aclose(self) -> None:
        self._closed = True
        self._buffer.clear()
        self._wake.set()
        if self in self._bus.subscriptions:
            self._bus.subscriptions.remove(self)


class InMemoryPubSub:
    """The default backend: one process, no network, history included.

    ``buffer`` bounds each subscription and ``max_history_topics`` the number
    of topics whose history is kept (the least recently used are forgotten).
    :meth:`cluster` builds several linked nodes so a test can run two apps that
    behave like two workers.
    """

    def __init__(
        self,
        *,
        buffer: int = 10_000,
        max_history_topics: int = 10_000,
        clock: Callable[[], float] = time.monotonic,
        _bus: _MemoryBus | None = None,
    ) -> None:
        require_positive_int("InMemoryPubSub", "buffer", buffer)
        require_positive_int("InMemoryPubSub", "max_history_topics", max_history_topics)
        self.node_id = uuid.uuid4().hex
        self.distributed = _bus is not None
        self._bus = _bus if _bus is not None else _MemoryBus(clock, max_history_topics)
        self._buffer = buffer
        self._subscriptions: list[_MemorySubscription] = []
        self._closed = False

    @classmethod
    def cluster(
        cls,
        n: int,
        *,
        buffer: int = 10_000,
        max_history_topics: int = 10_000,
        clock: Callable[[], float] = time.monotonic,
    ) -> list[InMemoryPubSub]:
        """``n`` nodes sharing one in-process bus, each with its own ``node_id``."""
        require_positive_int("InMemoryPubSub.cluster", "n", n)
        bus = _MemoryBus(clock, max_history_topics)
        return [
            cls(buffer=buffer, max_history_topics=max_history_topics, clock=clock, _bus=bus) for _ in range(n)
        ]

    async def start(self) -> None:
        self._closed = False

    async def close(self) -> None:
        self._closed = True
        subscriptions, self._subscriptions = self._subscriptions, []
        for subscription in subscriptions:
            await subscription.aclose()

    def _check_open(self) -> None:
        if self._closed:
            raise RuntimeError("InMemoryPubSub is closed")

    async def publish(self, message: ChannelMessage) -> str:
        self._check_open()
        return self._bus.publish(message, None)

    async def publish_retained(self, message: ChannelMessage, history: HistoryConfig) -> str:
        self._check_open()
        return self._bus.publish(message, history)

    async def replay(self, topic: str, after: str) -> HistoryReplay:
        self._check_open()
        return self._bus.replay(topic, after)

    def subscribe(self, *topics: str, patterns: Sequence[str] = ()) -> _MemorySubscription:
        self._check_open()
        subscription = _MemorySubscription(self._bus, topics, patterns, self._buffer)
        self._subscriptions = [s for s in self._subscriptions if not s._closed]
        self._subscriptions.append(subscription)
        return subscription

    def __repr__(self) -> str:
        return f"InMemoryPubSub(node_id={self.node_id!r})"

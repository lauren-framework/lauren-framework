"""Contract suites for channel backends: ``PubSub`` and ``PresenceStore``.

Core's in-memory backends and any networked one, from an extension package or
your own, prove themselves with the same checks::

    import pytest
    from lauren.channels import InMemoryPubSub
    from lauren.testing.channels_contract import PUBSUB_CONTRACT_CHECKS, run_pubsub_contract


    @pytest.mark.parametrize("check", PUBSUB_CONTRACT_CHECKS)
    async def test_pubsub_contract(check: str) -> None:
        await run_pubsub_contract(InMemoryPubSub.cluster, checks=[check])

``make_nodes(n)`` returns ``n`` new backends that see each other's messages and
nobody else's (a networked backend picks a random key prefix per call); it may
be async. The suite starts and closes them. ``settle`` is how long a message may
take to arrive, and how long the suite waits to be sure that none does.

``run_presence_store_contract(make_store, advance=...)`` does the same for a
presence store; ``advance(seconds)`` moves the store's clock (or sleeps).
"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Sequence
from contextlib import asynccontextmanager
from typing import Any

from ..channels import (
    ChannelMessage,
    HistoryConfig,
    HistoryPubSub,
    PresenceEntry,
    PresenceStore,
    PubSub,
    Subscription,
)

MakeNodes = Callable[[int], "Sequence[PubSub] | Awaitable[Sequence[PubSub]]"]
MakeStore = Callable[[], "PresenceStore | Awaitable[PresenceStore]"]
Advance = Callable[[float], Any]


def _expect(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(f"channels backend contract violated: {message}")


async def _maybe(value: Any) -> Any:
    return await value if inspect.isawaitable(value) else value


async def _call(store: Any, name: str) -> None:
    """Run a lifecycle method the store may not have."""
    method = getattr(store, name, None)
    if method is not None:
        await _maybe(method())


@asynccontextmanager
async def _nodes(make: MakeNodes, count: int) -> AsyncIterator[Sequence[Any]]:
    nodes = await _maybe(make(count))
    _expect(len(nodes) == count, f"make_nodes({count}) returns {count} backends")
    started = []
    try:
        for node in nodes:
            await node.start()
            started.append(node)
        yield nodes
    finally:
        for node in started:
            await node.close()


def _message(topic: str, data: bytes = b'"x"', **fields: Any) -> ChannelMessage:
    return ChannelMessage(topic=topic, event=fields.pop("event", "e"), data=data, **fields)


async def _take(subscription: Subscription, count: int, settle: float) -> list[ChannelMessage]:
    """The next ``count`` messages (fails when they do not arrive in time)."""
    received: list[ChannelMessage] = []
    iterator = subscription.__aiter__()
    try:
        async with asyncio.timeout(settle):
            while len(received) < count:
                received.append(await iterator.__anext__())
    except TimeoutError:
        raise AssertionError(
            f"channels backend contract violated: {len(received)} of {count} messages arrived within {settle}s"
        ) from None
    return received


async def _marker(node: Any, subscription: Subscription, topic: str, settle: float) -> list[bytes]:
    """Publish a marker and return the payloads that arrived before it."""
    await node.publish(_message(topic, b'"marker"'))
    before: list[bytes] = []
    while True:
        (message,) = await _take(subscription, 1, settle)
        if message.data == b'"marker"':
            return before
        before.append(message.data)


# ---------------------------------------------------------------------------
# PubSub checks
# ---------------------------------------------------------------------------


async def _shape(make: MakeNodes, settle: float) -> None:
    async with _nodes(make, 2) as (a, b):
        for node in (a, b):
            _expect(isinstance(node, PubSub), "the backend implements PubSub")
            _expect(isinstance(node.node_id, str) and bool(node.node_id), "node_id is a nonempty string")
            _expect(isinstance(node.subscribe("t"), Subscription), "subscribe() returns a Subscription")
        _expect(a.node_id != b.node_id, "every node has its own node_id")


async def _round_trip(make: MakeNodes, settle: float) -> None:
    messages = [
        _message(
            "room:été 1",
            '{"text":"é"}'.encode(),
            origin_node="n1",
            exclude=frozenset({"c1", "c2"}),
            headers={"h": "1"},
        ),
        _message("room:été 1", "plain é".encode(), event=None, format="text"),
        _message("room:été 1", b"\x00\xff\x80", event=None, format="bytes"),
        _message(
            "room:été 1", b'[1,{"_placeholder":true,"num":0}]', format="args", attachments=(b"\x00\xff",)
        ),
    ]
    async with _nodes(make, 2) as (a, b), b.subscribe("room:été 1") as subscription:
        ids = [await a.publish(message) for message in messages]
        received = await _take(subscription, len(messages), settle)
    _expect(all(isinstance(i, str) and i for i in ids), "publish() returns a nonempty id")
    for sent, got in zip(messages, received):
        for name in ("topic", "event", "data", "origin_node", "exclude", "format", "attachments"):
            _expect(getattr(got, name) == getattr(sent, name), f"{name} survives the trip unchanged")
        _expect(dict(got.headers) == dict(sent.headers), "headers survive the trip unchanged")


async def _own_messages(make: MakeNodes, settle: float) -> None:
    async with _nodes(make, 1) as (node,), node.subscribe("t") as subscription:
        await node.publish(_message("t", b"1", origin_node=node.node_id))
        (message,) = await _take(subscription, 1, settle)
        _expect(message.origin_node == node.node_id, "a node receives its own messages, marked as such")


async def _publisher_order(make: MakeNodes, settle: float) -> None:
    async with _nodes(make, 2) as (a, b), b.subscribe("t") as subscription:
        for index in range(200):
            await a.publish(_message("t", str(index).encode()))
        received = await _take(subscription, 200, settle)
    _expect(
        [message.data for message in received] == [str(index).encode() for index in range(200)],
        "one publisher's messages on a topic arrive once each, in order",
    )


async def _topic_isolation(make: MakeNodes, settle: float) -> None:
    async with _nodes(make, 2) as (a, b), b.subscribe("room:1") as subscription:
        for topic in ("room:10", "room:", "room:*", "ROOM:1"):
            await a.publish(_message(topic, topic.encode()))
        _expect(await _marker(a, subscription, "room:1", settle) == [], "only exact topics are delivered")


async def _patterns(make: MakeNodes, settle: float) -> None:
    async with (
        _nodes(make, 2) as (a, b),
        b.subscribe("exact", patterns=["room:*", "a?[b]:*"]) as subscription,
    ):
        for topic in ("room:1", "other", "exact", "room:2:x", "axb:1", "a?[b]:1", "roo"):
            await a.publish(_message(topic, topic.encode()))
        before = await _marker(a, subscription, "exact", settle)
    _expect(
        sorted(before) == [b"a?[b]:1", b"exact", b"room:1", b"room:2:x"],
        "a pattern is a literal prefix followed by '*' (no other character is special)",
    )


async def _overlap_once(make: MakeNodes, settle: float) -> None:
    async with _nodes(make, 2) as (a, b), b.subscribe("room:1", patterns=["room:*"]) as subscription:
        await a.publish(_message("room:1", b"1"))
        before = await _marker(a, subscription, "room:1", settle)
    _expect(before == [b"1"], "a message matching a topic and a pattern is delivered once")


async def _add_remove(make: MakeNodes, settle: float) -> None:
    async with _nodes(make, 2) as (a, b), b.subscribe("keep") as subscription:
        await subscription.add("extra", "extra2")
        await subscription.add("extra")
        await a.publish(_message("extra", b"1"))
        (message,) = await _take(subscription, 1, settle)
        _expect(message.data == b"1", "a topic is active as soon as add() returned")
        await subscription.remove("extra")
        await subscription.remove("extra", "never-added")
        await a.publish(_message("extra", b"2"))
        _expect(
            await _marker(a, subscription, "keep", settle) == [], "remove() stops deliveries, once is enough"
        )


async def _start_empty(make: MakeNodes, settle: float) -> None:
    async with _nodes(make, 1) as (node,), node.subscribe() as subscription:
        await subscription.add("t")
        await node.publish(_message("t", b"1"))
        await _take(subscription, 1, settle)


async def _independent_subscriptions(make: MakeNodes, settle: float) -> None:
    async with _nodes(make, 1) as (node,), node.subscribe("t") as first:
        async with node.subscribe("t") as second:
            await node.publish(_message("t", b"1"))
            for subscription in (first, second):
                _expect(
                    (await _take(subscription, 1, settle))[0].data == b"1", "each subscription gets a copy"
                )
        await node.publish(_message("t", b"2"))
        _expect(
            (await _take(first, 1, settle))[0].data == b"2", "closing one subscription leaves others alone"
        )


async def _no_waiting_for_subscribers(make: MakeNodes, settle: float) -> None:
    async with _nodes(make, 1) as (node,), node.subscribe("t"):
        try:
            async with asyncio.timeout(max(settle, 5.0)):
                for _ in range(500):
                    await node.publish(_message("t", b"x" * 1000))
        except TimeoutError:
            raise AssertionError(
                "channels backend contract violated: publish() waits for a subscriber that does not read"
            ) from None


async def _close_ends_iteration(make: MakeNodes, settle: float) -> None:
    async def drain(subscription: Subscription) -> None:
        async for _ in subscription:
            pass

    async with _nodes(make, 1) as (node,):
        async with node.subscribe("t") as subscription:
            reader = asyncio.create_task(drain(subscription))
            await asyncio.sleep(0.01)
            await subscription.aclose()
            await subscription.aclose()
            done, _ = await asyncio.wait({reader}, timeout=settle)
            reader.cancel()
            _expect(
                bool(done) and reader.exception() is None,
                "aclose() ends a waiting iteration; it is idempotent",
            )


async def _cancel_safe(make: MakeNodes, settle: float) -> None:
    async with _nodes(make, 1) as (node,), node.subscribe("t") as subscription:
        waiting = asyncio.ensure_future(subscription.__aiter__().__anext__())
        await asyncio.sleep(0.01)
        waiting.cancel()
        await asyncio.wait({waiting})
        await node.publish(_message("t", b"1"))
        (message,) = await _take(subscription, 1, settle)
        _expect(message.data == b"1", "cancelling a waiting read loses no message")


_PUBSUB_CHECKS: dict[str, Callable[[MakeNodes, float], Awaitable[None]]] = {
    "shape": _shape,
    "round_trip": _round_trip,
    "own_messages": _own_messages,
    "publisher_order": _publisher_order,
    "topic_isolation": _topic_isolation,
    "patterns": _patterns,
    "overlap_once": _overlap_once,
    "add_remove": _add_remove,
    "start_empty": _start_empty,
    "independent_subscriptions": _independent_subscriptions,
    "no_waiting_for_subscribers": _no_waiting_for_subscribers,
    "close_ends_iteration": _close_ends_iteration,
    "cancel_safe": _cancel_safe,
}


async def _one_order(make: MakeNodes, settle: float) -> None:
    topics = ["t1", "t2", "t3", "t4"]
    async with (
        _nodes(make, 3) as nodes,
        nodes[0].subscribe(*topics) as first,
        nodes[1].subscribe(topics[0]) as second,
    ):
        await second.add(*topics[1:])

        async def talk(index: int) -> None:
            for n in range(40):
                topic = topics[(index + n) % len(topics)]
                await nodes[index % len(nodes)].publish(_message(topic, f"{index}.{n}".encode()))

        await asyncio.gather(*(talk(index) for index in range(6)))
        # Accepted one after the other, on other topics and through other nodes.
        for n in range(40):
            await nodes[n % len(nodes)].publish(_message(topics[n * 3 % len(topics)], f"last.{n}".encode()))
        orders = [[m.data for m in await _take(each, 280, settle)] for each in (first, second)]
    _expect(orders[0] == orders[1], "two subscriptions receive the messages of all topics in the same order")
    _expect(
        orders[0][240:] == [f"last.{n}".encode() for n in range(40)],
        "a message published after another one was accepted arrives after it, whatever their topics and nodes",
    )


_ORDER_CHECKS: dict[str, Callable[[MakeNodes, float], Awaitable[None]]] = {"one_order": _one_order}


# ---------------------------------------------------------------------------
# History checks (backends implementing HistoryPubSub)
# ---------------------------------------------------------------------------

_KEEP = HistoryConfig(size=3, ttl=60.0)


async def _history_shape(make: MakeNodes, settle: float) -> None:
    async with _nodes(make, 1) as (node,):
        _expect(isinstance(node, HistoryPubSub), "the backend implements HistoryPubSub")
        message_id = await node.publish_retained(_message("t"), _KEEP)
    _expect(
        message_id.isascii() and message_id.isprintable() and not set(message_id) & {",", " "},
        "ids are printable ASCII without spaces or commas",
    )


async def _history_live(make: MakeNodes, settle: float) -> None:
    async with _nodes(make, 2) as (a, b), a.subscribe("t") as own, b.subscribe("t") as other:
        sent = _message("t", b"1", origin_node=a.node_id, headers={"h": "1"})
        message_id = await a.publish_retained(sent, _KEEP)
        for subscription, whose in ((other, "another node"), (own, "the node that published it")):
            (message,) = await _take(subscription, 1, settle)
            _expect(
                message.id == message_id,
                f"a retained message is delivered live to {whose}, with the id publish returned",
            )
            _expect(
                message.origin_node == a.node_id and dict(message.headers) == {"h": "1"},
                f"a retained message reaches {whose} with its headers and origin_node",
            )


async def _history_replay(make: MakeNodes, settle: float) -> None:
    async with _nodes(make, 2) as (a, b):
        ids = [await a.publish_retained(_message("t", str(index).encode()), _KEEP) for index in range(3)]
        await a.publish_retained(_message("other", b"x"), _KEEP)
        replay = await b.replay("t", ids[0])
        _expect(not replay.gap, "nothing was missed after a retained id")
        _expect(
            [(message.id, message.data) for message in replay.messages] == [(ids[1], b"1"), (ids[2], b"2")],
            "replay() returns what followed the id on that topic, oldest first, on every node",
        )
        latest = await b.replay("t", ids[2])
        _expect(not latest.gap and not latest.messages, "nothing follows the newest id")


async def _history_gap(make: MakeNodes, settle: float) -> None:
    async with _nodes(make, 1) as (node,):
        ids = [await node.publish_retained(_message("t", str(index).encode()), _KEEP) for index in range(6)]
        for name, after in (
            ("an id older than the retained messages", ids[0]),
            ("a malformed id", "x"),
            ("an id with odd characters", "é\n\x00-٣"),
            ("an empty-looking id", "-"),
        ):
            replay = await node.replay("t", after)
            _expect(replay.gap and not replay.messages, f"{name} is a gap without messages, not an error")
        _expect((await node.replay("never-used", ids[0])).gap, "an unknown topic is a gap")


async def _history_unretained(make: MakeNodes, settle: float) -> None:
    async with _nodes(make, 1) as (node,):
        first = await node.publish_retained(_message("t", b"1"), _KEEP)
        await node.publish(_message("t", b"2"))
        replay = await node.replay("t", first)
        _expect(not replay.gap and not replay.messages, "publish() leaves the history alone")


async def _history_order(make: MakeNodes, settle: float) -> None:
    keep = HistoryConfig(size=1000, ttl=60.0)
    async with _nodes(make, 2) as (a, b), a.subscribe("t") as first, b.subscribe("t") as second:
        start = await a.publish_retained(_message("t", b"start"), keep)

        async def talk(node: Any, name: str) -> None:
            for index in range(25):
                await node.publish_retained(_message("t", f"{name}.{index}".encode()), keep)

        await asyncio.gather(*(talk(node, f"{n}{i}") for n, node in (("a", a), ("b", b)) for i in range(4)))
        kept = [message.id for message in (await a.replay("t", start)).messages]
        orders = [[m.id for m in await _take(each, 201, settle)] for each in (first, second)]
    _expect(len(kept) == 200, "replay() returns every retained message")
    _expect(
        all(order == [start, *kept] for order in orders),
        "every subscription receives the messages of all nodes in the order of the history",
    )


_HISTORY_CHECKS: dict[str, Callable[[MakeNodes, float], Awaitable[None]]] = {
    "history_shape": _history_shape,
    "history_live": _history_live,
    "history_replay": _history_replay,
    "history_gap": _history_gap,
    "history_unretained": _history_unretained,
    "history_order": _history_order,
}


# ---------------------------------------------------------------------------
# PresenceStore checks
# ---------------------------------------------------------------------------

_TTL = 1.0


def _entry(topic: str, node: str, connection: str, *, key: str = "u", ref: str = "r") -> PresenceEntry:
    return PresenceEntry(topic, key, {"name": "é", "n": 1}, ref, node, connection)


def _ids(entries: Iterable[PresenceEntry]) -> list[tuple[str, str]]:
    return sorted((entry.node_id, entry.connection_id) for entry in entries)


async def _presence_track(store: PresenceStore, advance: Advance | None) -> None:
    _expect(isinstance(store, PresenceStore), "the store implements PresenceStore")
    _expect(list(await store.list("t")) == [], "an unused topic is empty")
    entry = _entry("t", "n1", "c1")
    await store.track(entry, _TTL)
    await store.track(_entry("t", "n2", "c1"), _TTL)
    await store.track(_entry("other", "n1", "c1"), _TTL)
    found = await store.list("t")
    _expect(_ids(found) == [("n1", "c1"), ("n2", "c1")], "list() returns the topic's entries of every node")
    _expect(entry in [PresenceEntry(**_fields(item)) for item in found], "an entry is stored unchanged")


def _fields(entry: PresenceEntry) -> dict[str, Any]:
    return {
        "topic": entry.topic,
        "key": entry.key,
        "meta": dict(entry.meta),
        "ref": entry.ref,
        "node_id": entry.node_id,
        "connection_id": entry.connection_id,
    }


async def _presence_replace(store: PresenceStore, advance: Advance | None) -> None:
    await store.track(_entry("t", "n1", "c1", ref="r1"), _TTL)
    await store.track(_entry("t", "n1", "c1", ref="r2"), _TTL)
    _expect(
        [entry.ref for entry in await store.list("t")] == ["r2"], "track() replaces the connection's entry"
    )


async def _presence_untrack(store: PresenceStore, advance: Advance | None) -> None:
    await store.track(_entry("t", "n1", "c1"), _TTL)
    await store.track(_entry("t", "n1", "c2"), _TTL)
    await store.untrack("t", "n1", "c1")
    await store.untrack("t", "n1", "c1")
    await store.untrack("nowhere", "n9", "c9")
    _expect(_ids(await store.list("t")) == [("n1", "c2")], "untrack() removes one entry and is idempotent")


async def _presence_touch(store: PresenceStore, advance: Advance | None) -> None:
    _expect(await store.touch_node("n1", _TTL) is False, "touch_node() is False for a node without entries")
    await store.track(_entry("t", "n1", "c1"), _TTL)
    _expect(await store.touch_node("n1", _TTL) is True, "touch_node() is True for a node with entries")


async def _presence_expiry(store: PresenceStore, advance: Advance | None) -> None:
    assert advance is not None
    await store.track(_entry("t", "alive", "c1"), _TTL)
    await store.track(_entry("t", "dead", "c1"), _TTL)
    await store.track(_entry("t2", "dead", "c2"), _TTL)
    _expect(list(await store.expire()) == [], "expire() leaves live nodes alone")
    await _maybe(advance(_TTL * 0.6))
    await store.touch_node("alive", _TTL)
    await _maybe(advance(_TTL * 0.6))
    _expect(_ids(await store.list("t")) == [("alive", "c1")], "list() hides the entries of an expired node")
    results = await asyncio.gather(*(store.expire() for _ in range(5)))
    _expect(
        _ids(entry for result in results for entry in result) == [("dead", "c1"), ("dead", "c2")],
        "concurrent expire() calls return each expired entry exactly once",
    )
    _expect(await store.touch_node("dead", _TTL) is False, "an expired node is forgotten")
    _expect(_ids(await store.list("t")) == [("alive", "c1")], "touch_node() kept the other node's entries")


_PRESENCE_CHECKS: dict[str, Callable[[PresenceStore, Advance | None], Awaitable[None]]] = {
    "track": _presence_track,
    "replace": _presence_replace,
    "untrack": _presence_untrack,
    "touch": _presence_touch,
    "expiry": _presence_expiry,
}


# ---------------------------------------------------------------------------
# Runners
# ---------------------------------------------------------------------------

#: Names of the checks every ``PubSub`` must pass, for ``pytest.mark.parametrize``.
PUBSUB_CONTRACT_CHECKS: tuple[str, ...] = tuple(_PUBSUB_CHECKS)
#: Names of the additional checks for a backend used with ``SocketIORecovery(shared=True)``.
ORDER_CONTRACT_CHECKS: tuple[str, ...] = tuple(_ORDER_CHECKS)
#: Names of the additional checks a ``HistoryPubSub`` must pass.
HISTORY_CONTRACT_CHECKS: tuple[str, ...] = tuple(_HISTORY_CHECKS)
#: Names of the checks a ``PresenceStore`` must pass.
PRESENCE_CONTRACT_CHECKS: tuple[str, ...] = tuple(_PRESENCE_CHECKS)


def _select(checks: Iterable[str] | None, default: Iterable[str], known: Iterable[str]) -> list[str]:
    names = list(default if checks is None else checks)
    unknown = sorted(set(names) - set(known))
    if unknown:
        raise ValueError(f"unknown contract checks: {unknown}; known: {sorted(known)}")
    return names


async def run_pubsub_contract(
    make_nodes: MakeNodes, *, checks: Iterable[str] | None = None, settle: float = 5.0
) -> list[str]:
    """Run contract checks against backends from ``make_nodes``; return the names run.

    Runs :data:`PUBSUB_CONTRACT_CHECKS` by default; name
    :data:`HISTORY_CONTRACT_CHECKS` too for a backend that keeps history, and
    :data:`ORDER_CONTRACT_CHECKS` for one that Socket.IO clients move over. The
    first violation raises :class:`AssertionError`.
    """
    known = {**_PUBSUB_CHECKS, **_ORDER_CHECKS, **_HISTORY_CHECKS}
    names = _select(checks, _PUBSUB_CHECKS, known)
    for name in names:
        await known[name](make_nodes, settle)
    return names


async def run_presence_store_contract(
    make_store: MakeStore, *, advance: Advance | None = None, checks: Iterable[str] | None = None
) -> list[str]:
    """Run the presence-store checks, each on a new empty store; return the names run.

    ``advance(seconds)`` moves the store's clock forward (``asyncio.sleep`` for a
    networked store). The ``expiry`` check is skipped without it.
    """
    names = _select(checks, _PRESENCE_CHECKS, _PRESENCE_CHECKS)
    if advance is None:
        names = [name for name in names if name != "expiry"]
    for name in names:
        store = await _maybe(make_store())
        await _call(store, "start")
        try:
            await _PRESENCE_CHECKS[name](store, advance)
        finally:
            await _call(store, "close")
    return names


__all__ = [
    "HISTORY_CONTRACT_CHECKS",
    "ORDER_CONTRACT_CHECKS",
    "PRESENCE_CONTRACT_CHECKS",
    "PUBSUB_CONTRACT_CHECKS",
    "run_presence_store_contract",
    "run_pubsub_contract",
]

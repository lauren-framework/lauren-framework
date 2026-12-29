"""Presence: who is on a topic, across nodes (private module)."""

from __future__ import annotations

import asyncio
import builtins
import json
import logging
import time
import uuid
from collections import deque
from collections.abc import Callable, Coroutine, Iterable, Iterator, Mapping, Sequence, Sized
from contextlib import contextmanager
from dataclasses import dataclass, replace
from typing import Any, Protocol, TypedDict, TypeVar, runtime_checkable

from .._scheduling._clock import Clock, SystemClock
from ..websockets import AnyWebSocket, WebSocketError
from ._connection import Connection
from ._types import (
    EVENT_PRESENCE_DIFF,
    EVENT_PRESENCE_STATE,
    ChannelMessage,
    PresenceEntry,
    config_error,
    require_positive,
)

T = TypeVar("T")

logger = logging.getLogger("lauren")

#: Most changes in one ``presence.diff`` of the upkeep.
_MAX_CHANGES = 100

#: During an outage a client can connect again and again. Of the visitors whose entry or join failed, so that
#: probably nobody knows them, this many are cleaned up afterwards; more are not remembered.
_MAX_DOUBTFUL = 10_000

#: Seconds that tracking a user may wait for the store, if a sixth of the ``ttl`` is not longer.
_TRACK_TIMEOUT = 5.0

#: Seconds between two diffs with what a node missed, so that a big topic does not get all of them at once.
_CATCH_UP_PAUSE = 0.05


class PresenceMetas(TypedDict):
    """One key's connections: a meta object per tab or device, each with its ``ref``."""

    metas: list[dict[str, Any]]


class PresenceDiff(TypedDict):
    """Payload of the ``presence.diff`` event."""

    joins: dict[str, PresenceMetas]
    leaves: dict[str, PresenceMetas]


@runtime_checkable
class PresenceStore(Protocol):
    """Where presence entries live; shared by every node in a multi-worker app.

    Entries expire with their *node*: ``track`` and ``touch_node`` keep a node
    alive for ``ttl`` seconds, and once that passes ``list`` no longer returns
    its entries. A store that is not shared between processes sets
    ``distributed = False``. ``start()`` / ``close()``, when defined, run with the app.
    """

    async def track(self, entry: PresenceEntry, ttl: float) -> None:
        """Insert or replace the entry of ``(topic, node_id, connection_id)``; keep its node alive."""

    async def untrack(self, topic: str, node_id: str, connection_id: str) -> None:
        """Remove an entry; a no-op when it does not exist."""

    async def list(self, topic: str) -> Sequence[PresenceEntry]:
        """The live entries of ``topic``."""

    async def touch_node(self, node_id: str, ttl: float) -> bool:
        """Keep a node's entries alive; ``False`` when the store holds nothing for that node."""

    async def expire(self) -> Sequence[PresenceEntry]:
        """Remove the entries of dead nodes and return them, each to exactly one caller."""


class InMemoryPresenceStore:
    """Presence entries in process memory.

    Pass ``distributed=True`` when several nodes of an
    ``InMemoryPubSub.cluster`` share one store (tests).
    """

    def __init__(self, *, clock: Callable[[], float] = time.monotonic, distributed: bool = False) -> None:
        self.distributed = distributed
        self._clock = clock
        self._topics: dict[str, dict[tuple[str, str], PresenceEntry]] = {}
        #: node id → ``[deadline, {(topic, connection id)}]``
        self._nodes: dict[str, tuple[float, set[tuple[str, str]]]] = {}

    def _alive(self, node_id: str) -> bool:
        node = self._nodes.get(node_id)
        return node is not None and node[0] > self._clock()

    async def track(self, entry: PresenceEntry, ttl: float) -> None:
        keys = self._nodes[entry.node_id][1] if entry.node_id in self._nodes else set()
        keys.add((entry.topic, entry.connection_id))
        self._nodes[entry.node_id] = (self._clock() + ttl, keys)
        self._topics.setdefault(entry.topic, {})[(entry.node_id, entry.connection_id)] = entry

    async def untrack(self, topic: str, node_id: str, connection_id: str) -> None:
        self._remove(topic, node_id, connection_id)
        node = self._nodes.get(node_id)
        if node is not None:
            node[1].discard((topic, connection_id))
            if not node[1]:
                del self._nodes[node_id]

    def _remove(self, topic: str, node_id: str, connection_id: str) -> PresenceEntry | None:
        entries = self._topics.get(topic)
        if entries is None:
            return None
        removed = entries.pop((node_id, connection_id), None)
        if not entries:
            del self._topics[topic]
        return removed

    async def list(self, topic: str) -> Sequence[PresenceEntry]:
        return [entry for entry in self._topics.get(topic, {}).values() if self._alive(entry.node_id)]

    async def touch_node(self, node_id: str, ttl: float) -> bool:
        node = self._nodes.get(node_id)
        if node is None:
            return False
        self._nodes[node_id] = (self._clock() + ttl, node[1])
        return True

    async def expire(self) -> Sequence[PresenceEntry]:
        removed: list[PresenceEntry] = []
        for node_id in [node_id for node_id in self._nodes if not self._alive(node_id)]:
            for topic, connection_id in self._nodes.pop(node_id)[1]:
                entry = self._remove(topic, node_id, connection_id)
                if entry is not None:
                    removed.append(entry)
        return removed


@dataclass(frozen=True)
class PresenceConfig:
    """Presence settings of ``ChannelsModule.for_root(presence=...)``.

    ``ttl`` bounds how long the users of a crashed node stay listed; each node
    renews its entries every ``ttl / 3`` seconds. ``store`` is a
    :class:`PresenceStore` or a zero-argument factory called once per app
    (default: a per-app :class:`InMemoryPresenceStore`). ``clock`` replaces the
    real clock in tests (:class:`lauren.scheduling.ManualClock`).
    """

    ttl: float = 30.0
    store: PresenceStore | Callable[[], PresenceStore] | None = None
    clock: Clock | None = None

    def __post_init__(self) -> None:
        require_positive("PresenceConfig", "ttl", self.ttl)
        if self.clock is not None and not isinstance(self.clock, Clock):
            raise config_error(
                f"PresenceConfig(clock=...) must implement Clock, got {self.clock!r}", option="clock"
            )
        if self.store is not None and not isinstance(self.store, PresenceStore) and not callable(self.store):
            raise config_error(
                f"PresenceConfig(store=...) must implement PresenceStore, got {type(self.store).__name__}",
                reason="channels_backend_invalid",
                option="store",
            )


def build_store(config: PresenceConfig) -> PresenceStore:
    source = config.store
    if source is None:
        clock = config.clock or SystemClock()
        return InMemoryPresenceStore(clock=clock.monotonic)
    if not isinstance(source, type) and isinstance(source, PresenceStore):
        return source
    store = source()  # type: ignore[operator]
    if not isinstance(store, PresenceStore):
        raise config_error(
            f"the PresenceConfig(store=...) factory returned {type(store).__name__}, which does not "
            "implement PresenceStore",
            reason="channels_backend_invalid",
            option="store",
        )
    return store


def _metas(entries: Iterable[PresenceEntry]) -> dict[str, PresenceMetas]:
    out: dict[str, PresenceMetas] = {}
    for entry in entries:
        out.setdefault(entry.key, {"metas": []})["metas"].append({**entry.meta, "ref": entry.ref})
    return out


class _Hub(Protocol):
    """What presence needs from :class:`~lauren.channels.Channels`, which owns it."""

    _connections: dict[str, Connection]
    _topics: dict[str, Any]

    @property
    def node_id(self) -> str: ...
    def _find(self, ws: Any) -> Connection | None: ...
    def _member(self, ws: Any, topic: str) -> Connection: ...
    def _encode(self, data: Any) -> bytes: ...
    def _send_to(self, connection: Connection, event: str, data: Any) -> None: ...
    def _deliver_here(self, topic: str, event: str, payload: Any) -> None: ...
    def _spawn(self, coro: Coroutine[Any, Any, T]) -> asyncio.Task[T]: ...
    async def _atomic(self, coro: Coroutine[Any, Any, T]) -> T: ...
    async def _announce(
        self, topic: str, event: str, payload: Any, *, exclude: frozenset[str] = ...
    ) -> None: ...


class Presence:
    """Tracks which users are on a topic, over all of their tabs and all nodes.

    Inject it, or use ``channels.presence``. A tracked connection receives
    ``presence.state`` (everybody on the topic, itself included), then every
    member receives ``presence.diff`` events (``{"joins": ..., "leaves": ...}``).
    Both map a key to ``{"metas": [...]}``, one meta per connection, each with a
    unique ``ref``: apply diffs by ``ref``, so a repeated one changes nothing.
    A connection is untracked when it leaves the topic or disconnects.
    """

    def __init__(
        self, hub: _Hub, config: PresenceConfig, store: PresenceStore, *, node_local: bool, shared: bool
    ) -> None:
        self._hub = hub
        self._ttl = float(config.ttl)
        self._clock: Clock = config.clock or SystemClock()
        self._store = store
        #: The backplane spans nodes but the store does not: rosters are incomplete.
        self._node_local = node_local
        # What is left to do for (topic, connection id), oldest first; every beat tries again.
        #: Removals the store refused (it was unreachable).
        self._pending: dict[tuple[str, str], None] = {}
        #: Entries to register again, because the store forgot this node.
        self._forgotten: dict[tuple[str, str], None] = {}
        #: A call to the store failed, so it may have lost entries since.
        self._unsure = False
        #: The last heartbeat failed; and: the one before this one did, so the other nodes get a beat to come back.
        self._silent = self._spare = False
        #: There are users on other nodes, and the store knows them.
        self._shared = shared
        #: Then: whom the clients here may show, by topic and ``ref``: the key and the meta.
        self._known: dict[str, dict[str, tuple[str, dict[str, Any]]]] = {}
        #: Topics of which this node may have missed diffs, and the refs that the store did not list last time.
        self._stale: dict[str, set[str]] = {}
        #: While rosters are read: the topic, and the refs that left meanwhile.
        self._readings: dict[object, tuple[str, set[str]]] = {}
        #: The log already tells that too many visitors came during the outage.
        self._told_full = False
        #: Diffs the backend refused: the joins and the leaves of a topic, by ``ref``.
        self._unsent: dict[str, tuple[dict[str, PresenceEntry], dict[str, PresenceEntry]]] = {}
        #: The leaves in ``_unsent`` whose join was refused too, by ``ref``.
        self._doubtful: set[str] = set()

    # -- public API -----------------------------------------------------------

    async def track(
        self, ws: AnyWebSocket, topic: str, *, key: Any, meta: Mapping[str, Any] | None = None
    ) -> None:
        """List ``ws`` on ``topic`` (which it must have joined) under ``key``, usually the user id.

        ``meta`` is any JSON object clients should see. Tracking an already
        tracked connection replaces its entry.
        """
        name = str(key) if key is not None else ""
        if not name:
            raise ValueError("presence.track(key=...) must be a nonempty user key")
        if self._node_local:
            self._node_local = False
            logger.warning(
                "presence is tracked per process but the pub/sub backend spans processes; configure "
                "PresenceConfig(store=...) with a shared store to list users of every worker"
            )
        connection = self._hub._member(ws, topic)
        entry = self._entry(connection, topic, name, self._snapshot(meta or {}))
        await self._hub._atomic(self._track(connection, entry))

    async def update(self, ws: AnyWebSocket, topic: str, *, meta: Mapping[str, Any]) -> None:
        """Merge ``meta`` into the connection's entry and tell the topic."""
        connection = self._hub._member(ws, topic)
        await self._hub._atomic(self._update(connection, topic, self._snapshot(meta)))

    async def untrack(self, ws: AnyWebSocket, topic: str) -> None:
        """Remove the connection from the topic's roster. A no-op when it is not tracked."""
        connection = self._hub._find(ws)
        if connection is not None:
            await self._hub._atomic(self._untrack(connection, topic))

    async def list(self, topic: str) -> dict[str, builtins.list[dict[str, Any]]]:
        """Everybody on ``topic`` over all nodes: ``{key: [meta, ...]}``, one meta per connection."""
        return {key: value["metas"] for key, value in _metas(await self._store.list(topic)).items()}

    # -- operations (each runs to completion in its own task) --------------------

    def _snapshot(self, meta: Mapping[str, Any]) -> dict[str, Any]:
        """A JSON copy of ``meta``, encoded with the app's encoder."""
        value = json.loads(self._hub._encode(dict(meta)))
        assert isinstance(value, dict)
        value.pop("ref", None)
        return value

    def _entry(self, connection: Connection, topic: str, key: str, meta: dict[str, Any]) -> PresenceEntry:
        return PresenceEntry(topic, key, meta, uuid.uuid4().hex[:16], self._hub.node_id, connection.id)

    async def _track(self, connection: Connection, entry: PresenceEntry) -> None:
        topic = entry.topic
        async with connection.lock:
            if connection.closed or topic not in connection.topics:
                raise WebSocketError(f"cannot track presence: the connection left {topic!r}")
            previous = connection.presence.get(topic)
            # Diffs that arrive while the roster is read must reach the client after it.
            held = connection.held[topic] = deque(maxlen=connection.outbox.size)
            failed_before = self._pending.pop((topic, connection.id), self) is None
            leaves = [previous] if previous else []
            try:
                if failed_before:  # that entry may have arrived, and somebody may have seen it
                    old = await self._call(self._store.list(topic))
                    leaves += [one for one in old if one.connection_id == connection.id]
                await self._call(self._store.track(entry, self._ttl))
                if self._shared and topic in self._hub._topics:
                    self._known.setdefault(topic, {})  # changes while the roster is read count too
                with self._reading(topic) as left:
                    roster = _metas(await self._call(self._store.list(topic)))
                connection.presence[topic] = entry
                if topic in self._known:
                    self._learn(self._known[topic], roster, left)
                self._hub._send_to(connection, EVENT_PRESENCE_STATE, roster)
            except BaseException:
                self._unsure = True
                if previous is None and self._has_room(self._pending):
                    self._pending[topic, connection.id] = None  # the store may have applied it
                raise
            finally:
                del connection.held[topic]
                for frame in held:
                    connection.outbox.put(frame)
        await self._diff(topic, joins=[entry], leaves=leaves, exclude=connection.id)

    async def _update(self, connection: Connection, topic: str, meta: dict[str, Any]) -> None:
        async with connection.lock:
            previous = connection.presence.get(topic)
            if previous is None or connection.closed:
                raise WebSocketError(f"presence.update: the connection is not tracked on {topic!r}")
            entry = self._entry(connection, topic, previous.key, {**previous.meta, **meta})
            try:
                await self._call(self._store.track(entry, self._ttl))
            except BaseException:
                self._unsure = True
                raise
            connection.presence[topic] = entry
        await self._diff(topic, joins=[entry], leaves=[previous])

    async def _untrack(self, connection: Connection, topic: str) -> None:
        async with connection.lock:
            await self._forget(connection, topic)

    async def _forget(self, connection: Connection, topic: str) -> None:
        """Untrack with ``connection.lock`` held; a failing store is retried by the heartbeat."""
        entry = connection.presence.pop(topic, None)
        if entry is None:
            return
        try:
            await self._limited(self._store.untrack(topic, entry.node_id, entry.connection_id))
        except Exception as exc:
            self._unsure = True
            self._pending[topic, entry.connection_id] = None
            logger.warning("presence: could not remove %s from %r, will retry: %r", entry.key, topic, exc)
        await self._tell(topic, leaves=[entry])

    async def _diff(
        self,
        topic: str,
        *,
        joins: Sequence[PresenceEntry] = (),
        leaves: Sequence[PresenceEntry] = (),
        exclude: str | None = None,
    ) -> None:
        """Announce a change. When that fails, the next beat announces it too."""
        try:
            await self._send(topic, joins, leaves, exclude)
        except BaseException:
            self._keep(topic, joins=joins, leaves=leaves)
            raise

    async def _send(
        self,
        topic: str,
        joins: Sequence[PresenceEntry],
        leaves: Sequence[PresenceEntry],
        exclude: str | None = None,
    ) -> None:
        payload: PresenceDiff = {"joins": _metas(joins), "leaves": _metas(leaves)}
        await self._hub._announce(
            topic, EVENT_PRESENCE_DIFF, payload, exclude=frozenset((exclude,)) if exclude else frozenset()
        )

    def _has_room(self, doubtful: Sized) -> bool:
        if len(doubtful) >= _MAX_DOUBTFUL - 1 and not self._told_full:
            self._told_full = True
            logger.warning(
                "presence: %d failed visitors wait for the end of the outage; further ones are not remembered",
                _MAX_DOUBTFUL,
            )
        return len(doubtful) < _MAX_DOUBTFUL

    def _keep(
        self, topic: str, *, joins: Iterable[PresenceEntry] = (), leaves: Iterable[PresenceEntry] = ()
    ) -> None:
        """Announce this with the next beat; a client that knows it already applies it by ``ref``."""
        unsent_joins, unsent_leaves = self._unsent.setdefault(topic, ({}, {}))
        unsent_joins.update((entry.ref, entry) for entry in joins)
        for entry in leaves:
            # The leave stays: a join that failed may have arrived all the same.
            if unsent_joins.pop(entry.ref, None) is not None:
                if not self._has_room(self._doubtful):
                    continue
                self._doubtful.add(entry.ref)
            unsent_leaves[entry.ref] = entry
        self._done(topic)

    def _done(self, topic: str, *, joins: Iterable[str] = (), leaves: Iterable[str] = ()) -> None:
        """These changes, by ``ref``, need no announcement any more."""
        unsent_joins, unsent_leaves = self._unsent.get(topic, ({}, {}))
        for ref in joins:
            unsent_joins.pop(ref, None)
        for ref in leaves:
            unsent_leaves.pop(ref, None)
            self._doubtful.discard(ref)
        if not unsent_joins and not unsent_leaves:
            self._unsent.pop(topic, None)

    async def _tell(
        self, topic: str, *, joins: Sequence[PresenceEntry] = (), leaves: Sequence[PresenceEntry] = ()
    ) -> bool:
        """:meth:`_diff` for changes nobody waits for: a failure is logged."""
        try:
            await self._limited(self._diff(topic, joins=joins, leaves=leaves))
        except Exception as exc:
            logger.warning("presence: could not announce a change on %r, will retry: %r", topic, exc)
            return False
        return True

    # -- node upkeep ------------------------------------------------------------

    async def _limited(self, call: Coroutine[Any, Any, T], limit: float | None = None) -> T:
        """The result of ``call``, or ``TimeoutError`` after ``limit`` (default: ``ttl / 6``) seconds.

        A beat may lose that much and the next one still comes before the ``ttl`` is over.
        """
        limit = self._ttl / 6 if limit is None else limit
        work, timer = self._hub._spawn(call), self._hub._spawn(self._clock.sleep(limit))
        try:
            await asyncio.wait({work, timer}, return_when=asyncio.FIRST_COMPLETED)
            if not work.done():
                raise TimeoutError(f"no answer within {limit:.1f}s")
            return work.result()
        finally:
            work.cancel()
            timer.cancel()

    async def _call(self, call: Coroutine[Any, Any, T]) -> T:
        """A call to the store that a client waits for: one that hangs must not keep the connection."""
        if type(self._store) is InMemoryPresenceStore:
            return await call  # never waits
        return await self._limited(call, max(self._ttl / 6, _TRACK_TIMEOUT))

    async def _run(self) -> None:
        """Heartbeat and janitor: every ``ttl / 3`` seconds, until cancelled.

        The rest of the upkeep has its own task: however long it takes, the heartbeat goes on.
        """
        upkeep: asyncio.Task[None] | None = None
        try:
            while True:
                await self._clock.sleep(self._ttl / 3)
                try:
                    await self._touch()
                except Exception as exc:
                    self._unsure = True
                    logger.warning("presence: heartbeat failed, retrying in %.1fs: %r", self._ttl / 3, exc)
                if upkeep is None or upkeep.done():
                    upkeep = self._hub._spawn(self._upkeep())
        finally:
            if upkeep is not None:
                upkeep.cancel()

    async def _touch(self) -> None:
        """Keep this node alive in the store."""
        self._spare, self._silent = self._silent, True
        alive = await self._limited(self._store.touch_node(self._hub.node_id, self._ttl))
        self._silent = False
        if not alive:
            for connection in self._hub._connections.values():
                self._forgotten.update(((topic, connection.id), None) for topic in connection.presence)

    async def _upkeep(self) -> None:
        """Everything but the heartbeat: no step may stop another one."""
        steps = (
            *(self._find_lost, self._restore_all, self._remove_all, self._expire, self._announce_all),
            self._catch_up_all,
        )
        for step in steps:
            try:
                await step()
            except Exception as exc:
                logger.warning("presence: upkeep failed, retrying in %.1fs: %r", self._ttl / 3, exc)
        if not self._pending and not self._doubtful:
            self._told_full = False  # the outage is over

    async def _find_lost(self) -> None:
        """After a failure: who is not in the store any more?

        ``touch_node`` does not tell once somebody was tracked after the store had forgotten this node.
        """
        if not self._unsure:
            return
        tracked: dict[str, builtins.list[Connection]] = {}
        for connection in self._hub._connections.values():
            for topic in connection.presence:
                tracked.setdefault(topic, []).append(connection)
        self._unsure = False
        try:
            for topic, connections in tracked.items():
                entries = await self._limited(self._store.list(topic))
                found = {
                    entry.connection_id: entry for entry in entries if entry.node_id == self._hub.node_id
                }
                for connection in connections:
                    entry, stored = connection.presence.get(topic), found.get(connection.id)
                    if entry is None or (stored is not None and stored.ref == entry.ref):
                        continue
                    self._forgotten[topic, connection.id] = None
                    if stored is not None:  # from a call that failed and arrived all the same
                        self._keep(topic, leaves=[stored])
        except BaseException:
            self._unsure = True
            raise

    async def _remove_all(self) -> None:
        listed: dict[str, dict[str, PresenceEntry]] = {}

        async def remove(topic: str, connection_id: str) -> None:
            if topic not in listed:
                entries = await self._limited(self._store.list(topic))
                listed[topic] = {
                    one.connection_id: one for one in entries if one.node_id == self._hub.node_id
                }
            removed = await self._limited(self._remove(topic, connection_id))
            if removed and connection_id in listed[topic]:  # a roster that was read meanwhile had it
                self._keep(topic, leaves=[listed[topic][connection_id]])

        await self._each(self._pending, remove)

    async def _restore_all(self) -> None:
        await self._each(self._forgotten, self._restore)

    async def _each(
        self, todo: dict[tuple[str, str], None], work: Callable[[str, str], Coroutine[Any, Any, None]]
    ) -> None:
        """Do ``work`` for all of ``todo``. After a failure the rest waits for the next beat, and goes first."""
        for item in list(todo):
            if item not in todo:
                continue  # tracked again meanwhile
            try:
                await work(*item)
            except BaseException:
                if item in todo:
                    del todo[item]
                    todo[item] = None
                raise
            todo.pop(item, None)

    async def _remove(self, topic: str, connection_id: str) -> bool:
        """Remove an entry, unless its connection is tracked again."""
        connection = self._hub._connections.get(connection_id)
        if connection is None:
            await self._store.untrack(topic, self._hub.node_id, connection_id)
            return True
        async with connection.lock:  # not between the check and the removal
            if (topic, connection_id) not in self._pending:
                return False
            await self._store.untrack(topic, self._hub.node_id, connection_id)
            return True

    async def _restore(self, topic: str, connection_id: str) -> None:
        """The store forgot this node (it was unreachable for a ttl): register an entry again."""
        connection = self._hub._connections.get(connection_id)
        changed = await self._limited(self._renew(connection, topic)) if connection is not None else None
        if changed is not None:
            await self._tell(topic, joins=[changed[0]], leaves=[changed[1]])

    async def _renew(self, connection: Connection, topic: str) -> tuple[PresenceEntry, PresenceEntry] | None:
        """Register under a new ``ref``: the other nodes may have announced that the old one left."""
        async with connection.lock:
            previous = connection.presence.get(topic)
            if previous is None:
                return None
            entry = replace(previous, ref=uuid.uuid4().hex[:16])
            await self._store.track(entry, self._ttl)
            connection.presence[topic] = entry
        return entry, previous

    async def _expire(self) -> None:
        if self._silent or self._spare:
            return  # the others could not reach the store either: the first one back must not remove them
        # The store names them once, so a late answer is waited for much longer.
        for entry in await self._limited(self._store.expire(), self._ttl):
            self._keep(entry.topic, leaves=[entry])

    async def _announce_all(self) -> None:
        for topic in list(self._unsent):
            try:
                await self._announce_topic(topic)
            except Exception as exc:
                logger.warning("presence: could not announce changes on %r, will retry: %r", topic, exc)
                if topic in self._unsent:  # the others go first next time
                    self._unsent[topic] = self._unsent.pop(topic)
                return

    async def _announce_topic(self, topic: str) -> None:
        """In parts, so that a part that arrived is done."""
        joins, leaves = self._unsent.get(topic, ({}, {}))
        refs = [*leaves, *joins]
        for start in range(0, len(refs), _MAX_CHANGES):
            joined = {ref: joins[ref] for ref in refs[start : start + _MAX_CHANGES] if ref in joins}
            left = {ref: leaves[ref] for ref in refs[start : start + _MAX_CHANGES] if ref in leaves}
            present = [entry for entry in joined.values() if self._is_current(entry)]
            if left or present:
                await self._limited(self._send(topic, present, list(left.values())))
            self._done(topic, joins=joined, leaves=left)

    # -- after an interruption of the pub/sub subscription ---------------------------

    @contextmanager
    def _reading(self, topic: str) -> Iterator[set[str]]:
        """Collects the refs that leave ``topic`` while its roster, which may still have them, is read."""
        reading, left = object(), set[str]()
        self._readings[reading] = (topic, left)
        try:
            yield left
        finally:
            del self._readings[reading]

    @staticmethod
    def _learn(
        known: dict[str, tuple[str, dict[str, Any]]], joins: Mapping[str, PresenceMetas], left: set[str]
    ) -> None:
        for key, value in joins.items():
            for meta in value["metas"]:
                if meta["ref"] not in left:
                    known[meta["ref"]] = (key, meta)

    def _delivered(self, message: ChannelMessage) -> None:
        """The hub gives a ``presence.diff`` to this node's members."""
        known = self._known.get(message.topic)
        if known is None:
            return
        try:
            diff = json.loads(message.data)
            left = {meta["ref"] for value in diff["leaves"].values() for meta in value["metas"]}
            self._learn(known, diff["joins"], set())
        except (ValueError, LookupError, TypeError, AttributeError):
            return  # not from here: an app may use the name for an event of its own
        for topic, collected in self._readings.values():
            if topic == message.topic:
                collected |= left
        for ref in left:
            known.pop(ref, None)

    def _interrupted(self) -> None:
        """The hub subscribed again: diffs of other nodes may be lost."""
        self._stale = {topic: self._stale.get(topic, set()) for topic in self._known}

    async def _catch_up_all(self) -> None:
        for topic in list(self._stale):
            # Not stale from here on: another interruption counts again.
            missing = self._stale.pop(topic, set())
            try:
                missing = await self._catch_up(topic, missing)
            except BaseException:
                self._stale[topic] = missing
                raise
            if missing:
                self._stale[topic] = missing

    async def _catch_up(self, topic: str, missing: set[str]) -> set[str]:
        """Tell the members here what changed between the roster of the store and what they know.

        A store that lost its data lists nobody until every node has registered its users again. So only who was
        ``missing`` a beat ago too is gone; returns who is missing for the first time.
        """
        current = self._known.get(topic)
        if current is None:
            return set()
        before = dict(current)
        with self._reading(topic) as left:
            entries = await self._limited(self._store.list(topic))
            listed = {entry.ref for entry in entries}
            members = self._hub._topics[topic].members.values() if topic in self._hub._topics else ()
            here = {member.presence[topic].ref for member in members if topic in member.presence}
            known = self._known.get(topic, {})
            joins = [
                entry
                for entry in entries
                # Of this node's own entries, the others wait for their removal.
                if entry.ref not in known and (entry.node_id != self._hub.node_id or entry.ref in here)
            ]
            # Users who are connected here are not gone: ``_find_lost`` registers them again.
            absent = [ref for ref in before if ref not in listed and ref not in here]
            leaves = [ref for ref in absent if ref in missing]
            size = max(len(joins), len(leaves))
            for start in range(0, size, _MAX_CHANGES):
                if start:
                    await self._clock.sleep(_CATCH_UP_PAUSE)
                known = self._known.get(topic, {})
                if known is not current:  # all members left meanwhile; who came since has a roster of its own
                    return set()
                gone: dict[str, PresenceMetas] = {}
                for ref in leaves[start : start + _MAX_CHANGES]:
                    if ref in known:
                        key, meta = known[ref]
                        gone.setdefault(key, {"metas": []})["metas"].append(meta)
                new = _metas(one for one in joins[start : start + _MAX_CHANGES] if one.ref not in left)
                if new or gone:
                    self._hub._deliver_here(topic, EVENT_PRESENCE_DIFF, {"joins": new, "leaves": gone})
        return set(absent).difference(missing)

    def _is_current(self, entry: PresenceEntry) -> bool:
        """Whether nothing replaced ``entry``: a join after its leave would stay for ever."""
        connection = self._hub._connections.get(entry.connection_id)
        return connection is not None and connection.presence.get(entry.topic) is entry

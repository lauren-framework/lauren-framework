"""Presence: who is on a topic, across nodes (private module)."""

from __future__ import annotations

import builtins
import json
import logging
import time
import uuid
from collections import deque
from collections.abc import Callable, Coroutine, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, Protocol, TypedDict, TypeVar, runtime_checkable

from .._scheduling._clock import Clock, SystemClock
from ..websockets import AnyWebSocket, WebSocketError
from ._connection import Connection
from ._types import (
    EVENT_PRESENCE_DIFF,
    EVENT_PRESENCE_STATE,
    PresenceEntry,
    config_error,
    require_positive,
)

T = TypeVar("T")

logger = logging.getLogger("lauren")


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

    @property
    def node_id(self) -> str: ...
    def _find(self, ws: Any) -> Connection | None: ...
    def _member(self, ws: Any, topic: str) -> Connection: ...
    def _encode(self, data: Any) -> bytes: ...
    def _send_to(self, connection: Connection, event: str, data: Any) -> None: ...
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

    def __init__(self, hub: _Hub, config: PresenceConfig, store: PresenceStore, *, node_local: bool) -> None:
        self._hub = hub
        self._ttl = float(config.ttl)
        self._clock: Clock = config.clock or SystemClock()
        self._store = store
        #: The backplane spans nodes but the store does not: rosters are incomplete.
        self._node_local = node_local
        #: Removals the store refused (it was unreachable); retried by the heartbeat.
        self._pending: set[tuple[str, str]] = set()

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
            self._pending.discard((topic, connection.id))
            try:
                await self._store.track(entry, self._ttl)
                roster = _metas(await self._store.list(topic))
                connection.presence[topic] = entry
                self._hub._send_to(connection, EVENT_PRESENCE_STATE, roster)
            except BaseException:
                if previous is None:
                    self._pending.add((topic, connection.id))  # the store may have applied it
                raise
            finally:
                del connection.held[topic]
                for frame in held:
                    connection.outbox.put(frame)
        await self._diff(topic, joins=[entry], leaves=[previous] if previous else [], exclude=connection.id)

    async def _update(self, connection: Connection, topic: str, meta: dict[str, Any]) -> None:
        async with connection.lock:
            previous = connection.presence.get(topic)
            if previous is None or connection.closed:
                raise WebSocketError(f"presence.update: the connection is not tracked on {topic!r}")
            entry = self._entry(connection, topic, previous.key, {**previous.meta, **meta})
            await self._store.track(entry, self._ttl)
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
            await self._store.untrack(topic, entry.node_id, entry.connection_id)
        except Exception as exc:
            self._pending.add((topic, entry.connection_id))
            logger.warning("presence: could not remove %s from %r, will retry: %r", entry.key, topic, exc)
        try:
            await self._diff(topic, leaves=[entry])
        except Exception as exc:
            logger.warning("presence: could not announce that %s left %r: %r", entry.key, topic, exc)

    async def _diff(
        self,
        topic: str,
        *,
        joins: Iterable[PresenceEntry] = (),
        leaves: Iterable[PresenceEntry] = (),
        exclude: str | None = None,
    ) -> None:
        payload: PresenceDiff = {"joins": _metas(joins), "leaves": _metas(leaves)}
        await self._hub._announce(
            topic, EVENT_PRESENCE_DIFF, payload, exclude=frozenset((exclude,)) if exclude else frozenset()
        )

    # -- node upkeep ------------------------------------------------------------

    async def _run(self) -> None:
        """Heartbeat and janitor: every ``ttl / 3`` seconds, until cancelled."""
        while True:
            await self._clock.sleep(self._ttl / 3)
            try:
                await self._beat()
            except Exception as exc:
                logger.warning("presence: heartbeat failed, retrying in %.1fs: %r", self._ttl / 3, exc)

    async def _beat(self) -> None:
        node_id = self._hub.node_id
        for topic, connection_id in list(self._pending):
            if (topic, connection_id) not in self._pending:
                continue  # tracked again meanwhile
            await self._store.untrack(topic, node_id, connection_id)
            self._pending.discard((topic, connection_id))
        if not await self._store.touch_node(node_id, self._ttl):
            await self._restore()
        gone: dict[str, list[PresenceEntry]] = {}
        for entry in await self._store.expire():
            gone.setdefault(entry.topic, []).append(entry)
        for topic, entries in gone.items():
            await self._diff(topic, leaves=entries)

    async def _restore(self) -> None:
        """The store forgot this node (it was unreachable for a ttl): register its entries again."""
        for connection in list(self._hub._connections.values()):
            for topic in list(connection.presence):
                async with connection.lock:
                    previous = connection.presence.get(topic)
                    if previous is None:
                        continue
                    entry = replace(previous, ref=uuid.uuid4().hex[:16])
                    await self._store.track(entry, self._ttl)
                    connection.presence[topic] = entry
                await self._diff(topic, joins=[entry], leaves=[previous])

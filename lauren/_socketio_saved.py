"""Socket.IO recovery after a deploy (private module): ``SocketIORecovery(store=...)``.

A worker that shuts down puts the clients nobody has taken over into a ``Store``, and the worker a
client comes back to takes it from there. What is published in between comes from the history of the
topics. Before a client is saved, a *marker* goes into the history of each of its topics. Once the
worker has received everything up to the marker, the session has what came before it, and the
history what came after it. Broadcasts that are in both are dropped by their key.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
from collections import defaultdict, deque
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import replace
from typing import Any

from ._channels._hub import Channels
from ._channels._types import MARKER, ChannelMessage
from ._socketio_handover import _KEY, Handover, SharedRecoveryStore, StoreFails
from ._socketio_recovery import Recovery
from ._stores._module import StoreRegistry
from ._stores._protocol import Store
from .exceptions import StartupError

logger = logging.getLogger("lauren")

#: How many clients are saved, and markers published, at the same time.
_AT_ONCE = 200
#: How many clients are restored at the same time. After a deploy they come back together, and the
#: time limit is for one of them, not for all that wait before it.
_RESTORED_AT_ONCE = 50
#: Seconds without the store after it answered nobody, so that not every client asks it in vain.
_PAUSE = 1.0


def _where(gateway: str, pid: str, identity: bytes) -> tuple[str, str]:
    """The key of a client's entry, and its credentials as they are stored.

    Neither says anything to somebody who only reads the store: the private id is in no entry.
    """
    key = hashlib.sha256(f"{gateway} {pid}".encode()).hexdigest()
    return key, hmac.new(pid.encode(), identity, hashlib.sha256).hexdigest()


class SavedClients:
    """The clients of one app in one ``Store``."""

    def __init__(self, hub: Channels, handover: Handover, entries: Store) -> None:
        self._hub = hub
        self._handover = handover
        self._entries = entries.namespace("sio")
        #: Nothing is saved any more.
        self.done = False
        #: The clients that are being written.
        self.writing: dict[str, asyncio.Future[None]] = {}
        self._markers: dict[str, asyncio.Task[str]] = {}
        self._restoring = asyncio.Semaphore(_RESTORED_AT_ONCE)
        self._bound = asyncio.Semaphore(_AT_ONCE)
        self._echo: asyncio.Task[None] | None = None
        #: The private ids of the clients that are being taken out of the store.
        self.taking: set[str] = set()
        self._warned = False
        #: When the store may be asked again, when it last answered, and why it did not.
        self._pause = self._answered = 0.0
        self._cause: Exception | None = None
        self._failed: str | None = None

    # -- The worker that shuts down --

    async def save(self, stores: list[SharedRecoveryStore], timeout: float) -> None:
        """Save every client that is still here; what takes longer than ``timeout`` is given up."""
        clients = [(store, recovery) for store in stores for recovery in tuple(store.known.values())]
        saved = [0]
        if clients:
            saving = asyncio.create_task(self._save_all(clients, saved))
            await asyncio.wait({saving}, timeout=timeout)
            for task in self._markers.values():
                task.cancel()
            if saving.cancel():
                self._failed = f"it took longer than {timeout:g} seconds"
                await asyncio.wait({saving}, timeout=1.0)
        self.done = True
        for store in stores:
            for recovery in tuple(store.known.values()):
                if not recovery.claimed:  # else another worker is getting it at this moment
                    store.end(recovery)
        if self._failed is not None:
            logger.warning(
                "Socket.IO recovery: saved %d of %d clients at shutdown; the others connect as new: %s",
                saved[0],
                len(clients),
                self._failed,
            )

    async def _save_all(self, clients: list[tuple[SharedRecoveryStore, Recovery]], saved: list[int]) -> None:
        waiting = iter(clients)

        async def some() -> None:
            for store, recovery in waiting:
                try:
                    saved[0] += await self._save_one(store, recovery)
                except Exception as exc:
                    self._failed = repr(exc)

        await asyncio.gather(*(some() for _ in range(min(len(clients), _AT_ONCE))))
        try:
            # Answer the questions from before this; who asks later finds the client in the store.
            await self._handover.caught_up()
        except Exception as exc:
            self._failed = repr(exc)

    async def _save_one(self, store: SharedRecoveryStore, recovery: Recovery) -> bool:
        topics, _ = self._handover._topics(recovery)
        for topic in topics:
            if self._hub._history.match(topic) is None:
                self._failed = f"topic {topic!r} has no history, so what is sent meanwhile would be missing"
                return False
        positions = dict(zip(topics, await asyncio.gather(*map(self._marker, topics))))
        if recovery.claimed or recovery.ended:
            return False  # another worker has it, or it left
        if not recovery.away or not recovery.member.task.done():
            self._failed = "a connection did not end in time"
            return False
        recovery.claimed = True
        ttl = store.options.max_disconnection
        if recovery.timer is not None:
            ttl = max(recovery.timer.when() - asyncio.get_running_loop().time(), 0.001)
        self.writing[recovery.pid] = written = asyncio.get_running_loop().create_future()
        try:
            # A broadcast from before the marker may not be delivered here yet.
            await self._handover._settled()
            session = self._handover.pack(store, recovery, recovery._floor)
            store.end(recovery)  # from now on an ``emit`` fails, instead of being lost
            key, who = _where(store.key, recovery.pid, recovery.identity)
            if session is None or set(session["topics"]) - set(positions):
                return False
            entry = {"who": who, "positions": positions, "session": session}
            await self._entries.set(key, json.dumps(entry, separators=(",", ":")).encode(), ttl=ttl)
            return True
        finally:
            store.end(recovery)
            written.set_result(None)

    async def _marker(self, topic: str) -> str:
        """The place in the topic's history up to which this worker has received it."""
        if topic not in self._markers:
            self._markers[topic] = asyncio.create_task(self._mark(topic))
        return await asyncio.shield(self._markers[topic])

    async def _mark(self, topic: str) -> str:
        history = self._hub._history.match(topic)
        assert history is not None
        message = ChannelMessage(topic=topic, event=None, data=b"", headers={MARKER: "1"}, format="text")
        # One more, so that the marker itself pushes nothing out.
        async with self._bound:
            place: str = await self._hub._pubsub.publish_retained(  # type: ignore[attr-defined]
                message, replace(history, size=history.size + 1)
            )
        if self._echo is None:
            self._echo = self._hub._spawn(self._caught_up())
        await asyncio.shield(self._echo)
        return place

    async def _caught_up(self) -> None:
        await asyncio.sleep(0)  # an eager task would run on before it is in ``_echo``
        self._echo = None  # it is for the markers up to here
        await self._handover.caught_up()

    # -- The worker a client comes back to --

    async def load(
        self, store: SharedRecoveryStore, pid: str, offset: str | None, identity: bytes, ws: Any
    ) -> tuple[Recovery, int] | None:
        """Take a client out of the store, with the number of the last event it got.

        A call that fails is repeated once. If the store answered nobody in the meantime, all
        clients wait for a moment first, also once; ``StoreFails`` when that did not help.
        """
        clock = asyncio.get_running_loop().time
        failed, waited = False, 0.0
        while True:
            async with self._restoring:
                if (started := clock()) >= self._pause:
                    try:
                        entry = await self._claim(store, pid, identity)
                    except Exception as exc:
                        self._cause = exc
                        if self._answered < started >= self._pause:  # else others have failed with it
                            self._pause = clock() + _PAUSE
                        if failed:
                            break
                        failed = True
                    else:
                        if entry is None:
                            return None
                        return await self._restore(store, pid, offset, identity, ws, entry)
                    finally:
                        self.taking.discard(pid)
            if (left := self._pause - clock()) > 0:
                if 0 < waited < self._pause:  # the same one: a timer can be a moment early
                    break
                waited = self._pause
                await asyncio.sleep(left)
        if not self._warned:
            self._warned = True
            logger.warning("Socket.IO recovery: clients connect as new, the store fails: %r", self._cause)
        raise StoreFails

    async def _claim(self, store: SharedRecoveryStore, pid: str, identity: bytes) -> dict[str, Any] | None:
        """Take the entry of a client out of the store; ``None``: there is none, or another worker was faster.

        When this fails, the entry may be gone. To try again is safe: then nobody gets it.
        """
        key, who = _where(store.key, pid, identity)
        clock = asyncio.get_running_loop().time
        async with asyncio.timeout(store.options.ask_timeout):
            raw = await self._entries.get(key)
        self._answered = clock()
        entry: dict[str, Any] | None = json.loads(raw) if raw is not None else None
        if entry is None or not hmac.compare_digest(entry["who"], who):
            return None
        self.taking.add(pid)
        # Longer: when the answer is lost, so is the client.
        async with asyncio.timeout(2 * store.options.ask_timeout):
            taken = await self._entries.delete_if_equal(key, raw)  # type: ignore[arg-type]
        self._answered = clock()
        return entry if taken else None

    async def _restore(
        self,
        store: SharedRecoveryStore,
        pid: str,
        offset: str | None,
        identity: bytes,
        ws: Any,
        entry: dict[str, Any],
    ) -> tuple[Recovery, int] | None:
        # From here on nobody else can restore it. What fails makes it a new connection.
        session = entry["session"]
        async with self._handover.returning(store, pid, identity, session, ws) as window:
            missed = await self._missed(entry["positions"], store.options.max_events)
            if missed is None:
                return None
            # What the history had may still be on its way to this worker.
            await self._handover.caught_up()
            frames = [
                self._handover.keyed(ws._protocol, self._hub._message_frame(ws._protocol, message), message)
                for message in missed
                if session["connection"] not in message.exclude
            ]
            return await self._handover.unpack(window, session, offset, ws, frames)

    async def _missed(self, positions: Mapping[str, str], limit: int) -> list[ChannelMessage] | None:
        """What the topics' history has after ``positions``; ``None`` when something is missing."""
        pubsub: Any = self._hub._pubsub
        replays = await asyncio.gather(*(pubsub.replay(topic, place) for topic, place in positions.items()))
        if any(replay.gap for replay in replays):
            return None
        topics = [[m for m in replay.messages if MARKER not in m.headers] for replay in replays]
        return _merge([deque(topic) for topic in topics if topic]) if sum(map(len, topics)) <= limit else None


def _merge(topics: list[deque[ChannelMessage]]) -> list[ChannelMessage]:
    """One list in which every topic keeps its order, and every worker's messages too."""

    def source(message: ChannelMessage) -> tuple[str, int]:
        worker, _, number = message.headers.get(_KEY, "").partition(":")
        return worker, int(number or 0)

    left: dict[str, list[int]] = defaultdict(list)
    for topic in topics:
        for message in topic:
            left[source(message)[0]].append(source(message)[1])
    merged = []
    while topics:
        # Broadcasts a worker sent at the same time may contradict each other: then any order is right.
        topic = next((t for t in topics if source(t[0])[1] == min(left[source(t[0])[0]])), topics[0])
        worker, number = source(topic[0])
        left[worker].remove(number)
        merged.append(topic.popleft())
        topics = [topic for topic in topics if topic]
    return merged


def connect_workers(
    hub: Channels | None, stores: Mapping[str, SharedRecoveryStore], registry: StoreRegistry | None
) -> Callable[[], Awaitable[None]] | None:
    """Let the recovery stores of an app reach those of its other workers; returns what saves the clients."""
    if hub is None or not getattr(hub._pubsub, "distributed", True):
        raise _error(
            "SocketIORecovery(shared=True) needs ChannelsModule with a PubSub backend that connects the "
            "workers: ChannelsModule.for_root(pubsub=...)"
        )
    handover = Handover(hub, stores)
    names = {store.options.store for store in stores.values() if store.options.store is not None}
    if not names:
        return None
    if not hub._history:
        raise _error(
            "SocketIORecovery(store=...) needs a history of the topics: ChannelsModule.for_root(history=...)"
        )
    groups = []
    for name in sorted(names):
        try:
            entries = (registry or StoreRegistry({})).get(name)
        except LookupError as exc:
            raise _error(f"SocketIORecovery(store={name!r}): {exc}; see StoresModule.for_root()") from exc
        saved = SavedClients(hub, handover, entries)
        members = [store for store in stores.values() if store.options.store == name]
        for store in members:
            store.saved = saved
        groups.append((saved, members))

    async def save() -> None:
        await asyncio.gather(
            *(saved.save(members, max(s.options.save_timeout for s in members)) for saved, members in groups)
        )

    return save


def _error(message: str) -> StartupError:
    return StartupError(message, detail={"reason": "socketio_shared_recovery"})


__all__ = ["SavedClients", "connect_workers"]

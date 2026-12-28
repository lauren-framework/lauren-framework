"""Socket.IO connection state recovery (private module): what is kept for a client that dropped off.

Follows the official server's ``connectionStateRecovery``. The CONNECT answer carries a
private session id (``pid``), every event its offset as an extra last argument, and a client
that lost its connection sends both back when it reconnects. The state lives in this process.

A :class:`Recovery` belongs to one client in one namespace, across its connections. It numbers
and keeps the events in the order in which they go out, so nothing has to be copied when the
connection is lost: what the client missed is what follows its offset.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import secrets
from collections import deque
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any, Protocol

from ._eager import start_task
from ._wsproto import BinaryPacket
from .exceptions import DecoratorUsageError
from .websockets import WebSocketDisconnect

#: Seconds a returning client waits for its old connection's ``disconnect`` handler and teardown.
_OLD_CONNECTION_WAIT = 5.0

#: A frame that starts like this is an event without attachments; the namespace follows.
_EVENT = "42"


@dataclass(frozen=True, slots=True)
class SocketIORecovery:
    """Settings of ``@socketio_controller(recovery=...)``: restore a client that lost its connection.

    A client that is back within ``max_disconnection`` seconds keeps its ``sid``, its state
    and its rooms, and receives the events it missed. ``max_events`` and ``max_bytes`` bound
    what is kept for each client, ``max_sessions`` how many disconnected clients of the
    namespace are remembered. Beyond a limit the oldest goes first, and a client that would
    miss something gets a plain new connection.

    ``shared=True`` also restores a client that comes back to another worker. It needs
    ``ChannelsModule`` with a ``PubSub`` backend that connects the workers. The worker the
    client was connected to must still run; the new one waits ``ask_timeout`` seconds for it.

    With ``store="default"``, the name of a store in ``StoresModule``, a worker that shuts down
    saves its clients there, for at most ``save_timeout`` seconds, and they can come back later.
    Their topics must have a history (``ChannelsModule.for_root(history=...)``).
    """

    max_disconnection: float = 120.0
    max_events: int = 500
    max_bytes: int = 256_000
    max_sessions: int = 10_000
    shared: bool = False
    ask_timeout: float = 1.0
    store: str | None = None
    save_timeout: float = 5.0

    def __post_init__(self) -> None:
        numbers = (
            "max_disconnection",
            "max_events",
            "max_bytes",
            "max_sessions",
            "ask_timeout",
            "save_timeout",
        )
        for field in numbers:
            value = getattr(self, field)
            seconds = field in ("max_disconnection", "ask_timeout", "save_timeout")
            number = (int, float) if seconds else int
            if isinstance(value, bool) or not isinstance(value, number) or not 0 < value < math.inf:
                kind = "number" if seconds else "integer"
                raise DecoratorUsageError(
                    f"SocketIORecovery({field}=...) must be a positive {kind}, got {value!r}",
                    detail={"decorator": "SocketIORecovery", "field": field},
                )
        if self.store is not None and not self.shared:
            raise DecoratorUsageError(
                "SocketIORecovery(store=...) needs shared=True",
                detail={"decorator": "SocketIORecovery", "field": "store"},
            )


class ParkedRooms(Protocol):
    """The rooms a room provider keeps for a client that is away."""

    async def resume(self, ws: Any) -> None:
        """Put the client's new WebSocket into the rooms."""

    def drop(self) -> None:
        """The client does not come back: forget them."""


@dataclass(frozen=True, slots=True)
class _Kept:
    """One event: its number, the frame without the offset, the attachments, its size and time."""

    number: int
    text: str
    attachments: tuple[bytes, ...]
    size: int
    at: float


def fingerprint(auth: Mapping[str, Any], headers: Any) -> bytes:
    """Who a client says it is. The private id only counts together with the same credentials.

    Otherwise somebody who logs out and in as another user in the same page would get
    the first user's rooms and events.
    """
    credentials = [
        json.dumps(auth, sort_keys=True, default=str),
        headers.get("authorization") or "",
        headers.get("cookie") or "",
    ]
    return hashlib.sha256(json.dumps(credentials).encode()).digest()


def _parts(frame: Any) -> tuple[Any, tuple[bytes, ...]]:
    return (frame.text, frame.attachments) if isinstance(frame, BinaryPacket) else (frame, ())


class Recovery:
    """The recoverable state of one client in one namespace."""

    __slots__ = (
        "pid",
        "sid",
        "identity",
        "transport",
        "state",
        "member",
        "parked",
        "ended",
        "replaying",
        "claimed",
        "moved",
        "seen",
        "timer",
        "_store",
        "_head",
        "_token",
        "_events",
        "_bytes",
        "_last",
        "_floor",
        "_lost_at",
    )

    def __init__(self, store: RecoveryStore, sid: str, identity: bytes, transport: Any) -> None:
        self.pid = secrets.token_urlsafe(24)
        self.sid = sid
        self.identity = identity
        #: The WebSocket the client is, or last was, connected with.
        self.transport = transport
        #: ``ws.state`` of the last connection.
        self.state: Any = None
        #: The last connection; its ``task`` is done when its handlers and teardown are.
        self.member: Any = None
        self.parked: list[ParkedRooms] = []
        #: Left for good, by either side: nothing is kept any more.
        self.ended = False
        #: The client is back and still receives what it missed; new events queue behind that.
        self.replaying = False
        #: Somebody has begun to take over the client's session, so nobody else can.
        self.claimed = False
        #: The session is on another worker now.
        self.moved = False
        #: Which broadcasts were sent but are not kept any more, when other workers need to know.
        self.seen: deque[str] | None = None
        self.timer: asyncio.TimerHandle | None = None
        self._store = store
        self._head = _EVENT + store.prefix + "["
        #: Tells the offsets of this session from those of an earlier one, which a client may still send.
        self._token = secrets.token_urlsafe(6)
        self._events: deque[_Kept] = deque()
        self._bytes = 0
        #: Number of the newest event, and of the newest one that is not kept any more.
        self._last = 0
        self._floor = 0
        self._lost_at: int | None = None

    @property
    def away(self) -> bool:
        """The client lost its connection and may come back."""
        return not self.ended and self.transport._lost

    # -- Events --

    def record(self, text: str, attachments: tuple[bytes, ...] = ()) -> str:
        """Keep an event and return its frame with the offset; the frame ends with ``]``."""
        loop = asyncio.get_running_loop()
        self._last += 1
        size = (len(text) if text.isascii() else len(text.encode())) + sum(map(len, attachments))
        kept = _Kept(self._last, text, attachments, size, loop.time())
        if not self.ended:
            self._events.append(kept)
            self._bytes += kept.size
            self._trim(kept.at)
        return self._stamped(kept)

    def _stamped(self, kept: _Kept) -> str:
        return f'{kept.text[:-1]},"{self._token}.{kept.number}"]'

    def _trim(self, now: float) -> None:
        options, events = self._store.options, self._events
        # Somebody who is away or catches up needs even old events; the time limit is on the absence.
        waiting = self._lost_at is not None or self.replaying
        oldest = -math.inf if waiting else now - options.max_disconnection
        while events and (
            len(events) > options.max_events or self._bytes > options.max_bytes or events[0].at < oldest
        ):
            dropped = events.popleft()
            self._bytes -= dropped.size
            self._floor = dropped.number
            if self.seen is not None:
                self.seen.append(getattr(dropped.text, "key", ""))
        if self._lost_at is not None and self._floor > self._lost_at:
            self._store.end(self)  # the client cannot have got that one

    def is_event(self, text: Any, attachments: Any = ()) -> bool:
        """Whether a frame is an event of this namespace that expects no acknowledgement."""
        if not isinstance(text, str) or not text.endswith("]"):
            return False
        return text.startswith(f"45{len(attachments)}-{self._head[2:]}" if attachments else self._head)

    def keep(self, frame: Any) -> None:
        """An event for a room of a client that is away."""
        text, attachments = _parts(frame)
        if self.is_event(text, attachments):
            self.record(text, attachments)

    async def send(self, text: str, attachments: tuple[bytes, ...] = ()) -> None:
        """Send an event, or only keep it while the client is away or catches up."""
        while not (self.replaying or self.away):
            transport = self.transport
            try:
                await transport._send_lock.acquire()
            except asyncio.CancelledError:
                if self.away:  # it was dropped because it takes nothing
                    self.record(text, attachments)
                raise
            try:
                if self.moved:
                    raise WebSocketDisconnect("the client is connected to another worker")
                if transport is self.transport and not self.replaying:  # not back on another one by now
                    # Numbered under the lock: the client reports the last event it *received*.
                    await self._write(transport, self.record(text, attachments), attachments)
                    return
            finally:
                transport._send_lock.release()
        self.record(text, attachments)

    async def send_late(self, frame: Any) -> bool:
        """A broadcast that found the client's connection closed; ``False`` when it is not kept."""
        text, attachments = _parts(frame)
        if self.ended or not self.is_event(text, attachments):
            return False
        await self.send(text, attachments)
        return True

    async def _write(self, transport: Any, text: str, attachments: tuple[bytes, ...]) -> None:
        """Hand one event to the server, all of its frames even if the caller is cancelled."""
        if not attachments:
            await self._write_frames(transport, text, attachments)
            return
        writing = start_task(self._write_frames(transport, text, attachments))
        if writing.done():  # the server took everything at once
            return
        try:
            await asyncio.shield(writing)
        except asyncio.CancelledError:
            await asyncio.wait({writing})  # the lock is held until the packet is complete
            raise

    async def _write_frames(self, transport: Any, text: str, attachments: tuple[bytes, ...]) -> None:
        try:
            await transport._send({"type": "websocket.send", "text": text})
            for attachment in attachments:
                await transport._send({"type": "websocket.send", "bytes": attachment})
        except Exception:
            # The transport is gone. Its own loop notices, and the event is kept.
            logging.getLogger("lauren").debug("Socket.IO transport already gone", exc_info=True)

    # -- Leaving and coming back --

    def position(self, offset: Any) -> int | None:
        """The number of the last event the client got, or ``None`` when later ones are gone."""
        number = 0
        if isinstance(offset, str):
            token, _, digits = offset.rpartition(".")
            if token == self._token:
                if not (digits.isascii() and digits.isdigit() and len(digits) < 16):
                    return None
                number = int(digits)
        # Any other offset is from before this session: the client got nothing in it.
        return number if self._floor <= number <= self._last else None

    def lost(self) -> None:
        self._lost_at = self._last

    def attach(self, transport: Any, member: Any) -> None:
        """The client is connected, for the first time or again."""
        if self.member is not None:
            self.member.recovery = None  # who still holds the old connection cannot use it any more
        self.transport = transport
        self.member = member
        self.claimed = False
        self._lost_at = None

    def end(self) -> None:
        self._store.end(self)

    async def replay(self, after: int) -> None:
        """Send what follows event ``after``, then let new events through again."""
        transport = self.transport
        while after < self._last and not self.ended:
            if self._floor > after:  # more new events than are kept: the client is too slow
                self._store.end(self)
                await transport._abort(1013, "recovery_overflow")
                break
            for kept in [kept for kept in self._events if kept.number > after]:
                async with transport._send_lock:
                    await self._write(transport, self._stamped(kept), kept.attachments)
                after = kept.number
                if self._floor > after or self.ended:
                    break
        self.replaying = False


class RecoveryStore:
    """The clients of one namespace that are away, oldest first."""

    #: Reaches other workers (``lauren._socketio_handover``); ``None`` when everything stays here.
    handover: Any = None

    def __init__(self, options: SocketIORecovery, prefix: str) -> None:
        self.options = options
        self.prefix = prefix
        self._away: dict[str, Recovery] = {}

    def __len__(self) -> int:
        return len(self._away)

    def park(self, recovery: Recovery) -> None:
        """The client lost its connection: keep its state for a while."""
        recovery.lost()
        recovery.replaying = False
        while len(self._away) >= self.options.max_sessions:
            self.end(next(iter(self._away.values())))
        self._away[recovery.pid] = recovery
        recovery.timer = asyncio.get_running_loop().call_later(
            self.options.max_disconnection, self.end, recovery
        )

    async def claim(
        self, pid: Any, offset: Any, identity: bytes, ws: Any = None
    ) -> tuple[Recovery, int] | None:
        """Take the state of a client that is back, and the number of the last event it got.

        Each stay away can be claimed once; ``None`` means a plain new connection.
        """
        recovery = self._away.get(pid) if isinstance(pid, str) else None
        if recovery is None or not secrets.compare_digest(recovery.identity, identity):
            return None
        if recovery.position(offset) is None:
            self.end(recovery)
            return None
        self._remove(recovery)
        try:
            # Its ``disconnect`` handler runs before the new ``connect``.
            await asyncio.wait({recovery.member.task}, timeout=_OLD_CONNECTION_WAIT)
        except BaseException:
            self.end(recovery)
            raise
        recovery.replaying = True  # the old connection may have been in the middle of its own replay
        position = recovery.position(offset)
        if recovery.ended or position is None or not recovery.member.task.done():
            self.end(recovery)
            return None
        return recovery, position

    def _remove(self, recovery: Recovery) -> None:
        if self._away.get(recovery.pid) is recovery:
            del self._away[recovery.pid]
        if recovery.timer is not None:
            recovery.timer.cancel()
            recovery.timer = None

    def end(self, recovery: Recovery) -> None:
        """Forget a client and what was kept for it."""
        recovery.ended = True
        self._remove(recovery)
        recovery._events.clear()
        recovery._bytes = 0
        recovery.state = None
        parked, recovery.parked = recovery.parked, []
        for rooms in parked:
            rooms.drop()

    def clear(self) -> None:
        for recovery in tuple(self._away.values()):
            self.end(recovery)


def restore_state(recovery: Recovery, ws: Any, skip: Callable[[str], bool]) -> None:
    """Copy the last connection's ``ws.state``; what the new one has set already wins."""
    if recovery.state is not None:
        for key, value in recovery.state._data.items():
            if not skip(key) and not ws.state.has(key):
                ws.state.set(key, value)
    recovery.state = ws.state


async def restore_rooms(recovery: Recovery, ws: Any) -> None:
    while recovery.parked:
        rooms = recovery.parked[0]
        resuming: Awaitable[None] = rooms.resume(ws)
        await resuming
        if rooms in recovery.parked:  # not when the client left for good in the meantime
            recovery.parked.remove(rooms)


__all__ = ["ParkedRooms", "Recovery", "RecoveryStore", "SocketIORecovery"]

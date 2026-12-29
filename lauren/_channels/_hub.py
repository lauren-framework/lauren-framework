"""The ``Channels`` hub: topic membership, addressing and fan-out on one node (private module).

Data path of a broadcast::

    encode once ─┬─ local members ──► one bounded Outbox per WebSocket
                 ├─ local streams ──► one bounded buffer per SSE subscriber
                 └─ PubSub.publish ─► every other node's hub ──► the same fan-out there

On a topic with history the local fan-out waits for the backend too: this node's own
messages come back over its subscription, between those of the other nodes, so that every
subscriber gets the order of the history. A client resumes after the last id it saw; a
message that came later than its successor would be skipped by that.

The hub holds one backend subscription and widens it while a topic has at least
one local member or stream. State changes run in their own tracked tasks
(:meth:`Channels._atomic`), so a cancelled handler never leaves a half-done join.
"""

from __future__ import annotations

import asyncio
import contextvars
import itertools
import json
import logging
import random
import weakref
from collections import deque
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Coroutine, Iterable
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, TypeVar

from .._context import _CURRENT
from .._stalled import SENDING, Sending
from .._stream_shutdown import FINISHES
from .._wsproto import JsonEnvelopeProtocol, encode_args, encode_group_event, event_data
from ..decorators import post_construct, pre_destruct
from ..exceptions import ForbiddenError, LifecycleViolationError
from ..serialization import get_active_encoder
from ..sse import ServerSentEvent
from ..websockets import (
    AnyWebSocket,
    BroadcastGroup,
    WebSocket,
    WebSocketError,
    check_event,
    refuse_binary,
    socket_of,
)
from ._connection import Connection
from ._outbox import Frame, Outbox
from ._policy import PolicyTable
from ._presence import Presence, PresenceConfig, PresenceStore
from ._pubsub import PubSub, Subscription
from ._types import (
    CONNECTION_PREFIX,
    DEFAULT_EVENT,
    EVENT_GAP,
    EVENT_LAGGED,
    EVENT_PRESENCE_DIFF,
    INTERNAL_PREFIX,
    MARKER,
    USER_PREFIX,
    ChannelMessage,
    GlobTable,
    HistoryConfig,
    PayloadFormat,
    check_topic,
)

if TYPE_CHECKING:
    from .._di import DIContainer

logger = logging.getLogger("lauren")
T = TypeVar("T")

#: Seconds disconnect and shutdown wait for the backend before moving on.
_CLEANUP_TIMEOUT = 5.0
_BACKOFF_FIRST, _BACKOFF_MAX = 0.1, 30.0
#: How long a broadcast on a topic with history waits for its message to come back over the
#: subscription, and for the answer of the backend when the message came back first.
_ECHO_TIMEOUT = 5.0
#: A subscription that delivers nothing at all for so long after an own message is replaced.
_SILENCE_TIMEOUT = 30.0
#: What broadcasts leave behind whose caller was cancelled: how long the backend may still take for
#: the message, and how many of them there may be.
_CANCELLED_TIMEOUT = 5.0
_MAX_CANCELLED = 1_000
#: How many own messages that were delivered before they came back are remembered.
_MAX_AHEAD = 10_000
#: The header by which a node finds the broadcast that an own message belongs to.
_ECHO = "lauren-echo"
#: The header of a message whose place in the history is unknown here: no client resumes after it.
_UNPLACED = "lauren-unplaced"
#: Joins the per-topic positions of a multi-topic stream id (never part of a backend id).
_POSITION_SEPARATOR = ","
#: Longest ``Last-Event-ID`` worth looking at.
_MAX_EVENT_ID = 4096


@dataclass(frozen=True)
class HubOptions:
    default_policy: str = "allow"
    slow_consumer: str = "drop_oldest"
    outbox_size: int = 256
    stream_buffer: int = 256
    send_timeout: float = 10.0
    max_topics_per_connection: int = 1000


class _Topic:
    __slots__ = ("members", "streams", "away")

    def __init__(self) -> None:
        self.members: dict[str, Connection] = {}
        self.streams: set[Any] = set()  # ``_Stream``, or a listener of the framework
        #: Members that lost their connection and may come back, by its id.
        self.away: dict[str, Connection] = {}


class _Echo:
    """An own message on a topic with history whose broadcast has not delivered it yet."""

    __slots__ = ("topic", "task", "over", "delivered", "sending", "_timer")

    def __init__(self, topic: str) -> None:
        self.topic = topic
        #: The broadcast.
        self.task: asyncio.Task[int] | None = None
        #: Resolved when it came back, or when there is no use in waiting for it.
        self.over: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        #: How many subscribers got it when it came back.
        self.delivered: int | None = None
        #: The backend has not answered yet.
        self.sending = True
        self._timer: asyncio.TimerHandle | None = None

    def stop(self) -> None:
        if not self.over.done():
            self.over.set_result(None)

    def limit(self, seconds: float) -> None:
        """Wait only so long for the answer of the backend from now on."""
        if self.sending and self._timer is None:
            self._timer = asyncio.get_running_loop().call_later(seconds, self.hurry)

    def sent(self) -> None:
        self.sending = False
        if self._timer is not None:
            self._timer.cancel()

    def hurry(self) -> None:
        """Do not wait any longer."""
        if self.sending and self.task is not None:
            self.task.cancel()
        else:
            self.stop()


class _Events:
    """What :meth:`Channels.stream` returns; ``EventStream`` sees by ``_endless`` that it never finishes."""

    __slots__ = ("_items",)
    _endless = True

    def __init__(self, items: AsyncGenerator[ServerSentEvent, None]) -> None:
        self._items = items

    def __aiter__(self) -> AsyncIterator[ServerSentEvent]:
        return self._items

    async def __anext__(self) -> ServerSentEvent:
        return await self._items.__anext__()

    async def aclose(self) -> None:
        await self._items.aclose()


class _Stream:
    """The buffer of one SSE subscriber."""

    __slots__ = (
        "finishes",
        "_size",
        "_messages",
        "_dropped",
        "_missed",
        "_ended",
        "_wake",
        "_limit",
        "sending",
    )

    def __init__(self, size: int, send_timeout: float) -> None:
        self._limit = send_timeout
        #: The response that its last message went to, if it is one.
        self.sending: Sending | None = None
        #: Its response was given ``on_shutdown="finish"``.
        self.finishes = False
        self._size = size
        self._messages: deque[ChannelMessage] = deque()
        #: Messages dropped since the last ``channels.lagged`` event.
        self._dropped = 0
        #: Messages dropped since the subscriber last took one.
        self._missed = 0
        self._ended = False
        self._wake = asyncio.Event()

    def offer(self, message: ChannelMessage) -> None:
        if self._ended:
            return
        if len(self._messages) >= self._size:
            self._messages.popleft()
            self._dropped += 1
            self._missed += 1
            if self._missed >= self._size:  # a whole buffer went by unread: give up on it
                self.end()
                if self.sending is not None:
                    self._watch(self.sending, -1)
                return
        self._messages.append(message)
        self._wake.set()

    def end(self) -> None:
        self._ended = True
        if self._dropped:
            self._dropped += len(self._messages)
        self._messages.clear()
        self._wake.set()

    def _watch(self, sending: Sending, steps: int) -> None:
        """Give up on a client that takes nothing for ``send_timeout`` seconds after :meth:`offer` did.

        The response may have more to send than this stream, so a client that reads is left alone.
        """
        if sending.request is None:
            return
        if sending.steps == steps and steps % 2:
            logger.warning("channels: ending an event stream: nothing was taken within %.1fs", self._limit)
            sending.give_up()
            return
        # Not in the context of the publisher, whose request this may be.
        asyncio.get_running_loop().call_later(
            self._limit, self._watch, sending, sending.steps, context=contextvars.Context()
        )

    async def next(self) -> ChannelMessage | int | None:
        """The next message, a count of dropped ones to report first, or ``None`` at the end."""
        while True:
            if self._dropped:
                dropped, self._dropped = self._dropped, 0
                return dropped
            if self._ended:
                return None
            if self._messages:
                self._missed = 0
                return self._messages.popleft()
            self._wake.clear()
            await self._wake.wait()


def _connection_ids(exclude: Any) -> frozenset[str]:
    if exclude is None:
        return frozenset()
    items = [exclude] if isinstance(exclude, str) or not isinstance(exclude, Iterable) else exclude
    return frozenset(item if isinstance(item, str) else _unwrap(item).connection_id for item in items)


def _is_text(message: ChannelMessage) -> bool:
    """Whether an SSE stream can carry it."""
    return message.format != "bytes" and not message.attachments


def _unwrap(ws: Any) -> WebSocket:
    """The ``WebSocket`` itself, or the one behind a ``SocketIOConnection``."""
    if not isinstance(ws, WebSocket):
        ws = getattr(ws, "websocket", ws)
        if not isinstance(ws, WebSocket):
            raise TypeError(f"expected a WebSocket, got {type(ws).__name__}")
    return ws


def _denied(action: str, topic: str, reason: str = "topic_policy") -> ForbiddenError:
    error = ForbiddenError(f"not allowed to {action} {topic!r}", detail={"reason": reason, "topic": topic})
    # A client caused this: the WebSocket runtime answers with it instead of
    # reporting an unhandled error (see ``lauren._ws_runtime``).
    error._lauren_ws_denial = True  # type: ignore[attr-defined]
    return error


def _client_socket() -> WebSocket | None:
    """The WebSocket whose hook is running, when the caller runs in one."""
    context = _CURRENT.get()
    lease = context._lease if context is not None and context.kind == "websocket" else None
    return lease.framework_values.get(WebSocket) if lease is not None else None


class Channels:
    """Topic-addressed messaging to WebSocket and SSE clients on every worker.

    Import ``ChannelsModule.for_root()`` and inject ``Channels``. A WebSocket
    joins topics with :meth:`join`, an SSE response subscribes with
    :meth:`stream`; :meth:`broadcast` reaches both, whichever node they are on.

    Delivery is at most once and never waits for a client: every subscriber has
    a bounded buffer. Messages that one task broadcasts to a topic one after
    another arrive in that order. On a topic with ``history=`` every subscriber of
    every node gets all messages in one order, that of the history. Order across
    publishers is not defined on other topics, nor is order between broadcasts
    and frames sent directly with ``ws.send_*``.
    """

    def __init__(
        self,
        *,
        pubsub: PubSub,
        policies: PolicyTable,
        history: GlobTable[HistoryConfig],
        presence: PresenceConfig,
        presence_store: PresenceStore,
        options: HubOptions,
    ) -> None:
        self._pubsub = pubsub
        self._policies = policies
        self._history = history
        self._options = options
        self._store = presence_store
        self._encoder: Any = None
        self._connections: dict[str, Connection] = {}
        self._topics: dict[str, _Topic] = {}
        #: Topics the current backend subscription covers.
        self._interest: set[str] = set()
        self._subscription: Subscription | None = None
        #: Own messages on topics with history that are being published.
        self._echoes: dict[str, _Echo] = {}
        self._echo_ids = itertools.count(1)
        #: Those of them whose caller was cancelled, oldest first.
        self._cancelled: dict[_Echo, None] = {}
        #: Own messages that were delivered before they came back, oldest first.
        self._ahead: dict[str, None] = {}
        #: Whether own messages come back over this subscription; ``None``: not known yet.
        self._returns_own: bool | None = None
        #: How many messages came over the subscriptions, to notice one that is silent.
        self._received = 0
        self._silence: asyncio.TimerHandle | None = None
        self._late = False
        self._topic_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()
        self._tasks: set[asyncio.Task[Any]] = set()
        self._loops: list[asyncio.Task[None]] = []
        self._started = False
        self._draining = False
        self._closed = False
        #: Set when Socket.IO clients may move between workers (``lauren._socketio_handover``).
        self._handover: Any = None
        spans, shared = (getattr(part, "distributed", True) for part in (pubsub, presence_store))
        self.presence = Presence(
            self, presence, presence_store, node_local=spans and not shared, shared=spans and shared
        )

    @property
    def node_id(self) -> str:
        """This process's id on the backplane."""
        return self._pubsub.node_id

    # -- membership -----------------------------------------------------------

    async def join(self, ws: AnyWebSocket, topic: str) -> None:
        """Subscribe a WebSocket to ``topic``. Idempotent; undone automatically on disconnect.

        The matching :class:`TopicPolicy` decides (``default_policy`` when none
        matches); a refusal raises :class:`~lauren.ForbiddenError`, which the
        client receives as a ``forbidden`` error (or close code 1008 from
        ``@on_connect``). ``user:`` and ``conn:`` topics other than the
        connection's own always need a policy.
        """
        ws = _unwrap(ws)
        check_topic(topic)
        connection = self._connect(ws)
        if topic in connection.topics:
            return
        await self._authorize_client(ws, "join", topic)
        await self._atomic(self._join(connection, topic))

    async def leave(self, ws: AnyWebSocket, topic: str) -> None:
        """Unsubscribe from ``topic`` and drop the connection from its roster. Idempotent."""
        connection = self._find(ws)
        if connection is not None:
            await self._atomic(self._leave(connection, (topic,)))

    async def leave_all(self, ws: AnyWebSocket) -> None:
        """Leave every topic. Runs by itself after ``@on_disconnect``."""
        connection = self._find(ws)
        if connection is not None:
            await self._atomic(self._leave(connection, None))

    async def identify(self, ws: AnyWebSocket, user_id: Any) -> None:
        """Record who the connection belongs to and join its ``user:{user_id}`` topic.

        Call it with an id the server verified; it is not checked against a
        policy. Identifying as somebody else leaves the previous user's topic.
        """
        ws = _unwrap(ws)
        name = "" if user_id is None else str(user_id)
        if not name:
            raise ValueError("channels.identify() needs a nonempty user id")
        topic = check_topic(USER_PREFIX + name)
        connection = self._connect(ws)
        previous, connection.user_id = connection.user_id, name
        if previous is not None and previous != name:
            await self._atomic(self._leave(connection, (USER_PREFIX + previous,)))
        await self._atomic(self._join(connection, topic))

    # -- publishing -------------------------------------------------------------

    async def broadcast(
        self,
        topic: str,
        data: Any,
        *,
        event: str | None = None,
        exclude: AnyWebSocket | str | Iterable[AnyWebSocket | str] | None = None,
        authorize: bool = True,
    ) -> int:
        """Send ``data`` as ``event`` (default ``"message"``) to every subscriber of ``topic``, on every node.

        ``data`` is encoded once with the app's JSON encoder. ``exclude`` skips
        connections (sockets or connection ids) on every node. Called from a
        WebSocket hook, the topic's policy must allow the client to publish;
        pass ``authorize=False`` for a message the server sends on its own
        account. Returns how many subscribers of *this* node the message was
        queued for. Raises when the payload cannot be encoded or the backend is
        unreachable (this node's members may have it by then).
        """
        check_topic(topic)
        if event is None:
            event = DEFAULT_EVENT
        else:
            check_event(event)
        if authorize:
            await self._authorize_publisher(topic)
        return await self._publish(
            ChannelMessage(
                topic=topic,
                event=event,
                data=self._encode(data),
                origin_node=self.node_id,
                exclude=_connection_ids(exclude),
            )
        )

    async def send_to_user(
        self, user_id: Any, data: Any, *, event: str | None = None, authorize: bool = True
    ) -> int:
        """Send to every connection identified as ``user_id``, on every node."""
        return await self.broadcast(f"{USER_PREFIX}{user_id}", data, event=event, authorize=authorize)

    # -- streams ----------------------------------------------------------------

    def stream(
        self, topic: str, *topics: str, last_event_id: str | None = None
    ) -> AsyncIterator[ServerSentEvent]:
        """Subscribe an SSE response: ``EventStream(channels.stream("room:1"))``.

        Yields one :class:`~lauren.sse.ServerSentEvent` per message, its data the
        JSON text of the payload. The subscription starts with the iteration and
        ends with it, so a client that disconnects leaves nothing behind. On a
        topic with ``history=``, events carry an ``id``; pass the client's
        ``last_event_id`` to replay what it missed, or to get one ``channels.gap``
        event when that is no longer known. A subscriber too slow for its buffer
        gets ``channels.lagged`` with the number of lost messages, and the stream
        ends when it does not catch up. No policy runs here: the route's guards
        (or :meth:`authorize`) decide who may listen.
        """
        names = tuple(dict.fromkeys(check_topic(name) for name in (topic, *topics)))
        return _Events(self._stream(names, last_event_id))

    # -- authorization ------------------------------------------------------------

    async def authorize(self, context: Any, topic: str, action: str = "join") -> None:
        """Apply the topic policies outside a WebSocket hook; raises :class:`~lauren.ForbiddenError`.

        For SSE routes: ``await channels.authorize(ctx, f"room:{room_id}")``
        before returning the stream. ``context`` is passed to the policy as
        ``ctx``; ``action`` is ``"join"`` or ``"publish"``.
        """
        if action not in ("join", "publish"):
            raise ValueError(f"action must be 'join' or 'publish', got {action!r}")
        check_topic(topic)
        if not await self._allowed(context, action, topic):
            raise _denied(action, topic)

    # -- introspection --------------------------------------------------------------

    def local_topics(self) -> list[str]:
        """The topics with a member or stream on this node."""
        return [
            topic
            for topic, entry in self._topics.items()
            if (entry.members or entry.streams) and not topic.startswith(INTERNAL_PREFIX)
        ]

    def local_members(self, topic: str) -> list[WebSocket]:
        """The WebSockets on ``topic`` connected to this node (see ``presence.list`` for all nodes)."""
        entry = self._topics.get(topic)
        return [connection.ws for connection in entry.members.values()] if entry is not None else []

    def local_count(self, topic: str) -> int:
        """How many WebSockets and streams of this node are subscribed to ``topic``."""
        entry = self._topics.get(topic)
        return len(entry.members) + len(entry.streams) if entry is not None else 0

    # ------------------------------------------------------------------------------
    # Membership internals
    # ------------------------------------------------------------------------------

    def _check_open(self) -> None:
        if self._closed:
            raise LifecycleViolationError("channels are closed: the application has shut down")

    def _find(self, ws: Any) -> Connection | None:
        return self._connections.get(_unwrap(ws).connection_id)

    def _member(self, ws: Any, topic: str) -> Connection:
        connection = self._find(ws)
        if connection is None or topic not in connection.topics:
            raise WebSocketError(f"join {topic!r} before using presence on it", detail={"topic": topic})
        return connection

    def _connect(self, ws: WebSocket) -> Connection:
        """The hub's record of ``ws``, created (and tied to its disconnect) on first use."""
        self._check_open()
        connection = self._connections.get(ws.connection_id)
        if connection is not None:
            return connection
        options = self._options

        def lagged(count: int) -> Frame:
            return self._frame(ws, EVENT_LAGGED, {"dropped": count})

        outbox = Outbox(
            ws,
            size=options.outbox_size,
            policy=options.slow_consumer,
            send_timeout=options.send_timeout,
            lagged=lagged,
        )
        connection = Connection(ws, outbox)
        if not ws._add_close_hook(self, lambda: self._disconnected(connection)):
            raise WebSocketError("cannot join a topic: the connection is closed")
        ws._outbox = outbox
        self._connections[connection.id] = connection
        return connection

    async def _join(self, connection: Connection, topic: str) -> None:
        async with connection.lock:
            if connection.closed or self._closed:
                raise WebSocketError(f"cannot join {topic!r}: the connection is closed")
            if topic in connection.topics:
                return
            if len(connection.topics) >= self._options.max_topics_per_connection:
                raise _denied("join", topic, "topic_limit")
            connection.topics.add(topic)
            self._topics.setdefault(topic, _Topic()).members[connection.id] = connection
            try:
                await self._sync_interest(topic)
            except BaseException:
                self._remove_member(connection, topic)
                raise

    def _remove_member(self, connection: Connection, topic: str) -> None:
        connection.topics.discard(topic)
        entry = self._topics.get(topic)
        if entry is not None:
            entry.members.pop(connection.id, None)
            self._drop_if_empty(topic, entry)

    def _drop_if_empty(self, topic: str, entry: _Topic) -> None:
        if not entry.members and not entry.streams and not entry.away:
            del self._topics[topic]
            self.presence._known.pop(topic, None)

    async def _leave(self, connection: Connection, topics: Iterable[str] | None) -> None:
        async with connection.lock:
            leaving = [
                topic
                for topic in (tuple(connection.topics) if topics is None else topics)
                if topic in connection.topics
            ]
            for topic in leaving:
                self._remove_member(connection, topic)
            for topic in leaving:
                await self.presence._forget(connection, topic)
                await self._release(topic)

    async def _disconnected(self, connection: Connection) -> None:
        """Close hook of a WebSocket: runs after ``@on_disconnect``, however the connection ended.

        Each branch runs in one task: a caller that is cancelled must not leave the user in presence.
        """
        recovery = connection.ws._recovery
        if recovery is not None and recovery.away and not self._closed:
            await self._settle(self._park_or_close(connection, recovery))
            return
        self._detach(connection)
        await self._settle(self._close(connection))

    def _detach(self, connection: Connection) -> None:
        """Stop deliveries, before anything is awaited."""
        connection.closed = True
        self._connections.pop(connection.id, None)
        for topic in connection.topics:
            entry = self._topics.get(topic)
            if entry is not None:
                entry.members.pop(connection.id, None)

    async def _close(self, connection: Connection) -> None:
        try:
            await connection.outbox.aclose()
        finally:
            await self._leave(connection, None)

    async def _park_or_close(self, connection: Connection, recovery: Any) -> None:
        try:
            await self._park(connection, recovery)
        finally:
            if not connection.closed:
                self._detach(connection)
                await self._close(connection)

    async def _park(self, connection: Connection, recovery: Any) -> None:
        """Keep the topics of a client that may come back; what is published there is kept for it."""
        async with connection.lock:
            frames = await connection.outbox.hand_over()
            if frames is None:
                recovery.end()  # messages are missing, so the client must start again
                return
            connection.closed = True
            for frame in frames:
                recovery.keep(frame)
            self._connections.pop(connection.id, None)
            topics = tuple(connection.topics)
            for topic in topics:
                entry = self._topics[topic]
                del entry.members[connection.id]
                entry.away[connection.id] = connection
            recovery.parked.append(_ParkedConnection(self, connection, topics))
            for topic in tuple(connection.presence):
                await self.presence._forget(connection, topic)

    async def _resume(self, parked: _ParkedConnection, ws: WebSocket) -> None:
        """Put a client that is back into its topics, except those a policy now refuses."""
        old = parked.connection
        connection = self._connect(ws)
        connection.user_id = old.user_id
        refused = []
        for topic in parked.topics:
            try:
                await self._authorize_client(ws, "join", topic)
            except ForbiddenError:
                refused.append(topic)
        for topic in parked.topics:
            entry = self._topics.get(topic)
            if entry is None or entry.away.pop(old.id, None) is None:
                continue  # the client left for good in the meantime
            if topic not in refused:
                entry.members[connection.id] = connection
                connection.topics.add(topic)
                continue
            logger.warning("channels: a recovered connection may not join %r any more", topic)
            self._drop_if_empty(topic, entry)
            if topic not in self._topics:
                self._spawn(self._release(topic))

    def _listen(self, topic: str, handover: Any) -> None:
        """Pass what nodes publish on ``topic`` to ``handover.offer``, once the interest is in sync."""
        self._handover = handover
        self._topics.setdefault(topic, _Topic()).streams.add(handover)

    def _unlisten(self, topic: str, handover: Any) -> None:
        entry = self._topics.get(topic)
        if entry is not None:
            entry.streams.discard(handover)
            self._drop_if_empty(topic, entry)
            if not self._closed:
                self._spawn(self._release(topic))

    async def _hold(self, ws: Any, topics: list[str], parked: list[Any]) -> _ParkedConnection:
        """Subscribe to the topics of a client that comes from another node, as if it were away here.

        The result is in ``parked`` before anything is awaited, for the caller to drop.
        """
        rooms = _ParkedConnection(self, Connection(ws, None), tuple(topics))  # type: ignore[arg-type]
        parked.append(rooms)
        for topic in topics:
            self._topics.setdefault(topic, _Topic()).away[rooms.connection.id] = rooms.connection
        for topic in topics:
            await self._sync_interest(topic)
        return rooms

    def _forget_away(self, parked: _ParkedConnection) -> None:
        for topic in parked.topics:
            entry = self._topics.get(topic)
            if entry is not None and entry.away.get(parked.connection.id) is parked.connection:
                del entry.away[parked.connection.id]
                self._drop_if_empty(topic, entry)
                if topic not in self._topics and not self._closed:
                    self._spawn(self._release(topic))

    async def _sync_interest(self, topic: str) -> None:
        """Make the backend subscription match local interest in ``topic``."""
        lock = self._topic_locks.get(topic)
        if lock is None:
            if self._subscription is None or (topic in self._topics) == (topic in self._interest):
                return
            lock = self._topic_locks[topic] = asyncio.Lock()
        async with lock:
            subscription = self._subscription
            if subscription is None:
                return  # not started, or reconnecting: the next subscription covers every topic
            if topic in self._topics and topic not in self._interest:
                await subscription.add(topic)
                if self._subscription is subscription:
                    self._interest.add(topic)
            elif topic not in self._topics and topic in self._interest:
                self._interest.discard(topic)
                self._stop_waiting(topic)
                await subscription.remove(topic)

    async def _release(self, topic: str) -> None:
        try:
            await self._sync_interest(topic)
        except Exception as exc:  # harmless: messages nobody here wants are ignored
            logger.warning("channels: could not unsubscribe from %r: %r", topic, exc)

    # ------------------------------------------------------------------------------
    # Authorization internals
    # ------------------------------------------------------------------------------

    async def _allowed(self, context: Any, action: str, topic: str) -> bool:
        match = self._policies.match(topic)
        if match is not None:
            return await self._policies.allows(match[0], action, context, match[1])
        if action != "join":
            return True
        return self._options.default_policy == "allow" and not topic.startswith(
            (USER_PREFIX, CONNECTION_PREFIX)
        )

    async def _authorize_client(self, ws: WebSocket, action: str, topic: str) -> None:
        if action == "join":
            connection = self._connections.get(ws.connection_id)
            user = connection.user_id if connection is not None else None
            if topic == CONNECTION_PREFIX + ws.connection_id or (user and topic == USER_PREFIX + user):
                return
        if not await self._allowed(ws._context, action, topic):
            raise _denied(action, topic)

    async def _authorize_publisher(self, topic: str) -> None:
        if self._policies.entries:
            ws = _client_socket()
            if ws is not None:
                await self._authorize_client(ws, "publish", topic)

    # ------------------------------------------------------------------------------
    # Fan-out
    # ------------------------------------------------------------------------------

    def _encode(self, data: Any) -> bytes:
        encoded: bytes = (self._encoder or get_active_encoder()).encode_compact(data)
        return encoded

    def _encode_text(self, data: Any) -> str:
        return self._encode(data).decode("utf-8")

    def _frame(self, ws: WebSocket, event: str, data: Any) -> Frame:
        return ws._protocol.encode_event(event, data, encode=self._encode_text)  # type: ignore[no-any-return]

    async def _publish(self, message: ChannelMessage, *, retain: bool = True) -> int:
        self._check_open()
        history = self._history.match(message.topic) if retain and self._history else None
        sent = None
        if self._handover is not None:
            message, sent = self._handover.sending(message)
        if history is not None:
            # To the end even when the caller is cancelled: other nodes may have the message.
            echo = _Echo(message.topic)
            task = echo.task = self._spawn(self._publish_retained(message, history, echo))
            if sent is not None:
                task.add_done_callback(lambda _: sent.set_result(None))
            try:
                delivered = await asyncio.shield(task)
            except asyncio.CancelledError:
                self._leave_behind(echo, task)
                raise
        else:
            try:
                delivered = self._deliver(message)
                await self._pubsub.publish(message)
            finally:
                if sent is not None:
                    sent.set_result(None)
        # Let the writers run: a burst of broadcasts must not fill buffers by itself.
        await asyncio.sleep(0)
        return delivered

    async def _publish_retained(self, message: ChannelMessage, history: HistoryConfig, echo: _Echo) -> int:
        """Publish on a topic with history and wait until the message came back in its place."""
        key = str(next(self._echo_ids))
        self._echoes[key] = echo
        subscription, received = self._subscription, self._received
        if (
            self._closed
            or subscription is None
            or message.topic not in self._interest
            or self._returns_own is False
        ):
            echo.stop()
        try:
            message = replace(message, headers={**message.headers, _ECHO: key})
            try:
                message_id = await self._pubsub.publish_retained(message, history)  # type: ignore[attr-defined]
            except (Exception, asyncio.CancelledError):
                if echo.delivered is not None:  # published, and only the answer is missing
                    return echo.delivered
                raise
            finally:
                echo.sent()
            if not echo.over.done():
                await asyncio.wait({echo.over}, timeout=_ECHO_TIMEOUT)
            if not echo.over.done():
                self._missing(message.topic, subscription, received)
        finally:
            del self._echoes[key]
        if echo.delivered is not None:
            return echo.delivered
        if self._started:  # messages of other nodes may be missing before it
            message = replace(message, headers={**message.headers, _UNPLACED: "1"})
        if message.topic in self._topics:
            self._ahead[key] = None
            if len(self._ahead) > _MAX_AHEAD:
                del self._ahead[next(iter(self._ahead))]
        return self._deliver(replace(message, id=message_id))

    def _leave_behind(self, echo: _Echo, task: asyncio.Task[int]) -> None:
        """Nobody waits for this broadcast any more: finish it, but within limits."""
        if task.done():
            return
        self._cancelled[echo] = None
        task.add_done_callback(lambda _: self._cancelled.pop(echo, None))
        echo.limit(_CANCELLED_TIMEOUT)
        if len(self._cancelled) > _MAX_CANCELLED:
            oldest = next(iter(self._cancelled))
            del self._cancelled[oldest]
            oldest.hurry()

    def _receive(self, message: ChannelMessage) -> None:
        """Deliver what came over the subscription, except own messages that were delivered already."""
        self._received += 1
        if message.origin_node != self.node_id:
            self._deliver(message)
            return
        key = message.headers.get(_ECHO)
        if key is None:
            return
        self._returns_own = True
        echo = self._echoes.get(key)
        if echo is None:
            if key in self._ahead:
                del self._ahead[key]
            else:  # its broadcast failed or was cancelled, but the message was published
                self._deliver(message)
        elif echo.delivered is None:
            echo.delivered = self._deliver(message)
            self._late = False
            echo.stop()
            echo.limit(_ECHO_TIMEOUT)

    def _missing(self, topic: str, subscription: Subscription | None, received: int) -> None:
        """An own message did not come back in time: it is late, or the subscription is dead."""
        if not self._late:
            self._late = True
            logger.warning(
                "channels: a message on %r did not come back from the pub/sub backend within %.1fs; "
                "subscriptions must return the node's own messages with their headers",
                topic,
                _ECHO_TIMEOUT,
            )
        if self._returns_own is None:
            self._returns_own = False  # probably it never does: do not wait again until one comes
        elif self._returns_own and self._silence is None and received == self._received:
            self._silence = asyncio.get_running_loop().call_later(
                _SILENCE_TIMEOUT - _ECHO_TIMEOUT, self._replace, subscription, received
            )

    def _replace(self, subscription: Subscription | None, received: int) -> None:
        """Close a subscription if it is still silent: :meth:`_dispatch` opens the next one."""
        self._silence = None
        if self._closed or subscription is None or subscription is not self._subscription:
            return
        if received != self._received:
            return
        logger.warning("channels: the pub/sub subscription is silent, subscribing again")
        self._subscription = None
        self._returns_own = None  # once is enough if own messages do not come back
        self._stop_waiting()
        self._spawn(subscription.aclose())

    def _stop_waiting(self, topic: str | None = None) -> None:
        """Own messages (on ``topic``) no longer come back: their broadcasts deliver them."""
        for echo in self._echoes.values():
            if topic in (None, echo.topic):
                echo.stop()

    async def _publish_raw(
        self, topic: str, data: bytes, format: PayloadFormat, exclude: AnyWebSocket | None
    ) -> int:
        """``BroadcastGroup.broadcast``: a frame without an event envelope."""
        check_topic(topic)
        await self._authorize_publisher(topic)
        return await self._publish(
            ChannelMessage(
                topic=topic,
                event=None,
                data=data,
                origin_node=self.node_id,
                exclude=_connection_ids(exclude),
                format=format,
            )
        )

    async def _publish_event(
        self, topic: str, event: str, args: tuple[Any, ...], exclude: AnyWebSocket | None
    ) -> int:
        """``BroadcastGroup.emit``: an event with any number of arguments, binary ones included."""
        check_topic(topic)
        check_event(event)
        await self._authorize_publisher(topic)
        text, attachments = encode_args(args, self._encode_text)
        if attachments:
            refuse_binary(topic, self.local_members(topic), socket_of(exclude))
        # The usual form of an event where it says the same: other nodes and history know it.
        plain = not attachments and (not args or (len(args) == 1 and text != "[null]"))
        return await self._publish(
            ChannelMessage(
                topic=topic,
                event=event,
                data=((text[1:-1] or "null") if plain else text).encode("utf-8"),
                origin_node=self.node_id,
                exclude=_connection_ids(exclude),
                format="json" if plain else "args",
                attachments=attachments,
            )
        )

    async def _announce(
        self, topic: str, event: str, payload: Any, *, exclude: frozenset[str] = frozenset()
    ) -> None:
        """Publish a framework event: no policy, never part of a topic's history."""
        if self._closed:
            return
        await self._publish(
            ChannelMessage(
                topic=topic,
                event=event,
                data=self._encode(payload),
                origin_node=self.node_id,
                exclude=exclude,
            ),
            retain=False,
        )

    def _send_to(self, connection: Connection, event: str, data: Any) -> None:
        connection.outbox.put(self._frame(connection.ws, event, data))

    def _deliver_here(self, topic: str, event: str, payload: Any) -> None:
        """An event for this node's members only."""
        self._deliver(
            ChannelMessage(topic=topic, event=event, data=self._encode(payload), origin_node=self.node_id)
        )

    def _deliver(self, message: ChannelMessage) -> int:
        """Queue ``message`` for this node's subscribers; never waits for any of them."""
        if message.headers and MARKER in message.headers:
            return 0
        entry = self._topics.get(message.topic)
        if entry is None:
            return 0
        if message.event == EVENT_PRESENCE_DIFF:
            self.presence._delivered(message)
        delivered = 0
        frames: dict[int, Frame | None] = {}  # one encoding per wire protocol
        for connection in tuple(entry.members.values()):
            if connection.id in message.exclude:
                continue
            protocol = connection.ws._protocol
            key = id(protocol)
            if key not in frames:
                frame = self._message_frame(protocol, message)
                if self._handover is not None:
                    frame = self._handover.keyed(protocol, frame, message)
                frames[key] = frame
            frame = frames[key]
            if frame is None:
                continue
            if message.event == EVENT_PRESENCE_DIFF and message.topic in connection.held:
                connection.held[message.topic].append(frame)
                delivered += 1
            elif connection.outbox.put(frame):
                delivered += 1
        if entry.away:
            for connection in tuple(entry.away.values()):  # a full one leaves
                if connection.id in message.exclude:
                    continue
                protocol = connection.ws._protocol
                if id(protocol) not in frames:
                    frame = self._message_frame(protocol, message)
                    if self._handover is not None:
                        frame = self._handover.keyed(protocol, frame, message)
                    frames[id(protocol)] = frame
                connection.ws._recovery.keep(frames[id(protocol)])
        for stream in tuple(entry.streams):
            stream.offer(message)
            delivered += 1
        return delivered

    def _message_frame(self, protocol: Any, message: ChannelMessage) -> Frame | None:
        if message.format == "bytes":
            return message.data
        text = message.data.decode("utf-8")
        if message.event is None:
            wrap = getattr(protocol, "encode_unnamed", None)
            return text if wrap is None else wrap(text, is_json=message.format == "json")  # type: ignore[no-any-return]
        if (
            type(protocol) is JsonEnvelopeProtocol and message.format != "args"
        ):  # splice the encoded payload into its envelope
            return f'{{"event":{json.dumps(message.event)},"data":{text}}}'
        try:
            if message.format == "args":
                frame = encode_group_event(
                    protocol, message.event, text, message.attachments, self._encode_text
                )
                if frame is None:
                    logger.error(
                        "channels: event %r on %r has binary data, which its plain WebSocket members cannot get",
                        message.event,
                        message.topic,
                    )
                return frame
            data = json.loads(text) if message.format == "json" else text
            return protocol.encode_event(message.event, data, encode=self._encode_text)  # type: ignore[no-any-return]
        except Exception:
            logger.exception("channels: %r could not encode event %r", protocol, message.event)
            return None

    # ------------------------------------------------------------------------------
    # SSE
    # ------------------------------------------------------------------------------

    async def _stream(
        self, topics: tuple[str, ...], last_event_id: str | None
    ) -> AsyncGenerator[ServerSentEvent, None]:
        finishes = FINISHES.get()
        if self._closed or (self._draining and not finishes):
            return
        stream = _Stream(self._options.stream_buffer, self._options.send_timeout)
        stream.finishes = finishes
        # The position the client has reached on each topic that can be resumed.
        positions = {topic: "" for topic in topics if self._history and self._history.match(topic)}
        for topic in topics:
            self._topics.setdefault(topic, _Topic()).streams.add(stream)
        try:
            for topic in topics:
                await self._atomic(self._sync_interest(topic))
            replayed: set[tuple[str, str | None]] = set()
            stream.sending = SENDING.get()
            if last_event_id and positions:
                # Live messages are already being buffered, so nothing falls between the two.
                for item in await self._replay(positions, last_event_id):
                    if isinstance(item, str):
                        yield ServerSentEvent(event=EVENT_GAP, data={"topic": item})
                    else:
                        replayed.add((item.topic, item.id))
                        yield self._event(item, positions)
            while True:
                received = await stream.next()
                stream.sending = SENDING.get()
                if received is None:
                    return
                if isinstance(received, int):
                    yield ServerSentEvent(event=EVENT_LAGGED, data={"dropped": received})
                elif _is_text(received) and (received.topic, received.id) not in replayed:
                    yield self._event(received, positions)
        finally:
            stream.end()
            for topic in topics:
                entry = self._topics.get(topic)
                if entry is not None:
                    entry.streams.discard(stream)
                    self._drop_if_empty(topic, entry)
            await self._settle(self._release_all(topics))

    async def _release_all(self, topics: Iterable[str]) -> None:
        for topic in topics:
            await self._release(topic)

    async def _replay(self, positions: dict[str, str], last_event_id: str) -> list[ChannelMessage | str]:
        """What the client missed on each resumable topic; a topic name marks a gap there."""
        parts = last_event_id.split(_POSITION_SEPARATOR) if len(last_event_id) <= _MAX_EVENT_ID else []
        if len(parts) != len(positions):
            return list(positions)
        found: list[ChannelMessage | str] = []
        for topic, position in zip(tuple(positions), parts):
            if not position:
                continue  # the client had seen nothing on this topic
            replay = await self._pubsub.replay(topic, position)  # type: ignore[attr-defined]
            if replay.gap:
                found.append(topic)
            else:
                positions[topic] = position
                found.extend(m for m in replay.messages if _is_text(m) and MARKER not in m.headers)
        return found

    def _event(self, message: ChannelMessage, positions: dict[str, str]) -> ServerSentEvent:
        event_id: str | None = None
        if message.id is not None and message.topic in positions:
            # A presence diff is not retained: no position to resume from.
            if message.event != EVENT_PRESENCE_DIFF and _UNPLACED not in message.headers:
                positions[message.topic] = message.id
            event_id = _POSITION_SEPARATOR.join(positions.values()) or None
        text = message.data.decode("utf-8")
        return ServerSentEvent(
            data=text if message.format != "args" else self._encode_text(event_data(text)),
            event=message.event if message.event != DEFAULT_EVENT else None,
            id=event_id,
        )

    # ------------------------------------------------------------------------------
    # Tasks and lifecycle
    # ------------------------------------------------------------------------------

    def _spawn(self, coro: Coroutine[Any, Any, T]) -> asyncio.Task[T]:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._reap)
        return task

    def _reap(self, task: asyncio.Task[Any]) -> None:
        self._tasks.discard(task)
        if not task.cancelled():
            task.exception()  # retrieved here when the caller was cancelled and never looks

    async def _atomic(self, coro: Coroutine[Any, Any, T]) -> T:
        """Run ``coro`` to completion even when the caller is cancelled while waiting."""
        return await asyncio.shield(self._spawn(coro))

    async def _settle(self, coro: Coroutine[Any, Any, None]) -> None:
        """Run cleanup to completion, but wait at most ``_CLEANUP_TIMEOUT`` for it."""
        task = self._spawn(coro)
        await asyncio.wait({task}, timeout=_CLEANUP_TIMEOUT)
        if task.done() and not task.cancelled() and task.exception() is not None:
            logger.error("channels: cleanup failed", exc_info=task.exception())

    def _bind(self, *, container: DIContainer, encoder: Any) -> None:
        """Phase 7 of ``LaurenFactory.create``."""
        self._encoder = encoder
        self._policies.bind(container)

    @post_construct
    async def _start(self) -> None:
        if self._started:
            return
        await self._pubsub.start()
        try:
            await _call_optional(self._store, "start")
            subscription = await self._subscribe()
        except BaseException:
            await self._pubsub.close()
            raise
        self._started = True
        self._loops = [
            asyncio.create_task(self._dispatch(subscription)),
            asyncio.create_task(self.presence._run()),
        ]

    async def _subscribe(self) -> Subscription:
        """Open a backend subscription covering every topic with local interest."""
        topics = set(self._topics)
        subscription = self._pubsub.subscribe(*topics)
        await subscription.__aenter__()
        self._interest = topics
        self._subscription = subscription
        for topic in topics ^ set(self._topics):  # joined or left while the subscription opened
            await self._sync_interest(topic)
        return subscription

    async def _dispatch(self, subscription: Subscription | None) -> None:
        """Deliver other nodes' messages; reconnect with backoff when the backend fails."""
        delay = _BACKOFF_FIRST
        while True:
            try:
                if subscription is None:
                    subscription = await self._subscribe()
                    logger.info("channels: resubscribed to the pub/sub backend")
                    self._report_gaps()
                    self.presence._interrupted()
                async for message in subscription:
                    delay = _BACKOFF_FIRST
                    self._receive(message)
                error: Exception | None = None
            except Exception as exc:
                error = exc
            lost, subscription, self._subscription = subscription or self._subscription, None, None
            self._stop_waiting()
            pause = delay * random.uniform(0.5, 1.0)
            logger.warning("channels: pub/sub subscription lost, reconnecting in %.1fs: %r", pause, error)
            if lost is not None:
                try:
                    await lost.aclose()
                except Exception as exc:
                    logger.debug("channels: closing the lost subscription failed: %r", exc)
            await asyncio.sleep(pause)
            delay = min(delay * 2, _BACKOFF_MAX)

    def _report_gaps(self) -> None:
        """Tell the streams that can be resumed that messages of other nodes may be missing."""
        for topic, entry in self._topics.items():
            if entry.streams and self._history.match(topic) and not topic.startswith(INTERNAL_PREFIX):
                gap = ChannelMessage(topic=topic, event=EVENT_GAP, data=self._encode({"topic": topic}))
                for stream in tuple(entry.streams):
                    stream.offer(gap)

    def _end_streams(self, *, everything: bool = False) -> None:
        """Start of shutdown: end SSE responses so that draining does not wait for them.

        Those whose route or response says ``on_shutdown="finish"`` go on until ``everything`` ends.
        """
        self._draining = True
        for entry in tuple(self._topics.values()):
            for stream in tuple(entry.streams):
                if everything or not stream.finishes:
                    stream.end()

    @pre_destruct
    async def _stop(self) -> None:
        if self._closed:
            return
        self._end_streams(everything=True)
        connections = list(self._connections.values())
        if connections:
            await self._settle(self._disconnect_all(connections))
        self._closed = True
        if self._silence is not None:
            self._silence.cancel()
        for loop_task in self._loops:
            loop_task.cancel()
        await asyncio.gather(*self._loops, return_exceptions=True)
        self._stop_waiting()
        if self._tasks:
            _, unfinished = await asyncio.wait(set(self._tasks), timeout=_CLEANUP_TIMEOUT)
            for task in unfinished:
                task.cancel()
        subscription, self._subscription = self._subscription, None
        if not self._started:
            return
        steps: list[tuple[str, Callable[[], Any]]] = [
            ("presence store", lambda: _call_optional(self._store, "close")),
            ("pub/sub backend", self._pubsub.close),
        ]
        if subscription is not None:
            steps.insert(0, ("subscription", subscription.aclose))
        for name, step in steps:
            try:
                await step()
            except Exception:
                logger.exception("channels: closing the %s failed", name)

    async def _disconnect_all(self, connections: list[Connection]) -> None:
        for connection in connections:
            await self._disconnected(connection)


async def _call_optional(target: Any, name: str) -> None:
    method = getattr(target, name, None)
    if callable(method):
        await method()


class _ParkedConnection:
    """The topics of a client that is away (see ``lauren._socketio_recovery.ParkedRooms``)."""

    def __init__(self, hub: Channels, connection: Connection, topics: tuple[str, ...]) -> None:
        self._hub = hub
        self.connection = connection
        self.topics = topics

    async def resume(self, ws: WebSocket) -> None:
        await self._hub._resume(self, ws)

    def drop(self) -> None:
        self._hub._forget_away(self)


class ChannelBroadcastGroup(BroadcastGroup):
    """The ``BroadcastGroup`` an app gets with ``ChannelsModule``: groups are topics, on every node.

    The interface and the frames are those of ``BroadcastGroup``. ``members``,
    ``member_count``, ``groups`` and the count ``broadcast`` returns describe
    this node only.
    """

    def __init__(self, hub: Channels) -> None:
        super().__init__()
        self._hub = hub

    async def subscribe(self, group: str, ws: AnyWebSocket) -> None:
        await self._hub.join(ws, group)

    async def unsubscribe(self, group: str, ws: AnyWebSocket) -> None:
        await self._hub.leave(ws, group)

    async def unsubscribe_all(self, ws: AnyWebSocket) -> None:
        await self._hub.leave_all(ws)

    async def broadcast(
        self, group: str, message: Any, *, as_bytes: bool = False, exclude: AnyWebSocket | None = None
    ) -> int:
        if as_bytes:
            if not isinstance(message, (bytes, bytearray)):
                raise TypeError("as_bytes=True requires bytes or bytearray")
            return await self._hub._publish_raw(group, bytes(message), "bytes", exclude)
        if isinstance(message, str):
            return await self._hub._publish_raw(group, message.encode("utf-8"), "text", exclude)
        return await self._hub._publish_raw(group, self._hub._encode(message), "json", exclude)

    async def emit(self, group: str, event: str, *args: Any, exclude: AnyWebSocket | None = None) -> int:
        return await self._hub._publish_event(group, event, args, exclude)

    def groups(self) -> list[str]:
        return self._hub.local_topics()

    def members(self, group: str) -> list[WebSocket]:
        return list(self._hub.local_members(group))

    def member_count(self, group: str) -> int:
        return len(self._hub.local_members(group))

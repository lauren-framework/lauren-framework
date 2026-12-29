"""Socket.IO protocol adapter for lauren WebSocket controllers.

Lets the official Socket.IO JavaScript / TypeScript / Swift / Kotlin
clients (v4+) talk to a lauren backend without any wire-level protocol
work in user code. The adapter implements the **WebSocket transport**
of Engine.IO v4 + Socket.IO v5, which is what every modern Socket.IO
deployment defaults to.

Quick start
-----------

.. code-block:: python

    from lauren import LaurenFactory, module
    from lauren.socketio import (
        SocketIOConnection,
        on_socketio_event,
        socketio_controller,
    )

    @socketio_controller("/socket.io/")
    class ChatGateway:
        @on_socketio_event("connect")
        async def on_connect(self, conn: SocketIOConnection) -> None:
            await conn.emit("welcome", {"sid": conn.sid})

        @on_socketio_event("chat:message")
        async def on_message(
            self, conn: SocketIOConnection, payload: dict
        ) -> dict:
            # Returning a value sends an ACK back to the sender; the
            # ack id is propagated automatically.
            return {"echo": payload}

        @on_socketio_event("disconnect")
        async def on_disconnect(self, conn: SocketIOConnection) -> None:
            ...

    @module(controllers=[ChatGateway])
    class App:
        pass

    app = LaurenFactory.create(App)

JavaScript client::

    import { io } from "socket.io-client";
    const socket = io("ws://localhost:8000", { transports: ["websocket"] });
    socket.emit("chat:message", {text: "hi"}, (ack) => console.log(ack));

Namespaces
----------

Controllers that share a path form one endpoint and serve one namespace each,
over the same connection::

    @socketio_controller("/socket.io/")
    class ChatGateway: ...

    @use_guards(AdminOnly)
    @socketio_controller("/socket.io/", namespace="/admin")
    class AdminGateway: ...

Every namespace a client joins is a connection of its own for its controller:
its own ``sid``, ``auth`` payload (:data:`SocketIOAuth`), guards, interceptors,
DI scope and ``connect`` / ``disconnect`` events. A guard that refuses one
namespace answers it with ``CONNECT_ERROR`` and leaves the others alone.

What this module provides
-------------------------

* :func:`socketio_controller` -- decorator that mounts a class as a
  Socket.IO endpoint at the given path. Wraps :func:`@ws_controller
  <lauren.ws_controller>` so the existing WS runtime (DI, lifecycle,
  middleware) is reused.
* :func:`on_socketio_event` -- decorates an instance method with the
  Socket.IO event name it should handle. Two reserved names are
  recognised: ``"connect"`` (fires immediately after the SIO handshake
  finishes) and ``"disconnect"`` (fires when the transport closes).
* :class:`SocketIOConnection` -- a thin per-connection object passed
  to every event handler. Wraps the underlying lauren
  :class:`~lauren.WebSocket` and adds Socket.IO-aware emit helpers.

Out of scope
------------

* HTTP long-polling fallback. The JS client uses WebSocket-only mode
  (``transports: ["websocket"]``) for every modern deployment.
* Dynamic namespaces (a regular expression or a function that decides which
  names exist). Every namespace is declared by a controller.
"""

from __future__ import annotations

import asyncio
import contextvars
import inspect
import json as _jsonlib
import logging
import math
import re
import secrets
import sys
from collections import deque
from collections.abc import Awaitable, Mapping
from dataclasses import dataclass
from functools import cached_property
from typing import TYPE_CHECKING, Any, Callable, ClassVar, TypeVar

from . import _socketio as _proto
from ._metadata import StateKey
from ._socketio_handover import SharedRecoveryStore
from ._socketio_recovery import (
    Recovery,
    RecoveryStore,
    SocketIORecovery,
    fingerprint,
    restore_rooms,
    restore_state,
)
from ._wsproto import BinaryPacket, ControlFrame, Encode, ErrorObject, Frame, InboundFrame
from .decorators import USE_GUARDS, USE_INTERCEPTORS, USE_MIDDLEWARES
from .exceptions import (
    DecoratorUsageError,
    GuardConfigError,
    InterceptorConfigError,
    LaurenError,
    MiddlewareConfigError,
    StartupError,
)
from .websockets import (
    WS_HOOK_PROVIDER,
    WebSocket,
    WebSocketDisconnect,
    WebSocketError,
    WebSocketValidationError,
    on_connect,
    on_disconnect,
    on_message,
    ws_controller,
)


if TYPE_CHECKING:
    from ._socketio_args import EventArguments

F = TypeVar("F", bound=Callable[..., Any])


# ---------------------------------------------------------------------------
# Metadata constants -- follow the framework's ``__lauren_*`` convention
# ---------------------------------------------------------------------------


SOCKETIO_CONTROLLER_META = "__lauren_socketio_controller__"
SOCKETIO_EVENT_META = "__lauren_socketio_event__"

#: Reserved event names that map to lifecycle hooks rather than client
#: emits. ``"connect"`` runs after the handshake completes;
#: ``"disconnect"`` runs once when the transport closes (peer- or
#: server-initiated).
RESERVED_EVENT_NAMES = frozenset({"connect", "disconnect"})

#: The ``auth`` payload the client sent when it joined the namespace, as a ``dict``
#: (empty when it sent none). A guard reads it with
#: ``ctx.request.state[SocketIOAuth]``, an event handler with ``conn.auth``.
SocketIOAuth: StateKey[dict[str, Any]] = StateKey(
    "socketio.auth", description="The Socket.IO client's auth payload for this namespace."
)


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class SocketIOError(LaurenError):
    """Base class for Socket.IO-layer errors.

    Inherits from :class:`~lauren.LaurenError` so it composes with the
    framework's ``detail`` payload + structured-log conventions.
    """

    code = "socketio_error"


class SocketIOCallError(SocketIOError):
    """:meth:`SocketIOConnection.call` cannot get an acknowledgement any more.

    ``reason`` (also in ``detail``) is ``"disconnected"`` when the client left,
    ``"shutdown"`` when the app is shutting down, ``"too_many_calls"`` when the client
    already owes too many acknowledgements, or ``"too_many_events"`` when the client sent
    so many events meanwhile that the server stopped reading.
    """

    code = "socketio_call_failed"

    def __init__(self, reason: str, message: str, *, sid: str) -> None:
        super().__init__(message, detail={"reason": reason, "sid": sid})
        self.reason = reason


class SocketIOCallTimeout(SocketIOCallError, TimeoutError):
    """The client did not acknowledge a :meth:`SocketIOConnection.call` in time."""

    code = "socketio_call_timeout"


# ---------------------------------------------------------------------------
# Metadata classes
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SocketIOControllerMeta:
    """Class-level metadata attached by :func:`socketio_controller`.

    Carries the configuration values the runtime needs at handshake
    time. Lives on the class via the ``SOCKETIO_CONTROLLER_META``
    sentinel so subclasses don't accidentally inherit it (per the
    framework rule).
    """

    path: str
    ping_interval_ms: int
    ping_timeout_ms: int
    max_payload_bytes: int
    max_attachments: int = 10
    namespace: str = _proto.DEFAULT_NAMESPACE
    recovery: SocketIORecovery | None = None
    max_auth_bytes: int = 64 * 1024


@dataclass(frozen=True, slots=True)
class SocketIOEventMeta:
    """Method-level metadata attached by :func:`on_socketio_event`."""

    event_name: str
    summary: str | None = None


# ---------------------------------------------------------------------------
# SocketIOConnection -- the per-connection facade
# ---------------------------------------------------------------------------


class SocketIOConnection:
    """A live Socket.IO client connection.

    Instances are constructed by the adapter once the Socket.IO
    handshake succeeds and passed to every user event handler. The
    object is intentionally small: it wraps the underlying
    :class:`~lauren.WebSocket` and adds Socket.IO-aware send helpers
    (:meth:`emit`, :meth:`call`, :meth:`send_ack`, :meth:`disconnect`).

    On an endpoint with several namespaces a client has one of these per
    namespace it joined.

    Lifecycle
    ---------

    * The handshake (Engine.IO OPEN, Socket.IO CONNECT) is completed
      before the connection is exposed to user code.
    * The connection lives until either the peer disconnects, the
      server calls :meth:`disconnect`, or the underlying WebSocket is
      closed.
    * The user's ``on_socketio_event("disconnect")`` handler is
      guaranteed to run once on closure, even if a previous event
      handler raised.

    Concurrency
    -----------

    Outbound emits go through a per-connection ``asyncio.Lock`` to keep
    frames atomic on the wire. Without the lock, two concurrent
    ``conn.emit(...)`` calls could interleave their bytes and confuse
    the JS client.
    """

    __slots__ = (
        "_ws",
        "_sid",
        "_namespace",
        "_send_lock",
        "_closed",
        "_app_state",
        "_member",
        "_calls",
        "_inbox",
        "_over",
        "_greeted",
        "_handling",
    )

    def __init__(
        self,
        ws: WebSocket,
        *,
        sid: str,
        namespace: str = _proto.DEFAULT_NAMESPACE,
    ) -> None:
        self._ws = ws
        self._sid = sid
        self._namespace = namespace
        self._send_lock = asyncio.Lock()
        self._closed = False
        self._app_state = ws.app_state
        #: This namespace's place on a shared transport; ``None`` when the connection has only one.
        self._member: _NamespaceMember | None = None
        #: What the client has yet to acknowledge; made by the first :meth:`call`.
        self._calls: _Calls | None = None
        #: Reads ahead for the acknowledgements, where the frame loop alone would not.
        self._inbox: _Inbox | None = None
        #: The connection has ended for the gateway: no acknowledgement can arrive.
        self._over = False
        #: The client's own CONNECT arrived, on an endpoint that serves only ``/``.
        self._greeted = False
        #: What :data:`_HANDLER` is in the event handler that runs.
        self._handling: object | None = None

    # ---- Identity --------------------------------------------------------

    @property
    def sid(self) -> str:
        """Stable session identifier for this connection.

        Generated server-side at handshake time and round-tripped to
        the JS client in the ``CONNECT`` ack. Useful as a key for
        pub/sub registries, chat-room membership, etc.
        """
        return self._sid

    @property
    def namespace(self) -> str:
        """Socket.IO namespace this connection is joined to: its controller's ``namespace=``."""
        return self._namespace

    @property
    def auth(self) -> dict[str, Any]:
        """The ``auth`` payload the client joined this namespace with (empty when it sent none).

        An endpoint that serves only ``/`` accepts the client before its
        ``CONNECT`` packet, so there the ``"connect"`` handler sees an empty one.
        """
        auth: dict[str, Any] = self._ws.state.get(SocketIOAuth.name, None) or {}
        return auth

    @property
    def recovered(self) -> bool:
        """``True`` when the client is back after a lost connection, with its state and rooms restored.

        Always ``False`` without ``@socketio_controller(recovery=...)``. The ``"connect"``
        handler runs either way; it can skip what a client that was here before needs no more.
        """
        return self._member is not None and self._member.recovered

    @property
    def websocket(self) -> WebSocket:
        """The underlying lauren :class:`~lauren.WebSocket`.

        Exposed as an escape hatch for callers that need raw frame
        access (custom binary protocols, low-level inspection). With several
        namespaces on one connection, each has its own: its ``state``, rooms and
        ``emit`` belong to the namespace, and ``close()`` leaves only that namespace.
        """
        return self._ws

    @property
    def app_state(self) -> Any:
        """The application state object, identical to ``ws.app_state``.

        Convenience pass-through so handlers don't have to dereference
        through :attr:`websocket` for the common case of reading
        sealed app-level config.
        """
        return self._app_state

    @property
    def connected(self) -> bool:
        """``True`` while the client is in this namespace and the transport is open."""
        return (
            not self._closed and self._ws.connected and (self._member is None or self._member.transport_open)
        )

    # ---- Outbound emits --------------------------------------------------

    async def emit(self, event: str, *args: Any) -> None:
        """Emit a Socket.IO event to this client.

        ``args`` are sent as positional payload elements, mirroring the
        JS client's ``socket.emit(event, ...args)`` signature. Values
        plain JSON does not know (Pydantic models, dataclasses,
        datetimes, ...) are encoded by the app's JSON encoder. ``bytes``, ``bytearray`` and
        ``memoryview`` values, at any depth, are sent as binary
        attachments and reach a JS client as ``Buffer`` / ``ArrayBuffer``.

        With ``recovery=``, a client that lost its connection gets the event when it is back.
        """
        member = self._member
        if member is None or member.recovery is None or not member.recovery.away:
            self._ensure_open("emit")
        packet = _proto.SocketIOPacket(
            type=_proto.SIO_EVENT,
            namespace=self._namespace,
            data=[event, *args],
        )
        await self._send_packet(packet)

    async def call(self, event: str, *args: Any, timeout: float = 10.0) -> Any:
        """Emit an event and return what the client acknowledges it with.

        The counterpart of the JS client's ``socket.emitWithAck``. The client's handler
        gets a callback as its last argument, and what it passes to it comes back here:
        ``None`` for no argument, the value for one, a ``tuple`` for several. Binary
        values arrive as ``bytes``.

        It may be called from any handler of this connection, or from another task: the
        acknowledgement is read while the handler waits. The client's other events
        still wait for the handler, so the client must not need an answer to one of
        them before it acknowledges.

        Raises :class:`SocketIOCallTimeout` (also a ``TimeoutError``) after ``timeout``
        seconds, and :class:`SocketIOCallError` as soon as no acknowledgement can arrive.
        A late one is ignored.
        """
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 0 < timeout < math.inf:
            raise ValueError(f"call(timeout=...) must be a positive number of seconds, got {timeout!r}")
        reason = self._call_refusal()
        if reason is not None:
            raise self._call_error(reason, event)
        calls = self._calls
        if calls is None:
            calls = self._calls = _Calls()
        elif len(calls.waiting) >= _MAX_PENDING_CALLS:
            raise self._call_error("too_many_calls", event)
        ack_id, answer = calls.add()
        packet = _proto.SocketIOPacket(
            type=_proto.SIO_EVENT, namespace=self._namespace, ack_id=ack_id, data=[event, *args]
        )
        try:
            self._read_acks(calls)
            async with asyncio.timeout(timeout):
                await self._send_packet(packet)
                result = await answer
        except TimeoutError:
            raise SocketIOCallTimeout(
                "timeout", f"no acknowledgement of {event!r} within {timeout:g} s", sid=self._sid
            ) from None
        except WebSocketError as exc:
            raise self._call_error(self._call_refusal() or "disconnected", event) from exc
        finally:
            calls.waiting.pop(ack_id, None)
        if isinstance(result, str):
            raise self._call_error(result, event)
        return result[0] if len(result) == 1 else tuple(result) if result else None

    async def send_ack(self, ack_id: int, *args: Any) -> None:
        """Send an ACK packet for an event the client previously emitted.

        Most user code doesn't call this directly: returning a value
        from an event handler triggers an automatic ACK reply. Exposed
        for cases where the ack must be sent asynchronously (e.g.
        after kicking off a background task). The values may be the
        same as in :meth:`emit`.
        """
        self._ensure_open("send_ack")
        packet = _proto.SocketIOPacket(
            type=_proto.SIO_ACK,
            namespace=self._namespace,
            ack_id=ack_id,
            data=list(args),
        )
        await self._send_packet(packet)

    # ---- Termination -----------------------------------------------------

    async def disconnect(self) -> None:
        """Initiate a graceful Socket.IO + transport closure.

        On an endpoint with several namespaces the client leaves only this
        one, and the transport stays open for the others.

        Otherwise sends the Socket.IO ``DISCONNECT`` packet, then the Engine.IO
        ``CLOSE`` packet, then closes the underlying WebSocket. The
        sequence matches what the official Socket.IO server does so
        the JS client surfaces the disconnect cleanly.
        """
        if self._closed:
            return
        self._closed = True
        if self._member is not None:
            if self._member.recovery is not None:
                self._member.recovery.end()
            await self._ws.close(code=1000)  # the member says DISCONNECT
            return
        try:
            async with self._send_lock:
                disconnect_packet = _proto.SocketIOPacket(
                    type=_proto.SIO_DISCONNECT,
                    namespace=self._namespace,
                )
                await self._ws.send_text(_proto.encode_message(disconnect_packet))
                await self._ws.send_text(_proto.EIO_CLOSE)
        except WebSocketError:
            pass
        try:
            await self._ws.close(code=1000)
        except WebSocketError:
            pass

    # ---- Internal --------------------------------------------------------

    def _call_refusal(self) -> str | None:
        """Why no acknowledgement can arrive, or ``None``."""
        member = self._member
        transport = self._ws if member is None else member.session.ws
        if self._ws._ending is not None or transport._ending is not None:
            return "shutdown"
        gone = self._inbox is not None and self._inbox.client_left
        if self._over or gone or not self.connected or (member is not None and member.leaving):
            return "disconnected"
        return None

    def _call_error(self, reason: str, event: str) -> SocketIOCallError:
        return SocketIOCallError(reason, f"call({event!r}) failed: {_CALL_FAILURES[reason]}", sid=self._sid)

    def _read_acks(self, calls: _Calls) -> None:
        """Make sure that somebody reads the client's packets while a handler waits."""
        if self._member is not None:
            self._member.calls = calls
            self._member.session.wake()
            return
        ws = self._ws
        if self._inbox is None:
            self._inbox = _Inbox(self, calls)
            ws._on_ending = self._fail_calls
        if ws._busy or ws._read_scope is None:
            self._inbox.start()
        # Otherwise the frame loop is waiting for a frame itself, and no one may read next to it.
        # It starts the inbox with the next frame.
        self._inbox.wake()

    def _fail_calls(self) -> None:
        if self._calls is not None:
            self._calls.fail("shutdown" if self._ws._ending is not None else "disconnected")

    async def _end_calls(self) -> None:
        """The gateway's connection is over: fail what still waits and stop reading."""
        self._over = True
        self._fail_calls()
        if self._inbox is not None:
            await self._inbox.close()

    def _encode(self, data: Any) -> str:
        return self._ws._encode_json(data)

    async def _send_packet(self, packet: _proto.SocketIOPacket) -> None:
        text, attachments = _proto.encode_frames(packet, self._encode)
        recovery = self._member.recovery if self._member is not None else None
        if recovery is not None and recovery.is_event(text, attachments):
            await recovery.send(text, tuple(attachments))
            return
        async with self._send_lock:
            if attachments:
                await self._ws._send_packet(text, tuple(attachments))
            else:
                await self._ws.send_text(text)

    def _ensure_open(self, op: str) -> None:
        if (
            self._closed
            or not self._ws.connected
            or (self._member is not None and not self._member.transport_open)
        ):
            raise SocketIOError(
                f"cannot {op}() on a closed Socket.IO connection",
                detail={"sid": self._sid},
            )


#: Acknowledgements one client may owe; the next ``call`` fails at once.
_MAX_PENDING_CALLS = 100

#: Events that may wait for a busy gateway; beyond that the client is not read any further.
_MAX_QUEUED_EVENTS = 16

#: The same while a ``call`` is pending, whose acknowledgement may be behind them.
_MAX_QUEUED_DURING_CALL = 64

#: Memory that the waiting events of one connection may take before no more are read, whether a ``call``
#: is pending or not: twice the largest message uvicorn lets through. One event alone may be larger.
_MAX_QUEUED_BYTES = 32 * 1024 * 1024

#: How large the ``auth`` of a client may be, in bytes of JSON. Tokens that fit into an HTTP header take 8 to 16 KB.
_MAX_AUTH_BYTES = 64 * 1024

#: Stands for the event handler that runs, also in the tasks it starts: tells whose ``call`` it is.
_HANDLER: contextvars.ContextVar[object | None] = contextvars.ContextVar(
    "lauren_socketio_handler", default=None
)

_CALL_FAILURES = {
    "disconnected": "the client is not connected any more",
    "shutdown": "the app is shutting down",
    "too_many_calls": f"the client has {_MAX_PENDING_CALLS} calls to acknowledge already",
    "too_many_events": (
        f"{_MAX_QUEUED_DURING_CALL} other events of the client, or more than "
        f"{_MAX_QUEUED_BYTES >> 20} MB of them, wait for the running handler, so its "
        "acknowledgement cannot be read"
    ),
}


class _Calls:
    """The calls a client has yet to acknowledge, by ack id."""

    __slots__ = ("waiting", "_last_id")

    def __init__(self) -> None:
        #: Resolves to the arguments of the acknowledgement, or to the reason why none will come;
        #: and the handler that called.
        self.waiting: dict[int, tuple[asyncio.Future[list[Any] | str], object | None]] = {}
        self._last_id = 0

    def add(self) -> tuple[int, asyncio.Future[list[Any] | str]]:
        self._last_id += 1
        answer: asyncio.Future[list[Any] | str] = asyncio.get_running_loop().create_future()
        self.waiting[self._last_id] = answer, _HANDLER.get()
        return self._last_id, answer

    def block(self, conn: SocketIOConnection) -> bool:
        """Whether the handler that ``conn`` runs waits for one of these calls."""
        running = conn._handling
        if running is None and not conn._ws._busy:
            return False
        # A gateway without ``@on_socketio_event`` does not say which handler runs: any may be the one.
        return any(caller is running for _, caller in self.waiting.values())

    def settle(self, packet: _proto.SocketIOPacket) -> None:
        """Hand an ACK packet to its call; a late, repeated or unknown one has none."""
        if packet.ack_id in self.waiting and isinstance(packet.data, list):
            answer, _ = self.waiting.pop(packet.ack_id)
            if not answer.done():
                answer.set_result(packet.data)

    def fail_blocking(self, conn: SocketIOConnection) -> None:
        """Fail what :meth:`block` found; the calls of tasks and of handlers that are done can still be answered."""
        for ack_id, (answer, caller) in tuple(self.waiting.items()):
            if caller is conn._handling:
                del self.waiting[ack_id]
                if not answer.done():
                    answer.set_result("too_many_events")

    def fail(self, reason: str) -> None:
        waiting = tuple(self.waiting.values())
        self.waiting.clear()
        for answer, _ in waiting:
            if not answer.done():
                answer.set_result(reason)


def _size(part: str | bytes | None) -> int:
    """The memory ``part`` takes: one character outside ASCII makes all of a text wider."""
    return sys.getsizeof(part, 4 * len(part)) if isinstance(part, str) else len(part or b"")


def _message_size(message: dict[str, Any]) -> int:
    return _size(message.get("bytes")) + _size(message.get("text"))


class _Inbox:
    """Reads a connection that serves only ``/`` once a handler waits for its client.

    Its frame loop handles one frame at a time, so while a handler waits in ``call``
    nobody would read the acknowledgement. From the first such call on, a task reads the
    socket: it settles the calls itself and queues everything else for the loop, which
    gets it through ``ws._receive``. Connections that never ``call`` have none of this.
    """

    __slots__ = (
        "client_left",
        "_conn",
        "_ws",
        "_calls",
        "_read",
        "_queue",
        "_queued_bytes",
        "_task",
        "_loop",
        "_room",
        "_decoder",
        "_end",
    )

    #: An acknowledgement of ``/``: its packet type, the number of attachments and the ack id.
    _ACK = re.compile(r"4(?:3|(6)\d{1,4}-)(?:/,)?(\d{1,15})\[")

    def __init__(self, conn: SocketIOConnection, calls: _Calls) -> None:
        self.client_left = False
        self._conn = conn
        self._ws = ws = conn._ws
        self._calls = calls
        self._read = ws._receive
        self._queue: deque[dict[str, Any]] = deque()
        self._queued_bytes = 0
        self._task: asyncio.Task[None] | None = None
        #: The frame loop waits for a message.
        self._loop: asyncio.Future[None] | None = None
        #: The reading task waits for room in the queue.
        self._room: asyncio.Future[None] | None = None
        #: Holds a binary acknowledgement until its attachments arrived.
        self._decoder: _proto.PacketDecoder | None = None
        #: What the loop gets last: the client's ``disconnect``, a message it will refuse, or what reading raised.
        self._end: dict[str, Any] | Exception | None = None
        ws._receive = self.receive

    def start(self) -> None:
        """Start reading; only while the frame loop is not reading itself."""
        if self._task is None:
            # Not in the context of the handler that happens to call first: this outlives it.
            self._task = asyncio.create_task(self._run(), context=contextvars.Context())

    def wake(self) -> None:
        """Let the reading task look again whether it may read on."""
        if self._room is not None and not self._room.done():
            self._room.set_result(None)

    async def close(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    async def receive(self) -> dict[str, Any]:
        """The frame loop's ``receive``."""
        self.start()
        while not self._queue:
            if isinstance(self._end, Exception):
                raise self._end
            if self._end is not None:
                return self._end
            self._loop = asyncio.get_running_loop().create_future()
            try:
                await self._loop
            finally:
                self._loop = None
        self.wake()
        message = self._queue.popleft()
        self._queued_bytes -= _message_size(message)
        return message

    async def _run(self) -> None:
        limits = self._ws._limits
        try:
            while self._end is None:
                message = await self._read()
                if message.get("type") == "websocket.disconnect":
                    self._end = message
                elif limits is not None and limits.exceeded_by(message.get("bytes") or message.get("text")):
                    # The loop closes the connection for it, after the events before it. A handler that
                    # waits for an acknowledgement gets none any more, so it does not hold that up.
                    self._end = message
                elif await self._take(message):
                    if self._loop is None or self._ws._busy:
                        continue
                    # The loop waits: it shall know that the client is alive (idle timeout).
                    self._queue.append({"type": "lauren.activity"})
                else:
                    self._queue.append(message)
                    self._queued_bytes += _message_size(message)
                    if message.get("text") in ("1", "41", "41/,"):  # Engine.IO CLOSE, Socket.IO DISCONNECT
                        self._leave()
                self._deliver()
                await self._wait_for_room()
        except Exception as exc:
            self._end = exc
        self._leave()
        self._deliver()

    async def _wait_for_room(self) -> None:
        """Hold up the reader while the loop is far behind.

        With a ``call`` pending it may be further behind, because the acknowledgement could be the
        next message. If the handler that waits for it is what holds up the queue, the call fails.
        """
        while True:
            count = len(self._queue)
            heavy = count > 1 and self._queued_bytes > _MAX_QUEUED_BYTES
            most = _MAX_QUEUED_DURING_CALL if self._calls.waiting else _MAX_QUEUED_EVENTS
            if count < most and not heavy:
                return
            if self._calls.block(self._conn):
                self._calls.fail_blocking(self._conn)
            self._room = asyncio.get_running_loop().create_future()
            await self._room

    def _leave(self) -> None:
        self.client_left = True
        self._calls.fail("disconnected")

    def _deliver(self) -> None:
        if self._loop is not None and not self._loop.done():
            self._loop.set_result(None)

    async def _take(self, message: dict[str, Any]) -> bool:
        """Act on an acknowledgement that is waited for, and on a heartbeat the loop cannot read."""
        text, data = message.get("text"), message.get("bytes")
        try:
            if self._decoder is not None and (text is None or text.startswith(_proto.EIO_MESSAGE)):
                packet = (
                    self._decoder.add_binary(data or b"")
                    if text is None
                    else self._decoder.add_text(text[1:])
                )
            elif text is None:
                return False
            elif text == _proto.EIO_PONG and self._ws._busy and self._ws._heartbeat_ack is not None:
                self._ws._heartbeat_ack.set()
                return True
            else:
                match = self._ACK.match(text)
                if match is None or int(match[2]) not in self._calls.waiting:
                    return False
                if match[1]:
                    protocol: SocketIOProtocol = self._ws._protocol
                    self._decoder = _proto.PacketDecoder(
                        max_attachments=protocol.max_attachments, max_bytes=protocol.max_payload
                    )
                    packet = self._decoder.add_text(text[1:])
                else:
                    packet = _proto.decode_socketio(text[1:])
        except _proto.SocketIOBinaryError as exc:
            self._decoder = None
            await self._ws._hang_up(exc.close_code, str(exc))
            return True
        except _proto.SocketIOProtocolError:
            return False  # the loop answers it
        if packet is not None:
            self._decoder = None
            self._calls.settle(packet)
        return True


# ---------------------------------------------------------------------------
# The wire protocol — Engine.IO v4 / Socket.IO v5 on the WsProtocol seam
# ---------------------------------------------------------------------------


class SocketIOProtocol:
    """Engine.IO v4 / Socket.IO v5 framing as a :class:`~lauren.websockets.WsProtocol`.

    ``@ws_controller("/socket.io/", protocol=SocketIOProtocol())`` speaks the
    wire format an official Socket.IO client expects; :func:`socketio_controller`
    is the same gateway plus the ``@on_socketio_event`` mapping. The protocol

    * greets every accepted connection with the Engine.IO ``OPEN`` and Socket.IO
      ``CONNECT`` packets (``on_open``),
    * sends an Engine.IO ``PING`` every ``ping_interval`` seconds and closes the
      connection (1001) when no ``PONG`` follows within ``ping_timeout`` — the
      server-driven heartbeat Engine.IO v4 clients rely on,
    * answers a client ``PING`` with ``PONG`` and honours a client ``CLOSE``,
    * hands every Socket.IO ``MESSAGE`` to the gateway's ``@on_message("*")`` handler
      as an :class:`~lauren.websockets.InboundFrame` whose ``raw`` is the decoded
      Engine.IO packet.

    ``max_payload`` is advertised to the client in the handshake; enforce it on
    each frame with ``WsLimits(max_message_bytes=...)``. ``@socketio_controller``
    also closes a connection whose binary packet has more than ``max_attachments``
    attachments (1003) or more than ``max_payload`` bytes of them in total (1009).

    ``max_auth`` limits the ``auth`` payload of a client, in bytes of JSON: it is kept
    while the client is connected. A client that sends more is refused.

    Gateways on the same path with different ``namespace`` values share its
    connections. The endpoint then sends ``CONNECT`` only in answer to the client's,
    once per namespace, and the ``raw`` of a gateway's ``InboundFrame`` is the decoded
    Socket.IO packet, with its attachments in place.
    """

    name: ClassVar[str] = "socket.io.v5"
    subprotocols: ClassVar[tuple[str, ...]] = ()

    def __init__(
        self,
        *,
        ping_interval: float = 25.0,
        ping_timeout: float = 20.0,
        max_payload: int = 1_000_000,
        max_attachments: int = 10,
        namespace: str = _proto.DEFAULT_NAMESPACE,
        recovery: SocketIORecovery | None = None,
        max_auth: int = _MAX_AUTH_BYTES,
    ) -> None:
        if recovery is not None and not isinstance(recovery, SocketIORecovery):
            raise DecoratorUsageError(
                f"SocketIOProtocol(recovery=...) must be a SocketIORecovery, got {recovery!r}",
                detail={"decorator": "SocketIOProtocol", "field": "recovery"},
            )
        if not isinstance(namespace, str) or not namespace.startswith("/") or set(namespace) & {",", "?"}:
            raise DecoratorUsageError(
                f"SocketIOProtocol(namespace=...) must start with '/' and contain no ',' or '?', got {namespace!r}",
                detail={"decorator": "SocketIOProtocol", "field": "namespace"},
            )
        for field_name, value in (
            ("ping_interval", ping_interval),
            ("ping_timeout", ping_timeout),
            ("max_payload", max_payload),
            ("max_auth", max_auth),
        ):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
                raise DecoratorUsageError(
                    f"SocketIOProtocol({field_name}=...) must be a positive number, got {value!r}",
                    detail={"decorator": "SocketIOProtocol", "field": field_name},
                )
        if isinstance(max_attachments, bool) or not isinstance(max_attachments, int) or max_attachments < 1:
            raise DecoratorUsageError(
                f"SocketIOProtocol(max_attachments=...) must be a positive integer, got {max_attachments!r}",
                detail={"decorator": "SocketIOProtocol", "field": "max_attachments"},
            )
        self.ping_interval = float(ping_interval)
        self.ping_timeout = float(ping_timeout)
        self.max_payload = int(max_payload)
        self.max_attachments = max_attachments
        self.max_auth = int(max_auth)
        self.namespace = namespace
        self.recovery = recovery
        #: Gateways on one path with different keys share its connections.
        self.share_key = namespace
        self._prefix = "" if namespace == _proto.DEFAULT_NAMESPACE else f"{namespace},"
        #: The runtime sends :meth:`heartbeat` this often and waits this long for the ack.
        self.heartbeat_interval: float | None = self.ping_interval
        self.heartbeat_timeout: float | None = self.ping_timeout

    def __repr__(self) -> str:
        return (
            f"SocketIOProtocol(ping_interval={self.ping_interval}, "
            f"ping_timeout={self.ping_timeout}, max_payload={self.max_payload}, "
            f"max_attachments={self.max_attachments}"
            + (f", namespace={self.namespace!r}" if self._prefix else "")
            + (f", recovery={self.recovery!r})" if self.recovery is not None else ")")
        )

    def share(self, path: str, protocols: Mapping[str, SocketIOProtocol]) -> _NamespaceEndpoint | None:
        """Join the namespaces of ``path``; ``None`` when ``/`` is the only one.

        With recovery ``/`` alone is served like several: the server must see the client's
        ``CONNECT``, which names the session to restore, before it answers.
        """
        if list(protocols) == [_proto.DEFAULT_NAMESPACE] and self.recovery is None:
            return None
        return _NamespaceEndpoint(path, protocols)

    def refuses(self, packet: str) -> bool:
        """Whether the ``auth`` in this ``CONNECT`` packet is larger than ``max_auth``."""
        text = packet[packet.find("{") :] if "{" in packet else ""
        return len(text) > self.max_auth or (
            len(text) * 4 > self.max_auth and len(text.encode("utf-8", "surrogatepass")) > self.max_auth
        )

    async def on_open(self, ws: WebSocket) -> None:
        sid = secrets.token_urlsafe(16)
        await ws.send_text(self._open_frame(sid))
        await ws.send_text(
            _proto.encode_message(_proto.SocketIOPacket(type=_proto.SIO_CONNECT, data={"sid": sid}))
        )
        ws.state.set("__sio_conn__", SocketIOConnection(ws, sid=sid))
        ws.state.set(
            "__sio_decoder__",
            _proto.PacketDecoder(max_attachments=self.max_attachments, max_bytes=self.max_payload),
        )
        if ws._send_lock is None:  # a binary packet's frames must stay together on the wire
            ws._send_lock = asyncio.Lock()

    def _open_frame(self, sid: str) -> str:
        """The Engine.IO ``OPEN`` packet."""
        handshake = _proto.HandshakeConfig(
            sid=sid,
            ping_interval=round(self.ping_interval * 1000),
            ping_timeout=round(self.ping_timeout * 1000),
            max_payload=self.max_payload,
        )
        return _proto.encode_engineio(
            _proto.EngineIOPacket(type=_proto.EIO_OPEN, inner=handshake.to_open_payload())
        )

    def decode(self, message: str | bytes) -> InboundFrame | ControlFrame | None:
        if isinstance(message, bytes):
            return None
        try:
            eio = _proto.decode_engineio(message)
        except _proto.SocketIOProtocolError:
            # Malformed transport-level frames: drop.
            return None
        if eio.type == _proto.EIO_PING:
            return ControlFrame("heartbeat", reply=_proto.EIO_PONG)
        if eio.type == _proto.EIO_PONG:
            return ControlFrame("heartbeat_ack")
        if eio.type == _proto.EIO_CLOSE:
            return ControlFrame("close")
        if eio.type != _proto.EIO_MESSAGE:
            return None  # OPEN / NOOP / UPGRADE: ignored on the server side.
        return InboundFrame("*", message, None, False, eio)

    def encode_event(self, event: str, data: Any, *, encode: Encode) -> str:
        args = [event] if data is None else [event, data]
        return _proto.EIO_MESSAGE + str(_proto.SIO_EVENT) + self._prefix + encode(args)

    def encode_args_event(self, event: str, args_text: str, attachments: tuple[bytes, ...]) -> Frame:
        """An event whose arguments are encoded already, for ``BroadcastGroup.emit``."""
        rest = args_text[1:]
        body = f"[{_jsonlib.dumps(event)}{'' if rest == ']' else ','}{rest}"
        if not attachments:
            return f"{_proto.EIO_MESSAGE}{_proto.SIO_EVENT}{self._prefix}{body}"
        head = f"{_proto.EIO_MESSAGE}{_proto.SIO_BINARY_EVENT}{len(attachments)}-{self._prefix}"
        return BinaryPacket(head + body, attachments)

    def encode_unnamed(self, text: str, *, is_json: bool) -> str:
        """A ``BroadcastGroup.broadcast`` message: the argument of a ``"message"`` event.

        Any other frame than a packet would make official clients disconnect.
        """
        if not is_json:
            if _proto.is_event_frame(text):
                return text
            text = _jsonlib.dumps(text)
        return f'{_proto.EIO_MESSAGE}{_proto.SIO_EVENT}{self._prefix}["message",{text}]'

    def encode_reply(
        self,
        frame: InboundFrame,
        *,
        ok: bool,
        data: Any = None,
        error: ErrorObject | None = None,
        event: str | None = None,
        encode: Encode,
    ) -> str:
        body = data if ok else {"error": dict(error or {})}
        if isinstance(frame.ref, int):
            return _proto.EIO_MESSAGE + str(_proto.SIO_ACK) + self._prefix + str(frame.ref) + encode([body])
        return self.encode_event(event or frame.event, body, encode=encode)

    def encode_error(self, error: ErrorObject, *, encode: Encode) -> str:
        # An ``error`` event: a CONNECT_ERROR packet would make a connected client tear down.
        return self.encode_event("error", dict(error), encode=encode)

    def heartbeat(self) -> str:
        return _proto.EIO_PING


# ---------------------------------------------------------------------------
# Several namespaces on one connection
# ---------------------------------------------------------------------------

#: Where the scope of a namespace's virtual connection keeps its :class:`_NamespaceMember`.
_MEMBER_KEY = "lauren.socketio.member"

#: Seconds a client may keep the transport open without being in any namespace
#: (the reference server's ``connectTimeout``).
_CONNECT_TIMEOUT = 45.0


def _is_internal_state(key: str) -> bool:
    """Whether a name in ``ws.state`` belongs to one connection and is not restored."""
    return key == SocketIOAuth.name or key.startswith("__sio_")


class _NamespaceProtocol(SocketIOProtocol):
    """What one namespace's gateway speaks on its virtual connection.

    The transport's session has already read the packets, so frames are
    :class:`~lauren._socketio.SocketIOPacket` objects, and it owns the heartbeat.
    """

    def __init__(self, protocol: SocketIOProtocol) -> None:
        super().__init__(
            ping_interval=protocol.ping_interval,
            ping_timeout=protocol.ping_timeout,
            max_payload=protocol.max_payload,
            max_attachments=protocol.max_attachments,
            namespace=protocol.namespace,
            recovery=protocol.recovery,
            max_auth=protocol.max_auth,
        )
        self.store: RecoveryStore | None = None
        if self.recovery is not None and self.recovery.shared:
            self.store = SharedRecoveryStore(self.recovery, self._prefix, _is_internal_state)
        elif self.recovery is not None:
            self.store = RecoveryStore(self.recovery, self._prefix)
        self.heartbeat_interval = self.heartbeat_timeout = None

    def bind(self, ws: WebSocket) -> None:
        member: _NamespaceMember = ws._scope[_MEMBER_KEY]
        member.ws = ws
        ws._carrier = member.session.ws
        ws.state.set(SocketIOAuth.name, member.auth)

    async def on_open(self, ws: WebSocket) -> None:
        member: _NamespaceMember = ws._scope[_MEMBER_KEY]
        conn = SocketIOConnection(ws, sid=member.sid, namespace=self.namespace)
        conn._member = member
        member.conn = conn
        ws.state.set("__sio_conn__", conn)
        if member.recovery is not None:
            await member.restore(member.recovery, ws)

    def decode(self, message: Any) -> InboundFrame:
        return InboundFrame("*", message, None, False, message)


class _NamespaceEndpoint:
    """The namespaces of one path (a :class:`~lauren._wsproto.SharedEndpoint`)."""

    def __init__(self, path: str, protocols: Mapping[str, SocketIOProtocol]) -> None:
        first = next(iter(protocols.values()))
        for namespace, protocol in protocols.items():
            for option in ("ping_interval", "ping_timeout", "max_payload", "max_attachments"):
                if getattr(protocol, option) != getattr(first, option):
                    raise StartupError(
                        f"Socket.IO namespaces {first.namespace!r} and {namespace!r} share the connections of "
                        f"{path} but declare a different {option}; give both controllers the same value",
                        detail={"reason": "ws_shared_path_options", "path": path, "option": option},
                    )
        self.transport = first
        self.members = {namespace: _NamespaceProtocol(protocol) for namespace, protocol in protocols.items()}

        #: Set when there is something to forget at shutdown.
        self.forget: Callable[[], None] | None = None
        if any(member.store is not None for member in self.members.values()):
            self.forget = self._forget

    def _forget(self) -> None:
        for member in self.members.values():
            if member.store is not None:
                member.store.clear()

    def member(self, key: str) -> _NamespaceProtocol:
        return self.members[key]

    def connect(
        self, ws: WebSocket, serve: Callable[..., Awaitable[None]], stop: asyncio.Event
    ) -> _NamespaceSession:
        return _NamespaceSession(self, ws, serve, stop)


class _NamespaceSession:
    """One client's transport and the namespaces it is in (a :class:`~lauren._wsproto.SharedSession`)."""

    def __init__(
        self,
        endpoint: _NamespaceEndpoint,
        ws: WebSocket,
        serve: Callable[..., Awaitable[None]],
        stop: asyncio.Event,
    ) -> None:
        protocol = endpoint.transport
        self.ws = ws
        ws._on_ending = self._on_ending
        self.serve = serve
        self.heartbeat_interval = protocol.heartbeat_interval
        self.heartbeat_timeout = protocol.heartbeat_timeout
        self.closing = (1000, "")
        self.members: dict[str, _NamespaceMember] = {}
        self._namespaces = endpoint.members
        self._protocol = protocol
        self._stop = stop
        self._decoder = _proto.PacketDecoder(
            max_attachments=protocol.max_attachments, max_bytes=protocol.max_payload
        )
        #: The frames of a binary packet that still waits for attachments.
        self._received: tuple[str | bytes, ...] = ()
        #: The memory that the waiting events of all namespaces take.
        self.queued_bytes = 0
        self._closed = False
        #: The reader waits until a namespace has room for another event.
        self._room: asyncio.Future[None] | None = None
        self._timer: asyncio.TimerHandle | None = None
        #: Every member starts from the transport's context, also when it replaces an earlier one.
        self._context = contextvars.copy_context()

    # -- The transport's side --

    async def on_open(self, ws: WebSocket) -> None:
        ws._send_lock = asyncio.Lock()  # every namespace writes to this socket
        await ws.send_text(self._protocol._open_frame(secrets.token_urlsafe(16)))
        self._expect_namespace()

    def decode(self, message: str | bytes) -> InboundFrame | ControlFrame | None:
        return self._protocol.decode(message)

    def heartbeat(self) -> str:
        return _proto.EIO_PING

    def encode_error(self, error: ErrorObject, *, encode: Encode) -> str:
        # The client only looks at packets of a namespace it is in.
        joined = next((name for name, member in self.members.items() if member.joined), None)
        return self._namespaces.get(joined or "", self._protocol).encode_error(error, encode=encode)

    async def feed(self, raw: Any) -> None:
        """Act on one Socket.IO packet, or pass it to the namespace it names."""
        frames = (*self._received, raw.inner if isinstance(raw, _proto.EngineIOPacket) else raw)
        self._received = ()
        try:
            if isinstance(raw, _proto.EngineIOPacket):
                packet = self._decoder.add_text(raw.inner)
            else:
                packet = self._decoder.add_binary(raw)
        except _proto.SocketIOBinaryError as exc:
            await self.ws._hang_up(exc.close_code, str(exc))
            return
        except _proto.SocketIOProtocolError as exc:
            # Not a CONNECT_ERROR: that would end a namespace the client is in.
            error = SocketIOError(str(exc)).to_payload()["error"]
            await self.ws.send_text(self.encode_error(error, encode=self.ws._encode_json))
            return
        if packet is None:  # a binary packet that still waits for attachments
            self._received = frames
            return
        namespace = packet.namespace
        member = self.members.get(namespace)
        if packet.type == _proto.SIO_EVENT:
            # Before the namespace has accepted the client, events have no receiver.
            if member is not None and member.joined:
                if member.ready:
                    member.put(packet)
                    return
                # It has to wait, and takes many times the memory once it is decoded.
                del packet
                if member.behind >= _MAX_QUEUED_EVENTS or self.queued_bytes > _MAX_QUEUED_BYTES:
                    await self.wait_for_room(member)
                member.put(frames)
        elif packet.type == _proto.SIO_CONNECT:
            auth = packet.data if isinstance(packet.data, dict) else {}
            if namespace not in self._namespaces:
                await self.ws.send_text(_connect_error(namespace, "Invalid namespace"))
            elif (member is None or member.leaving) and self._namespaces[namespace].refuses(str(frames[0])):
                await self.ws.send_text(_connect_error(namespace, _AUTH_TOO_LARGE, {"code": 1009}))
            elif member is None:
                self._join(namespace, auth)
            elif member.leaving:
                member.rejoin = auth  # once the old connection has ended
            elif member.joined:
                await member.acknowledge()
        elif packet.type == _proto.SIO_DISCONNECT and member is not None:
            member.rejoin = None
            if member.recovery is not None:
                member.recovery.end()  # it left on purpose
            member.leave(1000)
        elif packet.type == _proto.SIO_ACK and member is not None and member.calls is not None:
            # Not through the queue: the handler that waits for it holds up the queue.
            member.calls.settle(packet)

    def decode_event(self, frames: tuple[Any, ...]) -> _proto.SocketIOPacket | None:
        """The event in ``frames``, which :meth:`feed` has decoded once already."""
        decoder = _proto.PacketDecoder(max_attachments=len(frames), max_bytes=sys.maxsize)
        packet = decoder.add_text(frames[0])
        for attachment in frames[1:]:
            packet = decoder.add_binary(attachment)
        return packet

    async def finish(self, code: int, reason: str) -> None:
        self._closed = True
        joined = [member for member in self.members.values() if member.joined]
        for member in self.members.values():
            member.ending = (code, reason)
            member.leave(code)
        # One that is not joined yet has nothing to finish: it is turned away in silence, and
        # the client tries again after the transport closed.
        for member in joined:
            await member.finished.wait()

    async def close(self, code: int, *, cancel: bool) -> None:
        self._closed = True
        self._decoder.reset()
        if self._timer is not None:
            self._timer.cancel()
        tasks = []
        for member in self.members.values():
            if member.recovery is not None and member.recovery.away and not cancel and not member.parked:
                member.park(member.recovery)
            member.leave(code)
            if cancel:
                if member.ws is not None and member.ending is not None:
                    member.ws._end(*member.ending)  # it reports the policy's code, not its own
                member.task.cancel()
            tasks.append(member.task)
        ending = asyncio.gather(*tasks, return_exceptions=True)
        while self.ws._lost and not ending.done():
            # A handler may still wait for the client to take something.
            await asyncio.wait({ending}, timeout=1.0)
            if not ending.done():
                for member in tuple(self.members.values()):
                    if member.ws is not None:
                        member.ws._release_handler()
        await ending

    # -- The namespaces' side --

    def abort(self) -> None:
        """End the transport: its client does not read what a namespace has to send."""
        self._stop.set()

    def _on_ending(self) -> None:
        """The transport is about to close: no acknowledgement is read any more."""
        for member in self.members.values():
            if member.calls is not None:
                member.calls.fail("shutdown" if self.ws._ending is not None else "disconnected")
        self.wake()

    def wake(self) -> None:
        """Let the reader look again whether it may read on."""
        if self._room is not None and not self._room.done():
            self._room.set_result(None)

    async def wait_for_room(self, member: _NamespaceMember) -> None:
        """Hold up the reader while ``member`` or the whole connection is far behind.

        With a ``call`` pending it may be further behind, because the acknowledgement could be the
        next packet, for any namespace. If handlers that wait for one are all that holds up the
        queue, their calls fail.
        """
        # Not when the connection ends either: the runtime has to come back from here to end it.
        while not member.leaving and self.ws._ending is None and self.ws.close_code is None:
            pending = [m.calls for m in self.members.values() if m.calls is not None and m.calls.waiting]
            most = _MAX_QUEUED_DURING_CALL if pending else _MAX_QUEUED_EVENTS
            if member.behind >= most:
                holding = [member]
            elif self.queued_bytes > _MAX_QUEUED_BYTES:
                holding = [m for m in self.members.values() if m.behind]
            else:
                return
            blocking = [
                [(calls, m.conn) for calls in pending if m.conn is not None and calls.block(m.conn)]
                for m in holding
            ]
            if all(blocking):
                for calls, conn in (pair for found in blocking for pair in found):
                    calls.fail_blocking(conn)
            self._room = asyncio.get_running_loop().create_future()
            await self._room

    def joined(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _join(self, namespace: str, auth: dict[str, Any]) -> None:
        member = self.members[namespace] = _NamespaceMember(self, namespace, auth)
        member.task = asyncio.create_task(self._run(member), context=self._context.copy())

    async def _run(self, member: _NamespaceMember) -> None:
        """One stay of the client in one namespace, from its CONNECT to the end of its DI scope."""
        try:
            scope = {**self.ws._scope, _MEMBER_KEY: member}
            await self.serve(member.namespace, scope, member.receive, member.send)
        except Exception:
            logging.getLogger("lauren").exception("Socket.IO namespace %s failed", member.namespace)
            await member.send({"type": "websocket.close", "code": 1011})
        finally:
            member.leave(1000)
            member.drop()  # wakes a reader that waits for room in the queue
            member.finished.set()
            if member.recovery is not None and not member.parked:
                if member._stays(member.recovery):
                    member.park(member.recovery)
                else:
                    member.recovery.end()
            del self.members[member.namespace]
            if not self._closed:
                if member.rejoin is not None:
                    self._join(member.namespace, member.rejoin)
                self._expect_namespace()

    def _expect_namespace(self) -> None:
        """Give a client that is in no namespace ``_CONNECT_TIMEOUT`` seconds to join one."""
        if self._timer is None and not any(member.joined for member in self.members.values()):
            self._timer = asyncio.get_running_loop().call_later(_CONNECT_TIMEOUT, self._give_up)

    def _give_up(self) -> None:
        self.closing = (1008, "no_namespace")
        self._stop.set()


class _NamespaceMember:
    """A client in one namespace: the ``receive`` / ``send`` of that gateway's virtual WebSocket."""

    __slots__ = (
        "session",
        "namespace",
        "auth",
        "ws",
        "sid",
        "task",
        "joined",
        "leaving",
        "left",
        "refused",
        "rejoin",
        "ending",
        "finished",
        "calls",
        "recovery",
        "recovered",
        "parked",
        "behind",
        "ready",
        "conn",
        "_claim",
        "_code",
        "_queue",
    )

    task: asyncio.Task[None]

    def __init__(self, session: _NamespaceSession, namespace: str, auth: dict[str, Any]) -> None:
        self.session = session
        self.namespace = namespace
        #: What the client missed and how to restore it, when the namespace has ``recovery=``.
        self.recovery: Recovery | None = None
        self.recovered = False
        #: The client may come back: the state outlives this connection.
        self.parked = False
        #: The private session id and the offset the client sent. Handlers do not see them.
        self._claim: tuple[Any, Any] | None = None
        if session._namespaces[namespace].store is not None:
            self._claim = (auth.get("pid"), auth.get("offset"))
            auth = {key: value for key, value in auth.items() if key not in ("pid", "offset")}
        self.auth = auth
        #: The gateway's virtual WebSocket, once the runtime has made it.
        self.ws: WebSocket | None = None
        self.sid = secrets.token_urlsafe(16)
        #: The gateway accepted the client.
        self.joined = False
        #: No more input: the client or the transport went away, or the gateway closed.
        self.leaving = False
        #: The gateway knows it.
        self.left = False
        #: A CONNECT_ERROR was sent, which needs no DISCONNECT after it.
        self.refused = False
        #: The ``auth`` of a CONNECT that arrived while this connection was ending.
        self.rejoin: dict[str, Any] | None = None
        #: Close code and reason when the app shuts down.
        self.ending: tuple[int, str] | None = None
        #: The gateway has handled everything it was given.
        self.finished = asyncio.Event()
        #: What the client has yet to acknowledge, once the gateway used ``call``.
        self.calls: _Calls | None = None
        #: Events that wait in the queue.
        self.behind = 0
        #: The gateway waits for an event.
        self.ready = False
        self.conn: SocketIOConnection | None = None
        self._code = 1000
        #: Packets, or the frames of one, which are decoded when their turn comes.
        self._queue: asyncio.Queue[_proto.SocketIOPacket | tuple[str | bytes, ...] | None] = asyncio.Queue()

    @property
    def transport_open(self) -> bool:
        return self.session.ws.connected

    def put(self, event: _proto.SocketIOPacket | tuple[str | bytes, ...]) -> None:
        """Queue one event, decoded for a gateway that is ``ready``, else as its frames."""
        if self.leaving:
            return
        self.ready = False
        self.behind += 1
        if isinstance(event, tuple):
            self.session.queued_bytes += sum(map(_size, event))
        self._queue.put_nowait(event)

    def drop(self) -> None:
        """Forget what the gateway did not take: it no longer counts for the other namespaces."""
        while not self._queue.empty():
            event = self._queue.get_nowait()
            if isinstance(event, tuple):
                self.session.queued_bytes -= sum(map(_size, event))
        self.behind = 0
        self.session.wake()

    def leave(self, code: int) -> None:
        """End the input, after what is already queued."""
        if self.leaving:
            return
        self.leaving = True
        self._code = code
        self._queue.put_nowait(None)
        self.session.wake()
        if self.calls is not None:
            self.calls.fail("shutdown" if self.ending is not None else "disconnected")

    async def _recover(self, store: RecoveryStore, pid: Any, offset: Any) -> None:
        """Take up the client's previous session, or start one that can be recovered."""
        transport = self.session.ws
        identity = fingerprint(self.auth, transport.headers)
        claimed = await store.claim(pid, offset, identity, self.ws)
        if claimed is None:
            self.recovery = Recovery(store, self.sid, identity, transport)
            if store.handover is not None:
                store.handover.add(store, self.recovery)
            self.recovery.attach(transport, self)
            self._claim = None
            return
        self.recovery, position = claimed
        self._claim = (None, position)
        self.sid = self.recovery.sid
        self.recovered = True
        self.recovery.attach(transport, self)

    async def restore(self, recovery: Recovery, ws: WebSocket) -> None:
        """After the CONNECT answer and before the ``connect`` handler."""
        ws._recovery = recovery
        restore_state(recovery, ws, _is_internal_state)
        if self._claim is not None:
            await restore_rooms(recovery, ws)
            await recovery.replay(self._claim[1])

    def _stays(self, recovery: Recovery) -> bool:
        """Whether the client may come back, here or, when the app shuts down, to another worker."""
        if self.ending is not None and recovery._store.options.store is not None and not recovery.ended:
            self.session.ws._lost = True
        return recovery.away

    def park(self, recovery: Recovery) -> None:
        store = self.session._namespaces[self.namespace].store
        assert store is not None
        self.parked = True
        store.park(recovery)

    async def acknowledge(self) -> None:
        data = {"sid": self.sid}
        if self.recovery is not None:
            data["pid"] = self.recovery.pid
        ack = _proto.SocketIOPacket(type=_proto.SIO_CONNECT, namespace=self.namespace, data=data)
        await self.session.ws.send_text(_proto.encode_message(ack))

    async def receive(self) -> dict[str, Any]:
        self.ready = not self.behind
        packet = await self._queue.get()
        self.ready = False
        ws = self.ws
        if packet is None and self.ending is not None and ws is not None and not (self.left or ws._busy):
            # The runtime ends the gateway as it ends any connection at shutdown: frames that
            # are still running finish, then it closes, with the policy's code and reason.
            ws._end(*self.ending)
            await asyncio.Event().wait()  # cancelled by ``_end``
        if packet is None or self.left:
            if packet is not None:
                self._queue.put_nowait(packet)  # ``drop`` accounts for it
            self.left = True
            self.finished.set()
            return {"type": "websocket.disconnect", "code": self._code}
        self.behind -= 1
        if isinstance(packet, tuple):
            self.session.queued_bytes -= sum(map(_size, packet))
            packet = self.session.decode_event(packet)
        self.session.wake()
        return {"type": "websocket.receive", "text": packet}

    async def send(self, message: dict[str, Any]) -> None:
        if message["type"] == "websocket.close":
            await self._close(message)
            return
        recovery = self.recovery
        if recovery is not None and not recovery.ended and recovery.is_event(message.get("text")):
            await recovery.send(message["text"])
            return
        if self.left or not self.transport_open:
            raise WebSocketDisconnect("the client has left the namespace", close_code=self._code)
        if message["type"] == "websocket.accept":
            if self.leaving:
                self.left = True
                raise WebSocketDisconnect("the client left before it was accepted", close_code=self._code)
            store = self.session._namespaces[self.namespace].store
            if store is not None and self._claim is not None:
                await self._recover(store, *self._claim)
                if self.leaving:  # gone again, which takes nothing from a restored session
                    if self.recovered and self.recovery is not None and self._stays(self.recovery):
                        self.park(self.recovery)
                    self.left = True
                    raise WebSocketDisconnect("the client left again", close_code=self._code)
            self.joined = True
            self.session.joined()
            await self.acknowledge()
            return
        self.refused = self.refused or message.get("text", "").startswith(_CONNECT_ERROR_HEAD)
        await self.session.ws._send_message(message)

    async def _close(self, message: dict[str, Any]) -> None:
        """The gateway ends the connection: tell the client, on a transport that stays open."""
        if self.left:
            return
        client_left = self.leaving and self.ending is None
        # At shutdown the client is told by the transport's close: after a DISCONNECT packet
        # official clients do not reconnect.
        shutdown = self.ws is not None and self.ws._ending is not None
        if self.recovery is not None and not self.recovery.away:
            if shutdown and self.joined and self._stays(self.recovery):
                self.park(self.recovery)
            else:
                self.recovery.end()  # the server ends it
        self.left = True
        self.leave(message["code"])
        self.finished.set()
        if self.refused or client_left or shutdown or not self.transport_open:
            return
        if self.joined:
            packet = _proto.SocketIOPacket(type=_proto.SIO_DISCONNECT, namespace=self.namespace)
            text = _proto.encode_message(packet)
        else:
            code = message["code"]
            reason = message.get("reason") or ("internal error" if code == 1011 else "connection refused")
            text = _connect_error(self.namespace, reason, {"code": code})
        try:
            await self.session.ws.send_text(text)
        except asyncio.CancelledError:
            self.session.abort()
            raise
        except Exception:
            # The transport is gone; its own loop ends every namespace.
            logging.getLogger("lauren").debug("Socket.IO transport already gone", exc_info=True)


_AUTH_TOO_LARGE = "auth is too large"

#: How the frame of a CONNECT_ERROR packet starts.
_CONNECT_ERROR_HEAD = _proto.EIO_MESSAGE + str(_proto.SIO_CONNECT_ERROR)


def _connect_error(namespace: str, message: str, data: dict[str, Any] | None = None) -> str:
    """The CONNECT_ERROR frame; a JS client reads ``err.message`` and ``err.data``."""
    body: dict[str, Any] = {"message": message}
    if data is not None:
        body["data"] = data
    return _proto.encode_message(
        _proto.SocketIOPacket(type=_proto.SIO_CONNECT_ERROR, namespace=namespace, data=body)
    )


# ---------------------------------------------------------------------------
# Decorators
# ---------------------------------------------------------------------------


def on_socketio_event(
    event: str,
    *,
    summary: str | None = None,
) -> Callable[[F], F]:
    """Mark a method as the handler for a Socket.IO ``event``.

    Two reserved names route to lifecycle hooks instead of client
    emits:

    * ``"connect"`` -- invoked once after the Socket.IO handshake
      completes successfully. Useful for sending a welcome message,
      joining the connection to broadcast groups, or rejecting the
      connection by raising an exception.
    * ``"disconnect"`` -- invoked once when the transport closes
      (peer- or server-initiated). Use this to clean up subscriptions
      or persistent state.

    Every other event name is dispatched on inbound EVENT packets.
    The handler signature determines what's injected:

    * ``self`` -- the controller instance (DI-built).
    * ``conn: SocketIOConnection`` -- the per-connection facade.
    * **Positional payload args** -- the JSON args the client sent,
      in order, with binary values as ``bytes``. ``async def chat(self, conn, payload)`` matches a
      ``socket.emit("chat", {...})`` call from JS. A parameter annotated ``Json[ChatIn]`` is
      validated first, as in a plain gateway: a refused event does not reach the handler. Any
      other annotation is documentation only.
    * **Return value** -- if the client supplied an ack callback, the
      handler's return value is forwarded as the ack args. Returning
      a tuple sends multiple ack args; returning a single value sends
      one; returning ``None`` sends a single ``null`` arg.

    The decorator follows the framework convention: it attaches
    metadata to the function via ``setattr`` and returns the original
    object unchanged. Subclasses that override the handler without
    re-applying the decorator do NOT inherit the marker.
    """
    if not isinstance(event, str):
        # ``@on_socketio_event`` (without parens) silently misroutes
        # the decoration target into ``event``; reject explicitly.
        raise DecoratorUsageError(
            '@on_socketio_event must be called with an event name (e.g. @on_socketio_event("chat:message"))'
        )

    def decorator(fn: F) -> F:
        if not (inspect.isfunction(fn) or inspect.iscoroutinefunction(fn)):
            raise DecoratorUsageError(f"@on_socketio_event must decorate a method, not a {type(fn).__name__}")
        meta = SocketIOEventMeta(event_name=event, summary=summary)
        setattr(fn, SOCKETIO_EVENT_META, meta)
        return fn

    return decorator


@dataclass(frozen=True, slots=True)
class _EventHandler:
    """A user ``@on_socketio_event`` method with its payload arity, computed once at decoration."""

    fn: Callable[..., Any]
    #: Positional payload arguments after ``conn`` (``None``: the function takes no parameters).
    payload_args: int | None


def _event_handler(fn: Callable[..., Any]) -> _EventHandler:
    """Read ``fn``'s signature once: ``(self, conn, *payload)`` binds without reflection per event."""
    parameters = list(inspect.signature(fn).parameters.values())
    if not parameters:
        return _EventHandler(fn, None)
    # Past ``self``, the first parameter is ``conn``; the rest take the payload args.
    return _EventHandler(fn, max(sum(1 for p in parameters if p.name != "self") - 1, 0))


class _SocketIODispatch:
    """The event table of one ``@socketio_controller`` class, stored as ``WS_HOOK_PROVIDER`` metadata.

    The framework reads :attr:`hooks` when it compiles the gateway at startup, so
    the dispatch functions belong to the framework and never to the user's class.
    """

    def __init__(self, events: dict[str, _EventHandler]) -> None:
        self.events = events

    @cached_property
    def hooks(self) -> dict[str, Callable[..., Any]]:
        """The WebSocket hooks that dispatch to :attr:`events`, built once on first use."""
        return _dispatch_hooks(self.events)

    def compile_arguments(
        self, cls: type, *, route: str, validation: Any
    ) -> dict[str, EventArguments] | None:
        """The events with ``Json[...]`` parameters (``None``: there are none). Belongs to one app."""
        from ._socketio_args import EventArguments, compile_event_arguments  # noqa: PLC0415 - import cycle

        # Not the policy's "warn" / "legacy": they keep what older apps accept, and depend on whether
        # Pydantic is installed.
        validation = validation.enforcing()
        found: dict[str, EventArguments] = {}
        for event, handler in self.events.items():
            arguments = compile_event_arguments(
                handler.fn,
                event=event,
                owner=cls.__name__,
                route=f"{route} #{event}",
                runtime=validation,
                reserved=event in RESERVED_EVENT_NAMES,
            )
            if arguments is not None:
                summary = getattr(handler.fn, SOCKETIO_EVENT_META).summary
                found[event] = EventArguments(event, arguments, validation, summary)
        return found or None


def _refusal(exc: Exception) -> dict[str, Any]:
    """The acknowledgement of an event whose arguments were refused, or whose validator broke."""
    if not isinstance(exc, WebSocketValidationError):
        return {"error": "internal error"}
    error = exc.to_payload()["error"]
    return {"error": error["message"], "code": error["code"], "detail": error["detail"]}


def _client_left(exc: Exception, conn: SocketIOConnection) -> bool:
    """Whether a handler ended only because its own client left during a ``call``: nobody to tell."""
    return (
        isinstance(exc, SocketIOCallError)
        and exc.reason == "disconnected"
        and (exc.detail or {}).get("sid") == conn.sid
    )


def _dispatch_hooks(events: dict[str, _EventHandler]) -> dict[str, Callable[..., Any]]:
    """Build the connect / message / disconnect hooks that call the handlers in ``events``."""
    connect_hook = events.get("connect")
    disconnect_hook = events.get("disconnect")
    event_hooks = {name: handler for name, handler in events.items() if name not in RESERVED_EVENT_NAMES}

    # @on_connect: accepting runs ``SocketIOProtocol.on_open`` (Engine.IO
    # OPEN + Socket.IO CONNECT, and the SocketIOConnection on ws.state);
    # then the user's "connect" handler runs.
    async def _sio_on_connect(self: Any, ws: WebSocket) -> None:
        await ws.accept()
        conn = ws.state.get("__sio_conn__")
        if connect_hook is not None:
            try:
                await _invoke_user_event_hook(self, connect_hook, conn, ())
            except BaseException as exc:
                await conn._end_calls()  # ``@on_disconnect`` does not run after this
                if not isinstance(exc, Exception):
                    raise
                if _client_left(exc, conn):
                    raise WebSocketDisconnect("the client left", close_code=1001) from exc
                # Reject the connection cleanly with a
                # CONNECT_ERROR so the JS client's
                # ``connect_error`` listener fires.
                try:
                    await ws.send_text(_connect_error(conn.namespace, str(exc)))
                finally:
                    await ws._hang_up(4000, str(exc)[:120])
                raise

    # @on_message wildcard: the protocol delivers every Engine.IO MESSAGE
    # packet here as an InboundFrame (its PING / PONG / CLOSE packets are
    # control frames the runtime handles itself), and every binary frame, which
    # is an attachment of the binary packet before it.
    @on_message("*")
    async def _sio_on_message(self: Any, ws: WebSocket, frame: InboundFrame) -> None:
        decoder: _proto.PacketDecoder = ws.state.get("__sio_decoder__")
        try:
            if isinstance(frame.raw, _proto.EngineIOPacket):
                pkt = decoder.add_text(frame.raw.inner)
            elif isinstance(frame.raw, _proto.SocketIOPacket):
                pkt = frame.raw  # a namespace on a shared connection: its session read the packet
            else:
                pkt = decoder.add_binary(frame.raw)
        except _proto.SocketIOBinaryError as exc:
            await ws._hang_up(exc.close_code, str(exc))
            return
        except _proto.SocketIOProtocolError as exc:
            # Malformed Socket.IO payload: reply with a non-fatal
            # CONNECT_ERROR so the client surfaces the error
            # without dropping the connection.
            await ws.send_text(_connect_error(_proto.DEFAULT_NAMESPACE, str(exc)))
            return

        if pkt is None:  # a binary packet that still waits for attachments
            return
        if pkt is not frame.raw and pkt.namespace != _proto.DEFAULT_NAMESPACE:
            # This endpoint serves only ``/``; the packet belongs to no controller.
            if pkt.type == _proto.SIO_CONNECT:
                await ws.send_text(_connect_error(pkt.namespace, "Invalid namespace"))
            return
        if pkt.type == _proto.SIO_DISCONNECT:
            await ws._hang_up(1000)
            return
        if pkt.type == _proto.SIO_CONNECT:
            # Official clients send it once, with their ``auth`` payload. It was
            # answered when the socket opened, and the JS client fires ``connect``
            # for every answer. Some clients re-send CONNECT after a transport
            # upgrade; tolerate it by re-emitting the ack.
            protocol: Any = ws._protocol
            if isinstance(frame.raw, _proto.EngineIOPacket) and protocol.refuses(frame.raw.inner):
                await ws.send_text(_connect_error(pkt.namespace, _AUTH_TOO_LARGE, {"code": 1009}))
                await ws._hang_up(1009, "auth_too_large")
                return
            if isinstance(pkt.data, dict):
                ws.state.set(SocketIOAuth.name, pkt.data)
            conn = ws.state.get("__sio_conn__")
            if conn is not None and not conn._greeted:
                conn._greeted = True
            elif conn is not None:
                ack_packet = _proto.SocketIOPacket(
                    type=_proto.SIO_CONNECT,
                    data={"sid": conn.sid},
                )
                await ws.send_text(_proto.encode_message(ack_packet))
            return
        if pkt.type == _proto.SIO_EVENT:
            conn = ws.state.get("__sio_conn__")
            if conn is None:
                return
            if not isinstance(pkt.data, list) or not pkt.data:
                return
            event_name = pkt.data[0]
            if not isinstance(event_name, str):
                return
            if conn._inbox is not None:
                conn._inbox.start()  # a call may be waiting, or this handler may make one
            args = tuple(pkt.data[1:])
            handler = event_hooks.get(event_name)
            if handler is None:
                # Unknown event: log + drop. Sending an error
                # frame would surprise the JS client which treats
                # unknown events as no-ops by design.
                return
            marked = ws._event_arguments
            if marked is not None and event_name in marked:
                try:
                    args = marked[event_name].validate(args)
                except Exception as exc:
                    if pkt.ack_id is not None:
                        await conn.send_ack(pkt.ack_id, _refusal(exc))
                    raise
            try:
                result = await _invoke_user_event_hook(self, handler, conn, args)
            except Exception as exc:
                if _client_left(exc, conn):
                    return
                if pkt.ack_id is not None:
                    await conn.send_ack(pkt.ack_id, {"error": str(exc)})
                raise
            # Auto-ack with the handler's return value when the
            # client supplied an ack callback.
            if pkt.ack_id is not None:
                if isinstance(result, tuple):
                    await conn.send_ack(pkt.ack_id, *result)
                else:
                    await conn.send_ack(pkt.ack_id, result)
            return
        if pkt.type == _proto.SIO_ACK:
            conn = ws.state.get("__sio_conn__")
            if conn is not None and conn._calls is not None:
                conn._calls.settle(pkt)

    # @on_disconnect: invoke the user's handler if any.
    async def _sio_on_disconnect(self: Any, ws: WebSocket) -> None:
        decoder = ws.state.get("__sio_decoder__")
        if decoder is not None:
            decoder.reset()  # the handler may keep ``conn``, but not half a packet
        conn = ws.state.get("__sio_conn__")
        if conn is None:
            return
        conn._over = True
        if conn._calls is not None:
            await conn._end_calls()
        if disconnect_hook is None:
            return
        await _invoke_user_event_hook(self, disconnect_hook, conn, ())

    return {
        "_sio_on_connect": on_connect(_sio_on_connect),
        "_sio_on_message": _sio_on_message,
        "_sio_on_disconnect": on_disconnect(_sio_on_disconnect),
    }


def socketio_controller(
    path: str,
    *,
    namespace: str = _proto.DEFAULT_NAMESPACE,
    ping_interval_ms: int = 25_000,
    ping_timeout_ms: int = 20_000,
    max_payload_bytes: int = 1_000_000,
    max_attachments: int = 10,
    recovery: SocketIORecovery | None = None,
    max_auth_bytes: int = _MAX_AUTH_BYTES,
) -> Callable[[type], type]:
    """Mount a class as a Socket.IO endpoint at ``path``.

    This is :func:`@ws_controller <lauren.ws_controller>` with
    ``protocol=SocketIOProtocol(...)`` plus the event mapping: the decorator

    1. discovers every method marked with :func:`on_socketio_event` and reads
       each handler's arity once,
    2. attaches the resulting event table to the class as metadata,
    3. applies ``@ws_controller`` with the :class:`SocketIOProtocol`, so the
       WebSocket runtime (DI, lifecycle, heartbeat, limits) mounts the route
       like any hand-written gateway.

    An inbound binary packet may carry up to ``max_attachments`` attachments and
    ``max_payload_bytes`` of them in total; a connection that sends more is closed.
    ``max_auth_bytes`` limits the ``auth`` payload a client connects with (64 KB of JSON): it is
    kept while the client is connected. A client that sends more gets a ``connect_error``.

    ``namespace`` is the Socket.IO namespace the class serves. Controllers with the
    same ``path`` form one endpoint: a client joins any of their namespaces over one
    connection, and each stay in a namespace has its own ``sid``, guards, DI scope and
    ``connect`` / ``disconnect`` events. They must agree on the options below, which
    belong to the connection. Two controllers with the same path and namespace fail
    startup with :class:`~lauren.exceptions.RouterConflictError`.

    ``recovery=SocketIORecovery()`` restores a client that lost its connection for a short
    time: its ``sid``, ``ws.state``, rooms, and the events it missed (Socket.IO's connection
    state recovery). ``conn.recovered`` tells the ``"connect"`` handler. With ``shared=True``
    it may come back to another worker.

    The class gains metadata only, no methods. At startup the framework reads the
    event table and supplies the ``@on_connect`` / ``@on_message("*")`` /
    ``@on_disconnect`` hooks that translate the protocol's connection lifecycle
    and Socket.IO packets into calls of those handlers. A subclass must be
    decorated itself to be a gateway. The runtime holds no Socket.IO special
    case: the wire format arrives entirely through the protocol.
    """

    def decorator(cls: type) -> type:
        if not isinstance(cls, type):
            raise DecoratorUsageError(f"@socketio_controller must decorate a class, got {type(cls).__name__}")

        # Collect the user's @on_socketio_event-marked methods.
        events: dict[str, _EventHandler] = {}
        for member in cls.__dict__.values():
            meta = getattr(member, SOCKETIO_EVENT_META, None)
            if meta is None:
                continue
            if meta.event_name in events:
                raise DecoratorUsageError(
                    f"Duplicate @on_socketio_event({meta.event_name!r}) on {cls.__name__}"
                )
            _reject_event_policies(cls, member, meta.event_name)
            events[meta.event_name] = _event_handler(member)

        sio_meta = SocketIOControllerMeta(
            path=path,
            ping_interval_ms=ping_interval_ms,
            ping_timeout_ms=ping_timeout_ms,
            max_payload_bytes=max_payload_bytes,
            max_attachments=max_attachments,
            namespace=namespace,
            recovery=recovery,
            max_auth_bytes=max_auth_bytes,
        )
        setattr(cls, SOCKETIO_CONTROLLER_META, sio_meta)
        setattr(cls, WS_HOOK_PROVIDER, _SocketIODispatch(events))

        protocol = SocketIOProtocol(
            ping_interval=ping_interval_ms / 1000,
            ping_timeout=ping_timeout_ms / 1000,
            max_payload=max_payload_bytes,
            max_attachments=max_attachments,
            namespace=namespace,
            recovery=recovery,
            max_auth=max_auth_bytes,
        )

        # Finally apply @ws_controller so the routing layer mounts us.
        return ws_controller(path, protocol=protocol)(cls)

    return decorator


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _reject_event_policies(cls: type, fn: Callable[..., Any], event: str) -> None:
    """Refuse method-level guards, interceptors and middlewares on a Socket.IO event.

    Socket.IO events are dispatched by the adapter itself, not by the
    WebSocket frame runtime, so these decorators would be accepted and never
    run — an authorization check that silently does nothing.
    """
    where = f"{cls.__name__}.{getattr(fn, '__name__', event)}"
    detail = {"controller": cls.__name__, "event": event}
    hint = (
        "Put guards on the @socketio_controller class (checked once at connect) "
        "or authorize inside the event handler."
    )
    if getattr(fn, USE_GUARDS, None):
        raise GuardConfigError(
            f"@use_guards on Socket.IO event handler {where} ({event!r}) is not supported. {hint}",
            detail=detail,
        )
    if getattr(fn, USE_INTERCEPTORS, None):
        raise InterceptorConfigError(
            f"@use_interceptors on Socket.IO event handler {where} ({event!r}) is not supported. {hint}",
            detail=detail,
        )
    if getattr(fn, USE_MIDDLEWARES, None):
        raise MiddlewareConfigError(
            f"@use_middlewares on Socket.IO event handler {where} ({event!r}) is not supported. {hint}",
            detail=detail,
        )


async def _invoke_user_event_hook(
    instance: Any,
    handler: _EventHandler,
    conn: SocketIOConnection,
    args: tuple[Any, ...],
) -> Any:
    """Invoke a user event handler, awaiting if it returns a coroutine.

    The arity was read once at decoration time (:func:`_event_handler`), so
    binding does no reflection per event:

    * ``self`` is always the controller instance.
    * The first parameter after ``self`` is ``conn``.
    * Remaining declared parameters are filled positionally from
      ``args``. Excess inbound args are silently dropped (mirrors how
      the JS client tolerates extra event args). Missing ones are
      padded with ``None`` so a JS client emitting
      ``socket.emit("event")`` (no payload) still reaches a handler
      that expects one.
    """
    outer = conn._handling
    conn._handling = running = object()
    token = _HANDLER.set(running)
    try:
        if handler.payload_args is None:
            result = handler.fn()
        else:
            positional: list[Any] = list(args[: handler.payload_args])
            positional.extend([None] * (handler.payload_args - len(positional)))
            result = handler.fn(instance, conn, *positional)
        if inspect.isawaitable(result):
            result = await result
        return result
    finally:
        _HANDLER.reset(token)
        conn._handling = outer


__all__ = [
    "SocketIOAuth",
    "SocketIOCallError",
    "SocketIOCallTimeout",
    "SocketIOConnection",
    "SocketIOControllerMeta",
    "SocketIOError",
    "SocketIOEventMeta",
    "SocketIOProtocol",
    "SocketIORecovery",
    "RESERVED_EVENT_NAMES",
    "on_socketio_event",
    "socketio_controller",
]

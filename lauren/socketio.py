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
* Multi-namespace routing within one controller. Each
  :func:`socketio_controller` serves the root namespace ``/``;
  parallel controllers at different paths give the same effect.
"""

from __future__ import annotations

import asyncio
import inspect
import secrets
from dataclasses import dataclass
from functools import cached_property
from typing import Any, Callable, ClassVar, TypeVar

from . import _socketio as _proto
from ._wsproto import ControlFrame, Encode, ErrorObject, InboundFrame
from .decorators import USE_GUARDS, USE_INTERCEPTORS, USE_MIDDLEWARES
from .exceptions import (
    DecoratorUsageError,
    GuardConfigError,
    InterceptorConfigError,
    LaurenError,
    MiddlewareConfigError,
)
from .websockets import (
    WS_HOOK_PROVIDER,
    WebSocket,
    WebSocketError,
    on_connect,
    on_disconnect,
    on_message,
    ws_controller,
)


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


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class SocketIOError(LaurenError):
    """Base class for Socket.IO-layer errors.

    Inherits from :class:`~lauren.LaurenError` so it composes with the
    framework's ``detail`` payload + structured-log conventions.
    """

    code = "socketio_error"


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
    (:meth:`emit`, :meth:`send_ack`, :meth:`disconnect`).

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
        """Socket.IO namespace this connection is joined to.

        Always ``"/"`` in this implementation. Exposed as a property so
        future namespace support is non-breaking.
        """
        return self._namespace

    @property
    def websocket(self) -> WebSocket:
        """The underlying lauren :class:`~lauren.WebSocket`.

        Exposed as an escape hatch for callers that need raw frame
        access (custom binary protocols, low-level inspection).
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
        """``True`` while the underlying transport is open."""
        return not self._closed and self._ws.connected

    # ---- Outbound emits --------------------------------------------------

    async def emit(self, event: str, *args: Any) -> None:
        """Emit a Socket.IO event to this client.

        ``args`` are sent as positional payload elements, mirroring the
        JS client's ``socket.emit(event, ...args)`` signature. Any
        JSON-able value is acceptable: lauren's permissive default
        handler turns Pydantic models, dataclasses, datetimes, etc.
        into wire-friendly JSON. ``bytes``, ``bytearray`` and
        ``memoryview`` values, at any depth, are sent as binary
        attachments and reach a JS client as ``Buffer`` / ``ArrayBuffer``.
        """
        self._ensure_open("emit")
        packet = _proto.SocketIOPacket(
            type=_proto.SIO_EVENT,
            namespace=self._namespace,
            data=[event, *args],
        )
        await self._send_packet(packet)

    async def send_ack(self, ack_id: int, *args: Any) -> None:
        """Send an ACK packet for an event the client previously emitted.

        Most user code doesn't call this directly: returning a value
        from an event handler triggers an automatic ACK reply. Exposed
        for cases where the ack must be sent asynchronously (e.g.
        after kicking off a background task). Binary values are sent
        as attachments, as in :meth:`emit`.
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

        Sends the Socket.IO ``DISCONNECT`` packet, then the Engine.IO
        ``CLOSE`` packet, then closes the underlying WebSocket. The
        sequence matches what the official Socket.IO server does so
        the JS client surfaces the disconnect cleanly.
        """
        if self._closed:
            return
        self._closed = True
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

    async def _send_packet(self, packet: _proto.SocketIOPacket) -> None:
        text, attachments = _proto.encode_frames(packet)
        async with self._send_lock:
            if attachments:
                await _send_together(self._ws, text, attachments)
            else:
                await self._ws.send_text(text)

    def _ensure_open(self, op: str) -> None:
        if self._closed or not self._ws.connected:
            raise SocketIOError(
                f"cannot {op}() on a closed Socket.IO connection",
                detail={"sid": self._sid},
            )


async def _send_together(ws: WebSocket, text: str, attachments: list[bytes]) -> None:
    """Send a binary packet's header and attachments with no other frame in between.

    The socket's own send lock is held throughout, so heartbeats, error events
    and ``ws.send_*`` calls wait too. Once the header is on its way the packet is
    finished even if the caller is cancelled: a client left waiting for an
    attachment would reject every later packet.
    """
    lock = ws._send_lock
    if lock is None:
        lock = ws._send_lock = asyncio.Lock()
    await lock.acquire()
    try:
        ws._ensure_open("emit")
    except BaseException:
        lock.release()
        raise

    async def send_all() -> None:
        await ws._send({"type": "websocket.send", "text": text})
        for attachment in attachments:
            await ws._send({"type": "websocket.send", "bytes": attachment})

    def finished(task: asyncio.Task[None]) -> None:
        lock.release()
        if not task.cancelled():
            task.exception()  # retrieved here in case the caller was cancelled

    sending = asyncio.create_task(send_all())
    sending.add_done_callback(finished)
    await asyncio.shield(sending)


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
    ) -> None:
        for field_name, value in (
            ("ping_interval", ping_interval),
            ("ping_timeout", ping_timeout),
            ("max_payload", max_payload),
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
        #: The runtime sends :meth:`heartbeat` this often and waits this long for the ack.
        self.heartbeat_interval: float | None = self.ping_interval
        self.heartbeat_timeout: float | None = self.ping_timeout

    def __repr__(self) -> str:
        return (
            f"SocketIOProtocol(ping_interval={self.ping_interval}, "
            f"ping_timeout={self.ping_timeout}, max_payload={self.max_payload}, "
            f"max_attachments={self.max_attachments})"
        )

    async def on_open(self, ws: WebSocket) -> None:
        sid = secrets.token_urlsafe(16)
        handshake = _proto.HandshakeConfig(
            sid=sid,
            ping_interval=round(self.ping_interval * 1000),
            ping_timeout=round(self.ping_timeout * 1000),
            max_payload=self.max_payload,
        )
        await ws.send_text(
            _proto.encode_engineio(
                _proto.EngineIOPacket(type=_proto.EIO_OPEN, inner=handshake.to_open_payload())
            )
        )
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
        return _proto.EIO_MESSAGE + str(_proto.SIO_EVENT) + encode(args)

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
            return _proto.EIO_MESSAGE + str(_proto.SIO_ACK) + str(frame.ref) + encode([body])
        return self.encode_event(event or frame.event, body, encode=encode)

    def encode_error(self, error: ErrorObject, *, encode: Encode) -> str:
        # An ``error`` event: a CONNECT_ERROR packet would make a connected client tear down.
        return self.encode_event("error", dict(error), encode=encode)

    def heartbeat(self) -> str:
        return _proto.EIO_PING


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
      ``socket.emit("chat", {...})`` call from JS.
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
            except Exception as exc:
                # Reject the connection cleanly with a
                # CONNECT_ERROR so the JS client's
                # ``connect_error`` listener fires.
                err_packet = _proto.SocketIOPacket(
                    type=_proto.SIO_CONNECT_ERROR,
                    data={"message": str(exc)},
                )
                try:
                    await ws.send_text(_proto.encode_message(err_packet))
                finally:
                    await ws.close(code=4000, reason=str(exc)[:120])
                raise

    # @on_message wildcard: the protocol delivers every Engine.IO MESSAGE
    # packet here as an InboundFrame (its PING / PONG / CLOSE packets are
    # control frames the runtime handles itself), and every binary frame, which
    # is an attachment of the binary packet before it.
    @on_message("*")
    async def _sio_on_message(self: Any, ws: WebSocket, frame: InboundFrame) -> None:
        decoder: _proto.PacketDecoder = ws.state.get("__sio_decoder__")
        try:
            pkt = (
                decoder.add_text(frame.raw.inner)
                if isinstance(frame.raw, _proto.EngineIOPacket)
                else decoder.add_binary(frame.raw)
            )
        except _proto.SocketIOBinaryError as exc:
            await ws.close(code=exc.close_code, reason=str(exc))
            return
        except _proto.SocketIOProtocolError as exc:
            # Malformed Socket.IO payload: reply with a non-fatal
            # CONNECT_ERROR so the client surfaces the error
            # without dropping the connection.
            err_packet = _proto.SocketIOPacket(
                type=_proto.SIO_CONNECT_ERROR,
                data={"message": str(exc)},
            )
            await ws.send_text(_proto.encode_message(err_packet))
            return

        if pkt is None:  # a binary packet that still waits for attachments
            return
        if pkt.type == _proto.SIO_DISCONNECT:
            await ws.close(code=1000)
            return
        if pkt.type == _proto.SIO_CONNECT:
            # Some clients re-send CONNECT after a transport
            # upgrade; tolerate it by re-emitting the ack.
            conn = ws.state.get("__sio_conn__")
            if conn is not None:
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
            args = tuple(pkt.data[1:])
            handler = event_hooks.get(event_name)
            if handler is None:
                # Unknown event: log + drop. Sending an error
                # frame would surprise the JS client which treats
                # unknown events as no-ops by design.
                return
            try:
                result = await _invoke_user_event_hook(self, handler, conn, args)
            except Exception as exc:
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
        # SIO_ACK: silently dropped — the server emits no ack-tagged events,
        # so there is no callback to invoke.

    # @on_disconnect: invoke the user's handler if any.
    async def _sio_on_disconnect(self: Any, ws: WebSocket) -> None:
        decoder = ws.state.get("__sio_decoder__")
        if decoder is not None:
            decoder.reset()  # the handler may keep ``conn``, but not half a packet
        conn = ws.state.get("__sio_conn__")
        if disconnect_hook is None or conn is None:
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
    ping_interval_ms: int = 25_000,
    ping_timeout_ms: int = 20_000,
    max_payload_bytes: int = 1_000_000,
    max_attachments: int = 10,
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
        )
        setattr(cls, SOCKETIO_CONTROLLER_META, sio_meta)
        setattr(cls, WS_HOOK_PROVIDER, _SocketIODispatch(events))

        protocol = SocketIOProtocol(
            ping_interval=ping_interval_ms / 1000,
            ping_timeout=ping_timeout_ms / 1000,
            max_payload=max_payload_bytes,
            max_attachments=max_attachments,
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
    if handler.payload_args is None:
        result = handler.fn()
    else:
        positional: list[Any] = list(args[: handler.payload_args])
        positional.extend([None] * (handler.payload_args - len(positional)))
        result = handler.fn(instance, conn, *positional)
    if inspect.isawaitable(result):
        result = await result
    return result


__all__ = [
    "SocketIOConnection",
    "SocketIOControllerMeta",
    "SocketIOError",
    "SocketIOEventMeta",
    "SocketIOProtocol",
    "RESERVED_EVENT_NAMES",
    "on_socketio_event",
    "socketio_controller",
]

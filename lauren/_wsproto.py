"""WebSocket wire protocol seam, reply values, limits and outbound-event metadata.

Everything the gateway runtime needs to speak a wire format other than the
default JSON envelope lives here, so :mod:`lauren._ws_runtime` never branches on
a particular protocol:

* :class:`WsProtocol` — the structural contract of a wire protocol.
* :class:`JsonEnvelopeProtocol` — the default ``{"event", "data", "ref"}`` frames.
* :class:`RawTextProtocol` — every text frame goes to ``@on_message("*")`` undecoded.
* :class:`InboundFrame` / :class:`ControlFrame` — what ``decode`` returns.
* :class:`WsReply`, :class:`WsLimits`, :func:`emits` — public value objects.

The module is a leaf: it imports only :mod:`lauren.exceptions`, so
:mod:`lauren.websockets` can re-export its public names without a cycle. Error
types the runtime raises for malformed frames are looked up lazily for the same
reason.
"""

from __future__ import annotations

import asyncio
import json as _jsonlib
import math
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any, ClassVar, Literal, Protocol, runtime_checkable

from .exceptions import DecoratorUsageError

#: Class-level marker :func:`emits` attaches (a list of :class:`WsEmitMeta`).
WS_EMITS = "__lauren_ws_emits__"

#: Event-name prefix reserved for framework control frames.
RESERVED_EVENT_PREFIX = "$"

#: Reply modes accepted by ``@on_message(reply=...)``.
REPLY_MODES: tuple[str, ...] = ("auto", "always", "never")

#: Control events of the default JSON envelope.
CONTROL_CANCEL = "$cancel"
CONTROL_HEARTBEAT = "$heartbeat"
CONTROL_HEARTBEAT_ACK = "$heartbeat_ack"

#: Longest accepted ``ref`` (characters), as in the wire envelope contract.
MAX_REF_LENGTH = 64

#: What every ``encode`` argument is: the app's JSON encoder bound to ``data -> str``.
Encode = Callable[[Any], str]

#: Reply-frame error object: ``{"code", "message", "detail"}``.
ErrorObject = Mapping[str, Any]


# ---------------------------------------------------------------------------
# Events for groups
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class BinaryPacket:
    """One message in several WebSocket frames: a text frame and the binary ones that must follow it."""

    text: str
    attachments: tuple[bytes, ...]


#: What :meth:`~lauren.WebSocket.send_frame` sends.
Frame = str | bytes | BinaryPacket


_SCALARS = frozenset({str, int, float, bool, type(None)})


def encode_args(args: tuple[Any, ...], encode: Encode) -> tuple[str, tuple[bytes, ...]]:
    """Encode an event's arguments once for a whole group: their JSON list, and the binary values.

    Each ``bytes`` / ``bytearray`` / ``memoryview`` in the arguments, at any depth of lists,
    tuples and dicts, is replaced by Socket.IO's placeholder and listed as an attachment.
    """
    attachments: list[bytes] = []

    def take(value: Any) -> Any:
        if type(value) in _SCALARS:
            return value
        if isinstance(value, (bytes, bytearray, memoryview)):
            attachments.append(bytes(value))
            return {"_placeholder": True, "num": len(attachments) - 1}
        if isinstance(value, dict):
            return {key: take(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [take(item) for item in value]
        return value

    return encode([take(value) for value in args]), tuple(attachments)


def event_data(args_text: str) -> Any:
    """The arguments of an event as the one value a protocol with ``{"event", "data"}`` frames has."""
    args = _jsonlib.loads(args_text)
    return args[0] if len(args) == 1 else args or None


def takes_binary_args(protocol: Any) -> bool:
    return hasattr(protocol, "encode_args_event")


def encode_group_event(
    protocol: Any, event: str, args_text: str, attachments: tuple[bytes, ...], encode: Encode
) -> Frame | None:
    """The frame of an event for one protocol's members; ``None`` when it cannot carry binary values.

    A protocol whose events have an argument list has the extra method ``encode_args_event``.
    """
    if takes_binary_args(protocol):
        frame: Frame = protocol.encode_args_event(event, args_text, attachments)
        return frame
    if attachments:
        return None
    encoded: str | bytes = protocol.encode_event(event, event_data(args_text), encode=encode)
    return encoded


# ---------------------------------------------------------------------------
# Decoded frames
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class InboundFrame:
    """One decoded client frame addressed to an ``@on_message`` handler.

    ``event`` selects the handler, ``data`` is the payload the handler's body
    parameter is validated from, and ``ref`` is the client's correlation id (the
    reply, when there is one, echoes it). ``has_data`` is false when the frame
    carried no ``data`` member and ``data`` therefore is the whole frame (the
    legacy payload fallback); ``raw`` is the decoded wire object. A handler may
    declare a parameter annotated ``InboundFrame`` to receive the frame itself.
    """

    event: str
    data: Any = None
    ref: str | int | None = None
    has_data: bool = True
    raw: Any = None


@dataclass(frozen=True, slots=True)
class ControlFrame:
    """A protocol-level frame the runtime handles itself instead of dispatching.

    ``kind`` is ``"cancel"`` (cancel the in-flight frame with this ``ref``),
    ``"heartbeat"`` (the peer pinged: send ``reply`` when it is set),
    ``"heartbeat_ack"`` (the peer answered our heartbeat) or ``"close"`` (the
    peer asked to end the connection).
    """

    kind: Literal["cancel", "heartbeat", "heartbeat_ack", "close"]
    ref: str | int | None = None
    reply: str | bytes | None = None


# ---------------------------------------------------------------------------
# The protocol contract
# ---------------------------------------------------------------------------


@runtime_checkable
class WsProtocol(Protocol):
    """The wire format of one gateway: frames in, frames out, handshake and heartbeat.

    Instances are shared by every connection of every app that mounts the
    gateway, so a protocol must be stateless; per-connection state belongs on
    ``ws.state``. Every ``encode_*`` method receives ``encode``, the app's JSON
    encoder bound to ``data -> str``, so protocols serialize values exactly like
    ``ws.send_json`` does.
    """

    name: ClassVar[str]
    """A stable protocol identifier, e.g. ``"lauren.json.v1"``."""

    subprotocols: ClassVar[tuple[str, ...]]
    """``Sec-WebSocket-Protocol`` values the protocol accepts, in preference order
    (``""`` allows clients that offer none; an empty tuple disables negotiation)."""

    async def on_open(self, ws: Any) -> None:
        """Run right after the connection is accepted (handshake frames)."""

    def decode(self, message: str | bytes) -> InboundFrame | ControlFrame | None:
        """Parse one received text frame; ``None`` drops it silently."""

    def encode_event(self, event: str, data: Any, *, encode: Encode) -> str | bytes:
        """Frame a server push."""

    def encode_reply(
        self,
        frame: InboundFrame,
        *,
        ok: bool,
        data: Any = None,
        error: ErrorObject | None = None,
        event: str | None = None,
        encode: Encode,
    ) -> str | bytes:
        """Frame the single reply to ``frame`` (``event`` overrides the reply's event name)."""

    def encode_error(self, error: ErrorObject, *, encode: Encode) -> str | bytes:
        """Frame an error that answers no particular frame."""

    def heartbeat(self) -> str | bytes | None:
        """The periodic application-level heartbeat frame, or ``None`` for no heartbeat."""


# ---------------------------------------------------------------------------
# Several gateways on one path
# ---------------------------------------------------------------------------
#
# A protocol that multiplexes (Socket.IO namespaces) has a ``share_key`` attribute, a
# string, and a ``share(path, protocols)`` method. Gateways on one path whose protocols
# have different keys are compiled into one endpoint: ``share`` receives the protocols
# by key and returns a :class:`SharedEndpoint`, or ``None`` when the only gateway is
# served like any other.


class SharedEndpoint(Protocol):
    """How a protocol serves several gateways over the connections of one path."""

    #: Drops what the endpoint keeps between connections; runs when the app shuts down.
    forget: Callable[[], None] | None

    def member(self, key: str) -> WsProtocol:
        """The protocol the gateway with this key runs on inside a shared connection.

        Its extra method ``bind(ws)`` runs before the gateway's guards.
        """

    def connect(self, ws: Any, serve: Callable[..., Awaitable[None]], stop: asyncio.Event) -> SharedSession:
        """The state of one accepted transport ``ws``.

        ``serve(key, scope, receive, send)`` runs one gateway as if ``receive`` and
        ``send`` were a WebSocket of its own; setting ``stop`` ends the transport.
        """


class SharedSession(Protocol):
    """One transport that several gateways share. The runtime also uses it as ``ws._protocol``."""

    heartbeat_interval: float | None
    heartbeat_timeout: float | None
    #: Close code and reason when the session itself ends the transport through ``stop``.
    closing: tuple[int, str]

    async def on_open(self, ws: Any) -> None:
        """Send the handshake frames of the transport."""

    def decode(self, message: str) -> InboundFrame | ControlFrame | None:
        """Parse one text frame; the ``raw`` of an :class:`InboundFrame` goes to :meth:`feed`."""

    def encode_error(self, error: ErrorObject, *, encode: Encode) -> str | bytes:
        """Frame an error that concerns the whole transport."""

    def heartbeat(self) -> str | bytes | None:
        """The transport's heartbeat frame."""

    async def feed(self, raw: Any) -> None:
        """Hand one decoded text frame, or the ``bytes`` of a binary one, to its gateway."""

    async def finish(self, code: int, reason: str) -> None:
        """The app shuts down: let the gateways handle what was read; start none any more.

        Returns when they have; each one then ends with ``code`` and ``reason``. The
        client learns it from the transport, which the runtime closes next.
        """

    async def close(self, code: int, *, cancel: bool) -> None:
        """The transport is gone: end every gateway's connection and wait until all have ended."""


def _frame_error(message: str, detail: dict[str, Any]) -> Exception:
    """A :class:`WebSocketValidationError` (imported on the error path only: decoding is per frame)."""
    from .websockets import WebSocketValidationError

    return WebSocketValidationError(message, detail=detail)


def _valid_ref(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return True
    return isinstance(value, str) and 0 < len(value) <= MAX_REF_LENGTH


class JsonEnvelopeProtocol:
    """The default wire format: JSON objects with an ``event`` and optional ``data`` / ``ref``.

    ======================  ==================================================
    client to server        ``{"event": "chat.send", "data": {...}, "ref": "42"}``
    reply                   ``{"event", "ref", "ok": true, "data": ...}`` or
                            ``{"event", "ref", "ok": false, "error": {...}}``
    push                    ``{"event": "token", "data": {...}}``
    uncorrelated error      ``{"error": {"code", "message", "detail"}}``
    control                 ``$cancel`` / ``$heartbeat`` / ``$heartbeat_ack``
    ======================  ==================================================

    ``ref`` is an optional string (up to 64 characters) or integer;
    ``ref_field`` renames it on the wire (``JsonEnvelopeProtocol(ref_field="id")``).
    A frame without ``data`` keeps the legacy behaviour: the whole frame is the payload.
    """

    name: ClassVar[str] = "lauren.json.v1"
    subprotocols: ClassVar[tuple[str, ...]] = ("lauren.json.v1", "")
    heartbeat_interval: ClassVar[float | None] = None
    heartbeat_timeout: ClassVar[float | None] = None

    def __init__(self, *, ref_field: str = "ref") -> None:
        if not isinstance(ref_field, str) or not ref_field or ref_field in ("event", "data", "ok", "error"):
            raise DecoratorUsageError(
                "JsonEnvelopeProtocol(ref_field=...) must be a nonempty string other than "
                "'event', 'data', 'ok' or 'error'",
                detail={"decorator": "JsonEnvelopeProtocol", "field": "ref_field"},
            )
        self.ref_field = ref_field

    def __repr__(self) -> str:
        return f"JsonEnvelopeProtocol(ref_field={self.ref_field!r})"

    async def on_open(self, ws: Any) -> None:
        return None

    def decode(self, message: str | bytes) -> InboundFrame | ControlFrame | None:
        if isinstance(message, bytes):
            return None
        try:
            frame = _jsonlib.loads(message)
        except _jsonlib.JSONDecodeError as e:
            raise _frame_error(f"invalid JSON frame: {e}", {"fragment": message[:120]}) from e
        if not isinstance(frame, dict):
            raise _frame_error(
                "frame must be a JSON object with an 'event' field", {"received": type(frame).__name__}
            )
        event = frame.get("event")
        if not isinstance(event, str):
            raise _frame_error("frame missing required 'event' field", {"frame_keys": list(frame.keys())})
        ref = frame.get(self.ref_field)
        if ref is not None and not _valid_ref(ref):
            raise _frame_error(
                f"invalid {self.ref_field!r}: expected a string of at most {MAX_REF_LENGTH} "
                "characters or an integer",
                {"event": event, "field": self.ref_field},
            )
        if event.startswith(RESERVED_EVENT_PREFIX):
            if event == CONTROL_CANCEL:
                return ControlFrame("cancel", ref)
            if event == CONTROL_HEARTBEAT:
                return ControlFrame("heartbeat", ref, reply=_jsonlib.dumps({"event": CONTROL_HEARTBEAT_ACK}))
            if event == CONTROL_HEARTBEAT_ACK:
                return ControlFrame("heartbeat_ack", ref)
            raise _frame_error(
                f"unknown control event {event!r}: event names starting with '$' are reserved",
                {"event": event},
            )
        has_data = "data" in frame
        return InboundFrame(event, frame["data"] if has_data else frame, ref, has_data, frame)

    def encode_event(self, event: str, data: Any, *, encode: Encode) -> str:
        return encode({"event": event, "data": data})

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
        body: dict[str, Any] = {"event": event or frame.event}
        if frame.ref is not None:
            body[self.ref_field] = frame.ref
        body["ok"] = ok
        if ok:
            body["data"] = data
        else:
            body["error"] = dict(error or {})
        return encode(body)

    def encode_error(self, error: ErrorObject, *, encode: Encode) -> str:
        return encode({"error": dict(error)})

    def heartbeat(self) -> str:
        return _jsonlib.dumps({"event": CONTROL_HEARTBEAT})


#: The protocol of every gateway that names none (stateless, so one instance serves all).
DEFAULT_PROTOCOL = JsonEnvelopeProtocol()


class RawTextProtocol:
    """Hand every text frame, undecoded, to the gateway's ``@on_message("*")`` handler.

    The handler reads the text through a parameter annotated :class:`InboundFrame`
    (``frame.data`` is the raw ``str``). Pushes and replies are sent as the text
    itself when ``data`` is a string, as JSON otherwise.
    """

    name: ClassVar[str] = "lauren.raw.v1"
    subprotocols: ClassVar[tuple[str, ...]] = ()
    heartbeat_interval: ClassVar[float | None] = None
    heartbeat_timeout: ClassVar[float | None] = None

    def __repr__(self) -> str:
        return "RawTextProtocol()"

    async def on_open(self, ws: Any) -> None:
        return None

    def decode(self, message: str | bytes) -> InboundFrame | ControlFrame | None:
        if isinstance(message, bytes):
            return None
        return InboundFrame("*", message, None, False, message)

    @staticmethod
    def _text(data: Any, encode: Encode) -> str:
        return data if isinstance(data, str) else encode(data)

    def encode_event(self, event: str, data: Any, *, encode: Encode) -> str:
        return self._text(data, encode)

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
        return self._text(data if ok else {"error": dict(error or {})}, encode)

    def encode_error(self, error: ErrorObject, *, encode: Encode) -> str:
        return encode({"error": dict(error)})

    def heartbeat(self) -> None:
        return None


def negotiate_subprotocol(protocol: Any, offered: tuple[str, ...]) -> tuple[bool, str | None]:
    """Pick the ``Sec-WebSocket-Protocol`` value for a handshake.

    Returns ``(acceptable, selected)``: the first of the protocol's
    ``subprotocols`` (its preference order) the client offered is selected. A
    handshake is unacceptable only when the protocol names subprotocols, allows
    no unnegotiated connection (no ``""`` entry) and the client offered none of them.
    """
    supported: tuple[str, ...] = protocol.subprotocols
    if not supported:
        return True, None
    selected = next((name for name in supported if name and name in offered), None)
    return (selected is not None or "" in supported), selected


_PROTOCOL_METHODS = ("on_open", "decode", "encode_event", "encode_reply", "encode_error", "heartbeat")


def check_protocol(protocol: Any) -> str | None:
    """Return why ``protocol`` is not a usable :class:`WsProtocol`, or ``None``."""
    if isinstance(protocol, type):
        return "pass a protocol instance, not the class"
    for method in _PROTOCOL_METHODS:
        if not callable(getattr(protocol, method, None)):
            return f"missing method {method}()"
    name = getattr(protocol, "name", None)
    if not isinstance(name, str) or not name:
        return "name must be a nonempty string"
    subprotocols = getattr(protocol, "subprotocols", None)
    if not isinstance(subprotocols, tuple) or any(not isinstance(item, str) for item in subprotocols):
        return "subprotocols must be a tuple of strings"
    for attr in ("heartbeat_interval", "heartbeat_timeout"):
        value = getattr(protocol, attr, None)
        if value is not None and (
            isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0
        ):
            return f"{attr} must be a positive number or None"
    return None


# ---------------------------------------------------------------------------
# Reply values
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class WsReply:
    """Return this from an ``@on_message`` handler to choose the reply's event name.

    ``return WsReply(items, event="history.page")`` answers a ``history.get``
    request with ``{"event": "history.page", "ref": ..., "ok": true, "data": items}``.
    """

    data: Any = None
    event: str | None = None

    def __post_init__(self) -> None:
        if self.event is not None and (not isinstance(self.event, str) or not self.event):
            raise DecoratorUsageError(
                "WsReply(event=...) must be a nonempty string",
                detail={"decorator": "WsReply", "field": "event"},
            )


# ---------------------------------------------------------------------------
# Limits
# ---------------------------------------------------------------------------


def _positive(value: Any, name: str, *, integer: bool = False) -> None:
    if value is None:
        return
    kind = int if integer else (int, float)
    if isinstance(value, bool) or not isinstance(value, kind) or not math.isfinite(value) or value <= 0:
        want = "a positive integer" if integer else "a positive number"
        raise DecoratorUsageError(
            f"WsLimits.{name} must be {want} or None, got {value!r}",
            detail={"decorator": "WsLimits", "field": name},
        )


@dataclass(frozen=True)
class WsLimits:
    """Per-connection application limits of a gateway.

    * ``max_message_bytes`` — a larger frame closes the connection with 1009.
    * ``messages_per_second`` / ``burst`` — a token bucket per connection (``burst``
      defaults to the rate, at least 1): a frame over budget is answered with a
      ``rate_limited`` error and dropped; a connection that keeps sending until
      it is a further ``burst`` frames over budget is closed with 1008.
    * ``idle_timeout`` — seconds without any inbound frame before closing with 1001.
    """

    max_message_bytes: int | None = None
    messages_per_second: float | None = None
    burst: int | None = None
    idle_timeout: float | None = None

    def __post_init__(self) -> None:
        _positive(self.max_message_bytes, "max_message_bytes", integer=True)
        _positive(self.messages_per_second, "messages_per_second")
        _positive(self.burst, "burst", integer=True)
        _positive(self.idle_timeout, "idle_timeout")
        if self.burst is not None and self.messages_per_second is None:
            raise DecoratorUsageError(
                "WsLimits.burst needs messages_per_second",
                detail={"decorator": "WsLimits", "field": "burst"},
            )

    @property
    def bucket_capacity(self) -> int:
        """Frames the token bucket holds when full."""
        if self.burst is not None:
            return self.burst
        return max(1, math.ceil(self.messages_per_second or 1))

    def exceeded_by(self, message: str | bytes | None) -> bool:
        """Whether a received message is larger than ``max_message_bytes``."""
        cap = self.max_message_bytes
        if cap is None or message is None:
            return False
        size = len(message)
        if isinstance(message, str) and size <= cap < size * 4:
            # A character is at most 4 UTF-8 bytes: only borderline text is encoded to be measured.
            size = len(message.encode("utf-8"))
        return size > cap


@dataclass(frozen=True)
class WsConcurrency:
    """Opt-in concurrent processing of one connection's frames.

    The default (``max_in_flight=1``) keeps the sequential loop: a frame is
    handled completely before the next is read. With ``max_in_flight > 1`` up to
    that many frames run at once, ``{"event": "$cancel", "ref": ...}`` cancels
    the in-flight frame with that ``ref`` (its client gets a ``cancelled`` error
    reply), and the reader stops reading when the limit is reached.

    * ``ordered`` — events that must run one at a time, in arrival order, relative
      to each other (a single FIFO lane); every other event may interleave freely.
    * ``ordering_key`` — the general form: ``ordering_key(event, data)`` (``data``
      is the frame's decoded payload) returns a hashable lane key, or ``None``
      for no ordering; frames with equal keys run FIFO.
    * ``drain_timeout`` — seconds a closing connection waits for cancelled
      handlers to finish before ``@on_disconnect`` runs.

    Request-scoped providers stay per connection, so concurrent handlers share them.
    """

    max_in_flight: int = 1
    ordered: tuple[str, ...] = ()
    ordering_key: Callable[[str, Any], Any] | None = None
    drain_timeout: float = 5.0

    def __post_init__(self) -> None:
        def bad(field: str, message: str) -> DecoratorUsageError:
            return DecoratorUsageError(
                f"WsConcurrency.{field} {message}", detail={"decorator": "WsConcurrency", "field": field}
            )

        if (
            isinstance(self.max_in_flight, bool)
            or not isinstance(self.max_in_flight, int)
            or self.max_in_flight < 1
        ):
            raise bad("max_in_flight", f"must be a positive integer, got {self.max_in_flight!r}")
        if isinstance(self.ordered, (str, bytes)) or any(
            not isinstance(event, str) for event in self.ordered
        ):
            raise bad("ordered", "must be a sequence of event names")
        object.__setattr__(self, "ordered", tuple(self.ordered))
        if self.ordering_key is not None and not callable(self.ordering_key):
            raise bad("ordering_key", "must be callable")
        if (
            isinstance(self.drain_timeout, bool)
            or not isinstance(self.drain_timeout, (int, float))
            or not math.isfinite(self.drain_timeout)
            or self.drain_timeout <= 0
        ):
            raise bad("drain_timeout", f"must be a positive number of seconds, got {self.drain_timeout!r}")

    def lane(self, event: str, data: Any) -> Any:
        """The FIFO lane key of a frame, or ``None`` when it may interleave freely."""
        if self.ordering_key is not None:
            return ("key", self.ordering_key(event, data))
        return ("ordered",) if event in self.ordered else None


class RateLimiter:
    """A token bucket with a debt floor: ``consume()`` says accept, reject or abuse.

    Tokens refill continuously at ``rate`` per second up to ``capacity``. A frame
    costs one token; one over budget is rejected and still costs a token, so a
    client that keeps hammering sinks to ``-capacity`` and is reported as abusive.
    ``clock`` is injectable for deterministic tests.
    """

    __slots__ = ("rate", "capacity", "tokens", "_stamp", "_clock")

    ACCEPT = 0
    REJECT = 1
    ABUSE = 2

    def __init__(self, rate: float, capacity: int, clock: Callable[[], float] = time.monotonic) -> None:
        self.rate = rate
        self.capacity = capacity
        self.tokens = float(capacity)
        self._clock = clock
        self._stamp = clock()

    def consume(self) -> int:
        now = self._clock()
        self.tokens = min(float(self.capacity), self.tokens + (now - self._stamp) * self.rate)
        self._stamp = now
        if self.tokens >= 1.0:
            self.tokens -= 1.0
            return self.ACCEPT
        self.tokens -= 1.0
        return self.ABUSE if self.tokens <= -self.capacity else self.REJECT


# ---------------------------------------------------------------------------
# Outbound events
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class WsEmitMeta:
    """One ``@emits(Model, event="...")`` declaration."""

    model: Any
    event: str
    summary: str | None = None
    description: str | None = None


def emits(
    model: Any,
    *,
    event: str | None = None,
    summary: str | None = None,
    description: str | None = None,
) -> Callable[[Any], Any]:
    """Declare a server-to-client event on a ``@ws_controller`` class.

    ``@emits(TokenUsage, event="token_usage")`` registers ``TokenUsage`` under
    ``"token_usage"``: ``await ws.emit(TokenUsage(...))`` sends that event, and
    the AsyncAPI document lists it as a ``send`` operation. Stack the decorator
    to declare several events; the metadata is read from the class's own
    ``__dict__`` only (subclasses re-declare).
    """
    if not isinstance(event, str) or not event:
        raise DecoratorUsageError(
            "@emits needs an event name: write @emits(Model, event='name')",
            detail={"decorator": "emits", "field": "event"},
        )
    if model is None or isinstance(model, (str, bytes)):
        raise DecoratorUsageError(
            "@emits needs the payload type as its first argument: @emits(Model, event='name')",
            detail={"decorator": "emits", "field": "model"},
        )
    meta = WsEmitMeta(model, event, summary, description)

    def decorator(cls: Any) -> Any:
        if not isinstance(cls, type):
            raise DecoratorUsageError(
                "@emits must decorate a @ws_controller class",
                detail={"decorator": "emits", "target": getattr(cls, "__qualname__", repr(cls))},
            )
        existing = list(cls.__dict__.get(WS_EMITS, ()))
        existing.append(meta)
        setattr(cls, WS_EMITS, existing)
        return cls

    return decorator


class EmitRegistry:
    """The compiled ``@emits`` table of one gateway, shared by every connection.

    ``types`` maps a model class to its event, ``declared`` maps an event to its
    :class:`WsEmitMeta`; ``validators`` holds one compiled validator per declared
    event when outbound validation is available.
    """

    __slots__ = ("types", "declared", "strict", "validate", "validators")

    def __init__(
        self,
        types: Mapping[type, str],
        declared: Mapping[str, WsEmitMeta],
        *,
        strict: bool = False,
        validate: bool = False,
        validators: Mapping[str, Any] | None = None,
    ) -> None:
        self.types = types
        self.declared = declared
        self.strict = strict
        self.validate = validate
        self.validators = validators or {}


EMPTY_EMITS = EmitRegistry({}, {})


__all__ = [
    "CONTROL_CANCEL",
    "CONTROL_HEARTBEAT",
    "CONTROL_HEARTBEAT_ACK",
    "ControlFrame",
    "DEFAULT_PROTOCOL",
    "EMPTY_EMITS",
    "EmitRegistry",
    "InboundFrame",
    "JsonEnvelopeProtocol",
    "MAX_REF_LENGTH",
    "REPLY_MODES",
    "RESERVED_EVENT_PREFIX",
    "RateLimiter",
    "RawTextProtocol",
    "WS_EMITS",
    "WsConcurrency",
    "WsEmitMeta",
    "WsLimits",
    "WsProtocol",
    "WsReply",
    "check_protocol",
    "emits",
    "negotiate_subprotocol",
]

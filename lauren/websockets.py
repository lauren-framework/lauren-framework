"""First-class WebSocket controllers with typed message dispatch.

Lauren extends its metadata-first model to WebSockets so the developer
experience is identical to HTTP: declare a controller class, annotate
methods with protocol-level hooks, and the runtime builds an immutable
dispatch table at startup.

Public surface
--------------

* :func:`ws_controller` — mark a class as a WebSocket gateway mounted at
  a path (supports ``{param}`` segments, same as HTTP).
* :func:`on_connect` — method runs when the handshake completes.
* :func:`on_disconnect` — method runs when the connection closes
  (both server-initiated and client-initiated).
* :func:`on_message` — method dispatches one ``event`` name (or
  variant of a discriminated-union payload).
* :class:`WebSocket` — the live connection object (receive / send /
  close / headers / path_params / state).
* :class:`BroadcastGroup` — room-scoped fan-out provider, resolvable
  via DI like any other :func:`~lauren.injectable` service.

Inheritance model
-----------------

lauren's framework-wide rule holds: decorators **only** attach metadata
to the decorated entity. Subclassing a ``@ws_controller`` does NOT make
the subclass a WebSocket gateway. Method-level markers
(``@on_connect`` / ``@on_message("x")``) are stored on the function
itself, so a subclass that overrides a method *without* re-decorating
it loses the marker. :class:`MetadataInheritanceError` is raised at
startup if a gateway ends up in a module's ``controllers`` list without
its own ``@ws_controller`` decoration.

Wire format
-----------

Each frame is a JSON object with at minimum an ``event`` string; the
remainder of the payload is validated against the handler's declared
Pydantic model (or discriminated-union) via the same
:class:`pydantic.TypeAdapter` path used by :class:`~lauren.Json` and
:class:`~lauren.Stream`. Non-JSON frames are delivered raw to
``on_message("*")`` (binary catch-all) when declared, or dropped with a
structured error sent back to the client.
"""

from __future__ import annotations

import asyncio
import contextvars
import json as _jsonlib
import logging
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from typing import (
    Any,
    Awaitable,
    Callable,
    Protocol,
    Self,
    TypeVar,
)

from .decorators import WS_CONTROLLER_META
from .exceptions import (
    DecoratorUsageError,
    LaurenError,
    MetadataInheritanceError,
    StartupError,
)
from ._http._fields import check_field
from ._urls._url import DEFAULT_PORTS, UrlAccess, parse_authority
from ._eager import start_task
from ._stalled import drop_connection
from ._wsproto import (
    DEFAULT_PROTOCOL as _DEFAULT_PROTOCOL,
    EMPTY_EMITS,
    REPLY_MODES,
    WS_EMITS,
    BinaryPacket,
    ControlFrame,
    EmitRegistry,
    InboundFrame,
    JsonEnvelopeProtocol,
    RawTextProtocol,
    WsConcurrency,
    WsEmitMeta,
    WsLimits,
    WsProtocol,
    WsReply,
    emits,
    encode_args,
    encode_group_event,
    takes_binary_args,
)
from ._ws_shutdown import WsShutdown
from .types import ClientInfo, Headers, MutableHeaders, State

from ._validation import is_pydantic_model as _is_pydantic_model  # noqa: F401


F = TypeVar("F", bound=Callable[..., Any])
C = TypeVar("C", bound=type)

#: Sentinel: ``ws.emit(event)`` was called without a ``data`` argument.
_NO_DATA: Any = object()


# ---------------------------------------------------------------------------
# Marker attribute names. Consistent with the rest of the framework —
# every decorator attaches a dunder-prefixed attribute that subclasses do
# NOT inherit unless they re-decorate themselves.
# ---------------------------------------------------------------------------


WS_ROUTE_META = "__lauren_ws_route__"
WS_ON_CONNECT = "__lauren_ws_on_connect__"
WS_ON_DISCONNECT = "__lauren_ws_on_disconnect__"
WS_ON_MESSAGE = "__lauren_ws_on_message__"
WS_ON_ERROR = "__lauren_ws_on_error__"
#: Class metadata whose ``hooks`` mapping (name to hook function) the framework adds to the
#: gateway's own hooks, so a decorator can supply dispatch without adding methods to the class.
WS_HOOK_PROVIDER = "__lauren_ws_hook_provider__"


# ---------------------------------------------------------------------------
# WebSocket-specific exceptions. These reuse the structured error envelope
# used by HTTP errors but carry close codes for the wire side.
# ---------------------------------------------------------------------------


class WebSocketError(LaurenError):
    """Base class for WebSocket-layer errors."""

    code = "websocket_error"
    close_code: int = 1011  # "internal error" per RFC 6455

    def __init__(
        self,
        message: str = "",
        *,
        close_code: int | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, detail=detail)
        if close_code is not None:
            self.close_code = close_code


class WebSocketDisconnect(WebSocketError):
    """Raised inside a handler when the peer closes the connection.

    Handlers that loop over :meth:`WebSocket.receive_text` or the various
    typed helpers may catch this to release resources; the runtime always
    catches it as the normal end-of-connection signal and runs
    ``@on_disconnect`` hooks.
    """

    code = "websocket_disconnect"
    close_code = 1000  # normal closure


class WebSocketValidationError(WebSocketError):
    """Inbound frame failed validation against a Pydantic model.

    Raised from the typed dispatcher; the runtime catches it, sends a
    structured error frame back to the client, and continues the
    connection (mismatched frames should not terminate the session).
    """

    code = "websocket_validation_error"
    close_code = 1003  # "unsupported data"
    #: The structured validation issues (``ValidationIssue`` objects), mirrored
    #: as JSON dicts in ``detail["issues"]``.
    issues: tuple[Any, ...] = ()

    @classmethod
    def from_issues(
        cls,
        issues: Any,
        *,
        event: str | None = None,
        errors: list[Any] | None = None,
        message: str = "validation error",
        include_input: bool = False,
    ) -> Self:
        """Build the error frame for validation issues: ``detail = {"event", "issues", "errors"}``.

        ``issues`` are ``{"loc", "type", "msg", "ctx"?}`` dicts — the same shape
        as an HTTP 422, with ``loc`` rooted at ``"frame"``. ``errors`` keeps the
        1.x content (``"loc: msg"`` strings unless the caller passes the legacy
        list).
        """
        from .exceptions import _issues_detail

        items, dicts, texts = _issues_detail(issues, include_input)
        detail: dict[str, Any] = {}
        if event is not None:
            detail["event"] = event
        detail["issues"] = dicts
        detail["errors"] = errors if errors is not None else texts
        err = cls(message, detail=detail)
        err.issues = tuple(items)
        return err


class WebSocketRouteNotFoundError(WebSocketError):
    """The handshake path doesn't match any registered ``@ws_controller``."""

    code = "websocket_route_not_found"
    close_code = 1008  # "policy violation"


# ---------------------------------------------------------------------------
# Metadata dataclasses — analogous to ControllerMeta / RouteMeta on the
# HTTP side, kept intentionally minimal so introspection stays cheap.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class WsControllerMeta:
    """Metadata attached by :func:`ws_controller`."""

    path: str
    tags: tuple[str, ...] = ()
    summary: str | None = None
    description: str | None = None
    #: Host pattern (``"{tenant}.example.com"``); ``None`` serves every host.
    host: str | None = None
    #: Gateway name for ``ws_url_for`` (``None``: the class name).
    name: str | None = None
    #: The wire protocol instance (``None``: :class:`JsonEnvelopeProtocol`).
    protocol: Any = None
    #: Per-connection limits (``None``: the app's ``ws_limits=`` default, if any).
    limits: WsLimits | None = None
    #: Seconds between application heartbeat frames (``None``: the protocol's own, if any).
    heartbeat: float | None = None
    #: What a denied ``@on_message`` guard does: ``"reply"`` (error frame) or ``"close"`` (1008).
    on_message_denied: str = "reply"
    #: ``True`` rejects :meth:`WebSocket.emit` of events the gateway never declared with ``@emits``.
    strict_events: bool = False
    #: Validate outbound payloads of declared events (``None``: only under ``debug=`` and in tests).
    validate_outbound: bool | None = None
    #: Per-connection concurrency policy (``None``: one frame at a time).
    concurrency: WsConcurrency | None = None


@dataclass(frozen=True)
class WsMessageMeta:
    """Metadata attached by :func:`on_message`.

    A single callable may carry multiple :class:`WsMessageMeta` entries —
    the decorator appends rather than overwrites so one method can serve
    several aliases (``@on_message("a")`` and ``@on_message("b")`` on
    the same function is legal).
    """

    event: str
    #: The handler's ``Json[...]`` payload type. The decorator cannot know it, so
    #: it is ``None`` here; ``reflect_ws_messages`` and ``get_all_ws_gateways``
    #: fill it in from the handler signature.
    payload_model: Any = None
    summary: str | None = None
    description: str | None = None
    #: ``"auto"`` (reply when the frame carries a ``ref``), ``"always"`` or ``"never"``.
    reply: str = "auto"


# ---------------------------------------------------------------------------
# Decorator helpers. Every decorator here attaches metadata to its own
# target and NEVER mutates any base class — subclasses must re-decorate
# explicitly to opt into the marker.
# ---------------------------------------------------------------------------


def _reject_bare_usage(name: str, arg: Any) -> None:
    """Reject ``@ws_controller`` written without parentheses.

    Matches the behaviour of :func:`~lauren.controller` and the rest of
    lauren's configurable decorators so mistakes surface loudly instead
    of silently registering the decorated class as the URL path.
    """
    if isinstance(arg, type) or (callable(arg) and not isinstance(arg, str)):
        raise DecoratorUsageError(
            f"@{name} must be used with parentheses: write "
            f"'@{name}(path)' or '@{name}(path=...)'. The bare form is "
            "rejected because it would silently bind the decorated "
            "object as the URL path argument.",
            detail={
                "decorator": name,
                "target": getattr(arg, "__qualname__", repr(arg)),
            },
        )


def _check_ws_controller_options(
    *,
    limits: Any,
    heartbeat: Any,
    on_message_denied: Any,
    strict_events: Any,
    validate_outbound: Any,
    concurrency: Any,
) -> None:
    """Validate ``@ws_controller`` keyword options at decoration time."""

    def bad(option: str, message: str) -> DecoratorUsageError:
        return DecoratorUsageError(
            f"@ws_controller({option}=...) {message}",
            detail={"decorator": "ws_controller", "option": option},
        )

    if limits is not None and not isinstance(limits, WsLimits):
        raise bad("limits", f"must be a WsLimits, got {type(limits).__name__}")
    if heartbeat is not None and (
        isinstance(heartbeat, bool) or not isinstance(heartbeat, (int, float)) or heartbeat <= 0
    ):
        raise bad("heartbeat", f"must be a positive number of seconds, got {heartbeat!r}")
    if on_message_denied not in ("reply", "close"):
        raise bad("on_message_denied", f"must be 'reply' or 'close', got {on_message_denied!r}")
    if not isinstance(strict_events, bool):
        raise bad("strict_events", "must be a bool")
    if validate_outbound is not None and not isinstance(validate_outbound, bool):
        raise bad("validate_outbound", "must be a bool or None")
    if concurrency is not None and not isinstance(concurrency, WsConcurrency):
        raise bad("concurrency", f"must be a WsConcurrency, got {type(concurrency).__name__}")


def ws_controller(
    path: str = "",
    *,
    tags: list[str] | None = None,
    summary: str | None = None,
    description: str | None = None,
    host: str | None = None,
    name: str | None = None,
    protocol: WsProtocol | None = None,
    limits: WsLimits | None = None,
    heartbeat: float | None = None,
    on_message_denied: str = "reply",
    strict_events: bool = False,
    validate_outbound: bool | None = None,
    concurrency: WsConcurrency | None = None,
) -> Callable[[C], C]:
    """Mark a class as a WebSocket gateway mounted at ``path``.

    The ``path`` may contain ``{name}`` parameters just like HTTP routes;
    they're parsed out and made available via :attr:`WebSocket.path_params`.

    Per the framework-wide rule, ``@ws_controller`` attaches metadata to
    the decorated class only. Subclasses do **NOT** inherit gateway
    status — they must be re-decorated. This is symmetric with
    :func:`~lauren.controller` and keeps inheritance explicit.

    ``path`` is required in practice; passing an empty string is valid
    and registers the gateway at the module root. The bare form
    ``@ws_controller`` (no parentheses) is rejected with
    :class:`~lauren.exceptions.DecoratorUsageError`.

    ``host`` routes the gateway by the handshake's ``Host`` header, like
    ``@controller(host=...)``.
    ``name`` names the gateway for ``request.ws_url_for(...)`` (namespaced
    by ``@module(name=...)``); without it the gateway is reachable by its
    class name or by the class itself.

    ``protocol`` selects the wire format (a :class:`WsProtocol` instance; the
    default is :class:`JsonEnvelopeProtocol`). ``limits`` (:class:`WsLimits`)
    bounds frame size, rate and idleness per connection, and ``heartbeat`` sends
    the protocol's heartbeat frame every N seconds. ``on_message_denied="close"``
    closes the connection (1008) when a per-message guard denies a frame instead
    of answering with an error. ``strict_events=True`` makes
    :meth:`WebSocket.emit` reject events not declared with :func:`emits`;
    ``validate_outbound`` validates declared payloads before sending (default:
    on under ``debug=`` and in :class:`~lauren.testing.WsTestClient`).
    ``concurrency`` (:class:`WsConcurrency`) opts in to handling several frames
    of one connection at once, with ``$cancel`` and FIFO lanes.
    """
    _reject_bare_usage("ws_controller", path)
    from .decorators import _check_host, _check_path

    if host is not None:
        _check_host("ws_controller", host)
    _check_ws_controller_options(
        limits=limits,
        heartbeat=heartbeat,
        on_message_denied=on_message_denied,
        strict_events=strict_events,
        validate_outbound=validate_outbound,
        concurrency=concurrency,
    )

    def decorator(cls: C) -> C:
        _check_path("ws_controller", cls, path)
        from ._urls._names import check_name

        meta = WsControllerMeta(
            path=path,
            tags=tuple(tags or []),
            summary=summary,
            description=description,
            host=host,
            name=check_name(name, decorator="ws_controller", target=cls),
            protocol=protocol,
            limits=limits,
            heartbeat=heartbeat,
            on_message_denied=on_message_denied,
            strict_events=strict_events,
            validate_outbound=validate_outbound,
            concurrency=concurrency,
        )
        # Attach to the class's own __dict__ ONLY — never to a parent.
        setattr(cls, WS_CONTROLLER_META, meta)
        # Gateways double as injectables so they flow through the DI
        # container like HTTP controllers do. Mark as REQUEST-scoped so
        # a new instance is created per connection.
        from ._di import INJECTABLE_META, InjectableMeta
        from .types import Scope

        if INJECTABLE_META not in cls.__dict__:
            setattr(cls, INJECTABLE_META, InjectableMeta(scope=Scope.REQUEST))
        return cls

    return decorator


def on_connect(fn: F) -> F:
    """Mark a method to run after the WebSocket handshake completes.

    The marker lives on the function object itself
    (``fn.__lauren_ws_on_connect__``). A subclass that overrides this
    method without re-applying the decorator will NOT inherit the hook
    — symmetric with how ``@get`` and ``@post`` work on HTTP
    controllers.

    Also accepts :class:`staticmethod` / :class:`classmethod`
    descriptors so users can stack the decorator in either order
    (``@on_connect`` above or below ``@staticmethod``) — the marker
    lands wherever ``setattr`` will accept it.
    """
    if not _is_method_target(fn):
        raise DecoratorUsageError("@on_connect must decorate a method, not a class or non-callable")
    setattr(fn, WS_ON_CONNECT, True)
    return fn


def on_disconnect(fn: F) -> F:
    """Mark a method to run when the connection closes.

    Runs for both peer-initiated and server-initiated closures. The hook
    is best-effort: exceptions raised here are logged but don't affect
    the connection (which is already dead) or the response status of the
    handshake.
    """
    if not _is_method_target(fn):
        raise DecoratorUsageError("@on_disconnect must decorate a method, not a class or non-callable")
    setattr(fn, WS_ON_DISCONNECT, True)
    return fn


def on_message(
    event: str,
    *,
    summary: str | None = None,
    description: str | None = None,
    reply: str = "auto",
) -> Callable[[F], F]:
    """Route one inbound frame event to this method.

    The handler's signature declares what validated payload it expects::

        @on_message("chat.send")
        async def send(self, ws: WebSocket, body: Json[ChatMessage]) -> None: ...

    During gateway compilation lauren inspects the signature once, picks
    out the ``Json[...]`` / path / query / DI extractors, and builds an
    immutable dispatch plan — request-time dispatch is pure lookup, no
    reflection.

    Multiple ``@on_message(...)`` decorators may stack on the same
    method to handle several event names; each creates its own
    :class:`WsMessageMeta` entry and its own dispatch-table row.

    The wildcard event name ``"*"`` matches any event that has no
    specific handler — useful for a catch-all logger. The special name
    ``"__binary__"`` captures binary frames (``bytes``) rather than
    JSON-decoded text frames.

    The handler's return value is the frame's reply. ``reply="auto"`` (the
    default) answers a frame that carries a ``ref`` with exactly one correlated
    frame — the value, an acknowledgement for ``None``, or the error — and sends
    nothing for a frame without one; ``"always"`` also replies to frames
    without a ``ref``; ``"never"`` never replies. Names starting with ``$`` are
    reserved for framework control frames and are rejected at startup.
    """
    if callable(event) and not isinstance(event, str):
        _reject_bare_usage("on_message", event)
    if reply not in REPLY_MODES:
        raise DecoratorUsageError(
            f"@on_message({event!r}, reply={reply!r}): reply must be one of {', '.join(map(repr, REPLY_MODES))}",
            detail={"decorator": "on_message", "event": event, "option": "reply"},
        )

    def decorator(fn: F) -> F:
        if not _is_method_target(fn):
            raise DecoratorUsageError("@on_message must decorate a method, not a class or non-callable")
        existing: list[WsMessageMeta] = (
            list(fn.__dict__.get(WS_ON_MESSAGE, []))
            if hasattr(fn, "__dict__")
            else list(getattr(fn, WS_ON_MESSAGE, []))
        )
        existing.append(
            WsMessageMeta(
                event=event,
                summary=summary,
                description=description,
                reply=reply,
            )
        )
        setattr(fn, WS_ON_MESSAGE, existing)
        return fn

    return decorator


def on_error(fn: F) -> F:
    """Mark a method as the connection's error handler.

    The runtime calls the decorated method with the raised exception
    whenever a per-frame handler throws something other than
    :class:`WebSocketDisconnect`. Returning normally resumes the
    connection; raising closes it. Without ``@on_error`` lauren falls
    back to sending a structured error frame and keeping the connection
    open.
    """
    if not _is_method_target(fn):
        raise DecoratorUsageError("@on_error must decorate a method, not a class or non-callable")
    setattr(fn, WS_ON_ERROR, True)
    return fn


def _is_method_target(fn: Any) -> bool:
    """Return True for values a method-level WS decorator may wrap.

    Accepted shapes: plain functions / coroutine functions, and
    :class:`staticmethod` / :class:`classmethod` descriptors. Classes
    and arbitrary non-callables are rejected so mistakes surface at
    decoration time rather than producing a silently-broken gateway.
    """
    if isinstance(fn, (staticmethod, classmethod)):
        return True
    if isinstance(fn, type):
        return False
    return callable(fn)


# ---------------------------------------------------------------------------
# WebSocket — runtime connection object
# ---------------------------------------------------------------------------


#: How long a close frame may take to go out before the connection is dropped, in seconds.
_CLOSE_TIMEOUT = 1.0

#: After so many messages a WebSocket lets the event loop go on. A handler that only sends would
#: else never let it, nor learn that the client has left: some servers' ``send()`` never waits then.
_TURN = 64


class WebSocket(UrlAccess):
    """A live WebSocket connection.

    Instances are constructed by the ASGI runtime and passed to
    ``@on_connect`` / ``@on_message`` / ``@on_disconnect`` handlers that
    declare a ``ws: WebSocket`` parameter. User code never instantiates
    this directly.

    The object is intentionally thin: it wraps the ASGI ``receive`` /
    ``send`` callables and exposes the subset of surface that controller
    authors actually need. Typed frame reception is mediated by the
    dispatcher so handlers normally work with already-validated Pydantic
    models rather than raw frames; the raw :meth:`receive_text` /
    :meth:`receive_bytes` / :meth:`receive_json` helpers remain
    available for advanced use.
    """

    # States that track the ASGI handshake / close lifecycle so the
    # runtime can reject illegal operation orderings loudly rather than
    # letting them deadlock or silently drop frames.
    STATE_CONNECTING = "connecting"
    STATE_OPEN = "open"
    STATE_CLOSED = "closed"

    #: The API version of the gateway's path (``Versioning.uri``), ``None`` when it has none.
    api_version: str | None = None

    def __init__(
        self,
        *,
        scope: dict[str, Any],
        receive: Callable[[], Awaitable[dict[str, Any]]],
        send: Callable[[dict[str, Any]], Awaitable[None]],
        path_template: str,
        path_params: dict[str, str],
        app_state: Any = None,
        json_encoder: Any = None,
        connection: Any = None,
    ) -> None:
        self._scope = scope
        self._receive = receive
        self._send = send
        self._json_encoder = json_encoder
        self._state_code = self.STATE_CONNECTING
        self._path_template = path_template
        self._path_params = dict(path_params)
        #: ``{name}`` labels of a host-routed gateway (``HostParam``).
        self.host_params: dict[str, str] = {}
        self._headers = Headers(
            [(k.decode("latin-1"), v.decode("latin-1")) for k, v in scope.get("headers", [])]
        )
        self._query_string: bytes = scope.get("query_string", b"") or b""
        self._state = State()
        self._app_state = app_state
        # Subprotocol negotiation. A server can select one of the
        # client-offered protocols during ``accept()``; we track the
        # client list here for introspection.
        self._client_subprotocols: tuple[str, ...] = tuple(scope.get("subprotocols") or ())
        self._selected_subprotocol: str | None = None
        #: The subprotocol ``accept()`` selects when the caller names none (set by the runtime).
        self._negotiated_subprotocol: str | None = None
        #: Wire protocol and ``@emits`` table; the runtime binds the gateway's own.
        self._protocol: Any = _DEFAULT_PROTOCOL
        self._emits: EmitRegistry = EMPTY_EMITS
        #: Event name -> its validated arguments, for a gateway that dispatches events itself.
        self._event_arguments: dict[str, Any] | None = None
        #: The gateway's ``WsLimits``, for a protocol that reads messages past the frame loop.
        self._limits: Any = None
        #: Set by the runtime when the protocol's heartbeat is on; a peer ack sets it.
        self._heartbeat_ack: asyncio.Event | None = None
        #: ``True`` while the frame loop is inside a handler (it cannot read frames then).
        self._busy = False
        #: Serialises sends when frames are handled concurrently (the runtime sets it).
        self._send_lock: asyncio.Lock | None = None
        #: The task that ends the shared connection (:meth:`_drop`); kept so that it is not collected.
        self._dropping: asyncio.Task[None] | None = None
        #: Counts the messages sent, see ``_TURN``.
        self._sends = 0
        self._connection_id: str | None = None
        #: Cleanups run once after ``@on_disconnect``, by owner; ``None`` once they ran.
        self._close_hooks: dict[Any, Callable[[], Awaitable[None]]] | None = {}
        #: Frames queued by ``lauren.channels``; flushed once the handshake completes.
        self._outbox: Any = None
        #: Cancels the runtime's frame loop while it waits for a frame (see :meth:`_abort`).
        self._read_scope: Any = None
        #: ``(code, reason)`` once the app asked the frame loop to end (see :meth:`_end`).
        self._ending: tuple[int, str] | None = None
        #: Called when the server starts to end the connection (:meth:`_end`, :meth:`close`).
        self._on_ending: Callable[[], None] | None = None
        #: The peer went away, or stopped answering heartbeats; the server did not decide to close.
        self._lost = False
        #: Keeps what the client misses until it reconnects (``lauren._socketio_recovery.Recovery``).
        self._recovery: Any = None
        #: The connection this one is a part of, when several gateways share it.
        self._carrier: WebSocket | None = None
        #: The connection's ``WsConnectionContext`` (set by the runtime before ``@on_connect``).
        self._context: Any = None
        # Close code + reason are filled in by :meth:`close` or by
        # handling of the ``websocket.disconnect`` message.
        self.close_code: int | None = None
        self.close_reason: str = ""
        # URL model, resolved once by the app (trusted proxies applied); a
        # WebSocket built from a bare scope reads it from the scope.
        if connection is not None:
            self._client: tuple[str, int | None] | None = connection.client
            self._scheme: str = connection.scheme
            self._root_path: str = connection.root_path
            self._authority: str | None = connection.authority
            self._urls: Any = connection.urls
        else:
            client = scope.get("client")
            self._client = (client[0], client[1]) if client else None
            self._scheme = scope.get("scheme") or "ws"
            self._root_path = scope.get("root_path") or ""
            self._authority = None
            self._urls = None

    # -- Introspection ----------------------------------------------------

    @property
    def path(self) -> str:
        return self._scope.get("path", "")

    @property
    def path_template(self) -> str:
        return self._path_template

    @property
    def client(self) -> ClientInfo:
        """The client's address — a trusted proxy's client when ``ProxyConfig`` applies."""
        client = self._client
        return ClientInfo(client[0], client[1]) if client else ClientInfo(None, None)

    @property
    def scheme(self) -> str:
        """``"ws"`` or ``"wss"``."""
        return self._scheme

    @property
    def root_path(self) -> str:
        """The public path prefix in front of ``path`` (mounts, ``root_path=``, a trusted proxy)."""
        return self._root_path

    def _host_port(self) -> tuple[str, int | None]:
        value = (
            self._authority
            if self._authority is not None
            else self._headers.get("host") or self._headers.get(":authority")
        )
        if value:
            parsed = parse_authority(value.strip())
            if parsed is not None:
                return parsed
        server = self._scope.get("server") or (None, None)
        host = server[0]
        if not host:
            return "", None
        return (f"[{host}]" if ":" in host else host), server[1]

    @property
    def host(self) -> str:
        """The host the client addressed (see :attr:`lauren.types.Request.host`)."""
        return self._host_port()[0]

    @property
    def port(self) -> int:
        """The port the client addressed (the scheme's default when the host names none)."""
        port = self._host_port()[1]
        return port if port is not None else DEFAULT_PORTS.get(self._scheme, 80)

    def _url_parts(self) -> tuple[str, str, int, str, Any]:
        return self._scheme, self.host, self.port, self._root_path, self._urls

    @property
    def path_params(self) -> dict[str, str]:
        return self._path_params

    @property
    def headers(self) -> Headers:
        return self._headers

    @property
    def query_string(self) -> bytes:
        return self._query_string

    @property
    def state(self) -> State:
        return self._state

    @property
    def app_state(self) -> Any:
        return self._app_state

    @property
    def client_subprotocols(self) -> tuple[str, ...]:
        return self._client_subprotocols

    @property
    def subprotocol(self) -> str | None:
        return self._selected_subprotocol

    @property
    def connection_id(self) -> str:
        """A random id, unique to this connection and stable for its lifetime."""
        if self._connection_id is None:
            self._connection_id = uuid.uuid4().hex
        return self._connection_id

    @property
    def connected(self) -> bool:
        return self._state_code == self.STATE_OPEN

    @property
    def connection_state(self) -> str:
        return self._state_code

    # -- Handshake --------------------------------------------------------

    async def accept(
        self,
        *,
        subprotocol: str | None = None,
        headers: list[tuple[str, str]] | None = None,
    ) -> None:
        """Complete the WebSocket handshake.

        lauren's runtime calls this for you if ``@on_connect`` returns
        normally — controllers therefore only need to call it explicitly
        when they want to reject the connection or negotiate a specific
        subprotocol before any application logic runs.
        """
        if self._state_code != self.STATE_CONNECTING:
            raise WebSocketError(f"cannot accept(): connection is in state {self._state_code!r}")
        msg: dict[str, Any] = {"type": "websocket.accept"}
        if subprotocol is None:
            subprotocol = self._negotiated_subprotocol
        accept_headers = MutableHeaders(headers).raw() if headers else []
        if subprotocol is not None:
            check_field("sec-websocket-protocol", subprotocol)
            msg["subprotocol"] = subprotocol
            self._selected_subprotocol = subprotocol
        if headers:
            msg["headers"] = [(k.encode("latin-1"), v.encode("latin-1")) for k, v in accept_headers]
        await self._send(msg)
        # The first message from the peer after accept is the
        # ``websocket.connect`` frame, which our runtime has already
        # awaited before calling user hooks. Mark the socket open.
        self._state_code = self.STATE_OPEN
        # Handshake frames of the gateway's wire protocol (Engine.IO ``OPEN``),
        # sent whether the runtime or ``@on_connect`` accepted.
        await self._protocol.on_open(self)
        if self._outbox is not None:
            self._outbox.kick()

    # -- Reception --------------------------------------------------------

    async def receive(self) -> dict[str, Any]:
        """Pull the next raw ASGI message from the peer.

        Handles the ``websocket.disconnect`` message by raising
        :class:`WebSocketDisconnect`, so callers that loop with
        ``while True: await ws.receive()`` automatically terminate on
        peer close.
        """
        if self._state_code == self.STATE_CLOSED:
            raise WebSocketDisconnect(
                "connection is already closed",
                close_code=self.close_code or 1006,
            )
        msg = await self._receive()
        mtype = msg.get("type")
        if mtype == "websocket.disconnect":
            code = msg.get("code", 1005)
            self._lost = True
            self._state_code = self.STATE_CLOSED
            self.close_code = code
            raise WebSocketDisconnect(f"peer closed: {code}", close_code=code)
        return msg

    async def receive_text(self) -> str:
        """Await the next text frame, returning its string payload."""
        msg = await self.receive()
        if msg.get("type") != "websocket.receive":
            raise WebSocketError(f"unexpected message type {msg.get('type')!r}")
        if "text" not in msg or msg["text"] is None:
            raise WebSocketError(
                "expected text frame, got binary",
                close_code=1003,
            )
        return msg["text"]

    async def receive_bytes(self) -> bytes:
        """Await the next binary frame."""
        msg = await self.receive()
        if msg.get("type") != "websocket.receive":
            raise WebSocketError(f"unexpected message type {msg.get('type')!r}")
        if "bytes" not in msg or msg["bytes"] is None:
            raise WebSocketError(
                "expected binary frame, got text",
                close_code=1003,
            )
        return msg["bytes"]

    async def receive_json(self) -> Any:
        """Await the next text frame and JSON-decode it."""
        text = await self.receive_text()
        try:
            return _jsonlib.loads(text)
        except _jsonlib.JSONDecodeError as e:
            raise WebSocketValidationError(
                f"invalid JSON frame: {e}",
                detail={"fragment": text[:120]},
            ) from e

    # -- Emission ---------------------------------------------------------

    async def send_text(self, data: str) -> None:
        self._ensure_open("send_text")
        await self._send_message({"type": "websocket.send", "text": data})

    async def send_bytes(self, data: bytes) -> None:
        self._ensure_open("send_bytes")
        await self._send_message({"type": "websocket.send", "bytes": data})

    async def send_json(self, data: Any) -> None:
        """Serialize ``data`` and send it as a text frame.

        Handles Pydantic models (``model_dump(mode="json")``),
        dataclasses, and standard JSON types via a permissive default
        handler so rich domain objects can be sent without manual
        coercion.
        """
        self._ensure_open("send_json")
        payload = _encode_json(data, encoder=self._json_encoder)
        await self._send_message({"type": "websocket.send", "text": payload})

    async def _send_message(self, message: dict[str, Any]) -> None:
        """Hand one ASGI message to the server; one at a time when frames run concurrently."""
        lock = self._send_lock
        if lock is None:
            await self._send(message)
        else:
            async with lock:
                await self._send(message)
        self._sends += 1
        if not self._sends % _TURN:
            await asyncio.sleep(0)

    def _encode_json(self, data: Any) -> str:
        """The app's JSON encoder as ``data -> str`` (what protocols encode frames with)."""
        return _encode_json(data, encoder=self._json_encoder)

    async def send_frame(self, frame: str | bytes | BinaryPacket) -> None:
        """Send an encoded protocol frame: text as a text frame, bytes as a binary one."""
        if isinstance(frame, str):
            # What ``send_text`` does, without its layers: a broadcast runs this for every member.
            if self._state_code != self.STATE_OPEN:
                self._ensure_open("send_text")
            wire = self
            if self._carrier is not None:
                recovery = self._recovery
                if recovery is not None and not recovery.ended and recovery.is_event(frame):
                    await recovery.send(frame)
                    return
                wire = self._carrier
                if wire._state_code != wire.STATE_OPEN:
                    wire._ensure_open("send_text")
            lock = wire._send_lock
            if lock is None:
                await wire._send({"type": "websocket.send", "text": frame})
            else:
                await lock.acquire()
                try:
                    await wire._send({"type": "websocket.send", "text": frame})
                finally:
                    lock.release()
            wire._sends += 1
            if not wire._sends % _TURN:
                await asyncio.sleep(0)
        elif isinstance(frame, bytes):
            await self.send_bytes(frame)
        else:
            await self._send_packet(frame.text, frame.attachments)

    async def _send_packet(self, text: str, attachments: tuple[bytes, ...]) -> None:
        """Send a text frame and its attachments with no other frame in between.

        The send lock is held throughout, so heartbeats, error events and other sends wait
        too. Once the text frame is on its way the packet is finished even if the caller is
        cancelled: a client left waiting for an attachment would reject every later packet.
        """
        recovery = self._recovery
        if recovery is not None and not recovery.ended and recovery.is_event(text, attachments):
            await recovery.send(text, attachments)
            return
        self._ensure_open("emit")
        if self._carrier is not None:
            await self._carrier._send_packet(text, attachments)
            return
        lock = self._send_lock
        if lock is None:
            lock = self._send_lock = asyncio.Lock()
        await lock.acquire()
        try:
            self._ensure_open("emit")
        except BaseException:
            lock.release()
            raise

        async def send_all() -> None:
            await self._send({"type": "websocket.send", "text": text})
            for attachment in attachments:
                await self._send({"type": "websocket.send", "bytes": attachment})

        def finished(task: asyncio.Task[None]) -> None:
            lock.release()
            if not task.cancelled():
                task.exception()  # retrieved here in case the caller was cancelled

        sending = start_task(send_all())
        if sending.done():  # the server took everything at once
            lock.release()
            sending.result()
            return
        sending.add_done_callback(finished)
        await asyncio.shield(sending)

    async def emit(self, event: Any, data: Any = _NO_DATA) -> None:
        """Push a server-to-client event through the gateway's wire protocol.

        ``await ws.emit(TokenUsage(...))`` sends the event ``@emits`` registered
        for the object's type; ``await ws.emit("balance_changed", {...})``
        names the event explicitly (declared payloads are validated when the
        gateway validates outbound events; an undeclared name is refused under
        ``strict_events=True``). The frame is encoded exactly like a reply
        (``{"event", "data"}`` for the default protocol).
        """
        registry = self._emits
        if isinstance(event, str):
            name = event
            payload = None if data is _NO_DATA else data
            declared = registry.declared.get(name)
            if declared is None and registry.strict:
                raise WebSocketError(
                    f"event {name!r} is not declared with @emits and the gateway uses strict_events=True",
                    detail={"event": name, "declared": sorted(registry.declared)},
                )
        else:
            if data is not _NO_DATA:
                raise TypeError(
                    "ws.emit(obj) takes no data argument; use ws.emit('event', data) for that form"
                )
            name = next(
                (registry.types[klass] for klass in type(event).__mro__ if klass in registry.types),
                "",
            )
            if not name:
                raise WebSocketError(
                    f"no @emits declaration for {type(event).__qualname__}; declare it on the gateway "
                    "with @emits(Model, event='name') or call ws.emit('name', data)",
                    detail={"type": type(event).__qualname__, "declared": sorted(registry.declared)},
                )
            payload = event
            declared = registry.declared[name]
        if registry.validate and declared is not None:
            _check_outbound(registry, declared, name, payload)
        await self.send_frame(self._protocol.encode_event(name, payload, encode=self._encode_json))

    # -- Termination ------------------------------------------------------

    async def close(self, code: int = 1000, reason: str = "") -> None:
        """Initiate a server-side close.

        Idempotent: calling :meth:`close` after the connection has
        already terminated is a no-op, also when the client left and the
        server has yet to read that. The close code / reason are
        preserved on the instance for ``@on_disconnect`` hooks.
        """
        if self._state_code == self.STATE_CLOSED:
            return
        self.close_code = code
        self.close_reason = reason
        if self._on_ending is not None:
            self._on_ending()
        try:
            await self._send_message(
                {
                    "type": "websocket.close",
                    "code": code,
                    "reason": reason,
                }
            )
        except OSError:  # what ASGI servers raise when the client is gone
            logging.getLogger("lauren").debug("WebSocket already gone when closing it", exc_info=True)
        finally:
            self._state_code = self.STATE_CLOSED

    def _end(self, code: int, reason: str) -> None:
        """Ask the frame loop to close the connection: now, or after the frame it is handling."""
        if self._ending is None:
            self._ending = (code, reason)
        if self._on_ending is not None:
            self._on_ending()
        if self._read_scope is not None and not self._busy:
            self._read_scope.cancel()

    async def _abort(self, code: int, reason: str) -> None:
        """Close a connection whose peer may not be reading, from outside its frame loop.

        See :meth:`_hang_up`. The frame loop stops waiting for the peer.
        """
        if self._state_code == self.STATE_CLOSED:
            return
        try:
            await self._hang_up(code, reason)
        finally:
            if self._read_scope is not None and not self._busy:
                self._read_scope.cancel()

    async def _hang_up(self, code: int, reason: str = "") -> None:
        """:meth:`close` for a peer that may not be reading.

        The close frame gets one second to go out. Then the connection counts as closed and lost,
        and is dropped (:meth:`_drop`).
        """
        if self._state_code == self.STATE_CLOSED:
            return
        try:
            async with asyncio.timeout(_CLOSE_TIMEOUT):
                await self.close(code, reason)
        except TimeoutError:
            self._drop()
        except Exception:
            pass  # the transport is gone; the state below is what counts
        finally:
            self._state_code = self.STATE_CLOSED

    def _drop(self) -> None:
        """End a connection that takes nothing, and whatever still waits for it to do so."""
        loop = asyncio.get_running_loop()
        # With a server whose connection cannot be ended, a handler that sends would wait on.
        loop.call_later(_CLOSE_TIMEOUT, self._release_handler)
        self._lost = True
        wire = self._carrier
        if wire is not None:  # the client gets a close frame, if it takes one
            wire._lost = True
            code = 1011 if self.close_code is None else self.close_code
            self._dropping = loop.create_task(wire._abort(code, self.close_reason))
            return
        drop_connection(self._send)

    def _stalled(self) -> None:
        """The client took nothing for the app's ``send_timeout``; its connection was dropped."""
        self._lost = True
        if self._state_code != self.STATE_CLOSED:
            self._state_code = self.STATE_CLOSED
            self.close_code, self.close_reason = 1013, "send_timeout"
            if self._on_ending is not None:
                self._on_ending()
        if self._read_scope is not None and not self._busy:
            self._read_scope.cancel()

    @property
    def _stuck(self) -> bool:
        """The connection was dropped, and a send still waits for it."""
        wire = self._carrier or self
        return wire._lost and wire._send_lock is not None and wire._send_lock.locked()

    def _release_handler(self) -> None:
        if self._read_scope is not None and self._stuck:
            self._read_scope.cancel()

    # -- Internal ---------------------------------------------------------

    def _add_close_hook(self, owner: Any, hook: Callable[[], Awaitable[None]]) -> bool:
        """Run ``hook`` once after ``@on_disconnect``, however the connection ends.

        One hook per ``owner``; returns ``False`` when the hooks already ran. An
        owner writes to the socket from other tasks, so sends are serialised
        from here on.
        """
        if self._close_hooks is None:
            return False
        if self._send_lock is None:
            self._send_lock = asyncio.Lock()
        self._close_hooks.setdefault(owner, hook)
        return True

    async def _run_close_hooks(self) -> None:
        hooks, self._close_hooks = self._close_hooks, None
        interrupted: asyncio.CancelledError | None = None
        for hook in (hooks or {}).values():
            try:
                await hook()
            except asyncio.CancelledError as exc:
                interrupted = exc  # the remaining owners must still let go of the socket
            except Exception:
                logging.getLogger("lauren").exception("Error while releasing a closed WebSocket")
        if interrupted is not None:
            raise interrupted

    def _ensure_open(self, op: str) -> None:
        if self._state_code != self.STATE_OPEN:
            raise WebSocketError(
                f"cannot {op}(): connection is in state {self._state_code!r}",
                close_code=1011,
            )


def _check_outbound(registry: EmitRegistry, declared: WsEmitMeta, event: str, payload: Any) -> None:
    """Fail when ``payload`` is not what ``@emits`` declared for ``event``."""
    if isinstance(declared.model, type) and isinstance(payload, declared.model):
        return
    validator = registry.validators.get(event)
    if validator is None:
        return
    from ._schema._issues import ValidationFailed

    try:
        validator.validate(payload)
    except ValidationFailed as failure:
        raise WebSocketValidationError.from_issues(
            failure.issues,
            event=event,
            message=f"outbound payload for event {event!r} does not match its declared type",
        ) from failure


def _encode_json(data: Any, encoder: Any = None) -> str:
    """JSON-encode ``data`` using the configured encoder.

    Falls back to the process-wide active encoder when *encoder* is ``None``.
    """
    if encoder is None:
        from .serialization import get_active_encoder  # noqa: PLC0415

        encoder = get_active_encoder()
    text: str = encoder.encode_compact(data).decode("utf-8")
    return text


# ---------------------------------------------------------------------------
# BroadcastGroup — room-scoped fan-out primitive
# ---------------------------------------------------------------------------


class HasWebSocket(Protocol):
    """What stands for a :class:`WebSocket` in groups and channels, such as a ``SocketIOConnection``."""

    @property
    def websocket(self) -> WebSocket: ...


#: A connection where a group or ``Channels`` takes one.
AnyWebSocket = WebSocket | HasWebSocket


class BroadcastGroup:
    """A named set of :class:`WebSocket` connections.

    Rooms (chat, presence, realtime dashboards) compose out of
    :class:`BroadcastGroup` instances keyed by opaque group names.
    Because the registry is a plain dict keyed by string, groups are
    auto-created on first reference — no extra ceremony.

    Usage::

        @ws_controller("/chat/{room_id}")
        class ChatGateway:
            def __init__(self, rooms: BroadcastGroup) -> None:
                self._rooms = rooms

            @on_connect
            async def joined(self, ws: WebSocket) -> None:
                rid = ws.path_params["room_id"]
                await self._rooms.subscribe(rid, ws)

    An app with a WebSocket gateway gets one shared :class:`BroadcastGroup` to
    inject; bind your own with ``@injectable(provides=[BroadcastGroup])`` or
    ``use_value`` to replace it. A connection leaves its groups when it closes.

    Groups live in one process. Import ``ChannelsModule`` (:mod:`lauren.channels`)
    and the injected :class:`BroadcastGroup` reaches every worker with no change
    to the code using it; slow clients then no longer hold up a broadcast.
    """

    #: Seconds a client may take for one message of :meth:`broadcast` or :meth:`emit`. One that has
    #: not taken it by then is disconnected (1013); until then the caller waits for it. ``None``
    #: waits without a limit: any client can then hold up those who write to its group.
    send_timeout: float | None = 20.0

    def __init__(self) -> None:
        # ``_members[name]`` is a set of live WebSocket objects. We use
        # ``set`` (identity-hashed) rather than a list so unsubscribe is
        # O(1) and double-subscribe is naturally idempotent.
        self._members: dict[str, set[WebSocket]] = {}
        #: The groups of each member, so a disconnect does not scan every group.
        self._joined: dict[WebSocket, set[str]] = {}
        #: Members that lost their connection and may come back to their groups.
        self._away: dict[str, set[WebSocket]] = {}
        self._lock = asyncio.Lock()

    # -- Membership -------------------------------------------------------

    async def subscribe(self, group: str, ws: AnyWebSocket) -> None:
        """Add ``ws`` to ``group``. Idempotent; a no-op once ``ws`` has disconnected.

        Here and in the other methods, ``ws`` may be a ``SocketIOConnection``.

        A member may subscribe before it is accepted. It gets what is sent after ``accept()``.
        """
        socket: WebSocket = socket_of(ws)
        async with self._lock:
            add_hook = getattr(socket, "_add_close_hook", None)
            if add_hook is not None and not add_hook(
                self,
                lambda: (
                    self.unsubscribe_all(socket) if socket._recovery is None else self._disconnected(socket)
                ),
            ):
                return
            self._members.setdefault(group, set()).add(socket)
            self._joined.setdefault(socket, set()).add(group)

    def _discard(self, group: str, ws: WebSocket) -> None:
        """Remove one membership (the lock is held); empty groups disappear."""
        joined = self._joined.get(ws)
        if joined is not None:
            joined.discard(group)
            if not joined:
                del self._joined[ws]
        bucket = self._members.get(group)
        if bucket is not None:
            bucket.discard(ws)
            if not bucket:
                del self._members[group]

    async def unsubscribe(self, group: str, ws: AnyWebSocket) -> None:
        """Remove ``ws`` from ``group``. Safe to call if not a member."""
        socket: WebSocket = socket_of(ws)
        async with self._lock:
            self._discard(group, socket)

    async def unsubscribe_all(self, ws: AnyWebSocket) -> None:
        """Remove ``ws`` from every group it's a member of.

        Called automatically after ``@on_disconnect``; call it yourself only to
        leave every group while staying connected, or to announce a departure to
        the remaining members from ``@on_disconnect``.
        """
        socket: WebSocket = socket_of(ws)
        async with self._lock:
            for group in tuple(self._joined.get(socket, ())):
                self._discard(group, socket)

    async def _disconnected(self, ws: WebSocket) -> None:
        """Close hook of a member: it leaves its groups, or keeps its places while it may come back."""
        recovery = ws._recovery
        if not recovery.away:
            await self.unsubscribe_all(ws)
            return
        async with self._lock:
            groups = tuple(self._joined.get(ws, ()))
            for group in groups:
                self._discard(group, ws)
                self._away.setdefault(group, set()).add(ws)
        if groups:
            recovery.parked.append(_ParkedGroups(self, ws, groups))

    def _drop_away(self, group: str, ws: WebSocket) -> None:
        bucket = self._away.get(group)
        if bucket is not None:
            bucket.discard(ws)
            if not bucket:
                del self._away[group]

    # -- Fan-out ----------------------------------------------------------

    async def broadcast(
        self,
        group: str,
        message: Any,
        *,
        as_bytes: bool = False,
        exclude: AnyWebSocket | None = None,
    ) -> int:
        """Deliver ``message`` to every subscriber of ``group``.

        Returns the count of frames actually sent — callers can use it
        for basic observability. Dead connections (those whose send
        raises) are detected and removed from the group automatically
        so broadcast storms don't repeat doomed sends.

        All members are sent to at the same time. The call returns when each has taken the
        message, or after :attr:`send_timeout` seconds: who has not is disconnected.

        A message that cannot be encoded raises before anybody gets it,
        and nobody leaves the group.

        ``exclude`` lets a broadcaster skip echoing the message back to
        the original sender, the common pattern for chat UIs.

        A Socket.IO member receives ``message`` as the argument of a ``"message"``
        event; :meth:`emit` names the event. Text that already is a Socket.IO packet
        (``'42["news",1]'``) is sent as it is.
        """
        if as_bytes and not isinstance(message, (bytes, bytearray)):
            raise TypeError("as_bytes=True requires bytes or bytearray")
        targets, away = await self._receivers(group, exclude)
        # Everything is encoded before anything is sent, so an error is the caller's and a
        # failure to send is the socket's. One frame per wire protocol and encoder.
        members = [*targets, *away]
        frames: list[Any] = []
        known: dict[tuple[int, int], Any] = {}
        texts: dict[int, str] = {}
        protocol = encoder = frame = None
        for ws in members:
            last = protocol, encoder
            protocol, encoder = getattr(ws, "_protocol", None), getattr(ws, "_json_encoder", None)
            if not frames or protocol is not last[0] or encoder is not last[1]:
                key = id(protocol), id(encoder)
                if key not in known:
                    known[key] = self._frame_for(ws, protocol, message, as_bytes, texts)
                frame = known[key]
            frames.append(frame)
        return await self._deliver(group, targets, away, frames, message)

    @staticmethod
    async def _send_to(ws: WebSocket, frame: Any, message: Any = None) -> bool | None:
        """Send one member its frame: ``True`` when it went out, ``None`` when the member is dead."""
        try:
            if isinstance(frame, bytes):
                await ws.send_bytes(frame)
            elif frame is not None:
                await ws.send_frame(frame)
            elif isinstance(message, str):
                await ws.send_text(message)
            else:
                await ws.send_json(message)
            return True
        except Exception:
            if getattr(ws, "_state_code", None) == WebSocket.STATE_CONNECTING:
                return False  # not accepted yet, so not dead either
            recovery = getattr(ws, "_recovery", None)
            if recovery is not None and await recovery.send_late(frame):
                return False  # its client gets the message when it is back
            return None  # likely a closed socket

    @staticmethod
    async def _keep_for(ws: WebSocket, frame: Any) -> bool | None:
        await ws._recovery.send_late(frame)
        return False

    async def _deliver(
        self,
        group: str,
        targets: list[WebSocket],
        away: list[WebSocket],
        frames: list[Any],
        message: Any = None,
    ) -> int:
        """Send to all members at once; returns how many took the message in time.

        ``frames`` are those of ``targets``, then those of ``away``. A member that takes nothing
        holds up neither the others nor, beyond ``send_timeout``, the caller. The lock of each
        connection keeps its messages in order.
        """
        sent = 0
        dead: list[WebSocket] = []
        waiting: dict[asyncio.Task[bool | None], WebSocket] = {}
        for index, (ws, frame) in enumerate(zip([*targets, *away], frames)):
            late = index >= len(targets)
            task = start_task(self._keep_for(ws, frame) if late else self._send_to(ws, frame, message))
            if not task.done():
                waiting[task] = ws
            elif task.result():
                sent += 1
            elif task.result() is None:
                dead.append(ws)
        if waiting:
            try:
                done, stalled = await asyncio.wait(waiting, timeout=self.send_timeout)
                for task in done:
                    if task.result():
                        sent += 1
                    elif task.result() is None:
                        dead.append(waiting[task])
                if stalled:
                    dead += await self._disconnect([waiting[task] for task in stalled])
            finally:
                for task in waiting:
                    task.cancel()  # what the caller no longer waits for is not sent
        await self._evict(group, dead)
        return sent

    async def _disconnect(self, stalled: list[WebSocket]) -> list[WebSocket]:
        """Drop members that take nothing; returns those who cannot come back to their groups."""
        logging.getLogger("lauren").warning(
            "disconnecting %d WebSocket client(s): a broadcast was not taken within %ss",
            len(stalled),
            self.send_timeout,
        )
        wires: dict[int, Any] = {}
        for ws in stalled:
            recovery = getattr(ws, "_recovery", None)
            wire = recovery.transport if recovery is not None else getattr(ws, "_carrier", None) or ws
            if hasattr(wire, "_abort"):  # else a stand-in for a ``WebSocket``
                wires[id(wire)] = wire
        if wires:
            # Tasks of their own: the caller may be cancelled, or be a handler of such a connection.
            loop = asyncio.get_running_loop()
            context = contextvars.Context
            await asyncio.wait(
                [
                    loop.create_task(wire._abort(1013, "slow_consumer"), context=context())
                    for wire in wires.values()
                ]
            )
        gone = []
        for ws in stalled:
            recovery = getattr(ws, "_recovery", None)
            if recovery is None or not recovery.away:
                gone.append(ws)
        return gone

    @staticmethod
    def _frame_for(ws: WebSocket, protocol: Any, message: Any, as_bytes: bool, texts: dict[int, str]) -> Any:
        """What ``broadcast`` sends to ``ws`` and those with the same protocol and encoder.

        ``texts`` holds the JSON of ``message`` by encoder. ``None`` for a stand-in for a
        ``WebSocket``, which encodes the message itself.
        """
        if as_bytes:
            return bytes(message)
        if protocol is None:
            return None
        text, is_json = message, not isinstance(message, str)
        if is_json:
            encoder = id(ws._json_encoder)
            if encoder not in texts:
                texts[encoder] = ws._encode_json(message)
            text = texts[encoder]
        wrap = getattr(protocol, "encode_unnamed", None)
        return text if wrap is None else wrap(text, is_json=is_json)

    async def emit(self, group: str, event: str, *args: Any, exclude: AnyWebSocket | None = None) -> int:
        """Send ``event`` with ``args`` to every subscriber of ``group``; returns how many got it.

        Each member receives it in the format of its own gateway. A Socket.IO client's
        ``socket.on(event, (...args) => ...)`` is called, in the namespace the member is in;
        ``bytes``, ``bytearray`` and ``memoryview`` values, at any depth, arrive as binary.
        A plain WebSocket gets what ``ws.emit(event, data)`` sends, with several arguments as
        a list. JSON cannot carry binary values, so such an event raises
        :class:`WebSocketError` before anybody gets it when the group has a plain member.

        The arguments are encoded once, whatever the number of members.
        """
        check_event(event)
        targets, away = await self._receivers(group, exclude)
        members = [*targets, *away]
        if not members:
            return 0
        encode = members[0]._encode_json
        text, attachments = encode_args(args, encode)
        if attachments:
            refuse_binary(group, members, None)
        frames: dict[int, Any] = {}
        for ws in members:
            if id(ws._protocol) not in frames:
                frames[id(ws._protocol)] = encode_group_event(ws._protocol, event, text, attachments, encode)
        return await self._deliver(group, targets, away, [frames[id(ws._protocol)] for ws in members])

    async def _receivers(
        self, group: str, exclude: AnyWebSocket | None
    ) -> tuple[list[WebSocket], list[WebSocket]]:
        """The members, and those who are away but may come back."""
        exclude = socket_of(exclude)
        async with self._lock:
            targets = [ws for ws in self._members.get(group, ()) if ws is not exclude]
            away = [ws for ws in self._away.get(group, ()) if ws is not exclude] if self._away else []
        return targets, away

    async def _evict(self, group: str, dead: list[WebSocket]) -> None:
        if dead:
            async with self._lock:
                for ws in dead:
                    self._discard(group, ws)

    # -- Introspection ----------------------------------------------------

    def groups(self) -> list[str]:
        return list(self._members.keys())

    def members(self, group: str) -> list[WebSocket]:
        return list(self._members.get(group, ()))

    def member_count(self, group: str) -> int:
        return len(self._members.get(group, ()))


def socket_of(ws: Any) -> Any:
    """The ``WebSocket`` itself, or the one behind a ``SocketIOConnection``."""
    return getattr(ws, "websocket", ws)


def check_event(event: Any) -> None:
    if not isinstance(event, str) or not event or event.startswith("$"):
        raise ValueError(f"event must be a nonempty name not starting with '$', got {event!r}")


def refuse_binary(group: str, members: Iterable[WebSocket], exclude: Any) -> None:
    """Raise when a member could not get an event with binary values."""
    for ws in members:
        if ws is not exclude and not takes_binary_args(ws._protocol):
            raise WebSocketError(
                f"cannot emit binary values to {group!r}: it has plain WebSocket members, whose JSON "
                "frames cannot carry them; use separate groups, or encode the values as text",
                detail={"group": group, "reason": "binary_for_plain_member"},
            )


class _ParkedGroups:
    """The groups of a client that is away (see ``lauren._socketio_recovery.ParkedRooms``)."""

    def __init__(self, rooms: BroadcastGroup, ws: WebSocket, groups: tuple[str, ...]) -> None:
        self._rooms = rooms
        self._ws = ws
        self._groups = groups

    async def resume(self, ws: WebSocket) -> None:
        for group in self._groups:
            await self._rooms.subscribe(group, ws)
            # Never in neither set; in both, a broadcast would reach the client twice.
            self._rooms._drop_away(group, self._ws)

    def drop(self) -> None:
        for group in self._groups:
            self._rooms._drop_away(group, self._ws)


# ---------------------------------------------------------------------------
# Metadata helpers — used by the factory to discover gateways inside a
# compiled module graph.
# ---------------------------------------------------------------------------


def is_ws_controller(cls: type) -> bool:
    """Return True iff ``cls`` has its OWN :class:`WsControllerMeta`.

    Inherited metadata doesn't count — subclasses must re-decorate to
    qualify, matching the framework-wide inheritance rule.
    """
    return WS_CONTROLLER_META in cls.__dict__


def own_ws_controller_meta(cls: type) -> WsControllerMeta:
    """Return the class's OWN :class:`WsControllerMeta` or raise.

    Raises :class:`MetadataInheritanceError` if the class inherits the
    marker from a base but isn't re-decorated (the ambiguous case
    lauren rejects elsewhere for HTTP controllers).
    """
    own = cls.__dict__.get(WS_CONTROLLER_META)
    if own is not None:
        assert isinstance(own, WsControllerMeta)
        return own
    for base in cls.__mro__[1:]:
        if WS_CONTROLLER_META in base.__dict__:
            raise MetadataInheritanceError(
                f"{cls.__name__} inherits @ws_controller metadata from "
                f"{base.__name__} but is not itself decorated with "
                "@ws_controller. Decorate the subclass explicitly to opt "
                "in.",
                detail={
                    "class": cls.__name__,
                    "inherits_from": base.__name__,
                },
            )
    raise StartupError(
        f"{cls.__name__} is not a WebSocket controller (missing @ws_controller)",
        detail={"class": cls.__name__},
    )


def own_gateway_members(cls: type) -> dict[str, Any]:
    """Return ``cls``'s own attributes plus the hooks its :data:`WS_HOOK_PROVIDER` supplies.

    Startup and introspection only; the class itself is not modified.
    """
    members = dict(cls.__dict__)
    provider = members.get(WS_HOOK_PROVIDER)
    if provider is not None:
        members.update(provider.hooks)
    return members


def discover_ws_hooks(cls: type) -> dict[str, Any]:
    """Walk a gateway class and collect its connect/message/disconnect hooks.

    Returns a dict with keys ``on_connect``, ``on_disconnect``,
    ``on_error`` (function or None each), ``messages`` (list of
    ``(event, method, WsMessageMeta)`` tuples in deterministic order),
    and ``bindings`` (dict mapping each discovered hook to its binding
    style — one of ``"instance"``, ``"classmethod"``, ``"static"``).

    Walks the class's own ``__dict__`` (and then up the MRO) so
    ``@staticmethod`` / ``@classmethod`` descriptors aren't unwrapped
    before we can read their markers. Overrides in subclasses correctly
    shadow base-class definitions because the walk picks up the first
    definition it encounters; a subclass that overrides a hook without
    re-applying the decorator therefore drops the marker — consistent
    with the HTTP route rule.
    """
    from ._asgi import _unwrap_handler_descriptor  # local import: avoid cycle

    on_connect_fn: Any | None = None
    on_disconnect_fn: Any | None = None
    on_error_fn: Any | None = None
    messages: list[tuple[str, Any, WsMessageMeta]] = []
    bindings: dict[Any, str] = {}
    raw_descriptors: dict[Any, Any] = {}
    # Values: (unwrapped_fn, binding_tag, raw_descriptor)
    resolved: dict[str, tuple[Any, str, Any]] = {}
    for klass in cls.__mro__:
        for attr_name, raw in own_gateway_members(klass).items():
            if attr_name in resolved:
                continue
            fn, binding = _unwrap_handler_descriptor(raw)
            if fn is None:
                continue
            resolved[attr_name] = (fn, binding, raw)
    for _name, (fn, binding, raw) in resolved.items():
        if getattr(fn, WS_ON_CONNECT, False):
            on_connect_fn = fn
            bindings[fn] = binding
            raw_descriptors[fn] = raw
        if getattr(fn, WS_ON_DISCONNECT, False):
            on_disconnect_fn = fn
            bindings[fn] = binding
            raw_descriptors[fn] = raw
        if getattr(fn, WS_ON_ERROR, False):
            on_error_fn = fn
            bindings[fn] = binding
            raw_descriptors[fn] = raw
        metas: list[WsMessageMeta] = list(getattr(fn, WS_ON_MESSAGE, []) or [])
        if metas:
            bindings[fn] = binding
            raw_descriptors[fn] = raw
            for meta in metas:
                messages.append((meta.event, fn, meta))
    # Ordering: use the class's source definition order where available.
    # ``dir()`` sorts alphabetically; for deterministic routing we sort
    # by (event name, function qualname) to break ties reproducibly.
    messages.sort(key=lambda t: (t[0], getattr(t[1], "__qualname__", "")))
    return {
        "on_connect": on_connect_fn,
        "on_disconnect": on_disconnect_fn,
        "on_error": on_error_fn,
        "messages": messages,
        "bindings": bindings,
        "raw_descriptors": raw_descriptors,
    }


# ---------------------------------------------------------------------------
# Exports
# ---------------------------------------------------------------------------


def __getattr__(name: str) -> Any:
    """Serve the per-connection context types, which live in the runtime module."""
    if name in ("WsConnectionContext", "WsMessageContext", "WsUpgradeRequest"):
        from . import _ws_runtime

        return getattr(_ws_runtime, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    # Decorators
    "ws_controller",
    "on_connect",
    "on_disconnect",
    "on_message",
    "on_error",
    "emits",
    # Runtime
    "WebSocket",
    "BroadcastGroup",
    "AnyWebSocket",
    # Wire protocol, replies and limits
    "ControlFrame",
    "InboundFrame",
    "JsonEnvelopeProtocol",
    "RawTextProtocol",
    "WsConcurrency",
    "WsEmitMeta",
    "WsLimits",
    "WsShutdown",
    "WsProtocol",
    "WsReply",
    # Errors
    "WebSocketError",
    "WebSocketDisconnect",
    "WebSocketValidationError",
    "WebSocketRouteNotFoundError",
    # Metadata
    "WsControllerMeta",
    "WsMessageMeta",
    "WS_CONTROLLER_META",
    "WS_ROUTE_META",
    "WS_ON_CONNECT",
    "WS_ON_DISCONNECT",
    "WS_ON_MESSAGE",
    "WS_ON_ERROR",
    "WS_EMITS",
    # Metadata helpers
    "is_ws_controller",
    "own_ws_controller_meta",
    "discover_ws_hooks",
]

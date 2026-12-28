"""ASGI-level WebSocket runtime — gateway compilation + request dispatch.

This module is lauren's internal glue between the user-facing decorators
in :mod:`lauren.websockets` and the ASGI app produced by
:class:`lauren.LaurenFactory`. It owns three responsibilities:

1. **Gateway discovery** — walk the compiled module graph, pick every
   class that has its OWN :attr:`WS_CONTROLLER_META` marker (the
   framework-wide rule: no metadata inheritance), validate the
   ``@on_connect`` / ``@on_message`` / ``@on_disconnect`` hooks declared
   on that class, and produce an immutable :class:`CompiledGateway`
   record per gateway.

2. **Typed dispatch plan** — for every ``@on_message("x")`` we inspect
   the handler's signature once and build an :class:`Extraction` list
   that the request path replays without reflection. The ``body`` /
   ``Json[Model]`` extractor is special-cased to validate through a
   :class:`pydantic.TypeAdapter` so discriminated unions from
   :mod:`lauren.streaming` work out of the box.

3. **ASGI scope handling** — the HTTP runtime's ``__call__`` forwards
   ``websocket`` scopes to :func:`handle_websocket` here, which
   implements the full handshake → hook → dispatch → disconnect cycle.

Everything here is private; :mod:`lauren.websockets` exposes the user
surface (decorators, :class:`WebSocket`, :class:`BroadcastGroup`).
"""

from __future__ import annotations

import asyncio
import functools
import inspect as _inspect
import logging as _stdlib_logging
import time as _time
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Annotated, Any, Awaitable, Callable, Iterable, TypeVar, get_args, get_origin, overload

import anyio

from ._context import _CURRENT, RequestContext, ScopeRef
from ._eager import start_task
from ._stalled import LimitedSend
from ._di import DIContainer, INJECTABLE_META, InjectableMeta
from ._di._scope import finalize_scope
from ._metadata import _UNSET, MetadataKey, MetadataSetKey, merge_metadata_levels, own_metadata, read_metadata
from ._routing import RouteEntry, Router, raw_routing_path
from ._routing._compose import describe_conflict
from ._routing._converters import is_builtin_converter
from ._modules._routing import register_policy_providers
from .decorators import (
    USE_ENCODER,
    USE_EXCEPTION_HANDLERS,
    USE_GUARDS,
    USE_INTERCEPTORS,
    USE_MIDDLEWARES,
)
from .exceptions import (
    DecoratorUsageError,
    ExceptionHandlerConfigError,
    ForbiddenError,
    GuardConfigError,
    HTTPError,
    InterceptorConfigError,
    LaurenError,
    MetadataInheritanceError,
    MiddlewareConfigError,
    RouterConflictError,
    StartupError,
    UnresolvableParameterError,
)
from .extractors import (
    Extraction,
    _ParamSpec,
    FieldDescriptor,
    extract_parameter,
    parse_extractor_hint,
    prepare_state_extraction,
)
from ._json_rules import from_json
from .streaming import _build_adapter
from ._urls._url import UrlAccess
from ._wsproto import (
    DEFAULT_PROTOCOL,
    EMPTY_EMITS,
    RESERVED_EVENT_PREFIX,
    WS_EMITS,
    ControlFrame,
    EmitRegistry,
    InboundFrame,
    RateLimiter,
    WsConcurrency,
    WsEmitMeta,
    WsLimits,
    WsReply,
    check_protocol,
    negotiate_subprotocol,
)
from .signals import WebSocketClosed, WebSocketConnected, WebSocketMessageHandled
from .types import CallHandler, ExecutionContext, Headers, Scope as DScope
from .websockets import (
    WS_HOOK_PROVIDER,
    WebSocket,
    WebSocketDisconnect,
    WebSocketError,
    WebSocketValidationError,
    WS_CONTROLLER_META,
    WsControllerMeta,
    WsMessageMeta,
    discover_ws_hooks,
    is_ws_controller,
    own_ws_controller_meta,
)

from ._validation import is_pydantic_model as _is_pydantic_model  # noqa: F401

# NOTE: reflect._reader and reflect._composer are imported lazily (inside
# compile_gateways / handle_websocket) to avoid a circular import:
#   _ws_runtime → reflect._reader → reflect/__init__.py → reflect._context
#                                                        → _ws_runtime  ← cycle
# WsConnectionContext and WsUpgradeRequest are defined HERE (below) so that
# reflect._context can import them from this module without triggering the cycle.


# ---------------------------------------------------------------------------
# WebSocket connection context — passed to guards and interceptors.
# ---------------------------------------------------------------------------


_V = TypeVar("_V")


@dataclass(frozen=True, slots=True)
class WsConnectionInfo:
    """The URL model of one WebSocket connection, resolved once by ``LaurenApp``.

    ``client`` / ``scheme`` / ``authority`` / ``root_path`` already reflect a
    trusted proxy (``ProxyConfig``); ``authority`` is ``None`` when the
    ``Host`` header applies.
    """

    client: tuple[str, int | None] | None
    scheme: str = "ws"
    root_path: str = ""
    authority: str | None = None
    urls: Any = None


@dataclass(frozen=True, slots=True)
class WsUpgradeRequest(UrlAccess):
    """Read-only view of the HTTP upgrade request that opened a WS connection.

    Mirrors the fields that guards most commonly access so that the same
    guard class works on both ``@controller`` (HTTP) and ``@ws_controller``
    (WebSocket) via duck-typing::

        async def can_activate(self, ctx) -> bool:
            return ctx.request.headers.get("x-api-key") == "valid"

    WS upgrades have no body, so ``body()``, ``text()``, ``json()``, and
    ``stream()`` are intentionally absent. ``state`` is the connection's
    :class:`~lauren.types.State` (``ws.state``), so a guard writing
    ``ctx.request.state[CurrentUser] = user`` works on both transports.
    ``stream()`` are intentionally absent. ``client`` is the ``(host,
    port)`` pair (a trusted proxy's client when ``ProxyConfig`` applies);
    ``scheme`` (``"ws"`` / ``"wss"``), ``host``, ``port``, ``root_path``,
    ``base_url`` and ``url_for`` / ``url_path_for`` / ``ws_url_for`` match the
    HTTP :class:`~lauren.types.Request`.
    """

    headers: Any  # lauren.types.Headers — case-insensitive
    path: str
    path_params: dict[str, str]
    query_string: str = ""
    client: Any | None = None  # (host, port) tuple or None
    method: str = "GET"  # WS upgrades are always GET requests
    state: Any = None  # lauren.types.State — the connection's ``ws.state``
    app_state: Any = None  # lauren.types.AppState — the application state
    scheme: str = "ws"
    host: str = ""
    port: int = 80
    root_path: str = ""
    _urls: Any = field(default=None, repr=False, compare=False)
    _lauren_raw_path: str | None = field(default=None, repr=False, compare=False)
    host_params: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))

    def _url_parts(self) -> tuple[str, str, int, str, Any]:
        return self.scheme, self.host, self.port, self.root_path, self._urls


@dataclass(frozen=True, slots=True)
class WsConnectionContext:
    """Context object passed to guards and interceptors during a WS connection.

    Mirrors :class:`~lauren.types.ExecutionContext` so that the same guard
    works on both ``@controller`` (HTTP) and ``@ws_controller`` (WebSocket)::

        # Works for HTTP (ctx is ExecutionContext) and WS (ctx is WsConnectionContext).
        async def can_activate(self, ctx) -> bool:
            return ctx.request.headers.get("x-api-key") == "valid"

    The ``connection`` field gives guards direct access to the live
    :class:`WebSocket` object.  Guards that call ``await ctx.connection.close(code)``
    before returning ``False`` send a custom close reason; Lauren will *not*
    send a second close frame.
    """

    request: WsUpgradeRequest
    """Read-only upgrade request data (headers, path, etc.)."""

    connection: Any
    """The live :class:`WebSocket` object for this connection."""

    handler_class: type | None = None
    """The ``@ws_controller`` class handling this connection."""

    handler_func: Any | None = None
    """Always ``None`` during the connection-level check; present for
    protocol symmetry with :class:`~lauren.types.ExecutionContext`."""

    route_template: str | None = None
    """Matched path template, e.g. ``"/chat/{room_id}"``."""

    metadata: Mapping[str, Any] = field(default_factory=dict)
    """The gateway's ``@set_metadata`` / typed-key values (read-only, compiled at startup)."""

    request_context: Any = None
    """The connection's :class:`~lauren.RequestContext` (for a frame: that frame's child context)."""

    @overload
    def get_metadata(self, key: MetadataSetKey[_V]) -> tuple[_V, ...]: ...
    @overload
    def get_metadata(self, key: MetadataKey[_V]) -> _V: ...
    @overload
    def get_metadata(self, key: str, default: Any = None) -> Any: ...
    def get_metadata(self, key: Any, default: Any = _UNSET) -> Any:
        """Read metadata: a typed key returns its typed value (or its default); a string reads raw."""
        return read_metadata(self.metadata, key, default)

    @property
    def api_version(self) -> str | None:
        """The API version of the gateway (``Versioning.uri``), ``None`` when it has none."""
        return getattr(self.connection, "api_version", None)


@dataclass(frozen=True, slots=True)
class WsMessageContext(WsConnectionContext):
    """Context passed to method-level guards and interceptors for one inbound frame.

    Extends :class:`WsConnectionContext` with the frame's ``event`` and its
    validated ``payload``, and populates ``handler_func`` with the
    ``@on_message`` handler about to run. ``metadata`` merges the gateway's
    ``@set_metadata`` with the handler's own (the handler wins), mirroring
    HTTP routes. Guards written for :class:`WsConnectionContext` or
    :class:`~lauren.types.ExecutionContext` keep working unchanged::

        async def can_activate(self, ctx) -> bool:
            if isinstance(ctx, WsMessageContext) and ctx.event.startswith("admin."):
                return ctx.connection.state.get("role") == "admin"
            return True
    """

    event: str = ""
    """The frame's event name (``"__binary__"`` for binary frames)."""

    payload: Any = None
    """The validated payload the handler will receive (raw ``bytes`` for binary frames)."""


# ---------------------------------------------------------------------------
# Compiled dispatch records. Produced once at startup; consulted at every
# frame. Immutable so the hot path stays free of locks and reflection.
# ---------------------------------------------------------------------------


#: Wildcard event name that catches any text frame without a dedicated
#: handler. Declared as a constant so ``WildcardMessage`` isn't a magic
#: string scattered across the dispatch logic.
WILDCARD_EVENT = "*"

#: Special event name for raw binary frames. A handler
#: ``@on_message("__binary__")`` receives the ``bytes`` payload directly
#: without JSON decoding.
BINARY_EVENT = "__binary__"


@dataclass
class CompiledMessage:
    """Per-event dispatch plan."""

    event: str
    handler_fn: Callable[..., Any]
    extractions: tuple[Extraction, ...]
    message_meta: WsMessageMeta
    #: Pydantic :class:`TypeAdapter` built for the handler's ``body``
    #: extractor inner type (if any). ``None`` when the handler doesn't
    #: declare a typed body — in which case the raw JSON dict is
    #: injected verbatim under the parameter name.
    payload_adapter: Any = None
    #: Name of the handler parameter that should receive the validated
    #: payload. Resolved once at compile time so the dispatcher can
    #: ``kwargs[body_param] = payload`` without extra lookup.
    payload_param: str | None = None
    #: Guard classes from ``@use_guards`` on the handler method. Checked
    #: for every frame routed to this handler, after payload validation;
    #: a denial answers with a ``forbidden`` error frame and skips the
    #: handler. Gateway-level guards run once, at connect, instead.
    guards: tuple[type, ...] = ()
    #: Interceptor classes from ``@use_interceptors`` on the handler
    #: method, outermost first. They wrap only this handler's invocation.
    interceptors: tuple[type, ...] = ()
    #: Gateway metadata merged with the method's own at startup (typed keys
    #: apply their merge policy; string keys: the method wins) — what
    #: ``WsMessageContext.get_metadata`` reads.
    metadata: Mapping[str, Any] = field(default_factory=dict)
    #: ``"auto"`` / ``"always"`` / ``"never"`` from ``@on_message(reply=...)``.
    reply_mode: str = "auto"
    #: The handler's resolved return annotation (``None`` for ``-> None`` or no annotation) —
    #: what AsyncAPI documents as the reply payload.
    reply_type: Any = None
    #: Whether the handler declares a return annotation at all.
    reply_annotated: bool = False


@dataclass
class CompiledGateway:
    """All the immutable metadata the runtime needs for one gateway."""

    controller_cls: type
    path_template: str
    param_names: tuple[str, ...]
    controller_meta: WsControllerMeta
    owning_module: type | None
    on_connect: Callable[..., Any] | None
    on_connect_extractions: tuple[Extraction, ...]
    on_disconnect: Callable[..., Any] | None
    on_disconnect_extractions: tuple[Extraction, ...]
    on_error: Callable[..., Any] | None
    on_error_extractions: tuple[Extraction, ...] = ()
    messages: dict[str, CompiledMessage] = field(default_factory=dict)
    #: All message metas in declaration order — preserved so AsyncAPI
    #: generators can enumerate every declared event even when several
    #: share the same handler function.
    message_metas: tuple[WsMessageMeta, ...] = ()
    #: Binding style per hook function — kept for introspection.
    #: Dispatch now uses ``raw_descriptors`` + ``__get__`` instead.
    bindings: dict[Any, str] = field(default_factory=dict)
    #: Raw descriptor from ``cls.__dict__[attr_name]`` for each hook
    #: function.  ``_run_hook`` calls ``descriptor.__get__(instance, cls)``
    #: so every binding style, including custom descriptors, works
    #: transparently without an explicit ``if/elif`` branch.
    raw_descriptors: dict[Any, Any] = field(default_factory=dict)
    #: Guard classes declared via ``@use_guards`` on the gateway class.
    #: Checked before ``@on_connect`` fires; rejection closes with 1008.
    guards: tuple[type, ...] = ()
    #: Interceptor classes declared via ``@use_interceptors`` on the class.
    #: Wrap the ``@on_connect`` lifecycle (before accept + after connect).
    interceptors: tuple[type, ...] = ()
    #: Middleware classes declared via ``@use_middlewares`` on the class.
    #: Stored for introspection / future WS middleware support.
    middlewares: tuple[type, ...] = ()
    #: Free-form metadata from ``@set_metadata`` on the gateway class.
    #: Passed to :class:`WsConnectionContext` so guards can read it via
    #: ``ctx.get_metadata(key, default)``. Read-only, compiled at startup.
    metadata: Mapping[str, Any] = field(default_factory=dict)
    #: Guard classes from ``@use_guards`` on the ``@on_connect`` method.
    #: Run after the global and gateway-level guards, before accepting.
    on_connect_guards: tuple[type, ...] = ()
    #: Interceptor classes from ``@use_interceptors`` on the ``@on_connect``
    #: method. They sit inside the global and gateway-level interceptors.
    on_connect_interceptors: tuple[type, ...] = ()
    #: ``@on_message`` handlers that carry method-level guards or
    #: interceptors. Invoking one without its frame context is refused
    #: rather than silently skipping the policy.
    guarded_handlers: frozenset[Any] = frozenset()
    #: Canonical host pattern of the gateway, captured during compilation.
    host: str | None = None
    route_name: str | None = None
    #: API version of the gateway's path (``Versioning.uri``), else ``None``.
    version: str | None = None
    #: The wire protocol every frame of this gateway goes through.
    protocol: Any = DEFAULT_PROTOCOL
    #: Effective per-connection limits (the gateway's own, else the app default).
    limits: WsLimits | None = None
    #: Seconds between heartbeat frames (``None``: the protocol's own, if any).
    heartbeat: float | None = None
    #: ``@emits`` table (the outbound events this gateway declares).
    emits: EmitRegistry = EMPTY_EMITS
    #: The same table with outbound validation on — used by ``WsTestClient`` sessions.
    emits_checked: EmitRegistry = EMPTY_EMITS
    #: ``"reply"`` or ``"close"``: what a denied per-message guard does.
    on_message_denied: str = "reply"
    #: Concurrent frame handling (``None`` or ``max_in_flight == 1``: one frame at a time).
    concurrency: WsConcurrency | None = None
    #: The gateways this one shares its connections with (``None``: it has its own).
    shared: SharedPath | None = None
    #: Event name -> its validated arguments, for a hook provider that dispatches events itself.
    event_arguments: dict[str, Any] | None = None


@dataclass
class SharedPath:
    """Gateways that serve one path over the same connections, by their protocol's ``share_key``."""

    entry: RouteEntry
    gateways: dict[str, CompiledGateway] = field(default_factory=dict)
    #: The protocol's :class:`~lauren._wsproto.SharedEndpoint`.
    endpoint: Any = None


# ---------------------------------------------------------------------------
# Gateway compilation — called from ``LaurenFactory.create``'s Phase 5.
# ---------------------------------------------------------------------------


def compile_gateways(
    module_graph: Any,
    container: DIContainer,
    *,
    ws_router: Router,
    logger: Any,
    validation: Any = None,
    ws_limits: WsLimits | None = None,
    debug: bool = False,
    composer: Any = None,
    versions: Any = None,
) -> dict[str, CompiledGateway]:
    """Walk ``module_graph``, build :class:`CompiledGateway` for every
    class that has its OWN ``@ws_controller`` marker.

    Returns a dict keyed by path template so the request-side lookup is
    a single router match plus a dict get. Gateways share the same
    :class:`DIContainer` as HTTP controllers so providers declared in
    the module graph are visible to both worlds uniformly.

    Raises :class:`StartupError` when a gateway's handlers can't be
    compiled (typically bad extractor annotations), and
    :class:`MetadataInheritanceError` if a class in
    ``module_graph.iter_controllers()`` inherits the ``@ws_controller``
    marker without re-declaring it explicitly on the subclass.

    ``validation`` is the app's validation runtime
    (:class:`lauren._schema._params.ValidationRuntime`); with it, every typed
    payload and every path / query / header / cookie parameter is compiled
    with the same type compiler HTTP handlers use. ``ws_limits`` is the app's
    default :class:`~lauren.websockets.WsLimits` (a gateway's own wins);
    ``debug`` turns outbound-event validation on for gateways that do not say.
    ``composer`` (:class:`~lauren._routing._compose.RouteComposer`) applies the global
    prefix, the routing-tree path and the module prefix to each gateway's path; the
    owning module's guards, interceptors and metadata come before the gateway's own.
    """
    from .reflect._reader import (  # noqa: PLC0415
        reflect_guards,
        reflect_interceptors,
        reflect_middlewares,
    )

    gateways: dict[str, CompiledGateway] = {}
    shared_paths: dict[tuple[str | None, str], SharedPath] = {}
    controllers = _iter_ws_controllers(module_graph)
    # A gateway serving several API versions compiles once per version.
    targets = (
        ((cls, None, "") for cls in controllers)
        if versions is None
        else versions.expand_gateways(controllers, module_graph)
    )
    for cls, version, version_segment in targets:
        ctrl_meta = own_ws_controller_meta(cls)
        hooks = discover_ws_hooks(cls)
        owning_module = module_graph.module_for_controller(cls)
        _reject_unsupported_hook_policies(cls, hooks)
        protocol = ctrl_meta.protocol if ctrl_meta.protocol is not None else DEFAULT_PROTOCOL
        problem = check_protocol(protocol)
        if problem is not None:
            raise StartupError(
                f"gateway {cls.__name__} has an invalid wire protocol {protocol!r}: {problem}",
                detail={"reason": "ws_protocol_invalid", "gateway": cls.__name__, "problem": problem},
            )
        module_policies = module_graph.policies_for(owning_module)
        class_guards = (*module_policies.guards, *reflect_guards(cls))
        class_interceptors = (*module_policies.interceptors, *reflect_interceptors(cls))
        class_values, class_keys = own_metadata(cls)
        class_level = (f"gateway {cls.__qualname__}", class_values, class_keys)
        class_metadata = merge_metadata_levels([*module_policies.metadata_levels, class_level])
        connect_fn = hooks["on_connect"]
        connect_guards = tuple(getattr(connect_fn, USE_GUARDS, ()))
        connect_interceptors = tuple(getattr(connect_fn, USE_INTERCEPTORS, ()))

        # Register the gateway as an injectable (REQUEST scope by
        # default — ``@ws_controller`` already sets that) so the
        # container can instantiate it per-connection.
        if cls not in {p.cls for p in container.all_providers()}:
            _ensure_injectable(cls)
            container.register(cls, owning_module=owning_module)

        # Reserve the path in the WebSocket router. We reuse the same
        # radix router as HTTP for param/wildcard semantics. The method
        # slot is the synthetic ``"WEBSOCKET"`` pseudo-verb, which the
        # factory's WebSocket router accepts (``Router(methods=...)``).
        path = ctrl_meta.path or ""
        if composer is not None:
            path = composer.ws_path(cls, path, version_segment)
        module_meta = (
            getattr(owning_module, "__dict__", {}).get("__lauren_module__") if owning_module else None
        )
        host = getattr(ctrl_meta, "host", None) or getattr(module_meta, "host", None)
        share_key: str | None = getattr(protocol, "share_key", None)
        shared: SharedPath | None = None
        try:
            entry = _add_ws_route(ws_router, path, cls, host=host)
            entry.version = version
            if share_key is not None:
                shared = shared_paths[entry.host, entry.path_template] = SharedPath(entry)
        except RouterConflictError as exc:
            if share_key is not None:
                canonical = ws_router._parse_host(host, path).canonical if host is not None else None
                shared = shared_paths.get((canonical, exc.detail.get("existing", "")))
            if shared is not None and share_key not in shared.gateways:
                entry = shared.entry
            else:
                existing = next(
                    (
                        r.handler_class
                        for r in ws_router.routes()
                        if r.path_template == exc.detail.get("existing")
                    ),
                    None,
                )
                if shared is not None and share_key is not None:
                    existing = shared.gateways[share_key].controller_cls
                    exc = RouterConflictError(
                        f"{existing.__name__} and {cls.__name__} both serve {share_key!r} on WEBSOCKET {path}; "
                        "controllers that share a path need different namespaces",
                        detail={**exc.detail, "namespace": share_key},
                    )
                describe_conflict(
                    exc,
                    module_graph,
                    handler_class=cls,
                    handler=cls,
                    existing_class=existing,
                    existing_handler=existing,
                )
                raise exc
        param_names = tuple(entry.param_names)
        path_converters = entry.converters

        # Compile @on_connect / @on_disconnect signatures. They share
        # the same extractor plan as HTTP handlers with one addition:
        # ``ws: WebSocket`` is auto-resolved by the dispatcher.
        on_connect_ext: tuple[Extraction, ...] = ()
        if hooks["on_connect"] is not None:
            on_connect_ext = _compile_ws_signature(
                cls,
                hooks["on_connect"],
                container,
                path_param_names=set(param_names),
                path_converters=path_converters,
                owning_module=owning_module,
                is_message_handler=False,
                validation=validation,
                route=f"WEBSOCKET {path}",
            )
        on_disconnect_ext: tuple[Extraction, ...] = ()
        if hooks["on_disconnect"] is not None:
            on_disconnect_ext = _compile_ws_signature(
                cls,
                hooks["on_disconnect"],
                container,
                path_param_names=set(param_names),
                path_converters=path_converters,
                owning_module=owning_module,
                is_message_handler=False,
                validation=validation,
                route=f"WEBSOCKET {path}",
            )

        # Compile @on_error if declared. Its signature is the same as
        # @on_message minus the payload parameter — the raised exception
        # arrives via the ``ws_error`` pseudo-source.
        on_error_extractions: tuple[Extraction, ...] = ()
        if hooks["on_error"] is not None:
            on_error_extractions = _compile_ws_signature(
                cls,
                hooks["on_error"],
                container,
                path_param_names=set(param_names),
                path_converters=path_converters,
                owning_module=owning_module,
                is_message_handler=False,
                is_error_handler=True,
            )

        # Compile every @on_message. One function can carry multiple
        # metas (stacked decorators) — we produce one CompiledMessage
        # per event alias so the dispatch map is flat.
        messages: dict[str, CompiledMessage] = {}
        all_metas: list[WsMessageMeta] = []
        for event, fn, meta in hooks["messages"]:
            if event in messages:
                raise StartupError(
                    f"duplicate @on_message({event!r}) on gateway {cls.__name__}",
                    detail={"gateway": cls.__name__, "event": event},
                )
            _reject_reserved_event(cls, event, f"@on_message({event!r})")
            extractions = _compile_ws_signature(
                cls,
                fn,
                container,
                path_param_names=set(param_names),
                path_converters=path_converters,
                owning_module=owning_module,
                is_message_handler=True,
                is_binary_handler=(event == BINARY_EVENT),
                validation=validation,
                route=f"WEBSOCKET {path} #{event}",
            )
            payload_param, payload_adapter = _find_payload_adapter(
                extractions,
                binary=(event == BINARY_EVENT),
                validation=validation,
                route=f"WEBSOCKET {path} #{event}",
            )
            reply_type, reply_annotated = _reply_type(fn)
            messages[event] = CompiledMessage(
                event=event,
                handler_fn=fn,
                extractions=extractions,
                message_meta=meta,
                payload_adapter=payload_adapter,
                payload_param=payload_param,
                guards=tuple(getattr(fn, USE_GUARDS, ())),
                interceptors=tuple(getattr(fn, USE_INTERCEPTORS, ())),
                metadata=merge_metadata_levels(
                    [class_level, (f"handler {cls.__qualname__}.{fn.__name__}", *own_metadata(fn))]
                ),
                reply_mode=meta.reply,
                reply_type=reply_type,
                reply_annotated=reply_annotated,
            )
            all_metas.append(meta)
            logger.log(
                f"Mapped {{WEBSOCKET {entry.path_template} #{event}}} → {cls.__name__}.{fn.__name__}",
                context="RouterExplorer",
                event=event,
                path=entry.path_template,
                handler=f"{cls.__name__}.{fn.__name__}",
            )

        provider = cls.__dict__.get(WS_HOOK_PROVIDER)
        event_arguments = (
            provider.compile_arguments(cls, route=f"WEBSOCKET {path}", validation=validation)
            if provider is not None
            else None
        )
        emits_registry, emits_checked = _compile_emits(cls, ctrl_meta, validation=validation, debug=debug)

        class_middlewares = reflect_middlewares(cls)
        if class_middlewares:
            names = ", ".join(getattr(m, "__name__", repr(m)) for m in class_middlewares)
            warning = (
                f"WebSocket gateway {cls.__name__} declares @use_middlewares({names}), but WebSocket "
                "connections do not run middleware; use @use_guards / @use_interceptors instead "
                "(the declaration is kept only for reflect_middlewares)"
            )
            _stdlib_logging.getLogger("lauren").warning(warning)
            logger.warn(warning, context="RouterExplorer", gateway=cls.__name__)

        # Guards and interceptors resolve through DI at connect time and
        # per frame; register them now, as the HTTP compiler does, so a
        # missing provider fails startup instead of every connection.
        policy_classes = list(class_guards + class_interceptors + connect_guards + connect_interceptors)
        for compiled_message in messages.values():
            policy_classes.extend(compiled_message.guards + compiled_message.interceptors)
        register_policy_providers(container, policy_classes)

        compiled = CompiledGateway(
            controller_cls=cls,
            path_template=entry.path_template,
            host=entry.host,
            version=version,
            param_names=param_names,
            controller_meta=ctrl_meta,
            owning_module=owning_module,
            on_connect=hooks["on_connect"],
            on_connect_extractions=on_connect_ext,
            on_disconnect=hooks["on_disconnect"],
            on_disconnect_extractions=on_disconnect_ext,
            on_error=hooks["on_error"],
            on_error_extractions=on_error_extractions,
            messages=messages,
            message_metas=tuple(all_metas),
            bindings=dict(hooks.get("bindings", {})),
            raw_descriptors=dict(hooks.get("raw_descriptors", {})),
            # Cross-cutting concern metadata — read from cls.__dict__ only
            # (own-class rule: no inheritance of guard/interceptor metadata).
            guards=class_guards,
            interceptors=class_interceptors,
            middlewares=class_middlewares,
            metadata=class_metadata,
            on_connect_guards=connect_guards,
            on_connect_interceptors=connect_interceptors,
            guarded_handlers=frozenset(m.handler_fn for m in messages.values() if m.guards or m.interceptors)
            - {hooks["on_connect"], hooks["on_disconnect"], hooks["on_error"]},
            protocol=protocol,
            limits=ctrl_meta.limits if ctrl_meta.limits is not None else ws_limits,
            heartbeat=ctrl_meta.heartbeat,
            emits=emits_registry,
            emits_checked=emits_checked,
            on_message_denied=ctrl_meta.on_message_denied,
            concurrency=ctrl_meta.concurrency,
            event_arguments=event_arguments,
        )
        # Host-routed gateways are keyed ``host + path`` (``entry.handler_key``).
        key = entry.handler_key[1]
        if shared is not None and share_key is not None:
            shared.gateways[share_key] = compiled
            if len(shared.gateways) > 1:  # the router leads to the first; ``#`` is in no other key here
                key = f"{key}#{share_key}"
        gateways[key] = compiled
    for shared in shared_paths.values():
        _compile_shared_path(shared)
    return gateways


def _compile_shared_path(shared: SharedPath) -> None:
    """Join the gateways of one path into a shared endpoint, when their protocol asks for one."""
    members = shared.gateways
    path = shared.entry.path_template
    first_key, first = next(iter(members.items()))
    endpoint = first.protocol.share(path, {key: gateway.protocol for key, gateway in members.items()})
    if endpoint is None:
        return
    for key, gateway in members.items():
        # Both apply to the connection itself, so there can be only one value.
        for option in ("limits", "heartbeat"):
            if getattr(gateway, option) != getattr(first, option):
                raise StartupError(
                    f"{first.controller_cls.__name__} ({first_key!r}) and {gateway.controller_cls.__name__} "
                    f"({key!r}) share the connections of {path} but declare different {option}=",
                    detail={"reason": "ws_shared_path_options", "path": path, "option": option},
                )
    shared.endpoint = endpoint
    for key, gateway in members.items():
        gateway.shared = shared
        gateway.protocol = endpoint.member(key)


def _reject_reserved_event(cls: type, event: str, where: str) -> None:
    """Fail startup for an event name in the ``$`` namespace the framework reserves."""
    if event.startswith(RESERVED_EVENT_PREFIX):
        raise StartupError(
            f"{where} on gateway {cls.__name__}: event names starting with "
            f"{RESERVED_EVENT_PREFIX!r} are reserved for framework control frames",
            detail={"reason": "ws_reserved_event", "gateway": cls.__name__, "event": event},
        )


def _reply_type(fn: Callable[..., Any]) -> tuple[Any, bool]:
    """The handler's return annotation as ``(type, annotated)``; ``-> None`` gives ``(None, True)``."""
    from ._asgi import _safe_type_hints  # noqa: PLC0415

    hints = _safe_type_hints(fn)
    if "return" not in hints:
        return None, False
    annotation = hints["return"]
    if annotation is None or annotation is type(None):
        return None, True
    return annotation, True


def _compile_emits(
    cls: type, ctrl_meta: WsControllerMeta, *, validation: Any, debug: bool
) -> tuple[EmitRegistry, EmitRegistry]:
    """Build the gateway's ``@emits`` table, rejecting duplicate events and doubly-mapped types."""
    declared: dict[str, WsEmitMeta] = {}
    types: dict[type, str] = {}
    for meta in cls.__dict__.get(WS_EMITS, ()):
        _reject_reserved_event(cls, meta.event, f"@emits(..., event={meta.event!r})")
        if meta.event in declared:
            raise StartupError(
                f"duplicate @emits event {meta.event!r} on gateway {cls.__name__}",
                detail={"reason": "ws_duplicate_emit", "gateway": cls.__name__, "event": meta.event},
            )
        if isinstance(meta.model, type):
            if meta.model in types:
                raise StartupError(
                    f"{meta.model.__name__} is declared with @emits twice on gateway {cls.__name__} "
                    f"(events {types[meta.model]!r} and {meta.event!r})",
                    detail={
                        "reason": "ws_duplicate_emit",
                        "gateway": cls.__name__,
                        "type": meta.model.__name__,
                        "events": [types[meta.model], meta.event],
                    },
                )
            types[meta.model] = meta.event
        declared[meta.event] = meta
    if not declared and not ctrl_meta.strict_events:
        return EMPTY_EMITS, EMPTY_EMITS
    validators: dict[str, Any] = {}
    compiler = getattr(validation, "compiler", None)
    if compiler is not None:
        for event, meta in declared.items():
            try:
                validators[event] = compiler.compile(meta.model)
            except Exception:  # a type the engine cannot describe is simply not validated
                continue
    validate = ctrl_meta.validate_outbound if ctrl_meta.validate_outbound is not None else debug
    registry = EmitRegistry(
        types, declared, strict=ctrl_meta.strict_events, validate=validate, validators=validators
    )
    checked = (
        registry
        if registry.validate or ctrl_meta.validate_outbound is not None
        else EmitRegistry(
            types, declared, strict=ctrl_meta.strict_events, validate=True, validators=validators
        )
    )
    return registry, checked


def _reject_unsupported_hook_policies(cls: type, hooks: dict[str, Any]) -> None:
    """Fail startup for method-level decorators a WebSocket hook cannot honour.

    Frames have no middleware onion, so ``@use_middlewares`` on any hook
    would never run; ``@on_disconnect`` / ``@on_error`` hooks have no frame
    to authorize or wrap, so guards and interceptors there would never run
    either. Exception handlers render HTTP responses and per-handler
    encoders have no response to encode. Accepting any of them silently
    would leave a declaration that does nothing — reject them with the
    gateway and method named instead.
    """
    candidates: list[tuple[str, Any]] = [
        ("on_connect", hooks["on_connect"]),
        ("on_disconnect", hooks["on_disconnect"]),
        ("on_error", hooks["on_error"]),
    ]
    candidates.extend(("on_message", fn) for _event, fn, _meta in hooks["messages"])
    for hook, fn in candidates:
        if fn is None:
            continue
        where = f"{cls.__name__}.{fn.__name__}"
        detail = {"gateway": cls.__name__, "method": fn.__name__, "hook": hook}
        if getattr(fn, USE_MIDDLEWARES, None):
            raise MiddlewareConfigError(
                f"@use_middlewares on WebSocket hook {where} is not supported: WebSocket frames "
                "have no middleware chain. Use @use_guards to authorize or @use_interceptors to "
                "wrap the handler instead.",
                detail=detail,
            )
        if getattr(fn, USE_EXCEPTION_HANDLERS, None):
            raise ExceptionHandlerConfigError(
                f"@use_exception_handlers on WebSocket hook {where} is not supported: exception "
                "handlers render HTTP responses. Handle WebSocket errors in an @on_error hook.",
                detail=detail,
            )
        if getattr(fn, USE_ENCODER, None) is not None:
            raise DecoratorUsageError(
                f"@use_encoder on WebSocket hook {where} is not supported: WebSocket frames use "
                "the app encoder (LaurenFactory.create(json_encoder=...)).",
                detail=detail,
            )
        if hook not in ("on_disconnect", "on_error"):
            continue
        if getattr(fn, USE_GUARDS, None):
            raise GuardConfigError(
                f"@use_guards on @{hook} hook {where} is not supported: there is no frame to "
                "authorize. Guard the gateway class (checked at connect) or the @on_message "
                "handlers instead.",
                detail=detail,
            )
        if getattr(fn, USE_INTERCEPTORS, None):
            raise InterceptorConfigError(
                f"@use_interceptors on @{hook} hook {where} is not supported: only @on_connect "
                "and @on_message handlers can be intercepted.",
                detail=detail,
            )


def _denial_reason(app: Any, guard_cls: type) -> str:
    """The close reason for a connection a guard denied: its ``deny_error`` code."""
    try:
        return str(app._guard_denial(guard_cls, message="", detail={}).code)
    except Exception:  # a broken deny_error factory must not keep the socket open
        _stdlib_logging.getLogger("lauren").exception(
            "deny_error of WebSocket guard %s failed; closing without a reason", guard_cls.__name__
        )
        return ""


def _iter_ws_controllers(module_graph: Any) -> Iterable[type]:
    """Yield every class listed in a module's ``controllers`` that has
    its OWN :attr:`WS_CONTROLLER_META`.

    Gateways are stored in the same ``controllers`` slot as HTTP
    controllers — it's the decorator marker that tells them apart.
    Classes that merely *inherit* the marker (no re-decoration) trigger
    :class:`MetadataInheritanceError` via :func:`own_ws_controller_meta`
    when the compiler tries to pull their metadata out, which gives us
    a consistent explicit-opt-in story across the framework.
    """
    seen: set[type] = set()
    for cls in module_graph.iter_controllers():
        if cls in seen:
            continue
        seen.add(cls)
        if is_ws_controller(cls):
            yield cls
            continue
        # If a base class has the marker but this subclass doesn't,
        # own_ws_controller_meta (called later if the user DID mean to
        # register this as a gateway) would raise. But for ordinary
        # iteration we just skip — the class might be a plain HTTP
        # controller that happens to inherit from a WS base for shared
        # helpers, which is legitimate.
        for base in cls.__mro__[1:]:
            if WS_CONTROLLER_META in base.__dict__:
                # Heuristic: classes that inherit @ws_controller AND
                # redeclare any of the method hooks without re-applying
                # @ws_controller at the class level are almost certainly
                # a mistake. We err on the side of explicit: such
                # classes must opt in to be gateways.
                break


def _add_ws_route(router: Router, path: str, cls: type, *, host: str | None = None) -> RouteEntry:
    """Register a placeholder entry under the ``"WEBSOCKET"`` pseudo-verb.

    The WebSocket router is built with ``Router(methods={"WEBSOCKET"})``, so
    the accepted method set is a property of that router instance — nothing
    process-wide is touched (two apps may compile concurrently).
    """
    return router.add_route(
        "WEBSOCKET",
        path or "/",
        handler=lambda: None,  # placeholder; never invoked
        handler_class=cls,
        metadata={"ws_controller_cls": cls},
        host=host,
    )


def _scope_host(scope: dict[str, Any]) -> str | None:
    """The ``Host`` or ``:authority`` of an ASGI WebSocket scope, when present."""
    authority: str | None = None
    for key, value in scope.get("headers") or ():
        if key.lower() == b"host":
            return value.decode("latin-1")
        if key.lower() == b":authority":
            authority = value.decode("latin-1")
    return authority


def _ensure_injectable(cls: type) -> None:
    if INJECTABLE_META not in cls.__dict__:
        for base in cls.__mro__[1:]:
            if INJECTABLE_META in base.__dict__:
                raise MetadataInheritanceError(
                    f"{cls.__name__} inherits injectable metadata from "
                    f"{base.__name__} but isn't itself decorated. "
                    "Re-decorate the subclass with @ws_controller / "
                    "@injectable explicitly."
                )
        setattr(cls, INJECTABLE_META, InjectableMeta(scope=DScope.REQUEST))


# ---------------------------------------------------------------------------
# Signature compilation — tailored variant of
# ``_compile_handler_signature`` that knows about WebSocket-specific
# parameter shapes (``ws: WebSocket``) while still delegating to the
# standard extractor pipeline for everything else.
# ---------------------------------------------------------------------------


def _compile_ws_signature(
    controller_cls: type,
    fn: Callable[..., Any],
    container: DIContainer,
    *,
    path_param_names: set[str],
    path_converters: Any = None,
    owning_module: type | None,
    is_message_handler: bool,
    is_error_handler: bool = False,
    is_binary_handler: bool = False,
    validation: Any = None,
    route: str = "WEBSOCKET",
) -> tuple[Extraction, ...]:
    """Build the extraction plan for a WebSocket hook method.

    Parameter handling rules (in order of precedence):

    1. ``self`` — skipped.
    2. Typed as :class:`WebSocket` — injected directly with source
       ``"websocket"``. The dispatcher supplies the live connection.
    3. Name matches a path parameter — auto-promoted to ``Path[T]``.
    4. Declared via a standard extractor marker (``Json[...]``,
       ``Query[...]``, ``Header[...]``, ``Depends[...]``, etc.) — the
       regular extractor pipeline takes over.
    5. Type matches a registered DI provider — resolved via ``depends``.
    6. Nothing else fits — :class:`UnresolvableParameterError`.

    The same :class:`Extraction` dataclass is reused so
    :func:`extract_parameter` handles actual value production; we just
    tag WebSocket-only sources (``"websocket"``) that ``_extract_raw``
    doesn't know about and resolve them ourselves in
    :func:`_bind_local_kwargs`.
    """
    from ._asgi import _safe_type_hints  # noqa: PLC0415

    sig = _inspect.signature(fn)
    hints = _safe_type_hints(fn)
    extractions: list[Extraction] = []

    # Both ``self`` (instance methods) and ``cls`` (classmethods) are
    # skipped; the dispatcher wires them in based on binding style.
    # Static methods don't name either, so the first user parameter
    # falls straight through.
    for name, param in sig.parameters.items():
        if name in ("self", "cls"):
            continue
        if param.kind in (
            _inspect.Parameter.VAR_POSITIONAL,
            _inspect.Parameter.VAR_KEYWORD,
        ):
            continue
        ann = hints.get(name, param.annotation)
        default = param.default
        has_default = default is not _inspect.Parameter.empty

        # Rule 2: the live WebSocket connection.
        if ann is WebSocket or (isinstance(ann, type) and issubclass(ann, WebSocket)):
            extractions.append(
                Extraction(
                    name=name,
                    source="websocket",
                    inner_type=ann,
                    field_descriptor=None,
                    default=default,
                    has_default=has_default,
                )
            )
            continue

        # Rule 2a: the decoded frame itself (event, ref, raw data) — for
        # wildcard handlers and protocols that hand over undecoded text.
        if ann is InboundFrame:
            extractions.append(
                Extraction(
                    name=name,
                    source="ws_frame",
                    inner_type=ann,
                    field_descriptor=None,
                    default=default,
                    has_default=has_default,
                )
            )
            continue

        # Rule 2a': the connection's (or, in a message handler, the frame's)
        # request context.
        if ann is RequestContext or (isinstance(ann, type) and issubclass(ann, RequestContext)):
            extractions.append(
                Extraction(
                    name=name,
                    source="request_context",
                    inner_type=ann,
                    field_descriptor=None,
                    default=default,
                    has_default=has_default,
                )
            )
            continue

        # Rule 2b: @on_error hooks accept the raised exception under
        # any of the conventional parameter names. The dispatcher
        # forwards it via the ``ws_error`` pseudo-source.
        if is_error_handler and name in ("error", "exc", "exception"):
            extractions.append(
                Extraction(
                    name=name,
                    source="ws_error",
                    inner_type=ann if ann is not _inspect.Parameter.empty else Exception,
                    field_descriptor=None,
                    default=default,
                    has_default=has_default,
                )
            )
            continue

        # Rule 2c: binary @on_message handlers accept the raw bytes
        # payload under any parameter whose annotation is ``bytes``.
        # Declaring this shape explicitly keeps the rest of the
        # extractor dispatch generic — no bespoke marker needed for
        # the binary path.
        if is_binary_handler and (ann is bytes or ann is bytearray):
            extractions.append(
                Extraction(
                    name=name,
                    source="ws_binary",
                    inner_type=ann,
                    field_descriptor=None,
                    default=default,
                    has_default=has_default,
                )
            )
            continue

        # Parse as a standard extractor. This handles Json, Query, Path,
        # Header, Depends, Annotated[...], etc. We mirror
        # _compile_handler_signature but keep it smaller — no pipes, no
        # streaming, no ParamSpec default composition: ws handlers are
        # meant to be simple.
        source, inner, reads_body, marker_cls, fd, pipes = parse_extractor_hint(ann)

        default_fd: FieldDescriptor | None = None
        if has_default and isinstance(default, _ParamSpec):
            default_fd = default.field_descriptor
            default = default_fd.default if default_fd else ...
            has_default = default is not ...
        elif has_default and isinstance(default, FieldDescriptor):
            default_fd = default
            default = default_fd.default
            has_default = default_fd.default is not ...
        fd = fd or default_fd

        # Rule 3: auto-promote to Path[T] if the name is a known path
        # parameter — mirrors HTTP semantics so controller authors don't
        # need to remember the marker just to read a path var.
        if source is None and name in path_param_names:
            # An unannotated parameter takes its converter's type ({id:int} → int).
            converter = (path_converters or {}).get(name)
            fallback = getattr(converter, "python_type", str) if converter is not None else str
            inner_type = ann if ann is not _inspect.Parameter.empty else fallback
            path_ext = Extraction(
                name=name,
                source="path",
                inner_type=_strip_param_annotated(inner_type),
                field_descriptor=fd,
                default=default,
                has_default=has_default,
                converter=(
                    converter
                    if ann is _inspect.Parameter.empty
                    and converter is not None
                    and not is_builtin_converter(converter)
                    else None
                ),
            )
            _attach_ws_plan(path_ext, ann, validation, controller_cls, fn, route)
            extractions.append(path_ext)
            continue

        # Rule 4: declared extractor marker — trust the parser.
        if source == "merge_patch":
            raise UnresolvableParameterError(
                f"parameter {name!r} of {controller_cls.__name__}.{fn.__name__}: MergePatch reads an HTTP "
                "request body; a WebSocket handler takes Json[...]",
                detail={"class": controller_cls.__name__, "handler": fn.__name__, "param": name},
            )
        if source is not None:
            marker_ext = Extraction(
                name=name,
                source=source,
                inner_type=inner,
                field_descriptor=fd,
                default=default,
                has_default=has_default,
                reads_body=reads_body,
                marker_cls=marker_cls,
                pipes=tuple(pipes),
            )
            if source in ("path", "query", "header", "cookie", "host_param"):
                _attach_ws_plan(marker_ext, ann, validation, controller_cls, fn, route)
            elif source in ("state_key", "state"):
                prepare_state_extraction(marker_ext, ann, policy=getattr(validation, "policy", None))
            extractions.append(marker_ext)
            continue

        # Rule 5: DI fallback — accept both class tokens and function
        # tokens (function providers registered via ``@injectable()``
        # on a ``def``).
        if (
            isinstance(ann, type) or (callable(ann) and not isinstance(ann, type))
        ) and container.has_provider(ann, owning_module=owning_module):
            extractions.append(
                Extraction(
                    name=name,
                    source="depends",
                    inner_type=ann,
                    field_descriptor=fd,
                    default=default,
                    has_default=has_default,
                )
            )
            continue

        raise UnresolvableParameterError(
            f"Cannot resolve parameter {name!r} in {controller_cls.__name__}.{fn.__name__}",
            detail={
                "class": controller_cls.__name__,
                "handler": fn.__name__,
                "param": name,
            },
        )

    return tuple(extractions)


def _attach_ws_plan(
    ext: Extraction,
    annotation: Any,
    validation: Any,
    controller_cls: type,
    fn: Callable[..., Any],
    route: str,
) -> None:
    """Compile a handshake parameter (path / query / header / cookie) with the app compiler."""
    if validation is None or ext.converter is not None:
        return
    from ._schema._params import build_param_plan  # noqa: PLC0415

    ext.compiled = build_param_plan(
        ext,
        annotation,
        validation,
        route=route,
        owner=controller_cls.__name__,
        handler=getattr(fn, "__name__", "?"),
    )


def _strip_param_annotated(tp: Any) -> Any:
    """``Annotated[int, Ge(1)]`` → ``int`` (keeping ``| None``) for the pre-engine coercer."""
    from .extractors import _peel_optional  # noqa: PLC0415

    peeled, optional = _peel_optional(tp)
    if get_origin(peeled) is Annotated:
        base = get_args(peeled)[0]
        return base | None if optional else base
    return tp


def _find_payload_adapter(
    extractions: tuple[Extraction, ...],
    *,
    binary: bool,
    validation: Any = None,
    route: str = "WEBSOCKET",
) -> tuple[str | None, Any]:
    """Pick the parameter that receives the inbound frame payload.

    For text/JSON frames (the common case) we look for a ``Json[...]``
    extractor and compile its inner type with the app's type compiler (an
    :class:`~lauren._schema._params.ItemPlan`), so a frame validates exactly
    like an HTTP body of the same type. Without a validation runtime (direct
    calls from tests) the pre-engine adapter is used. For binary frames
    (``@on_message("__binary__")``) we look for a parameter of source
    ``"ws_binary"`` (a plain ``body: bytes`` annotation in the handler,
    picked up by the WS signature compiler).
    """
    for ext in extractions:
        if binary and ext.source in ("ws_binary", "bytes"):
            return ext.name, None  # no adapter — bytes are passed as-is
        if (not binary) and ext.source == "json":
            if validation is not None:
                from ._schema._params import build_item_plan  # noqa: PLC0415

                where = {"class": "?", "handler": "?", "param": ext.name, "route": route}
                return ext.name, build_item_plan(ext.inner_type, validation, route=route, where=where)
            adapter = _build_adapter(ext.inner_type)
            return ext.name, adapter
    return None, None


# ---------------------------------------------------------------------------
# Runtime dispatch. Invoked once per WebSocket connection from the
# ASGI ``__call__``. The function is written as a plain coroutine so the
# HTTP side can stay intact and this file can be skipped entirely when
# an app declares no gateways.
# ---------------------------------------------------------------------------


async def handle_websocket(
    app: Any,
    gateways: dict[str, CompiledGateway],
    ws_router: Router,
    scope: dict[str, Any],
    receive: Callable[[], Awaitable[dict[str, Any]]],
    send: Callable[[dict[str, Any]], Awaitable[None]],
    *,
    global_ws_guards: list[type] | None = None,
    global_ws_interceptors: list[type] | None = None,
    connection: WsConnectionInfo | None = None,
    member: tuple[CompiledGateway, dict[str, str], dict[str, str]] | None = None,
) -> None:
    """ASGI-side WebSocket dispatch entry point.

    With ``member`` (gateway, path and host parameters) the connection is one that
    :func:`_serve_shared` carries over a shared transport: already routed, and
    without limits or a heartbeat of its own.

    Flow:

    1. Await the initial ``websocket.connect`` message.
    2. Match the path against the WS router; if no gateway accepts the
       path, reject the handshake with close code 1008.
    3. Instantiate the gateway via DI (REQUEST scope).
    4. Run ``@on_connect`` if declared. If it returns normally and the
       socket hasn't been accepted yet, call ``ws.accept()``.
    5. Loop on incoming frames, dispatching each to the ``@on_message``
       plan. A frame with no matching event name routes to the
       wildcard handler (``"*"``) when present, or sends a structured
       error frame and keeps the connection open.
    6. On peer disconnect or server-initiated close, run
       ``@on_disconnect`` if declared — then finalize request-scoped
       providers (same as the HTTP dispatch path).
    """
    if member is None:
        # Pull the opening ``websocket.connect`` message off the ASGI queue.
        opening = await receive()
        if opening.get("type") != "websocket.connect":
            # Some servers send a spurious message type. Close silently.
            await send({"type": "websocket.close", "code": 1011})
            return

    path = scope.get("path", "/")
    if ws_router.config.match_raw_path:
        path = raw_routing_path(scope.get("raw_path"), path)
    host_params: dict[str, str] = {}
    if member is not None:
        gateway, params, host_params = member
    else:
        try:
            if ws_router.has_hosts:
                entry, params, host_params = ws_router.find_host("WEBSOCKET", path, _scope_host(scope))
            else:
                entry, params = ws_router.find("WEBSOCKET", path)
        except Exception:
            # Route miss: reject the handshake. 1008 = policy violation;
            # clients that care about the exact reason get the structured
            # code in the close frame.
            await send({"type": "websocket.close", "code": 1008})
            return
        found = gateways.get(entry.handler_key[1])
        if found is None:
            await send({"type": "websocket.close", "code": 1008})
            return
        gateway = found
        if gateway.shared is not None:
            await _serve_shared(
                app,
                gateways,
                ws_router,
                (gateway, params, host_params),
                scope,
                receive,
                send,
                global_ws_guards=global_ws_guards,
                global_ws_interceptors=global_ws_interceptors,
                connection=connection,
            )
            return

    # The connection's context (opened by ``LaurenApp``): the gateway's route template is
    # its low-cardinality label, the gateway class its controller.
    ws_ctx: RequestContext | None = _CURRENT.get()
    if ws_ctx is not None:
        ws_ctx.route = ws_ctx._prefix + gateway.path_template
        ws_ctx.controller = gateway.controller_cls.__name__
        if gateway.owning_module is not None:
            ws_ctx.module = gateway.owning_module.__name__

    ws = WebSocket(
        scope=scope,
        receive=receive,
        send=send,
        path_template=gateway.path_template,
        path_params=params,
        app_state=app._app_state,
        json_encoder=app._json_encoder,
        connection=connection,
    )
    if member is None:  # else the transport is the one connection to end at shutdown
        app._ws_open.add(ws)
        if isinstance(send, LimitedSend):
            send.on_stall = ws._stalled
    if host_params:
        ws.host_params = dict(host_params)
    if gateway.version is not None:
        ws.api_version = gateway.version
    protocol = gateway.protocol
    ws._protocol = protocol
    if member is not None:
        protocol.bind(ws)
    # Outbound events are validated under ``debug=`` and in ``WsTestClient`` sessions.
    ws._emits = gateway.emits_checked if scope.get(TEST_SESSION_KEY) else gateway.emits
    ws._event_arguments = gateway.event_arguments

    request_cache: dict[type, Any] = {}
    # EventPublisher (lauren.events) joins this connection's DI scope through it.
    ws._lauren_request_cache = request_cache  # type: ignore[attr-defined]
    if ws_ctx is not None:
        # ``ModuleRef.resolve`` of a request-scoped token reaches this connection's scope here.
        ws_ctx._lease = ScopeRef(request_cache, {WebSocket: ws, type(ws): ws})
    container = app._container
    owning_module = gateway.owning_module

    logger = app._logger

    # Message guards and interceptors the container keeps for at least this connection
    # (see ``_resolve_policy``).
    held_policies: dict[type, Any] = {}

    async def _resolve_policy(policy_cls: type) -> Any:
        """The guard or interceptor instance ``container.resolve`` answers, without asking it on every frame.

        Only an instance the container itself keeps under its own class (a
        singleton, or one scoped to this connection) is remembered, and only for as
        long as the container still keeps that one; a transient one is built per frame.
        """
        held = held_policies.get(policy_cls)
        if held is not None and container.holds(policy_cls, held, request_cache):
            return held
        policy = await container.resolve(
            policy_cls,
            request_cache=request_cache,
            framework_values=_fv,
            owning_module=owning_module,
        )
        if container.holds(policy_cls, policy, request_cache):
            held_policies[policy_cls] = policy
        return policy

    def _run_hook(
        fn: Callable[..., Any],
        extractions: tuple[Extraction, ...],
        *,
        extra_values: dict[str, Any] | None = None,
        message: tuple[CompiledMessage, str, Any] | None = None,
    ) -> Awaitable[Any]:
        """Bind extractor plan → kwargs and invoke one hook.

        A plain function returning the awaitable of the work, so a frame costs
        no extra coroutine layer.

        ``extra_values`` lets the message dispatcher forward a pre-
        validated payload under the handler's body parameter, bypassing
        the generic extractor pipeline for the JSON frame since the
        payload came from the wire rather than an HTTP body.

        ``message`` — ``(compiled, event, payload)`` — is passed by the
        frame dispatchers so a handler's method-level guards and
        interceptors run around it; handlers without any skip straight to
        the call.
        """
        if message is not None and (message[0].guards or message[0].interceptors):
            return _run_message_chain(*message, extra_values or {})
        if message is None and fn in gateway.guarded_handlers:
            raise RuntimeError(
                f"{getattr(fn, '__qualname__', fn)} has message-level guards or interceptors but was "
                "invoked without its frame context; refusing to run it unguarded"
            )
        return _call_hook(fn, extractions, extra_values or {})

    async def _call_hook(
        fn: Callable[..., Any],
        extractions: tuple[Extraction, ...],
        extra_values: dict[str, Any],
    ) -> Any:
        kwargs, remaining = _bind_local_kwargs(ws, extractions, extra_values)
        if remaining:
            await _extract_ws_kwargs(ws, remaining, container, request_cache, owning_module, kwargs)
        # Use the descriptor protocol: ``__get__(instance, cls)`` produces
        # the correctly bound callable for every binding style without an
        # explicit branch — staticmethod, classmethod, plain function, and
        # custom descriptors all behave correctly.
        _descriptor = gateway.raw_descriptors.get(fn, fn)
        result = _descriptor.__get__(controller, gateway.controller_cls)(**kwargs)
        if _inspect.isawaitable(result):
            result = await result
        return result

    async def _run_message_chain(
        compiled: CompiledMessage,
        event: str,
        payload: Any,
        extra_values: dict[str, Any],
    ) -> Any:
        """Run one frame through its handler's guards, then interceptors, then the handler.

        A guard returning a falsy value denies the frame with an error built
        from its ``deny_error`` (``forbidden`` by default); a guard raising
        an :class:`HTTPError` denies it with that error. Either way the handler
        does not run: :class:`_Denied` carries the error to the frame dispatcher,
        which answers (a correlated reply, an error frame, or a close). Any
        other exception propagates like a handler error. Returns the handler's
        value, as transformed by the interceptors.
        """
        msg_ctx = WsMessageContext(
            request=_ws_ctx.request,
            connection=ws,
            handler_class=gateway.controller_cls,
            handler_func=compiled.handler_fn,
            route_template=gateway.path_template,
            metadata=compiled.metadata,
            event=event,
            payload=payload,
            request_context=_CURRENT.get(),
        )
        for guard_cls in compiled.guards:
            guard = await _resolve_policy(guard_cls)
            try:
                allowed = await guard.can_activate(msg_ctx)
            except HTTPError as denial:
                raise _Denied(denial) from denial
            if not allowed:
                raise _Denied(
                    app._guard_denial(
                        guard_cls,
                        message=f"guard {guard_cls.__name__} denied the message",
                        detail={"guard": guard_cls.__name__, "event": event},
                    )
                )

        async def _invoke_handler() -> Any:
            return await _call_hook(compiled.handler_fn, compiled.extractions, extra_values)

        if not compiled.interceptors:
            return await _invoke_handler()
        chain = CallHandler(_invoke_handler)
        for interceptor_cls in reversed(compiled.interceptors):
            chain = _layer(await _resolve_policy(interceptor_cls), msg_ctx, chain)
        return await chain.handle()

    # ``@on_connect`` completed (a gateway without one: the connection was accepted), so
    # ``@on_disconnect`` is due, once, however the connection ends.
    opened = False

    async def _run_on_disconnect() -> None:
        if gateway.on_disconnect is None:
            return
        try:
            await _run_hook(gateway.on_disconnect, gateway.on_disconnect_extractions)
        except Exception:
            _stdlib_logging.getLogger("lauren").exception("Error in @on_disconnect handler")

    async def _abandon() -> None:
        """End a connection that does not reach the message loop."""
        try:
            if opened:
                await _run_on_disconnect()
        finally:
            await _release_connection(ws, container, request_cache)

    # ---- Guards + @on_connect (+ interceptors) ----
    #
    # Effective chains: global guards run FIRST (same as HTTP), then
    # class-level guards, then the ``@on_connect`` method's own guards.
    # Interceptors follow the same outermost-first ordering used by the
    # HTTP interceptor chain.
    #
    # Lazy imports here to avoid circular dependency at module load time:
    #   _ws_runtime → reflect._reader → reflect/__init__.py → reflect._context
    #               → _ws_runtime  [cycle!]
    from .reflect._composer import _layer, apply_guards, apply_interceptors  # noqa: PLC0415

    _effective_guards: tuple[type, ...] = (
        tuple(global_ws_guards or ()) + gateway.guards + gateway.on_connect_guards
    )
    _effective_interceptors: tuple[type, ...] = (
        tuple(global_ws_interceptors or ()) + gateway.interceptors + gateway.on_connect_interceptors
    )

    # Build a WsConnectionContext from the upgrade-request data so that
    # guards and interceptors receive the same duck-typed interface as
    # ExecutionContext.request (headers, path, method, …).
    _ws_ctx = WsConnectionContext(
        request=WsUpgradeRequest(
            headers=ws.headers,
            path=ws.path,
            path_params=dict(ws.path_params),
            host_params=MappingProxyType(dict(ws.host_params)),
            query_string=scope.get("query_string", b"").decode("latin-1"),
            state=ws.state,
            app_state=ws.app_state,
            client=ws._client,
            scheme=ws.scheme,
            host=ws.host,
            port=ws.port,
            root_path=ws.root_path,
            _urls=ws._urls,
            _lauren_raw_path=path if ws_router.config.match_raw_path else None,
        ),
        connection=ws,
        handler_class=gateway.controller_cls,
        route_template=gateway.path_template,
        metadata=gateway.metadata,
        request_context=ws_ctx,
    )

    ws._context = _ws_ctx

    # Resolve the framework_values map for DI lookups within guards/interceptors.
    _fv: dict[type, Any] = {WebSocket: ws, type(ws): ws}

    # The connection reached the message loop, whose own cleanup takes over from ``_abandon``.
    established = False

    try:
        # Resolve the gateway instance. REQUEST scope means the container
        # caches the instance inside ``request_cache`` so every hook on
        # this connection shares the same gateway object.
        controller = await container.resolve(
            gateway.controller_cls,
            request_cache=request_cache,
            framework_values=_fv,
            owning_module=owning_module,
        )

        # --- Guard check (before accepting the connection) ---
        if _effective_guards:
            _denied_by: list[type] = []
            _allowed = await apply_guards(
                _effective_guards,
                _ws_ctx,
                container=container,
                request_cache=request_cache,
                framework_values=_fv,
                owning_module=owning_module,
                on_denied=_denied_by.append,
            )
            if not _allowed:
                # A guard may already have closed with its own code
                # (``await ctx.connection.close(4401)``); never send a
                # second close frame. WebSocket closes carry no HTTP
                # status: the denying guard's ``deny_error`` code becomes
                # the close reason.
                if ws.connection_state != ws.STATE_CLOSED:
                    close_frame: dict[str, Any] = {"type": "websocket.close", "code": 1008}
                    if _denied_by:
                        close_frame["reason"] = _denial_reason(app, _denied_by[0])
                    await _refuse(send(close_frame))
                return

        # --- Subprotocol negotiation: the client must offer one the protocol speaks ---
        acceptable, selected = negotiate_subprotocol(protocol, ws.client_subprotocols)
        if not acceptable:
            await _refuse(send({"type": "websocket.close", "code": 1002, "reason": "subprotocol_mismatch"}))
            logger.warn(
                f"WebSocket handshake rejected: none of {list(ws.client_subprotocols)} is a "
                f"subprotocol of {protocol.name} ({list(protocol.subprotocols)})",
                context="WebSocket",
                path=path,
            )
            return
        ws._negotiated_subprotocol = selected

        # --- @on_connect (optionally wrapped by interceptors) ---
        async def _run_connect() -> Any:
            """Run @on_connect + auto-accept; innermost of the interceptor chain."""
            nonlocal opened
            if gateway.on_connect is not None:
                await _run_hook(gateway.on_connect, gateway.on_connect_extractions)
                opened = True
            if ws.connection_state == ws.STATE_CONNECTING:
                await ws.accept()
            opened = True

        if _effective_interceptors:
            await apply_interceptors(
                _effective_interceptors,
                _run_connect,
                _ws_ctx,
                container=container,
                request_cache=request_cache,
                framework_values=_fv,
                owning_module=owning_module,
            )
        else:
            await _run_connect()
        established = True

    except WebSocketError as exc:
        # Only send a close frame if the gateway hook didn't already close the
        # connection itself (e.g. ``await ws.close(...)`` followed by raising
        # ``WebSocketDisconnect``).
        if ws.connection_state != ws.STATE_CLOSED:
            await _refuse(send({"type": "websocket.close", "code": exc.close_code}))
        logger.warn(
            f"WebSocket handshake rejected: {exc.message}",
            context="WebSocket",
            path=path,
            error=type(exc).__name__,
        )
        return
    except Exception as exc:
        if isinstance(exc, ForbiddenError) and getattr(exc, "_lauren_ws_denial", False):
            # A topic policy (``lauren.channels``) refused a join in ``@on_connect``.
            await _refuse(ws.close(code=1008, reason=exc.code))
        else:
            # Any unexpected error during @on_connect → internal error
            # close. The hook machinery itself shouldn't leak exceptions to
            # the wire, so we log with traceback but send only the code.
            _stdlib_logging.getLogger("lauren").exception("Error in @on_connect")
            if ws.connection_state != ws.STATE_CLOSED:
                await _refuse(send({"type": "websocket.close", "code": 1011}))
        return
    finally:
        # However the connection ends before its message loop: refused, failed, cancelled, or
        # with a client that was gone when it should be told.
        if not established:
            await _abandon()

    # The connection is up (not closed by ``@on_connect`` itself): tell listeners.
    accepted = ws_ctx is not None and ws.connected
    signals = ws_ctx._obs.signals if ws_ctx is not None else None

    def _closed_event(close_code: int | None) -> WebSocketClosed | None:
        """The event that ends the connection, or ``None`` when nobody is to be told."""
        if not accepted or signals is None or not signals.wants(WebSocketClosed):
            return None
        assert ws_ctx is not None
        duration = _time.perf_counter() - ws_ctx.started_at
        return WebSocketClosed(context=ws_ctx, close_code=close_code, duration_s=duration)

    # ---- Message dispatch loop ----

    async def _on_frame_error(exc: Exception) -> None:
        """Report a failed frame: a correlated error reply, or an uncorrelated error frame."""
        frame: InboundFrame | None = None
        if isinstance(exc, _FrameFailure):
            frame, exc = exc.frame, exc.error
        if isinstance(exc, _Denied):
            await _emit_error_frame(ws, exc.error)
            return
        if frame is None and getattr(exc, "_lauren_ws_denial", False):
            await _emit_error_frame(ws, exc)  # type: ignore[arg-type]
            return
        if isinstance(exc, WebSocketError) or (frame is not None and isinstance(exc, LaurenError)):
            # Validation + protocol errors (and, for a frame with a ``ref``, any
            # Lauren error such as an ``HTTPError``): answer with the error
            # itself; don't close unless the handler opted to.
            if frame is None:
                await _emit_error_frame(ws, exc)  # type: ignore[arg-type]
            else:
                await _send_error_reply(ws, protocol, frame, exc)  # type: ignore[arg-type]
            return
        handled = False
        if gateway.on_error is not None:
            try:
                await _run_hook(
                    gateway.on_error,
                    gateway.on_error_extractions,
                    extra_values={
                        "__ws_error__": exc,
                    },
                )
                handled = True
            except Exception:
                _stdlib_logging.getLogger("lauren").exception("Error in @on_error handler")
        if frame is not None:
            # Exactly one reply per frame with a ``ref``, handled or not.
            if not handled:
                _stdlib_logging.getLogger("lauren").error(
                    "Unhandled error in @on_message handler", exc_info=exc
                )
            await _send_error_reply(
                ws,
                protocol,
                frame,
                _coded_error("internal_error", "internal error", {"type": type(exc).__name__}),
            )
        elif not handled:
            _stdlib_logging.getLogger("lauren").error("Unhandled error in @on_message handler", exc_info=exc)
            await _emit_error_frame(
                ws,
                WebSocketError(
                    "internal error",
                    detail={"type": type(exc).__name__},
                ),
            )

    disconnect_reason: WebSocketDisconnect | None = None
    cancelled = False
    limits = gateway.limits if member is None else None
    limiter = (
        RateLimiter(limits.messages_per_second, limits.bucket_capacity)
        if limits is not None and limits.messages_per_second is not None
        else None
    )
    idle_timeout = limits.idle_timeout if limits is not None else None
    heartbeat_interval = (
        gateway.heartbeat or getattr(protocol, "heartbeat_interval", None) if member is None else None
    )
    heartbeat_timeout = getattr(protocol, "heartbeat_timeout", None) if heartbeat_interval else None
    # The reader only races a stop signal when something can end the connection
    # from outside it (an idle timeout, a missed heartbeat ack); otherwise the
    # plain ``await ws.receive()`` fast path stays.
    managed = idle_timeout is not None or heartbeat_timeout is not None
    if managed and ws._send_lock is None:
        ws._send_lock = asyncio.Lock()  # tells whether a handler is stuck, see ``ws._stuck``
    stop: asyncio.Event | None = asyncio.Event() if managed else None
    reader = _Reader(ws, stop, idle_timeout) if stop is not None else None
    heartbeat_task: asyncio.Task[None] | None = None
    runner: _FrameRunner | None = None
    if gateway.concurrency is not None and gateway.concurrency.max_in_flight > 1:
        if ws._send_lock is None:
            ws._send_lock = asyncio.Lock()
        runner = _FrameRunner(gateway, ws, _run_hook, _on_frame_error)
    try:
        if accepted and signals is not None and signals.wants(WebSocketConnected):
            await signals._emit_to_all(
                WebSocketConnected(context=ws_ctx, subprotocol=ws._negotiated_subprotocol)
            )
        if heartbeat_interval:
            ws._heartbeat_ack = asyncio.Event()
            heartbeat_task = asyncio.create_task(
                _heartbeat_loop(ws, protocol, heartbeat_interval, heartbeat_timeout, stop)
            )
        with anyio.CancelScope() as ws._read_scope:  # ``ws._abort`` ends a loop waiting for its peer
            while ws.connected and ws._ending is None:
                try:
                    if reader is not None:
                        received = await reader.next()
                        if received is None:
                            break
                        if received is _IDLE:
                            await ws._hang_up(1001, "idle_timeout")
                            break
                        msg = received
                    else:
                        msg = await ws.receive()
                except WebSocketDisconnect as exc:
                    disconnect_reason = exc
                    break

                mtype = msg.get("type")
                if mtype != "websocket.receive":
                    # Other ASGI message types are rare here; just ignore
                    # and loop — the standard says only ``receive`` and
                    # ``disconnect`` flow from client → server.
                    continue

                if limits is not None:
                    verdict = await _check_limits(ws, gateway, limits, limiter, msg)
                    if verdict == _FRAME_DROPPED:
                        continue
                    if verdict == _FRAME_CLOSED:
                        break

                ws._busy = True
                try:
                    if runner is not None:
                        await runner.feed(msg)
                    elif "bytes" in msg and msg["bytes"] is not None:
                        await _dispatch_binary(gateway, _run_hook, msg["bytes"], ws)
                    elif "text" in msg and msg["text"] is not None:
                        await _dispatch_text(gateway, _run_hook, msg["text"], ws)
                except WebSocketDisconnect as exc:
                    disconnect_reason = exc
                    break
                except Exception as exc:
                    await _on_frame_error(exc)
                finally:
                    ws._busy = False
        if ws._ending is not None and ws.connected:  # the app is shutting down
            if runner is not None:
                await runner.finish()
            try:
                await ws._hang_up(*ws._ending)
            except Exception:
                pass  # the transport is gone; the connection counts as closed
    except asyncio.CancelledError:
        cancelled = True
        raise
    finally:
        try:
            try:
                # The heartbeat and the reader's stop watcher end with the loop.
                if reader is not None:
                    reader.close()
                if heartbeat_task is not None:
                    heartbeat_task.cancel()
                    await asyncio.gather(heartbeat_task, return_exceptions=True)
                # In-flight frames are cancelled and drained before ``@on_disconnect`` runs.
                if runner is not None:
                    await runner.close()
                # ---- @on_disconnect + scope cleanup ----
                await _run_on_disconnect()
                # If the loop exited without peer disconnect, ensure we emitted
                # a close frame so the client doesn't hang.
                if ws.connected:
                    try:
                        await ws._hang_up(*(ws._ending or (_CANCELLED_CLOSE_CODE if cancelled else 1000,)))
                    except Exception:
                        pass
            finally:
                await _release_connection(ws, container, request_cache)
        except asyncio.CancelledError:
            cancelled = True
            raise
        finally:
            # Reached even when the cleanup itself was cancelled.
            close_code = disconnect_reason.close_code if disconnect_reason is not None else ws.close_code
            if close_code is None and cancelled:
                close_code = ws._ending[0] if ws._ending is not None else _CANCELLED_CLOSE_CODE
            # Publish the disconnect code on the app logger for observability.
            logger.log(
                f"WebSocket closed {path} code={close_code}",
                context="WebSocket",
                path=path,
                code=close_code,
            )
            closed = _closed_event(close_code)
            if closed is not None:
                assert signals is not None
                if cancelled:
                    signals.emit_sync(closed)  # a listener must not hold up the cancellation
                else:
                    await signals._emit_to_all(closed)


async def _serve_shared(
    app: Any,
    gateways: dict[str, CompiledGateway],
    ws_router: Router,
    member: tuple[CompiledGateway, dict[str, str], dict[str, str]],
    scope: dict[str, Any],
    receive: Callable[[], Awaitable[dict[str, Any]]],
    send: Callable[[dict[str, Any]], Awaitable[None]],
    *,
    global_ws_guards: list[type] | None,
    global_ws_interceptors: list[type] | None,
    connection: WsConnectionInfo | None,
) -> None:
    """Serve a connection that several gateways share (see :class:`SharedPath`).

    This loop owns the transport: it accepts it, applies the limits and the heartbeat,
    and hands every other frame to the protocol's session. The session starts a gateway
    when the client asks for it, and each one runs through :func:`handle_websocket` in a
    task of its own, with its own guards, DI scope, hooks and request context.

    When the app shuts down (``ws._ending``) the loop stops reading. The gateways finish
    what was read, then the transport closes with the policy's code, once for all of them.
    """
    gateway, params, host_params = member
    shared = gateway.shared
    assert shared is not None
    context = _CURRENT.get()
    if context is not None:
        context.route = context._prefix + gateway.path_template

    transport = asyncio.current_task()

    async def serve(
        key: str,
        member_scope: dict[str, Any],
        member_receive: Callable[[], Awaitable[dict[str, Any]]],
        member_send: Callable[[dict[str, Any]], Awaitable[None]],
    ) -> None:
        own = context.child("websocket") if context is not None else None
        if own is not None:
            own._token = _CURRENT.set(own)
        try:
            with app._ws_open.carried_by(transport):
                await handle_websocket(
                    app,
                    gateways,
                    ws_router,
                    member_scope,
                    member_receive,
                    member_send,
                    global_ws_guards=global_ws_guards,
                    global_ws_interceptors=global_ws_interceptors,
                    connection=connection,
                    member=(shared.gateways[key], params, host_params),
                )
        finally:
            if own is not None and own._token is not None:
                own._lease = None
                _CURRENT.reset(own._token)
                own._token = None

    ws = WebSocket(
        scope=scope,
        receive=receive,
        send=send,
        path_template=gateway.path_template,
        path_params=params,
        app_state=app._app_state,
        json_encoder=app._json_encoder,
        connection=connection,
    )
    app._ws_open.add(ws)
    if isinstance(send, LimitedSend):
        send.on_stall = ws._stalled
    if shared.endpoint.forget is not None:
        app._ws_open.forget_at_shutdown(shared.endpoint.forget)
    stop = asyncio.Event()
    session = shared.endpoint.connect(ws, serve, stop)
    ws._protocol = session
    ws._heartbeat_ack = asyncio.Event()
    limits = gateway.limits
    limiter = (
        RateLimiter(limits.messages_per_second, limits.bucket_capacity)
        if limits is not None and limits.messages_per_second is not None
        else None
    )
    reader: _Reader | None = None
    heartbeat_task: asyncio.Task[None] | None = None
    cancelled = False
    try:
        await ws.accept()
        reader = _Reader(ws, stop, limits.idle_timeout if limits is not None else None)
        interval = gateway.heartbeat or session.heartbeat_interval
        if interval:
            heartbeat_task = asyncio.create_task(
                _heartbeat_loop(ws, session, interval, session.heartbeat_timeout, stop)
            )
        with anyio.CancelScope() as ws._read_scope:  # ``ws._end`` ends a loop waiting for its peer
            while ws.connected and ws._ending is None:
                msg = await reader.next()
                if msg is None:
                    break
                if msg is _IDLE:
                    await ws._hang_up(1001, "idle_timeout")
                    break
                if msg.get("type") != "websocket.receive":
                    continue
                if limits is not None:
                    verdict = await _check_limits(ws, gateway, limits, limiter, msg)
                    if verdict == _FRAME_DROPPED:
                        continue
                    if verdict == _FRAME_CLOSED:
                        break
                ws._busy = True  # a full gateway holds up the reader, so a late ack is not the peer's fault
                try:
                    data, text = msg.get("bytes"), msg.get("text")
                    if data is not None:
                        await session.feed(data)
                    elif text is not None:
                        frame = session.decode(text)
                        if isinstance(frame, InboundFrame):
                            await session.feed(frame.raw)
                        elif frame is not None:
                            await _handle_control(ws, frame)
                except WebSocketDisconnect:
                    raise
                except Exception as exc:
                    if not ws.connected:  # closing failed because the peer was already gone
                        _stdlib_logging.getLogger("lauren").debug(
                            "WebSocket transport already gone", exc_info=True
                        )
                        break
                    _stdlib_logging.getLogger("lauren").exception("Error in a shared WebSocket connection")
                    await _emit_error_frame(
                        ws, WebSocketError("internal error", detail={"type": type(exc).__name__})
                    )
                finally:
                    ws._busy = False
        if ws._ending is not None and ws.connected:  # the app is shutting down
            ws._busy = True  # nobody reads the peer's heartbeat acks any more
            await session.finish(*ws._ending)
    except WebSocketDisconnect:
        pass  # the peer left; ``ws.close_code`` has its code
    except asyncio.CancelledError:
        cancelled = True
        raise
    finally:
        try:
            if reader is not None:
                reader.close()
            if heartbeat_task is not None:
                heartbeat_task.cancel()
                await asyncio.gather(heartbeat_task, return_exceptions=True)
            if ws.connected:
                closing = ws._ending or ((_CANCELLED_CLOSE_CODE, "") if cancelled else session.closing)
                try:
                    await ws._hang_up(*closing)  # ``stop`` may mean that the peer does not read
                except Exception:
                    _stdlib_logging.getLogger("lauren").debug(
                        "WebSocket transport already gone", exc_info=True
                    )
        finally:
            await session.close(ws.close_code or 1006, cancel=cancelled)


#: The close code of a connection whose task was cancelled: "going away" (RFC 6455 §7.4.1).
_CANCELLED_CLOSE_CODE = 1001

#: ``_Reader.next`` result: no frame arrived within ``idle_timeout``.
_IDLE: Any = object()

#: ``_check_limits`` verdicts.
_FRAME_OK, _FRAME_DROPPED, _FRAME_CLOSED = 0, 1, 2


class _Reader:
    """Reads frames while watching for a reason to stop (idle timeout, missed heartbeat).

    ``next()`` returns the next ASGI message, :data:`_IDLE` when none arrived
    within ``idle_timeout``, or ``None`` once ``stop`` was set (the connection
    was closed from outside the loop). A peer disconnect raises
    :class:`WebSocketDisconnect`, as ``ws.receive()`` does.
    """

    __slots__ = ("_ws", "_idle", "_stopper", "_wake", "_deadline", "_timer")

    def __init__(self, ws: WebSocket, stop: asyncio.Event, idle_timeout: float | None) -> None:
        self._ws = ws
        self._idle = idle_timeout
        self._stopper: asyncio.Future[Any] = asyncio.ensure_future(stop.wait())
        self._stopper.add_done_callback(self._rouse)
        #: What ``next`` waits on: resolved by an arrived message, ``stop`` or the idle timer.
        self._wake: asyncio.Future[None] | None = None
        self._deadline = 0.0
        #: One timer serves every wait: when it fires early for the current one, it is set again.
        self._timer: asyncio.TimerHandle | None = None

    async def next(self) -> Any:
        if self._stopper.done():
            return None
        # The message is received in a task of its own: a timeout that races an arriving
        # message only wakes this one, and finds the message there.
        receiving = start_task(self._ws.receive())
        if receiving.done():
            return receiving.result()
        loop = asyncio.get_running_loop()
        self._wake = wake = loop.create_future()
        # Bound to this wait: run late, it must not wake the next one.
        receiving.add_done_callback(functools.partial(self._resolve, wake))
        if self._idle is not None:
            self._deadline = loop.time() + self._idle
            if self._timer is None:
                self._timer = loop.call_at(self._deadline, self._check_idle)
        try:
            await wake
            if not receiving.done() and not self._stopper.done():
                await asyncio.sleep(0)  # timed out: a message arriving this very moment still counts
        except BaseException:
            receiving.cancel()
            raise
        finally:
            self._wake = None
        if receiving.done():
            return receiving.result()
        receiving.cancel()
        await asyncio.gather(receiving, return_exceptions=True)
        if self._stopper.done():
            return None
        if not receiving.cancelled() and receiving.exception() is None:
            return receiving.result()  # it arrived after all
        return _IDLE

    @staticmethod
    def _resolve(wake: asyncio.Future[None], _done: Any) -> None:
        if not wake.done():
            wake.set_result(None)

    def _rouse(self, _done: Any = None) -> None:
        if self._wake is not None:
            self._resolve(self._wake, _done)

    def _check_idle(self) -> None:
        self._timer = None
        if self._wake is None:
            return  # a frame is being handled: the next wait sets a new timer
        loop = asyncio.get_running_loop()
        if loop.time() < self._deadline:
            self._timer = loop.call_at(self._deadline, self._check_idle)
        else:
            self._rouse()

    def close(self) -> None:
        self._stopper.cancel()
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None


async def _heartbeat_loop(
    ws: WebSocket, protocol: Any, interval: float, timeout: float | None, stop: asyncio.Event | None
) -> None:
    """Send the protocol's heartbeat frame every ``interval`` seconds; close on a missed ack.

    With a ``timeout`` the peer must answer (``heartbeat_ack``) in time or the
    connection closes with 1001. A sequential handler that is still running
    cannot read the ack, so a timeout while one runs is not held against the peer.
    """
    ack = ws._heartbeat_ack
    assert ack is not None
    try:
        while True:
            await asyncio.sleep(interval)
            frame = protocol.heartbeat()
            if frame is None or not ws.connected:
                return
            ack.clear()
            try:
                async with asyncio.timeout(timeout):
                    await ws.send_frame(frame)
            except TimeoutError:  # it takes nothing, whatever a handler is doing
                ws._lost = True
                await ws._abort(1001, "heartbeat_timeout")
                if stop is not None:
                    stop.set()
                return
            if timeout is None:
                continue
            try:
                await asyncio.wait_for(ack.wait(), timeout)
            except asyncio.TimeoutError:
                if not ws._busy:
                    ws._lost = True
                    await ws._hang_up(1001, "heartbeat_timeout")
                    if stop is not None:
                        stop.set()
                    return
    except asyncio.CancelledError:
        raise
    except Exception:  # the socket went away under us; the frame loop reports the disconnect
        return


class _Lane(asyncio.Lock):
    """The lock of one ordering lane; ``users`` counts the frames that hold it or wait for it."""

    users = 0


class _Pending:
    """A frame between being read and being done."""

    __slots__ = ("frame", "task", "cancelled")

    def __init__(self, frame: InboundFrame) -> None:
        self.frame = frame
        #: The task handling the frame, once it has begun to.
        self.task: asyncio.Task[Any] | None = None
        self.cancelled = False


class _FrameRunner:
    """Runs a connection's frames concurrently (``WsConcurrency(max_in_flight > 1)``).

    The frame loop only reads and decodes: a control frame (``$cancel``,
    heartbeats) is acted on at once, any other frame starts its task as soon as
    one of ``max_in_flight`` slots is free. Behind them waits a lookahead of
    ``max_in_flight + 1`` frames; beyond that the loop stops reading, so the
    transport pushes back instead of the server buffering. A frame that ends
    hands its slot to the oldest waiting one. Frames in the same ordering lane
    take a per-lane lock in arrival order, so they run strictly one after another;
    a lane exists only while a frame uses it. Everything kept here is bounded by the
    frames in flight, whatever ordering keys and refs the client sends.
    ``close`` cancels everything still running and waits ``drain_timeout``.
    """

    def __init__(
        self,
        gateway: CompiledGateway,
        ws: WebSocket,
        run_hook: Callable[..., Awaitable[Any]],
        on_error: Callable[[Exception], Awaitable[None]],
    ) -> None:
        concurrency = gateway.concurrency
        assert concurrency is not None
        self._gateway = gateway
        self._ws = ws
        self._run_hook = run_hook
        self._on_error = on_error
        self._concurrency = concurrency
        self._lookahead = concurrency.max_in_flight + 1
        self._waiting: deque[_Pending] = deque()
        #: Set while the frame loop waits for the lookahead to have room.
        self._room: asyncio.Future[None] | None = None
        self._lanes: dict[Any, _Lane] = {}
        self._tasks: dict[asyncio.Task[None], _Pending] = {}
        self._closed = False

    async def feed(self, msg: dict[str, Any]) -> None:
        """Decode one received message; run control frames now, start or queue everything else."""
        data = msg.get("bytes")
        if data is not None:
            frame: Any = InboundFrame(BINARY_EVENT, data, None, True, data)
        else:
            text = msg.get("text")
            if text is None:
                return
            frame = self._gateway.protocol.decode(text)
            if frame is None:
                return
            if isinstance(frame, ControlFrame):
                if frame.kind == "cancel":
                    self.cancel(frame.ref)
                else:
                    await _handle_control(self._ws, frame)
                return
        pending = _Pending(frame)
        if len(self._waiting) >= self._lookahead:
            self._room = asyncio.get_running_loop().create_future()
            try:
                await self._room
            finally:
                self._room = None
        if len(self._tasks) < self._concurrency.max_in_flight:
            self._start(pending)  # nothing waits while a slot is free
        else:
            self._waiting.append(pending)

    def cancel(self, ref: Any) -> None:
        """Cancel the frame with this ``ref``, running or still queued; an unknown ref is ignored.

        When a client reuses the ref of a frame that is not done, the older frame is the one cancelled.
        """
        if ref is None:
            return
        for pending in (*self._tasks.values(), *self._waiting):
            if pending.frame.ref == ref:
                pending.cancelled = True
                if pending.task is not None:
                    pending.task.cancel()
                return  # one that has not begun to run answers when its turn comes

    def _start(self, pending: _Pending) -> None:
        """Run a frame in a task of its own; a handler that never waits is done when this returns."""
        task = start_task(self._run(pending))
        if not task.done():
            self._tasks[task] = pending
            task.add_done_callback(self._finished)

    def _finished(self, task: asyncio.Task[None]) -> None:
        self._tasks.pop(task, None)
        if self._closed:
            return
        while self._waiting and len(self._tasks) < self._concurrency.max_in_flight:
            self._start(self._waiting.popleft())
        if self._room is not None and not self._room.done():
            self._room.set_result(None)

    async def _run(self, pending: _Pending) -> None:
        frame = pending.frame
        if pending.cancelled:
            await self._reply_cancelled(frame)
            return
        pending.task = asyncio.current_task()  # from here on ``$cancel`` interrupts it
        try:
            key = self._concurrency.lane(frame.event, frame.data)
            if key is None:
                await _dispatch_frame(self._gateway, self._run_hook, frame, self._ws)
                return
            lane = self._lanes.get(key)
            if lane is None:
                lane = self._lanes[key] = _Lane()
            lane.users += 1
            try:
                async with lane:
                    await _dispatch_frame(self._gateway, self._run_hook, frame, self._ws)
            finally:
                lane.users -= 1
                if not lane.users:  # nothing awaits in between, so a new frame never misses this one
                    self._lanes.pop(key, None)
        except asyncio.CancelledError:
            if not pending.cancelled:
                raise  # the connection is closing, not a ``$cancel``
            await self._reply_cancelled(frame)
        except WebSocketDisconnect:
            return
        except Exception as exc:
            await self._on_error(exc)

    async def _reply_cancelled(self, frame: InboundFrame) -> None:
        compiled = self._gateway.messages.get(frame.event) or self._gateway.messages.get(WILDCARD_EVENT)
        if frame.ref is None or (compiled is not None and compiled.reply_mode == "never"):
            return
        await _send_error_reply(
            self._ws,
            self._gateway.protocol,
            frame,
            _coded_error("cancelled", "the frame was cancelled", {"event": frame.event}),
        )

    async def finish(self) -> None:
        """Wait until every frame read so far has run."""
        while self._tasks:  # a finished frame starts the oldest waiting one
            await asyncio.wait(self._tasks)

    async def close(self) -> None:
        """Drop the waiting frames, cancel every running one, wait up to ``drain_timeout`` for them."""
        self._closed = True
        self._waiting.clear()
        tasks = tuple(self._tasks)
        if not tasks:
            return
        for task in tasks:
            task.cancel()
        _done, pending = await asyncio.wait(tasks, timeout=self._concurrency.drain_timeout)
        if pending:
            _stdlib_logging.getLogger("lauren").warning(
                "%d WebSocket handler(s) ignored cancellation for %.1fs after the connection closed",
                len(pending),
                self._concurrency.drain_timeout,
            )


async def _check_limits(
    ws: WebSocket,
    gateway: CompiledGateway,
    limits: WsLimits,
    limiter: RateLimiter | None,
    msg: dict[str, Any],
) -> int:
    """Apply the gateway's :class:`WsLimits` to one received message.

    Returns :data:`_FRAME_OK` to dispatch it, :data:`_FRAME_DROPPED` after
    answering a ``rate_limited`` error, or :data:`_FRAME_CLOSED` once the
    connection was closed (1009 for an oversized frame, 1008 for sustained abuse).
    """
    text = msg.get("text")
    data = msg.get("bytes")
    cap = limits.max_message_bytes
    if cap is not None:
        if data is not None:
            size = len(data)
        elif text is not None:
            chars = len(text)
            # A character is at most 4 UTF-8 bytes: only borderline text is encoded to be measured.
            size = chars if chars > cap or chars * 4 <= cap else len(text.encode("utf-8"))
        else:
            size = 0
        if size > cap:
            await ws._hang_up(1009, "message_too_big")
            return _FRAME_CLOSED
    if limiter is not None:
        verdict = limiter.consume()
        if verdict == RateLimiter.ABUSE:
            await ws._hang_up(1008, "rate_limited")
            return _FRAME_CLOSED
        if verdict == RateLimiter.REJECT:
            error = _coded_error(
                "rate_limited",
                "rate limit exceeded",
                {"messages_per_second": limits.messages_per_second, "burst": limits.bucket_capacity},
            )
            correlated: InboundFrame | None = None
            if text is not None and len(text) <= 4096:
                try:
                    decoded = gateway.protocol.decode(text)
                except Exception:
                    decoded = None
                if isinstance(decoded, InboundFrame) and decoded.ref is not None:
                    correlated = decoded
            if correlated is not None:
                await _send_error_reply(ws, gateway.protocol, correlated, error)
            else:
                await _emit_error_frame(ws, error)
            return _FRAME_DROPPED
    return _FRAME_OK


class _Denied(Exception):
    """A method-level guard denied a frame; ``error`` is the answer to send.

    Raised by the per-message chain and caught by the frame dispatcher, which
    decides whether the denial becomes a correlated reply, an error frame or a
    close. Never escapes :func:`handle_websocket`.
    """

    def __init__(self, error: LaurenError) -> None:
        super().__init__(error.message)
        self.error = error


class _FrameFailure(Exception):
    """A frame that expects a correlated reply failed; the frame loop sends the error reply."""

    def __init__(self, error: Exception, frame: InboundFrame) -> None:
        super().__init__(str(error))
        self.error = error
        self.frame = frame


#: Scope key ``WsTestClient`` sets so the runtime validates outbound events in tests.
TEST_SESSION_KEY = "lauren.testing.session"


def _coded_error(code: str, message: str, detail: dict[str, Any] | None = None) -> WebSocketError:
    """A :class:`WebSocketError` whose payload carries ``code`` (codes are data, not classes)."""
    error = WebSocketError(message, detail=detail)
    error.code = code
    return error


def _dispatch_text(
    gateway: CompiledGateway,
    run_hook: Callable[..., Awaitable[Any]],
    text: str,
    ws: WebSocket,
) -> Awaitable[None]:
    """Decode a text frame through the gateway's protocol, find the handler, run it.

    A plain function returning the awaitable of the work: decoding happens here
    and the common case hands back the dispatch coroutine itself, so a frame
    costs no extra coroutine layer.
    """
    frame = gateway.protocol.decode(text)
    if isinstance(frame, InboundFrame):
        return _dispatch_frame(gateway, run_hook, frame, ws)
    return _handle_decoded(ws, frame)


async def _handle_decoded(ws: WebSocket, frame: ControlFrame | None) -> None:
    """A frame the protocol decoded to a control frame (or dropped, ``None``)."""
    if frame is not None:
        await _handle_control(ws, frame)


async def _dispatch_binary(
    gateway: CompiledGateway,
    run_hook: Callable[..., Awaitable[Any]],
    data: bytes,
    ws: WebSocket,
) -> None:
    """Route a binary frame to ``@on_message("__binary__")``."""
    await _dispatch_frame(gateway, run_hook, InboundFrame(BINARY_EVENT, data, None, True, data), ws)


async def _handle_control(ws: WebSocket, frame: ControlFrame) -> None:
    """Act on a protocol control frame: answer a peer heartbeat, note an ack, close."""
    kind = frame.kind
    if kind == "heartbeat":
        if frame.reply is not None:
            await ws.send_frame(frame.reply)
    elif kind == "heartbeat_ack":
        if ws._heartbeat_ack is not None:
            ws._heartbeat_ack.set()
    elif kind == "close":
        await ws._hang_up(1000)
    # ``cancel`` frames only matter to a gateway that processes frames concurrently.


async def _dispatch_frame(
    gateway: CompiledGateway,
    run_hook: Callable[..., Awaitable[Any]],
    frame: InboundFrame,
    ws: WebSocket,
) -> None:
    """Run one frame under its own request context (a child of the connection's) and report it.

    ``current_context()`` inside the handler is a ``kind="websocket"`` child whose
    ``baggage["event"]`` is the frame's event; ``WebSocketMessageHandled`` follows.
    A frame that the connection loop would cancel (a ``$cancel`` frame, the
    connection closing) reports nothing.
    """
    event = frame.event
    compiled = gateway.messages.get(event) or gateway.messages.get(WILDCARD_EVENT)
    connection = _CURRENT.get()
    if connection is None:
        await _dispatch_frame_core(gateway, compiled, run_hook, frame, ws)
        return
    context = connection._message(event, _message_label(gateway, compiled) if compiled is not None else None)
    token = _CURRENT.set(context)
    started = context.started_at
    try:
        await _dispatch_frame_core(gateway, compiled, run_hook, frame, ws)
    except asyncio.CancelledError:
        _CURRENT.reset(token)
        raise
    except Exception as exc:
        _CURRENT.reset(token)
        await _report_message(
            connection, context, event, started, exc.error if isinstance(exc, _FrameFailure) else exc
        )
        raise
    else:
        _CURRENT.reset(token)
        await _report_message(connection, context, event, started, None)


def _message_label(gateway: CompiledGateway, compiled: CompiledMessage) -> str:
    """``"ChatGateway.send"``: a message handler's ``RequestContext.handler`` (built once per handler)."""
    cached = compiled.__dict__.get("_lauren_obs_label")
    if cached is None:
        cached = compiled.__dict__["_lauren_obs_label"] = (
            f"{gateway.controller_cls.__name__}.{compiled.handler_fn.__name__}"
        )
    return cached  # type: ignore[no-any-return]


async def _report_message(
    connection: RequestContext,
    context: RequestContext,
    event: str,
    started: float,
    error: BaseException | None,
) -> None:
    """Emit ``WebSocketMessageHandled`` for one frame, when somebody listens."""
    signals = connection._obs.signals
    if signals is not None and signals.wants(WebSocketMessageHandled):
        await signals.emit(
            WebSocketMessageHandled(
                context=context, event=event, duration_s=_time.perf_counter() - started, error=error
            )
        )


async def _dispatch_frame_core(
    gateway: CompiledGateway,
    compiled: CompiledMessage | None,
    run_hook: Callable[..., Awaitable[Any]],
    frame: InboundFrame,
    ws: WebSocket,
) -> None:
    """Validate one frame, run its handler and send the reply the reply mode asks for.

    A failure of a frame that expects a correlated reply is wrapped in
    :class:`_FrameFailure` so the frame loop answers with an error reply
    carrying the frame's ``ref``; any other failure propagates unchanged and is
    reported as an uncorrelated error frame, exactly as for a frame without ``ref``.
    """
    event = frame.event
    ref = frame.ref
    try:
        if compiled is None:
            raise WebSocketValidationError(
                f"no handler for event {event!r}"
                if event != BINARY_EVENT
                else "no handler for binary frames",
                detail=(
                    {"event": event, "known": list(gateway.messages.keys())}
                    if event != BINARY_EVENT
                    else {"size": len(frame.data)}
                ),
            )
        payload = frame.data
        if compiled.payload_adapter is not None and event != BINARY_EVENT:
            payload = _validate_payload(compiled, frame)
        extra: dict[str, Any] = {"__ws_frame__": frame}
        if compiled.payload_param is not None:
            extra[compiled.payload_param] = payload
        result = await run_hook(
            compiled.handler_fn,
            compiled.extractions,
            extra_values=extra,
            message=(compiled, event, payload),
        )
        mode = compiled.reply_mode
        if mode != "never" and (ref is not None or mode == "always") and ws.connected:
            await _send_reply(ws, gateway.protocol, frame, result)
    except _Denied as denied:
        if gateway.on_message_denied == "close":
            await ws._hang_up(1008, str(denied.error.code))
        elif ref is not None and (compiled is None or compiled.reply_mode != "never"):
            await _send_error_reply(ws, gateway.protocol, frame, denied.error)
        else:
            await _emit_error_frame(ws, denied.error)
    except WebSocketDisconnect:
        raise
    except Exception as exc:
        if ref is not None and (compiled is None or compiled.reply_mode != "never"):
            raise _FrameFailure(exc, frame) from exc
        raise


def _validate_payload(compiled: CompiledMessage, frame: InboundFrame) -> Any:
    """Validate a decoded frame's payload against the handler's typed ``Json[...]`` parameter.

    It came in a text frame, so strict Pydantic types take the JSON form of dates, UUIDs, ... Native
    values that a custom protocol decoded to are accepted as well (:mod:`lauren._json_rules`).
    """
    payload = frame.data
    event = frame.event
    validator = compiled.payload_adapter
    if validator is not None and hasattr(validator, "strategy"):
        try:
            if not validator.has_strict_model:
                return validator.validate(payload)
            token = from_json.set(True)
            try:
                return validator.validate(payload)
            finally:
                from_json.reset(token)
        except Exception as failure:
            from ._schema._params import ItemFailure  # noqa: PLC0415 - only a failed frame needs it

            if not isinstance(failure, ItemFailure):
                raise
            root: tuple[str, ...] = ("frame", "data") if frame.has_data else ("frame",)
            raise WebSocketValidationError.from_issues(
                [issue.prefixed(*root) for issue in failure.issues],
                event=event,
                errors=failure.errors,
                include_input=validator.runtime.include_input,
            ) from failure.cause
    if validator is not None:
        token = from_json.set(True)
        try:
            return validator.validate_python(payload if event != payload else frame.raw)
        except Exception as exc:
            _errors = getattr(exc, "errors", None)
            raise WebSocketValidationError(
                "validation error",
                detail={
                    "event": event,
                    "errors": _errors() if callable(_errors) else [str(exc)],
                },
            ) from exc
        finally:
            from_json.reset(token)
    return payload


async def _send_reply(ws: WebSocket, protocol: Any, frame: InboundFrame, result: Any) -> None:
    """Send the single ``ok`` reply to ``frame``: the handler's value, or an ack for ``None``."""
    event: str | None = None
    if isinstance(result, WsReply):
        event, result = result.event, result.data
    await ws.send_frame(
        protocol.encode_reply(frame, ok=True, data=result, event=event, encode=ws._encode_json)
    )


async def _send_error_reply(ws: WebSocket, protocol: Any, frame: InboundFrame, error: LaurenError) -> None:
    """Send the single error reply to ``frame`` (a silent no-op once the socket is gone)."""
    if not ws.connected:
        return
    payload = error.to_payload()["error"]
    try:
        try:
            out = protocol.encode_reply(frame, ok=False, error=payload, encode=ws._encode_json)
        except Exception:
            # An error detail the encoder cannot serialise must not leave the request unanswered.
            payload = {"code": payload["code"], "message": payload["message"], "detail": {}}
            out = protocol.encode_reply(frame, ok=False, error=payload, encode=ws._encode_json)
        await ws.send_frame(out)
    except Exception:  # the transport is gone: there is nobody to answer
        pass


async def _emit_error_frame(ws: WebSocket, exc: LaurenError) -> None:
    """Send ``exc`` to the client as an error frame no particular request caused.

    The default protocol writes the canonical envelope — the same
    ``{"error": {"code", "message", "detail"}}`` object as the HTTP error body,
    so clients that already parse one format need no second parser. Silent
    no-op if the socket is dead.
    """
    if not ws.connected:
        return
    try:
        await ws.send_frame(ws._protocol.encode_error(exc.to_payload()["error"], encode=ws._encode_json))
    except Exception:
        pass


async def _refuse(closing: Awaitable[None]) -> None:
    """Tell a client that its connection is not taken. It may have left: servers raise then."""
    try:
        await closing
    except Exception:
        _stdlib_logging.getLogger("lauren").debug("WebSocket already gone when refusing it", exc_info=True)


async def _release_connection(ws: WebSocket, container: DIContainer, request_cache: dict[type, Any]) -> None:
    """The end of every connection: groups and channels let go of it, then its DI scope is torn down."""
    try:
        await ws._run_close_hooks()
    finally:
        await _finalize_scope(container, request_cache)


async def _finalize_scope(
    container: DIContainer,
    request_cache: dict[type, Any],
) -> None:
    """Run @pre_destruct / aclose on every request-scoped provider.

    Uses the shared finaliser (:func:`lauren._di._scope.finalize_scope`), the
    same teardown as an HTTP request, so DB sessions / connection pools /
    user-defined request-scoped resources are torn down reliably after every
    connection — even if the handler raised.
    """
    await finalize_scope(container, request_cache, origin="websocket")


def _bind_local_kwargs(
    ws: WebSocket, extractions: tuple[Extraction, ...], extra: dict[str, Any]
) -> tuple[dict[str, Any], list[Extraction] | None]:
    """The hook arguments that need no extractor, and the extractions that still do.

    Covers the WS-specific sources (``websocket``, the frame, the raised error)
    and the pre-dispatched payload in ``extra`` — for most message handlers,
    every argument.
    """
    kwargs: dict[str, Any] = {}
    remaining: list[Extraction] | None = None
    for ext in extractions:
        if ext.source == "websocket":
            kwargs[ext.name] = ws
            continue
        if ext.source == "ws_error":
            kwargs[ext.name] = extra.get("__ws_error__")
            continue
        if ext.source == "request_context":
            kwargs[ext.name] = _CURRENT.get() or RequestContext("websocket", None, ws.path)
            continue
        if ext.source == "ws_frame":
            kwargs[ext.name] = extra.get("__ws_frame__")
            continue
        if ext.source == "ws_binary":
            # Binary payload — pulled from the ``extra`` bucket under
            # the handler's declared parameter name (not a fixed key)
            # so the dispatcher can inject whatever the user named it.
            if ext.name in extra:
                kwargs[ext.name] = extra[ext.name]
            continue
        if ext.name in extra:
            kwargs[ext.name] = extra[ext.name]
            continue
        if remaining is None:
            remaining = []
        remaining.append(ext)
    return kwargs, remaining


async def _extract_ws_kwargs(
    ws: WebSocket,
    extractions: list[Extraction],
    container: DIContainer,
    request_cache: dict[type, Any],
    owning_module: type | None,
    kwargs: dict[str, Any],
) -> None:
    """Add the arguments :func:`_bind_local_kwargs` left over to ``kwargs``.

    :func:`extract_parameter` already knows how to handle path / query /
    header / cookie / Depends on a :class:`Request`-like object. To reuse that
    path we build a small adapter that exposes the WebSocket's path_params /
    headers / query_string / state in the shape the extractor expects.
    """
    request_like = _WsRequestAdapter(ws)
    for ext in extractions:
        # ``json`` extractions are satisfied from ``extra`` above when
        # they carry the payload parameter name; if a user declared a
        # Json[...] parameter but we didn't find a payload for it
        # (e.g. an @on_connect hook), fall through and extract_parameter
        # will see an empty body and raise an appropriate error — the
        # same behaviour HTTP handlers get.
        kwargs[ext.name] = await extract_parameter(
            request_like,  # type: ignore[arg-type]
            ext,
            container=container,
            request_cache=request_cache,
            owning_module=owning_module,
            # ``ApiVersion`` reads the gateway's version from its context.
            execution_context=ExecutionContext(request=request_like)  # type: ignore[arg-type]
            if ext.source == "api_version"
            else None,
        )


class _WsRequestAdapter:
    """Minimal Request-alike view of a :class:`WebSocket`.

    :func:`extract_parameter` expects a :class:`~lauren.types.Request`-
    shaped object to pull path params, query strings, headers, cookies,
    and request state from. A WebSocket handshake carries all of those
    but not an HTTP body — this adapter surfaces them without the
    runtime having to duplicate every extractor.
    """

    __slots__ = ("_ws",)

    def __init__(self, ws: WebSocket) -> None:
        self._ws = ws

    @property
    def api_version(self) -> str | None:
        return self._ws.api_version

    @property
    def path_params(self) -> dict[str, str]:
        return self._ws.path_params

    @property
    def host_params(self) -> dict[str, str]:
        return self._ws.host_params

    @property
    def query_params(self) -> dict[str, list[str]]:
        from urllib.parse import parse_qsl

        qs = self._ws.query_string.decode("latin-1")
        out: dict[str, list[str]] = {}
        for k, v in parse_qsl(qs, keep_blank_values=True):
            out.setdefault(k, []).append(v)
        return out

    @property
    def headers(self) -> Headers:
        return self._ws.headers

    @property
    def cookies(self) -> dict[str, str]:
        header = self._ws.headers.get("cookie", "")
        out: dict[str, str] = {}
        if header:
            for pair in header.split(";"):
                if "=" in pair:
                    k, _, v = pair.partition("=")
                    out[k.strip()] = v.strip()
        return out

    @property
    def state(self) -> Any:
        return self._ws.state

    @property
    def app_state(self) -> Any:
        return self._ws.app_state

    async def body(self) -> bytes:  # pragma: no cover - handshake has no body
        return b""


__all__ = [
    "CompiledGateway",
    "CompiledMessage",
    "WsMessageContext",
    "compile_gateways",
    "handle_websocket",
    "WILDCARD_EVENT",
    "BINARY_EVENT",
]

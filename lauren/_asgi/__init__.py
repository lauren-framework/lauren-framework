"""ASGI runtime — LaurenApp and LaurenFactory."""

from __future__ import annotations

import asyncio
import functools
import inspect
import logging
import time
import uuid
from collections.abc import AsyncGenerator, Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Iterable
from urllib.parse import quote

import anyio.to_thread

from .._typing import resolve_type_hints

from .._arena import RequestArena
from .._di import INJECTABLE_META, MISS, DIContainer, InjectableMeta
from .._di._scope import finalize_scope
from .._di._overrides import active_override_plan
from .._di.custom import CustomProvider
from .._commands._registry import CommandRegistry
from .._discovery import DiscoveryIndex, build_discovery_index, registered_markers
from .._events import EventBus, compile_events, install_events
from .._http._early_hints import EXTENSION as _EARLY_HINTS, track_hints as _track_hints
from .._http._file import FileResponse
from .._http._file_body import OpenFile
from .._http._policy import (
    compile_http_policies,
    finalize_response as _finalize_http,
    parse_default_cache_control,
    require_if_match as _require_if_match,
)
from .._optional import (
    PAGINATION_DEFAULTS as _PAGINATION_DEFAULTS,
    build_pagination_plan as _build_pagination_plan,
    compile_cache_routes,
    compile_commands,
    compile_health,
    compile_scheduling,
    install_cache,
    install_channels,
    install_config,
    install_health,
    install_stores,
    is_paging_annotation as _is_paging_annotation,
    prepare_scheduling,
    resolve_pagination as _resolve_pagination,
)
from .._encoders._models import model_json, models_json
from ..serialization import (
    _ACTIVE_FALLBACK,
    JSON_FALLBACK_POLICIES,
    JSONEncoder,
    StdlibJSONEncoder,
    _FallbackPolicy,
    dataclass_dict,
    get_active_encoder,
    writes_plain_json,
)
from ..signals import (
    AppLifecycleState,
    LifecycleStateChanged,
    RequestComplete,
    RequestFinished,
    RequestReceived,
    RequestRouted,
    ShutdownBegin,
    SignalBus,
    StartupBegin,
    StartupComplete,
    get_default_bus,
)
from .._context import (
    _CURRENT as _CURRENT_CONTEXT,
    ContextScope,
    ObservabilityConfig,
    ObservabilityRuntime,
    RequestContext,
    check_observability_config,
)
from . import _observe
from ..background import BackgroundTasks as _BackgroundTasks, _BG_TASKS_ATTR
from ..context import ApplicationContext, OperationScope
from .._lifecycle import LifecycleScheduler
from .._modules import ModuleGraph
from .._routing import RouteEntry, RouteRedirect, Router, raw_routing_path
from .._routing._compose import RouteComposer, check_global_prefix, describe_conflict
from .._routing._config import RoutingConfig
from .._routing._converters import is_builtin_converter
from ..decorators import (
    CONTROLLER_META,
    EXCEPTION_HANDLER_META,
    MODULE_META,
    RAISES_META,
    RESPONSE_TUPLE_MODES,
    RESPONSE_VALIDATION_MODES,
    ROUTE_META,
    SET_METADATA,
    USE_ENCODER,
    USE_EXCEPTION_HANDLERS,
    USE_GUARDS,
    USE_INTERCEPTORS,
    USE_MIDDLEWARES,
    ControllerMeta,
    ExceptionHandlerMeta,
    RouteMeta,
)
from ..exceptions import (
    ExceptionHandlerConfigError,
    ExtractorError,
    ForbiddenError,
    GuardConfigError,
    HTTPError,
    LaurenError,
    LifecycleViolationError,
    MethodNotAllowedError,
    RouterConflictError,
    StartupError,
    UnsupportedMediaTypeError,
)
from ..extractors import (
    FieldDescriptor,
    Extraction,
    _ParamSpec,
    _is_implicit_query_type,
    _peel_optional,
    extract_parameter,
    is_pipe,
    parse_extractor_hint,
    prepare_state_extraction,
    read_state_key,
)
from .._metadata import (
    METADATA_KEYS,
    check_state_provenance,
    merge_metadata_levels,
    own_metadata,
    stack_metadata_dicts,
)
from .._validation import is_json_body_type as _is_json_body_type
from .._schema._compiler import TypeCompiler
from .._schema._markers import ValidationPolicy
from .._schema._params import (
    NATIVE as _NATIVE,
    WARN as _WARN,
    ValidationRuntime,
    build_param_plan,
    failure_weight as _failure_weight,
    merge_failures as _merge_failures,
)
from .._forms._plan import build_form_plan
from .._openapi._runtime import (
    UNSET as _OPENAPI_UNSET,
    bind_openapi as _bind_openapi,
    openapi_document as _openapi_document,
    resolve_openapi as _resolve_openapi,
)
from ..openapi import OpenAPIConfig
from .._asyncapi._runtime import (
    asyncapi_document as _asyncapi_document,
    bind_asyncapi as _bind_asyncapi,
    resolve_asyncapi as _resolve_asyncapi,
)
from ..asyncapi import AsyncAPIConfig
from .._discriminated import is_native_discriminated_union as _is_native_discriminated_union
from ..streaming import (
    FORMAT_TO_MEDIA_TYPE,
    _build_adapter,
    extract_streaming_item_type,
    negotiate_stream_format,
)
from ..sse import EventStream
from ..logging import (
    Logger,
    LogLevel,
    LogRecord,
    NullLogger,
    format_duration_ms,
)
from ..types import (
    AppState,
    CallHandler,
    CallNext,
    ClientInfo,
    ContentConfig,
    DebugConfig,
    ExecutionContext,
    Headers,
    MutableHeaders,
    Request,
    Response,
    ServerInfo,
)
from .._sessions import Session as _SessionType, configure_sessions
from .._sessions._outage import require_session
from .._pagination._base import PageResponse as _PageResponse
from .._versioning._runtime import VersionRuntime
from .._urls._forwarded import CompiledProxy, Forwarded, ProxyConfig, resolve_forwarded
from .._urls._module import (
    build_route_table as _build_route_table,
    check_signature_guards as _check_signature_guards,
    install_urls as _install_urls,
    prepare_urls as _prepare_urls,
)
from .._urls._registry import UrlBuilder
from .._urls._url import PATH_SAFE, URL, parse_authority as _parse_authority, same_site_location
from ._problem import instance_reference as _instance_reference, problem_payload as _problem_payload
from .._sse_wire import data_lines, event_line, json_line
from .._stalled import LimitedSend
from .._stream_shutdown import NO_ITEM, OpenStreams, StreamShutdown, finishing
from .._ws_shutdown import OpenConnections, WsShutdown
from ._mounts import MountLifecycle as _MountLifecycle
from ._lifetime import (
    AppLifetime,
    abandon as _abandon,
    check_app_lifetime,
    compile_policy,
    deadline_of as _deadline_of,
    is_client_gone as _is_client_gone,
    close_unread_stream as _close_unread_stream,
    send_stream as _send_stream,
)
from .._deadline import Deadline as _DeadlineType
from .._codecs._plan import (
    ContentRuntime,
    add_vary_accept as _add_vary_accept,
    compile_route_content,
    produces_structured as _produces_structured,
    resolve_content,
)
from ._contracts import (
    ResponseContractViolation,
    _coerce_result,
    compile_response_plan,
    refuse_status_tuples,
    describe_responses,
)
from ..responses import RESULT_TYPES as _RESULT_TYPES, _checked_status, _looks_like_status

if TYPE_CHECKING:
    from .._schema._received import Received, Watch
    from .._pagination import PaginationConfig, ResolvedPagination
    from .._plugins import AppOptions, LaurenPlugin, PluginRun
    from .._scheduling._module import SchedulingRuntime
    from .._sessions import SessionConfig
    from .._urls._signing import UrlSigningConfig
    from .._versioning._strategies import Versioning
    from .._wsproto import WsLimits

logger = logging.getLogger("lauren")

#: Request attribute holding the raw routing path under
#: ``RoutingConfig(match_raw_path=True)``; ``Request.reset`` clears it.
_RAW_PATH_ATTR = "_lauren_raw_path"

#: Last-resort 500 body when no encoder can render the error envelope.
_STATIC_INTERNAL_ERROR_BODY = (
    b'{"error":{"code":"internal_error","message":"internal server error","detail":{}}}'
)


class _ExceptionHandlerFailure(Exception):
    """An ``@exception_handler``'s ``catch`` raised while handling an error.

    Private to the dispatcher: it is raised by
    :meth:`LaurenApp._dispatch_exception_handlers` and always caught by the
    two error boundaries (route and request), which log both exceptions and
    render a 500. It never reaches user middleware or user code.
    """

    def __init__(self, handler: Any, original: BaseException, handler_error: BaseException) -> None:
        name = getattr(handler, "__qualname__", None) or getattr(handler, "__name__", None) or repr(handler)
        super().__init__(
            f"exception handler {name} failed while handling "
            f"{type(original).__name__}: {type(handler_error).__name__}: {handler_error}"
        )
        self.handler_name = name
        self.original = original
        self.handler_error = handler_error


# ---------------------------------------------------------------------------
# Compiled handler
# ---------------------------------------------------------------------------


@dataclass
class CompiledHandler:
    controller_cls: type
    handler_fn: Callable[..., Any]
    route_meta: RouteMeta
    path_template: str
    extractions: tuple[Extraction, ...]
    middleware_chain: tuple[type, ...]
    guards: tuple[type, ...]
    #: Route metadata merged across levels at startup (typed keys apply their
    #: merge policy) — a read-only mapping shared by every request's
    #: ``ExecutionContext``.
    metadata: Mapping[str, Any]
    #: Effective exception-handler chain for this route, ordered route
    #: → controller (globals are appended at dispatch time so that the
    #: same compiled handler can be reused under different global
    #: configurations during testing). Each entry is a class or function
    #: previously decorated with ``@exception_handler`` and is resolved
    #: through the DI container at dispatch time.
    exception_handlers: tuple[Any, ...] = ()
    #: The module class that declares the controller. Controls which
    #: providers ``Depends[X]`` and auto-DI parameters can reach.
    owning_module: type | None = None
    #: Item type ``T`` extracted from a ``-> StreamingResponse[T]`` return
    #: annotation, or ``None`` when the handler does not stream. The
    #: dispatcher consults this field to pick the streaming serializer
    #: path; the OpenAPI generator consults it to emit ``x-streaming``.
    streaming_item_type: Any = None
    #: Serializer for streamed items, built once at startup from
    #: ``streaming_item_type`` (``None`` when items go straight to the encoder).
    streaming_adapter: Any = None
    #: Binding style that tells the dispatcher how to invoke ``handler_fn``.
    #: One of ``"instance"`` (normal method, pass ``controller`` first),
    #: ``"classmethod"`` (pass ``controller_cls`` first), or ``"static"``
    #: (no receiver). Kept for introspection; dispatch now uses
    #: ``raw_descriptor.__get__`` instead of branching on this string.
    binding: str = "instance"
    #: ``True`` when ``handler_fn`` is a coroutine function (``async def``).
    #: Detected once at startup; the dispatcher uses this to decide whether
    #: to ``await`` directly or to offload to a thread pool via
    #: ``asyncio.to_thread`` so that blocking sync handlers do not stall the
    #: event loop.
    is_coroutine: bool = False
    #: Raw descriptor from ``cls.__dict__[attr_name]`` — the entry *before*
    #: ``_unwrap_handler_descriptor`` strips ``staticmethod`` /
    #: ``classmethod`` wrappers.  At dispatch time the runtime calls
    #: ``raw_descriptor.__get__(instance, cls)`` to obtain a bound callable,
    #: delegating to Python's descriptor protocol for every binding style
    #: including arbitrary custom descriptors that implement ``__get__``.
    #: ``None`` only for built-in synthetic handlers that bypass the MRO
    #: walk (e.g. the auto-generated OpenAPI docs endpoints).
    raw_descriptor: Any = None
    #: Ordered tuple of interceptor classes applied to this route.
    #: Encodes controller-level (class-then-method) chains; global
    #: interceptors are prepended at dispatch time.
    interceptors: tuple[type, ...] = ()
    #: Per-route JSON encoder set by ``@use_encoder(enc)``.  ``None``
    #: means fall through to the app-level encoder (``LaurenApp._json_encoder``).
    #: Method-level wins over controller-level; both win over app-level.
    encoder: Any = None
    #: ``True`` when a parameter reads the body as JSON (``Json[T]``, an
    #: implicit model body, ``Discriminated[...]``). Such routes are subject
    #: to ``ContentConfig.strict_content_type``.
    json_body: bool = False
    #: Declared success responses (:class:`~lauren._asgi._contracts.ResponseTable`),
    #: read once at startup; consumed by OpenAPI and the reflect readers.
    response_table: Any = None
    #: Original resolved annotation, including opaque response subtypes such as SSE.
    return_annotation: Any = None
    #: Compiled response contract (:class:`~lauren._asgi._contracts.ResponsePlan`),
    #: or ``None`` when the plain coercion path is equivalent (no declared
    #: status, no typed results, ``response_validation="off"``).
    response_plan: Any = None
    #: ``@raises`` declarations (method first, then the controller's own).
    raises: tuple[Any, ...] = ()
    #: Typed metadata declarations captured at compile time for manifest visibility.
    metadata_key_defs: tuple[Any, ...] = ()
    #: Canonical host pattern of this compiled route (separate from its path).
    host: str | None = None
    route_name: str | None = None
    #: ``Content-Type`` check (:class:`lauren._codecs._plan.ContentGate`), or
    #: ``None`` when the route does not check it.
    content_gate: Any = None
    #: Response negotiation (:class:`lauren._codecs._plan.Negotiation`), or
    #: ``None`` for plain JSON responses.
    negotiation: Any = None
    #: The route's ``max_body_size`` (route → controller), ``None``: the app's.
    body_limit: int | None = None
    #: Effective accepted / produced media types (docs and reflection).
    consumes: tuple[str, ...] = ()
    produces: tuple[str, ...] = ()
    #: ``consumes`` was declared (``consumes=``) rather than inferred.
    consumes_declared: bool = False
    #: Shared startup-compiled form bindings and streamed part policies.
    form_plan: Any = None
    #: Another body extractor explicitly needs replay of the same bytes.
    form_buffer_body: bool = False
    #: Effective ``on_disconnect`` policy (route > controller > app), ``"continue"`` by default.
    disconnect_policy: str = "continue"
    #: Effective time budget in seconds (route > controller > ``default_timeout``), or ``None``.
    timeout: float | None = None
    #: What runs around the request stage (:class:`~lauren._asgi._lifetime.RoutePolicy`), or ``None``
    #: when the route neither cancels on disconnect nor has a budget.
    lifetime: Any = None
    #: Startup-compiled ``@cache_control`` / ``@etag`` / ``@require_if_match`` policy
    #: (:class:`lauren._http._policy.HttpPolicy`), or ``None`` when the route declares none.
    http_policy: Any = None
    #: Parameters with client data that can have a tuple in them (:mod:`lauren._schema._received`).
    watch: Watch | None = None
    #: The owning module's effective policy (:class:`lauren._modules._routing.ModulePolicies`,
    #: tree ancestors included). Its guards / interceptors / middlewares / exception handlers are
    #: already inside this handler's chains; OpenAPI tags, caching and reflection read the rest.
    module_policies: Any = None
    #: The API version this handler serves (``None``: version-neutral, or no ``versioning=``).
    version: str | None = None
    #: Effective :class:`~lauren.versioning.Deprecation` (route > controller > module > version).
    deprecation: Any = None
    #: What versioning and deprecation add to responses, or ``None`` for nothing.
    version_policy: Any = None

    @property
    def versions(self) -> tuple[str, ...]:
        """:attr:`version` as the set OpenAPI documents filter on (empty: version-neutral)."""
        return () if self.version is None else (self.version,)


#: The only method of a cross-site "simple" request that carries a body
#: (forms and ``no-cors`` fetches; PUT/PATCH/DELETE need a CORS preflight).
_SIMPLE_REQUEST_BODY_METHODS: frozenset[str] = frozenset({"POST"})

#: Cap on remembered media types *per route* in ``strict_content_type="warn"``
#: mode — the media type is client-chosen, so memory must stay bounded, and a
#: flood on one route must not silence the others.
_CONTENT_TYPE_WARN_LIMIT = 16


def _compile_handler_signature(
    controller_cls: type,
    fn: Callable[..., Any],
    container: DIContainer,
    path_param_names: set[str] | None = None,
    owning_module: type | None = None,
    *,
    validation: ValidationRuntime | None = None,
    route: str = "",
    pagination: ResolvedPagination | None = None,
    path_converters: Mapping[str, Any] | None = None,
    hints: Mapping[str, Any] | None = None,
) -> tuple[tuple[Extraction, ...], list[str]]:
    """Introspect a handler and produce its extraction plan.

    Handles three metadata-placement styles and combines them:

    1. ``Annotated[Path[int], PathField(...), pipe(...)]`` — metadata
       bundled inside the type hint.
    2. ``name: Path[int] = PathField(...) & pipe(...)`` — field descriptor
       and pipes composed via ``&`` as the default.
    3. ``name: Path[int] = PathField(default=...)`` — the classic form
       already supported by existing tests.

    Annotation-side pipes run before default-side pipes (so the ordering
    in source code matches left-to-right visual reading).

    With ``validation`` (the app's validation runtime) every path / query /
    header / cookie / JSON / form-model / stream parameter also gets its
    compiled validation plan (``Extraction.compiled``).

    Pagination parameters (``OffsetPagination``, ``PageNumberPagination``,
    ``CursorPagination[C]``) become the ``"pagination"`` source; their plan —
    the effective ``PaginationConfig`` (``pagination`` is the app's), integer
    validators and the cursor codec — is compiled here.

    ``path_converters`` maps the route's path parameters to their converters
    (``{id:int}``): an unannotated path parameter takes the converter's
    ``python_type``, and an annotation that can never agree with the
    converter (``{id:uuid}`` with ``id: int``) raises
    :class:`~lauren.exceptions.UnresolvableParameterError`.

    ``hints`` are the handler's resolved annotations, when the caller has them.
    """
    sig = inspect.signature(fn)
    if hints is None:
        hints = _safe_type_hints(fn)
    path_param_names = path_param_names or set()
    # Unannotated path parameters typed by a converter ({id:int} → int).
    converter_typed: set[str] = set()
    extractions: list[Extraction] = []
    param_names: list[str] = []
    annotations: dict[str, Any] = {}
    # Classmethod handlers have ``cls`` as their first argument — skip it
    # along with ``self`` so the DI plan starts at the first user
    # parameter regardless of binding style.
    for name, param in sig.parameters.items():
        if name in ("self", "cls"):
            continue
        if param.kind in (
            inspect.Parameter.VAR_POSITIONAL,
            inspect.Parameter.VAR_KEYWORD,
        ):
            continue
        ann = hints.get(name, param.annotation)
        annotations[name] = ann
        source, inner, reads_body, marker_cls, ann_fd, ann_pipes = parse_extractor_hint(ann)
        default = param.default
        has_default = default is not inspect.Parameter.empty

        # Pull FieldDescriptor / pipes out of the default. Accepted shapes:
        #   • ``_ParamSpec`` — a ``PathField(...) | pipe(fn) | PipeClass`` chain
        #   • ``FieldDescriptor`` — a bare ``PathField(...)`` / ``QueryField(...)``
        #   • any callable carrying ``__lauren_pipe__`` — sugar for a single-pipe chain
        default_fd: FieldDescriptor | None = None
        default_pipes: tuple[Any, ...] = ()
        if has_default and isinstance(default, _ParamSpec):
            default_fd = default.field_descriptor
            default_pipes = default.pipes
            default = default_fd.default if default_fd else ...
            has_default = default is not ...
        elif has_default and isinstance(default, FieldDescriptor):
            default_fd = default
            default = default_fd.default
            has_default = default_fd.default is not ...
        elif has_default and is_pipe(default):
            default_pipes = (default,)
            default = inspect.Parameter.empty  # no real default value
            has_default = False

        # Reconcile field descriptors — at most one allowed between
        # annotation and default.
        fd: FieldDescriptor | None
        if ann_fd is not None and default_fd is not None:
            from ..exceptions import UnresolvableParameterError

            raise UnresolvableParameterError(
                f"Parameter {name!r} in {controller_cls.__name__}.{fn.__name__} "
                "has FieldDescriptor both in the annotation and as the default; "
                "pick one place.",
                detail={
                    "class": controller_cls.__name__,
                    "handler": fn.__name__,
                    "param": name,
                },
            )
        fd = ann_fd or default_fd
        # If the FieldDescriptor carries a default value and the parameter
        # itself has no plain default, surface the descriptor's default.
        if fd is not None and not has_default and fd.default is not ...:
            default = fd.default
            has_default = True

        pipes = ann_pipes + default_pipes

        # Auto-promote bare parameters whose name matches a path variable.
        if source is None and name in path_param_names:
            converter = path_converters.get(name) if path_converters else None
            if ann is not inspect.Parameter.empty:
                inner_type = _strip_param_annotated(ann)
            else:
                # An unannotated parameter takes its converter's type ({id:int} → int).
                inner_type = getattr(converter, "python_type", str) if converter is not None else str
                if inner_type is not str:
                    converter_typed.add(name)
            extractions.append(
                Extraction(
                    name=name,
                    source="path",
                    inner_type=inner_type,
                    field_descriptor=fd,
                    default=default,
                    has_default=has_default,
                    pipes=pipes,
                    converter=(
                        converter
                        if ann is inspect.Parameter.empty
                        and converter is not None
                        and not is_builtin_converter(converter)
                        else None
                    ),
                )
            )
            param_names.append(name)
            continue
        if source is None:
            # Could be Request or app-state / DI dep
            if ann is Request or (isinstance(ann, type) and issubclass(ann, Request)):
                extractions.append(
                    Extraction(
                        name=name,
                        source="request",
                        inner_type=ann,
                        field_descriptor=fd,
                        default=default,
                        has_default=has_default,
                        pipes=pipes,
                    )
                )
                param_names.append(name)
                continue
            # ExecutionContext injection — short-circuited at dispatch time.
            if ann is ExecutionContext or (isinstance(ann, type) and issubclass(ann, ExecutionContext)):
                extractions.append(
                    Extraction(
                        name=name,
                        source="execution_context",
                        inner_type=ann,
                        field_descriptor=fd,
                        default=default,
                        has_default=has_default,
                        pipes=pipes,
                    )
                )
                param_names.append(name)
                continue
            # RequestContext injection — the request's context, supplied at dispatch time.
            if ann is RequestContext or (isinstance(ann, type) and issubclass(ann, RequestContext)):
                extractions.append(
                    Extraction(
                        name=name,
                        source="request_context",
                        inner_type=ann,
                        field_descriptor=fd,
                        default=default,
                        has_default=has_default,
                        pipes=pipes,
                    )
                )
                param_names.append(name)
                continue
            # Deadline injection — the request's time budget, supplied at dispatch time.
            if ann is _DeadlineType or (isinstance(ann, type) and issubclass(ann, _DeadlineType)):
                extractions.append(
                    Extraction(
                        name=name,
                        source="deadline",
                        inner_type=ann,
                        field_descriptor=fd,
                        default=default,
                        has_default=has_default,
                        pipes=pipes,
                    )
                )
                param_names.append(name)
                continue
            # BackgroundTasks parameter — detected and short-circuited at dispatch time.
            if ann is _BackgroundTasks or (isinstance(ann, type) and issubclass(ann, _BackgroundTasks)):
                extractions.append(
                    Extraction(
                        name=name,
                        source="background_tasks",
                        inner_type=ann,
                        field_descriptor=fd,
                        default=default,
                        has_default=has_default,
                        pipes=pipes,
                    )
                )
                param_names.append(name)
                continue
            # Session injection — short-circuited at dispatch time from the
            # value the session engine put on ``request.state.session``.
            # Emitted unconditionally; ``LaurenFactory.create`` validates that
            # ``sessions=SessionConfig(...)`` was supplied when any handler asks
            # for one, so the request path can read it without a guard.
            if ann is _SessionType or (isinstance(ann, type) and issubclass(ann, _SessionType)):
                extractions.append(
                    Extraction(
                        name=name,
                        source="session",
                        inner_type=ann,
                        field_descriptor=fd,
                        default=default,
                        has_default=has_default,
                        pipes=pipes,
                    )
                )
                param_names.append(name)
                continue
            # Pagination parameters — a built-in source. The effective config
            # (annotation layers over the app's), the integer validators and
            # the cursor codec are compiled once, here.
            if _is_paging_annotation(ann):
                paging_plan = _build_pagination_plan(
                    ann,
                    pagination if pagination is not None else _PAGINATION_DEFAULTS,
                    validation.compiler if validation is not None else TypeCompiler(),
                    include_input=validation.include_input if validation is not None else False,
                    where={
                        "class": controller_cls.__name__,
                        "handler": fn.__name__,
                        "param": name,
                        "route": route,
                    },
                )
                if fd is not None:
                    from ..exceptions import UnresolvableParameterError

                    raise UnresolvableParameterError(
                        f"Parameter {name!r} in {controller_cls.__name__}.{fn.__name__} is a "
                        "pagination parameter and takes no field descriptor; configure it with "
                        "Annotated[..., PaginationConfig(...)]",
                        detail={
                            "class": controller_cls.__name__,
                            "handler": fn.__name__,
                            "param": name,
                            "reason": "pagination_field_descriptor",
                        },
                    )
                extractions.append(
                    Extraction(
                        name=name,
                        source="pagination",
                        inner_type=ann,
                        field_descriptor=None,
                        default=default,
                        has_default=has_default,
                        pipes=pipes,
                        compiled=paging_plan,
                    )
                )
                param_names.append(name)
                continue
            # Resolve via DI — restricted to providers visible to the
            # controller's declaring module when one is known. Accepts
            # class tokens, function tokens (function providers
            # registered via ``@injectable()`` on a ``def``), and
            # ``list[T]`` tokens that expand to every multi-bound
            # provider of ``T`` at resolution time. ``has_provider``
            # handles the ``list[T]`` shape internally so the compiler
            # only has to decide whether the token *looks* resolvable.
            from .._di import (
                _explicit_token,
                _keyed_map_element,
                _looks_injectable,
                _multi_binding_element_type,
                _split_optional,
                _unwrap_annotated,
            )
            from .._di._advanced import OptionalSpec

            # ``T | None`` asks for the provider of ``T`` when one is visible
            # from the controller's module (DI wins only then — a
            # ``Model | None`` body parameter keeps its optional-body route).
            di_ann, di_optional = _split_optional(ann)

            # ``Annotated[T, Inject("X")]`` overrides the type-as-token
            # convention, and ``Annotated[T, Keyed("k")]`` names a keyed
            # binding. When a marker is present we resolve against the
            # token it names rather than the bare annotation — this is how
            # non-class tokens (strings, Token instances) reach into route
            # handler signatures.
            explicit_token = _explicit_token(di_ann)
            if explicit_token is not None and container.has_provider(
                explicit_token, owning_module=owning_module
            ):
                extractions.append(
                    Extraction(
                        name=name,
                        source="depends",
                        inner_type=explicit_token,
                        field_descriptor=fd,
                        default=default,
                        has_default=has_default,
                        pipes=pipes,
                    )
                )
                param_names.append(name)
                continue

            is_multi_list = _multi_binding_element_type(di_ann) is not None
            is_keyed_map = _keyed_map_element(di_ann) is not None
            looks_like_di_token = (
                isinstance(di_ann, type)
                or (callable(di_ann) and not isinstance(di_ann, type))
                or is_multi_list
                or is_keyed_map
            )
            if looks_like_di_token and container.has_provider(di_ann, owning_module=owning_module):
                extractions.append(
                    Extraction(
                        name=name,
                        source="depends",
                        inner_type=di_ann,
                        field_descriptor=fd,
                        default=default,
                        has_default=has_default,
                        pipes=pipes,
                    )
                )
                param_names.append(name)
                continue

            # ---------------------------------------------------------------------------
            # Implicit parameter detection: auto-promote bare (un-marked) parameters
            # that the user did not wrap in an extractor marker and that are not
            # resolvable via DI.
            #
            # Rules (in priority order):
            #   1. Pydantic BaseModel (possibly Optional[Model]) → JSON body.
            #      Rationale: a model type carries field-level schema, so the natural
            #      extraction point is the request body.
            #   2. Scalar type (int, str, float, bool, bytes, list[scalar], …) or bare
            #      unannotated parameter → query string parameter.
            #      Rationale: primitives are cheapest to pass as query params; this
            #      mirrors FastAPI and other typed-route frameworks.
            #   3. Everything else → raise (preserve old behaviour so that unregistered
            #      DI tokens and multi-binding patterns still fail loudly at startup).
            #
            # Both promotions can be overridden with explicit markers:
            # ``Query[MyModel]`` to pull model fields from the query string, or
            # ``Json[int]`` if a scalar should come from the body.
            # ---------------------------------------------------------------------------
            if _is_native_discriminated_union(ann) or _is_json_body_type(ann):
                # Pydantic BaseModel, msgspec.Struct, @dataclass, TypedDict, or
                # Discriminated[A|B, key] — auto-promote to JSON body extraction.
                body_inner, _ = _peel_optional(ann)
                extractions.append(
                    Extraction(
                        name=name,
                        source="json",
                        inner_type=body_inner,
                        field_descriptor=fd,
                        default=default,
                        has_default=has_default,
                        reads_body=True,
                        pipes=pipes,
                    )
                )
                param_names.append(name)
                continue
            if _is_implicit_query_type(ann):
                inner_type = _strip_param_annotated(ann)
                extractions.append(
                    Extraction(
                        name=name,
                        source="query",
                        inner_type=inner_type,
                        field_descriptor=fd,
                        default=default,
                        has_default=has_default,
                        pipes=pipes,
                    )
                )
                param_names.append(name)
                continue
            if di_optional and (explicit_token is not None or _looks_injectable(di_ann)):
                # ``sms: SmsGateway | None`` with no visible provider is ``None``.
                optional_token = explicit_token if explicit_token is not None else _unwrap_annotated(di_ann)
                container.note_handler_optional_miss(
                    f"{controller_cls.__name__}.{fn.__name__}",
                    name,
                    optional_token,
                    owning_module=owning_module,
                )
                extractions.append(
                    Extraction(
                        name=name,
                        source="depends",
                        inner_type=OptionalSpec(optional_token),
                        field_descriptor=fd,
                        default=default,
                        has_default=has_default,
                        pipes=pipes,
                    )
                )
                param_names.append(name)
                continue
            from ..exceptions import UnresolvableParameterError

            raise UnresolvableParameterError(
                f"Cannot resolve parameter {name!r} in {controller_cls.__name__}.{fn.__name__}",
                detail={
                    "class": controller_cls.__name__,
                    "handler": fn.__name__,
                    "param": name,
                },
            )
        marked = Extraction(
            name=name,
            source=source,
            inner_type=inner,
            field_descriptor=fd,
            default=default,
            has_default=has_default,
            reads_body=reads_body,
            marker_cls=marker_cls,
            pipes=pipes,
        )
        if source in ("state_key", "state"):
            prepare_state_extraction(
                marked, ann, policy=validation.policy if validation is not None else None
            )
        extractions.append(marked)
        # No startup restriction on instance-method extractors: both
        # @injectable (DI-resolved) and plain (no-arg cache) forms are valid.
        param_names.append(name)
    if path_converters:
        for ext in extractions:
            if ext.source == "path" and ext.name in path_converters:
                _check_converter_annotation(controller_cls, fn, ext, path_converters[ext.name])
    if validation is not None:
        for ext in extractions:
            if ext.source == "pagination" or ext.converter is not None:
                continue  # pagination compiled above; custom converter owns conversion
            ext.compiled = build_param_plan(
                ext,
                annotations.get(ext.name),
                validation,
                route=route,
                owner=controller_cls.__name__,
                handler=getattr(fn, "__name__", "?"),
            )
            if ext.name in converter_typed and ext.compiled is not None and ext.compiled.strategy == _WARN:
                # The converter already guaranteed the segment's format, so
                # the native validator is exact: ``{key:uuid}`` gives a UUID
                # even under the 1.x ``stdlib_models="warn"`` default.
                ext.compiled.strategy = _NATIVE
    return tuple(extractions), param_names


#: Types a converter and an annotation can disagree on for every value.
_CONVERTER_SCALARS: tuple[type, ...] = (int, float, uuid.UUID)


def _check_converter_annotation(
    controller_cls: type, fn: Callable[..., Any], ext: Extraction, converter: Any
) -> None:
    """Fail startup when a converter and its parameter's annotation can never agree.

    Only clear contradictions fail: a ``uuid`` segment for an ``int`` /
    ``float`` parameter, or an ``int`` / ``float`` segment for a ``UUID`` one.
    ``str`` and unknown types are accepted (the annotation still coerces).
    """
    from ..exceptions import UnresolvableParameterError

    converter_type = getattr(converter, "python_type", str)
    annotation, _ = _peel_optional(_strip_param_annotated(ext.inner_type))
    if converter_type not in _CONVERTER_SCALARS or annotation not in _CONVERTER_SCALARS:
        return
    if (converter_type is uuid.UUID) == (annotation is uuid.UUID):
        return
    handler = f"{controller_cls.__name__}.{getattr(fn, '__name__', '?')}"
    raise UnresolvableParameterError(
        f"path parameter {ext.name!r} of {handler} is annotated {annotation.__name__} but its converter "
        f"{getattr(converter, 'spec', type(converter).__name__)!r} yields {converter_type.__name__} values; "
        "change the annotation or the converter",
        detail={
            "class": controller_cls.__name__,
            "handler": getattr(fn, "__name__", "?"),
            "param": ext.name,
            "converter": str(getattr(converter, "spec", type(converter).__name__)),
            "annotation": annotation.__name__,
            "reason": "converter_mismatch",
        },
    )


def _infer_converters(path: str, fn: Callable[..., Any]) -> str:
    """``RoutingConfig(infer_converters=True)``: type untyped ``{name}`` segments from annotations.

    ``int`` parameters route as ``{name:sint}`` and ``uuid.UUID`` ones as
    ``{name:uuid}``; every other segment is kept as written.
    """
    if "{" not in path:
        return path
    hints = _safe_type_hints(fn)
    out: list[str] = []
    for segment in path.split("/"):
        if segment.startswith("{") and segment.endswith("}") and ":" not in segment and "*" not in segment:
            spec = _inferred_spec(hints.get(segment[1:-1], inspect.Parameter.empty))
            if spec is not None:
                segment = "{" + segment[1:-1] + ":" + spec + "}"
        out.append(segment)
    return "/".join(out)


def _inferred_spec(ann: Any) -> str | None:
    if ann is inspect.Parameter.empty:
        return None
    source, inner, *_ = parse_extractor_hint(ann)
    if source not in (None, "path"):
        return None
    tp, _ = _peel_optional(_strip_param_annotated(inner if source else ann))
    if tp is int:
        return "sint"
    if tp is uuid.UUID:
        return "uuid"
    return None


def _strip_param_annotated(tp: Any) -> Any:
    """``Annotated[int, Le(100)]`` → ``int`` (keeping ``| None``).

    The extraction plan reads the markers from the original annotation; the
    pre-engine coercer works on the plain type.
    """
    import typing as _typing

    peeled, optional = _peel_optional(tp)
    if _typing.get_origin(peeled) is _typing.Annotated:
        base = _typing.get_args(peeled)[0]
        return base | None if optional else base
    return tp


def _has_unresolved_hints(hints: dict[str, Any]) -> bool:
    """Return True when any resolved hint still contains a
    :class:`typing.ForwardRef`.

    Used by :func:`_safe_type_hints` to decide whether the stdlib fast
    path produced a usable result or whether we should retry with the
    calling-frame stack layered on top. Mirrors the equivalent helper
    in :mod:`lauren._di`.
    """
    import typing as _typing

    def _walk(ann: Any) -> bool:
        if isinstance(ann, _typing.ForwardRef):
            return True
        for arg in _typing.get_args(ann):
            if _walk(arg):
                return True
        return False

    return any(_walk(v) for v in hints.values())


def _safe_type_hints(fn: Callable[..., Any]) -> dict[str, Any]:
    """Resolve handler annotations, tolerating unresolved forward refs.

    Mirrors :func:`lauren._di._safe_class_hints`: when the plain
    ``get_type_hints`` call fails (usually because the handler lives in
    a nested scope and its annotation strings reference function-local
    names that module globals can't see), walk the calling frame stack
    to collect local namespaces and retry. Falls back to raw annotations
    only as a last resort — matching the DI container's behaviour so
    both paths surface the same name-resolution surface.
    """
    try:
        hints = resolve_type_hints(fn, include_extras=True)
        if not _has_unresolved_hints(hints):
            return hints
    except Exception:
        hints = {}
    import sys as _sys

    frame = _sys._getframe(1)
    merged_locals: dict[str, Any] = {}
    while frame is not None:
        for k, v in frame.f_locals.items():
            merged_locals.setdefault(k, v)
        frame = frame.f_back  # type: ignore[assignment]
    globalns: dict[str, Any] = dict(getattr(fn, "__globals__", {}) or {})
    try:
        return resolve_type_hints(
            fn,
            globalns=globalns,
            localns=merged_locals,
            include_extras=True,
        )
    except Exception:
        pass
    # Last resort: inspect.get_annotations(eval_str=True) evaluates PEP 563
    # string annotations (from __future__ import annotations) using the
    # function's own globals, so handler files can freely use that import
    # without breaking extractor hint resolution.
    try:
        import inspect as _inspect

        evaled = _inspect.get_annotations(fn, eval_str=True)
        if evaled:
            return evaled
    except Exception:
        pass
    return hints or {}


def _unwrap_handler_descriptor(
    raw: Any,
) -> tuple[Callable[..., Any] | None, str]:
    """Normalize a ``cls.__dict__`` entry to ``(callable, binding)``.

    Returns the underlying function plus the binding style the dispatch
    loop should use to invoke it:

    * plain function  → ``(fn,  "instance")``
    * ``staticmethod``  → ``(fn,  "static")``
    * ``classmethod``   → ``(fn,  "classmethod")``

    Non-callable or unrecognised descriptors produce ``(None, ...)``
    so callers can cheaply filter them out.

    Marker lookup is bi-directional: a route decorator may run either
    *above* ``@staticmethod`` / ``@classmethod`` (marker lands on the
    descriptor) or *below* them (marker lands on the raw function).
    We propagate any markers we find on the descriptor onto ``__func__``
    so the downstream signature / ``getattr`` machinery sees them in a
    single canonical place. Applied markers include route / middleware
    / guard / metadata / WebSocket hook attributes; the helper works
    from a conservative allow-list rather than ``vars()`` on the
    descriptor because ``staticmethod`` / ``classmethod`` objects
    accept almost any attribute without complaint.
    """
    _MARKER_ATTRS = (
        "__lauren_route__",
        "__lauren_use_middlewares__",
        "__lauren_use_guards__",
        "__lauren_use_interceptors__",
        "__lauren_metadata__",
        "__lauren_ws_on_connect__",
        "__lauren_ws_on_disconnect__",
        "__lauren_ws_on_message__",
        "__lauren_ws_on_error__",
        "__lauren_post_construct__",
        "__lauren_pre_destruct__",
        "__lauren_cache_response__",
        "__lauren_idempotent__",
        "__lauren_composed__",
    )

    def _merge_markers(descriptor: Any, func: Any) -> None:
        # Decorators may sit on both sides of the wrapper (``@use_guards(A)
        # @staticmethod @use_guards(B)``): stacking accumulates, so merge
        # rather than keep one side. Entries applied below the wrapper ran
        # first and stay first; ``@set_metadata`` keys applied above win.
        # Idempotent — this runs every time the class is inspected.
        outer_meta = getattr(descriptor, SET_METADATA, None)
        outer_keys = getattr(descriptor, METADATA_KEYS, None)
        if outer_meta is not None or outer_keys is not None:
            # Typed keys stack by their own rule (collection keys union,
            # scalar keys refuse conflicting values).
            values, keys = stack_metadata_dicts(
                getattr(func, SET_METADATA, None) or {},
                getattr(func, METADATA_KEYS, None) or {},
                outer_meta or {},
                outer_keys or {},
                getattr(func, "__qualname__", repr(func)),
            )
            try:
                setattr(func, SET_METADATA, values)
                if keys:
                    setattr(func, METADATA_KEYS, keys)
            except (AttributeError, TypeError):
                pass
        for marker in _MARKER_ATTRS:
            if marker == SET_METADATA:
                continue
            outer = getattr(descriptor, marker, None)
            if outer is None:
                continue
            inner = getattr(func, marker, None)
            if inner is None:
                merged = outer
            elif isinstance(inner, list) and isinstance(outer, list):
                merged = inner + [item for item in outer if item not in inner]
            elif isinstance(inner, dict) and isinstance(outer, dict):
                merged = {**inner, **outer}
            else:
                merged = inner or outer
            try:
                setattr(func, marker, merged)
            except (AttributeError, TypeError):
                pass

    if isinstance(raw, staticmethod):
        fn = raw.__func__
        if callable(fn):
            _merge_markers(raw, fn)
            return fn, "static"
        return None, "static"
    if isinstance(raw, classmethod):
        fn = raw.__func__
        if callable(fn):
            _merge_markers(raw, fn)
            return fn, "classmethod"
        return None, "classmethod"
    if callable(raw):
        return raw, "instance"
    # Custom descriptors (e.g. caching descriptors) that carry __wrapped__
    # from @wraps - treat the wrapped function as the handler for signature
    # introspection, if dispatch time __get__ is called on the descriptor
    # so the caching/wrapping layer runs transparently.
    #
    # Multiple non-callable descriptors may be stacked (e.g. @retry
    # @async_cache @get(...)); we walk the wrapped chain until we
    # reach a callable. Each intermediate descriptor's markers are
    # merged onto the next so route/middleware metadata propagates
    # through the entire stack regardless of where the user placed
    # the @get decorator.
    if not callable(raw) and hasattr(raw, "__wrapped__"):
        current = raw
        seen: set[int] = set()
        while not callable(current) and hasattr(current, "__wrapped__"):
            if id(current) in seen:
                break  # defensive: cyclic __wrapped__ chain
            seen.add(id(current))
            nxt = current.__wrapped__
            _merge_markers(current, nxt)
            current = nxt
        if callable(current):
            return current, "instance"
    return None, "instance"


def _normalize_path(*parts: str) -> str:
    pieces: list[str] = []
    for p in parts:
        if not p:
            continue
        stripped = p.strip("/")
        if stripped:
            pieces.append(stripped)
    joined = "/".join(pieces)
    return "/" + joined if joined else "/"


# ---------------------------------------------------------------------------
# LaurenApp — the ASGI app
# ---------------------------------------------------------------------------

#: States in which ``startup()`` has completed.
_STARTED_STATES = frozenset({AppLifecycleState.READY, AppLifecycleState.DRAINING, AppLifecycleState.STOPPED})
#: States in which the app serves traffic (until ``shutdown()`` begins).
_RUNNING_STATES = frozenset({AppLifecycleState.READY, AppLifecycleState.DRAINING})


class LaurenApp:
    """A compiled, ready-to-serve ASGI application.

    Instances of this class are produced exclusively by :meth:`LaurenFactory.create`.
    """

    def __init__(
        self,
        *,
        router: Router,
        container: DIContainer,
        module_graph: ModuleGraph,
        lifecycle: LifecycleScheduler,
        compiled_handlers: dict[tuple[str, str], CompiledHandler],
        global_middlewares: list[type],
        app_state: AppState,
        strict_lifecycle: bool = True,
        max_body_size: int = 1_048_576,
        logger: Logger | None = None,
        ws_router: Router | None = None,
        ws_gateways: dict[str, Any] | None = None,
        arena: RequestArena | None = None,
        signals: SignalBus | None = None,
        error_format: str = "default",
        global_guards: list[type] | None = None,
        global_exception_handlers: list[Any] | None = None,
        global_interceptors: list[type] | None = None,
        global_providers: list[Any] | None = None,
        global_ws_guards: list[type] | None = None,
        global_ws_interceptors: list[type] | None = None,
        strict_content_type: bool | str = False,
        problem_type_base: str | None = None,
        debug: DebugConfig | None = None,
        guard_denials: dict[type, Any] | None = None,
        lazy_startup: bool = True,
        validation: ValidationRuntime | None = None,
        response_validation: str = "off",
        json_fallback: str = "warn",
        response_tuples: str = "status",
        routing: RoutingConfig | None = None,
    ) -> None:
        self._router = router
        #: Router HTTP semantics (``routing=``); the router holds the same object.
        self._routing: RoutingConfig = routing if routing is not None else router.config
        self._auto_options = self._routing.auto_options
        self._match_raw_path = self._routing.match_raw_path
        self._host_routing = router.has_hosts
        self._container = container
        self._module_graph = module_graph
        self._lifecycle = lifecycle
        self._handlers = compiled_handlers
        self._global_middlewares = list(global_middlewares)
        self._global_guards = list(global_guards or [])
        self._global_exception_handlers = list(global_exception_handlers or [])
        self._global_interceptors: list[type] = list(global_interceptors or [])
        self._global_providers: list[Any] = list(global_providers or [])
        self._global_ws_guards: list[type] = list(global_ws_guards or [])
        self._global_ws_interceptors: list[type] = list(global_ws_interceptors or [])
        # Effective ``ContentConfig.strict_content_type`` (``None`` already
        # resolved by the factory) and the warn-once memory for "warn" mode,
        # keyed by (method, route template) → media types already reported.
        self._strict_content_type: bool | str = strict_content_type
        self._content: ContentRuntime | None = None  # factory binds this app's codec registry
        _bind_openapi(self, OpenAPIConfig(url=None, ui=()))
        _bind_asyncapi(self, AsyncAPIConfig(url=None, docs_url=None))
        self._content_type_warned: dict[tuple[str, str], set[str]] = {}
        self._app_state = app_state
        self._strict_lifecycle = strict_lifecycle
        self._max_body_size = max_body_size
        # The public lifecycle state (``lifecycle_state``); ``_started`` and
        # ``_running`` are derived from it.
        self._lifecycle_state = AppLifecycleState.CREATED
        self._in_flight: set[asyncio.Task[Any]] = set()
        #: The open WebSocket connections and how they end at shutdown (``ws_shutdown=``).
        self._ws_open = OpenConnections()
        #: Seconds a client may take nothing of what is sent to it (``send_timeout=``).
        self._send_timeout: float | None = 60.0
        #: The event streams being sent and how they end at shutdown (``stream_shutdown=``).
        self._streams_open = OpenStreams()
        # The ``lauren.channels`` hub, when ``ChannelsModule`` is imported.
        self._channels: Any = None
        #: Puts Socket.IO clients into a ``Store`` for the next worker, when asked to.
        self._save_clients: Callable[[], Awaitable[None]] | None = None
        # Settings still waiting on an AsyncSource (``lauren.config``); the
        # factory sets it and ``startup()`` resolves it before any hook runs.
        self._config_pending: Any = None
        # Lazy startup for servers / drivers that never send lifespan events
        # (``httpx.ASGITransport``, some embedded servers): the first ``http``
        # or ``websocket`` scope starts the app once, behind a single-flight
        # task, unless a lifespan message was seen or the app opted out.
        self._lazy_startup = lazy_startup
        self._lifespan_seen = False
        self._lazy_start_task: asyncio.Task[None] | None = None
        self._shutdown_event = asyncio.Event()
        self._shutdown_running = False
        self._shutdown_complete = asyncio.Event()
        self._on_shutdown_callbacks: list[Callable[[], Any]] = []
        self._logger: Logger = logger or NullLogger()
        # WebSocket surface — optional; when no gateways are declared
        # the ASGI ``__call__`` path that handles ``websocket`` scopes
        # short-circuits with a 1008 close so the HTTP runtime stays
        # untouched for pure-HTTP apps.
        self._ws_router: Router | None = ws_router
        self._ws_gateways: dict[str, Any] = dict(ws_gateways or {})
        # The per-app arena pools request containers and ``Request``
        # instances to reduce GC churn under load. A user may pass a
        # pre-built arena (e.g. with an increased capacity for busy
        # apps); otherwise the default 256-slot arena is sufficient for
        # most workloads. Passing ``arena=RequestArena(capacity=0)``
        # disables pooling — handy for tests and for A/B measurements.
        self._arena: RequestArena = arena or RequestArena()
        # JSON encoder is captured by reference at build time so the
        # hot path never re-looks it up. Defaults to the process-wide
        # encoder, which starts as the stdlib one and can be swapped
        # via :func:`lauren.serialization.set_active_encoder` for
        # contexts outside a LaurenApp build.
        self._json_encoder: JSONEncoder = StdlibJSONEncoder()
        # Lifecycle event bus. If the caller doesn't supply one we
        # build a fresh per-app bus seeded from the process-wide
        # default — this lets users write ``@on(RequestComplete)`` at
        # module level and still have their listeners wired into
        # whatever app ends up being built. Multi-app setups get
        # isolation by passing an explicit ``SignalBus`` to
        # ``LaurenFactory.create``.
        if signals is not None:
            self._signals = signals
        else:
            self._signals = SignalBus(logger=self._logger)
            # Copy listeners from the default bus so module-level
            # ``@on`` decorators take effect.
            self._signals._copy_from(get_default_bus())
        # Error envelope format. ``"default"`` emits lauren's classic
        # ``{"error": {"code", "message", "detail"}}`` shape; ``"rfc9457"``
        # emits RFC 9457 Problem Details and ``"rfc7807"`` the legacy
        # RFC 7807 shape, both with ``application/problem+json``. Anything
        # else falls back to ``default`` with a log warning (lauren 2.0 turns
        # an unknown value into a StartupError).
        if error_format not in _ERROR_FORMATS:
            self._logger.warn(
                f"unknown error_format {error_format!r}; using 'default' "
                f"(expected one of {', '.join(_ERROR_FORMATS)}; lauren 2.0 will raise StartupError)",
                context="LaurenApp",
            )
            error_format = "default"
        self._error_format = error_format
        #: Prefix for the problem-details ``type`` member (``base + code``).
        self._problem_type_base: str | None = problem_type_base
        #: Development error pages; ``None`` when debug is off (the default).
        self._debug: DebugConfig | None = debug
        if debug is not None:
            self._streams_open.hinted = set()
        #: Guard class → its compiled denial (an ``HTTPError`` subclass or a
        #: zero-argument factory), read from ``deny_error`` at startup.
        self._guard_denials: dict[type, Any] = dict(guard_denials or {})
        #: App-owned validation state (type compiler, policy, warn memory).
        self._validation: ValidationRuntime = validation or ValidationRuntime(
            TypeCompiler(), include_input=False, logger=self._logger
        )
        #: ``ValidationPolicy.max_issues`` — stop extracting once reached.
        self._max_issues: int = self._validation.max_issues
        # Mounted sub-applications, ordered by descending prefix length so the
        # most-specific prefix wins when multiple prefixes could match.
        self._mounts: list[tuple[str, Any]] = []
        # What a request reads: the application of each prefix, the length of the shortest prefix
        # and the one after the longest.
        self._mount_index: tuple[dict[str, Any], int, int] = ({}, 0, 1)
        # The same mounts in registration order (with their lifespan flag) and
        # the sub-applications this app started — see ``_mounts.py``.
        self._mount_log: list[tuple[str, Any, bool]] = []
        self._mount_lifecycle = _MountLifecycle()
        #: What the ``plugins=`` of ``LaurenFactory.create`` contributed (``None`` without plugins).
        self._plugin_run: PluginRun | None = None
        # Provider-discovery index (Phase 6a of LaurenFactory.create).
        self._discovery: DiscoveryIndex = DiscoveryIndex.empty()
        # App-wide pagination config (``pagination=``); renders pages built
        # without a paging parameter. Set by the factory.
        self._pagination: ResolvedPagination = _PAGINATION_DEFAULTS
        # The application event bus (``lauren.events``); set by the factory.
        self._events: EventBus | None = None
        # Hosted services + scheduler (``lauren.scheduling``); ``None`` when
        # the app declares none, so startup/shutdown pay nothing.
        self._scheduling: SchedulingRuntime | None = None
        # ``@command`` methods (``lauren.commands``), compiled in Phase 6a.
        self._commands: CommandRegistry = CommandRegistry()
        # ``Lauren.on_startup`` hooks: run by ``startup()`` right after the
        # ``@post_construct`` hooks, so the DI graph is fully initialised.
        self._startup_hooks: list[Callable[[], Any]] = []
        #: App default of the per-route ``response_validation`` mode.
        self._response_validation = response_validation
        #: ``json_fallback`` policy, applied to every encoder without a pinned
        #: ``fallback=`` while this app handles a request (``_ACTIVE_FALLBACK``).
        self._json_fallback = _FallbackPolicy(json_fallback, logger=self._logger)
        #: ``response_tuples="status"``: a returned ``(body, status)`` sets the status.
        self._tuple_status = response_tuples == "status"
        #: Routes whose tuples were reported by :meth:`_note_tuple`.
        self._noted_tuples: set[str] = set()
        #: (route, error class) pairs already reported by the debug-mode
        #: undeclared-``@raises`` check.
        self._undeclared_raise_warned: set[tuple[str, type]] = set()
        #: The app's URL builder (named routes, ``public_base_url``, signing);
        #: the factory replaces this unbound one and binds the route table.
        self._urls: UrlBuilder = UrlBuilder()
        # The ``versioning=`` option, compiled; ``_version_routing`` only when versions share paths.
        self._versions: Any = None
        self._version_routing: VersionRuntime | None = None
        #: Trusted reverse proxies (``proxy=``); ``None``: forwarding headers ignored.
        self._proxy: CompiledProxy | None = None
        #: Request ids, ``Server-Timing`` and phase timings (``observability=``) plus this
        #: app's bus; the factory replaces it with the validated configuration.
        self._observability = ObservabilityRuntime(ObservabilityConfig(), self._signals)
        self._observability.render_error = self._render_middleware_error

    # -- Introspection -----------------------------------------------------

    def context_scope(
        self,
        kind: str = "job",
        *,
        name: str = "",
        request_id: str | None = None,
        traceparent: str | None = None,
        tracestate: str | None = None,
        route: str | None = None,
        handler: str | None = None,
        baggage: Mapping[str, Any] | None = None,
    ) -> ContextScope:
        """A block that runs with a :class:`~lauren.RequestContext` set, for work that is not a request.

        ``async with app.context_scope("job", request_id=job.id, traceparent=job.traceparent):``
        gives a job, command or consumer the same correlation a request has:
        ``current_context()`` inside returns it. A ``traceparent`` persisted when the
        work was queued continues that trace; without ``request_id`` a fresh one is
        minted on first read. The slot is reset on exit, whatever the block does.
        """
        return ContextScope(
            kind,
            runtime=self._observability,
            name=name,
            request_id=request_id,
            traceparent=traceparent,
            tracestate=tracestate,
            route=route,
            handler=handler,
            baggage=baggage,
        )

    def describe(self, *, include_metadata_values: bool = False) -> Any:
        """Return the versioned manifest of this compiled app, without starting it.

        Include user metadata values only when explicitly requested. Secret
        wrappers stay redacted in either mode.
        """
        from ..reflect import describe_app

        return describe_app(self, include_metadata_values=include_metadata_values)

    @property
    def router(self) -> Router:
        return self._router

    @property
    def container(self) -> DIContainer:
        return self._container

    @property
    def app_state(self) -> AppState:
        return self._app_state

    @property
    def module_graph(self) -> ModuleGraph:
        return self._module_graph

    @property
    def arena(self) -> RequestArena:
        """The per-app :class:`RequestArena` pool.

        Exposed primarily for observability (``app.arena.stats``) and
        for tests that want to drain or reconfigure the pool. The
        dispatcher consults the arena on every request; user code
        should treat it as read-only.
        """
        return self._arena

    @property
    def json_encoder(self) -> JSONEncoder:
        """The active JSON encoder for this application.

        Pinned at build time by :meth:`LaurenFactory.create` so the
        dispatcher's hot path reads the reference once rather than
        looking it up per request. User code that wants a custom
        serialization pipeline should pass ``json_encoder=...`` to
        the factory.
        """
        return self._json_encoder

    @property
    def signals(self) -> SignalBus:
        """The per-app :class:`SignalBus` for lifecycle events.

        Register listeners with ``@app.signals.on(RequestComplete)``.
        Multi-app deployments get automatic isolation because each
        :class:`LaurenApp` owns its own bus.
        """
        return self._signals

    @property
    def type_compiler(self) -> TypeCompiler:
        """The :class:`~lauren.validation.TypeCompiler` ``LaurenFactory.create`` built.

        Compile service-side payloads with it to get exactly the validation the
        HTTP and WebSocket layers apply (``app.type_compiler.compile(T)``).
        """
        return self._validation.compiler

    @property
    def validation_policy(self) -> ValidationPolicy:
        """The app's :class:`~lauren.validation.ValidationPolicy`."""
        return self._validation.policy

    @property
    def error_format(self) -> str:
        """``'default'``, ``'rfc9457'`` or ``'rfc7807'``. See
        :meth:`LaurenFactory.create` for the configuration hook."""
        return self._error_format

    @property
    def lifecycle_state(self) -> AppLifecycleState:
        """Where the app is in its lifetime (:class:`~lauren.signals.AppLifecycleState`).

        ``CREATED`` until :meth:`startup` runs, ``STARTING`` while it runs,
        ``READY`` once it has finished, ``DRAINING`` after
        :meth:`begin_draining` or once :meth:`shutdown` begins, ``STOPPED``
        when :meth:`shutdown` has finished; ``FAILED`` if :meth:`startup`
        raised (until :meth:`startup` is retried). Every transition emits a
        :class:`~lauren.signals.LifecycleStateChanged` on :attr:`signals`.
        """
        return self._lifecycle_state

    @property
    def _started(self) -> bool:
        """``True`` once :meth:`startup` has completed (the app reached ``READY``)."""
        return self._lifecycle_state in _STARTED_STATES

    @property
    def _running(self) -> bool:
        """``True`` from ``READY`` until :meth:`shutdown` begins (the pre-stop drain included)."""
        return self._lifecycle_state in _RUNNING_STATES and not self._shutdown_running

    def begin_draining(self, *, reason: str = "") -> bool:
        """Announce termination: move ``READY → DRAINING`` so readiness probes fail.

        Requests are still served normally; the drain itself is
        :meth:`shutdown`'s job. Call it before the server stops accepting
        connections (a ``preStop`` window, a signal handler —
        :func:`~lauren.signals.install_signal_handlers` does) so load
        balancers polling readiness take the instance out of rotation first.
        Running work learns of it through ``RequestContext.stopping``.
        Synchronous and idempotent: returns ``True`` when it changed the
        state, ``False`` in any state other than ``READY``.
        """
        if self._lifecycle_state is not AppLifecycleState.READY:
            return False
        self._logger.log(
            f"Draining: readiness now fails{f' ({reason})' if reason else ''}",
            context="LaurenApp",
            reason=reason,
        )
        self._tell_stopping()
        self._signals.emit_sync(self._set_lifecycle_state(AppLifecycleState.DRAINING, reason))
        return True

    async def close_connections(self, *, timeout: float | None = None) -> None:
        """End what would keep a server from stopping: WebSocket connections and event streams.

        WebSockets end as in :meth:`close_websockets`. The streams that
        ``on_shutdown="end"`` or ``StreamShutdown(event_streams="end")`` covers, and
        those of :mod:`lauren.channels`, end between two events: the producer is
        closed and the response completed, so that ``EventSource`` clients
        reconnect. Returns when these are gone; ``timeout`` bounds the whole. The
        app is ``DRAINING``; such a stream ends at once if it starts from now on.

        Streams that may finish are neither ended nor waited for. A server such as
        uvicorn then waits for them itself, without a limit unless its
        ``timeout_graceful_shutdown`` is set.

        :meth:`shutdown` does this itself. Call it earlier when the server waits
        for its connections before it sends ``lifespan.shutdown``, as uvicorn and
        hypercorn do. A WebSocket handler or stream producer that awaits this is
        left out: it would wait for itself. Lauren apps mounted in this one are
        included.
        """
        self.begin_draining(reason="closing connections")
        caller = asyncio.current_task()  # ``gather`` runs each of these in a task of its own
        await asyncio.gather(
            self._close_websockets(timeout, caller),
            *(app._close_streams(timeout, caller) for app in self._with_mounted()),
        )

    async def _close_streams(self, timeout: float | None, caller: asyncio.Task[Any] | None) -> None:
        def told() -> None:
            if self._channels is not None:
                self._channels._end_streams()  # those read by a producer of the app's own

        await self._streams_open.close_all(timeout=timeout, caller=caller, told=told)

    async def close_websockets(self, *, timeout: float | None = None) -> None:
        """End every WebSocket connection as ``ws_shutdown=`` says and refuse new ones from now on.

        Each connection gets its close frame, once the frame it is handling is
        done, then ``@on_disconnect`` and teardown run; one that takes longer than
        ``grace`` is cancelled. Returns when all are gone, after at most
        ``spread + grace`` seconds and a moment for the cancelled ones; ``timeout``
        shortens that. HTTP requests are still served; the app is ``DRAINING``.

        :meth:`shutdown` does this itself, and :meth:`close_connections` does it
        together with event streams: call that one before the server stops. Lauren
        apps mounted in this one are included, each with its own settings.
        """
        self.begin_draining(reason="closing WebSocket connections")
        await self._close_websockets(timeout, asyncio.current_task())

    async def _close_websockets(self, timeout: float | None, caller: asyncio.Task[Any] | None) -> None:
        await asyncio.gather(
            *(app._ws_open.close_all(timeout=timeout, caller=caller) for app in self._with_mounted())
        )

    def _with_mounted(self) -> list[LaurenApp]:
        """This app and the Lauren apps mounted in it, at any depth."""
        found = [self]
        for parent in found:  # grows while it is walked; an app may be mounted twice, or in itself
            for _, mounted in parent._mounts:
                app = getattr(mounted, "_compiled", mounted)  # a ``Lauren`` holds its ``LaurenApp`` there
                if isinstance(app, LaurenApp) and app not in found:
                    found.append(app)
        return found

    def _tell_stopping(self) -> None:
        for app in self._with_mounted():
            app._observability.stop.give()

    def _set_lifecycle_state(self, state: AppLifecycleState, reason: str = "") -> LifecycleStateChanged:
        """Record a transition and return the event announcing it (the caller emits it).

        Callers only transition to a different state, so every call is a change.
        """
        previous, self._lifecycle_state = self._lifecycle_state, state
        return LifecycleStateChanged(app=self, previous=previous, current=state, reason=reason)

    async def _transition(self, state: AppLifecycleState, reason: str = "") -> None:
        await self._signals.emit(self._set_lifecycle_state(state, reason))

    @property
    def response_validation(self) -> str:
        """The app's default response-contract mode: ``"off"``, ``"filter"`` or ``"strict"``."""
        return self._response_validation

    @property
    def json_fallback(self) -> str:
        """The ``json_fallback`` policy: ``"dict"``, ``"warn"`` or ``"error"``."""
        return self._json_fallback.mode

    @property
    def response_tuples(self) -> str:
        """What a returned ``(body, status)`` tuple means: ``"status"`` or ``"data"``."""
        return "status" if self._tuple_status else "data"

    def routes(self) -> list[RouteEntry]:
        return self._router.routes()

    def openapi(self, document: str | None = None) -> dict[str, Any]:
        """Return an independent copy of a cached OpenAPI document."""
        return _openapi_document(self, document)

    @property
    def openapi_issues(self) -> tuple[Any, ...]:
        """Collected documentation issues (empty before a disabled-docs lazy build)."""
        return getattr(self, "_openapi_issues", ())

    def asyncapi(self) -> dict[str, Any]:
        """Return an independent copy of the cached AsyncAPI 3.0 document of the WebSocket gateways."""
        return _asyncapi_document(self)

    @property
    def asyncapi_issues(self) -> tuple[Any, ...]:
        """Issues the AsyncAPI generator collected (empty before a lazy build)."""
        return getattr(self, "_asyncapi_issues", ())

    @property
    def logger(self) -> Logger:
        """The :class:`Logger` installed for this application."""
        return self._logger

    def on_shutdown(self, callback: Callable[[], Any]) -> Callable[[], Any]:
        """Register a callback to run during :meth:`shutdown`.

        Complements ``@pre_destruct`` by letting callers attach arbitrary
        cleanup coroutines (or plain callables) without needing to express
        them as DI-scoped providers. Usable as a decorator::

            @app.on_shutdown
            async def flush_buffers() -> None:
                ...

        Callbacks run in reverse registration order (LIFO) after in-flight
        requests have drained and **before** ``@pre_destruct`` hooks, so
        they can use the DI graph if needed.
        """
        self._on_shutdown_callbacks.append(callback)
        return callback

    # -- Sub-application mounting ------------------------------------------

    def mount(self, path: str, app: Any, *, lifespan: bool = True) -> None:
        """Mount an ASGI sub-application at *path*.

        All requests whose path starts with *path* (or equals it exactly) are
        forwarded to *app* after stripping the prefix.  The stripped portion
        is appended to ``scope["root_path"]`` so the sub-application can
        reconstruct absolute URLs correctly.

        Mounts are checked in descending prefix-length order so a more-specific
        prefix (``/api/v2``) always wins over a shorter one (``/api``).

        Example::

            app = LaurenFactory.create(AppModule)
            app.mount("/legacy", legacy_asgi_app)
            app.mount("/files", static_files_app)

        The same result can be achieved at build time via
        ``LaurenFactory.create(..., mounts={"/legacy": legacy_asgi_app})``.

        The sub-application shares this app's lifetime: :meth:`startup` starts a
        mounted :class:`LaurenApp` / :class:`~lauren.Lauren` (unless it is already
        running) before this app reports ready, and :meth:`shutdown` stops it
        again before this app's own ``@pre_destruct`` hooks. A foreign ASGI
        application receives the ASGI lifespan protocol the same way — one that
        does not speak lifespan is tolerated; pass ``lifespan=False`` to keep it
        out of the lifespan altogether. Mount before :meth:`startup`: an
        application mounted later is routed to but never started.
        """
        if not path:
            raise ValueError("mount path must not be empty")
        if not path.startswith("/"):
            path = "/" + path
        # Normalise: drop trailing slashes so prefix matching is uniform.
        path = path.rstrip("/")
        self._mount_log.append((path, app, lifespan))
        self._mounts.append((path, app))
        # Keep longest prefix first — stable sort preserves insertion order
        # among equal-length prefixes.
        self._mounts.sort(key=lambda t: len(t[0]), reverse=True)
        table = self._mount_index[0]
        table.setdefault(path, app)  # of two mounts at one prefix, the first gets the requests
        self._mount_index = (table, len(self._mounts[-1][0]), len(self._mounts[0][0]) + 1)

    @property
    def mounts(self) -> list[tuple[str, Any]]:
        """Read-only snapshot of ``(path_prefix, sub_app)`` pairs."""
        return list(self._mounts)

    # -- URL generation ----------------------------------------------------

    @property
    def urls(self) -> UrlBuilder:
        """The app's :class:`~lauren.urls.UrlBuilder` — the instance ``UrlBuilder`` injects."""
        return self._urls

    def url_path_for(self, target: Any, /, *, route: str | None = None, **params: Any) -> URL:
        """The app-relative path of a route: ``app.url_path_for("users.show", id=7)`` → ``/users/7``.

        ``target`` is a route name or a handler reference
        (``UserController.show``); ``route=`` picks one route of a handler
        that has several. No root path or mount prefix is added — use
        ``request.url_path_for`` inside a request, or an injected
        :class:`~lauren.urls.UrlBuilder`. Raises :class:`LookupError` for an
        unknown target and :class:`ValueError` for missing / unexpected path
        parameters.
        """
        return URL(self._urls._route_path(target, route, params))

    # -- Connection URL model ----------------------------------------------

    def _split_root(self, scope: dict[str, Any]) -> tuple[str, str]:
        """``(app-relative path, public root path)`` of a scope.

        Strips a configured ``root_path=`` prefix when the upstream server
        has not already done so. Uvicorn honours ``--root-path`` by setting
        ``scope["root_path"]`` *and* pre-stripping ``scope["path"]``; a plain
        nginx proxy typically leaves ``scope["root_path"]`` empty and the full
        prefixed path in ``scope["path"]``.
        """
        own_root = getattr(self, "_root_path", "")
        raw_path = scope.get("path", "/")
        scope_root = scope.get("root_path")
        # A mounted child can have *its own* configured root_path in
        # addition to the mount's root_path in the ASGI scope. Strip only
        # when path carries that prefix and scope_root does not already end
        # with it (a server which stripped it reports it in scope_root).
        own_root = own_root.rstrip("/")
        if (
            own_root
            and not (scope_root or "").rstrip("/").endswith(own_root)
            and (raw_path == own_root or raw_path.startswith(own_root + "/"))
        ):
            return raw_path[len(own_root) :] or "/", (scope_root or "").rstrip("/") + own_root
        # A server-stripped prefix (``uvicorn --root-path``, a mount) is part of
        # the public URL unless the path already carries it.
        public_root = (
            scope_root
            if scope_root
            and not (raw_path == scope_root or raw_path.startswith(scope_root.rstrip("/") + "/"))
            else ""
        )
        return raw_path, public_root

    def _forwarded_scope(self, scope: dict[str, Any], proxy: CompiledProxy) -> dict[str, Any]:
        """A mounted sub-app's scope with a trusted proxy's client, scheme, host and prefix applied."""
        raw_headers = scope.get("headers", [])
        headers = Headers([(k.decode("latin-1"), v.decode("latin-1")) for k, v in raw_headers])
        client = scope.get("client") or (None, None)
        forwarded = (
            None
            if scope.get("_lauren_forwarding_resolved")
            else resolve_forwarded(proxy, client[0], headers, websocket=scope["type"] == "websocket")
        )
        if forwarded is None:
            return scope
        scope = dict(scope)
        # A mounted Lauren child must not apply the same headers a second
        # time (especially when the real client is in a trusted subnet).
        scope["_lauren_forwarding_resolved"] = True
        if forwarded.client is not None:
            scope["client"] = (forwarded.client[0], forwarded.client[1] or 0)
        if forwarded.scheme is not None:
            scope["scheme"] = forwarded.scheme
        authority = _forwarded_authority(forwarded, headers)
        if authority is not None:
            value = authority.encode("latin-1")
            scope["headers"] = [(k, value if k.lower() == b"host" else v) for k, v in raw_headers]
            if all(k.lower() != b"host" for k, _ in raw_headers):
                scope["headers"].append((b"host", value))
        if forwarded.prefix:
            scope["root_path"] = forwarded.prefix + scope.get("root_path", "")
        return scope

    # -- Operation scopes --------------------------------------------------

    def scope(self, name: str = "operation", *, values: Mapping[Any, Any] | None = None) -> OperationScope:
        """Open a DI scope for work outside an HTTP request or WebSocket connection.

        Returns a single-use :class:`~lauren.context.OperationScope` to use as
        an async context manager. ``Scope.REQUEST`` providers resolved through
        it get one instance per scope, torn down on exit (``@pre_destruct``,
        then ``aclose()``, newest first). ``values`` seeds framework values
        (``{JobContext: ctx}``) that constructors and :meth:`OperationScope.resolve`
        receive as-is. Use it while the app is running (after
        :meth:`startup`), so singletons have had their ``@post_construct``::

            async with app.scope("backfill") as scope:
                db = await scope.resolve(DbSession)
        """
        return OperationScope(self._container, name, values=values)

    def context(
        self, *, hosted_services: bool = False, scheduler: bool = False, drain_timeout: float = 10.0
    ) -> ApplicationContext:
        """Wrap this built, not yet started app in an :class:`~lauren.context.ApplicationContext`.

        For tooling that only knows ``main:app``; ``async with app.context() as ctx:``
        starts the app without serving HTTP and shuts it down on exit. Hosted
        services and the scheduler stay off unless enabled here (and on the
        app). Raises :class:`~lauren.exceptions.LifecycleViolationError` when
        the app was already started: one lifecycle has one owner.
        """
        return ApplicationContext(
            self, hosted_services=hosted_services, scheduler=scheduler, drain_timeout=drain_timeout
        )

    # -- Startup / Shutdown ------------------------------------------------

    async def startup(self) -> None:
        state = self._lifecycle_state
        # A failed startup may be retried (e.g. an async configuration source
        # that was unavailable), unless shutdown has begun.
        retry = state is AppLifecycleState.FAILED and not self._shutdown_running
        if state is not AppLifecycleState.CREATED and not retry:
            if self._strict_lifecycle:
                raise LifecycleViolationError(
                    "startup called after shutdown" if self._shutdown_running else "startup called twice",
                    detail={"lifecycle_state": state.value},
                )
            return
        t0 = time.perf_counter()
        await self._transition(AppLifecycleState.STARTING)
        try:
            # anyio imports its backend for the running event loop on first use, which
            # would otherwise be the first streamed response.
            anyio.current_time()
            if self._config_pending is not None:
                await self._config_pending.resolve(self._container)
                self._config_pending = None
            # Emit StartupBegin *before* @post_construct runs so listeners
            # see the "DI graph built, about to come online" moment. The
            # bus contract is that listener errors never propagate, so a
            # misbehaving observer cannot prevent startup.
            await self._signals.emit(StartupBegin(app=self))
            self._logger.log("Running @post_construct hooks", context="Lifecycle")
            await self._lifecycle.run_post_construct()
            if self._startup_hooks:
                await self._run_startup_hooks()
            if self._mount_log:
                # Mounted Lauren apps (and the lifespan of foreign ASGI apps) start
                # before this app reports ready; a failure names the mount prefix.
                await self._mount_lifecycle.start(self, self._mount_log, logger=self._logger)
            if self._scheduling is not None:
                # Hosted services start in dependency order, then the scheduler
                # is armed; nothing fires before StartupComplete.
                await self._scheduling.start()
            self._app_state.seal()
        except Exception as exc:
            await self._mount_lifecycle.stop(drain_timeout=1.0, logger=self._logger)
            await self._transition(AppLifecycleState.FAILED, f"{type(exc).__name__}: {exc}")
            raise
        except BaseException as exc:  # cancelled: do not await listeners
            self._signals.emit_sync(self._set_lifecycle_state(AppLifecycleState.FAILED, type(exc).__name__))
            raise
        ready = self._set_lifecycle_state(AppLifecycleState.READY)
        if self._events is not None:
            self._events._on_ready()  # deferred event handlers queued during startup start now
        await self._signals.emit(ready)
        duration = time.perf_counter() - t0
        self._logger.log(
            f"Application ready ({format_duration_ms(duration)})",
            context="LaurenApp",
            routes=len(self._router.routes()),
        )
        # StartupComplete marks the app as ready for traffic.
        await self._signals.emit(StartupComplete(app=self, duration_s=duration))
        if self._scheduling is not None:
            self._scheduling.begin_firing()  # READY: run_once / initial_delay count from here

    async def _run_startup_hooks(self) -> None:
        """Run ``Lauren.on_startup`` hooks in order; a failure becomes a :class:`StartupError`."""
        for hook in self._startup_hooks:
            name = getattr(hook, "__name__", repr(hook))
            try:
                result = hook()
                if inspect.isawaitable(result):
                    await result
            except Exception as exc:
                raise StartupError(
                    f"on_startup handler {name} failed: {exc}",
                    detail={"handler": name},
                ) from exc

    async def shutdown(self, *, drain_timeout: float = 10.0) -> None:
        """Gracefully stop the application.

        Steps (each logged as an event):

        1. Mark the app not-running — no new request scheduling — and move
           ``READY → DRAINING`` (a no-op after :meth:`begin_draining`); the
           scheduler stops firing (hosted services keep running).
        2. End WebSocket connections and event streams (:meth:`close_connections`)
           and drain in-flight requests, together up to ``drain_timeout`` seconds.
        3. Await in-flight scheduled runs (``ScheduleModule`` ``job_drain_timeout``,
           default what is left of ``drain_timeout``), then cancel them.
        4. Stop hosted services in reverse start order.
        5. Await running ``@on_event`` handler tasks with what is left of the
           budget (or ``EventsModule``'s ``drain_timeout``), then cancel them —
           after jobs and services, so events they emit while stopping run.
        6. Await signal listeners nobody waits for (``background=True``, ``emit_sync``)
           with what is left of the budget, then cancel them.
        7. Invoke user-registered ``on_shutdown`` callbacks in reverse order.
        8. Run ``@pre_destruct`` hooks in reverse topological order.

        The app ends ``STOPPED`` (a ``FAILED`` app stays ``FAILED``).
        Idempotent: concurrent or repeated calls return as soon as the first
        shutdown has completed.
        """
        if self._shutdown_running:
            await self._shutdown_complete.wait()
            return
        shutdown_t0 = time.perf_counter()
        self._shutdown_running = True
        self._tell_stopping()  # an app that never started, or failed to, has no DRAINING state
        if self._lifecycle_state is AppLifecycleState.READY:
            await self._transition(AppLifecycleState.DRAINING, "shutdown")
        self._logger.log(
            f"Shutdown initiated (drain_timeout={drain_timeout}s, in_flight={len(self._in_flight)})",
            context="Shutdown",
            in_flight=len(self._in_flight),
            drain_timeout=drain_timeout,
        )
        # Fire ShutdownBegin early so listeners can observe the
        # transition before the drain / pre_destruct machinery runs.
        await self._signals.emit(ShutdownBegin(app=self))
        if self._scheduling is not None:
            self._scheduling.stop_firing()
        drain_t0 = time.perf_counter()
        # 1. Drain in-flight requests; WebSocket connections and event streams are among them, and
        # are told to end.
        draining: list[asyncio.Future[Any]] = list(self._in_flight)
        apps = self._with_mounted()
        for app in apps:
            app._ws_open.closing = app._streams_open.closing = True
            app._ws_open.forget_clients()
        if draining or any(app._in_flight for app in apps):
            draining.append(asyncio.ensure_future(self.close_connections(timeout=drain_timeout)))
        elif self._channels is not None:
            self._channels._end_streams()
        if draining:
            self._logger.log(
                f"Draining {len(self._in_flight)} in-flight request(s)",
                context="Shutdown",
                in_flight=len(self._in_flight),
            )
            try:
                await asyncio.wait_for(
                    asyncio.gather(*draining, return_exceptions=True),
                    timeout=drain_timeout,
                )
                self._logger.log("All in-flight requests drained", context="Shutdown")
            except asyncio.TimeoutError:
                self._logger.warn(
                    f"Drain timeout after {drain_timeout}s; "
                    f"{len(self._in_flight)} request(s) still in flight",
                    context="Shutdown",
                    in_flight=len(self._in_flight),
                )
        # Scheduled runs, then hosted services (reverse start order) — before
        # on_shutdown and @pre_destruct, so their dependencies are still alive.
        if self._scheduling is not None:
            await self._scheduling.stop(remaining=drain_timeout - (time.perf_counter() - drain_t0))
        # Event handler tasks: await them with what is left of the budget (or
        # EventsModule's drain_timeout), then cancel the rest. After jobs and
        # services, so events emitted while they stop are delivered.
        if self._events is not None:
            await self._events._on_drain(max(0.0, drain_timeout - (time.perf_counter() - shutdown_t0)))
        # Mounted sub-applications stop with their parent, before its callbacks
        # and ``@pre_destruct`` hooks (they started before the parent was ready).
        if self._mount_lifecycle.active:
            await self._mount_lifecycle.stop(drain_timeout=drain_timeout, logger=self._logger)
        # Async listeners nobody awaited, while what they use is still alive.
        await self._signals._drain(max(0.0, drain_timeout - (time.perf_counter() - shutdown_t0)))
        # 2. User callbacks (reverse registration order).
        if self._on_shutdown_callbacks:
            self._logger.log(
                f"Running {len(self._on_shutdown_callbacks)} on_shutdown callback(s)",
                context="Shutdown",
            )
            for cb in reversed(self._on_shutdown_callbacks):
                try:
                    result = cb()
                    if inspect.isawaitable(result):
                        await result
                except Exception as exc:
                    self._logger.error(
                        f"on_shutdown callback {getattr(cb, '__name__', repr(cb))} raised: {exc}",
                        context="Shutdown",
                        error=type(exc).__name__,
                    )
        if self._save_clients is not None:  # while the store and the pub/sub backend still run
            await self._save_clients()
        # 3. DI lifecycle hooks.
        self._logger.log("Running @pre_destruct hooks", context="Shutdown")
        errors = await self._lifecycle.run_pre_destruct(timeout=drain_timeout)
        for err in errors:
            self._logger.error(
                f"Lifecycle shutdown error: {err}",
                context="Shutdown",
                error=type(err).__name__,
            )
        if self._events is not None:
            await self._events._on_stopped()  # cancel stragglers; emit() raises from now on
        # Those the steps above started (a cancelled handler's EventHandlerFailed).
        await self._signals._drain(max(0.0, drain_timeout - (time.perf_counter() - shutdown_t0)))
        if self._lifecycle_state is not AppLifecycleState.FAILED:
            await self._transition(AppLifecycleState.STOPPED)
            # Background listeners of that last event.
            await self._signals._drain(max(0.0, drain_timeout - (time.perf_counter() - shutdown_t0)))
        for app in self._with_mounted():
            app._ws_open.forget_clients()  # those that left while the app was stopping
            app._ws_open.closing = app._streams_open.closing = (
                False  # a stopped app answers whoever still calls it, as for HTTP
            )
        self._logger.log("Shutdown complete. Goodbye.", context="Shutdown")
        self._shutdown_complete.set()

    # -- Exception handler dispatch ---------------------------------------

    async def _dispatch_exception_handlers(
        self,
        exc: BaseException,
        *,
        request: Request,
        handlers: list[Any],
        request_cache: dict[type, Any],
        framework_values: dict[type, Any],
        owning_module: type | None,
        compiled: "CompiledHandler | None",
    ) -> Response | None:
        """Find and invoke the first matching ``@exception_handler``.

        ``handlers`` is the effective chain in priority order — route
        handlers first, then controller, then global. Each entry was
        decorated with :func:`exception_handler` and is therefore a
        DI provider with ``ExceptionHandlerMeta`` attached.

        Returns ``None`` when no handler claims the exception, in which
        case the caller falls back to the framework's built-in error
        response. Returns a :class:`Response` when a handler matched
        (its return value is coerced through :func:`_coerce_to_response`
        so handlers may also return dicts / Pydantic models / tuples /
        ``None`` like normal route functions).

        ``compiled`` is ``None`` when the error was raised outside any
        route (global middleware, the session engine); the app-level
        encoder is used then. A handler whose ``catch`` raises is reported
        as :class:`_ExceptionHandlerFailure` so the caller can log both
        exceptions and render a 500.
        """
        if not handlers:
            return None
        for handler in handlers:
            meta = getattr(handler, EXCEPTION_HANDLER_META, None)
            if not isinstance(meta, ExceptionHandlerMeta):
                # Defensive: a non-decorated entry slipped in. Treat as
                # "does not match" rather than raising — the user
                # already saw a startup-time error if this path was
                # reachable.
                continue
            if not isinstance(exc, meta.exceptions):
                continue
            try:
                if isinstance(handler, type):
                    # Class form: resolve through DI so ``__init__``
                    # dependencies populate, then call ``catch(exc,
                    # request)``. Per-route handlers resolve in the
                    # controller's module; globals have no module
                    # restriction.
                    is_global = handler in self._global_exception_handlers
                    handler_owning = None if is_global else owning_module
                    instance = await self._container.resolve(
                        handler,
                        request_cache=request_cache,
                        framework_values=framework_values,
                        owning_module=handler_owning,
                    )
                    result = instance.catch(exc, request)
                else:
                    # Function-form: call directly with ``(exc, request)``.
                    # Function-form handlers are intentionally NOT
                    # registered as DI providers — their parameters
                    # describe the dispatcher's call site, not a graph
                    # of dependencies. Users that want DI should use
                    # the class form.
                    result = handler(exc, request)
                if inspect.isawaitable(result):
                    result = await result
                encoder = (compiled.encoder if compiled is not None else None) or self._json_encoder
                self._note_tuple(result, request)
                if request._received is not None:
                    result = request._received.as_data(result)
                return _coerce_to_response(result, encoder=encoder, tuple_status=self._tuple_status)
            except Exception as handler_error:
                # A failing handler is a bug — including one that returns a
                # value that cannot be rendered. Report it with both the
                # handler's exception and the one it was handling so the
                # calling boundary can log them together and render a 500
                # (without offering the new error to the handlers again).
                raise _ExceptionHandlerFailure(handler, exc, handler_error) from handler_error
        return None

    # -- Error rendering (route and request boundaries) --------------------

    def _render_error(
        self,
        err: LaurenError,
        *,
        status: int | None = None,
        code: str | None = None,
        encoder: JSONEncoder | None = None,
        request: Request | None = None,
        debug: dict[str, Any] | None = None,
    ) -> Response:
        """Render ``err`` in the app's ``error_format`` (may raise if encoding fails)."""
        return _error_response(
            err,
            status=status,
            code=code,
            error_format=self._error_format,
            encoder=encoder or self._json_encoder,
            instance=self._problem_instance(request.path) if request is not None else None,
            problem_type_base=self._problem_type_base,
            debug=debug,
        )

    def _internal_error_response(
        self,
        exc: BaseException,
        *,
        encoder: JSONEncoder | None = None,
        request: Request | None = None,
    ) -> Response:
        """The canonical ``internal_error`` 500 envelope for ``exc``.

        With debug pages enabled and an allowed client, the response is the
        debug report instead (see :meth:`_debug_error_response`). Never
        raises: if the configured encoder cannot render even this envelope,
        the stdlib encoder is used, and failing that a static body.
        """
        if self._debug is not None and request is not None:
            debug_response = self._debug_error_response(exc, request=request, encoder=encoder)
            if debug_response is not None:
                return debug_response
        error = LaurenError("internal server error", detail={"type": type(exc).__name__})
        for candidate in (encoder or self._json_encoder, StdlibJSONEncoder()):
            try:
                return self._render_error(
                    error, status=500, code="internal_error", encoder=candidate, request=request
                )
            except Exception:
                continue
        return Response(_STATIC_INTERNAL_ERROR_BODY, status=500, media_type="application/json")

    def _debug_error_response(
        self,
        exc: BaseException,
        *,
        request: Request,
        encoder: JSONEncoder | None,
    ) -> Response | None:
        """The development error page for ``exc``, or ``None`` to send the plain 500.

        ``None`` when the client is not allowed to see debug output or when
        rendering the report itself fails — that secondary error is logged and
        the caller falls back to the normal envelope (never a 500 inside a 500).
        """
        config = self._debug
        if config is None:
            return None
        try:
            from . import _debug

            if not _debug.client_allowed(config, request):
                return None
            info = _debug.collect(exc, request=request, app=self, config=config)
            if _debug.prefers_html(request.headers.get("accept")):
                return Response(
                    _debug.render_html(info),
                    status=500,
                    headers=Headers([("cache-control", "no-store")]),
                    media_type="text/html; charset=utf-8",
                )
            error = LaurenError("internal server error", detail={"type": type(exc).__name__})
            return self._render_error(
                error, status=500, code="internal_error", encoder=encoder, request=request, debug=info
            ).with_header("cache-control", "no-store")
        except Exception as render_error:
            self._log_debug_failure(render_error, exc, request)
            return None

    def _debug_raised_at(self, exc: HTTPError, request: Request) -> dict[str, Any] | None:
        """``debug.raised_at`` for an ``HTTPError`` response (``DebugConfig(include_4xx=True)``)."""
        config = self._debug
        if config is None or not config.include_4xx:
            return None
        try:
            from . import _debug

            if not _debug.client_allowed(config, request):
                return None
            return _debug.raised_at(exc, config)
        except Exception as render_error:
            self._log_debug_failure(render_error, exc, request)
            return None

    def _log_debug_failure(self, render_error: Exception, exc: BaseException, request: Request) -> None:
        """Log a failure of the debug renderer itself, naming the error it was rendering."""
        logger.error(
            "Debug error page failed while rendering %s (%s %s); sending the normal response",
            type(exc).__name__,
            request.method,
            request.path,
            exc_info=(type(render_error), render_error, render_error.__traceback__),
        )
        self._logger.error(
            f"Debug error page failed while rendering {type(exc).__name__}: "
            f"{type(render_error).__name__}: {render_error}",
            context="Request",
            method=request.method,
            path=request.path,
            error=type(render_error).__name__,
            origin="debug_renderer",
            cause=type(exc).__name__,
        )

    def _render_http_error(
        self,
        exc: HTTPError,
        *,
        request: Request,
        encoder: JSONEncoder | None,
        origin: str,
    ) -> Response:
        """Render ``exc``'s own envelope and headers, never raising.

        If its ``detail`` cannot be encoded, the error is logged and rendered
        with the same status, ``code`` and headers but no detail; if even that
        fails, the response is the internal-error 500.
        """
        debug = self._debug_raised_at(exc, request) if self._debug is not None else None
        try:
            resp = self._render_error(exc, encoder=encoder, request=request, debug=debug)
        except Exception as render_error:
            self._log_unhandled(render_error, request, origin=f"{origin} (rendering {type(exc).__name__})")
            try:
                resp = self._render_error(
                    LaurenError(str(exc.message), headers=getattr(exc, "headers", ())),
                    status=exc.status_code,
                    code=exc.code,
                    encoder=StdlibJSONEncoder(),
                    request=request,
                )
            except Exception:
                return self._internal_error_response(render_error, encoder=encoder, request=request)
        if debug is not None:
            resp = resp.with_header("cache-control", "no-store")
        return resp

    def _guard_denial(self, guard_cls: type, *, message: str, detail: dict[str, Any]) -> HTTPError:
        """The error a guard's falsy ``can_activate`` answers with.

        ``ForbiddenError`` unless the guard class declares ``deny_error`` —
        an ``HTTPError`` subclass (called as ``deny_error(message,
        detail=detail)``) or a zero-argument factory returning an
        ``HTTPError``. Compiled at startup; a guard registered after the app
        was built is compiled on first use.
        """
        denial = self._guard_denials.get(guard_cls)
        if denial is None:
            denial = self._guard_denials[guard_cls] = _compile_guard_denial(guard_cls)
        if isinstance(denial, type):
            return denial(message, detail=detail)
        error = denial()
        if not isinstance(error, HTTPError):
            raise TypeError(
                f"deny_error factory of guard {guard_cls.__name__} returned {type(error).__name__}, "
                "expected an HTTPError instance"
            )
        return error

    def _enforce_content_type(self, request: Request, gate: Any, route: str) -> None:
        """Apply a route's :class:`~lauren._codecs._plan.ContentGate` before the body is read.

        A strict gate raises :class:`UnsupportedMediaTypeError` (415, with
        ``Accept-Post`` / ``Accept-Patch`` listing what is supported); a "warn"
        gate logs the first occurrence of each media type per route (up to a
        bounded number per route) and lets the request through.
        """
        problem = gate.problem(request.headers)
        if problem is None:
            return
        method = request.method
        if gate.strict:
            headers = {gate.allow_header: ", ".join(gate.supported)} if gate.allow_header else None
            raise UnsupportedMediaTypeError(
                f"{method} {route} expects {gate.label}, got {problem}",
                detail={
                    "content_type": request.headers.get("content-type"),
                    "supported": list(gate.supported),
                },
                headers=headers,
            )
        seen = self._content_type_warned.setdefault((method, route), set())
        if problem in seen or len(seen) >= _CONTENT_TYPE_WARN_LIMIT:
            return
        seen.add(problem)
        message = (
            f"{method} {route} accepted a body with {problem} (expects {gate.label}); "
            "set ContentConfig(strict_content_type=True) to reject such requests with 415"
        )
        logger.warning(message)
        self._logger.warn(message, context="ContentPolicy", method=method, path=route, content_type=problem)

    def _negotiated_response(
        self,
        raw: Any,
        negotiation: Any,
        media: str | None,
        json_encoder: Any,
        plan: Any,
        request: Request,
        *,
        as_data: bool = False,
    ) -> Response:
        """Serialize a structured result in the media type negotiated from ``Accept``."""
        if media is None:  # ``strict_accept`` and nothing acceptable
            raise negotiation.not_acceptable(request.headers.get("accept"))
        encoder = negotiation.encoder(media, json_encoder)
        if plan is not None:
            response = plan.coerce(raw, encoder, as_data=as_data)
        else:
            response = _coerce_to_response(
                raw, encoder=encoder, pagination=self._pagination, tuple_status=self._tuple_status
            )
        return _add_vary_accept(response) if negotiation.vary else response

    def _log_unhandled(self, exc: BaseException, request: Request, *, origin: str) -> None:
        """Log an exception that no handler claimed, with its traceback."""
        logger.error(
            "Unhandled error in %s (%s %s)",
            origin,
            request.method,
            request.path,
            exc_info=(type(exc), exc, exc.__traceback__),
        )
        self._logger.error(
            f"Unhandled exception in {origin}: {type(exc).__name__}: {exc}",
            context="Request",
            method=request.method,
            path=request.path,
            error=type(exc).__name__,
            origin=origin,
        )

    def _log_handler_failure(self, failure: _ExceptionHandlerFailure, request: Request) -> None:
        """Log an ``@exception_handler`` that raised, naming what it was handling."""
        err = failure.handler_error
        logger.error(
            "Exception handler %s failed while handling %s (%s %s)",
            failure.handler_name,
            type(failure.original).__name__,
            request.method,
            request.path,
            exc_info=(type(err), err, err.__traceback__),
        )
        self._logger.error(
            f"Exception handler {failure.handler_name} failed while handling "
            f"{type(failure.original).__name__}: {type(err).__name__}: {err}",
            context="Request",
            method=request.method,
            path=request.path,
            error=type(err).__name__,
            origin="exception_handler",
            handler=failure.handler_name,
            cause=type(failure.original).__name__,
        )

    def _note_tuple(self, value: Any, request: Request) -> None:
        """``response_tuples="data"``: warn once for each route that returns what looks like ``(body, status)``."""
        if self._tuple_status or not _looks_like_status(value):
            return
        route = f"{request.method} {request._route_template or '(no route)'}"
        if route in self._noted_tuples:
            return
        self._noted_tuples.add(route)
        logger.warning(
            "%s returned a tuple that looks like (body, status) with the status %d. This app has "
            'response_tuples="data", so it was sent as a JSON array. If the status was meant, return a Response or '
            "a typed result such as Created(...), or raise an HTTPError; if it is data, return a list.",
            route,
            value[1],
        )

    def _log_contract_violation(self, violation: ResponseContractViolation, request: Request | None) -> None:
        """Log a response-contract violation at ERROR with its structured issues."""
        issues = [issue.to_dict() for issue in violation.issues]
        method = request.method if request is not None else None
        path = request.path if request is not None else None
        logger.error(
            "Response of %s (%s) violates its declared type (response_validation=%r): %s",
            violation.handler,
            violation.route,
            violation.mode,
            "; ".join(str(issue) for issue in violation.issues),
        )
        try:
            self._logger.error(
                f"Response contract violated by {violation.handler} ({violation.route}): "
                f"{len(violation.issues)} issue(s)",
                context="ResponseContract",
                method=method,
                path=path,
                handler=violation.handler,
                route=violation.route,
                mode=violation.mode,
                issues=issues,
            )
        except Exception:  # a broken logger must not change the response
            logger.exception("Logging a response-contract violation failed")

    def _contract_violation_response(
        self,
        violation: ResponseContractViolation,
        *,
        encoder: JSONEncoder | None,
        request: Request,
    ) -> Response:
        """The 500 ``response_validation_error`` envelope (issues only with debug pages)."""
        detail: dict[str, Any] = {}
        debug = False
        if self._debug is not None:
            try:
                from . import _debug

                debug = _debug.client_allowed(self._debug, request)
            except Exception:  # pragma: no cover - defensive
                debug = False
        if debug:
            detail["issues"] = [issue.to_dict() for issue in violation.issues]
        error = LaurenError("response validation failed", detail=detail)
        for candidate in (encoder or self._json_encoder, StdlibJSONEncoder()):
            try:
                response = self._render_error(
                    error, status=500, code="response_validation_error", encoder=candidate, request=request
                )
                return response.with_header("cache-control", "no-store") if debug else response
            except Exception:
                continue
        return self._internal_error_response(violation, request=request)  # pragma: no cover

    def _warn_undeclared_raise(self, exc: HTTPError, compiled: CompiledHandler) -> None:
        """Debug pages on: warn once per (route, class) when a handler raises an undeclared error."""
        declared = tuple(spec.exc_type for spec in compiled.raises)
        if isinstance(exc, declared):
            return
        code = getattr(compiled.handler_fn, "__code__", None)
        tb = exc.__traceback__
        raised_by_handler = False
        while tb is not None:
            if tb.tb_frame.f_code is code:
                raised_by_handler = True
                break
            tb = tb.tb_next
        if not raised_by_handler:
            return  # guards, extraction and interceptors raise for their own reasons
        route = f"{compiled.route_meta.method} {compiled.path_template}"
        key = (route, type(exc))
        if key in self._undeclared_raise_warned:
            return
        self._undeclared_raise_warned.add(key)
        message = (
            f"{route} raised {type(exc).__name__} ({exc.status_code}), which its @raises "
            f"declarations do not list; add @raises({type(exc).__name__}) so the OpenAPI document "
            "and generated clients know about it"
        )
        logger.warning(message)
        self._logger.warn(message, context="ResponseContract", route=route, error=type(exc).__name__)

    def _problem_instance(self, path: str) -> str | None:
        """The ``instance`` member for ``path``; only RFC 9457 responses have one."""
        return _instance_reference(path) if self._error_format == "rfc9457" else None

    def _render_middleware_error(self, err: LaurenError, path: str) -> Response:
        """Render an error a built-in middleware answers with (reached through the request context)."""
        return _error_response(
            err,
            error_format=self._error_format,
            encoder=self._json_encoder,
            instance=self._problem_instance(path),
            problem_type_base=self._problem_type_base,
        )

    def _routing_path(self, request: Request) -> str:
        """The path the router matches: the raw path under ``match_raw_path``, else ``request.path``."""
        if self._match_raw_path:
            raw: str | None = getattr(request, _RAW_PATH_ATTR, None)
            return raw if raw is not None else raw_routing_path(None, request.path)
        return request.path

    async def _render_routing_error(
        self,
        exc: HTTPError,
        *,
        request: Request,
        request_cache: dict[type, Any],
        framework_values: dict[type, Any],
    ) -> Response:
        """Render a 404 / 405 / 400 from routing, offering it to the global exception handlers first.

        A handler's 405 response without ``Allow`` gets the router's list
        (RFC 9110 §15.5.6). Unclaimed, the error renders its own envelope.
        """
        if self._global_exception_handlers:
            try:
                handled = await self._dispatch_exception_handlers(
                    exc,
                    request=request,
                    handlers=self._global_exception_handlers,
                    request_cache=request_cache,
                    framework_values=framework_values,
                    owning_module=None,
                    compiled=None,
                )
            except _ExceptionHandlerFailure as failure:
                self._log_handler_failure(failure, request)
                return self._internal_error_response(failure.handler_error, request=request)
            if handled is not None:
                if (
                    isinstance(exc, MethodNotAllowedError)
                    and exc.allow
                    and handled.status == 405
                    and "allow" not in handled.headers
                ):
                    handled = handled.with_header("allow", ", ".join(exc.allow))
                return handled
        return self._render_error(exc, request=request)

    def _slash_redirect(self, request: Request, path: str) -> Response:
        """``308`` to the canonical spelling of the request path (query and root path kept)."""
        root: str = request.root_path
        # A raw path is encoded already, except for characters a client must not send, like a backslash.
        encoded = quote(path, safe=PATH_SAFE + "%" if self._match_raw_path else PATH_SAFE)
        location = same_site_location(
            quote(root.rstrip("/"), safe=PATH_SAFE) + encoded, request._raw_query_string
        )
        return Response(b"", status=308, headers=Headers([("location", location)]))

    async def _render_outer_error(
        self,
        exc: Exception,
        *,
        request: Request,
        request_cache: dict[type, Any],
        framework_values: dict[type, Any],
        origin: str,
    ) -> Response:
        """Render an exception that escaped the route boundary.

        Errors raised by a global middleware (before or after ``call_next``),
        by global-middleware resolution, or by the session engine land here.
        Only *global* exception handlers apply: the error was raised outside
        any controller or route, so route- and controller-level handlers are
        not in force. An unclaimed ``HTTPError`` renders its own status; any
        other exception is logged with its traceback and becomes a 500. A
        connection error raised while the client is gone is not an error at all
        (:func:`~lauren._asgi._lifetime.abandon`).
        """
        if _is_client_gone(request, exc):
            return _abandon(request)
        try:
            handled = await self._dispatch_exception_handlers(
                exc,
                request=request,
                handlers=self._global_exception_handlers,
                request_cache=request_cache,
                framework_values=framework_values,
                owning_module=None,
                compiled=None,
            )
        except _ExceptionHandlerFailure as failure:
            self._log_handler_failure(failure, request)
            return self._internal_error_response(failure.handler_error, request=request)
        if handled is not None:
            return handled
        if isinstance(exc, HTTPError):
            return self._render_http_error(exc, request=request, encoder=self._json_encoder, origin=origin)
        self._log_unhandled(exc, request, origin=origin)
        return self._internal_error_response(exc, request=request)

    async def _finalize_request_scope(self, request_cache: dict[type, Any]) -> None:
        """Finalize request-scoped instances: ``@pre_destruct``, then ``aclose()``.

        Delegates to the shared finaliser (:func:`lauren._di._scope.finalize_scope`)
        used by WebSocket connections and :class:`~lauren.context.OperationScope`
        too: newest instance first, errors logged and never raised. The keys
        are snapshotted while the arena lease still holds the pooled dict.
        """
        await finalize_scope(self._container, request_cache, origin="request")

    # -- Request logging --------------------------------------------------

    def _log_request(
        self,
        request: Request,
        response: Response | None,
        started_at: float,
        *,
        handler: str | None,
    ) -> None:
        """Emit a DEBUG-level request/response trace.

        Applications that don't want per-request logs simply keep the logger
        at INFO or above — records below the threshold are dropped cheaply.
        Goes through the public :class:`~lauren.logging.Logger` protocol
        (``level`` + ``log_record``) and never raises: a broken logger must
        not turn a computed response into a 500.
        """
        try:
            status = response.status if response is not None else 0
            duration = time.perf_counter() - started_at
            # Pick an appropriate level based on status class.
            if status >= 500:
                level = LogLevel.ERROR
            elif status == 499 and request._disconnected:
                level = LogLevel.INFO  # the client left; not a failure of ours
            elif status >= 400:
                level = LogLevel.WARN
            else:
                level = LogLevel.DEBUG
            # Avoid building extras when the record would be filtered anyway.
            if int(level) < int(self._logger.level):
                return
            msg_handler = f" → {handler}" if handler else ""
            message = f"{request.method} {request.path} {status} {format_duration_ms(duration)}{msg_handler}"
            extra: dict[str, Any] = {
                "method": request.method,
                "path": request.path,
                "status": status,
                "duration_ms": round(duration * 1000, 3),
            }
            if handler:
                extra["handler"] = handler
            ctx = _CURRENT_CONTEXT.get()
            if ctx is not None:
                extra["route"] = ctx.route or self._observability.unmatched
                extra["request_id"] = ctx.request_id
            self._logger.log_record(LogRecord(level=level, message=message, context="Request", extra=extra))
        except Exception:
            logger.exception("Request logging failed (%s %s)", request.method, request.path)

    # -- Request dispatch -------------------------------------------------

    async def handle(self, request: Request) -> Response:
        """Dispatch a :class:`Request` through middleware, guards and handler.

        Global middlewares run **before** routing so they can intercept every
        request — including OPTIONS preflight — regardless of whether a
        matching route exists.  Per-route and controller middlewares run after
        routing (they need access to the compiled handler).

        Every dispatch acquires a :class:`RequestAllocation` bundle from
        the app's :class:`RequestArena`. The bundle's ``request_cache``
        holds request-scoped DI instances; ``framework_values`` is
        re-populated per call with the live ``Request`` so the DI
        container can short-circuit ``Request`` lookups; ``kwargs``
        holds handler arguments assembled from the extractor plan.

        Every container returned from the lease is cleared on exit, so
        pooled allocations never leak user data across requests.
        """
        t0 = time.perf_counter()
        # These track the outcome across every exit path so the
        # RequestComplete emission in the outer ``finally`` sees a
        # consistent view regardless of whether routing succeeded or
        # the handler raised. ``final_response`` is populated on every
        # return path; ``captured_error`` is populated only when an
        # error was surfaced (HTTPError or an unhandled exception).
        final_response: Response | None = None
        captured_error: BaseException | None = None
        # Tracks the handler qualname for request logging; set inside
        # _route_and_run once a route is matched.
        handler_qualname: str | None = None
        # The request context ``__call__`` made current (``None`` when ``handle`` is
        # driven directly); its ``timings`` dict exists only with phase timings on.
        _ctx = _CURRENT_CONTEXT.get()
        _tm = _ctx.timings if _ctx is not None else None
        _sig = self._signals
        # Fire RequestReceived as the very first thing so listeners
        # see the request before any routing decisions have been made.
        # ``wants`` keeps the no-listener case from even building the event.
        # The request events are built with positional arguments, in field order
        # and timestamp first: that takes about half the time of keywords.
        if _sig.wants(RequestReceived):
            await _sig.emit(RequestReceived(time.monotonic(), request, _ctx))
        try:
            # Acquire the arena lease before building the global middleware
            # chain so that ``framework_values`` is available for DI
            # resolution of global middleware instances.
            alloc = self._arena._acquire()  # ``lease()`` without its context manager
            try:
                # ``request_cache`` holds request-scoped DI instances; the
                # extractor/guard/controller paths all receive the same
                # pooled dict so a single cache entry is visible to every
                # stage. ``framework_values`` maps runtime-supplied
                # dependencies (``Request``, subclasses of Request) so the
                # DI container can short-circuit before walking its
                # provider graph.
                request_cache = alloc.request_cache
                framework_values = alloc.framework_values
                framework_values[Request] = request
                framework_values[type(request)] = request
                # EventPublisher joins this request's DI scope through the lease.
                request._lauren_lease = alloc  # type: ignore[attr-defined]
                kwargs_dict = alloc.kwargs
                if _ctx is not None:
                    # ``ModuleRef.resolve`` of a request-scoped token reaches this request's scope here.
                    _ctx._lease = alloc

                async def _route_and_run(req: Request) -> Response:
                    """Routing → per-route middleware → guards → interceptors → handler."""
                    nonlocal captured_error, handler_qualname

                    # --- Routing ---
                    _t_route = time.perf_counter() if _tm is not None else 0.0
                    try:
                        if self._version_routing is not None:
                            entry, params, host_params = self._version_routing.find(
                                req, self._routing_path(req)
                            )
                            if host_params:
                                req._host_params = MappingProxyType(host_params)
                        elif self._host_routing:
                            entry, params, host_params = self._router.find_host(
                                req.method,
                                self._routing_path(req),
                                req.host,
                            )
                            if host_params:
                                req._host_params = MappingProxyType(host_params)
                        else:
                            entry, params = self._router.find(
                                req.method, self._routing_path(req) if self._match_raw_path else req.path
                            )
                    except RouteRedirect as redirect:
                        if _ctx is not None:
                            _ctx.route = self._observability.unmatched
                        return self._slash_redirect(req, redirect.path)
                    except HTTPError as e:
                        # No route, wrong method, malformed path, unsupported API version.
                        if _ctx is not None:
                            _ctx.route = self._observability.unmatched
                        if (
                            self._auto_options
                            and isinstance(e, MethodNotAllowedError)
                            and req.method == "OPTIONS"
                        ):
                            # ``RoutingConfig(auto_options=True)``: answer the
                            # path's methods (CORS preflights were already
                            # handled by a global middleware, if any).
                            return Response(b"", status=204, headers=Headers([("allow", ", ".join(e.allow))]))
                        # Global exception handlers may claim routing errors
                        # (no route — hence no route/controller chain — exists).
                        captured_error = e
                        return await self._render_routing_error(
                            e, request=req, request_cache=request_cache, framework_values=framework_values
                        )

                    compiled = self._handlers[entry.handler_key]
                    # Per-route encoder wins over the app-level encoder.
                    effective_encoder = compiled.encoder or self._json_encoder
                    # Sanctioned in-place reuse — the one place the framework mutates
                    # a container that an accessor hands out by reference
                    # (``Request.path_params`` is the live ``_path_params``).
                    # See CLAUDE.md §8 and PRD-02 §11.1.
                    #
                    # It is safe *only* because ``Request.reset`` assigns a fresh
                    # ``{}`` that is unshared with any earlier request (a
                    # user-constructed request's dict is likewise empty), so nothing
                    # retained from a previous request can be mutated here. It is
                    # also load-bearing: global middlewares wrap this routing step,
                    # so a reference they take before routing is empty at capture
                    # time and must observe the params appearing in the *same*
                    # object. Assigning a fresh dict instead would silently break
                    # that pre-routing snapshot, which
                    # tests/integration/test_pre_routing_path_params_snapshot.py
                    # locks. Saves one allocation per request on the hot path.
                    req._path_params.clear()
                    req._path_params.update(params)
                    req._matched_route = entry
                    req._handler_class = compiled.controller_cls
                    req._handler_func = compiled.handler_fn
                    req._route_template = entry.path_template
                    if _ctx is not None:
                        # Low-cardinality labels for everything downstream (logs, metrics, spans).
                        _ctx.route = _ctx._prefix + entry.path_template
                        _ctx._routed = compiled
                        if _tm is not None:
                            _tm["routing"] = time.perf_counter() - _t_route
                        if _sig.wants(RequestRouted):
                            await _sig.emit(
                                RequestRouted(
                                    time.monotonic(), _ctx, _ctx.route, _ctx.handler, _ctx.controller
                                )
                            )
                    if compiled.form_plan is not None:
                        req.__dict__["__lauren_form_plan__"] = compiled.form_plan
                        if compiled.form_buffer_body:
                            req.__dict__["__lauren_form_buffer_body__"] = True
                    handler_qualname = getattr(compiled.handler_fn, "__qualname__", None)

                    # Effective guard chain: global guards run FIRST, then the
                    # route's compiled chain (which itself is class-then-method).
                    # Global guards see no controller-module restriction so they
                    # behave like cross-cutting middleware.
                    effective_guards: Sequence[type] = compiled.guards
                    if self._global_guards:
                        effective_guards = (*self._global_guards, *compiled.guards)

                    # Effective interceptor chain: global interceptors are outermost,
                    # then controller-level, then method-level.
                    effective_interceptors: Sequence[type] = compiled.interceptors
                    if self._global_interceptors:
                        effective_interceptors = (*self._global_interceptors, *compiled.interceptors)

                    owning_module = compiled.owning_module

                    async def run_handler(req2: Request) -> Response:
                        # Guards
                        ctx = ExecutionContext(
                            request=req2,
                            handler_class=compiled.controller_cls,
                            handler_func=compiled.handler_fn,
                            route_template=compiled.path_template,
                            metadata=compiled.metadata,
                            request_context=_ctx,
                        )
                        _t_guards = time.perf_counter() if _tm is not None else 0.0
                        for guard_cls in effective_guards:
                            # Global guards have no controller-module
                            # restriction; per-route guards resolve within
                            # the controller's owning module just like
                            # before.
                            guard_owning = owning_module if guard_cls in compiled.guards else None
                            guard = self._container._built(guard_cls, framework_values, guard_owning)
                            if guard is MISS:
                                guard = await self._container.resolve(
                                    guard_cls,
                                    request_cache=request_cache,
                                    framework_values=framework_values,
                                    owning_module=guard_owning,
                                )
                            ok = await guard.can_activate(ctx)
                            if not ok:
                                # ``ForbiddenError`` unless the guard declares
                                # ``deny_error`` (compiled at startup).
                                raise self._guard_denial(
                                    guard_cls,
                                    message=f"guard {guard_cls.__name__} denied the request",
                                    detail={"guard": guard_cls.__name__},
                                )
                        if _tm is not None:
                            _tm["guards"] = time.perf_counter() - _t_guards

                        # Content-type gate: right after guards (401/403 still
                        # win), before interceptors and before any body byte
                        # is read.
                        if compiled.content_gate is not None:
                            self._enforce_content_type(req2, compiled.content_gate, compiled.path_template)
                        if compiled.http_policy is not None:
                            if compiled.http_policy.require_if_match:
                                _require_if_match(req2)
                            if compiled.http_policy.early_hints:
                                await req2.send_early_hints(*compiled.http_policy.early_hints)
                        # Response negotiation (``produces=``): chosen once, before
                        # interceptors, so a response cache can key on it.
                        _negotiation = compiled.negotiation
                        _negotiated: str | None = None
                        if _negotiation is not None:
                            _accept = req2.headers.get("accept")
                            if self._version_routing is not None:
                                _accept = self._version_routing.plain_accept(_accept)
                            _negotiated = _negotiation.select(_accept)
                            if _negotiated is None and _negotiation.early:
                                raise _negotiation.not_acceptable(_accept)
                            if _negotiation.vary:
                                req2._negotiated_media_type = _negotiated or _negotiation.offers[0]  # type: ignore[attr-defined]

                        # Response contract (declared status, typed results,
                        # filter/strict projection) — ``None`` keeps the plain path.
                        _plan = compiled.response_plan

                        # ------------ inner invocation (wrapped by interceptors) ---
                        _received: Received | None = None

                        #
                        # The result is coerced here, so that every layer of the
                        # chain — including the outermost interceptor — receives a
                        # fully coerced ``Response`` from ``call_handler.handle()``.
                        # This removes the burden of understanding the full coercion
                        # table from interceptor authors: they always see a stable
                        # ``Response`` object with ``.status_code``, ``.headers``,
                        # ``.body``, etc.
                        async def _coerced_invoke() -> Response:
                            nonlocal _received
                            _t_extract = time.perf_counter() if _tm is not None else 0.0
                            if compiled.form_buffer_body:
                                await req2.body()
                            # Instantiate controller + extract args
                            controller = self._container._built(
                                compiled.controller_cls, framework_values, owning_module
                            )
                            if controller is MISS:
                                controller = await self._container.resolve(
                                    compiled.controller_cls,
                                    request_cache=request_cache,
                                    framework_values=framework_values,
                                    owning_module=owning_module,
                                )
                            # Build kwargs directly into the pooled dict.
                            # ``kwargs_dict`` starts empty (``alloc.kwargs`` was
                            # cleared on lease acquisition); we clear any prior
                            # content defensively in case a middleware populated
                            # the scratch earlier in the chain.
                            kwargs_dict.clear()
                            # Every failing parameter is collected into one 422;
                            # the list is allocated on the first failure only.
                            failures: list[tuple[Extraction, ExtractorError]] | None = None
                            reported = 0
                            for ext in compiled.extractions:
                                source = ext.source
                                if source == "request":
                                    kwargs_dict[ext.name] = req2
                                elif source == "execution_context":
                                    kwargs_dict[ext.name] = ctx
                                elif source == "background_tasks":
                                    # Lazy-create once per request; same instance
                                    # for all bg params in the same handler.
                                    _bg: _BackgroundTasks | None = req2.state.get(_BG_TASKS_ATTR)
                                    if _bg is None:
                                        _bg = _BackgroundTasks()
                                        req2.state._lauren_bg_tasks = _bg
                                    kwargs_dict[ext.name] = _bg
                                elif source == "deadline":
                                    kwargs_dict[ext.name] = _deadline_of(req2)
                                elif source == "request_context":
                                    kwargs_dict[ext.name] = (
                                        _ctx if _ctx is not None else _observe.detached_context(req2)
                                    )
                                elif source == "session":
                                    # The session engine (installed by the factory
                                    # when sessions= is set) populated this before
                                    # routing; startup validation guarantees it is
                                    # present whenever a handler injects Session.
                                    kwargs_dict[ext.name] = require_session(req2.state.session)
                                elif source == "state_key" and not ext.pipes:
                                    # ``Annotated[T, Key]``: a dict read; a missing
                                    # value raises the key's error (500 by default).
                                    kwargs_dict[ext.name] = read_state_key(req2, ext)
                                else:
                                    # The plans of path / query / header / cookie
                                    # parameters have nothing to await.
                                    read = getattr(ext.compiled, "read", None)
                                    try:
                                        if read is not None and not ext.pipes:
                                            kwargs_dict[ext.name] = read(req2, ext)
                                        else:
                                            kwargs_dict[ext.name] = await extract_parameter(
                                                req2,
                                                ext,
                                                container=self._container,
                                                request_cache=request_cache,
                                                owning_module=owning_module,
                                                execution_context=ctx,
                                            )
                                    except ExtractorError as extraction_error:
                                        if failures is None:
                                            failures = []
                                        failures.append((ext, extraction_error))
                                        reported += _failure_weight(extraction_error)
                                        if reported >= self._max_issues:
                                            break
                            if failures is not None:
                                raise _merge_failures(failures, self._validation)
                            # ``kwargs`` below re-aliases the same pooled dict so
                            # the existing dispatch branches stay identical.
                            kwargs = kwargs_dict
                            if compiled.watch is not None:
                                _received = compiled.watch.begin(kwargs, req2)
                                req._received = req2._received = _received
                            # Invoke the handler via the descriptor protocol.
                            #
                            # ``raw_descriptor.__get__(instance, cls)`` produces
                            # the correctly bound callable for every descriptor
                            # kind without requiring an explicit binding branch:
                            #   staticmethod   → raw fn (no receiver)
                            #   classmethod    → bound method with cls prepended
                            #   plain function → bound method with self prepended
                            #   custom __get__ → whatever the descriptor decides
                            #
                            # The controller instance is always resolved first so
                            # that ``@post_construct`` hooks and field injection
                            # fire regardless of binding style.
                            #
                            # Sync handlers are offloaded to a thread pool via
                            # ``anyio.to_thread.run_sync`` so blocking I/O does
                            # not stall the event loop.
                            _descriptor = compiled.raw_descriptor
                            _bound = (
                                _descriptor.__get__(controller, compiled.controller_cls)
                                if _descriptor is not None
                                else compiled.handler_fn.__get__(controller, compiled.controller_cls)
                            )
                            raw: Any
                            if _tm is not None:
                                raw = await _observe.timed_call(
                                    compiled, _bound, kwargs, req2, _tm, _t_extract
                                )
                            elif compiled.is_coroutine:
                                raw = await _bound(**kwargs)
                            elif compiled.lifetime is not None:
                                raw = await compiled.lifetime.run_sync(req2, _bound, kwargs)
                            else:
                                raw = await anyio.to_thread.run_sync(functools.partial(_bound, **kwargs))
                            returned = raw
                            if type(raw) is tuple:
                                self._note_tuple(raw, req2)
                            if _received is not None:
                                raw = _received.as_data(returned)
                            #: A tuple from the request does not have the status that ``-> tuple[T, int]`` declares.
                            as_data = raw is not returned and type(raw) is list
                            if compiled.streaming_item_type is not None and not isinstance(raw, Response):
                                return await _coerce_streaming_response(
                                    raw,
                                    item_type=compiled.streaming_item_type,
                                    request=req2,
                                    encoder=effective_encoder,
                                    adapter=compiled.streaming_adapter,
                                    plan=_plan,
                                    on_violation=self._log_contract_violation,
                                    streams=self._streams_open,
                                    on_shutdown=compiled.route_meta.on_shutdown,
                                )
                            if _negotiation is not None and _produces_structured(raw, self._tuple_status):
                                return self._negotiated_response(
                                    raw,
                                    _negotiation,
                                    _negotiated,
                                    effective_encoder,
                                    _plan,
                                    req2,
                                    as_data=as_data,
                                )
                            if _plan is not None:
                                return _plan.coerce(raw, effective_encoder, as_data=as_data)
                            return _coerce_to_response(
                                raw,
                                encoder=effective_encoder,
                                pagination=self._pagination,
                                tuple_status=self._tuple_status,
                            )

                        # Build interceptor chain (innermost first, then wrap
                        # outward so the first declared interceptor is outermost).
                        invoke = (
                            _coerced_invoke if _tm is None else _observe.timed_coerce(_coerced_invoke, _tm)
                        )
                        on_shutdown = compiled.route_meta.on_shutdown
                        if not effective_interceptors:
                            result = await invoke()
                            if on_shutdown is not None and result._on_shutdown is None:
                                result._on_shutdown = on_shutdown
                            return _finalize_http(req2, result, compiled.http_policy)
                        call_handler = CallHandler(invoke)
                        for inter_cls in reversed(effective_interceptors):
                            inter_owning = owning_module if inter_cls in compiled.interceptors else None
                            inter_inst = self._container._built(inter_cls, framework_values, inter_owning)
                            if inter_inst is MISS:
                                inter_inst = await self._container.resolve(
                                    inter_cls,
                                    request_cache=request_cache,
                                    framework_values=framework_values,
                                    owning_module=inter_owning,
                                )
                            call_handler = CallHandler(
                                functools.partial(inter_inst.intercept, ctx, call_handler)
                            )

                        # result is a Response — already coerced inside _coerced_invoke.
                        result = await call_handler.handle()
                        if not isinstance(result, Response):
                            self._note_tuple(result, req2)
                            if _received is not None:
                                result = _received.as_data(result)
                            result = _coerce_to_response(
                                result,
                                encoder=effective_encoder,
                                pagination=self._pagination,
                                tuple_status=self._tuple_status,
                            )
                        if on_shutdown is not None and result._on_shutdown is None:
                            result._on_shutdown = on_shutdown
                        # Cache-Control / auto ETag, 304 / 412, byte ranges (GET / HEAD).
                        return _finalize_http(req2, result, compiled.http_policy)

                    async def _render_route_error(e: Exception) -> Response:
                        """The route boundary: route → controller → global handlers.

                        Gives user-declared handlers a chance to claim the
                        error before falling back to lauren's built-in
                        envelope — e.g. a filter may override the status of
                        a ForbiddenError, or turn a ValueError into a clean
                        response. An unclaimed HTTPError renders its own
                        status; anything else is logged and becomes a 500. A
                        handler whose ``catch`` raises is logged together with
                        the error it was handling and also becomes a 500.
                        """
                        nonlocal captured_error
                        if _is_client_gone(req, e):
                            # A connection error while the client is gone (a truncated
                            # body, a reset): nothing to answer, nobody to answer to.
                            captured_error = e
                            return _abandon(req)
                        if isinstance(e, ResponseContractViolation):
                            # The framework's own 500: exception handlers do not
                            # see it (the handler did not raise, its output is
                            # wrong), and the body never carries the payload.
                            captured_error = e
                            self._log_contract_violation(e, req)
                            return self._contract_violation_response(
                                e, encoder=effective_encoder, request=req
                            )
                        if self._debug is not None and compiled.raises and isinstance(e, HTTPError):
                            self._warn_undeclared_raise(e, compiled)
                        try:
                            handled = await self._dispatch_exception_handlers(
                                e,
                                request=req,
                                # Route handlers come first (they are most
                                # specific), then controller, then global. The
                                # compiled tuple already encodes route-then-
                                # controller; appending globals here keeps the
                                # per-app configuration mutable without having
                                # to recompile every CompiledHandler when
                                # globals change in tests.
                                handlers=[*compiled.exception_handlers, *self._global_exception_handlers],
                                request_cache=request_cache,
                                framework_values=framework_values,
                                owning_module=owning_module,
                                compiled=compiled,
                            )
                        except _ExceptionHandlerFailure as failure:
                            captured_error = failure.handler_error
                            self._log_handler_failure(failure, req)
                            return self._internal_error_response(
                                failure.handler_error, encoder=effective_encoder, request=req
                            )
                        captured_error = e
                        if handled is not None:
                            return handled
                        route_origin = f"handler {handler_qualname or compiled.path_template}"
                        if isinstance(e, HTTPError):
                            return self._render_http_error(
                                e, request=req, encoder=effective_encoder, origin=route_origin
                            )
                        self._log_unhandled(e, req, origin=route_origin)
                        return self._internal_error_response(e, encoder=effective_encoder, request=req)

                    # ``Vary`` / ``Deprecation`` / ``Sunset`` / 410 after a sunset (``None``: nothing to do).
                    _version_policy = compiled.version_policy
                    try:
                        if _version_policy is not None:
                            _version_policy.enter(req)
                        # Per-route onion chain (global mw already wraps
                        # _route_and_run). Built inside the route boundary
                        # so a middleware that fails to resolve (e.g. a
                        # REQUEST-scoped dependency raising) is handled like
                        # any other route error. Request-scoped instances are
                        # torn down by ``handle`` once the whole request —
                        # global middleware and outer error rendering
                        # included — is done with them.
                        # The route's own body limit, before per-route middleware
                        # can read the body (global middleware is bounded by the
                        # app limit).
                        if compiled.body_limit is not None:
                            req._set_body_limit(compiled.body_limit)
                        chain: CallNext = run_handler
                        _lifetime = compiled.lifetime
                        if _lifetime is not None:
                            # ``on_disconnect="cancel"`` / ``timeout=``: the request stage
                            # runs under a cancel scope (routes without either skip this).
                            chain = functools.partial(_lifetime.run, run_handler)
                        if compiled.middleware_chain:
                            req.state  # as for the global ones below
                        # Controller → route middlewares; the global ones already wrap
                        # _route_and_run. They resolve within the controller's module.
                        for mw_cls in reversed(compiled.middleware_chain):
                            mw_instance = self._container._built(mw_cls, framework_values, owning_module)
                            if mw_instance is MISS:
                                mw_instance = await self._container.resolve(
                                    mw_cls,
                                    framework_values=framework_values,
                                    owning_module=owning_module,
                                )
                            chain = _wrap_middleware(mw_instance, chain)
                        routed = await chain(req)
                    except Exception as e:
                        routed = await _render_route_error(e)
                    return routed if _version_policy is None else _version_policy.apply(req, routed)

                # Build global middleware onion around _route_and_run.
                # Global middlewares see every request before routing, so they
                # can intercept OPTIONS preflight, add CORS headers to 404
                # responses, and so on.
                #
                # The whole onion — including resolving each global middleware
                # — runs inside the request-wide error boundary below, so an
                # error raised outside the route (an auth middleware raising
                # UnauthorizedError, a failing session store, …) is rendered
                # like any route error instead of escaping ``handle``.
                # ``attribution`` records which component raised: the
                # innermost wrapper that sees an exception claims it.
                attribution: list[Any] = [None, "request pipeline"]

                def _attribute(exc: BaseException, origin: str) -> None:
                    if attribution[0] is not exc:
                        attribution[0] = exc
                        attribution[1] = origin

                response: Response
                try:
                    try:
                        global_chain: CallNext = _route_and_run
                        if self._global_middlewares:
                            # Make ``state`` now: a middleware may pass on a copy of the request,
                            # which has to share it with this one.
                            request.state
                            global_chain = _wrap_attributed(_route_and_run, "request pipeline", _attribute)
                        for mw_cls in reversed(self._global_middlewares):
                            try:
                                mw_instance = self._container._built(mw_cls, framework_values, None)
                                if mw_instance is MISS:
                                    mw_instance = await self._container.resolve(
                                        mw_cls,
                                        framework_values=framework_values,
                                        owning_module=None,
                                    )
                            except Exception as resolve_err:
                                _attribute(resolve_err, f"{_global_middleware_origin(mw_cls)} (resolution)")
                                raise
                            global_chain = _wrap_global_middleware(
                                mw_cls, mw_instance, global_chain, _attribute
                            )
                        response = await global_chain(request)
                    except Exception as err:  # noqa: BLE001 — the request-wide error boundary
                        captured_error = err
                        origin = attribution[1] if attribution[0] is err else "request pipeline"
                        response = await self._render_outer_error(
                            err,
                            request=request,
                            request_cache=request_cache,
                            framework_values=framework_values,
                            origin=origin,
                        )
                finally:
                    # Tear down request-scoped instances only now, so global
                    # middleware (after ``call_next``) and global exception
                    # handlers never see a finalized dependency or create one
                    # that is never closed.
                    if _ctx is not None:
                        _ctx._lease = None
                    if request_cache:
                        await self._finalize_request_scope(request_cache)
                if _ctx is not None and self._observability.stamps:
                    response = _observe.stamp_response(_ctx, response)
                self._log_request(request, response, t0, handler=handler_qualname)
                final_response = response
                return response
            finally:
                self._arena._release(alloc)
        finally:
            # Fire RequestComplete on every exit path (success, handled
            # HTTPError, internal error, routing miss). Skipped only
            # when ``final_response`` stayed None, which happens if
            # this coroutine was cancelled before producing anything —
            # in that case an observer would see a phantom event.
            if final_response is not None:
                if _ctx is not None:
                    _ctx._error = captured_error
                    if _ctx.route is None:  # answered before routing (a middleware short-circuit)
                        _ctx.route = self._observability.unmatched
                try:
                    if _sig.wants(RequestComplete):
                        await _sig.emit(
                            RequestComplete(
                                time.monotonic(),
                                request,
                                final_response,
                                final_response.status,
                                time.perf_counter() - t0,
                                captured_error,
                                request._disconnected,
                                _ctx,
                                _ctx.route if _ctx is not None else None,
                            )
                        )
                except Exception as _sig_exc:
                    # A signal listener error must never suppress the response
                    # that is already computed.  Log and continue so __call__
                    # can send the response normally.
                    self._logger.error(
                        f"RequestComplete signal error: {_sig_exc}",
                        context="Request",
                        error=type(_sig_exc).__name__,
                    )

    # -- ASGI entry point --------------------------------------------------

    async def __call__(
        self,
        scope: dict[str, Any],
        receive: Callable[[], Awaitable[dict[str, Any]]],
        send: Callable[[dict[str, Any]], Awaitable[None]],
    ) -> None:
        if scope["type"] == "lifespan":
            self._lifespan_seen = True
            await self._lifespan(scope, receive, send)
            return
        if (
            self._lifecycle_state is not AppLifecycleState.READY  # the per-request case, decided first
            and not self._started
            and self._lazy_startup
            and not self._lifespan_seen
        ):
            if scope["type"] in ("http", "websocket") and not self._shutdown_running:
                await self._start_lazily()
        # Check mounted sub-applications before lauren's own routing.  Only
        # HTTP and WebSocket scopes can match a path prefix; other ASGI types
        # (e.g. custom extensions) are left to fall through to the normal path.
        if scope["type"] in ("http", "websocket") and self._mounts:
            # Match mounts against the app-relative path, not an unstripped
            # ``root_path=``. The public root is inherited by the child.
            raw, mount_root = self._split_root(scope)
            # A mount serves its prefix and what follows it after a slash. Look up the path itself,
            # then the path up to each slash, from the longest prefix any mount has to the shortest.
            table, shortest, limit = self._mount_index
            end = len(raw)
            if end >= limit:
                end = raw.rfind("/", 0, limit)
            while end >= shortest:
                prefix = raw[:end]
                sub = table.get(prefix)
                if sub is not None:
                    own_prefix = mount_root.removeprefix(scope.get("root_path") or "")
                    stripped = raw[end:] or "/"
                    # A trusted proxy's view travels to the sub-app in its scope.
                    child_scope = dict(self._forwarded_scope(scope, self._proxy) if self._proxy else scope)
                    child_scope["path"] = stripped
                    child_scope["root_path"] = (child_scope.get("root_path") or "") + own_prefix + prefix
                    # The mounted app serves this request under a context that carries the
                    # mount prefix (a lauren sub-app derives its own from it).
                    _mount_token = _observe.enter_mount(self._observability, scope, prefix)
                    try:
                        await sub(child_scope, receive, send)
                    finally:
                        _observe.exit_mount(_mount_token)
                    return
                end = raw.rfind("/", 0, end)
        if self._send_timeout is not None:
            send = LimitedSend(send, self._send_timeout)
        if scope["type"] == "websocket":
            await self._websocket(scope, receive, send)
            return
        if scope["type"] != "http":
            return
        headers = Headers._from_asgi(scope.get("headers", []))
        client = scope.get("client") or (None, None)
        server = scope.get("server") or (None, None)
        effective_path, public_root = self._split_root(scope)
        client_info = ClientInfo(client[0] if client else None, client[1] if client else None)
        scheme: str = scope.get("scheme") or "http"
        authority: str | None = None
        if self._proxy is not None and not scope.get("_lauren_forwarding_resolved"):
            # Trusted proxies: one decision per request, before any middleware.
            forwarded = resolve_forwarded(self._proxy, client[0], headers)
            if forwarded is not None:
                if forwarded.client is not None:
                    client_info = ClientInfo(*forwarded.client)
                scheme = forwarded.scheme or scheme
                authority = _forwarded_authority(forwarded, headers)
                if forwarded.prefix:
                    public_root = forwarded.prefix + public_root
        # Reuse a pooled Request where possible: ``reset`` takes the
        # arguments of the constructor.
        pooled: Request | None = self._arena._take_request()
        fresh = (Request if pooled is None else pooled.reset)(
            method=scope["method"],
            path=effective_path,
            raw_query_string=scope.get("query_string", b"") or b"",
            headers=headers,
            client=client_info,
            server=ServerInfo(server[0] if server else None, server[1] if server else None),
            receive=receive,
            app_state=self._app_state,
            max_body_size=self._max_body_size,
            extensions=scope.get("extensions"),
            scheme=scheme,
            root_path=public_root,
            authority=authority,
            urls=self._urls,
        )
        request: Request = fresh if pooled is None else pooled  # type: ignore[assignment]
        request.__dict__["__lauren_content__"] = self._content
        if self._send_timeout is not None:
            send.on_stall = request._note_disconnect  # type: ignore[attr-defined]
        if self._match_raw_path:
            # ``RoutingConfig(match_raw_path=True)``: route on the raw path,
            # percent-decoding each segment (``Request.reset`` clears it).
            setattr(request, _RAW_PATH_ATTR, raw_routing_path(scope.get("raw_path"), effective_path))
        # RFC 9110 §9.3.2: a HEAD response never carries a body, whoever built it.
        head = scope["method"] == "HEAD"
        task = asyncio.current_task()
        if task is not None:
            self._in_flight.add(task)
        _response_sent = False
        # Every encoder without a pinned ``fallback=`` follows this app's
        # json_fallback policy while the request (and its body) is produced.
        _fallback_token = _ACTIVE_FALLBACK.set(self._json_fallback)
        # The request context: current for the whole lifecycle (handler, streamed body,
        # background tasks) and reset in the ``finally`` below.
        _obs = self._observability
        _ctx = _observe.open_http(_obs, scope["method"], effective_path, headers)
        _tm = _ctx.timings
        _cancelled = False
        response: Response | None = None
        if _obs.signals is not None and _obs.signals.wants(RequestFinished):
            # Somebody listens: learn what reached the server (bytes, whether it started).
            send = _ctx._counter = _observe.CountingSend(send)
        if _EARLY_HINTS in (scope.get("extensions") or ()):
            send = _track_hints(request, scope, send)
        try:
            response = await self.handle(request)
            _life = request._life
            if _life is not None and _life.abandoned:
                # The client left before a response started (``on_disconnect="cancel"``,
                # a truncated body): there is nobody to answer. Background tasks
                # follow a *sent* response, so they are discarded, not run.
                _cancel_background_tasks(request)
                return
            # No ``state``, no background tasks: do not make one to find out.
            _bg: _BackgroundTasks | None = (
                None if request._state is None else request._state.get(_BG_TASKS_ATTR)
            )
            pathsend = "http.response.pathsend" in (scope.get("extensions") or ())
            _file: OpenFile | None = None
            try:
                _t_send = time.perf_counter() if _tm is not None else 0.0
                if (
                    isinstance(response, FileResponse)
                    and not head
                    and not (pathsend and response.pathsend_path() is not None)
                ):
                    # Before anything is sent, so that a changed or unreadable file still
                    # gets headers of its own.
                    response = await self._open_file(request, response, _ctx)
                    if isinstance(response.stream_body, OpenFile):
                        _file = response.stream_body
                await _send_response(
                    response,
                    send,
                    head=head,
                    request=request,
                    pathsend=pathsend,
                    streams=self._streams_open,
                )
                if _tm is not None:
                    _tm["send"] = time.perf_counter() - _t_send
            except OSError:
                # ASGI >= 2.4 servers raise OSError from send() once the client is
                # gone: nobody to answer, and not an error of ours. The response was
                # not delivered, so its background tasks are discarded, not run.
                request._note_disconnect()
                _cancel_background_tasks(request)
                self._logger.verbose(
                    "the client disconnected before the response could be sent",
                    context="Request",
                    method=request.method,
                    path=request.path,
                )
                return
            finally:
                if _file is not None:
                    await _close_unread_stream(_file)
            _response_sent = True
            _life = request._life
            if _life is not None:
                # Stop the disconnect watcher now: the response is complete, and
                # a server answers receive() with http.disconnect from here on.
                await _life.aclose()
            # The request is over (the last byte, or the client left mid-stream); its
            # background tasks, which run next, are not part of it.
            await _observe.finish_http(_ctx, request, response)
            if _bg is not None and _bg._has_tasks():
                await _bg._run(signals=self._signals, logger=self._logger)
        except asyncio.CancelledError:
            _cancelled = True
            # Task was cancelled — by server shutdown, or by a server that
            # cancels the app when the connection drops. Servers advertising
            # ASGI spec 2.3 (uvicorn) never do that: the disconnect watcher and
            # ``on_disconnect=`` exist for them. No response can be sent —
            # re-raise so the ASGI server can close the connection cleanly.
            # Background tasks that never started will not run: settle their
            # handles.
            _cancel_background_tasks(request)
            raise
        except BaseException as exc:
            _cancel_background_tasks(request)
            _ctx._error = exc
            # An unexpected exception escaped handle() (e.g. a BaseException
            # from a misbehaving signal listener that was not caught by the
            # try/except inside handle(), or a failure while rendering an
            # error response). handle() has its own error boundary, so this
            # is a true last resort: log it with its traceback — never swallow
            # silently — then attempt a best-effort 500 response with
            # Connection: close so the client is not left hanging and the
            # keep-alive pool is not poisoned with a connection that received
            # no bytes.
            logger.error(
                "Unhandled error escaped LaurenApp.handle (%s %s)",
                scope.get("method"),
                scope.get("path"),
                exc_info=(type(exc), exc, exc.__traceback__),
            )
            try:
                self._logger.error(
                    f"Unhandled error escaped the request pipeline: {type(exc).__name__}: {exc}",
                    context="Request",
                    method=scope.get("method"),
                    path=scope.get("path"),
                    error=type(exc).__name__,
                    response_sent=_response_sent,
                )
            except Exception:
                pass  # a broken logger must not prevent the fallback response
            if not _response_sent:
                try:
                    _fallback = (
                        self._debug_error_response(exc, request=request, encoder=None)
                        if self._debug is not None
                        else None
                    ) or self._render_error(
                        LaurenError("internal server error"),
                        status=500,
                        code="internal_error",
                        request=request,
                    )
                    await _send_response(_fallback.with_header("connection", "close"), send, head=head)
                except Exception:
                    pass  # Cannot send — ASGI server will close the connection
        finally:
            _ACTIVE_FALLBACK.reset(_fallback_token)
            if task is not None:
                self._in_flight.discard(task)
            # Whatever ended the request (abandoned, send failed, cancelled, an error): it
            # finishes exactly once, then the context slot is reset.
            try:
                if not _ctx._finished:
                    await _observe.finish_http(_ctx, request, response, cancelled=_cancelled)
            finally:
                _observe.close_context(_ctx)
            # Return the Request instance to the pool for reuse. Done
            # *after* ``_send_response`` (and background tasks) so any
            # awaitable body finishes first — if the body is a streaming
            # iterable it may still reference the request's ``_receive``
            # callable.
            owner = request.__dict__.get("__lauren_upload_owner__")
            if owner is not None:
                await owner.close()
            _life = request._life
            if _life is None:
                self._arena.release_request(request)
            else:
                await _life.aclose()
                if not _life.no_pool:  # an abandoned sync thread may still read it
                    self._arena.release_request(request)

    async def _open_file(self, request: Request, response: FileResponse, ctx: Any) -> Response:
        """``response`` with its file open, or the error response when it cannot be read.

        The error is handled like one from a global middleware: logged, and offered to the
        global exception handlers. Headers that do not describe the file, such as those of a
        CORS middleware, are kept.
        """
        try:
            return await response._open()
        except Exception as exc:
            ctx._error = exc
            request_cache: dict[type, Any] = {}
            try:
                error = await self._render_outer_error(
                    exc,
                    request=request,
                    request_cache=request_cache,
                    framework_values={Request: request, type(request): request},
                    origin="reading the file of a response",
                )
            finally:
                if request_cache:
                    await self._finalize_request_scope(request_cache)
            if isinstance(error, FileResponse):  # an exception handler's error page
                try:
                    error = await error._open()
                except Exception as page_exc:
                    self._log_unhandled(page_exc, request, origin="reading the file of an error response")
                    error = self._internal_error_response(page_exc, request=request)
            headers = MutableHeaders._of(error.headers.raw())
            for name, value in response._other_headers().raw():
                if name not in error.headers:
                    headers.append(name, value)
            return error._clone(headers=headers)

    async def _start_lazily(self) -> None:
        """Run :meth:`startup` once for a driver that never sent lifespan events.

        Concurrent first requests share one startup task; a startup failure is
        re-raised to every request (the app is not retried — a half-run
        ``@post_construct`` sequence cannot be replayed safely).
        """
        task = self._lazy_start_task
        if task is None:
            message = (
                "app started lazily on its first request; the ASGI server did not send "
                "lifespan events (pass lazy_startup=False to LaurenFactory.create to disable)"
            )
            logger.warning(message)
            self._logger.warn(message, context="LaurenApp")
            task = self._lazy_start_task = asyncio.ensure_future(self.startup())
        await asyncio.shield(task)

    async def _websocket(
        self,
        scope: dict[str, Any],
        receive: Callable[[], Awaitable[dict[str, Any]]],
        send: Callable[[dict[str, Any]], Awaitable[None]],
    ) -> None:
        """Dispatch a WebSocket connection.

        When the app has no gateways compiled (pure HTTP apps), the
        connection is rejected with close code 1008 so the ASGI server
        gets a clean signal rather than a hang. Apps with gateways
        delegate to :func:`lauren._ws_runtime.handle_websocket` which
        walks the gateway's connect / dispatch / disconnect lifecycle.
        """
        if not self._ws_router or not self._ws_gateways:
            # Wait for the opening ``websocket.connect`` and reject it.
            try:
                await receive()
            except Exception:
                return
            await send({"type": "websocket.close", "code": 1008})
            return
        if self._ws_open.closing:
            await _refuse_upgrade(scope, receive, send)
            return
        from .._ws_runtime import WsConnectionInfo, handle_websocket

        # Routing and URL accessors must use the same trusted public host.
        # The marker on the lowered scope prevents double prefix/client updates.
        if self._proxy is not None and not scope.get("_lauren_forwarding_resolved"):
            scope = self._forwarded_scope(scope, self._proxy)

        # Apply the same root_path stripping as HTTP requests.
        effective_path, public_root = self._split_root(scope)
        if effective_path != scope.get("path", "/"):
            scope = {**scope, "path": effective_path}
        client = scope.get("client") or (None, None)
        scheme: str = scope.get("scheme") or "ws"
        authority: str | None = None
        if self._proxy is not None and not scope.get("_lauren_forwarding_resolved"):
            raw_headers = scope.get("headers", [])
            headers = Headers([(k.decode("latin-1"), v.decode("latin-1")) for k, v in raw_headers])
            forwarded = resolve_forwarded(self._proxy, client[0], headers, websocket=True)
            if forwarded is not None:
                if forwarded.client is not None:
                    client = forwarded.client
                scheme = forwarded.scheme or scheme
                authority = _forwarded_authority(forwarded, headers)
                if forwarded.prefix:
                    public_root = forwarded.prefix + public_root
        connection = WsConnectionInfo(
            client=(client[0], client[1]) if client[0] is not None else None,
            scheme=scheme,
            root_path=public_root,
            authority=authority,
            urls=self._urls,
        )
        task = asyncio.current_task()
        if task is not None:
            self._in_flight.add(task)
        _fallback_token = _ACTIVE_FALLBACK.set(self._json_fallback)
        # The connection's context (``kind="websocket"``) stays current until the socket is closed.
        _ws_ctx = _observe.open_websocket(self._observability, effective_path, scope.get("headers"))
        try:
            await handle_websocket(
                self,
                self._ws_gateways,
                self._ws_router,
                scope,
                receive,
                send,
                global_ws_guards=self._global_ws_guards or None,
                global_ws_interceptors=self._global_ws_interceptors or None,
                connection=connection,
            )
        except asyncio.CancelledError:
            raise  # server shutdown — let Uvicorn handle it
        except Exception:
            # An unexpected exception escaped handle_websocket (e.g. a broken
            # transport raising when we tried to send a close frame on an
            # already-rejected connection).  Log it but do NOT re-raise: Uvicorn
            # would otherwise log "ASGI callable returned without completing
            # response" for every other in-flight request on the same worker.
            import logging as _logging

            _logging.getLogger("lauren").exception(
                "Unhandled error in WebSocket handler (path=%s)", scope.get("path", "?")
            )
        finally:
            self._ws_open.discard(task)
            _observe.close_context(_ws_ctx)
            _ACTIVE_FALLBACK.reset(_fallback_token)
            if task is not None:
                self._in_flight.discard(task)

    async def _lifespan(
        self,
        scope: dict[str, Any],
        receive: Callable[[], Awaitable[dict[str, Any]]],
        send: Callable[[dict[str, Any]], Awaitable[None]],
    ) -> None:
        while True:
            msg = await receive()
            if msg["type"] == "lifespan.startup":
                try:
                    if not self._started:
                        await self.startup()
                    await send({"type": "lifespan.startup.complete"})
                except Exception as e:
                    self._logger.error(
                        f"Startup failed: {type(e).__name__}: {e}",
                        context="LaurenApp",
                        error=type(e).__name__,
                    )
                    await send({"type": "lifespan.startup.failed", "message": str(e)})
                    return
            elif msg["type"] == "lifespan.shutdown":
                try:
                    await self.shutdown()
                    await send({"type": "lifespan.shutdown.complete"})
                except Exception as e:  # pragma: no cover
                    self._logger.error(
                        f"Shutdown failed: {type(e).__name__}: {e}",
                        context="Shutdown",
                        error=type(e).__name__,
                    )
                    await send({"type": "lifespan.shutdown.failed", "message": str(e)})
                return


async def _refuse_upgrade(
    scope: dict[str, Any],
    receive: Callable[[], Awaitable[dict[str, Any]]],
    send: Callable[[dict[str, Any]], Awaitable[None]],
) -> None:
    """Refuse a WebSocket upgrade while the app stops: 503 where the server supports it, else a close."""
    if (await receive()).get("type") != "websocket.connect":
        return
    if "websocket.http.response" in (scope.get("extensions") or ()):
        start = {
            "type": "websocket.http.response.start",
            "status": 503,
            "headers": [(b"content-length", b"0")],
        }
        await send(start)
        await send({"type": "websocket.http.response.body", "body": b""})
    else:
        await send({"type": "websocket.close", "code": 1001})


def _forwarded_authority(forwarded: Forwarded, headers: Headers) -> str | None:
    """The ``host[:port]`` a trusted proxy forwarded (its port applied to the request's host)."""
    authority = forwarded.host
    if forwarded.port is not None:
        parsed = _parse_authority(
            (authority or headers.get("host") or headers.get(":authority") or "").strip()
        )
        if parsed is not None:
            authority = f"{parsed[0]}:{forwarded.port}"
    return authority


def _cancel_background_tasks(request: Request) -> None:
    """Settle the request's never-started background tasks as ``"cancelled"``."""
    try:
        background = request.state.get(_BG_TASKS_ATTR)
    except Exception:  # pragma: no cover - state unavailable
        return
    if background is not None:
        background._cancel_pending()


def _wrap_middleware(instance: Any, next_call: CallNext) -> CallNext:
    async def wrapped(request: Request) -> Response:
        response = await instance.dispatch(request, next_call)
        if not isinstance(response, Response):
            raise _not_a_response(instance, response)
        return response

    return wrapped


def _not_a_response(instance: Any, response: Any) -> TypeError:
    return TypeError(
        f"middleware {type(instance).__qualname__}.dispatch returned "
        f"{type(response).__name__}; it must return a Response"
    )


def _global_middleware_origin(cls: Any) -> str:
    name = getattr(cls, "__qualname__", None) or getattr(cls, "__name__", repr(cls))
    return f"global middleware {name}"


def _wrap_global_middleware(
    cls: Any,
    instance: Any,
    next_call: CallNext,
    attribute: Callable[[BaseException, str], None],
) -> CallNext:
    """:func:`_wrap_middleware` and :func:`_wrap_attributed` in one coroutine per request."""

    async def wrapped(request: Request) -> Response:
        try:
            response = await instance.dispatch(request, next_call)
            if not isinstance(response, Response):
                raise _not_a_response(instance, response)
            return response
        except Exception as exc:
            attribute(exc, _global_middleware_origin(cls))
            raise

    return wrapped


def _wrap_attributed(
    call: CallNext,
    origin: str,
    attribute: Callable[[BaseException, str], None],
) -> CallNext:
    """Report exceptions escaping ``call`` to the request's error attribution.

    Wrapped around the route boundary when global middleware exists (each of
    those reports its own, see :func:`_wrap_global_middleware`) so the
    request-wide error boundary can name the component that raised. Attribution is first-wins per exception object: the
    innermost wrapper an exception passes through claims it, so an outer
    middleware that merely lets the error propagate does not steal it.
    """

    async def wrapped(request: Request) -> Response:
        try:
            return await call(request)
        except Exception as exc:
            attribute(exc, origin)
            raise

    return wrapped


def _coerce_to_response(
    value: Any,
    *,
    encoder: JSONEncoder | None = None,
    pagination: ResolvedPagination | None = None,
    tuple_status: bool = True,
) -> Response:
    """Convert a handler return value into a :class:`Response`.

    ``encoder`` lets the dispatcher pipe its per-app encoder through
    every recursive call so JSON emission uses the configured
    backend; when omitted, :meth:`Response.json` falls back to the
    process-wide default. ``pagination`` is the app's pagination config,
    used for pages built without a paging parameter. Without ``tuple_status``
    (``response_tuples="data"``) rules 2 and 3 do not apply.

    Accepted shapes (in priority order):

    1. An existing :class:`Response` is passed through; a ``Page`` /
       ``CursorPage`` renders its envelope and ``Link`` headers.
    2. A ``(body, status)`` tuple, e.g. ``return user, 201``.
    3. A ``(body, status, headers)`` tuple.
    4. ``None`` → 204 No Content.
    5. ``bytes`` / ``bytearray`` → octet-stream response.
    6. ``str`` → plain-text response.
    7. Pydantic v2 model (has ``model_dump``) → JSON serialization via
       ``model_dump(mode="json")``.
    8. ``list`` / ``tuple`` of Pydantic models → JSON array of dumped models.
    9. A typed result (``Ok`` / ``Created`` / ``Accepted`` / ``NoContent``) →
       its status and headers, the value coerced by these rules.
    10. Dataclass instance → JSON via :func:`dataclasses.asdict`.
    11. Plain ``dict`` / ``list`` / ``int`` / ``float`` / ``bool`` → JSON.
    12. Anything else → JSON with a permissive default handler (subject to
        the app's ``json_fallback`` policy).
    """
    if type(value) is dict:
        # The most common return value; none of the rules above JSON apply to it.
        return Response.json(value, encoder=encoder)
    # Status-override tuple form: (body, status) or (body, status, headers).
    # A plain tuple only: a NamedTuple is a value, not a status pair.
    if type(value) is tuple and tuple_status and len(value) in (2, 3):
        body_val = value[0]
        status = value[1]
        headers = value[2] if len(value) == 3 else None
        if isinstance(status, int):
            status = _checked_status(status)
            resp = _coerce_to_response(body_val, encoder=encoder, pagination=pagination).with_status(status)
            if headers:
                resp = resp.with_headers(headers)
            return resp

    if isinstance(value, Response):
        # SSE frames are JSON: a negotiated response codec never reframes them.
        if (
            encoder is not None
            and isinstance(value, EventStream)
            and not hasattr(encoder, "lauren_media_type")
        ):
            value._reframe(encoder)
        return value
    # Private hook until F01's response-conversion protocol lands: pages
    # render their envelope plus ``Link`` / ``X-Total-Count`` headers.
    if isinstance(value, _PageResponse):
        return value._lauren_response(encoder, pagination)
    if value is None:
        return Response.no_content()
    if isinstance(value, (bytes, bytearray)):
        return Response.bytes(bytes(value))
    if isinstance(value, str):
        return Response.text(value)
    # Pydantic v2 model — use JSON-mode dump so datetimes/UUIDs/Enums are
    # serialized as strings automatically.
    if hasattr(value, "model_dump") and callable(getattr(value, "model_dump")):
        try:
            if writes_plain_json(encoder) and (body := model_json(value)) is not None:
                return Response(body, media_type="application/json")
            return Response.json(value.model_dump(mode="json"), encoder=encoder)
        except TypeError:
            pass  # fall through to generic JSON path
    # Sequence of Pydantic models (common: return list of DTOs).
    if isinstance(value, list) and value and all(hasattr(v, "model_dump") for v in value):
        if writes_plain_json(encoder) and (body := models_json(value)) is not None:
            return Response(body, media_type="application/json")
        return Response.json([v.model_dump(mode="json") for v in value], encoder=encoder)
    # Typed results are dataclasses: unwrap them before the dataclass branch.
    if isinstance(value, _RESULT_TYPES):
        coerce = (
            _coerce_to_response
            if tuple_status
            else functools.partial(_coerce_to_response, tuple_status=False)
        )
        return _coerce_result(value, encoder=encoder, coerce=coerce)
    # Dataclass instance?
    try:
        if hasattr(type(value), "__dataclass_fields__"):
            return Response.json(dataclass_dict(value), encoder=encoder)
    except Exception:  # pragma: no cover - defensive
        pass
    if isinstance(value, (dict, list, int, float, bool)):
        return Response.json(value, encoder=encoder)
    # Fallback — try generic JSON with the permissive default handler.
    return Response.json(value, encoder=encoder)


#: Default of ``_coerce_streaming_response(adapter=...)``: build the serializer now.
_BUILD_ADAPTER: Any = object()


async def _coerce_streaming_response(
    iterable: Any,
    *,
    item_type: Any,
    request: Request,
    encoder: JSONEncoder | None = None,
    adapter: Any = _BUILD_ADAPTER,
    plan: Any = None,
    on_violation: Callable[[ResponseContractViolation, Request], None] | None = None,
    streams: OpenStreams | None = None,
    on_shutdown: str | None = None,
) -> Response:
    """Serialize an async iterable of ``item_type`` as a typed stream.

    Wire format is negotiated from the request's ``Accept`` header (feature
    7 content negotiation). Every yielded item is validated and serialized
    through a cached :class:`pydantic.TypeAdapter` so discriminated-union
    items (feature 6) flow through the same code path as plain Pydantic
    models and primitives.

    Frame rules:

    * ``sse`` — emit ``data: <json>\n\n`` (optionally ``event: <kind>\n``
      when the item carries a string ``kind`` attribute, which matches the
      discriminator-union convention).
    * ``ndjson`` / ``jsonlines`` — emit ``<json>\n`` per item.

    To give clients a fighting chance of receiving a proper 4xx for
    early-stream validation failures, the first item is **primed** inside
    this function (i.e. before response headers are sent). If producing
    the first item raises an :class:`HTTPError` (such as
    :class:`ExtractorError` from a malformed inbound Stream[T] payload),
    the error escapes up to ``handle()`` which maps it to the correct
    status code. Errors raised after the first item are logged and the
    stream is truncated — by that point the response start line has
    already shipped and the HTTP status is immutable.

    With a response contract (``plan`` under ``response_validation="filter"``
    / ``"strict"``) every item is projected onto ``item_type`` first. A first
    item that does not fit fails the request with a 500; a later one is
    reported to ``on_violation``, ends the stream with an error frame
    (``response_validation_error``).
    """
    if not hasattr(iterable, "__aiter__") and not inspect.isasyncgen(iterable):
        raise TypeError(
            f"StreamingResponse handler must return an async iterable, got {type(iterable).__name__}"
        )
    accept = request.headers.get("accept") or ""
    fmt = negotiate_stream_format(accept, default="jsonlines")
    media_type = FORMAT_TO_MEDIA_TYPE[fmt]
    if adapter is _BUILD_ADAPTER:
        # Direct callers (tests) without a startup-built serializer.
        adapter = _build_adapter(item_type)
    # Capture the encoder once so every framed item hits the same
    # reference — matters for the ``msgspec`` backend which bakes
    # its options into a reusable Encoder instance.
    json_encoder = encoder if encoder is not None else get_active_encoder()
    projector = plan.stream_projector if plan is not None else None
    position = [0]

    def _dump(item: Any) -> bytes:
        if projector is not None:
            index = position[0]
            position[0] = index + 1
            return json_encoder.encode_compact(plan.project_item(item, index))
        if adapter is not None:
            # Pydantic type: convert to a JSON-safe dict first, then encode.
            # This preserves discriminated-union serialisation and custom
            # Pydantic field serialisers while still routing the final bytes
            # through the application's configured encoder.
            payload = adapter.dump_python(item, mode="json")
            return json_encoder.encode_compact(payload)
        # Non-Pydantic type (msgspec.Struct, dataclass, plain dict, …):
        # pass directly to the encoder so native backends (msgspec, orjson)
        # can serialise their own types without a Pydantic intermediary.
        return json_encoder.encode_compact(item)

    def _frame(item: Any) -> list[bytes]:
        body = _dump(item)
        if fmt == "sse":
            event = data_lines(body) + b"\n\n"
            kind = getattr(item, "kind", None)
            if isinstance(kind, str) and kind:
                event = f"{event_line(kind)}\n".encode("utf-8") + event
            return [event]  # whole events only: the app may end the stream between two chunks
        if b"\xe2\x80" in body or b"\xc2\x85" in body:  # few items: spare the others a call
            body = json_line(body)
        return [body + b"\n"]

    iterator = iterable.__aiter__()

    # --- Priming step: pull the first item eagerly so any validation
    # error surfaces *before* response headers are committed. If the
    # stream is empty we still return a 200 with an empty body.
    if streams is not None and streams.ends(
        on_shutdown, event_stream=fmt == "sse", endless=getattr(iterable, "_endless", False)
    ):
        first = await streams.first(iterator)  # the app may shut down before there is an item
    else:
        try:
            with finishing(on_shutdown):
                first = await iterator.__anext__()
        except StopAsyncIteration:
            first = NO_ITEM
    has_first = first is not NO_ITEM
    first_frames = _frame(first) if has_first else []

    async def _produce() -> AsyncGenerator[bytes, None]:
        if has_first:
            for frame in first_frames:
                yield frame
        try:
            async for item in iterator:
                for frame in _frame(item):
                    yield frame
        except HTTPError as exc:  # pragma: no cover - post-header failure
            # Headers have already been sent — we can't change the status.
            # Emit a trailing error frame that clients can surface, then
            # terminate the stream. Using the canonical error envelope
            # means clients already parsing structured JSON can spot it.
            payload = json_encoder.encode_compact(exc.to_payload())
            if fmt == "sse":
                yield b"event: error\n"
                yield data_lines(payload) + b"\n\n"
            else:
                yield json_line(payload) + b"\n"
        except ResponseContractViolation as violation:
            # Same shape as a post-header HTTPError: log, one error frame, end.
            if on_violation is not None:
                on_violation(violation, request)
            envelope = LaurenError("response validation failed").to_payload()
            envelope["error"]["code"] = "response_validation_error"
            payload = json_encoder.encode_compact(envelope)
            if fmt == "sse":
                yield b"event: error\n"
                yield data_lines(payload) + b"\n\n"
            else:
                yield json_line(payload) + b"\n"
        finally:
            await _close_iterator(iterator)

    headers = Headers([("cache-control", "no-cache")]) if fmt == "sse" else None
    status = plan.default_status if plan is not None else 200
    body = _TypedBody(_produce(), iterator)
    response = Response.stream(body, status=status, media_type=media_type, headers=headers)
    response._endless = getattr(iterable, "_endless", False)
    return response


async def _close_iterator(iterator: Any) -> None:
    aclose = getattr(iterator, "aclose", None)
    if aclose is not None:
        await aclose()


class _TypedBody:
    """The frames of a ``StreamingResponse[T]``.

    Its first item was taken before the response started. The producer is therefore closed even
    when the frames were never asked for (a ``HEAD`` request, a shutdown).
    """

    __slots__ = ("_frames", "_items")

    def __init__(self, frames: AsyncGenerator[bytes, None], items: Any) -> None:
        self._frames = frames
        self._items = items

    def __aiter__(self) -> AsyncGenerator[bytes, None]:
        return self._frames

    async def aclose(self) -> None:
        await self._frames.aclose()
        await _close_iterator(self._items)


#: Registry mapping HTTP status codes to RFC 7807 type URIs.
#: Following the convention used by HTTP Problem Details, the type
#: is a URI that identifies the problem. When the caller hasn't
#: declared a custom type, we emit the IANA HTTP-status URN which is
#: parseable and stable. Applications with richer problem catalogues
#: can override via ``HTTPError.problem_type`` on subclasses.
_STATUS_TYPE_URIS: dict[int, str] = {}


def _problem_type_for(status: int) -> str:
    """Return a stable URI for ``status`` suitable for the RFC 7807 ``type`` field.

    The URN format used here is ``urn:ietf:rfc:7231:<status>`` which
    is deterministic and does not require a live HTTP dereferenceable
    URL. Real-world apps typically override this via a custom error
    subclass carrying a more descriptive type URI.
    """
    cached = _STATUS_TYPE_URIS.get(status)
    if cached is not None:
        return cached
    uri = f"urn:ietf:rfc:7231:{status}"
    _STATUS_TYPE_URIS[status] = uri
    return uri


def _http_status_title(status: int) -> str:
    """Human-readable title for ``status`` — the IANA reason phrase.

    Falls back to ``"HTTP Error"`` for non-standard codes so the
    RFC 7807 ``title`` field is always present.
    """
    try:
        from http import HTTPStatus

        return HTTPStatus(status).phrase
    except (ValueError, ImportError):
        return "HTTP Error"


#: ``error_format`` values :func:`_error_response` understands.
_ERROR_FORMATS: tuple[str, ...] = ("default", "rfc7807", "rfc9457")


def _error_response(
    err: LaurenError,
    *,
    status: int | None = None,
    code: str | None = None,
    error_format: str = "default",
    encoder: JSONEncoder | None = None,
    instance: str | None = None,
    problem_type_base: str | None = None,
    debug: dict[str, Any] | None = None,
) -> Response:
    """Build an error :class:`Response` from a :class:`LaurenError`.

    ``error_format`` selects the wire shape:

    * ``"default"`` — the classic lauren envelope
      ``{"error": {"code", "message", "detail"}}`` with
      ``application/json`` content type. Preserves backwards
      compatibility for every existing lauren client.

    * ``"rfc9457"`` — RFC 9457 Problem Details
      ``{"type", "title", "status", "detail", "instance", "code", "context",
      "errors"}`` with ``application/problem+json`` (see
      :func:`lauren._asgi._problem.problem_payload`). ``instance`` is the
      request path; ``problem_type_base`` prefixes ``code`` to build ``type``.

    * ``"rfc7807"`` — the legacy RFC 7807 envelope, byte-for-byte as in
      earlier releases: a ``urn:ietf:rfc:7231:<status>`` default ``type``
      and the ``detail`` dict in an object-valued ``errors`` member.

    The ``"code"`` field is lauren-specific; it rides alongside the
    problem-details members as an extension (RFC 9457 §3.2). The error's own
    ``headers`` are added to the response in every format, and ``debug``
    (development error pages) becomes a top-level ``debug`` member.
    """
    final_status = status or getattr(err, "status_code", None) or 500
    final_code: str = code or getattr(err, "code", None) or "lauren_error"
    extra_headers: tuple[tuple[str, str], ...] = getattr(err, "headers", ()) or ()
    payload: dict[str, Any]

    if error_format in ("rfc9457", "rfc7807"):
        title = getattr(err, "problem_title", None) or _http_status_title(final_status)
        if error_format == "rfc9457":
            payload = _problem_payload(
                err,
                status=final_status,
                code=final_code,
                title=title,
                instance=instance,
                type_base=problem_type_base,
            )
        else:
            # Allow subclasses to override the ``type`` URI by declaring a
            # class-level ``problem_type`` attribute. Defaults to the
            # status-derived URN so the field is always stable.
            problem_type = (
                getattr(err, "problem_type", None)
                or (f"{problem_type_base}{final_code}" if problem_type_base else None)
                or _problem_type_for(final_status)
            )
            payload = {
                "type": problem_type,
                "title": title,
                "status": final_status,
                "detail": err.message or title,
                "code": final_code,
            }
            # The structured ``detail`` dict rides as an object-valued
            # ``errors`` extension (kept for compatibility; ``rfc9457``
            # renames it to ``context``).
            if err.detail:
                payload["errors"] = err.detail
        if debug is not None:
            payload["debug"] = debug
        return Response.json(
            payload,
            status=final_status,
            headers=Headers([("content-type", "application/problem+json"), *extra_headers]),
            encoder=encoder,
        )

    # Default envelope — unchanged.
    payload = err.to_payload()
    if code:
        payload["error"]["code"] = code
    if debug is not None:
        payload["debug"] = debug
    return Response.json(
        payload,
        status=final_status,
        headers=Headers(list(extra_headers)) if extra_headers else None,
        encoder=encoder,
    )


async def _send_response(
    response: Response,
    send: Callable[[dict[str, Any]], Awaitable[None]],
    *,
    head: bool = False,
    request: Request | None = None,
    pathsend: bool = False,
    streams: OpenStreams | None = None,
) -> None:
    """Send ``response``; with ``head=True`` (a HEAD request) send its headers only.

    A buffered HEAD response keeps the ``content-length`` its body would have
    had; a streaming one is never iterated — its iterator's ``aclose()`` runs
    when it has one — and keeps only a ``content-length`` it already set.
    A 204 or 304 response has no content (RFC 9110 §15.3.5, §15.4.5): it is sent like
    a HEAD response, without a ``transfer-encoding`` (some servers end a chunked body even if
    there is none) and without a ``content-length``. §8.6 forbids it for a 204; for a
    304 it may be that of the 200, but uvicorn with httptools then waits for the body.
    A 1xx is not a final response: it raises ``ValueError`` before anything is sent.

    With ``request`` a streaming body is cancelled as soon as the client
    disconnects (:func:`~lauren._asgi._lifetime.send_stream`), whatever the
    route's ``on_disconnect`` policy: nobody consumes the rest of the stream.
    With ``pathsend=True`` (the server advertises the ASGI
    ``http.response.pathsend`` extension) an untouched full-file
    :class:`~lauren.http_caching.FileResponse` is handed to the server by path
    instead of being streamed through Python. An event stream is entered in ``streams`` while
    it is sent, for the app to end it at shutdown.
    """
    raw_headers: list[tuple[bytes, bytes]]
    stream = response.stream_body
    status = response.status
    if status < 200:
        if stream is not None:
            await _close_unread_stream(stream)
        raise ValueError(
            f"{status} is not a final status, so a handler or middleware cannot respond with it. "
            "For 103 Early Hints use request.send_early_hints()."
        )
    no_content = status in (204, 304)
    head = head or no_content
    if stream is None:
        raw_headers = [
            (k.encode("latin-1"), v.encode("latin-1"))
            for k, v in response.headers.raw()
            if k != "content-length" and not (no_content and k == "transfer-encoding")
        ]
        body = response.body
        if not no_content:
            raw_headers.append((b"content-length", b"%d" % len(body)))
        await send({"type": "http.response.start", "status": status, "headers": raw_headers})
        await send({"type": "http.response.body", "body": b"" if head else body, "more_body": False})
    else:
        raw_headers = [
            (k.encode("latin-1"), v.encode("latin-1"))
            for k, v in response.headers.raw()
            if not (no_content and k in ("content-length", "transfer-encoding"))
        ]
        try:
            await send(
                {
                    "type": "http.response.start",
                    "status": status,
                    "headers": raw_headers,
                }
            )
        except BaseException:  # its producer may have begun already (``StreamingResponse[T]``)
            await _close_unread_stream(stream)
            raise
        if head:
            await _close_unread_stream(stream)
            await send({"type": "http.response.body", "body": b"", "more_body": False})
            return
        if pathsend and isinstance(response, FileResponse):
            file_path = response.pathsend_path()
            if file_path is not None:
                await _close_unread_stream(stream)
                await send({"type": "http.response.pathsend", "path": file_path})
                return
        # Once the response headers are sent we cannot send a fallback error
        # response if streaming fails.  The body loop therefore ends silently:
        # - asyncio.CancelledError  → re-raised (server shutdown)
        # - the client disconnecting → the watcher cancels the loop (ASGI spec 2.3
        #   servers never cancel the app and silently drop what ``send`` gets)
        # - Any other send() failure → absorbed; the ASGI server closes the
        #   connection when this coroutine returns without a more_body=False
        #   chunk, which is the correct signal for an interrupted stream.
        if request is not None:
            endable = streams if streams is not None and streams.ends_response(response) else None
            try:
                with finishing(response._on_shutdown):
                    await _send_stream(request, stream, send, endable)
            except asyncio.CancelledError:
                if streams is not None and endable is None:
                    streams.hint(f"{request.method} {request.get_route_template() or request.path}", response)
                raise
            return
        try:
            async for chunk in stream:
                if isinstance(chunk, str):
                    chunk = chunk.encode("utf-8")
                await send({"type": "http.response.body", "body": chunk, "more_body": True})
                await asyncio.sleep(0)  # see ``send_stream``
            await send({"type": "http.response.body", "body": b"", "more_body": False})
        except asyncio.CancelledError:
            raise
        except Exception:
            pass  # client disconnected mid-stream; connection will be closed


# ---------------------------------------------------------------------------
# LaurenFactory — 7-phase startup pipeline
# ---------------------------------------------------------------------------


class LaurenFactory:
    """Produces :class:`LaurenApp` instances via the 7-phase pipeline."""

    @staticmethod
    def create(
        root_module: type,
        *,
        strict_lifecycle: bool = True,
        global_middlewares: Iterable[type] | None = None,
        global_guards: Iterable[type] | None = None,
        global_interceptors: Iterable[type] | None = None,
        global_exception_handlers: Iterable[Any] | None = None,
        global_providers: Iterable[Any] | None = None,
        global_ws_guards: Iterable[type] | None = None,
        global_ws_interceptors: Iterable[type] | None = None,
        max_body_size: int = 1_048_576,
        app_state: AppState | None = None,
        logger: Logger | None = None,
        openapi_info: Any = _OPENAPI_UNSET,
        openapi_servers: Any = _OPENAPI_UNSET,
        openapi_security_schemes: Any = _OPENAPI_UNSET,
        openapi_url: Any = _OPENAPI_UNSET,
        docs_url: Any = _OPENAPI_UNSET,
        redoc_url: Any = _OPENAPI_UNSET,
        openapi: OpenAPIConfig | None = None,
        asyncapi: AsyncAPIConfig | None = None,
        asyncapi_url: str | None = None,
        asyncapi_docs_url: str | None = None,
        arena: RequestArena | None = None,
        arena_capacity: int | None = None,
        json_encoder: JSONEncoder | None = None,
        signals: SignalBus | None = None,
        error_format: str = "default",
        root_path: str = "",
        mounts: dict[str, Any] | None = None,
        sessions: SessionConfig | None = None,
        content: ContentConfig | None = None,
        problem_type_base: str | None = None,
        debug: bool | DebugConfig = False,
        lazy_startup: bool = True,
        hosted_services: bool = True,
        scheduler: bool = True,
        validation: ValidationPolicy | None = None,
        strict_request_scope: bool = False,
        response_validation: str = "off",
        json_fallback: str = "warn",
        response_tuples: str = "status",
        pagination: PaginationConfig | None = None,
        routing: RoutingConfig | None = None,
        proxy: ProxyConfig | None = None,
        public_base_url: str | None = None,
        url_signing: UrlSigningConfig | None = None,
        on_disconnect: str = "continue",
        default_timeout: float | None = None,
        send_timeout: float | None = 60.0,
        trust_deadline_header: bool = False,
        default_cache_control: Mapping[str, Any] | str | None = None,
        auto_etag: bool = False,
        ws_limits: WsLimits | None = None,
        ws_shutdown: WsShutdown | None = None,
        stream_shutdown: StreamShutdown | None = None,
        observability: ObservabilityConfig | None = None,
        global_prefix: str | None = None,
        global_prefix_exclude: Iterable[Any] | None = None,
        versioning: Versioning | None = None,
        options: AppOptions | None = None,
        plugins: Sequence[LaurenPlugin] = (),
    ) -> LaurenApp:
        """Build a :class:`LaurenApp` from a root ``@module`` class.

        The seven-phase pipeline is logged through ``logger`` (defaults to a
        no-op :class:`~lauren.logging.NullLogger` when not provided, so
        existing test suites remain silent). Pass
        ``logger=lauren.logging.default_logger()`` for a production-ready
        configuration that auto-detects TTY vs JSON output.

        Passing any of ``openapi_url``, ``docs_url``, or ``redoc_url``
        exposes the corresponding documentation endpoint. The common
        pattern is ``openapi_url='/openapi.json'``, ``docs_url='/docs'``,
        ``redoc_url='/redoc'`` — matching FastAPI conventions.

        ``global_guards`` and ``global_exception_handlers`` mirror NestJS's
        app-level guards and exception handlers: every request runs through
        them after the route is resolved (guards) or whenever the handler
        raises (handlers). Per-route ``@use_guards`` and
        ``@use_exception_handlers`` declarations compose with these globals —
        route handlers are tried first, then globals.

        ``content`` sets the request-body content policy
        (:class:`~lauren.types.ContentConfig`). Left unset, apps with
        ``sessions=`` log mismatched JSON ``Content-Type`` values ("warn")
        and other apps do not check them. It also registers body codecs
        (``codecs=[MsgpackCodec()]``), the response media types of routes
        without ``produces=`` (``default_produces``), the 406 policy
        (``strict_accept``) and the status of malformed bodies
        (``malformed_body_status``). A media type named by a route's
        ``consumes=`` / ``produces=`` that no codec serves fails here
        (``reason="codec_not_registered"``).

        ``default_cache_control`` (a mapping of directives such as
        ``{"max_age": 0, "private": True}``, or a header string) is the
        ``Cache-Control`` of every ``GET`` / ``HEAD`` 2xx response whose route
        and controller declare no ``@cache_control`` and whose handler set
        none; ``auto_etag=True`` gives every such response without an
        ``ETag`` a weak body-hash tag (see :mod:`lauren.http_caching`).

        ``max_body_size`` is the app-wide body limit, also the ceiling for
        global middleware that reads the body before routing;
        ``@post(..., max_body_size=...)`` and ``@controller(..., max_body_size=...)``
        set a route's own limit (larger or smaller), applied right after routing.

        ``error_format`` picks the error wire shape: ``"default"`` (the
        ``{"error": {...}}`` envelope), ``"rfc9457"`` (RFC 9457 Problem
        Details) or ``"rfc7807"`` (the legacy problem-details shape).
        ``problem_type_base`` (e.g. ``"https://errors.example.com/"``) builds
        the problem-details ``type`` as ``base + code`` for errors without
        their own ``problem_type``.

        ``debug=True`` (or a :class:`~lauren.types.DebugConfig`) enables
        development error pages for unhandled exceptions, served to loopback
        clients only by default. It is never enabled implicitly; ``create()``
        logs a warning whenever it is on, and refuses it (``StartupError``,
        ``reason="debug_in_production"``) when the configuration module's
        active profile is a production profile.

        ``lazy_startup`` (default ``True``) makes the app run :meth:`LaurenApp.startup`
        on its first HTTP or WebSocket request when the ASGI server never
        sent lifespan events (``httpx.ASGITransport``), logging a warning.
        Pass ``False`` to keep such an app cold until ``startup()`` is awaited.

        ``hosted_services=False`` discovers and validates ``@hosted_service``
        classes but does not start them; ``scheduler=False`` does the same for
        scheduled jobs (``SchedulerRegistry.trigger`` still works). Tests and
        one-off commands use them to build the full app without background work.

        ``validation`` (a :class:`~lauren.validation.ValidationPolicy`) sets how
        request values are validated: the stdlib-model mode (``"warn"`` by
        default in 1.x), JSON strictness, unknown keys, input echo and the
        issue cap. Every extractor, WebSocket payload and stream item type is
        compiled once here by the app's type compiler (``app.type_compiler``).

        ``strict_request_scope=True`` makes resolving a ``Scope.REQUEST``
        provider outside any request, WebSocket connection or ``app.scope()``
        raise :class:`~lauren.exceptions.DIScopeViolationError`
        (``reason="no_active_scope"``). The default keeps the 1.x fallback — a
        new, never torn down instance per resolution — and logs a warning once
        per provider.

        ``response_validation`` is the default response contract of every route
        (``@get(..., response_validation=...)`` overrides it): ``"off"`` (the
        default) serializes the returned value as it is, ``"filter"`` projects
        it onto the declared return type so undeclared fields never leave, and
        ``"strict"`` also validates every value. ``json_fallback`` decides what
        an encoder does with an object it has no rule for: ``"dict"`` sends its
        public attributes, ``"warn"`` (the default) does too and logs once per
        type, ``"error"`` fails the response with a 500.

        ``response_tuples`` says what a returned ``(body, status)`` or
        ``(body, status, headers)`` tuple means. ``"status"`` (the default)
        sends ``body`` with that status and those headers. With ``"data"``
        every returned tuple is a JSON array, and only a ``Response``, a typed
        result such as ``Created(...)`` and ``status_code=`` set a status or
        headers. A return annotation such as ``-> tuple[User, int]`` then
        raises :class:`~lauren.exceptions.DecoratorUsageError`. Another
        tuple that looks like a status is logged once for each route. This is
        for this app; mounted apps have their own setting.

        ``pagination`` (a :class:`~lauren.pagination.PaginationConfig`) sets the
        app-wide paging defaults, maxima, parameter names, page envelope and
        cursor secret; ``Annotated[OffsetPagination, PaginationConfig(...)]``
        overrides per parameter. A route using ``CursorPagination`` without a
        cursor secret fails here (``reason="pagination_secret_missing"``).

        ``routing`` (a :class:`~lauren.routing.RoutingConfig`) sets the router's
        HTTP semantics: implicit ``HEAD`` (on by default) and ``OPTIONS``, the
        trailing-slash policy, slash merging, raw-path matching and custom
        path converters. Routing misses (404 / 405) reach the global
        exception handlers before the built-in envelope is rendered.
        ``proxy`` (a :class:`~lauren.urls.ProxyConfig`) names the trusted
        reverse proxies whose ``Forwarded`` / ``X-Forwarded-*`` headers set
        ``request.client`` / ``scheme`` and, with ``trust_host`` / ``trust_port`` /
        ``trust_prefix``, the host, port and ``root_path``; headers from any other peer
        are ignored. ``public_base_url`` (``"https://api.example.com"``)
        is the app's public URL, used by the injectable
        :class:`~lauren.urls.UrlBuilder` for absolute links outside a request
        and as the origin of pagination ``Link`` URLs. ``url_signing`` (a
        :class:`~lauren.urls.UrlSigningConfig`) enables signed URLs; the
        :class:`~lauren.urls.ValidSignature` guard without it fails here
        (``reason="url_signing_disabled"``). Every HTTP route and WebSocket
        gateway is named here; two routes with one explicit ``name=`` raise
        :class:`~lauren.exceptions.RouterConflictError`
        (``reason="duplicate_route_name"``).

        ``on_disconnect`` (``"continue"``, the default, or ``"cancel"``) is the
        app-wide policy for a request whose client disconnects before the
        response starts: ``"cancel"`` cancels the route's guards, interceptors
        and handler and sends nothing (status 499 in telemetry); a controller's
        or route's own ``on_disconnect=`` wins. Streaming responses are always
        cancelled when the client leaves. ``default_timeout`` (seconds) is the
        time budget of every route without its own ``timeout=`` (``None``: no
        budget); an exhausted budget answers 504 ``request_timeout``.
        ``send_timeout`` (seconds) ends the connection of a client that takes nothing of a
        response, a stream or a WebSocket message for that long; slow clients are not affected
        (``None``: no limit).
        ``trust_deadline_header=True`` lets a caller shorten a route's budget
        with ``X-Request-Deadline-Ms`` — only enable it on an internal service.

        ``observability`` (an :class:`~lauren.ObservabilityConfig`) configures request
        ids (the inbound header and whether to trust it, ``echo_request_id``, a
        custom factory), the label of an unmatched route, per-phase timings and the
        ``Server-Timing`` header. Every request runs under a
        :class:`~lauren.RequestContext` regardless (``current_context()``); the
        defaults add no header and record no timing.

        ``global_prefix`` (``"/api"``) prefixes every HTTP route and WebSocket
        gateway compiled from the module graph, outside the routing-tree path,
        module prefix, controller prefix and route path. The documentation
        routes (``docs_url`` and friends), ``mounts=`` and ``HealthModule``
        probes keep their own absolute URLs. ``global_prefix_exclude`` lists
        what to keep unprefixed besides: module classes (every route of the
        module's own controllers), controller classes, or exact pre-prefix path
        templates; an entry that names nothing fails startup
        (``reason="unknown_prefix_exclusion"``).

        ``versioning`` (``Versioning.uri(default="1")``, ``.header(...)``, ``.query(...)``,
        ``.media_type(...)``, ``.vendor_media_type(...)``, ``.custom(...)`` or ``.any_of(...)``;
        see :mod:`lauren.versioning`) enables ``@version(...)``: several versions of a route,
        selected before guards run. ``openapi_url="/openapi/{version}.json"`` then serves one
        document per version. ``None`` (the default) changes nothing.

        ``options`` (an :class:`~lauren.AppOptions`) carries every option above
        as one value, shared with ``Lauren(options=...)``; passing an option both
        ways raises :class:`~lauren.exceptions.DecoratorUsageError`. ``plugins``
        installs :class:`~lauren.LaurenPlugin` instances: each contributes global
        middlewares, guards, providers, modules, mounts and lifecycle callbacks
        through an :class:`~lauren.AppBuilder` before the module graph is built
        (global middleware order: plugin ``"outermost"``, the session engine,
        plugin ``"outer"``, ``global_middlewares``, plugin ``"inner"``).
        """
        # The keyword arguments exactly as passed. This must stay the first
        # statement: ``locals()`` then holds nothing but the parameters, so a new
        # option never needs listing a second time.
        _flat = dict(locals())
        for _own in ("root_module", "options", "plugins"):
            del _flat[_own]
        if options is not None:
            from .._plugins import fold_options

            # ``options=`` is the same options as flat keyword arguments: re-enter with them.
            return LaurenFactory.create(
                root_module, **fold_options(options, _flat).as_kwargs(), plugins=plugins
            )
        plugin_run: PluginRun | None = None
        if plugins:
            from .._plugins import AppOptions, run_plugins

            plugin_run = run_plugins(plugins, root_module, AppOptions(**_flat))
            root_module = plugin_run.root_module
            global_middlewares = plugin_run.middlewares(global_middlewares)
            global_guards = plugin_run.extend("guards", global_guards)
            global_interceptors = plugin_run.extend("interceptors", global_interceptors)
            global_exception_handlers = plugin_run.extend("exception_handlers", global_exception_handlers)
            global_providers = plugin_run.extend("providers", global_providers)
            global_ws_guards = plugin_run.extend("ws_guards", global_ws_guards)
            global_ws_interceptors = plugin_run.extend("ws_interceptors", global_ws_interceptors)
            json_encoder = plugin_run.json_encoder or json_encoder
            error_format = plugin_run.error_format or error_format
        _log: Logger = logger or NullLogger()
        app_lifetime: AppLifetime = check_app_lifetime(
            on_disconnect, default_timeout, trust_deadline_header, send_timeout
        )
        observability_config = check_observability_config(observability)
        if ws_shutdown is not None and not isinstance(ws_shutdown, WsShutdown):
            raise StartupError(
                f"ws_shutdown= must be a WsShutdown, got {type(ws_shutdown).__name__}",
                detail={"reason": "ws_shutdown", "got": type(ws_shutdown).__name__},
            )
        if stream_shutdown is not None and not isinstance(stream_shutdown, StreamShutdown):
            raise StartupError(
                f"stream_shutdown= must be a StreamShutdown, got {type(stream_shutdown).__name__}",
                detail={"reason": "stream_shutdown", "got": type(stream_shutdown).__name__},
            )
        if routing is not None and not isinstance(routing, RoutingConfig):
            raise StartupError(
                f"routing must be a RoutingConfig, got {type(routing).__name__}",
                detail={"reason": "invalid_routing_config", "got": repr(routing)},
            )
        routing_config = routing if routing is not None else RoutingConfig()
        if response_validation not in RESPONSE_VALIDATION_MODES:
            raise StartupError(
                f"response_validation must be one of {', '.join(map(repr, RESPONSE_VALIDATION_MODES))}, "
                f"got {response_validation!r}",
                detail={"reason": "invalid_response_validation", "got": repr(response_validation)},
            )
        if json_fallback not in JSON_FALLBACK_POLICIES:
            raise StartupError(
                f"json_fallback must be one of {', '.join(map(repr, JSON_FALLBACK_POLICIES))}, "
                f"got {json_fallback!r}",
                detail={"reason": "invalid_json_fallback", "got": repr(json_fallback)},
            )
        if response_tuples not in RESPONSE_TUPLE_MODES:
            raise StartupError(
                f"response_tuples must be one of {', '.join(map(repr, RESPONSE_TUPLE_MODES))}, "
                f"got {response_tuples!r}",
                detail={"reason": "invalid_response_tuples", "got": repr(response_tuples)},
            )
        tuple_status = response_tuples == "status"
        from .._schema._received import Types, watch

        tuple_types = Types()
        if problem_type_base is not None and (
            not isinstance(problem_type_base, str) or not problem_type_base
        ):
            raise StartupError(
                f"problem_type_base must be a non-empty string, got {problem_type_base!r}",
                detail={"reason": "invalid_problem_type_base", "got": repr(problem_type_base)},
            )
        effective_global_prefix = check_global_prefix(global_prefix)
        debug_config: DebugConfig | None = None
        if debug is not False and debug is not None:
            from ._debug import resolve_config as _resolve_debug_config

            debug_config = _resolve_debug_config(debug)
        # ``ContentConfig``: content-type policy, codecs, default produces, 406.
        content_runtime: ContentRuntime = resolve_content(content, sessions=sessions is not None)
        declared_strict = content_runtime.declared_strict
        effective_strict_content_type: bool | str = content_runtime.strict
        policy = validation if validation is not None else ValidationPolicy()
        if not isinstance(policy, ValidationPolicy):
            raise StartupError(
                f"validation= expects a ValidationPolicy, got {type(validation).__name__}",
                detail={"reason": "invalid_validation_policy", "got": type(validation).__name__},
            )
        url_setup = _prepare_urls(
            proxy=proxy,
            public_base_url=public_base_url,
            url_signing=url_signing,
            root_path=root_path,
            logger=_log,
            raw_path=routing_config.match_raw_path,
        )
        pagination_config = _resolve_pagination(pagination, public_origin=url_setup.builder._origin or None)
        validation_runtime = ValidationRuntime(
            TypeCompiler(policy),
            include_input=policy.include_input
            if policy.include_input is not None
            else debug_config is not None,
            logger=_log,
        )

        api_versions = VersionRuntime(versioning, logger=_log)
        openapi_config = _resolve_openapi(
            openapi,
            {
                "openapi_info": openapi_info,
                "openapi_servers": openapi_servers,
                "openapi_security_schemes": openapi_security_schemes,
                "openapi_url": openapi_url,
                "docs_url": docs_url,
                "redoc_url": redoc_url,
            },
        )
        if plugin_run is not None:
            openapi_config = plugin_run.extend_openapi(openapi_config)
        asyncapi_config = _resolve_asyncapi(asyncapi, url=asyncapi_url, docs_url=asyncapi_docs_url)
        openapi_info = dict(openapi_config.info) if openapi_config.info is not None else None
        openapi_servers = [dict(value) for value in openapi_config.servers] or None
        openapi_security_schemes = (
            dict(openapi_config.security_schemes) if openapi_config.security_schemes is not None else None
        )
        openapi_url = openapi_config.url
        docs_url = next((ui.path for ui in openapi_config.ui if ui.kind == "swagger"), None)
        redoc_url = next((ui.path for ui in openapi_config.ui if ui.kind == "redoc"), None)
        effective_global_middlewares = list(global_middlewares or [])
        effective_global_guards = list(global_guards or [])
        effective_global_interceptors = list(global_interceptors or [])
        effective_global_exception_handlers = list(global_exception_handlers or [])
        effective_global_providers: list[Any] = list(global_providers or [])
        effective_global_ws_guards: list[type] = list(global_ws_guards or [])
        effective_global_ws_interceptors: list[type] = list(global_ws_interceptors or [])
        overall_t0 = time.perf_counter()
        _log.log(
            f"Starting application (root={root_module.__name__})",
            context="LaurenFactory",
            root=root_module.__name__,
        )

        # Build-time overrides — set only inside lauren.testing's
        # ``TestingModuleBuilder.compile()``; ``None`` for every other build.
        override_plan = active_override_plan()

        # ---- Phase 1: Module graph construction ----
        t0 = time.perf_counter()
        graph = ModuleGraph()
        try:
            graph.compile(
                root_module,
                substitutions=override_plan.modules if override_plan is not None else None,
                global_modules=plugin_run.global_modules if plugin_run is not None else (),
            )
        except StartupError as exc:
            from .._diagnostics import enrich_startup_error

            raise enrich_startup_error(exc, graph=graph, controller=root_module)
        if plugin_run is not None:
            graph.root = plugin_run.user_root  # the synthetic root only wraps plugin modules
        _log.verbose(
            f"Phase 1/7 module graph built: {len(graph.modules)} module(s), "
            f"{len(graph.all_controllers)} controller(s), "
            f"{len(graph.all_providers)} provider(s) "
            f"({format_duration_ms(time.perf_counter() - t0)})",
            context="ModuleGraph",
            modules=len(graph.modules),
            controllers=len(graph.all_controllers),
            providers=len(graph.all_providers),
        )
        for routing_line in graph.describe_routing():
            _log.verbose(routing_line, context="ModuleGraph")

        # Effective paths: global prefix, routing-tree path, module prefix (computed once).
        composer = RouteComposer(graph, effective_global_prefix, global_prefix_exclude)

        # ---- Phase 2: Provider collection ----
        # Each provider is registered together with the module that declared
        # it so the container can enforce NestJS-style encapsulation at
        # resolution time.
        t0 = time.perf_counter()
        container = DIContainer(overrides=override_plan, strict_request_scope=strict_request_scope)
        for p in graph.iter_providers():
            owning_module = graph.module_for_provider(p)
            # Custom-provider records (use_value / use_class /
            # use_factory / use_existing) take a different code path:
            # the graph stores the record alongside the token, and the
            # container's ``register_custom`` lowers each kind to the
            # right shape. Standard class / function providers fall
            # through to the regular ``register`` call.
            # A list is returned so that multi-binding scenarios where
            # multiple providers share the same ``provide=`` token are
            # all registered (previously only the last would survive).
            customs = graph.custom_providers_for(p)
            if customs:
                for custom in customs:
                    container.register_custom(custom, owning_module=owning_module)
            else:
                container.register(p, owning_module=owning_module)
        provided = {provider.cls for provider in container.all_providers()}
        for ctrl_class in graph.iter_controllers():
            # Rebinding the loop variable to ``ctrl_class`` rather than
            # ``c`` avoids frame-walk collisions inside
            # :func:`_safe_class_hints` — when a user's class body
            # references a function named ``c`` via PEP 563
            # stringified annotations, our frame fallback would
            # otherwise pick up *this* loop variable and resolve it
            # to whichever controller class was last iterated.
            if ctrl_class not in provided:
                provided.add(ctrl_class)
                container.register(
                    ctrl_class,
                    owning_module=graph.module_for_controller(ctrl_class),
                )
        # Stores (``StoresModule.for_root``): lifecycle-managed singletons,
        # registered before sessions so a backend shared with
        # ``SessionConfig(store=...)`` has its hooks owned by its Store token.
        store_registry = install_stores(graph, container)
        # Sessions (optional). Validate the config, build + register the
        # session engine and store, then install the engine as the
        # OUTERMOST global middleware so it loads the session before any
        # user middleware/guard runs and writes the Set-Cookie last on the
        # response. ``configure_sessions`` raises ``SessionConfigError`` on
        # any unsafe config — at startup, never at runtime.
        if sessions is not None:
            session_engine_cls = configure_sessions(sessions, container, logger=_log)
            # After the plugins' "outermost" middlewares, before everything else.
            effective_global_middlewares.insert(
                plugin_run.outermost_count if plugin_run is not None else 0, session_engine_cls
            )
        # Global middleware lives outside any module — it is registered
        # without an owning module so it is universally visible.
        for mw in effective_global_middlewares:
            if not container.provides_class(mw):
                _ensure_injectable(mw)
                container.register(mw)
        # Global guards — same treatment as global middleware.
        for g in effective_global_guards:
            if not hasattr(g, "can_activate"):
                from ..exceptions import GuardConfigError

                raise GuardConfigError(
                    f"global guard {getattr(g, '__name__', repr(g))} must define 'can_activate(context)'",
                )
            if not container.provides_class(g):
                _ensure_injectable(g)
                container.register(g)
        # Global interceptors — same treatment as global middleware/guards.
        for inter in effective_global_interceptors:
            if not hasattr(inter, "intercept"):
                from ..exceptions import InterceptorConfigError

                raise InterceptorConfigError(
                    f"global interceptor {getattr(inter, '__name__', repr(inter))} "
                    "must define 'intercept(context, call_handler)'",
                )
            if not container.provides_class(inter):
                _ensure_injectable(inter)
                container.register(inter)
        # Global WebSocket guards / interceptors resolve through DI at
        # connect time — validate and register them here too, so a bad
        # entry fails startup instead of rejecting every connection.
        for g in effective_global_ws_guards:
            if not hasattr(g, "can_activate"):
                from ..exceptions import GuardConfigError

                raise GuardConfigError(
                    f"global WebSocket guard {getattr(g, '__name__', repr(g))} "
                    "must define 'can_activate(context)'",
                )
            if not container.provides_class(g):
                _ensure_injectable(g)
                container.register(g)
        for inter in effective_global_ws_interceptors:
            if not hasattr(inter, "intercept"):
                from ..exceptions import InterceptorConfigError

                raise InterceptorConfigError(
                    f"global WebSocket interceptor {getattr(inter, '__name__', repr(inter))} "
                    "must define 'intercept(context, call_handler)'",
                )
            if not container.provides_class(inter):
                _ensure_injectable(inter)
                container.register(inter)
        # Global exception handlers — must already be decorated with
        # ``@exception_handler``. We surface configuration mistakes
        # loudly at startup rather than at the first error response.
        for ef in effective_global_exception_handlers:
            if not hasattr(ef, EXCEPTION_HANDLER_META):
                raise ExceptionHandlerConfigError(
                    f"global exception filter {getattr(ef, '__name__', repr(ef))} "
                    "is not decorated with @exception_handler.",
                )
            if not isinstance(ef, type):
                # Function-form globals are invoked directly; no DI.
                continue
            if not container.provides_class(ef):
                _ensure_injectable(ef)
                container.register(ef)

        # Module-level policies (``@module(guards=[...], ...)``): registered exactly like
        # controller-level ones, so a class used at several levels binds once.
        from .._modules._routing import register_policy_providers as _register_policy_providers

        _register_policy_providers(container, graph.policy_classes())

        # Global providers — same treatment as global middleware/guards but
        # for the DI container. owning_module=None makes every provider
        # universally visible without requiring module imports or exports.
        for gp in effective_global_providers:
            if isinstance(gp, CustomProvider):
                container.register_custom(gp, owning_module=None)
            else:
                if not container.provides_class(gp):
                    _ensure_injectable(gp)
                    container.register(gp, owning_module=None)

        # The app's UrlBuilder: injectable everywhere; Phase 5 binds the routes.
        _install_urls(container, url_setup)

        # ---- Phase 2b: Typed configuration ----
        # Load and validate every ConfigModule spec in the graph (one
        # aggregated ConfigValidationError) and register the settings.
        config_pending = install_config(graph, container, logger=_log)
        # ---- Phase 2c: Scheduling ----
        # ScheduleModule.for_root() makes the app's SchedulerRegistry a global
        # provider (before the DI compile, so constructors can depend on it).
        scheduling_setup = prepare_scheduling(graph, container)

        # ---- Phase 2d: Application events ----
        # One EventBus per app (global value provider) and the request-scoped
        # EventPublisher; handlers are compiled after discovery (Phase 6a).
        events_bus = install_events(graph, container)
        # Health probes (lauren.health): one runtime per app when a
        # HealthModule is imported; checks are compiled after discovery.
        health_runtime = install_health(graph, container)

        # ---- Phase 2e: Cache ----
        # ``CacheModule.for_root`` registers the app's Cache over its Store.
        install_cache(
            graph, container, encoder=json_encoder if json_encoder is not None else get_active_encoder()
        )

        # Real-time channels (``ChannelsModule.for_root``), or a default
        # ``BroadcastGroup`` for apps with a WebSocket gateway and none of their own.
        channels = install_channels(graph, container)

        # Install per-module visible-token sets. A module sees its own
        # providers, its own controllers, and anything re-exported by a
        # module it imports (transitively).
        for mod_cls in graph.modules:
            container.set_visible(mod_cls, graph.visible_in(mod_cls))
        _log.verbose(
            f"Phase 2/7 providers collected: {len(container.all_providers())} "
            f"({format_duration_ms(time.perf_counter() - t0)})",
            context="DIContainer",
            providers=len(container.all_providers()),
        )

        # ---- Phase 3: Protocol binding ----
        _log.verbose(
            "Phase 3/7 protocols bound",
            context="DIContainer",
        )

        # ---- Phase 4: DI graph compilation ----
        t0 = time.perf_counter()
        try:
            container.compile()
        except StartupError as exc:
            from .._diagnostics import enrich_startup_error

            raise enrich_startup_error(exc, graph=graph, container=container)
        _log.verbose(
            f"Phase 4/7 DI graph compiled ({format_duration_ms(time.perf_counter() - t0)})",
            context="DIContainer",
        )

        # ---- Phase 5: Router compilation ----
        phase5_t0 = time.perf_counter()
        router = Router(routing_config)
        compiled_handlers: dict[tuple[str, str], CompiledHandler] = {}
        # Routes whose ``response_model=`` only documents (contract off).
        documentation_only_models: list[str] = []
        from ..decorators import WS_CONTROLLER_META

        for ctrl_cls in graph.iter_controllers():
            # Skip classes that are ONLY WebSocket gateways — they're
            # handled by the WS compiler in Phase 5b below. A class can
            # carry both ``@controller`` and ``@ws_controller`` markers
            # (unusual but legal), in which case the HTTP side still
            # compiles its HTTP routes here.
            if WS_CONTROLLER_META in ctrl_cls.__dict__ and CONTROLLER_META not in ctrl_cls.__dict__:
                continue
            ctrl_meta = _own_controller_meta(ctrl_cls)
            # Read own-class middleware/guards/interceptors/metadata so a
            # subclass doesn't silently inherit attributes it hasn't opted into.
            ctrl_mw = list(ctrl_cls.__dict__.get(USE_MIDDLEWARES, []))
            ctrl_guards = list(ctrl_cls.__dict__.get(USE_GUARDS, []))
            ctrl_interceptors = list(ctrl_cls.__dict__.get(USE_INTERCEPTORS, []))
            ctrl_exc_handlers = list(ctrl_cls.__dict__.get(USE_EXCEPTION_HANDLERS, []))
            ctrl_meta_values, ctrl_meta_keys = own_metadata(ctrl_cls)
            # The owning module's policies (its tree ancestors included): outside the controller's.
            module_policies = graph.policies_for(graph.module_for_controller(ctrl_cls))

            # Register controller's guards/middleware/interceptors as providers
            for cls in ctrl_mw + ctrl_guards + ctrl_interceptors:
                if not container.provides_class(cls):
                    _ensure_injectable(cls)
                    container.register(cls)
            # Exception handlers — only class-form handlers go through
            # the DI container (their ``__init__`` parameters resolve
            # like middleware/guards). Function-form handlers are
            # invoked directly with ``(exc, request)`` at dispatch time
            # so they do not need a provider entry.
            for h in ctrl_exc_handlers:
                if not isinstance(h, type):
                    continue
                if not container.provides_class(h):
                    _ensure_injectable(h)
                    container.register(h)

            # Walk the full MRO so inherited methods still register —
            # mirroring the legacy ``dir(ctrl_cls)`` behaviour — but
            # read each candidate out of *its own* ``__dict__`` so we
            # see the descriptor objects (``staticmethod`` /
            # ``classmethod``) with their markers intact rather than
            # the bound methods that attribute access would produce.
            #
            # First pass: collect ``name -> (function, binding)`` using
            # the *first* definition encountered as we walk the MRO from
            # the subclass down, so overrides correctly shadow base-class
            # methods. Then iterate the resolved map to register routes.
            # Values are ``(unwrapped_fn, binding_tag, raw_descriptor)``.
            # The raw descriptor is preserved so the dispatcher can call
            # ``raw.__get__(instance, cls)`` rather than branching on the
            # binding tag, which makes custom ``__get__`` descriptors work.
            resolved_methods: dict[str, tuple[Callable[..., Any], str, Any]] = {}
            for klass in ctrl_cls.__mro__:
                if klass is object:
                    continue  # no routes there
                for attr_name, raw in klass.__dict__.items():
                    if attr_name in resolved_methods:
                        continue
                    fn, binding = _unwrap_handler_descriptor(raw)
                    if fn is None:
                        continue
                    resolved_methods[attr_name] = (fn, binding, raw)

            ctrl_raises = list(ctrl_cls.__dict__.get(RAISES_META, []))
            for attr_name, (fn, binding, raw) in resolved_methods.items():
                route_metas: list[RouteMeta] = getattr(fn, ROUTE_META, [])
                if not route_metas:
                    continue
                # ``@raises``: the method's declarations, then the controller's own.
                fn_raises = list(getattr(fn, RAISES_META, []))
                route_raises: list[Any] = []
                for spec in fn_raises + ctrl_raises:
                    if all(spec.exc_type is not known.exc_type for known in route_raises):
                        route_raises.append(spec)
                fn_mw = list(getattr(fn, USE_MIDDLEWARES, []))
                fn_guards = list(getattr(fn, USE_GUARDS, []))
                fn_interceptors = list(getattr(fn, USE_INTERCEPTORS, []))
                fn_exc_handlers = list(getattr(fn, USE_EXCEPTION_HANDLERS, []))
                fn_meta_values, fn_meta_keys = own_metadata(fn)
                # Merged once per handler: controller (outer) ⟵ route; typed
                # keys apply their merge policy, string keys most-specific-wins.
                route_metadata = merge_metadata_levels(
                    [
                        *module_policies.metadata_levels,
                        (f"controller {ctrl_cls.__qualname__}", ctrl_meta_values, ctrl_meta_keys),
                        (f"route {ctrl_cls.__qualname__}.{fn.__name__}", fn_meta_values, fn_meta_keys),
                    ]
                )
                # Per-route encoder: method-level wins over controller-level.
                fn_encoder = getattr(fn, USE_ENCODER, None)
                ctrl_encoder = ctrl_cls.__dict__.get(USE_ENCODER)
                for cls in fn_mw + fn_guards + fn_interceptors:
                    if not container.provides_class(cls):
                        _ensure_injectable(cls)
                        container.register(cls)
                for h in fn_exc_handlers:
                    if not isinstance(h, type):
                        # Function-form: skip DI registration (see
                        # rationale at the controller-level loop above).
                        continue
                    if not container.provides_class(h):
                        _ensure_injectable(h)
                        container.register(h)
                ctrl_owning_module = graph.module_for_controller(ctrl_cls)
                # ``host=``: the controller's own, else its module's.
                ctrl_host = getattr(ctrl_meta, "host", None) or getattr(
                    (ctrl_owning_module.__dict__.get(MODULE_META) if ctrl_owning_module else None),
                    "host",
                    None,
                )
                for rmeta, route_version, full_path in api_versions.expand(
                    composer, ctrl_cls, ctrl_meta.prefix, fn, module_policies, route_metas
                ):
                    if routing_config.infer_converters:
                        full_path = _infer_converters(full_path, fn)
                    try:
                        entry = router.add_route(
                            rmeta.method,
                            full_path,
                            fn,
                            handler_class=ctrl_cls,
                            metadata={
                                "controller_meta": ctrl_meta,
                                "route_meta": rmeta,
                                "extra": route_metadata,
                                "binding": binding,
                            },
                            host=ctrl_host,
                            version=route_version,
                            version_tree=api_versions.same_path and route_version is not None,
                        )
                    except RouterConflictError as exc:
                        from .._diagnostics import enrich_startup_error

                        previous_entry = next(
                            (
                                r
                                for r in router.routes()
                                if r.method == rmeta.method
                                and r.path_template in (full_path, exc.detail.get("existing"))
                                and r.version == route_version
                            ),
                            None,
                        )
                        previous = previous_entry.handler if previous_entry is not None else None
                        describe_conflict(
                            exc,
                            graph,
                            handler_class=ctrl_cls,
                            handler=fn,
                            existing_class=previous_entry.handler_class
                            if previous_entry is not None
                            else None,
                            existing_handler=previous,
                        )
                        raise enrich_startup_error(
                            exc, graph=graph, container=container, handler=fn, conflicting_handler=previous
                        ) from None
                    # Compile handler extractions now that we know the path.
                    # The controller's owning module bounds which DI
                    # providers an endpoint parameter may resolve to.
                    # Its annotations are resolved once, for the parameters and the response.
                    try:
                        type_hints = _safe_type_hints(fn)
                        extractions, _ = _compile_handler_signature(
                            ctrl_cls,
                            fn,
                            container,
                            path_param_names=set(entry.param_names),
                            owning_module=ctrl_owning_module,
                            validation=validation_runtime,
                            route=f"{rmeta.method} {entry.path_template}",
                            pagination=pagination_config,
                            path_converters=entry.converters,
                            hints=type_hints,
                        )
                        form_plan = build_form_plan(
                            extractions,
                            validation_runtime,
                            route=f"{rmeta.method} {entry.path_template}",
                            owner=ctrl_cls.__name__,
                            handler=fn.__name__,
                        )
                        _check_host_params(ctrl_cls, fn, extractions, entry)
                    except StartupError as exc:
                        from .._diagnostics import enrich_startup_error

                        raise enrich_startup_error(
                            exc, graph=graph, container=container, handler=fn, controller=ctrl_cls
                        ) from None
                    # The return annotation is read once at startup so
                    # the request path stays reflection-free.
                    return_hint = type_hints.get("return", inspect.Parameter.empty)
                    streaming_item = extract_streaming_item_type(return_hint)
                    # The streamed-response serializer is built once here (no
                    # process-wide adapter cache).
                    streaming_adapter = _build_adapter(streaming_item) if streaming_item is not None else None
                    # Response contract: the declared statuses / body types
                    # (contradictions fail here) and, when the route needs
                    # runtime work, its compiled plan.
                    route_label = f"{rmeta.method} {entry.path_template}"
                    response_table = describe_responses(
                        rmeta,
                        return_hint,
                        fn=fn,
                        streaming_item=streaming_item,
                        tuple_status=tuple_status,
                    )
                    route_mode = rmeta.response_validation or response_validation
                    if route_mode != "off" and not response_table.typed:
                        _log.verbose(
                            f"{route_label} ({ctrl_cls.__name__}.{fn.__name__}) declares no response "
                            f"type; response_validation={route_mode!r} does not apply to it",
                            context="ResponseContract",
                            route=route_label,
                        )
                    if rmeta.response_model is not None and route_mode == "off":
                        documentation_only_models.append(route_label)
                    response_plan = compile_response_plan(
                        response_table,
                        mode=route_mode,
                        compiler=validation_runtime.compiler,
                        coerce=functools.partial(
                            _coerce_to_response, pagination=pagination_config, tuple_status=tuple_status
                        ),
                        tuple_status=tuple_status,
                        controller_cls=ctrl_cls,
                        fn=fn,
                        route=route_label,
                    )
                    # Content rules: Content-Type gate, body codecs, produces
                    # negotiation and body limit (unknown media types fail here).
                    route_content = compile_route_content(
                        content_runtime,
                        method=rmeta.method,
                        route=route_label,
                        handler=f"{ctrl_cls.__name__}.{fn.__name__}",
                        route_meta=rmeta,
                        controller_meta=ctrl_meta,
                        extractions=extractions,
                        table=response_table,
                        streaming=streaming_item is not None,
                        form_plan=form_plan,
                    )
                    # ``on_disconnect=`` / ``timeout=``: route > controller > app, resolved
                    # once so the request path reads plain fields.
                    route_disconnect, route_timeout, route_lifetime = compile_policy(
                        rmeta, ctrl_meta, app_lifetime, module_policies
                    )
                    if route_lifetime is not None and not inspect.iscoroutinefunction(fn):
                        _log.warn(
                            f"{route_label} ({ctrl_cls.__name__}.{fn.__name__}) is a sync handler with "
                            "on_disconnect='cancel' or a timeout: its thread cannot be interrupted, so the "
                            "response is abandoned, not the work (poll request.disconnected cooperatively)",
                            context="RequestLifetime",
                            route=route_label,
                        )
                    compiled = CompiledHandler(
                        controller_cls=ctrl_cls,
                        handler_fn=fn,
                        route_meta=rmeta,
                        path_template=entry.path_template,
                        host=entry.host,
                        extractions=extractions,
                        watch=watch(extractions, tuple_types) if tuple_status else None,
                        # Module-level policies are the outermost layer (ancestors first).
                        middleware_chain=(*module_policies.middlewares, *ctrl_mw, *fn_mw),
                        guards=(*module_policies.guards, *ctrl_guards, *fn_guards),
                        # Module-level, controller-level, then method-level;
                        # global interceptors are prepended at dispatch time.
                        interceptors=(*module_policies.interceptors, *ctrl_interceptors, *fn_interceptors),
                        # Route handlers are most specific so they sit
                        # at the front of the chain; controller-level, then
                        # module-level handlers (inner module first) fall
                        # through next; globals are appended at dispatch time.
                        exception_handlers=(
                            *fn_exc_handlers,
                            *ctrl_exc_handlers,
                            *module_policies.exception_handlers,
                        ),
                        metadata=route_metadata,
                        metadata_key_defs=tuple(
                            {**module_policies.metadata_keys, **ctrl_meta_keys, **fn_meta_keys}.values()
                        ),
                        module_policies=module_policies,
                        owning_module=ctrl_owning_module,
                        streaming_item_type=streaming_item,
                        streaming_adapter=streaming_adapter,
                        binding=binding,
                        is_coroutine=inspect.iscoroutinefunction(fn),
                        raw_descriptor=raw,
                        # Method-level encoder wins over controller-level.
                        encoder=fn_encoder or ctrl_encoder or None,
                        json_body=any(ext.source == "json" for ext in extractions),
                        response_table=response_table,
                        return_annotation=return_hint,
                        response_plan=response_plan,
                        raises=tuple(route_raises),
                        content_gate=route_content.gate,
                        form_plan=form_plan,
                        form_buffer_body=form_plan is not None
                        and any(
                            ext.reads_body and ext.source not in ("form", "upload_file")
                            for ext in extractions
                        ),
                        negotiation=route_content.negotiation,
                        body_limit=route_content.body_limit,
                        consumes=route_content.consumes,
                        produces=route_content.produces,
                        consumes_declared=route_content.consumes_declared,
                        disconnect_policy=route_disconnect,
                        timeout=route_timeout,
                        lifetime=route_lifetime,
                        version=route_version,
                    )
                    compiled_handlers[entry.handler_key] = compiled
                    _log.log(
                        f"Mapped {{{rmeta.method} {entry.path_template}}} "
                        f"→ {ctrl_cls.__name__}.{fn.__name__}",
                        context="RouterExplorer",
                        method=rmeta.method,
                        path=entry.path_template,
                        handler=f"{ctrl_cls.__name__}.{fn.__name__}",
                    )

        # Optional built-in documentation endpoints. They are registered
        # *before* freezing the router so they show up in ``app.routes()``
        # like any user-defined route, but they are marked
        # ``include_in_schema=False`` so they do not pollute the OpenAPI
        # document itself.
        from .._openapi._routes import register_docs_routes

        openapi_config, version_pages = api_versions.expand_documents(openapi_config)
        docs_controller, bind_docs = register_docs_routes(
            router, compiled_handlers, openapi_config, version_pages
        )
        if docs_controller is not None:
            container.register(docs_controller)
        from .._asyncapi._routes import register_asyncapi_routes

        asyncapi_controller, bind_asyncapi_docs = register_asyncapi_routes(
            router, compiled_handlers, asyncapi_config
        )
        if asyncapi_controller is not None:
            container.register(asyncapi_controller)

        # ``@cache_response`` / ``@idempotent``: fail without a Cache, and make
        # the framework interceptor the innermost one on those routes only.
        compile_cache_routes(compiled_handlers, container, logger=_log, global_guards=effective_global_guards)

        # ``@cache_control`` / ``@etag`` / ``@require_if_match``: one compiled policy per route.
        compile_http_policies(
            compiled_handlers,
            default_cache_control=parse_default_cache_control(default_cache_control),
            auto_etag=auto_etag,
            global_guards=effective_global_guards,
            logger=_log,
        )

        # Inverse session misconfiguration: a handler injects ``Session``
        # but ``sessions=`` was never supplied. Fail loudly at startup —
        # the request path assumes the engine populated the session.
        if sessions is None:
            from ..exceptions import SessionConfigError

            for (method, path_t), ch in compiled_handlers.items():
                for ext in ch.extractions:
                    if ext.source == "session":
                        handler_name = f"{ch.controller_cls.__name__}.{ch.handler_fn.__name__}"
                        raise SessionConfigError(
                            f"handler {handler_name} ({method} {path_t}) injects a "
                            "`Session` parameter but sessions are not enabled; pass "
                            "sessions=SessionConfig(...) to LaurenFactory.create",
                            detail={
                                "handler": handler_name,
                                "method": method,
                                "path": path_t,
                                "reason": "sessions_disabled",
                            },
                        )

        # Cookie sessions make cross-site "simple" requests (HTML forms,
        # ``no-cors`` fetches) dangerous for state-changing JSON routes: the
        # browser attaches the session cookie and a ``text/plain`` body is
        # parsed as JSON. Until the app chooses a content policy, say so once.
        if sessions is not None and declared_strict is None:
            exposed = sorted(
                f"{method} {path_t}"
                for (method, path_t), ch in compiled_handlers.items()
                if ch.json_body and method in _SIMPLE_REQUEST_BODY_METHODS
            )
            if exposed:
                message = (
                    f"cookie-authenticated JSON POST routes accept cross-site simple requests "
                    f"({len(exposed)} route(s), e.g. {', '.join(exposed[:3])}); set "
                    "content=ContentConfig(strict_content_type=True) (or add a CSRF-token "
                    "guard or middleware and set strict_content_type explicitly). "
                    "Mismatched Content-Types are only logged until then."
                )
                # ``logger`` is this function's parameter here; use the
                # stdlib "lauren" logger by name.
                logging.getLogger("lauren").warning(message)
                _log.warn(message, context="LaurenFactory", routes=exposed)

        # ``response_model=`` with the contract off documents a shape the wire
        # does not honour (a richer object leaks its extra fields). Say so once.
        if documentation_only_models:
            message = (
                f"response_model= is documentation-only on {len(documentation_only_models)} route(s) "
                f"(e.g. {', '.join(documentation_only_models[:3])}) because response_validation is 'off'; "
                "set response_validation='filter' (app-wide or per route) to enforce it"
            )
            logging.getLogger("lauren").warning(message)
            _log.warn(message, context="ResponseContract", routes=documentation_only_models)

        # ---- Phase 5b: WebSocket gateway compilation ----
        # The WS compiler walks the same module graph, picks every
        # class carrying its OWN ``@ws_controller`` marker, and builds
        # an immutable dispatch plan per gateway. Done here so late
        # provider registrations from the gateway compiler (e.g. a
        # gateway class that wasn't already in ``container``) still
        # make it into the DI graph before it's re-compiled below.
        from .._optional import compile_gateways

        # The WebSocket router accepts only the ``WEBSOCKET`` pseudo-verb — an
        # instance property, so nothing process-wide changes.
        ws_router = Router(routing_config, methods=frozenset({"WEBSOCKET"}))
        ws_gateways = compile_gateways(
            graph,
            container,
            ws_router=ws_router,
            logger=_log,
            validation=validation_runtime,
            ws_limits=ws_limits,
            debug=debug_config is not None,
            composer=composer,
            versions=api_versions,
        )
        composer.verify()
        ws_router.freeze()
        # Startup notes from the type compiler (FieldDescriptor constraints that
        # do not apply, parameters left on the legacy path) — logged once.
        for note in dict.fromkeys(validation_runtime.compiler.warnings):
            logging.getLogger("lauren").warning(note)
            _log.warn(note, context="Validation")

        # Guard denials: read each guard's ``deny_error`` once, here, so a bad
        # value fails startup (GuardConfigError) and dispatch reads a dict.
        all_guards: list[type] = [*effective_global_guards, *effective_global_ws_guards]
        for ch in compiled_handlers.values():
            all_guards.extend(ch.guards)
        for gw in ws_gateways.values():
            all_guards.extend((*gw.guards, *gw.on_connect_guards))
            for ws_message in gw.messages.values():
                all_guards.extend(ws_message.guards)
        guard_denials: dict[type, Any] = {}
        for guard_cls in all_guards:
            if guard_cls not in guard_denials:
                guard_denials[guard_cls] = _compile_guard_denial(guard_cls)
        # ``ValidSignature`` needs ``url_signing=``.
        guard_uses: list[tuple[Any, str]] = [
            (g, "every request (global guard)") for g in effective_global_guards
        ]
        guard_uses.extend(
            (g, "every WebSocket connection (global guard)") for g in effective_global_ws_guards
        )
        for (method, path_t), ch in compiled_handlers.items():
            guard_uses.extend((g, f"route {method} {path_t}") for g in ch.guards)
        for gw in ws_gateways.values():
            gateway_guards = [*gw.guards, *gw.on_connect_guards]
            for ws_message in gw.messages.values():
                gateway_guards.extend(ws_message.guards)
            guard_uses.extend((g, f"WebSocket gateway {gw.path_template}") for g in gateway_guards)
        _check_signature_guards(guard_uses, url_setup)
        # Route names: every HTTP route and gateway, uniqueness checked here.
        route_table = _build_route_table(
            compiled_handlers,
            ws_gateways,
            url_setup.builder,
            logger=_log,
            http_entries=router.routes(),
            ws_entries=ws_router.routes(),
            default_version=versioning.default if versioning is not None else None,
            version_query=api_versions.query_for,
        )
        http_names = {r.key: r.name for r in route_table.http.routes}
        ws_names = {r.key: r.name for r in route_table.ws.routes}
        for entry in router.routes():
            entry.name = http_names.get(entry.handler_key)
            compiled_handlers[entry.handler_key].route_name = entry.name
        for entry in ws_router.routes():
            entry.name = ws_names.get(entry.handler_key[1])
            ws_gateways[entry.handler_key[1]].route_name = entry.name
        # Deprecations, ``Vary`` and version reports: one policy per route that needs any.
        api_versions.finish(compiled_handlers, ws_gateways, route_table, router)

        # State provenance: a parameter injecting a ``StateKey(...,
        # require_provider=True)`` needs a guard / middleware / interceptor in
        # its chain that declares ``@provides_state(key)``.
        _check_route_state_provenance(
            compiled_handlers,
            ws_gateways,
            container,
            global_middlewares=effective_global_middlewares,
            global_guards=effective_global_guards,
            global_interceptors=effective_global_interceptors,
            global_ws_guards=effective_global_ws_guards,
            global_ws_interceptors=effective_global_ws_interceptors,
        )

        if not tuple_status:
            _refuse_status_tuples(
                compiled_handlers, effective_global_interceptors, effective_global_exception_handlers
            )

        # Re-compile after late registrations.
        container._compiled = False
        try:
            container.compile()
        except StartupError as exc:
            from .._diagnostics import enrich_startup_error

            raise enrich_startup_error(exc, graph=graph, container=container)
        router.freeze()
        _log.verbose(
            f"Phase 5/7 router compiled: {len(compiled_handlers)} route(s), "
            f"{len(ws_gateways)} ws gateway(s) "
            f"({format_duration_ms(time.perf_counter() - phase5_t0)})",
            context="RouterExplorer",
            routes=len(compiled_handlers),
            ws_gateways=len(ws_gateways),
        )
        # Optional (``T | None``) dependencies that found no provider: "why is it None?"
        # is answerable from the startup log.
        for miss in container.optional_misses():
            _log.verbose(
                f"optional dependency {miss.consumer}.{miss.parameter} resolves to None: "
                f"{miss.token} has no visible provider ({miss.reason})",
                context="DIContainer",
                consumer=miss.consumer,
                parameter=miss.parameter,
                token=miss.token,
                reason=miss.reason,
                module=miss.module,
            )

        # ---- Phase 6a: Provider discovery ----
        # One scan over every registered provider for the markers features
        # registered (scheduled jobs, health checks, event handlers, …). Runs
        # after the final DI compile so every provider is in the container,
        # and before the lifecycle order so consumers can rely on the index.
        # See ``lauren/_discovery.py`` for the rules.
        t0 = time.perf_counter()
        discovery = build_discovery_index(container, registered_markers())
        compile_events(events_bus, discovery, container, logger=_log)
        # Hosted services and scheduled jobs: scope, names, ScheduleModule.
        scheduling = compile_scheduling(discovery, scheduling_setup)
        compile_health(health_runtime, discovery, container, logger=_log)
        # Commands: names, CLI argument specs and argparse parsers.
        commands = compile_commands(discovery)
        _log.verbose(
            f"Phase 6a provider discovery: {sum(map(len, discovery.methods.values()))} method(s), "
            f"{sum(map(len, discovery.classes.values()))} class(es) "
            f"({format_duration_ms(time.perf_counter() - t0)})",
            context="Discovery",
        )

        # ---- Phase 6: Lifecycle execution ----
        lifecycle = LifecycleScheduler(container)
        lifecycle.compute_order()
        _log.verbose(
            "Phase 6/7 lifecycle order computed",
            context="Lifecycle",
            steps=len(lifecycle._order),
        )

        # ---- Phase 7: Readiness ----
        if debug_config is not None:
            from ._debug import production_profile as _production_profile

            profile_name = _production_profile(container)
            if profile_name is not None:
                raise StartupError(
                    f"debug error pages cannot be enabled in the production profile {profile_name!r}",
                    detail={"reason": "debug_in_production", "profile": profile_name},
                )
            debug_message = (
                "Debug error pages enabled — never use in production "
                f"(allow_remote={debug_config.allow_remote}, include_4xx={debug_config.include_4xx})"
            )
            logging.getLogger("lauren").warning(debug_message)
            _log.warn(debug_message, context="LaurenFactory", allow_remote=debug_config.allow_remote)
        if problem_type_base is not None and error_format == "default":
            base_message = (
                "problem_type_base has no effect with error_format='default'; "
                "use error_format='rfc9457' to emit problem details"
            )
            logging.getLogger("lauren").warning(base_message)
            _log.warn(base_message, context="LaurenFactory")
        final_state = app_state or AppState()
        # Arena policy: an explicit ``arena=`` wins; otherwise build one
        # using ``arena_capacity`` if provided, or fall back to the
        # default 256-slot arena. Passing both is rejected loudly so
        # misuse surfaces at startup, not in production.
        if arena is not None and arena_capacity is not None:
            raise StartupError(
                "pass either `arena` or `arena_capacity`, not both",
                detail={"arena": type(arena).__name__, "capacity": arena_capacity},
            )
        final_arena = arena or (RequestArena(capacity=arena_capacity) if arena_capacity is not None else None)
        app = LaurenApp(
            router=router,
            container=container,
            module_graph=graph,
            lifecycle=lifecycle,
            compiled_handlers=compiled_handlers,
            global_middlewares=effective_global_middlewares,
            global_guards=effective_global_guards,
            global_interceptors=effective_global_interceptors,
            global_exception_handlers=effective_global_exception_handlers,
            global_providers=effective_global_providers,
            app_state=final_state,
            strict_lifecycle=strict_lifecycle,
            max_body_size=max_body_size,
            logger=_log,
            ws_router=ws_router,
            ws_gateways=ws_gateways,
            arena=final_arena,
            signals=signals,
            error_format=error_format,
            global_ws_guards=effective_global_ws_guards or None,
            global_ws_interceptors=effective_global_ws_interceptors or None,
            strict_content_type=effective_strict_content_type,
            problem_type_base=problem_type_base,
            debug=debug_config,
            guard_denials=guard_denials,
            lazy_startup=lazy_startup,
            validation=validation_runtime,
            response_validation=response_validation,
            json_fallback=json_fallback,
            response_tuples=response_tuples,
            routing=routing_config,
        )
        # The immutable Phase 6a index; feature consumers read their markers.
        app._discovery = discovery
        app._events = events_bus
        events_bus._bind(app)
        app._scheduling = scheduling.build(
            app, order=lifecycle._order, hosted_services=hosted_services, scheduler=scheduler
        )
        if health_runtime is not None:
            health_runtime._bind(app)
        app._config_pending = config_pending
        app._commands = commands
        app._pagination = pagination_config
        # The codec registry and content policy belong to this app, never to
        # a process-global encoder or parser cache. Route plans keep references
        # to the same registry for request decoding and response negotiation.
        app._content = content_runtime
        app._urls = url_setup.builder
        app._versions = api_versions
        app._version_routing = api_versions if api_versions.same_path else None
        app._proxy = url_setup.proxy
        if ws_shutdown is not None:
            app._ws_open.policy = ws_shutdown
        if stream_shutdown is not None:
            app._streams_open.policy = stream_shutdown
        app._send_timeout = app_lifetime.send_timeout
        app._observability = ObservabilityRuntime(
            observability_config, app._signals, debug=debug_config is not None
        )
        app._observability.render_error = app._render_middleware_error
        # Install the JSON encoder — user-supplied wins, otherwise the
        # process-wide default (stdlib out of the box, swappable via
        # ``lauren.serialization.set_active_encoder``). Pinning the
        # reference on the app means the dispatcher reads it once from
        # ``self._json_encoder`` rather than re-resolving it per call.
        if json_encoder is not None:
            app._json_encoder = json_encoder
        else:
            app._json_encoder = get_active_encoder()
        if channels is not None:
            channels._bind(container=container, encoder=app._json_encoder)
            app._channels = channels
        shared_stores = {
            key: gw.protocol.store
            for key, gw in ws_gateways.items()
            if gw.shared is not None and getattr(getattr(gw.protocol, "recovery", None), "shared", False)
        }
        if shared_stores:
            from .._socketio_saved import connect_workers

            app._save_clients = connect_workers(channels, shared_stores, store_registry)
        # Stash OpenAPI customisation on the app so the generator picks it
        # up when the user (or the docs endpoint) calls ``app.openapi()``.
        app._openapi_info = openapi_info  # type: ignore[attr-defined]
        app._openapi_servers = openapi_servers  # type: ignore[attr-defined]
        app._openapi_security_schemes = openapi_security_schemes  # type: ignore[attr-defined]
        app._openapi_url = openapi_url  # type: ignore[attr-defined]
        app._docs_url = docs_url  # type: ignore[attr-defined]
        app._redoc_url = redoc_url  # type: ignore[attr-defined]
        app._root_path = root_path  # type: ignore[attr-defined]
        # Each docs controller closes over one app only; build after every
        # compiled route, encoder and public URL has been installed.
        bind_docs(app)
        bind_asyncapi_docs(app)
        _bind_openapi(app, openapi_config)
        _bind_asyncapi(app, asyncapi_config)
        _log.verbose(
            f"Phase 7/7 app built: {len(compiled_handlers)} route(s) — "
            "awaiting startup() to run lifecycle hooks",
            context="LaurenApp",
            routes=len(compiled_handlers),
        )
        # Apply user-supplied mounts (path → sub-app).  This is a convenience
        # alternative to calling ``app.mount(...)`` after the factory returns;
        # both are fully equivalent.
        for mount_path, mount_app in (mounts or {}).items():
            app.mount(mount_path, mount_app)
        if plugin_run is not None:
            plugin_run.finish(app)
        _log.log(
            f"LaurenFactory.create completed ({format_duration_ms(time.perf_counter() - overall_t0)} total)",
            context="LaurenFactory",
            total_ms=round((time.perf_counter() - overall_t0) * 1000, 3),
            routes=len(compiled_handlers),
            providers=len(container.all_providers()),
        )
        return app

    @staticmethod
    def create_context(
        root_module: type,
        *,
        hosted_services: bool = False,
        scheduler: bool = False,
        drain_timeout: float = 10.0,
        **create_kwargs: Any,
    ) -> ApplicationContext:
        """Build the app with :meth:`create` and wrap it in an :class:`~lauren.context.ApplicationContext`.

        The graph is the server's — every phase runs, routes included, so if
        a command or script boots, the server boots — but nothing is served.
        ``async with LaurenFactory.create_context(AppModule) as ctx:`` runs
        ``startup()`` on enter and ``shutdown(drain_timeout=...)`` on exit.
        Hosted services and the scheduler are **off** by default (pass
        ``hosted_services=True`` for a worker); ``create_kwargs`` go to
        :meth:`create` unchanged.
        """
        if create_kwargs.get("options") is not None:
            # This method's own ``hosted_services`` / ``scheduler`` win over the options'.
            create_kwargs["options"] = create_kwargs["options"].replace(
                hosted_services=hosted_services, scheduler=scheduler
            )
            app = LaurenFactory.create(root_module, **create_kwargs)
        else:
            app = LaurenFactory.create(
                root_module, hosted_services=hosted_services, scheduler=scheduler, **create_kwargs
            )
        return app.context(hosted_services=hosted_services, scheduler=scheduler, drain_timeout=drain_timeout)


def _refuse_status_tuples(
    compiled_handlers: Mapping[tuple[str, str], CompiledHandler],
    global_interceptors: Iterable[type],
    global_exception_handlers: Iterable[Any],
) -> None:
    """``response_tuples="data"``: check the return annotations of interceptors and exception handlers.

    Those of the routes were checked with their response table.
    """
    handlers = compiled_handlers.values()
    interceptors = [*global_interceptors, *(i for handler in handlers for i in handler.interceptors)]
    catchers = [*global_exception_handlers, *(c for handler in handlers for c in handler.exception_handlers)]
    for policy, method in dict.fromkeys(
        [*((i, "intercept") for i in interceptors), *((c, "catch") for c in catchers)]
    ):
        fn = getattr(policy, method) if isinstance(policy, type) else policy
        refuse_status_tuples(fn, _safe_type_hints(fn).get("return", inspect.Parameter.empty))


def _check_route_state_provenance(
    compiled_handlers: Mapping[tuple[str, str], CompiledHandler],
    ws_gateways: Mapping[str, Any],
    container: DIContainer,
    *,
    global_middlewares: list[type],
    global_guards: list[type],
    global_interceptors: list[type],
    global_ws_guards: list[type],
    global_ws_interceptors: list[type],
) -> None:
    """Fail startup when a ``require_provider=True`` ``StateKey`` parameter has no provider.

    The chain of an HTTP route is every global middleware (the session engine
    included), guard and interceptor plus the route's own; a WebSocket hook's
    chain is the global and gateway-level WebSocket guards / interceptors
    (connection state persists across frames) plus the handler's own.
    """
    needs = any(
        ext.source == "state_key" and ext.state_key is not None and ext.state_key.require_provider
        for ch in compiled_handlers.values()
        for ext in ch.extractions
    ) or any(
        ext.source == "state_key" and ext.state_key is not None and ext.state_key.require_provider
        for gw in ws_gateways.values()
        for exts in (
            gw.on_connect_extractions,
            gw.on_disconnect_extractions,
            gw.on_error_extractions,
            *(m.extractions for m in gw.messages.values()),
        )
        for ext in exts
    )
    if not needs:
        return
    candidates: dict[Any, None] = dict.fromkeys(p.cls for p in container.all_providers())
    candidates.update(dict.fromkeys([*global_middlewares, *global_guards, *global_interceptors]))
    for (method, path_t), ch in compiled_handlers.items():
        check_state_provenance(
            ch.extractions,
            (
                *global_middlewares,
                *ch.middleware_chain,
                *global_guards,
                *ch.guards,
                *global_interceptors,
                *ch.interceptors,
            ),
            owner=ch.controller_cls.__name__,
            handler=getattr(ch.handler_fn, "__name__", "?"),
            route=f"{method} {path_t}",
            candidates=candidates,
        )
    for gw in ws_gateways.values():
        connect_chain = (
            *global_ws_guards,
            *gw.guards,
            *gw.on_connect_guards,
            *global_ws_interceptors,
            *gw.interceptors,
            *gw.on_connect_interceptors,
        )
        hooks = [
            (gw.on_connect, gw.on_connect_extractions, connect_chain),
            (gw.on_disconnect, gw.on_disconnect_extractions, connect_chain),
            (gw.on_error, gw.on_error_extractions, connect_chain),
        ]
        hooks.extend(
            (m.handler_fn, m.extractions, (*connect_chain, *m.guards, *m.interceptors))
            for m in gw.messages.values()
        )
        for fn, extractions, chain in hooks:
            if fn is None:
                continue
            check_state_provenance(
                extractions,
                chain,
                owner=gw.controller_cls.__name__,
                handler=getattr(fn, "__name__", "?"),
                route=f"WEBSOCKET {gw.path_template}",
                candidates=candidates,
            )


def _compile_guard_denial(guard_cls: type) -> Any:
    """Validate a guard's ``deny_error`` and return what its denials raise.

    ``deny_error`` is plain class configuration read through normal attribute
    lookup, so a subclass inherits it (like any method override). Absent or
    ``None`` means :class:`ForbiddenError`. An ``HTTPError`` subclass is
    returned as-is; a callable must accept zero arguments (it is called on
    every denial and must return an ``HTTPError`` instance). Anything else —
    a non-``HTTPError`` class, an exception *instance*, a callable that needs
    arguments — raises :class:`GuardConfigError` at startup.
    """
    name = getattr(guard_cls, "__name__", repr(guard_cls))
    deny = getattr(guard_cls, "deny_error", None)
    if deny is None:
        return ForbiddenError
    if isinstance(deny, type):
        if issubclass(deny, HTTPError):
            return deny
        reason = f"{deny.__name__} is not an HTTPError subclass"
    elif isinstance(deny, BaseException):
        reason = "an exception instance cannot be raised for every denial; use the class or a zero-argument factory"
    elif callable(deny):
        try:
            inspect.signature(deny).bind()
        except TypeError:
            reason = "a factory must be callable with no arguments"
        except ValueError:  # no introspectable signature (C callables): trust it
            return deny
        else:
            return deny
    else:
        reason = f"{deny!r} is neither an HTTPError subclass nor a zero-argument factory"
    raise GuardConfigError(
        f"guard {name} declares an invalid deny_error: {reason}",
        detail={"guard": name, "deny_error": repr(deny), "reason": "invalid_deny_error"},
    )


def _check_host_params(
    ctrl_cls: type, fn: Callable[..., Any], extractions: Iterable[Extraction], entry: RouteEntry
) -> None:
    """Every ``HostParam`` must name a label of the route's ``host=`` pattern."""
    from ..exceptions import UnresolvableParameterError

    for ext in extractions:
        if ext.source == "host_param" and ext.name not in entry.host_param_names:
            handler = f"{ctrl_cls.__name__}.{getattr(fn, '__name__', '?')}"
            where = f"host pattern {entry.host!r}" if entry.host else "no host= pattern"
            raise UnresolvableParameterError(
                f"HostParam {ext.name!r} of {handler} is not a label of the route's host ({where}); "
                "declare it in @controller(host=...) / @module(host=...)",
                detail={
                    "class": ctrl_cls.__name__,
                    "handler": getattr(fn, "__name__", "?"),
                    "param": ext.name,
                    "host": entry.host,
                    "reason": "unknown_host_param",
                },
            )


def _ensure_injectable(cls: type) -> None:
    """Auto-mark a class as injectable if it isn't already.

    Used for guard/middleware classes that users may forget to decorate.
    Only applies when the class itself has no decoration in its own ``__dict__``;
    it does NOT bless subclasses based on inherited markers.
    """
    if INJECTABLE_META not in cls.__dict__:
        # Detect inheritance: if a base class has the marker but this subclass
        # doesn't, force the user to decorate explicitly.
        for base in cls.__mro__[1:]:
            if INJECTABLE_META in base.__dict__:
                from ..exceptions import MetadataInheritanceError

                raise MetadataInheritanceError(
                    f"{cls.__name__} inherits injectable metadata from "
                    f"{base.__name__} but is not itself decorated. "
                    f"Re-decorate {cls.__name__} with @injectable / @middleware / "
                    "the appropriate decorator to opt in explicitly."
                )
        from ..types import Scope as _Scope

        setattr(cls, INJECTABLE_META, InjectableMeta(scope=_Scope.SINGLETON))


def _own_controller_meta(cls: type) -> ControllerMeta:
    """Return the class's OWN :class:`ControllerMeta` or raise.

    Inherited metadata is rejected: subclasses must be re-decorated with
    ``@controller`` to opt in, making the contract explicit.
    """
    own = cls.__dict__.get(CONTROLLER_META)
    if own is not None:
        assert isinstance(own, ControllerMeta)
        return own
    # Inherited?
    for base in cls.__mro__[1:]:
        if CONTROLLER_META in base.__dict__:
            from ..exceptions import MetadataInheritanceError

            raise MetadataInheritanceError(
                f"{cls.__name__} inherits @controller metadata from "
                f"{base.__name__} but is not itself decorated with @controller. "
                "Decorate the subclass explicitly to opt in.",
                detail={"class": cls.__name__, "inherits_from": base.__name__},
            )
    raise StartupError(
        f"{cls.__name__} is not a controller (missing @controller)",
        detail={"class": cls.__name__},
    )


__all__ = ["LaurenApp", "LaurenFactory", "CompiledHandler"]

"""lauren — a metadata-first Python web framework.

Inspired by Rust's Axum and NestJS. Every route, DI binding, module boundary,
and lifecycle hook is declared with decorators and resolved into an
immutable execution graph at startup. The request path is pure traversal
— no reflection, no registration during a request.

Core capabilities
-----------------

* Radix-tree router with O(depth) lookup (static > param > wildcard).
* Dependency injection with SINGLETON / REQUEST / TRANSIENT scopes,
  Protocol binding, multi-bindings, cycle detection.
* Typed extractors: ``Path[T]``, ``Query[T]``, ``Header[T]``, ``Cookie[T]``,
  ``Json[T]``, ``Form[T]``, ``Bytes``, ``ByteStream``, ``UploadFile``,
  ``State``, ``Depends[T]``, plus user-defined extractors — an
  ``ExtractionMarker`` subclass whose instance method
  ``extract(self, ctx, extraction)`` is resolved through DI.
* Validation without a hard dependency: Pydantic models, msgspec structs,
  dataclasses, ``TypedDict`` and ``Discriminated[A | B, "key"]`` unions
  (Pydantic is optional).
* Modules with imports / exports and circular-import detection; global
  modules (``@module(is_global=True)``) and configurable dynamic modules
  (``ConfigurableModule[Options]`` with ``for_root`` / ``for_root_async``).
* Plugins: ``LaurenFactory.create(AppModule, plugins=[...])`` installs an
  extension package with one line (``LaurenPlugin`` / ``AppBuilder``), and
  ``AppOptions`` is the one options model of ``create`` and ``Lauren(...)``.
* Lifecycle hooks (``@post_construct``, ``@pre_destruct``) in topological
  order with timeouts.
* Seven-phase startup (``LaurenFactory.create``) that fails fast on any
  invalid graph.
* Middleware (onion model), guards, interceptors and exception handlers,
  attachable globally, to controllers, or to routes.
* WebSocket gateways, Server-Sent Events, typed streaming and sessions.
* Typed application events: ``@on_event`` handlers on providers, validated at
  startup, published through ``EventBus`` / the request-scoped ``EventPublisher``.
* A public lifecycle state (``app.lifecycle_state``, ``app.begin_draining()``)
  and Kubernetes-style health probes: ``HealthModule.for_root()`` plus
  ``@health_check`` methods (``lauren.health``).
* Standalone contexts (``LaurenFactory.create_context``) and DI-aware
  ``@command`` methods run with ``python -m lauren exec`` — the app's graph
  and lifecycle without HTTP.
* Stores & caching: one async key-value ``Store`` protocol (bounded
  ``MemoryStore`` in core) behind sessions, the ``Cache`` service,
  ``@cache_response`` and ``@idempotent``.
* OpenAPI 3.1 generation from return annotations and ``response_model``
  (any of the supported model kinds).
* Auto-serialization: return dicts, models, dataclasses, or
  ``(body, status)`` tuples; lauren builds the Response.
* Response contracts: ``status_code=`` and typed results (``Ok``,
  ``Created``, ``Accepted``, ``NoContent``) declare a route's statuses;
  ``response_validation="filter"`` keeps undeclared fields off the wire.
* Named routes and URL generation (``request.url_for``, ``url_path_for``,
  an injectable ``UrlBuilder``), trusted reverse proxies (``ProxyConfig``)
  and signed, expiring links (``UrlSigningConfig`` + ``ValidSignature``).
* Strict inheritance: subclasses are controllers / injectables only when
  re-decorated explicitly.

Minimal example
---------------

.. code-block:: python

    from lauren import LaurenFactory, controller, module, get, Path
    from pydantic import BaseModel

    class Greeting(BaseModel):
        message: str

    @controller("/hello")
    class HelloController:
        @get("/{name}")
        async def greet(self, name: Path[str]) -> Greeting:
            # Return a Pydantic model directly — lauren serializes it.
            return Greeting(message=f"hello {name}")

    @module(controllers=[HelloController])
    class AppModule:
        pass

    app = LaurenFactory.create(AppModule)
    # `app` is an ASGI callable — serve with uvicorn.

For a complete reference intended for LLM ingestion, see the top-level
``llms-full.txt`` file shipped with the package.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from . import logging, serialization, signals
from .background import BackgroundTasks, TaskHandle
from ._app import Lauren
from ._deadline import Deadline
from ._arena import RequestAllocation, RequestArena
from ._asgi import LaurenApp, LaurenFactory
from .context import ApplicationContext, OperationScope
from .observability import ObservabilityConfig, RequestContext, TraceContext, current_context, require_context
from .events import EmitResult, EventBus, EventContext, EventPublisher, on_event
from ._di import DIContainer
from ._di._advanced import Factory, Keyed, Lazy, ModuleRef
from ._di.custom import (
    Inject,
    OptionalDep,
    Token,
    use_class,
    use_existing,
    use_factory,
    use_value,
)
from ._routing import Router, RouteEntry
from .codecs import Codec, JsonCodec, MsgpackCodec

from .routing import PathConverter, Route, RouterModule, RoutingConfig
from .openapi import OpenAPIConfig
from .serialization import (
    JSONEncoder,
    MsgspecEncoder,
    OrjsonEncoder,
    PydanticEncoder,
    StdlibJSONEncoder,
    auto_encoder,
)
from .decorators import (
    any_method,
    controller,
    delete,
    exception_handler,
    get,
    head,
    injectable,
    interceptor,
    middleware,
    module,
    openapi_security,
    options,
    patch,
    post,
    post_construct,
    pre_destruct,
    put,
    raises,
    route,
    set_metadata,
    use_encoder,
    use_exception_handlers,
    use_guards,
    use_interceptors,
    use_middlewares,
    propagate_metadata,
    OpenAPISecurityMeta,
    PUBLIC_METADATA_KEY,
    MetadataKey,
    MetadataSetKey,
    StateKey,
    compose,
    provides_state,
    reject_bare_usage,
)
from .exceptions import (
    BadRequestError,
    CircularDependencyError,
    ConflictError,
    CircularModuleError,
    ConfigValidationError,
    DecoratorUsageError,
    DestructError,
    DestructTimeoutError,
    DIScopeViolationError,
    DrainTimeoutError,
    DuplicateBindingError,
    ExceptionHandlerConfigError,
    ExtractorError,
    ExtractorFieldError,
    ForbiddenError,
    GoneError,
    GuardConfigError,
    HTTPError,
    InterceptorConfigError,
    LaurenError,
    LifecycleConfigError,
    LifecycleError,
    LifecycleViolationError,
    MetadataInheritanceError,
    MethodNotAllowedError,
    MiddlewareConfigError,
    MiddlewareOptionError,
    MissingProviderError,
    MissingStateError,
    ModuleExportViolation,
    NotAcceptableError,
    NotFoundError,
    OpenAPISchemaError,
    PreconditionFailedError,
    PreconditionRequiredError,
    ProtocolAmbiguityError,
    RequestBodyTooLarge,
    RequestTimeoutError,
    RouteNotFoundError,
    RouterConflictError,
    ServiceUnavailableError,
    SessionConfigError,
    SessionUnavailableError,
    StartupError,
    StateTypeError,
    TooManyRequestsError,
    UnauthorizedError,
    UnresolvableParameterError,
    UnsupportedMediaTypeError,
)
from .extractors import (
    PIPE_META,
    Bytes,
    ByteStream,
    Cookie,
    CookieField,
    Depends,
    ExtractionMarker,
    FieldDescriptor,
    Form,
    FormField,
    UploadField,
    Header,
    HeaderField,
    Json,
    MergePatch,
    Path,
    HostParam,
    PathField,
    Pipe,
    PipeContext,
    PipeMeta,
    Query,
    QueryField,
    State as StateExtractor,
    UploadFile,
    is_pipe,
    pipe,
)
from .signals import (
    AppLifecycleState,
    BackgroundTaskComplete,
    BackgroundTaskFailed,
    BackgroundTaskStarted,
    EventHandlerFailed,
    HealthChanged,
    HostedServiceFailed,
    HostedServiceStarted,
    HostedServiceStopped,
    JobCompleted,
    JobFailed,
    JobSkipped,
    JobStarted,
    LifecycleEvent,
    LifecycleStateChanged,
    RequestComplete,
    RequestFinished,
    RequestReceived,
    RequestRouted,
    ShutdownBegin,
    SignalBus,
    StartupBegin,
    StartupComplete,
    WebSocketClosed,
    WebSocketConnected,
    WebSocketMessageHandled,
)
from .sse import (
    EventStream,
    ServerSentEvent,
    format_sse_event,
    last_event_id,
)
from ._stream_shutdown import StreamShutdown
from .streaming import (
    Stream,
    StreamReader,
    StreamingResponse,
)
from ._http._early_hints import Link, early_hints
from .responses import Accepted, Created, NoContent, Ok, Status
from .types import (
    AppState,
    CallHandler,
    CallNext,
    ClientInfo,
    ContentConfig,
    DebugConfig,
    Discriminated,
    FormData,
    MultipartConfig,
    ExecutionContext,
    GuardProtocol,
    Headers,
    InterceptorProtocol,
    MiddlewareProtocol,
    MutableHeaders,
    Request,
    Response,
    Scope,
    ServerInfo,
    State,
)
from .validation import ValidationIssue, ValidationPolicy, validation_config

if TYPE_CHECKING:
    # Loaded on first use (see ``_LAZY`` below); spelled out here for type checkers and IDEs.
    from . import docs, reflect  # noqa: F401

    __version__: str
    from .commands import CommandContext, CommandResult, Opt, command
    from .asyncapi import AsyncAPIConfig
    from .socketio import (
        SocketIOConnection,
        SocketIOProtocol,
        on_socketio_event,
        socketio_controller,
    )
    from .websockets import (
        BroadcastGroup,
        InboundFrame,
        JsonEnvelopeProtocol,
        RawTextProtocol,
        WebSocket,
        WebSocketDisconnect,
        WebSocketError,
        WebSocketRouteNotFoundError,
        WebSocketValidationError,
        WsConcurrency,
        WsLimits,
        WsShutdown,
        WsProtocol,
        WsReply,
        emits,
        on_connect,
        on_disconnect,
        on_error,
        on_message,
        ws_controller,
    )
    from .reflect import (
        # context types
        WsConnectionContext,
        WsMessageContext,
        WsUpgradeRequest,
        # cross-cutting readers
        reflect_guards,
        reflect_interceptors,
        reflect_middlewares,
        reflect_all,
        ReflectedMeta,
        # static class readers
        reflect_controller,
        reflect_module,
        reflect_injectable,
        reflect_ws_controller,
        reflect_routes,
        reflect_ws_messages,
        reflect_exception_handlers,
        get_controller_metadata,
        get_module_metadata,
        # user metadata + encoder
        reflect_user_metadata,
        reflect_encoder,
        # app-level readers
        AppManifest,
        describe_app,
        get_all_routes,
        get_all_ws_gateways,
        get_route_metadata,
        # result types
        ReflectedResponse,
        ReflectedRoute,
        ReflectedWsMessage,
        ReflectedController,
        ReflectedModule,
        ReflectedWsGateway,
        ReflectedError,
        # error catalog
        error_catalog,
    )
    from ._staticfiles import StaticFilesModule
    from .plugins import AppBuilder, AppOptions, ConfigurableModule, LaurenPlugin, ModuleParts
    from .http_caching import FileResponse, IfMatch, cache_control, etag, require_if_match
    from .health import HealthModule
    from .pagination import (
        CursorPage,
        CursorPagination,
        OffsetPagination,
        Page,
        PageNumberPagination,
        PaginationConfig,
        paginate_sequence,
    )
    from .config import ConfigModule, Secret
    from .scheduling import (
        CronExpression,
        JobContext,
        ScheduleModule,
        SchedulerLock,
        SchedulerRegistry,
        ServiceContext,
        cron,
        hosted_service,
        interval,
        run_once,
    )
    from .cache import Cache, CacheModule, cache_response, idempotent
    from .channels import (
        ChannelMessage,
        Channels,
        ChannelsModule,
        HistoryConfig,
        InMemoryPubSub,
        Presence,
        PresenceConfig,
        PubSub,
        TopicPolicy,
    )
    from .stores import Lock, MemoryStore, Store, StoreRegistry, StoresModule
    from .sessions import (
        InMemoryRevocationStore,
        InMemorySessionStore,
        RevocationStore,
        Session,
        SessionConfig,
        SessionSerializer,
        SessionStore,
        SignedCookieSessionStore,
    )
    from .urls import URL, ProxyConfig, UrlBuilder, UrlSigningConfig, ValidSignature
    from .versioning import VERSION_NEUTRAL, ApiVersion, Deprecation, Versioning, deprecated, version

__all__ = [
    # background tasks
    "BackgroundTasks",
    "TaskHandle",
    # request deadlines & client disconnects
    "Deadline",
    "BackgroundTaskStarted",
    "BackgroundTaskComplete",
    "BackgroundTaskFailed",
    # application events (the rest lives in lauren.events)
    "EventBus",
    "EventPublisher",
    "on_event",
    "EventContext",
    "EmitResult",
    "EventHandlerFailed",
    # app
    "Lauren",
    "LaurenApp",
    "OpenAPIConfig",
    "AsyncAPIConfig",
    "LaurenFactory",
    # plugins, shared application options and configurable modules (lauren.plugins)
    "AppBuilder",
    "AppOptions",
    "ConfigurableModule",
    "LaurenPlugin",
    "ModuleParts",
    "DIContainer",
    "OperationScope",
    # lifecycle state and health probes (the rest lives in lauren.health)
    "AppLifecycleState",
    "LifecycleStateChanged",
    "HealthChanged",
    "HealthModule",
    "ApplicationContext",
    # DI-aware commands (the rest lives in lauren.commands)
    "command",
    "Opt",
    "CommandContext",
    "CommandResult",
    # Custom providers (NestJS-style)
    "Token",
    "Inject",
    "OptionalDep",
    # Advanced DI: dynamic resolution, deferred / per-call / keyed injection
    "ModuleRef",
    "Lazy",
    "Factory",
    "Keyed",
    "use_value",
    "use_class",
    "use_factory",
    "use_existing",
    "RequestArena",
    "RequestAllocation",
    "JSONEncoder",
    "StdlibJSONEncoder",
    "OrjsonEncoder",
    "MsgspecEncoder",
    "PydanticEncoder",
    "auto_encoder",
    # body codecs & content negotiation
    "Codec",
    "JsonCodec",
    "MsgpackCodec",
    "serialization",
    "docs",
    "logging",
    "signals",
    "Router",
    "RouteEntry",
    "RoutingConfig",
    "PathConverter",
    "RouterModule",
    "Route",
    # decorators
    "route",
    "any_method",
    "controller",
    "module",
    "injectable",
    "middleware",
    "interceptor",
    "use_encoder",
    "use_interceptors",
    "get",
    "post",
    "put",
    "delete",
    "patch",
    "head",
    "options",
    "post_construct",
    "pre_destruct",
    "use_middlewares",
    "use_guards",
    "exception_handler",
    "use_exception_handlers",
    "set_metadata",
    "PUBLIC_METADATA_KEY",
    "MetadataKey",
    "MetadataSetKey",
    "StateKey",
    "compose",
    "provides_state",
    "reject_bare_usage",
    "propagate_metadata",
    "openapi_security",
    "OpenAPISecurityMeta",
    # responses
    "Ok",
    "Created",
    "Accepted",
    "NoContent",
    "Status",
    "raises",
    # static files
    "StaticFilesModule",
    # HTTP caching, conditional requests and file delivery (lauren.http_caching)
    "cache_control",
    "etag",
    "require_if_match",
    "IfMatch",
    "FileResponse",
    # 103 Early Hints
    "Link",
    "early_hints",
    # pagination (lauren.pagination)
    "OffsetPagination",
    "PageNumberPagination",
    "CursorPagination",
    "PaginationConfig",
    "Page",
    "CursorPage",
    "paginate_sequence",
    # named routes, URL generation, trusted proxies, signed URLs (lauren.urls)
    "URL",
    "UrlBuilder",
    "VERSION_NEUTRAL",
    "ApiVersion",
    "Deprecation",
    "Versioning",
    "deprecated",
    "version",
    "ProxyConfig",
    "UrlSigningConfig",
    "ValidSignature",
    # typed configuration (the rest lives in lauren.config)
    "ConfigModule",
    "Secret",
    # hosted services & scheduling (the rest lives in lauren.scheduling)
    "hosted_service",
    "interval",
    "cron",
    "run_once",
    "ScheduleModule",
    "SchedulerRegistry",
    "JobContext",
    "ServiceContext",
    "CronExpression",
    "SchedulerLock",
    "HostedServiceStarted",
    "HostedServiceStopped",
    "HostedServiceFailed",
    "JobStarted",
    "JobCompleted",
    "JobFailed",
    "JobSkipped",
    # stores & caching (the rest lives in lauren.stores / lauren.cache)
    "Store",
    "MemoryStore",
    "StoresModule",
    "StoreRegistry",
    "Lock",
    "Cache",
    "CacheModule",
    "cache_response",
    "idempotent",
    # real-time channels (backend protocols and stores live in lauren.channels)
    "Channels",
    "ChannelsModule",
    "ChannelMessage",
    "HistoryConfig",
    "InMemoryPubSub",
    "Presence",
    "PresenceConfig",
    "PubSub",
    "TopicPolicy",
    # sessions
    "Session",
    "SessionConfig",
    "SessionStore",
    "InMemorySessionStore",
    "SignedCookieSessionStore",
    "SessionSerializer",
    "RevocationStore",
    "InMemoryRevocationStore",
    # types
    "Scope",
    "State",
    "AppState",
    "Request",
    "Response",
    "Headers",
    "MutableHeaders",
    "ClientInfo",
    "ServerInfo",
    "ContentConfig",
    "DebugConfig",
    "ValidationPolicy",
    "ValidationIssue",
    "validation_config",
    "CallNext",
    "CallHandler",
    "MiddlewareProtocol",
    "GuardProtocol",
    "InterceptorProtocol",
    "ExecutionContext",
    # discriminated unions
    "Discriminated",
    # extractors
    "Path",
    "HostParam",
    "Query",
    "Header",
    "Cookie",
    "Json",
    "MergePatch",
    "Form",
    "FormField",
    "UploadField",
    "FormData",
    "MultipartConfig",
    "Bytes",
    "ByteStream",
    "UploadFile",
    "LifecycleEvent",
    "StartupBegin",
    "StartupComplete",
    "RequestReceived",
    "RequestComplete",
    "RequestRouted",
    "RequestFinished",
    "WebSocketConnected",
    "WebSocketMessageHandled",
    "WebSocketClosed",
    "ShutdownBegin",
    "SignalBus",
    # request context & observability (lauren.observability)
    "RequestContext",
    "ObservabilityConfig",
    "TraceContext",
    "current_context",
    "require_context",
    "Depends",
    "ExtractionMarker",
    "StateExtractor",
    "FieldDescriptor",
    "PathField",
    "QueryField",
    "HeaderField",
    "CookieField",
    "pipe",
    "Pipe",
    "PipeContext",
    "PipeMeta",
    "PIPE_META",
    "is_pipe",
    # streaming
    "Stream",
    "StreamReader",
    "StreamingResponse",
    # server-sent events
    "EventStream",
    "StreamShutdown",
    "ServerSentEvent",
    "format_sse_event",
    "last_event_id",
    # websockets
    "ws_controller",
    "on_connect",
    "on_disconnect",
    "on_message",
    "on_error",
    "WebSocket",
    "emits",
    "WsReply",
    "WsConcurrency",
    "WsLimits",
    "WsShutdown",
    "WsProtocol",
    "InboundFrame",
    "JsonEnvelopeProtocol",
    "RawTextProtocol",
    # reflect — context types
    "WsConnectionContext",
    "WsMessageContext",
    "WsUpgradeRequest",
    # reflect — cross-cutting readers
    "reflect_guards",
    "reflect_interceptors",
    "reflect_middlewares",
    "reflect_all",
    "ReflectedMeta",
    # reflect — static class readers
    "reflect_controller",
    "reflect_module",
    "reflect_injectable",
    "reflect_ws_controller",
    "reflect_routes",
    "reflect_ws_messages",
    "reflect_exception_handlers",
    "get_controller_metadata",
    "get_module_metadata",
    # reflect — user metadata + encoder
    "reflect_user_metadata",
    "reflect_encoder",
    # reflect — app-level readers
    "AppManifest",
    "describe_app",
    "get_all_routes",
    "get_all_ws_gateways",
    "get_route_metadata",
    # reflect — result types
    "ReflectedRoute",
    "ReflectedResponse",
    "ReflectedWsMessage",
    "ReflectedController",
    "ReflectedModule",
    "ReflectedWsGateway",
    "ReflectedError",
    # reflect — error catalog
    "error_catalog",
    "BroadcastGroup",
    "WebSocketError",
    "WebSocketDisconnect",
    "WebSocketValidationError",
    "WebSocketRouteNotFoundError",
    # socket.io adapter
    "SocketIOConnection",
    "SocketIOProtocol",
    "socketio_controller",
    "on_socketio_event",
    # errors
    "LaurenError",
    "StartupError",
    "HTTPError",
    "LifecycleError",
    "RouterConflictError",
    "CircularDependencyError",
    "CircularModuleError",
    "DecoratorUsageError",
    "MissingProviderError",
    "ProtocolAmbiguityError",
    "ModuleExportViolation",
    "LifecycleConfigError",
    "MetadataInheritanceError",
    "DuplicateBindingError",
    "UnresolvableParameterError",
    "DIScopeViolationError",
    "MiddlewareConfigError",
    "MiddlewareOptionError",
    "GuardConfigError",
    "InterceptorConfigError",
    "ExceptionHandlerConfigError",
    "SessionConfigError",
    "SessionUnavailableError",
    "ConfigValidationError",
    "OpenAPISchemaError",
    "ExtractorError",
    "ExtractorFieldError",
    "BadRequestError",
    "NotFoundError",
    "RouteNotFoundError",
    "MethodNotAllowedError",
    "NotAcceptableError",
    "ConflictError",
    "GoneError",
    "PreconditionFailedError",
    "RequestBodyTooLarge",
    "UnsupportedMediaTypeError",
    "PreconditionRequiredError",
    "TooManyRequestsError",
    "ServiceUnavailableError",
    "RequestTimeoutError",
    "UnauthorizedError",
    "ForbiddenError",
    "MissingStateError",
    "StateTypeError",
    "LifecycleViolationError",
    "DestructError",
    "DestructTimeoutError",
    "DrainTimeoutError",
]

#: Subsystem module -> the public names it provides. ``import lauren`` leaves these modules
#: alone; the first access to one of the names (or a direct import) loads the module.
_LAZY_MODULES: dict[str, str] = {
    "_staticfiles": "StaticFilesModule",
    "asyncapi": "AsyncAPIConfig",
    "cache": "Cache CacheModule cache_response idempotent",
    "channels": (
        "ChannelMessage Channels ChannelsModule HistoryConfig InMemoryPubSub Presence "
        "PresenceConfig PubSub TopicPolicy"
    ),
    "commands": "CommandContext CommandResult Opt command",
    "config": "ConfigModule Secret",
    "health": "HealthModule",
    "http_caching": "FileResponse IfMatch cache_control etag require_if_match",
    "pagination": (
        "CursorPage CursorPagination OffsetPagination Page PageNumberPagination PaginationConfig "
        "paginate_sequence"
    ),
    "plugins": "AppBuilder AppOptions ConfigurableModule LaurenPlugin ModuleParts",
    "reflect": (
        "AppManifest ReflectedController ReflectedError ReflectedMeta ReflectedModule "
        "ReflectedResponse ReflectedRoute ReflectedWsGateway ReflectedWsMessage WsConnectionContext "
        "WsMessageContext WsUpgradeRequest describe_app error_catalog get_all_routes "
        "get_all_ws_gateways get_controller_metadata get_module_metadata get_route_metadata "
        "reflect_all reflect_controller reflect_encoder reflect_exception_handlers reflect_guards "
        "reflect_injectable reflect_interceptors reflect_middlewares reflect_module reflect_routes "
        "reflect_user_metadata reflect_ws_controller reflect_ws_messages"
    ),
    "scheduling": (
        "CronExpression JobContext ScheduleModule SchedulerLock SchedulerRegistry ServiceContext "
        "cron hosted_service interval run_once"
    ),
    "sessions": (
        "InMemoryRevocationStore InMemorySessionStore RevocationStore Session SessionConfig "
        "SessionSerializer SessionStore SignedCookieSessionStore"
    ),
    "socketio": "SocketIOConnection SocketIOProtocol on_socketio_event socketio_controller",
    "stores": "Lock MemoryStore Store StoreRegistry StoresModule",
    "urls": "ProxyConfig URL UrlBuilder UrlSigningConfig ValidSignature",
    "versioning": "ApiVersion Deprecation VERSION_NEUTRAL Versioning deprecated version",
    "websockets": (
        "BroadcastGroup InboundFrame JsonEnvelopeProtocol RawTextProtocol WebSocket "
        "WebSocketDisconnect WebSocketError WebSocketRouteNotFoundError WebSocketValidationError "
        "WsConcurrency WsLimits WsShutdown WsProtocol WsReply emits on_connect on_disconnect on_error "
        "on_message ws_controller"
    ),
}
_LAZY: dict[str, str] = {name: module for module, names in _LAZY_MODULES.items() for name in names.split()}

#: Submodules that are attributes of the package without having been imported by the user.
_SUBMODULES = frozenset(
    (
        "_cache _channels _health _plugins _scheduling _signing _socketio _staticfiles _stores "
        "_ws_runtime _wsproto cache channels commands config docs health http_caching pagination "
        "plugins reflect scheduling sessions socketio stores urls versioning webhooks websockets"
    ).split()
)


def _package_version() -> str:
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version("lauren")
    except PackageNotFoundError:  # editable install without a tag
        return "0.0.0+unknown"


def __getattr__(name: str) -> Any:
    """Load an optional subsystem on first use (PEP 562)."""
    from importlib import import_module

    value: Any
    if name in _LAZY:
        value = getattr(import_module(f"{__name__}.{_LAZY[name]}"), name)
    elif name in _SUBMODULES:
        return import_module(f"{__name__}.{name}")  # the import system binds the attribute
    elif name == "__version__":
        value = _package_version()
    else:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    # Threads racing here store the same object: the import system runs a module body once.
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted({*globals(), *_LAZY, *_SUBMODULES, "__version__"})

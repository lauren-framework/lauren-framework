"""Decorators — the declarative surface of lauren."""

from __future__ import annotations

import copy
import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Callable, ForwardRef, TypeVar

from ._deadline import UNSET_TIMEOUT, is_valid_timeout
from ._di import INJECTABLE_META, InjectableMeta
from ._urls._names import check_name, name_problem
from .exceptions import (
    DecoratorUsageError,
    ExceptionHandlerConfigError,
    GuardConfigError,
    InterceptorConfigError,
    LaurenError,
    LifecycleConfigError,
    MiddlewareConfigError,
)
from ._metadata import (
    COMPOSED_META,
    METADATA_KEYS,
    PROVIDES_STATE_META,
    MetadataKey,
    MetadataSetKey,
    StateKey,
    compose,
    propagate_user_metadata,
    provides_state,
    reject_bare_usage,
    stack_metadata,
)
from .types import Scope


def _describe(obj: Any) -> str:
    """Return a short human-readable description of an arbitrary value.

    Used in error messages where the value is expected to be a class but
    might be a stray scalar; falling back through ``__name__`` / ``repr``
    keeps the message readable for every input type.
    """
    name = getattr(obj, "__name__", None)
    if name is not None:
        return str(name)
    return repr(obj)


#: Private alias kept for the framework's own decorators (public: :func:`reject_bare_usage`).
_reject_bare_usage = reject_bare_usage


F = TypeVar("F", bound=Callable[..., Any])
C = TypeVar("C", bound=type)
_T = TypeVar("_T")

# Marker attributes (placed on classes / functions).
CONTROLLER_META = "__lauren_controller__"
MODULE_META = "__lauren_module__"
ROUTE_META = "__lauren_route__"
MIDDLEWARE_META = "__lauren_middleware__"
USE_MIDDLEWARES = "__lauren_use_middlewares__"
USE_GUARDS = "__lauren_use_guards__"
USE_EXCEPTION_HANDLERS = "__lauren_use_exception_handlers__"
EXCEPTION_HANDLER_META = "__lauren_exception_handler__"
SET_METADATA = "__lauren_metadata__"
POST_CONSTRUCT = "__lauren_post_construct__"
PRE_DESTRUCT = "__lauren_pre_destruct__"
OPENAPI_SECURITY_META = "__lauren_openapi_security__"
INTERCEPTOR_META = "__lauren_interceptor__"
USE_INTERCEPTORS = "__lauren_use_interceptors__"
USE_ENCODER = "__lauren_use_encoder__"
RAISES_META = "__lauren_raises__"
CACHE_CONTROL_META = "__lauren_cache_control__"
ETAG_META = "__lauren_etag__"
REQUIRE_IF_MATCH_META = "__lauren_require_if_match__"
# Markers of optional subsystems that the core has to recognise without importing them.
WS_CONTROLLER_META = "__lauren_ws_controller__"
#: Holds a ``lauren._cache._policy.CachePolicy`` on a handler function.
CACHE_RESPONSE_META = "__lauren_cache_response__"
#: Holds a ``lauren._cache._policy.IdempotencyPolicy`` on a handler function.
IDEMPOTENT_META = "__lauren_idempotent__"

#: Well-known ``@set_metadata`` key marking a route or controller as public.
#: Guards that honour it (``ctx.get_metadata(PUBLIC_METADATA_KEY, False)``)
#: let the request through; the framework never skips a guard on its own.
#: Lauren sets it on the ``lauren.health`` probe routes.
PUBLIC_METADATA_KEY = "lauren.public"


# ---------------------------------------------------------------------------
# @injectable
# ---------------------------------------------------------------------------


def injectable(
    *args: Any,
    scope: Scope = Scope.SINGLETON,
    provides: list[type] | None = None,
    multi: bool = False,
    key: str | None = None,
) -> Callable[[_T], _T]:
    """Mark a class or function as a DI provider.

    **Class form**::

        @injectable()
        class UserRepo:
            sess: Depends[make_session]   # class-body field injection
            def __init__(self, cfg: ConfigService): ...

    **Function form** — the decorated function is the factory; its return
    value is the dependency. The function's own parameters are resolved
    through DI exactly like a class constructor's::

        @injectable()
        def make_session(cfg: ConfigService) -> AsyncSessionmaker:
            return AsyncSessionmaker(cfg.db_url)

    Other consumers depend on the function by referencing it directly
    (``Depends[make_session]`` or an annotated ``sess: Depends[make_session]``
    field).

    **Keyed providers** — ``key="stripe"`` binds the provider under
    ``(token, "stripe")`` for every ``provides`` token *instead of* the bare
    token, so several implementations of one token coexist. Consumers pick one
    with ``Annotated[PaymentProcessor, Keyed("stripe")]`` or collect them all
    with ``dict[str, PaymentProcessor]``::

        @injectable(provides=[PaymentProcessor], key="stripe")
        class StripeProcessor: ...

    Must be invoked with parentheses: ``@injectable()`` or
    ``@injectable(scope=Scope.REQUEST)``. The bare form ``@injectable``
    is rejected because it hides intent and would quietly bind the
    decorated object as a positional configuration argument.
    """
    if args:
        _reject_bare_usage("injectable", args[0])
    if key is not None:
        if not isinstance(key, str) or not key:
            raise DecoratorUsageError(
                f"@injectable(key=...) needs a non-empty string; got {key!r}.",
                detail={"decorator": "injectable", "reason": "invalid_key", "key": repr(key)},
            )
        if not provides:
            raise DecoratorUsageError(
                f"@injectable(key={key!r}) needs provides=[Token]: the key names a binding of that token, "
                'e.g. @injectable(provides=[PaymentProcessor], key="stripe").',
                detail={"decorator": "injectable", "reason": "key_without_provides"},
            )
        if multi:
            raise DecoratorUsageError(
                "@injectable(key=...) and multi=True cannot be combined; collect keyed providers with "
                "dict[str, T] and multi-bound ones with list[T].",
                detail={"decorator": "injectable", "reason": "key_with_multi"},
            )

    def decorator(target: _T) -> _T:
        meta = InjectableMeta(
            scope=scope,
            provides=tuple(provides or []),
            multi=multi,
            key=key,
        )
        # Functions don't have a ``__dict__`` the same way classes do
        # (Python allows attribute assignment on plain functions), so
        # setattr works uniformly for both paths.
        try:
            setattr(target, INJECTABLE_META, meta)
        except (AttributeError, TypeError) as exc:  # pragma: no cover
            raise DecoratorUsageError(f"@injectable cannot attach metadata to {target!r}") from exc
        return target

    return decorator


# ---------------------------------------------------------------------------
# @module
# ---------------------------------------------------------------------------


class ModuleMeta:
    def __init__(
        self,
        *,
        controllers: list[type] | None = None,
        providers: list[type] | None = None,
        imports: list[type | ForwardRef | str] | None = None,
        exports: list[type] | None = None,
        host: str | None = None,
        name: str | None = None,
        prefix: str = "",
        guards: Iterable[type | None] | None = None,
        interceptors: Iterable[type | None] | None = None,
        middlewares: Iterable[type | None] | None = None,
        exception_handlers: Iterable[Any] | None = None,
        tags: Iterable[str] | None = None,
        metadata: Mapping[str, Any] | None = None,
        on_disconnect: str | None = None,
        timeout: Any = UNSET_TIMEOUT,
        is_global: bool = False,
        version: Any = None,
    ) -> None:
        self.controllers = tuple(controllers or [])
        #: ``version=`` as declared; routes read the class's ``@version`` storage.
        self.version = version
        self.providers = tuple(providers or [])
        # imports may contain ForwardRef/str entries that are resolved lazily
        # during ModuleGraph.compile() once all modules are loaded.
        self.imports: tuple[type | ForwardRef | str, ...] = tuple(imports or [])
        self.exports = tuple(exports or [])
        #: Host pattern for the module's own controllers / gateways that set none.
        self.host = host
        #: Namespace prefixed to the explicit route names of the module's controllers.
        self.name = name
        #: URL prefix of the module's own controllers and gateways (``""`` or ``"/admin"``).
        self.prefix = prefix
        #: Module-level policy classes: they apply to every route of the module's own controllers.
        self.guards: tuple[type, ...] = tuple(g for g in guards or () if g is not None)
        self.interceptors: tuple[type, ...] = tuple(i for i in interceptors or () if i is not None)
        self.middlewares: tuple[type, ...] = tuple(m for m in middlewares or () if m is not None)
        self.exception_handlers: tuple[Any, ...] = tuple(h for h in exception_handlers or () if h is not None)
        #: OpenAPI tags of routes whose route and controller declare none.
        self.tags: tuple[str, ...] = tuple(tags or ())
        #: ``metadata=`` as declared (name -> value). The values routes read live in the
        #: module class's own ``@set_metadata`` storage (``@Key(...)`` on the class adds to it).
        self.metadata: dict[str, Any] = dict(metadata or {})
        #: Default ``on_disconnect`` / ``timeout`` of the module's routes (``None`` / unset: inherit).
        self.on_disconnect = on_disconnect
        self.timeout = timeout
        #: Whether the module's exports are visible to every module without an import.
        self.is_global = is_global


def _check_module_path(decorator: str, target: Any, value: Any, *, option: str = "prefix") -> str:
    """Validate a module ``prefix=`` (or a routing-tree ``Route`` path).

    ``""`` or a path starting with ``/``; ``{param}`` segments are fine, a
    wildcard is not (it must be the last segment of a *full* route path).
    """
    from ._routing._converters import TemplateError, parse_template

    target_name = getattr(target, "__qualname__", None) or _describe(target)
    where = f"@{decorator}(...) on {target_name}" if decorator == "module" else f"{decorator}(...)"

    def fail(message: str, reason: str) -> DecoratorUsageError:
        return DecoratorUsageError(
            f"{where}: {message}",
            detail={"decorator": decorator, "target": target_name, "option": option, "reason": reason},
        )

    if not isinstance(value, str):
        raise fail(
            f"{option} must be a string such as '/admin', got {type(value).__name__}", "invalid_prefix"
        )
    if value and not value.startswith("/"):
        raise fail(
            f"{option} {value!r} must be empty or start with '/' (did you mean '/{value.strip('/')}'?)",
            "invalid_prefix",
        )
    try:
        segments = parse_template(value, None, keep_trailing_slash=True, strict_names=False)
    except TemplateError as exc:
        raise fail(f"{option} {value!r} is not a valid path template: {exc}", exc.reason) from None
    if any(segment.kind == "wildcard" for segment in segments):
        raise fail(
            f"{option} {value!r} may not contain a wildcard ({{*name}} or {{name:path}}): "
            "a wildcard must be the last segment of a full route path",
            "wildcard_in_prefix",
        )
    return value


def _policy_entries(option: str, values: Any) -> tuple[Any, ...]:
    """The entries of a module-level policy list, ``None`` dropped (a lone class is a mistake)."""
    if values is None:
        return ()
    if isinstance(values, (str, bytes, type)) or not isinstance(values, Iterable):
        error: type[LaurenError] = {
            "guards": GuardConfigError,
            "interceptors": InterceptorConfigError,
            "middlewares": MiddlewareConfigError,
        }.get(option, ExceptionHandlerConfigError)
        raise error(
            f"@module({option}=...) expects a list of classes, got {values!r}; "
            f"write @module({option}=[{_describe(values)}]).",
            detail={"decorator": "module", "option": option, "reason": f"invalid_{option}"},
        )
    return tuple(v for v in values if v is not None)


def module(
    *args: Any,
    controllers: list[type] | None = None,
    providers: list[type] | None = None,
    imports: list[type | ForwardRef | str] | None = None,
    exports: list[type] | None = None,
    host: str | None = None,
    name: str | None = None,
    prefix: str = "",
    guards: Iterable[type | None] | None = None,
    interceptors: Iterable[type | None] | None = None,
    middlewares: Iterable[type | None] | None = None,
    exception_handlers: Iterable[Any] | None = None,
    tags: Iterable[str] | None = None,
    metadata: Mapping[str, Any] | None = None,
    on_disconnect: str | None = None,
    timeout: float | None = UNSET_TIMEOUT,
    is_global: bool = False,
    version: Any = None,
) -> Callable[[C], C]:
    """Declare a module boundary.

    Must be invoked with parentheses: ``@module()`` at minimum. The bare
    form ``@module`` is rejected because it is ambiguous (Python would
    pass the decorated class where configuration is expected).

    ``host`` (e.g. ``"{tenant}.example.com"``) routes the module's own
    controllers and WebSocket gateways by the request's ``Host`` header,
    unless a controller declares its own ``host=``; it does not apply to
    imported modules.
    ``name`` (dot-separated identifiers) namespaces the explicit route names
    of the module's controllers: ``@module(name="accounts")`` +
    ``@controller(name="users")`` + ``@get(name="show")`` is
    ``"accounts.users.show"``.

    The routing section makes a module own its URL namespace and policy stack
    (``docs/guides/module-routing.md``):

    * ``prefix`` (``""`` or ``"/admin"``; ``{param}`` segments are fine, a
      wildcard is not) prefixes every HTTP route and WebSocket gateway of the
      module's **own** ``controllers=[...]``. The effective path is
      ``global_prefix + routing-tree path + module prefix + controller prefix
      + route path``.
    * ``guards``, ``interceptors``, ``middlewares`` and ``exception_handlers``
      take what ``@use_guards`` / ``@use_interceptors`` / ``@use_middlewares`` /
      ``@use_exception_handlers`` take (validated the same way, ``None`` entries
      dropped) and apply to every route of those controllers, **outside** the
      controller's and the route's own policies. They accumulate; a module
      policy never replaces a controller's. Middlewares and exception handlers
      apply to HTTP routes only.
    * ``tags`` are the OpenAPI tags of routes whose route and controller declare
      none; ``metadata`` is a mapping of ``@set_metadata`` defaults (a
      controller's or route's value wins).
    * ``on_disconnect`` / ``timeout`` are the module's defaults for what a client
      disconnect does and how long its routes may run (a controller's or route's
      own value wins, then the app's).

    The routing section is read from the module's own class: a subclass of a
    prefixed module is not a module until re-decorated and never inherits the
    prefix. ``@cache_control(...)``, ``@etag(...)`` and ``@require_if_match()``
    placed on the module class are the default caching policy of its routes.
    ``is_global=True`` makes the module's **exports** (never its private
    providers) visible to every module without an import — for infrastructure
    such as configuration or logging. The module must still be reachable from
    the root graph (imported once, or added by a plugin); two global modules
    exporting one token raise the usual ambiguity error.
    ``version`` (``"2"``, a list of versions or ``VERSION_NEUTRAL``) is the API
    version of the module's own routes that declare none, like ``@version(...)``
    on the module class; it needs ``versioning=`` on the factory.
    """
    if args:
        _reject_bare_usage("module", args[0])
    if host is not None:
        _check_host("module", host)
    # The same checks the ``use_*`` decorators run, at decoration time.
    module_guards = _checked_guards(_policy_entries("guards", guards))
    module_interceptors = _checked_interceptors(_policy_entries("interceptors", interceptors))
    module_middlewares = _checked_middlewares(_policy_entries("middlewares", middlewares))
    module_handlers = _checked_exception_handlers(_policy_entries("exception_handlers", exception_handlers))
    if not isinstance(is_global, bool):
        raise DecoratorUsageError(
            f"@module(is_global=...) expects a bool, got {is_global!r}",
            detail={"decorator": "module", "reason": "invalid_is_global", "got": repr(is_global)},
        )

    def decorator(cls: C) -> C:
        checked_prefix = _check_module_path("module", cls, prefix)
        module_tags = _checked_tags(cls, tags)
        if metadata is not None and (
            not isinstance(metadata, Mapping)
            or any(not isinstance(key, (str, MetadataKey, MetadataSetKey)) for key in metadata)
        ):
            raise DecoratorUsageError(
                f"@module(metadata=...) on {cls.__qualname__}: expected a mapping of string "
                f"(or typed MetadataKey) keys to values, got {metadata!r}",
                detail={
                    "decorator": "module",
                    "target": cls.__qualname__,
                    "option": "metadata",
                    "reason": "invalid_metadata",
                },
            )
        lifetime = _validate_route_options(
            "module", cls, {"on_disconnect": on_disconnect, "timeout": timeout}
        )
        declared: dict[str, Any] = {}
        for key, value in (metadata or {}).items():
            # The module class's own ``@set_metadata`` storage is what routes read, so
            # ``metadata={...}`` and ``@Key(...)`` / ``@set_metadata`` on the class stack alike.
            set_metadata(key, value)(cls)
            declared[key if isinstance(key, str) else key.name] = value
        setattr(
            cls,
            MODULE_META,
            ModuleMeta(
                controllers=controllers,
                providers=providers,
                imports=imports,
                exports=exports,
                host=host,
                name=check_name(name, decorator="module", target=cls),
                prefix=checked_prefix,
                guards=module_guards,
                interceptors=module_interceptors,
                middlewares=module_middlewares,
                exception_handlers=module_handlers,
                tags=module_tags,
                metadata=declared,
                **lifetime,
                is_global=is_global,
                version=version,
            ),
        )
        if version is not None:
            from .versioning import version as declare_version

            declare_version(*(version if isinstance(version, (list, tuple)) else (version,)))(cls)
        return cls

    return decorator


def _checked_tags(target: Any, tags: Any) -> tuple[str, ...]:
    """``@module(tags=[...])``: a list of non-empty strings."""
    if tags is None:
        return ()
    target_name = getattr(target, "__qualname__", None) or _describe(target)
    items = tuple(tags) if isinstance(tags, Iterable) and not isinstance(tags, (str, bytes)) else None
    if items is None or any(not isinstance(tag, str) or not tag for tag in items):
        raise DecoratorUsageError(
            f"@module(tags=...) on {target_name}: expected a list of non-empty strings, got {tags!r}",
            detail={"decorator": "module", "target": target_name, "option": "tags", "reason": "invalid_tags"},
        )
    return items


# ---------------------------------------------------------------------------
# @controller + HTTP verb decorators
# ---------------------------------------------------------------------------


class ControllerMeta:
    def __init__(
        self,
        *,
        prefix: str = "",
        tags: list[str] | None = None,
        summary: str | None = None,
        description: str | None = None,
        deprecated: bool = False,
        include_in_schema: bool = True,
        security: list[dict[str, Any]] | None = None,
        consumes: tuple[str, ...] | None = None,
        produces: tuple[str, ...] | None = None,
        max_body_size: int | None = None,
        on_disconnect: str | None = None,
        timeout: Any = UNSET_TIMEOUT,
        host: str | None = None,
        name: str | None = None,
    ) -> None:
        self.prefix = prefix
        self.tags = tuple(tags or [])
        self.summary = summary
        self.description = description
        self.deprecated = deprecated
        self.include_in_schema = include_in_schema
        self.security = tuple(security or [])
        #: Default ``consumes`` / ``produces`` / ``max_body_size`` of the controller's routes.
        self.consumes = consumes
        self.produces = produces
        self.max_body_size = max_body_size
        #: Default ``on_disconnect`` / ``timeout`` of the controller's routes
        #: (``None`` / unset: inherit; ``timeout=None``: no time budget).
        self.on_disconnect = on_disconnect
        self.timeout = timeout

        #: Host pattern (``"{tenant}.example.com"``); ``None`` serves every host.
        self.host = host
        #: Namespace prefixed to the explicit route names of the controller.
        self.name = name


def controller(
    prefix: str = "",
    *,
    tags: list[str] | None = None,
    summary: str | None = None,
    description: str | None = None,
    deprecated: bool = False,
    include_in_schema: bool = True,
    security: list[dict[str, Any]] | None = None,
    consumes: Sequence[str] | str | None = None,
    produces: Sequence[str] | str | None = None,
    max_body_size: int | None = None,
    on_disconnect: str | None = None,
    timeout: float | None = UNSET_TIMEOUT,
    host: str | None = None,
    name: str | None = None,
) -> Callable[[C], C]:
    """Declare a controller class.

    Subclassing does **not** make a class a controller. Every class that
    should be routed must be decorated explicitly::

        @controller("/base")
        class Base: ...

        class NotAController(Base):
            pass  # subclass is *not* a controller unless re-decorated

        @controller("/derived")  # required: explicit opt-in
        class Derived(Base): ...

    A :class:`MetadataInheritanceError` is raised at startup if a class
    appears in a module's ``controllers`` list without its own ``@controller``
    decoration.

    ``@controller`` must always be invoked with parentheses. Writing bare
    ``@controller`` on a class is rejected with :class:`DecoratorUsageError`
    because it would otherwise silently bind the class as the URL prefix.

    ``consumes`` / ``produces`` / ``max_body_size`` are defaults for the
    controller's routes (a route's own value wins); ``consumes`` applies to the
    routes that read a body. They are validated like the route options.

    ``on_disconnect`` (``"continue"`` / ``"cancel"``) and ``timeout`` (seconds, or
    ``None`` to opt out of an app default) are the controller's defaults for what
    happens when the client disconnects and how long a route may run; a route's
    own value wins. See :func:`get` and ``docs/guides/request-deadlines.md``.

    ``host`` (``"admin.example.com"``, ``"{tenant}.example.com"``) restricts
    the controller's routes to requests whose ``Host`` matches; ``{name}``
    labels are read with :class:`~lauren.extractors.HostParam`.
    ``name`` (dot-separated identifiers) namespaces the explicit route names
    of the controller: ``@controller("/users", name="users")`` with
    ``@get("/{id}", name="show")`` is the route ``"users.show"``.
    """
    # ``prefix`` defaults to an empty string, so bare ``@controller`` would
    # pass the decorated class as ``prefix``. Detect and reject.
    if isinstance(prefix, type) or (callable(prefix) and not isinstance(prefix, str)):
        _reject_bare_usage("controller", prefix)
    if host is not None:
        _check_host("controller", host)

    def decorator(cls: C) -> C:
        content_options = _validate_route_options(
            "controller",
            cls,
            {
                "consumes": consumes,
                "produces": produces,
                "max_body_size": max_body_size,
                "on_disconnect": on_disconnect,
                "timeout": timeout,
                "include_in_schema": include_in_schema,
            },
        )

        _check_path("controller", cls, prefix)
        setattr(
            cls,
            CONTROLLER_META,
            ControllerMeta(
                prefix=prefix,
                tags=tags,
                summary=summary,
                description=description,
                deprecated=deprecated,
                security=security,
                **content_options,
                host=host,
                name=check_name(name, decorator="controller", target=cls),
            ),
        )
        # Mark this class as injectable in its OWN __dict__ — never by
        # inheritance. Controllers default to SINGLETON scope.
        if INJECTABLE_META not in cls.__dict__:
            setattr(cls, INJECTABLE_META, InjectableMeta(scope=Scope.SINGLETON))
        return cls

    return decorator


class RouteMeta:
    def __init__(
        self,
        *,
        method: str,
        path: str,
        summary: str | None = None,
        description: str | None = None,
        response_model: type | None = None,
        responses: dict[int, Any] | None = None,
        deprecated: bool = False,
        operation_id: str | None = None,
        include_in_schema: bool = True,
        tags: list[str] | None = None,
        status_code: int | None = None,
        response_validation: str | None = None,
        response_headers: Mapping[str, Any] | None = None,
        openapi_extra: Mapping[str, Any] | None = None,
        examples: Mapping[str, Any] | None = None,
        consumes: tuple[str, ...] | None = None,
        produces: tuple[str, ...] | None = None,
        max_body_size: int | None = None,
        on_disconnect: str | None = None,
        timeout: Any = UNSET_TIMEOUT,
        on_shutdown: str | None = None,
        name: str | None = None,
    ) -> None:
        self.method = method.upper()
        self.path = path
        self.summary = summary
        self.description = description
        self.response_model = response_model
        self.responses = dict(responses or {})
        self.deprecated = deprecated
        self.operation_id = operation_id
        self.include_in_schema = include_in_schema
        self.tags = tuple(tags or [])
        #: Declared success status (``None``: 200, or 204 when the handler returns ``None``).
        self.status_code = status_code
        #: Per-route ``"off"`` / ``"filter"`` / ``"strict"``; ``None`` follows the app.
        self.response_validation = response_validation
        #: Documentation-only response headers: name → description or OpenAPI Header Object.
        self.response_headers: dict[str, Any] = dict(response_headers or {})
        self.openapi_extra = copy.deepcopy(dict(openapi_extra or {}))
        self.examples = copy.deepcopy(dict(examples or {}))
        #: Accepted request media types (``None``: inferred from the body parameters).
        self.consumes = consumes
        #: Response media types, negotiated from ``Accept`` (``None``: controller / app default).
        self.produces = produces
        #: Body size limit in bytes (``None``: controller / app default).
        self.max_body_size = max_body_size
        #: ``"continue"`` / ``"cancel"`` (``None``: controller / app default).
        self.on_disconnect = on_disconnect
        #: Time budget in seconds; ``None``: explicitly none; unset: controller / app default.
        self.timeout = timeout
        #: ``"end"`` / ``"finish"`` for a stream at shutdown (``None``: its media type decides).
        self.on_shutdown = on_shutdown
        #: Route name (``name=``); namespaced by the controller / module names.
        self.name = name


# ---------------------------------------------------------------------------
# Route options — one validation table shared by every verb decorator
# ---------------------------------------------------------------------------

#: The response-contract modes, in increasing strictness.
RESPONSE_VALIDATION_MODES: tuple[str, ...] = ("off", "filter", "strict")
#: ``response_tuples=``: whether a returned ``(body, status)`` tuple sets the status or is data.
RESPONSE_TUPLE_MODES: tuple[str, ...] = ("status", "data")


class _RouteOptionError(Exception):
    """A route-option validator rejected a value (``reason`` lands in ``detail``)."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message


def _check_status_code(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 100 <= value <= 599:
        raise _RouteOptionError(
            "invalid_status_code", f"status_code must be an int between 100 and 599, got {value!r}"
        )
    return value


def _check_response_validation(value: Any) -> str:
    if not isinstance(value, str) or value not in RESPONSE_VALIDATION_MODES:
        raise _RouteOptionError(
            "invalid_response_validation",
            f"response_validation must be one of {', '.join(map(repr, RESPONSE_VALIDATION_MODES))}, "
            f"got {value!r}",
        )
    return value


def _check_response_headers(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise _RouteOptionError(
            "invalid_response_headers",
            f"response_headers must map header names to descriptions, got {type(value).__name__}",
        )
    out: dict[str, Any] = {}
    for name, spec in value.items():
        if not isinstance(name, str) or not name.strip():
            raise _RouteOptionError(
                "invalid_response_headers", f"response_headers keys must be header names, got {name!r}"
            )
        if isinstance(spec, str):
            out[name] = spec
        elif isinstance(spec, Mapping):
            out[name] = dict(spec)
        else:
            raise _RouteOptionError(
                "invalid_response_headers",
                f"response_headers[{name!r}] must be a description string or an OpenAPI Header "
                f"Object (a dict), got {type(spec).__name__}",
            )
    return out


def _check_media_types(value: Any, *, option: str, wildcards: bool) -> tuple[str, ...]:
    from ._codecs._media import normalize_media_range

    entries = (value,) if isinstance(value, str) else value
    if not isinstance(entries, (list, tuple)) or not entries:
        raise _RouteOptionError(
            f"invalid_{option}", f"{option} must be a media type or a non-empty list of them, got {value!r}"
        )
    out: list[str] = []
    for entry in entries:
        try:
            media = normalize_media_range(entry, wildcards=wildcards)
        except ValueError as exc:
            raise _RouteOptionError(f"invalid_{option}", f"{option}: {exc}") from None
        if media not in out:
            out.append(media)
    return tuple(out)


def _check_consumes(value: Any) -> tuple[str, ...]:
    return _check_media_types(value, option="consumes", wildcards=True)


def _check_produces(value: Any) -> tuple[str, ...]:
    return _check_media_types(value, option="produces", wildcards=False)


def _check_max_body_size(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise _RouteOptionError(
            "invalid_max_body_size",
            f"max_body_size must be a positive int (bytes, e.g. 10 * 1024 * 1024), got {value!r}",
        )
    return value


#: What a client that disconnects does to a route's request stage.
ON_DISCONNECT_POLICIES: tuple[str, ...] = ("continue", "cancel")


def _check_on_disconnect(value: Any) -> str:
    if not isinstance(value, str) or value not in ON_DISCONNECT_POLICIES:
        raise _RouteOptionError(
            "invalid_on_disconnect",
            f"on_disconnect must be one of {', '.join(map(repr, ON_DISCONNECT_POLICIES))}, got {value!r}",
        )
    return value


def _check_on_shutdown(value: Any) -> str:
    if value not in ("end", "finish"):
        raise _RouteOptionError(
            "invalid_on_shutdown", f"on_shutdown must be 'end' or 'finish', got {value!r}"
        )
    return str(value)


def _check_timeout(value: Any) -> float:
    if not is_valid_timeout(value):
        raise _RouteOptionError(
            "invalid_timeout",
            f"timeout must be a positive, finite number of seconds (or None for no time budget), got {value!r}",
        )
    return float(value)


#: Methods ``@route(methods=[...])`` accepts (no custom HTTP verbs).
ROUTE_METHODS: frozenset[str] = frozenset({"GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"})


def _check_route_methods(value: Any) -> tuple[str, ...]:
    """Validate and de-duplicate ``@route(methods=...)`` method names at decoration time."""
    if isinstance(value, str) or not isinstance(value, Iterable):
        raise _RouteOptionError("invalid_method", f"methods must be a list of HTTP methods, got {value!r}")
    names: list[str] = []
    for method in value:
        name = method.upper() if isinstance(method, str) else method
        if not isinstance(name, str) or name not in ROUTE_METHODS:
            raise _RouteOptionError(
                "invalid_method",
                f"method {method!r} is not one of {', '.join(sorted(ROUTE_METHODS))} "
                "(use @any_method to accept every method)",
            )
        if name not in names:
            names.append(name)
    if not names:
        raise _RouteOptionError("invalid_method", "methods needs at least one HTTP method")
    return tuple(names)


def _check_route_name(value: Any) -> str:
    problem = name_problem(value)
    if problem is not None:
        raise _RouteOptionError("invalid_route_name", problem)
    return str(value)


def _check_include_in_schema(value: Any) -> bool:
    if type(value) is not bool:
        raise _RouteOptionError("invalid_include_in_schema", "include_in_schema must be a bool")
    return value


def _check_openapi_mapping(value: Any, *, option: str) -> dict[str, Any]:
    if not isinstance(value, Mapping) or any(not isinstance(key, str) or not key for key in value):
        raise _RouteOptionError(f"invalid_{option}", f"{option} must map nonempty names to JSON data")
    try:
        snapshot = copy.deepcopy(dict(value))
        json.dumps(snapshot, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise _RouteOptionError(f"invalid_{option}", f"{option} must contain JSON data: {exc}") from None
    return snapshot


def _check_openapi_extra(value: Any) -> dict[str, Any]:
    return _check_openapi_mapping(value, option="openapi_extra")


def _check_examples(value: Any) -> dict[str, Any]:
    examples = _check_openapi_mapping(value, option="examples")
    return {
        name: entry
        if isinstance(entry, dict)
        and set(entry).intersection({"value", "summary", "description", "externalValue", "$ref"})
        else {"value": entry}
        for name, entry in examples.items()
    }


#: Route-decorator option validators: keyword name → ``validate(value)``.
#:
#: Every verb decorator (``@get`` … ``@options``, and ``Lauren``'s ``@app.get``
#: …) runs its options through :func:`_validate_route_options`, so a bad value
#: fails at decoration time with a :class:`DecoratorUsageError` whose ``detail``
#: is ``{"decorator", "target", "option", "reason"}``. A validator returns the
#: normalised value or raises :class:`_RouteOptionError`; ``None`` means
#: "not set" except for ``@route(methods=...)``, which is required. To add a
#: per-route option: add the keyword to ``_route_decorator``'s factory and to
#: :class:`RouteMeta`, and register its validator here. ``methods`` is a
#: method-list-only option — it is not stored on :class:`RouteMeta`.
_ROUTE_OPTION_VALIDATORS: dict[str, Callable[[Any], Any]] = {
    "status_code": _check_status_code,
    "response_validation": _check_response_validation,
    "response_headers": _check_response_headers,
    "consumes": _check_consumes,
    "produces": _check_produces,
    "max_body_size": _check_max_body_size,
    "on_disconnect": _check_on_disconnect,
    "timeout": _check_timeout,
    "on_shutdown": _check_on_shutdown,
    "methods": _check_route_methods,
    "name": _check_route_name,
    "include_in_schema": _check_include_in_schema,
    "openapi_extra": _check_openapi_extra,
    "examples": _check_examples,
}


def _validate_route_options(decorator: str, target: Any, options: Mapping[str, Any]) -> dict[str, Any]:
    """Validate route options against :data:`_ROUTE_OPTION_VALIDATORS`; return the normalised values."""
    out: dict[str, Any] = {}
    for name, value in options.items():
        validate = _ROUTE_OPTION_VALIDATORS.get(name)
        if validate is None or (value is None and name != "methods") or value is UNSET_TIMEOUT:
            out[name] = value
            continue
        try:
            out[name] = validate(value)
        except _RouteOptionError as exc:
            target_name = getattr(target, "__qualname__", None) or _describe(target)
            raise DecoratorUsageError(
                f"@{decorator}(..., {name}={value!r}) on {target_name}: {exc.message}",
                detail={"decorator": decorator, "target": target_name, "option": name, "reason": exc.reason},
            ) from None
    return out


def _check_path(decorator: str, target: Any, path: Any) -> None:
    """Parse a route template now so syntax / converter-argument mistakes fail on import."""
    from ._routing._converters import TemplateError, check_template

    target_name = getattr(target, "__qualname__", None) or _describe(target)
    if not isinstance(path, str):
        raise DecoratorUsageError(
            f"@{decorator}(...) on {target_name}: the path must be a string, got {type(path).__name__}",
            detail={
                "decorator": decorator,
                "target": target_name,
                "option": "path",
                "reason": "invalid_path",
            },
        )
    try:
        check_template(path)
    except TemplateError as exc:
        raise DecoratorUsageError(
            f"@{decorator}({path!r}) on {target_name}: {exc}",
            detail={"decorator": decorator, "target": target_name, "option": "path", "reason": exc.reason},
        ) from None


def _check_host(decorator: str, host: Any) -> None:
    """Parse a ``host=`` pattern at decoration time (custom converter names resolve at startup)."""
    from ._routing._converters import TemplateError, parse_host

    try:
        parse_host(host, None, strict_names=False)
    except TemplateError as exc:
        raise DecoratorUsageError(
            f"@{decorator}(host={host!r}): {exc}",
            detail={"decorator": decorator, "option": "host", "host": repr(host), "reason": exc.reason},
        ) from None


def _route_decorator(method: str) -> Callable[..., Callable[[F], F]]:
    label = "any_method" if method == "*" else method.lower()

    def factory(
        path: str = "",
        *,
        summary: str | None = None,
        description: str | None = None,
        response_model: type | None = None,
        responses: dict[int, Any] | None = None,
        deprecated: bool = False,
        operation_id: str | None = None,
        include_in_schema: bool = True,
        tags: list[str] | None = None,
        status_code: int | None = None,
        response_validation: str | None = None,
        response_headers: Mapping[str, Any] | None = None,
        openapi_extra: Mapping[str, Any] | None = None,
        examples: Mapping[str, Any] | None = None,
        consumes: Sequence[str] | str | None = None,
        produces: Sequence[str] | str | None = None,
        max_body_size: int | None = None,
        on_disconnect: str | None = None,
        timeout: float | None = UNSET_TIMEOUT,
        on_shutdown: str | None = None,
        name: str | None = None,
    ) -> Callable[[F], F]:
        # Bare usage — ``@get`` on a function — passes the function as
        # ``path``. Reject loudly: the undetected case would silently
        # never register the route.
        if callable(path) and not isinstance(path, str):
            _reject_bare_usage(label, path)

        def decorator(fn: F) -> F:
            _check_path(label, fn, path)
            options = _validate_route_options(
                label,
                fn,
                {
                    "status_code": status_code,
                    "response_validation": response_validation,
                    "response_headers": response_headers,
                    "include_in_schema": include_in_schema,
                    "openapi_extra": openapi_extra,
                    "examples": examples,
                    "consumes": consumes,
                    "produces": produces,
                    "max_body_size": max_body_size,
                    "on_disconnect": on_disconnect,
                    "timeout": timeout,
                    "on_shutdown": on_shutdown,
                    "name": name,
                },
            )
            existing: list[RouteMeta] = getattr(fn, ROUTE_META, [])
            existing.append(
                RouteMeta(
                    method=method,
                    path=path,
                    summary=summary,
                    description=description,
                    response_model=response_model,
                    responses=responses,
                    deprecated=deprecated,
                    operation_id=operation_id,
                    tags=tags,
                    **options,
                )
            )
            setattr(fn, ROUTE_META, existing)
            return fn

        return decorator

    return factory


get = _route_decorator("GET")
post = _route_decorator("POST")
put = _route_decorator("PUT")
delete = _route_decorator("DELETE")
patch = _route_decorator("PATCH")
head = _route_decorator("HEAD")
options = _route_decorator("OPTIONS")


def route(path: str = "", *, methods: Iterable[str], **kwargs: Any) -> Callable[[F], F]:
    """Register one handler for several HTTP methods.

    Sugar for stacking verb decorators: ``@route("/x", methods=["POST",
    "PUT"])`` appends one route per method (stacking accumulates), and every
    other keyword is a verb-decorator option (``summary=``,
    ``status_code=``, …). Method names are validated here
    (:class:`DecoratorUsageError`, ``reason="invalid_method"``).
    """
    if callable(path) and not isinstance(path, str):
        _reject_bare_usage("route", path)
    names = _validate_route_options("route", route, {"methods": methods})["methods"]
    verbs = [_route_decorator(name)(path, **kwargs) for name in names]

    def decorator(fn: F) -> F:
        for verb in verbs:
            verb(fn)
        return fn

    return decorator


def any_method(path: str = "", **kwargs: Any) -> Callable[[F], F]:
    """Register a handler for every HTTP method at ``path`` (proxies, webhook sinks, fallbacks).

    An explicit verb handler at the same path wins over it, and a path with
    an any-method handler never answers 405. Takes the verb decorators'
    options. Method-agnostic routes are left out of the OpenAPI document;
    use :func:`route` to document a fixed method list.
    """
    if callable(path) and not isinstance(path, str):
        _reject_bare_usage("any_method", path)
    return _route_decorator("*")(path, **kwargs)


# ---------------------------------------------------------------------------
# Lifecycle hooks
# ---------------------------------------------------------------------------


def post_construct(fn: F) -> F:
    """Mark a method to be invoked after DI construction, in topological order."""
    if not callable(fn):
        raise LifecycleConfigError("@post_construct must wrap a method")
    setattr(fn, POST_CONSTRUCT, True)
    return fn


def pre_destruct(fn: F) -> F:
    """Mark a method to be invoked during shutdown, in reverse topological order."""
    if not callable(fn):
        raise LifecycleConfigError("@pre_destruct must wrap a method")
    setattr(fn, PRE_DESTRUCT, True)
    return fn


# ---------------------------------------------------------------------------
# Middleware / Guards / arbitrary metadata
# ---------------------------------------------------------------------------


# The ``use_*`` decorators and ``@module(guards=..., ...)`` share these checks.


def _checked_middlewares(classes: Iterable[Any]) -> tuple[type, ...]:
    filtered: tuple[type, ...] = tuple(c for c in classes if c is not None)
    for c in filtered:
        if not hasattr(c, "dispatch"):
            raise MiddlewareConfigError(f"{_describe(c)} must define 'dispatch(request, call_next)'")
    return filtered


def _checked_guards(classes: Iterable[Any]) -> tuple[type, ...]:
    filtered: tuple[type, ...] = tuple(c for c in classes if c is not None)
    for c in filtered:
        if not hasattr(c, "can_activate"):
            raise GuardConfigError(f"{_describe(c)} must define 'can_activate(context)'")
    return filtered


def _checked_interceptors(classes: Iterable[Any]) -> tuple[type, ...]:
    filtered: tuple[type, ...] = tuple(c for c in classes if c is not None)
    for c in filtered:
        if not hasattr(c, "intercept"):
            raise InterceptorConfigError(f"{_describe(c)} must define 'intercept'")
    return filtered


def _checked_exception_handlers(handlers: Iterable[Any]) -> tuple[Any, ...]:
    filtered: tuple[Any, ...] = tuple(h for h in handlers if h is not None)
    for h in filtered:
        if not hasattr(h, EXCEPTION_HANDLER_META):
            raise ExceptionHandlerConfigError(
                f"{_describe(h)} is not an @exception_handler. Decorate it with '@exception_handler(...)' first.",
                detail={"target": _describe(h)},
            )
    return filtered


def middleware(*args: Any) -> Callable[[C], C]:
    """Mark a class as a middleware provider.

    Must be invoked with parentheses: ``@middleware()``.

    Usage::

        @middleware()
        class TraceMiddleware:
            async def dispatch(self, request: Request, call_next: CallNext) -> Response:
                request.state.trace = "on"
                return await call_next(request)

    The decorated class must define::

        async def dispatch(self, request: Request, call_next: CallNext) -> Response: ...

    Middleware is automatically registered as a singleton in the DI container.
    To use a narrower scope or inject dependencies, combine with ``@injectable``::

        @middleware()
        @injectable(scope=Scope.REQUEST)
        class AuthMiddleware:
            def __init__(self, repo: UserRepository) -> None: ...

            async def dispatch(self, request, call_next): ...
    """
    if args:
        _reject_bare_usage("middleware", args[0])

    def _apply(cls: C) -> C:
        if not hasattr(cls, "dispatch"):
            raise MiddlewareConfigError(
                f"@middleware() class {cls.__name__} must define 'dispatch(request, call_next)'"
            )
        setattr(cls, MIDDLEWARE_META, True)
        if not hasattr(cls, INJECTABLE_META):
            setattr(cls, INJECTABLE_META, InjectableMeta(scope=Scope.SINGLETON))
        return cls

    return _apply


def use_middlewares(*classes: type | None) -> Callable[[_T], _T]:
    """Attach middleware(s) to a controller class or route function.

    Works on both:

    * **controller classes** — the middleware runs for every handler on the
      class
    * **handler methods** — the middleware runs only for that route

    Composes cleanly across decoration orders: applying ``@use_middlewares``
    multiple times (or on both a class and a method) appends to the chain.

    ``None`` entries are silently dropped so callers can build the
    middleware list inline using conditionals::

        @use_middlewares(
            RequestIdMiddleware,
            TracingMiddleware if settings.tracing_enabled else None,
            AuthMiddleware,
        )
        class MyController: ...
    """
    filtered = _checked_middlewares(classes)

    def decorator(target: _T) -> _T:
        # Read own dict when target is a class so subclasses don't silently
        # share the parent's middleware list.
        if isinstance(target, type):
            existing = list(target.__dict__.get(USE_MIDDLEWARES, []))
        else:
            existing = list(getattr(target, USE_MIDDLEWARES, []))
        existing.extend(filtered)
        try:
            setattr(target, USE_MIDDLEWARES, existing)
        except (AttributeError, TypeError):  # pragma: no cover
            raise MiddlewareConfigError(f"Cannot attach middleware to {target!r}")
        return target

    return decorator


def use_guards(*classes: type | None) -> Callable[[_T], _T]:
    """Attach guards to a controller class or route function.

    Works on both:

    * **controller classes** — the guards run for every handler on the class
    * **handler methods** — the guards run only for that route

    Guards from the class and the method are concatenated at dispatch; class
    guards always run first. ``@use_guards`` is safe to apply above or below
    ``@controller`` — both decoration orders work::

        @use_guards(AuthenticatedGuard)
        @controller("/users")
        class A: ...

        @controller("/users")
        @use_guards(AuthenticatedGuard)
        class B: ...

    ``None`` entries are silently dropped, so conditional guard selection
    can be expressed inline::

        @use_guards(
            AuthenticatedGuard,
            AdminGuard if route_is_admin_only else None,
            RateLimitGuard,
        )
        def handler(): ...
    """
    filtered = _checked_guards(classes)

    def decorator(target: _T) -> _T:
        if isinstance(target, type):
            existing = list(target.__dict__.get(USE_GUARDS, []))
        else:
            existing = list(getattr(target, USE_GUARDS, []))
        existing.extend(filtered)
        try:
            setattr(target, USE_GUARDS, existing)
        except (AttributeError, TypeError):  # pragma: no cover
            raise GuardConfigError(f"Cannot attach guards to {target!r}")
        return target

    return decorator


# ---------------------------------------------------------------------------
# Interceptors
# ---------------------------------------------------------------------------


def interceptor(*args: Any) -> Callable[[C], C]:
    """Mark a class as an interceptor.

    An interceptor runs **after guards** and **before** (and after) the
    route handler.  Unlike :func:`middleware`, interceptors receive a full
    :class:`~lauren.types.ExecutionContext` (matched route, controller
    class, metadata) instead of a bare :class:`~lauren.types.Request`.

    The decorated class **must** define::

        async def intercept(
            self,
            context: ExecutionContext,
            call_handler: CallHandler,
        ) -> Any: ...

    Interceptors are automatically registered as *singletons* in the DI
    container — this mirrors the behaviour of :func:`middleware`.  To use
    a narrower scope or inject dependencies, combine with
    :func:`injectable`::

        @interceptor()
        @injectable(scope=Scope.REQUEST)
        class CurrentUserInterceptor:
            def __init__(self, repo: UserRepository) -> None:
                self._repo = repo

            async def intercept(self, ctx, call_handler):
                ...

    Must be invoked with parentheses: ``@interceptor()``.

    Usage::

        @interceptor()
        class LoggingInterceptor:
            async def intercept(
                self, ctx: ExecutionContext, call_handler: CallHandler
            ) -> Any:
                print(f"→ {ctx.route_template}")
                result = await call_handler.handle()
                print(f"← {ctx.route_template}")
                return result
    """
    if args:
        _reject_bare_usage("interceptor", args[0])

    def _apply(cls: C) -> C:
        if not hasattr(cls, "intercept"):
            raise InterceptorConfigError(f"@interceptor class {cls.__name__} must define 'intercept'")
        setattr(cls, INTERCEPTOR_META, True)
        if not hasattr(cls, INJECTABLE_META):
            setattr(cls, INJECTABLE_META, InjectableMeta(scope=Scope.SINGLETON))
        return cls

    return _apply


def use_interceptors(*classes: type | None) -> Callable[[_T], _T]:
    """Attach interceptors to a controller class or route handler.

    Works on both:

    * **controller classes** — the interceptors run for every handler on
      the class.
    * **handler methods** — the interceptors run only for that route.

    Interceptors execute in **declaration order** (outermost → innermost),
    which is the same onion model used by middlewares:

    * Global interceptors (declared in :func:`~lauren.LaurenFactory.create`)
      are outermost.
    * Controller-level interceptors run next.
    * Method-level interceptors are innermost.

    ``None`` entries are silently dropped so callers can use inline
    conditionals::

        @use_interceptors(
            LoggingInterceptor,
            CacheInterceptor if caching_enabled else None,
        )
        @controller("/users")
        class UsersController: ...
    """
    filtered = _checked_interceptors(classes)

    def decorator(target: _T) -> _T:
        # Read own dict when target is a class so subclasses don't silently
        # share the parent's interceptor list.
        if isinstance(target, type):
            existing = list(target.__dict__.get(USE_INTERCEPTORS, []))
        else:
            existing = list(getattr(target, USE_INTERCEPTORS, []))
        existing.extend(filtered)
        try:
            setattr(target, USE_INTERCEPTORS, existing)
        except (AttributeError, TypeError):  # pragma: no cover
            raise InterceptorConfigError(f"Cannot attach interceptors to {target!r}")
        return target

    return decorator


# ---------------------------------------------------------------------------
# @exception_handler / @use_exception_handlers
# ---------------------------------------------------------------------------


class ExceptionHandlerMeta:
    """Marker payload attached by :func:`exception_handler`.

    Stores the tuple of exception types the handler claims responsibility
    for. The dispatcher uses this tuple at request time to pick the first
    handler whose ``isinstance(exc, exceptions)`` test succeeds.
    """

    __slots__ = ("exceptions",)

    def __init__(self, exceptions: tuple[type[BaseException], ...]) -> None:
        self.exceptions = exceptions


def exception_handler(
    *exceptions: type[BaseException],
) -> Callable[[_T], _T]:
    """Mark a class or function as an exception handler.

    Like every other decorator in lauren, this *only* attaches metadata to
    the decorated entity. Wiring is done at startup by
    :class:`LaurenFactory` and at dispatch time by :class:`LaurenApp`.

    The decorated entity:

    * declares which exception types it handles via the positional tuple;
    * is automatically marked **injectable** (singleton scope), so handlers
      participate in DI exactly like guards and middleware — they may take
      ``__init__`` dependencies (class form) or function-parameter
      dependencies (function form).

    **Class form** — define ``catch(exc, request) -> Response``::

        @exception_handler(NotFoundError, ConflictError)
        class DomainErrors:
            def __init__(self, log: Logger) -> None:
                self.log = log

            async def catch(self, exc: Exception, request: Request) -> Response:
                self.log.warn(f"domain error: {exc}")
                return Response.json({"error": str(exc)}, status=400)

    **Function form** — the function itself is the handler::

        @exception_handler(ValueError)
        async def handle_value_error(exc: ValueError, request: Request) -> Response:
            return Response.json({"detail": str(exc)}, status=422)

    Compose handlers onto controllers / routes via
    :func:`use_exception_handlers`, or register them globally via
    ``LaurenFactory.create(global_exception_handlers=[...])``.

    ``@exception_handler`` must be invoked with at least one exception
    type. Bare usage (``@exception_handler``) and empty parentheses
    (``@exception_handler()``) are both rejected — a handler with no
    exception scope is almost certainly a bug.
    """
    # Bare usage: @exception_handler on a class / function passes the
    # decorated object as the first positional argument.
    if exceptions and not all(isinstance(e, type) for e in exceptions):
        # Non-type entries can mean either bare usage (decorated callable
        # arrives in args[0]) or a genuinely bad argument.
        first = exceptions[0]
        if callable(first) and not isinstance(first, type):
            _reject_bare_usage("exception_handler", first)
        # Otherwise fall through to the type validation below which will
        # produce a clear error.

    if not exceptions:
        raise ExceptionHandlerConfigError(
            "@exception_handler requires at least one exception type. "
            "Write '@exception_handler(MyError, OtherError)' — an empty "
            "handler scope would never fire and is almost always a typo."
        )

    for exc in exceptions:
        if not (isinstance(exc, type) and issubclass(exc, BaseException)):
            raise ExceptionHandlerConfigError(
                f"@exception_handler arguments must be exception classes; got {_describe(exc)}.",
                detail={"argument": _describe(exc)},
            )

    captured = tuple(exceptions)

    def decorator(target: _T) -> _T:
        # Class form: must define ``catch``. Function form: target is
        # itself the handler callable.
        if isinstance(target, type):
            if not hasattr(target, "catch"):
                raise ExceptionHandlerConfigError(
                    f"@exception_handler class {target.__name__} must define "
                    "'catch(self, exc, request)' returning a Response.",
                    detail={"class": target.__name__},
                )
            # Singleton-scoped by default so the handler is built once
            # and reused; ``catch(self, ...)`` resolves its dependencies
            # via the class ``__init__`` exactly like middleware and
            # guards. Users that need request-scoped state can override
            # by additionally decorating with @injectable(scope=...).
            if INJECTABLE_META not in target.__dict__:
                setattr(target, INJECTABLE_META, InjectableMeta(scope=Scope.SINGLETON))
        elif callable(target):
            # Function-form handler: it's invoked directly at dispatch
            # time with ``(exc, request)`` — NOT registered as a DI
            # function provider. If the user needs to inject services
            # they should switch to the class form (``__init__``
            # parameters resolve through DI just like guards). This
            # keeps the function-form contract unambiguous: the
            # function's parameters describe the dispatcher's call
            # site, not a DI graph.
            pass
        else:
            raise ExceptionHandlerConfigError(
                f"@exception_handler must wrap a class or function; got {target!r}",
            )
        # Accumulate across stacked @exception_handler decorators rather than
        # overwriting — stacking is sugar for @exception_handler(A, B, ...), and
        # the dispatcher matches via ``isinstance(exc, meta.exceptions)`` over the
        # whole tuple, so a stacked form is semantically identical to the
        # multi-arg form. This also aligns @exception_handler with every other
        # metadata decorator in lauren (route verbs, @use_* — all accumulate).
        #
        # Read the target's OWN metadata only (never an inherited base's, so the
        # strict-inheritance rule is preserved for class-form handlers — see
        # CLAUDE.md §3). The top decorator applies last; list its types first so
        # the merged tuple reads top-to-bottom in source order. Dedup, preserving
        # order, so re-declaring a type does not produce a redundant tuple.
        existing = target.__dict__.get(EXCEPTION_HANDLER_META)
        if isinstance(existing, ExceptionHandlerMeta):
            merged: list[type[BaseException]] = list(captured)
            for exc_type in existing.exceptions:
                if exc_type not in merged:
                    merged.append(exc_type)
            payload: tuple[type[BaseException], ...] = tuple(merged)
        else:
            payload = captured
        try:
            setattr(target, EXCEPTION_HANDLER_META, ExceptionHandlerMeta(payload))
        except (AttributeError, TypeError):  # pragma: no cover
            raise ExceptionHandlerConfigError(f"Cannot attach exception-handler metadata to {target!r}")
        return target

    return decorator


def use_exception_handlers(
    *handlers: type | Callable[..., Any] | None,
) -> Callable[[_T], _T]:
    """Attach exception handler(s) to a controller class or route function.

    Mirrors :func:`use_guards` / :func:`use_middlewares`:

    * **controller classes** — every handler on the class is covered;
    * **handler methods** — only that route is covered.

    Resolution order at dispatch is **route → controller → global**, with
    the first handler whose declared exception tuple matches
    ``isinstance(raised_exc, tuple)`` winning. Handlers from the same
    decoration scope run in the order they were declared.

    Decoration order is irrelevant — applying ``@use_exception_handlers``
    above or below ``@controller`` / ``@get`` works identically::

        @use_exception_handlers(NotFoundHandler)
        @controller("/items")
        class ItemsController: ...

        @controller("/items")
        @use_exception_handlers(NotFoundHandler)
        class ItemsController: ...

    ``None`` entries are silently dropped so callers can build the
    handler list inline using conditionals (consistent with the rest of
    the ``use_*`` family)::

        @use_exception_handlers(
            DomainErrors,
            DebugErrors if settings.debug else None,
        )
        class C: ...
    """
    filtered = _checked_exception_handlers(handlers)

    def decorator(target: _T) -> _T:
        if isinstance(target, type):
            existing = list(target.__dict__.get(USE_EXCEPTION_HANDLERS, []))
        else:
            existing = list(getattr(target, USE_EXCEPTION_HANDLERS, []))
        existing.extend(filtered)
        try:
            setattr(target, USE_EXCEPTION_HANDLERS, existing)
        except (AttributeError, TypeError):  # pragma: no cover
            raise ExceptionHandlerConfigError(f"Cannot attach exception handlers to {target!r}")
        return target

    return decorator


# ---------------------------------------------------------------------------
# @propagate_metadata — copy Lauren decorator metadata between objects
# ---------------------------------------------------------------------------


def propagate_metadata(
    source: Any,
    *,
    guards: bool = True,
    interceptors: bool = True,
    middlewares: bool = True,
    exception_handlers: bool = True,
    encoder: bool = True,
    user_metadata: bool = True,
) -> Callable[[_T], _T]:
    """Copy Lauren decorator metadata from *source* to the decorated target.

    Like :func:`functools.wraps` but for Lauren's ``@use_guards``,
    ``@use_interceptors``, ``@use_middlewares``, ``@use_exception_handlers``,
    ``@use_encoder``, and ``@set_metadata`` annotations rather than standard
    Python dunder attributes.

    For **list-based** metadata (guards, interceptors, middlewares, exception
    handlers), the source entries are **prepended** before the target's own
    existing entries so that propagated behaviour runs as the outermost layer:

    .. code-block:: python

        # source declares GuardA; target already has GuardB from @use_guards.
        # After propagation the effective order is [GuardA, GuardB].

        @propagate_metadata(source)     # applied last — GuardA prepended
        @use_guards(GuardB)             # applied first — GuardB in dict
        @controller("/x")
        class Target: ...

    For **encoder** metadata, the source encoder is copied only when the target
    has no encoder of its own (target's explicit ``@use_encoder`` wins).

    For **user metadata** (``@set_metadata`` key/value pairs and typed keys),
    the source values are merged in and the target's existing values take
    precedence — except :class:`~lauren.MetadataSetKey` items, which are
    unioned (source items first).

    Use ``guards=False``, ``interceptors=False``, etc. to suppress individual
    categories::

        @propagate_metadata(BaseController, interceptors=False)
        @controller("/derived")
        class DerivedController: ...

    *source* may be any class or callable decorated with Lauren's ``@use_*``
    family.  It does not need to be a ``@controller`` — plain classes and
    functions work as sources.

    :param source: The class or callable whose metadata is copied.
    :param guards: Propagate ``@use_guards`` entries.
    :param interceptors: Propagate ``@use_interceptors`` entries.
    :param middlewares: Propagate ``@use_middlewares`` entries.
    :param exception_handlers: Propagate ``@use_exception_handlers`` entries.
    :param encoder: Propagate ``@use_encoder`` (only when target has none).
    :param user_metadata: Propagate ``@set_metadata`` key/value pairs (target
        keys win on conflict).
    """

    def _read(obj: Any, attr: str) -> list[Any]:
        if isinstance(obj, type):
            return list(obj.__dict__.get(attr, []))
        return list(getattr(obj, attr, []))

    def decorator(target: _T) -> _T:
        # ---- list-based attrs: prepend source entries ----
        if guards:
            src = _read(source, USE_GUARDS)
            if src:
                if isinstance(target, type):
                    existing = list(target.__dict__.get(USE_GUARDS, []))
                else:
                    existing = list(getattr(target, USE_GUARDS, []))
                setattr(target, USE_GUARDS, src + existing)

        if interceptors:
            src = _read(source, USE_INTERCEPTORS)
            if src:
                if isinstance(target, type):
                    existing = list(target.__dict__.get(USE_INTERCEPTORS, []))
                else:
                    existing = list(getattr(target, USE_INTERCEPTORS, []))
                setattr(target, USE_INTERCEPTORS, src + existing)

        if middlewares:
            src = _read(source, USE_MIDDLEWARES)
            if src:
                if isinstance(target, type):
                    existing = list(target.__dict__.get(USE_MIDDLEWARES, []))
                else:
                    existing = list(getattr(target, USE_MIDDLEWARES, []))
                setattr(target, USE_MIDDLEWARES, src + existing)

        if exception_handlers:
            src = _read(source, USE_EXCEPTION_HANDLERS)
            if src:
                if isinstance(target, type):
                    existing = list(target.__dict__.get(USE_EXCEPTION_HANDLERS, []))
                else:
                    existing = list(getattr(target, USE_EXCEPTION_HANDLERS, []))
                setattr(target, USE_EXCEPTION_HANDLERS, src + existing)

        # ---- encoder: copy only if target has none ----
        if encoder:
            src_enc = (
                source.__dict__.get(USE_ENCODER)
                if isinstance(source, type)
                else getattr(source, USE_ENCODER, None)
            )
            if src_enc is not None:
                target_has = (
                    target.__dict__.get(USE_ENCODER)  # type: ignore[union-attr]
                    if isinstance(target, type)
                    else getattr(target, USE_ENCODER, None)
                )
                if target_has is None:
                    try:
                        setattr(target, USE_ENCODER, src_enc)
                    except (AttributeError, TypeError):  # pragma: no cover
                        pass

        # ---- user metadata: source values are defaults; typed collection keys union ----
        if user_metadata:
            propagate_user_metadata(source, target)

        return target

    return decorator


# ---------------------------------------------------------------------------
# @openapi_security
# ---------------------------------------------------------------------------


class OpenAPISecurityMeta:
    """Metadata attached by :func:`openapi_security`.

    Stores the list of OpenAPI security requirement objects declared on a
    guard class.  Each element is a ``dict[str, list[str]]`` mapping a
    security scheme name (as registered in ``securitySchemes``) to its
    required OAuth2 scopes (empty list for Bearer / API-key schemes).

    When multiple requirements are stored on a *single* guard they form an
    **OR** relationship (any one scheme is sufficient).  When multiple
    *different* guards each carry security metadata, the OpenAPI generator
    applies **AND** semantics: all guards must be satisfied simultaneously,
    so their requirements are merged into a single requirement object.
    """

    __slots__ = ("requirements", "schemes")

    def __init__(
        self,
        requirements: list[dict[str, list[str]]],
        *,
        schemes: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> None:
        self.requirements = requirements
        #: Definitions for ``components.securitySchemes`` that a built-in guard brings along.
        self.schemes = schemes or {}


def openapi_security(
    *requirements: dict[str, list[str]],
) -> Callable[[C], C]:
    """Attach OpenAPI 3.1 security requirements to a guard class.

    Use this decorator alongside ``@use_guards`` to tell the OpenAPI
    generator which security scheme(s) protect every route guarded by this
    class.  The guard's ``can_activate`` logic is **not** affected — the
    decorator only adds metadata used during schema generation.

    **Basic usage — single scheme** (Bearer token)::

        @openapi_security({"BearerAuth": []})
        class JwtGuard:
            async def can_activate(self, ctx: ExecutionContext) -> bool:
                ...

        @use_guards(JwtGuard)
        @controller("/secure")
        class SecureController: ...

    **OR semantics — multiple schemes on one guard**

    Multiple requirements on the *same* guard mean *any* scheme is
    acceptable (OpenAPI OR)::

        @openapi_security({"BearerAuth": []}, {"ApiKey": []})
        class FlexibleAuthGuard:
            async def can_activate(self, ctx: ExecutionContext) -> bool:
                ...

    The generated ``security`` field for operations guarded by
    ``FlexibleAuthGuard`` will be ``[{"BearerAuth": []}, {"ApiKey": []}]``.

    **AND semantics — multiple guards**

    When multiple guards *each* carry ``@openapi_security``, the generator
    merges them into a single requirement object (OpenAPI AND — all schemes
    must be present)::

        @openapi_security({"BearerAuth": []})
        class AuthGuard: ...

        @openapi_security({"TenantHeader": []})
        class TenantGuard: ...

        @use_guards(AuthGuard, TenantGuard)
        @controller("/tenant-api")
        class TenantController: ...
        # → security: [{"BearerAuth": [], "TenantHeader": []}]

    **Explicit override**

    If the ``@controller`` decorator already declares ``security=[...]``
    explicitly, that value takes precedence and guard-derived security is
    ignored for that controller.

    **Registering the scheme**

    You must still register the scheme in the OpenAPI components.  Pass
    ``openapi_security_schemes`` to :func:`~lauren.LaurenFactory.create`::

        app = LaurenFactory.create(
            AppModule,
            openapi_security_schemes={
                "BearerAuth": {
                    "type": "http",
                    "scheme": "bearer",
                    "bearerFormat": "JWT",
                },
            },
        )

    ``@openapi_security`` must be invoked with at least one requirement dict
    and must decorate a class.  Bare usage (``@openapi_security``) and empty
    parentheses (``@openapi_security()``) are both rejected.
    """
    # Bare usage: @openapi_security on a class passes the class as
    # requirements[0].
    if requirements and isinstance(requirements[0], type):
        _reject_bare_usage("openapi_security", requirements[0])

    if not requirements:
        raise GuardConfigError(
            "@openapi_security requires at least one security requirement dict. "
            "Write '@openapi_security({\"BearerAuth\": []})' — an empty "
            "requirement list would produce no security entry in the OpenAPI "
            "schema and is almost certainly a typo."
        )

    for req in requirements:
        if not isinstance(req, dict):
            raise GuardConfigError(
                f"@openapi_security arguments must be dicts mapping a scheme "
                f'name to its scopes (e.g. {{"BearerAuth": []}}); '
                f"got {_describe(req)!r}."
            )

    captured: list[dict[str, list[str]]] = list(requirements)  # type: ignore[arg-type]

    def decorator(cls: C) -> C:
        if not isinstance(cls, type):
            raise GuardConfigError(f"@openapi_security must decorate a class; got {cls!r}.")
        setattr(cls, OPENAPI_SECURITY_META, OpenAPISecurityMeta(captured))
        return cls

    return decorator


def set_metadata(key: Any, value: Any) -> Callable[[_T], _T]:
    """Attach metadata observable from ``ExecutionContext.get_metadata``.

    *key* is a string (legacy: the last write on a target wins; a more
    specific level replaces a controller's value) or a typed key —
    ``@set_metadata(roles, ("admin",))`` is ``@roles("admin")`` and
    ``@set_metadata(is_public, True)`` is ``@is_public(True)``, with the key's
    stacking and merge rules. On classes only the class's **own** metadata is
    read and extended (strict inheritance); use ``@propagate_metadata(Parent)``
    to copy a parent's values deliberately.
    """
    if isinstance(key, MetadataSetKey):
        if isinstance(value, (str, bytes)) or not isinstance(value, (tuple, list, set, frozenset)):
            raise DecoratorUsageError(
                f"@set_metadata({key!r}, {value!r}): a MetadataSetKey takes a tuple of items, "
                f"e.g. @set_metadata(key, ({value!r},)) — or apply the key directly: @key(item, ...)",
                detail={"decorator": "set_metadata", "key": key.name, "reason": "invalid_metadata_value"},
            )
        return key(*value)
    if isinstance(key, MetadataKey):
        return key(value)

    def decorator(target: _T) -> _T:
        stack_metadata(target, key, value)
        return target

    return decorator


# ---------------------------------------------------------------------------
# @raises — declared error responses
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RaisesSpec:
    """One ``@raises`` declaration: an ``HTTPError`` subclass and an optional description."""

    exc_type: type
    description: str | None = None

    @property
    def status_code(self) -> int:
        """The HTTP status the error class renders with."""
        return int(self.exc_type.status_code)  # type: ignore[attr-defined]

    @property
    def code(self) -> str:
        """The error class's stable ``code``."""
        return str(getattr(self.exc_type, "code", ""))


def raises(*exceptions: type, description: str | None = None) -> Callable[[_T], _T]:
    """Declare the ``HTTPError`` subclasses a route (or every route of a controller) raises.

    Metadata only: the declarations feed the OpenAPI document (one response
    per status) and :attr:`ReflectedRoute.raises <lauren.reflect.ReflectedRoute>`;
    raising an undeclared error behaves exactly as before (with ``debug=``
    enabled, a route that declares ``@raises`` logs one warning per undeclared
    error type it raises)::

        @controller("/users")
        @raises(UnauthorizedError)              # every route of the controller
        class UserController:
            @get("/{id}")
            @raises(NotFoundError, description="No user with that id")
            async def show(self, id: int) -> UserOut: ...

    Stacking accumulates. On a class it reads the class's **own** declarations
    (a subclass controller does not inherit them); on a method it propagates
    through normal attribute lookup like ``@get``. Every argument must be an
    :class:`~lauren.exceptions.HTTPError` subclass with an integer
    ``status_code``; bare ``@raises`` and ``@raises()`` are rejected.
    """
    if exceptions:
        first = exceptions[0]
        is_exception_class = isinstance(first, type) and issubclass(first, BaseException)
        if not is_exception_class and (isinstance(first, type) or callable(first)):
            _reject_bare_usage("raises", first)
    if not exceptions:
        raise DecoratorUsageError(
            "@raises requires at least one HTTPError subclass: write '@raises(NotFoundError)'.",
            detail={"decorator": "raises", "target": None, "reason": "no_exceptions"},
        )
    from .exceptions import HTTPError  # noqa: PLC0415

    for exc in exceptions:
        status = getattr(exc, "status_code", None)
        if not (isinstance(exc, type) and issubclass(exc, HTTPError)):
            raise DecoratorUsageError(
                f"@raises arguments must be HTTPError subclasses; got {_describe(exc)}.",
                detail={"decorator": "raises", "target": _describe(exc), "reason": "not_http_error"},
            )
        if isinstance(status, bool) or not isinstance(status, int) or not 400 <= status <= 599:
            raise DecoratorUsageError(
                f"@raises({exc.__name__}): the class must declare an integer status_code "
                f"between 400 and 599, got {status!r}.",
                detail={"decorator": "raises", "target": exc.__name__, "reason": "no_status_code"},
            )
    if description is not None and not isinstance(description, str):
        raise DecoratorUsageError(
            f"@raises(description=...) must be a string, got {type(description).__name__}.",
            detail={"decorator": "raises", "target": None, "reason": "invalid_description"},
        )
    specs = [RaisesSpec(exc, description) for exc in exceptions]

    def decorator(target: _T) -> _T:
        # Own metadata only on classes (strict inheritance); the top decorator
        # applies last, so its specs come first (source order). One spec per
        # exception type — the first declaration wins.
        if isinstance(target, type):
            existing = list(target.__dict__.get(RAISES_META, []))
        else:
            existing = list(getattr(target, RAISES_META, []))
        merged: list[RaisesSpec] = []
        seen: set[type] = set()
        for spec in [*specs, *existing]:
            if spec.exc_type not in seen:
                seen.add(spec.exc_type)
                merged.append(spec)
        try:
            setattr(target, RAISES_META, merged)
        except (AttributeError, TypeError) as exc:  # pragma: no cover
            raise DecoratorUsageError(f"Cannot attach @raises metadata to {target!r}") from exc
        return target

    return decorator


# ---------------------------------------------------------------------------
# @use_encoder — per-controller / per-route encoder override
# ---------------------------------------------------------------------------


def use_encoder(encoder: Any) -> Callable[[_T], _T]:
    """Override the JSON encoder for a controller class or a single route.

    The encoder set here takes precedence over the app-level encoder
    configured at :meth:`LaurenFactory.create` time.

    Works on both:

    * **controller classes** — every route on the class uses this encoder.
    * **handler methods** — only that specific route uses this encoder;
      method-level wins over controller-level.

    The override applies to all JSON output for the matched route:
    handler return-value coercion, :class:`~lauren.sse.EventStream`
    reframing, and error responses that originate within the route
    dispatch.

    Usage::

        from lauren import use_encoder, OrjsonEncoder, PydanticEncoder

        # All routes on this controller use orjson:
        @use_encoder(OrjsonEncoder())
        @controller("/api/fast")
        class FastController:
            @get("/")
            async def h(self) -> dict: ...

        # Only this route uses PydanticEncoder:
        @controller("/api/mixed")
        class MixedController:
            @get("/models")
            @use_encoder(PydanticEncoder())
            async def models(self) -> list[MyModel]: ...

            @get("/simple")
            async def simple(self) -> dict: ...  # uses app-level encoder

    :param encoder: A :class:`~lauren.serialization.JSONEncoder` instance.
    :raises DecoratorUsageError: When used without parentheses
        (``@use_encoder`` instead of ``@use_encoder(enc)``) or when
        ``encoder`` is not a :class:`~lauren.serialization.JSONEncoder`.
    """
    from .serialization import JSONEncoder  # noqa: PLC0415

    _reject_bare_usage("use_encoder", encoder)
    if not isinstance(encoder, JSONEncoder):
        raise DecoratorUsageError(
            f"@use_encoder requires a JSONEncoder instance; "
            f"got {type(encoder).__name__!r}.  "
            "Pass an encoder instance, e.g. @use_encoder(OrjsonEncoder()).",
            detail={"received": type(encoder).__name__},
        )

    def decorator(target: _T) -> _T:
        try:
            # Store directly — not a list; later decoration overwrites earlier
            # ones so method-level always wins when both levels are present.
            setattr(target, USE_ENCODER, encoder)
        except (AttributeError, TypeError) as exc:  # pragma: no cover
            raise DecoratorUsageError(f"Cannot attach encoder to {target!r}") from exc
        return target

    return decorator


__all__ = [
    "injectable",
    "module",
    "controller",
    "get",
    "post",
    "put",
    "delete",
    "patch",
    "head",
    "options",
    "post_construct",
    "pre_destruct",
    "middleware",
    "use_middlewares",
    "use_guards",
    "exception_handler",
    "use_exception_handlers",
    "use_encoder",
    "set_metadata",
    "propagate_metadata",
    "compose",
    "provides_state",
    "reject_bare_usage",
    "MetadataKey",
    "MetadataSetKey",
    "StateKey",
    "openapi_security",
    "raises",
    "ControllerMeta",
    "ModuleMeta",
    "RouteMeta",
    "RaisesSpec",
    "ExceptionHandlerMeta",
    "OpenAPISecurityMeta",
    "RAISES_META",
    "CACHE_CONTROL_META",
    "ETAG_META",
    "REQUIRE_IF_MATCH_META",
    "RESPONSE_VALIDATION_MODES",
    "CONTROLLER_META",
    "MODULE_META",
    "ROUTE_META",
    "MIDDLEWARE_META",
    "USE_MIDDLEWARES",
    "USE_GUARDS",
    "USE_EXCEPTION_HANDLERS",
    "EXCEPTION_HANDLER_META",
    "SET_METADATA",
    "METADATA_KEYS",
    "COMPOSED_META",
    "PROVIDES_STATE_META",
    "PUBLIC_METADATA_KEY",
    "OPENAPI_SECURITY_META",
    "USE_ENCODER",
]

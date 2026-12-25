"""Metadata readers — read decorator-attached annotations from any decorated
class without importing internal attribute-name strings directly.
"""

from __future__ import annotations

from typing import Any, ForwardRef, NamedTuple, TYPE_CHECKING, TypeVar, overload

from .._deadline import UNSET_TIMEOUT
from .._metadata import _UNSET, composed_records, own_metadata, read_metadata
from .._metadata import MetadataKey, MetadataSetKey
from .._versioning._model import DEPRECATION_META
from ._responses import static_route_responses
from ._types import (
    ReflectedComposition,
    ReflectedConfiguredModule,
    ReflectedController,
    ReflectedModule,
    ReflectedRoute,
    ReflectedWsMessage,
)

if TYPE_CHECKING:
    from ..decorators import ControllerMeta, ModuleMeta
    from ..websockets import WsControllerMeta
    from .._di import InjectableMeta

__all__ = [
    # existing cross-cutting readers
    "reflect_guards",
    "reflect_interceptors",
    "reflect_middlewares",
    "reflect_all",
    "ReflectedMeta",
    # Phase 1 — class-level readers
    "reflect_controller",
    "reflect_module",
    "reflect_injectable",
    "reflect_ws_controller",
    "reflect_routes",
    "reflect_ws_messages",
    "reflect_exception_handlers",
    "get_controller_metadata",
    "get_module_metadata",
    "reflect_configured_module",
    # Phase 3 — user metadata + encoder
    "reflect_user_metadata",
    "reflect_encoder",
    "reflect_composed",
]

_V = TypeVar("_V")

# ---------------------------------------------------------------------------
# Mirrored decorator-attribute constants.
# These strings are stable — they form part of Lauren's public decorator
# contract and are exported from lauren/decorators.py.  We mirror them here
# so reflect/_reader.py has no import-time dependency on the rest of the
# framework (avoiding any future circular-import risk).
# ---------------------------------------------------------------------------

_USE_GUARDS = "__lauren_use_guards__"
_USE_INTERCEPTORS = "__lauren_use_interceptors__"
_USE_MIDDLEWARES = "__lauren_use_middlewares__"
_CONTROLLER_META = "__lauren_controller__"
_MODULE_META = "__lauren_module__"
_ROUTE_META = "__lauren_route__"
_INJECTABLE_META = "__lauren_injectable__"
_WS_CONTROLLER_META = "__lauren_ws_controller__"
_WS_ON_MESSAGE = "__lauren_ws_on_message__"
_USE_EXCEPTION_HANDLERS = "__lauren_use_exception_handlers__"
_SET_METADATA = "__lauren_metadata__"
_USE_ENCODER = "__lauren_use_encoder__"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _declared_timeout(route_meta: Any, controller_meta: Any) -> float | None:
    """The route's ``timeout=`` (else the controller's); ``None`` when none is declared or it is ``None``."""
    for level in (route_meta, controller_meta):
        value = getattr(level, "timeout", UNSET_TIMEOUT)
        if value is not UNSET_TIMEOUT:
            return value  # type: ignore[no-any-return]
    return None


def _join_path(*parts: str) -> str:
    """Join path segments, stripping redundant slashes and ensuring a leading /."""
    pieces = [p.strip("/") for p in parts if p.strip("/")]
    return "/" + "/".join(pieces) if pieces else "/"


# ---------------------------------------------------------------------------
# Cross-cutting concern readers (v1.6.0 — unchanged)
# ---------------------------------------------------------------------------


class ReflectedMeta(NamedTuple):
    """All cross-cutting metadata declared on a class via Lauren decorators."""

    guards: tuple[type, ...]
    interceptors: tuple[type, ...]
    middlewares: tuple[type, ...]


def reflect_guards(cls: type) -> tuple[type, ...]:
    """Return the guard classes declared on *cls* via ``@use_guards``.

    Reads from ``cls.__dict__`` only — matches Lauren's "metadata is never
    inherited" rule.  Returns an empty tuple when no guards are declared.

    Example::

        @use_guards(AuthGuard, RateLimitGuard)
        @ws_controller("/chat")
        class ChatGateway: ...

        reflect_guards(ChatGateway)   # → (AuthGuard, RateLimitGuard)
    """
    return tuple(cls.__dict__.get(_USE_GUARDS, ()))


def reflect_interceptors(cls: type) -> tuple[type, ...]:
    """Return the interceptor classes declared on *cls* via ``@use_interceptors``.

    Reads from ``cls.__dict__`` only.  Returns an empty tuple when none are
    declared.
    """
    return tuple(cls.__dict__.get(_USE_INTERCEPTORS, ()))


def reflect_middlewares(cls: type) -> tuple[type, ...]:
    """Return the middleware classes declared on *cls* via ``@use_middlewares``.

    Reads from ``cls.__dict__`` only.  Returns an empty tuple when none are
    declared.
    """
    return tuple(cls.__dict__.get(_USE_MIDDLEWARES, ()))


def reflect_all(cls: type) -> ReflectedMeta:
    """Return all cross-cutting metadata declared on *cls*.

    Equivalent to calling all three individual readers and bundling the
    results into a :class:`ReflectedMeta` named tuple.

    Example::

        meta = reflect_all(MyGateway)
        meta.guards          # tuple[type, ...]
        meta.interceptors    # tuple[type, ...]
        meta.middlewares     # tuple[type, ...]
    """
    return ReflectedMeta(
        guards=reflect_guards(cls),
        interceptors=reflect_interceptors(cls),
        middlewares=reflect_middlewares(cls),
    )


# ---------------------------------------------------------------------------
# Phase 1 — static class-level readers
# ---------------------------------------------------------------------------


def reflect_controller(cls: type) -> ControllerMeta | None:
    """Return the :class:`~lauren.decorators.ControllerMeta` for *cls*, or
    ``None`` if the class is not decorated with ``@controller()``.

    Reads from ``cls.__dict__`` only — subclasses that do not re-decorate
    always return ``None``.
    """
    return cls.__dict__.get(_CONTROLLER_META)


def reflect_module(cls: type) -> ModuleMeta | None:
    """Return the :class:`~lauren.decorators.ModuleMeta` for *cls*, or
    ``None`` if the class is not decorated with ``@module()``.

    Besides the structure (``controllers``, ``providers``, ``imports``,
    ``exports``) it carries the module's routing section: ``prefix``,
    ``guards``, ``interceptors``, ``middlewares``, ``exception_handlers``,
    ``tags``, ``metadata``, ``on_disconnect`` and ``timeout``.

    Reads from ``cls.__dict__`` only.
    """
    return cls.__dict__.get(_MODULE_META)


def reflect_injectable(cls: type) -> InjectableMeta | None:
    """Return the :class:`~lauren._di.InjectableMeta` for *cls*, or
    ``None`` if the class is not decorated with ``@injectable()``.

    Reads from ``cls.__dict__`` only.
    """
    return cls.__dict__.get(_INJECTABLE_META)


def reflect_ws_controller(cls: type) -> WsControllerMeta | None:
    """Return the :class:`~lauren.websockets.WsControllerMeta` for *cls*, or
    ``None`` if the class is not decorated with ``@ws_controller()``.

    Reads from ``cls.__dict__`` only.
    """
    return cls.__dict__.get(_WS_CONTROLLER_META)


def reflect_routes(cls: type) -> tuple[ReflectedRoute, ...]:
    """Return all HTTP routes declared on *cls* via ``@get``, ``@post``, etc.

    The :attr:`~ReflectedRoute.full_path` of each route combines the
    controller prefix (from ``@controller(prefix)``) with the route-relative
    path.  For classes without ``@controller`` the prefix is treated as
    empty, so ``full_path`` equals ``path``.

    The result is **controller-relative**: a controller cannot know its module
    before the module graph is compiled, so a module prefix, a routing-tree path
    and the global prefix are not in ``full_path``. Use
    :func:`~lauren.reflect.get_all_routes` on a built app for effective paths
    and the effective guard / interceptor / middleware chains.

    Returns an empty tuple for undecorated classes or classes with no route
    methods.  Reads only from ``cls.__dict__`` — inherited routes from a
    parent class are NOT included.

    Example::

        @controller("/users")
        class UserController:
            @get("/{id}")
            async def get_user(self, id: Path[int]): ...

        routes = reflect_routes(UserController)
        routes[0].method     # "GET"
        routes[0].path       # "/{id}"
        routes[0].full_path  # "/users/{id}"
    """
    ctrl_meta = cls.__dict__.get(_CONTROLLER_META)
    prefix: str = ctrl_meta.prefix if ctrl_meta is not None else ""

    result: list[ReflectedRoute] = []
    for val in cls.__dict__.values():
        route_metas: list[Any] | None = getattr(val, _ROUTE_META, None)
        if not route_metas:
            continue
        deprecation = getattr(val, DEPRECATION_META, None) or cls.__dict__.get(DEPRECATION_META)
        for rm in route_metas:
            status_code, responses_typed, raises = static_route_responses(cls, val, rm)
            result.append(
                ReflectedRoute(
                    method=rm.method,
                    path=rm.path,
                    full_path=_join_path(prefix, rm.path),
                    summary=rm.summary,
                    description=rm.description,
                    response_model=rm.response_model,
                    responses=dict(rm.responses),
                    deprecated=rm.deprecated or deprecation is not None,
                    deprecation=deprecation,
                    operation_id=rm.operation_id,
                    include_in_schema=rm.include_in_schema,
                    tags=tuple(rm.tags),
                    handler=val,
                    status_code=status_code,
                    responses_typed=responses_typed,
                    raises=raises,
                    consumes=tuple(
                        getattr(rm, "consumes", None) or getattr(ctrl_meta, "consumes", None) or ()
                    ),
                    produces=tuple(
                        getattr(rm, "produces", None) or getattr(ctrl_meta, "produces", None) or ()
                    ),
                    host=getattr(ctrl_meta, "host", None),
                    max_body_size=getattr(rm, "max_body_size", None)
                    or getattr(ctrl_meta, "max_body_size", None),
                    on_disconnect=getattr(rm, "on_disconnect", None)
                    or getattr(ctrl_meta, "on_disconnect", None),
                    timeout=_declared_timeout(rm, ctrl_meta),
                    on_shutdown=getattr(rm, "on_shutdown", None),
                )
            )
    return tuple(result)


def reflect_ws_messages(cls: type) -> tuple[ReflectedWsMessage, ...]:
    """Return all ``@on_message`` declarations on *cls*.

    Reads only what *cls* itself declares — inherited messages are NOT included.
    A ``@socketio_controller`` class reports the framework's ``"*"`` handler.
    Returns an empty tuple when *cls* has no ``@on_message`` methods.
    """
    from ..websockets import own_gateway_members  # noqa: PLC0415

    result: list[ReflectedWsMessage] = []
    for val in own_gateway_members(cls).values():
        msg_metas: list[Any] | None = getattr(val, _WS_ON_MESSAGE, None)
        if not msg_metas:
            continue
        payload_model, reply_model = _handler_models(val)
        for mm in msg_metas:
            result.append(
                ReflectedWsMessage(
                    event=mm.event,
                    payload_model=mm.payload_model or payload_model,
                    summary=mm.summary,
                    description=mm.description,
                    handler=val,
                    reply_model=reply_model,
                    reply=mm.reply,
                    guards=tuple(getattr(val, _USE_GUARDS, ())),
                    interceptors=tuple(getattr(val, _USE_INTERCEPTORS, ())),
                )
            )
    return tuple(result)


def _handler_models(fn: Any) -> tuple[Any | None, Any | None]:
    """``(payload, reply)`` types of an ``@on_message`` handler, read from its annotations.

    The payload is the inner type of the ``Json[...]`` parameter, the reply the
    return annotation (``None`` for ``-> None``). Unresolvable annotations give
    ``None`` rather than failing an introspection call.
    """
    from .._typing import resolve_type_hints  # noqa: PLC0415
    from ..extractors import parse_extractor_hint  # noqa: PLC0415

    fn = getattr(fn, "__func__", fn)
    try:
        hints = resolve_type_hints(fn, include_extras=True)
    except Exception:
        return None, None
    payload = None
    for name, annotation in hints.items():
        if name == "return":
            continue
        source, inner, *_ = parse_extractor_hint(annotation)
        if source == "json":
            payload = inner
            break
    reply = hints.get("return")
    # The lenient resolver leaves an unresolvable name as a ForwardRef: no type to report.
    return payload, None if reply is None or reply is type(None) or isinstance(reply, ForwardRef) else reply


def reflect_exception_handlers(cls_or_fn: Any) -> tuple[Any, ...]:
    """Return the exception handler classes/functions attached via
    ``@use_exception_handlers``.

    For class targets reads from ``cls.__dict__`` only (own-class rule).
    For function/method targets reads via ``getattr`` (same storage used by
    the ``@use_exception_handlers`` decorator for function targets).
    Returns an empty tuple when none are declared.

    Example::

        @use_exception_handlers(DomainErrorHandler)
        @controller("/api")
        class ApiController: ...

        reflect_exception_handlers(ApiController)  # → (DomainErrorHandler,)
    """
    if isinstance(cls_or_fn, type):
        return tuple(cls_or_fn.__dict__.get(_USE_EXCEPTION_HANDLERS, ()))
    return tuple(getattr(cls_or_fn, _USE_EXCEPTION_HANDLERS, ()))


# ---------------------------------------------------------------------------
# Structured getters — return rich result types or None
# ---------------------------------------------------------------------------


def get_controller_metadata(cls: type) -> ReflectedController | None:
    """Return a :class:`ReflectedController` for *cls*, or ``None`` if
    *cls* is not a ``@controller``-decorated class.

    The returned object bundles the :class:`~lauren.decorators.ControllerMeta`,
    all cross-cutting concern metadata, and a tuple of
    :class:`ReflectedRoute` entries.

    Example::

        meta = get_controller_metadata(UserController)
        if meta is None:
            raise RuntimeError("not a controller")
        meta.meta.prefix      # "/users"
        meta.routes           # tuple[ReflectedRoute, ...]
        meta.guards           # tuple[type, ...]
    """
    ctrl_meta = cls.__dict__.get(_CONTROLLER_META)
    if ctrl_meta is None:
        return None
    return ReflectedController(
        cls=cls,
        meta=ctrl_meta,
        guards=reflect_guards(cls),
        interceptors=reflect_interceptors(cls),
        middlewares=reflect_middlewares(cls),
        exception_handlers=reflect_exception_handlers(cls),
        routes=reflect_routes(cls),
    )


def get_module_metadata(cls: type) -> ReflectedModule | None:
    """Return a :class:`ReflectedModule` for *cls*, or ``None`` if *cls* is
    not a ``@module``-decorated class.

    Example::

        meta = get_module_metadata(AppModule)
        if meta is None:
            raise RuntimeError("not a module")
        meta.meta.controllers   # tuple[type, ...]
        meta.meta.providers     # tuple[type, ...]
    """
    mod_meta = cls.__dict__.get(_MODULE_META)
    if mod_meta is None:
        return None
    return ReflectedModule(cls=cls, meta=mod_meta)


def reflect_configured_module(cls: type) -> ReflectedConfiguredModule | None:
    """Return what ``for_root`` / ``for_root_async`` recorded on *cls*, or ``None``.

    *cls* is the class a ``ConfigurableModule`` call returned. Reads from
    ``cls.__dict__`` only.
    """
    template = cls.__dict__.get("__lauren_configured_from__")
    if template is None:
        return None
    meta = cls.__dict__.get(_MODULE_META)
    return ReflectedConfiguredModule(
        cls=cls,
        template=template,
        options=cls.__dict__.get("__lauren_module_options__"),
        is_async=bool(cls.__dict__.get("__lauren_module_async__", False)),
        is_global=bool(getattr(meta, "is_global", False)),
        configured_at=str(cls.__dict__.get("__lauren_configured_at__", "")),
    )


# ---------------------------------------------------------------------------
# Phase 3 — user metadata + encoder
# ---------------------------------------------------------------------------


@overload
def reflect_user_metadata(obj: Any) -> dict[str, Any]: ...
@overload
def reflect_user_metadata(obj: Any, key: MetadataSetKey[_V]) -> tuple[_V, ...]: ...
@overload
def reflect_user_metadata(obj: Any, key: MetadataKey[_V]) -> _V: ...
@overload
def reflect_user_metadata(obj: Any, key: str, default: Any = None) -> Any: ...
def reflect_user_metadata(obj: Any, key: Any = None, default: Any = _UNSET) -> Any:
    """Return ``@set_metadata`` / typed-key values declared on *obj* (a class or function).

    When *key* is ``None`` the full metadata dict is returned (a copy).
    A string *key* returns that value, or *default* if absent. A typed key
    (:class:`~lauren.MetadataKey` / :class:`~lauren.MetadataSetKey`) returns
    its typed value — the key's default, or ``()``, when absent.

    Reads from ``obj.__dict__`` for classes (own-class rule) and from
    ``getattr`` for functions. Values are what *obj* itself declares; the
    per-route merge across levels happens in ``LaurenFactory.create``.

    Example::

        @set_metadata("rate_limit", 100)
        @controller("/api")
        class ApiController: ...

        reflect_user_metadata(ApiController)                   # {"rate_limit": 100}
        reflect_user_metadata(ApiController, "rate_limit")     # 100
        reflect_user_metadata(ApiController, "missing", 0)    # 0
    """
    meta, _keys = own_metadata(obj)
    if key is None:
        return meta
    return read_metadata(meta, key, default)


def reflect_composed(obj: Any) -> tuple[ReflectedComposition, ...]:
    """Return the :func:`~lauren.compose` applications recorded on *obj*.

    Reads ``obj.__dict__`` for classes (own-class rule) and attribute lookup
    for functions; entries are in application order (an inner composition
    precedes the one that contains it)::

        admin = compose(use_guards(JwtGuard), roles("admin"), name="admin")

        @controller("/stats")
        class Stats:
            @get("/")
            @admin
            async def show(self) -> dict: ...

        reflect_composed(Stats.show)
        # (ReflectedComposition(name="admin", decorators=("use_guards", "app.roles('admin')")),)
    """
    return tuple(ReflectedComposition(name=r.name, decorators=r.decorators) for r in composed_records(obj))


def reflect_encoder(cls_or_fn: Any) -> Any | None:
    """Return the ``@use_encoder`` instance attached to *cls_or_fn*, or
    ``None`` when not set.

    For class targets reads from ``cls.__dict__`` only.
    For function/method targets reads via ``getattr``.

    Example::

        @use_encoder(OrjsonEncoder())
        @controller("/fast")
        class FastController: ...

        reflect_encoder(FastController)  # OrjsonEncoder instance
    """
    if isinstance(cls_or_fn, type):
        return cls_or_fn.__dict__.get(_USE_ENCODER)
    return getattr(cls_or_fn, _USE_ENCODER, None)

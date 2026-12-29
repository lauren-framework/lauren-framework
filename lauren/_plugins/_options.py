"""``AppOptions`` — the one options model behind both front doors (F25).

``LaurenFactory.create(...)`` and the imperative ``Lauren(...)`` accept the same
application options. Keeping two hand-maintained parameter lists let them drift
(``Lauren`` silently lacked options ``create`` had). ``AppOptions`` is the single
source of truth instead:

* ``LaurenFactory.create`` keeps its flat, fully typed keyword list and folds it
  into an ``AppOptions`` (``options=`` accepts one directly);
* ``Lauren(**options)`` builds an ``AppOptions`` from whatever it is given, so
  every field is accepted by construction and an unknown name is a ``TypeError``;
* ``tests/unit/test_app_options_parity.py`` fails the moment ``create`` gains a
  parameter that ``AppOptions`` lacks (or the other way round).

Adding an application option therefore means adding one parameter to
``LaurenFactory.create`` (with its default) and one field here, with the same
name and default. Nothing else — ``Lauren`` needs no change.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from .._openapi._runtime import UNSET as _UNSET
from ..exceptions import DecoratorUsageError

if TYPE_CHECKING:
    from .._versioning._strategies import Versioning
    from .._arena import RequestArena
    from .._pagination import PaginationConfig
    from .._routing._config import RoutingConfig
    from .._sessions import SessionConfig
    from .._urls._forwarded import ProxyConfig
    from .._urls._signing import UrlSigningConfig
    from .._wsproto import WsLimits
    from .._stream_shutdown import StreamShutdown
    from .._ws_shutdown import WsShutdown
    from ..asyncapi import AsyncAPIConfig
    from ..logging import Logger
    from .._context import ObservabilityConfig
    from ..openapi import OpenAPIConfig
    from ..serialization import JSONEncoder
    from ..signals import SignalBus
    from ..types import AppState, ContentConfig, DebugConfig
    from ..validation import ValidationPolicy

#: Fields holding a list of classes / providers; stored as tuples (frozen options).
_SEQUENCE_FIELDS = (
    "global_middlewares",
    "global_guards",
    "global_interceptors",
    "global_exception_handlers",
    "global_providers",
    "global_ws_guards",
    "global_ws_interceptors",
)


@dataclass(frozen=True, slots=True, kw_only=True)
class AppOptions:
    """Every application option of ``LaurenFactory.create`` and ``Lauren(...)``, as one frozen value.

    Pass it as ``LaurenFactory.create(AppModule, options=opts)`` or
    ``Lauren(options=opts)``; both fold their flat keyword arguments into the same
    model, so one ``AppOptions`` configures either front door identically::

        opts = AppOptions(json_encoder=OrjsonEncoder(), error_format="rfc9457", root_path="/api")
        app = LaurenFactory.create(AppModule, options=opts, plugins=[...])
        imperative = Lauren(options=opts, plugins=[...])

    Field names, meanings and defaults are those of :meth:`LaurenFactory.create`
    (see its documentation); this class validates nothing itself — the factory
    does, once, whichever front door was used. Giving an option both flat and in
    ``options=`` raises :class:`~lauren.exceptions.DecoratorUsageError`.
    """

    strict_lifecycle: bool = True
    global_middlewares: Iterable[type] | None = None
    global_guards: Iterable[type] | None = None
    global_interceptors: Iterable[type] | None = None
    global_exception_handlers: Iterable[Any] | None = None
    global_providers: Iterable[Any] | None = None
    global_ws_guards: Iterable[type] | None = None
    global_ws_interceptors: Iterable[type] | None = None
    max_body_size: int = 1_048_576
    app_state: AppState | None = None
    logger: Logger | None = None
    openapi_info: Any = _UNSET
    openapi_servers: Any = _UNSET
    openapi_security_schemes: Any = _UNSET
    openapi_url: Any = _UNSET
    docs_url: Any = _UNSET
    redoc_url: Any = _UNSET
    openapi: OpenAPIConfig | None = None
    asyncapi: AsyncAPIConfig | None = None
    asyncapi_url: str | None = None
    asyncapi_docs_url: str | None = None
    arena: RequestArena | None = None
    arena_capacity: int | None = None
    json_encoder: JSONEncoder | None = None
    signals: SignalBus | None = None
    error_format: str = "default"
    root_path: str = ""
    mounts: dict[str, Any] | None = None
    sessions: SessionConfig | None = None
    content: ContentConfig | None = None
    problem_type_base: str | None = None
    debug: bool | DebugConfig = False
    lazy_startup: bool = True
    hosted_services: bool = True
    scheduler: bool = True
    validation: ValidationPolicy | None = None
    strict_request_scope: bool = False
    response_validation: str = "off"
    json_fallback: str = "warn"
    response_tuples: str = "status"
    pagination: PaginationConfig | None = None
    routing: RoutingConfig | None = None
    proxy: ProxyConfig | None = None
    public_base_url: str | None = None
    url_signing: UrlSigningConfig | None = None
    on_disconnect: str = "continue"
    default_timeout: float | None = None
    send_timeout: float | None = 60.0
    trust_deadline_header: bool = False
    default_cache_control: Mapping[str, Any] | str | None = None
    auto_etag: bool = False
    ws_limits: WsLimits | None = None
    ws_shutdown: WsShutdown | None = None
    stream_shutdown: StreamShutdown | None = None
    observability: ObservabilityConfig | None = None
    global_prefix: str | None = None
    global_prefix_exclude: Iterable[Any] | None = None
    versioning: Versioning | None = None

    def __post_init__(self) -> None:
        # Frozen options hold snapshots: a later change to the caller's list or
        # dict must not reach an app that is built afterwards.
        for name in _SEQUENCE_FIELDS:
            value = getattr(self, name)
            if value is not None and not isinstance(value, tuple):
                object.__setattr__(self, name, tuple(value))
        if self.mounts is not None:
            object.__setattr__(self, "mounts", dict(self.mounts))
        if self.global_prefix_exclude is not None and not isinstance(self.global_prefix_exclude, tuple):
            object.__setattr__(self, "global_prefix_exclude", tuple(self.global_prefix_exclude))

    def as_kwargs(self) -> dict[str, Any]:
        """The options as the keyword arguments ``LaurenFactory.create`` takes."""
        return {field.name: getattr(self, field.name) for field in dataclasses.fields(self)}

    def replace(self, **changes: Any) -> AppOptions:
        """A copy with ``changes`` applied (:func:`dataclasses.replace`)."""
        return dataclasses.replace(self, **changes)


#: The option names, in declaration order.
APP_OPTION_NAMES: tuple[str, ...] = tuple(field.name for field in dataclasses.fields(AppOptions))


def option_default(name: str) -> Any:
    """The default of option ``name`` (what ``create`` / ``Lauren`` use when it is not passed)."""
    field = AppOptions.__dataclass_fields__[name]
    return field.default


def is_default(name: str, value: Any) -> bool:
    """Whether ``value`` is what leaving option ``name`` out would mean."""
    default = option_default(name)
    if value is default:
        return True
    if default is None and type(value) in (list, tuple, dict) and not value:
        return True
    # Only exact builtin types compare equal to a default: their ``==`` cannot raise,
    # while an exotic value (an array, a proxy) is never "the default".
    return type(value) is type(default) and bool(value == default)


def explicit_options(flat: Mapping[str, Any]) -> dict[str, Any]:
    """The entries of ``flat`` (flat keyword arguments) that differ from their defaults."""
    return {name: value for name, value in flat.items() if not is_default(name, value)}


def fold_options(options: AppOptions | None, flat: Mapping[str, Any]) -> AppOptions:
    """Combine an ``options=`` value with flat keyword arguments into one :class:`AppOptions`.

    Without ``options`` the flat arguments are the options. With one, passing the
    same option both ways is ambiguous and raises
    :class:`~lauren.exceptions.DecoratorUsageError` naming it (a flat argument
    equal to its default counts as not passed).
    """
    unknown = sorted(set(flat) - set(APP_OPTION_NAMES))
    if unknown:
        raise TypeError(
            f"unknown application option(s) {', '.join(map(repr, unknown))}; "
            f"see lauren.AppOptions for the accepted names"
        )
    if options is None:
        return AppOptions(**flat)
    if not isinstance(options, AppOptions):
        raise DecoratorUsageError(
            f"options= expects an AppOptions, got {type(options).__name__}",
            detail={"reason": "invalid_options", "got": type(options).__name__},
        )
    both = sorted(explicit_options(flat))
    if both:
        raise DecoratorUsageError(
            f"{', '.join(both)} passed both as keyword argument(s) and inside options=; "
            "pass each application option once",
            detail={"reason": "duplicate_option", "options": both},
        )
    return options


__all__ = [
    "APP_OPTION_NAMES",
    "AppOptions",
    "explicit_options",
    "fold_options",
    "is_default",
    "option_default",
]

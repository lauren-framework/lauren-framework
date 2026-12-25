"""Factory hooks of the optional subsystems, for apps that may not use them (private).

``LaurenFactory.create`` runs every subsystem's hook for every app. Each one starts by looking
for something only that subsystem's own code can create: a module built by its ``for_root``, a
method carrying its marker, a gateway class. While the subsystem has not been imported nothing
of the kind can exist, so the wrappers here answer "nothing declared" without importing it and
otherwise forward to the real hook.

The decision is taken while the app is built, never on the request path: a subsystem an app
uses was imported by the module that uses it, before ``create`` ran.
"""

from __future__ import annotations

import importlib
import sys
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ._channels._hub import Channels
    from ._config._module import PendingConfig
    from ._health._runtime import HealthRuntime
    from ._scheduling._module import CompiledScheduling, PreparedScheduling


def loaded(name: str) -> Any | None:
    """``lauren.<name>`` when something has imported it, else ``None``.

    Goes through :func:`importlib.import_module` so that a module another thread is still
    importing is waited for rather than returned half-initialised.
    """
    full_name = f"{__package__}.{name}"
    return importlib.import_module(full_name) if full_name in sys.modules else None


#: The built-in pagination defaults, as every reader of ``LaurenApp._pagination`` accepts them.
PAGINATION_DEFAULTS: Any = None


def resolve_pagination(config: Any, *, public_origin: str | None = None) -> Any:
    """``pagination=`` (:func:`lauren._pagination._config.resolve_app`).

    ``None`` stands for the built-in defaults, which is what rendering a page falls back to.
    """
    if config is None and not public_origin and loaded("_pagination._config") is None:
        return None
    from ._pagination._config import resolve_app

    return resolve_app(config, public_origin=public_origin)


def is_paging_annotation(annotation: Any) -> bool:
    """``OffsetPagination`` and friends (:func:`lauren._pagination._params.is_paging_annotation`)."""
    params = loaded("_pagination._params")
    return params is not None and bool(params.is_paging_annotation(annotation))


def build_pagination_plan(annotation: Any, app_config: Any, compiler: Any, **options: Any) -> Any:
    """The plan of a parameter :func:`is_paging_annotation` accepted (``_params.build_plan``)."""
    from ._pagination._config import BUILTIN_DEFAULTS
    from ._pagination._params import build_plan

    return build_plan(annotation, app_config or BUILTIN_DEFAULTS, compiler, **options)


def page_type(annotation: Any) -> tuple[type, Any] | None:
    """``Page[T]`` / ``CursorPage[T]`` (:func:`lauren._pagination._page.page_type`)."""
    page = loaded("_pagination._page")
    found: tuple[type, Any] | None = page.page_type(annotation) if page is not None else None
    return found


def install_stores(graph: Any, container: Any) -> None:
    """``StoresModule.for_root`` (:func:`lauren._stores._module.install_stores`)."""
    stores = loaded("_stores._module")
    if stores is not None:
        stores.install_stores(graph, container)


def install_config(graph: Any, container: Any, *, logger: Any) -> PendingConfig | None:
    """``ConfigModule`` (:func:`lauren._config._module.install_config`)."""
    config = loaded("_config._module")
    pending: PendingConfig | None = (
        config.install_config(graph, container, logger=logger) if config is not None else None
    )
    return pending


class _NoScheduling:
    """What :func:`compile_scheduling` returns when no job or hosted service can exist."""

    def build(self, app: Any, **_: Any) -> None:
        return None


def prepare_scheduling(graph: Any, container: Any) -> PreparedScheduling | None:
    """``ScheduleModule`` (:func:`lauren._scheduling._module.prepare_scheduling`)."""
    # The decorators alone are enough: a job without ``ScheduleModule`` is a startup error.
    if loaded("_scheduling._decorators") is None:
        return None
    from ._scheduling._module import prepare_scheduling as prepare

    return prepare(graph, container)


def compile_scheduling(
    discovery: Any, prepared: PreparedScheduling | None
) -> CompiledScheduling | _NoScheduling:
    """``@interval``, ``@cron``, ``@run_once`` and ``@hosted_service`` (``compile_scheduling``)."""
    if prepared is None:
        return _NoScheduling()
    from ._scheduling._module import compile_scheduling as compile_

    return compile_(discovery, prepared)


def install_health(graph: Any, container: Any) -> HealthRuntime | None:
    """``HealthModule`` (:func:`lauren._health._module.install_health`)."""
    health = loaded("_health._module")
    runtime: HealthRuntime | None = health.install_health(graph, container) if health is not None else None
    return runtime


def compile_health(runtime: HealthRuntime | None, discovery: Any, container: Any, *, logger: Any) -> None:
    """``@health_check`` (:func:`lauren._health._module.compile_health`)."""
    health = loaded("_health._module")
    if health is not None:
        health.compile_health(runtime, discovery, container, logger=logger)


def install_cache(graph: Any, container: Any, *, encoder: Any) -> None:
    """``CacheModule`` (:func:`lauren._cache._module.install_cache`)."""
    cache = loaded("_cache._module")
    if cache is not None:
        cache.install_cache(graph, container, encoder=encoder)


def compile_cache_routes(
    compiled_handlers: dict[tuple[str, str], Any], container: Any, *, logger: Any
) -> None:
    """``@cache_response`` / ``@idempotent`` (:func:`lauren._cache._module.compile_cache_routes`)."""
    cache = loaded("_cache._module")
    if cache is not None:
        cache.compile_cache_routes(compiled_handlers, container, logger=logger)


def install_channels(graph: Any, container: Any) -> Channels | None:
    """``ChannelsModule`` (:func:`lauren._channels._module.install_channels`), or, for an app that
    has a gateway and no hub, a plain ``BroadcastGroup``."""
    channels = loaded("_channels._module")
    hub: Channels | None = channels.install_channels(graph, container) if channels is not None else None
    if hub is None:
        websockets = loaded("websockets")
        if (
            websockets is not None
            and not container.has_provider(websockets.BroadcastGroup)
            and any(websockets.is_ws_controller(cls) for cls in graph.iter_controllers())
        ):
            container.register_instance(websockets.BroadcastGroup, websockets.BroadcastGroup())
    return hub


def compile_gateways(module_graph: Any, container: Any, **options: Any) -> dict[str, Any]:
    """``@ws_controller`` gateways (:func:`lauren._ws_runtime.compile_gateways`)."""
    if loaded("websockets") is None:
        return {}
    from ._ws_runtime import compile_gateways as compile_

    return compile_(module_graph, container, **options)


def compile_commands(discovery: Any) -> Any:
    """``@command`` methods (:func:`lauren._commands._compile.compile_commands`)."""
    if loaded("_commands._meta") is None:
        from ._commands._registry import CommandRegistry

        return CommandRegistry()
    from ._commands._compile import compile_commands as compile_

    return compile_(discovery)


__all__ = [
    "PAGINATION_DEFAULTS",
    "build_pagination_plan",
    "compile_cache_routes",
    "compile_commands",
    "compile_gateways",
    "compile_health",
    "compile_scheduling",
    "install_cache",
    "install_channels",
    "install_config",
    "install_health",
    "install_stores",
    "is_paging_annotation",
    "loaded",
    "page_type",
    "prepare_scheduling",
    "resolve_pagination",
]

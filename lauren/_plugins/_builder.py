"""``LaurenPlugin``, ``AppBuilder`` and the plugin phase of ``LaurenFactory.create`` (F25).

A plugin is installed with one line, ``LaurenFactory.create(AppModule, plugins=[...])``.
Before the module graph is built the factory hands each plugin, in list order, an
:class:`AppBuilder` — the only thing a plugin can touch. The builder records
*additive* contributions (global middlewares, guards, providers, modules, mounts,
lifecycle callbacks, OpenAPI and manifest contributions) and a few *exclusive*
setters, with the plugin's name attached to each so a conflict names both parties.
Nothing a plugin does reaches the request path: its contributions are the ordinary
middlewares / guards / providers the existing dispatch already handles.

The factory applies the recorded :class:`PluginRun` at fixed seams:

* global middlewares are ordered ``[plugin "outermost"] + [session engine] +
  [plugin "outer"] + [user global_middlewares] + [plugin "inner"]``;
* the other global lists are the user's list followed by the plugins' (plugin order);
* plugin modules are imported by a synthetic root wrapping the user's root module;
* ``on_startup`` / ``on_shutdown`` callbacks and ``on_app_built`` run on the built app.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable, Iterable, Literal, Protocol, Sequence, runtime_checkable

from ..decorators import MODULE_META, module
from ..exceptions import DecoratorUsageError, StartupError
from ._options import AppOptions

if TYPE_CHECKING:
    from .._asgi import LaurenApp
    from ..openapi import OpenAPIConfig

#: Where a plugin's global middleware sits relative to the session engine and the user's list.
Position = Literal["outermost", "outer", "inner"]
POSITIONS: tuple[str, ...] = ("outermost", "outer", "inner")

#: Manifest section names the framework itself writes.
_RESERVED_SECTIONS = frozenset({"plugins", "global_modules"})


@runtime_checkable
class LaurenPlugin(Protocol):
    """What a package implements to install itself into an application.

    Subclassing is optional — any object with a ``name`` and an ``on_app_init``
    method is a plugin; ``requires`` and ``on_app_built`` are optional::

        class CorsPlugin(LaurenPlugin):
            name = "lauren-cors"

            def __init__(self, *, allow_origins: list[str]) -> None:
                self._origins = allow_origins

            def on_app_init(self, app: AppBuilder) -> None:
                app.add_global_middleware(cors(self._origins), position="outer")

        app = LaurenFactory.create(AppModule, plugins=[CorsPlugin(allow_origins=["https://example.com"])])

    ``name`` identifies the plugin (default: the class name): two different
    instances with one name fail startup (``reason="duplicate_plugin"``); the same instance listed twice is
    installed once. ``requires`` names plugins that must appear *earlier* in
    ``plugins=[...]`` (``reason="plugin_dependency"``). ``on_app_init`` runs
    synchronously, in list order, before the module graph is built;
    ``on_app_built`` receives the finished :class:`~lauren.LaurenApp` (register
    app-scoped signal listeners there). An exception in either is re-raised as a
    :class:`~lauren.exceptions.StartupError` naming the plugin and the phase.
    """

    name: str = ""
    requires: tuple[str, ...] = ()

    def on_app_init(self, app: AppBuilder) -> None:
        """Contribute to the application through ``app``; runs before the module graph is built."""
        raise NotImplementedError

    def on_app_built(self, app: LaurenApp) -> None:
        """Optional: use the finished application (default: nothing)."""
        return None


@dataclass(slots=True)
class _Contribution:
    """One recorded value and the plugin that contributed it."""

    plugin: str
    value: Any
    extra: Any = None


@dataclass(slots=True)
class _State:
    """Everything the builders recorded, shared by every plugin of one build."""

    middlewares: dict[str, list[_Contribution]] = field(
        default_factory=lambda: {position: [] for position in POSITIONS}
    )
    guards: list[_Contribution] = field(default_factory=list)
    interceptors: list[_Contribution] = field(default_factory=list)
    exception_handlers: list[_Contribution] = field(default_factory=list)
    ws_guards: list[_Contribution] = field(default_factory=list)
    ws_interceptors: list[_Contribution] = field(default_factory=list)
    providers: list[_Contribution] = field(default_factory=list)
    modules: list[_Contribution] = field(default_factory=list)
    mounts: list[_Contribution] = field(default_factory=list)
    startup: list[_Contribution] = field(default_factory=list)
    shutdown: list[_Contribution] = field(default_factory=list)
    openapi: list[_Contribution] = field(default_factory=list)
    sections: dict[str, _Contribution] = field(default_factory=dict)
    advisories: list[_Contribution] = field(default_factory=list)
    json_encoder: _Contribution | None = None
    error_format: _Contribution | None = None


def _conflict(plugin: str, option: str, other: str) -> StartupError:
    return StartupError(
        f"plugin {plugin!r} cannot set {option}: it is already set by {other}",
        detail={
            "reason": "option_conflict",
            "option": option,
            "plugin": plugin,
            "phase": "on_app_init",
            "conflicts_with": other,
        },
    )


def _require_class(plugin: str, what: str, value: Any) -> None:
    if not isinstance(value, type):
        raise DecoratorUsageError(
            f"plugin {plugin!r}: {what} expects a class, got {value!r}",
            detail={"reason": "invalid_plugin_contribution", "plugin": plugin, "got": repr(value)},
        )


def _require_callable(plugin: str, what: str, value: Any) -> None:
    if not callable(value):
        raise DecoratorUsageError(
            f"plugin {plugin!r}: {what} expects a callable, got {value!r}",
            detail={"reason": "invalid_plugin_contribution", "plugin": plugin, "got": repr(value)},
        )


class AppBuilder:
    """The only thing a plugin can touch before the module graph is built.

    Contributions are additive; the two exclusive setters
    (:meth:`set_json_encoder`, :meth:`set_error_format`) fail startup when a second
    plugin, or an explicit application option, already chose a value. The factory
    validates what is contributed exactly as it validates the user's own lists.
    """

    __slots__ = ("_options", "_plugin", "_state")

    def __init__(self, plugin: str, state: _State, options: AppOptions) -> None:
        self._plugin = plugin
        self._state = state
        self._options = options

    @property
    def options(self) -> AppOptions:
        """The resolved, read-only application options (e.g. ``app.options.sessions is not None``)."""
        return self._options

    # -- global policy --------------------------------------------------------

    def add_global_middleware(self, cls: type, *, position: Position = "outer") -> None:
        """Add a global middleware class at ``position``.

        ``"outermost"`` runs before the core session engine, ``"outer"`` (the
        default) after it and before the user's ``global_middlewares``, and
        ``"inner"`` after the user's list. Within a position plugins keep their
        list order, then their call order.
        """
        _require_class(self._plugin, "add_global_middleware()", cls)
        if position not in POSITIONS:
            raise DecoratorUsageError(
                f"plugin {self._plugin!r}: position must be one of {', '.join(map(repr, POSITIONS))}, "
                f"got {position!r}",
                detail={"reason": "invalid_position", "plugin": self._plugin, "got": repr(position)},
            )
        self._state.middlewares[position].append(_Contribution(self._plugin, cls))

    def add_global_guard(self, cls: type) -> None:
        """Add a global guard class (after the user's ``global_guards``)."""
        _require_class(self._plugin, "add_global_guard()", cls)
        self._state.guards.append(_Contribution(self._plugin, cls))

    def add_global_interceptor(self, cls: type) -> None:
        """Add a global interceptor class (after the user's ``global_interceptors``)."""
        _require_class(self._plugin, "add_global_interceptor()", cls)
        self._state.interceptors.append(_Contribution(self._plugin, cls))

    def add_global_exception_handler(self, handler: Any) -> None:
        """Add a global ``@exception_handler`` (after the user's ``global_exception_handlers``)."""
        self._state.exception_handlers.append(_Contribution(self._plugin, handler))

    def add_global_ws_guard(self, cls: type) -> None:
        """Add a global WebSocket guard class (after the user's ``global_ws_guards``)."""
        _require_class(self._plugin, "add_global_ws_guard()", cls)
        self._state.ws_guards.append(_Contribution(self._plugin, cls))

    def add_global_ws_interceptor(self, cls: type) -> None:
        """Add a global WebSocket interceptor class (after the user's ``global_ws_interceptors``)."""
        _require_class(self._plugin, "add_global_ws_interceptor()", cls)
        self._state.ws_interceptors.append(_Contribution(self._plugin, cls))

    # -- providers, modules, mounts --------------------------------------------

    def add_provider(self, provider: Any) -> None:
        """Register a global provider, visible to every module (like ``global_providers=``)."""
        self._state.providers.append(_Contribution(self._plugin, provider))

    def add_module(self, module_cls: type, *, is_global: bool = False) -> None:
        """Import ``module_cls`` into the application.

        The module joins the graph through a synthetic root that wraps the user's
        root module. ``is_global=True`` exposes its exports to every module
        without an import (see ``@module(is_global=True)``).
        """
        if not isinstance(module_cls, type) or MODULE_META not in vars(module_cls):
            raise DecoratorUsageError(
                f"plugin {self._plugin!r}: add_module() expects a @module class, got {module_cls!r}",
                detail={
                    "reason": "invalid_plugin_contribution",
                    "plugin": self._plugin,
                    "got": repr(module_cls),
                },
            )
        self._state.modules.append(_Contribution(self._plugin, module_cls, is_global))

    def mount(self, path: str, app: Any, *, lifespan: bool = True) -> None:
        """Mount an ASGI sub-application, like :meth:`LaurenApp.mount` (started with the app)."""
        if not isinstance(path, str) or not path.strip("/"):
            raise DecoratorUsageError(
                f"plugin {self._plugin!r}: mount() needs a non-empty path, got {path!r}",
                detail={"reason": "invalid_plugin_contribution", "plugin": self._plugin, "got": repr(path)},
            )
        prefix = "/" + path.strip("/")
        owners = {taken: "the application (mounts=)" for taken in _normalized(self._options.mounts or {})}
        owners.update({item.value: f"plugin {item.plugin!r}" for item in self._state.mounts})
        if prefix in owners:
            raise _conflict(self._plugin, f"mount {prefix!r}", owners[prefix])
        self._state.mounts.append(_Contribution(self._plugin, prefix, (app, lifespan)))

    # -- exclusive settings --------------------------------------------------------

    def set_json_encoder(self, encoder: Any) -> None:
        """Choose the app-wide JSON encoder. Exclusive: fails when another plugin or ``json_encoder=`` did."""
        if not hasattr(encoder, "encode"):
            raise DecoratorUsageError(
                f"plugin {self._plugin!r}: set_json_encoder() expects a JSON encoder, got {encoder!r}",
                detail={
                    "reason": "invalid_plugin_contribution",
                    "plugin": self._plugin,
                    "got": repr(encoder),
                },
            )
        if self._options.json_encoder is not None:
            raise _conflict(self._plugin, "json_encoder", "the application (json_encoder=)")
        if self._state.json_encoder is not None:
            raise _conflict(self._plugin, "json_encoder", f"plugin {self._state.json_encoder.plugin!r}")
        self._state.json_encoder = _Contribution(self._plugin, encoder)

    def set_error_format(self, error_format: str) -> None:
        """Choose the error wire shape. Exclusive: fails when another plugin or ``error_format=`` did."""
        if not isinstance(error_format, str) or not error_format:
            raise DecoratorUsageError(
                f"plugin {self._plugin!r}: set_error_format() expects a non-empty string, got {error_format!r}",
                detail={
                    "reason": "invalid_plugin_contribution",
                    "plugin": self._plugin,
                    "got": repr(error_format),
                },
            )
        if self._options.error_format != "default":
            raise _conflict(self._plugin, "error_format", "the application (error_format=)")
        if self._state.error_format is not None:
            raise _conflict(self._plugin, "error_format", f"plugin {self._state.error_format.plugin!r}")
        self._state.error_format = _Contribution(self._plugin, error_format)

    # -- lifecycle and documents ---------------------------------------------------

    def on_startup(self, fn: Callable[[], Any]) -> None:
        """Run ``fn`` (sync or async) during the app's startup, after every ``@post_construct`` hook."""
        _require_callable(self._plugin, "on_startup()", fn)
        self._state.startup.append(_Contribution(self._plugin, fn))

    def on_shutdown(self, fn: Callable[[], Any]) -> None:
        """Run ``fn`` (sync or async) during graceful shutdown, like :meth:`LaurenApp.on_shutdown`."""
        _require_callable(self._plugin, "on_shutdown()", fn)
        self._state.shutdown.append(_Contribution(self._plugin, fn))

    def extend_openapi(self, fn: Callable[[dict[str, Any]], dict[str, Any] | None]) -> None:
        """Adjust the OpenAPI document: ``fn(doc)`` returns the document (or mutates it and returns ``None``).

        Applied when the cached document is built, after the framework's own
        content and the user's ``OpenAPIConfig.transformers``.
        """
        _require_callable(self._plugin, "extend_openapi()", fn)
        self._state.openapi.append(_Contribution(self._plugin, fn))

    def add_manifest_section(self, name: str, fn: Callable[[LaurenApp], Any]) -> None:
        """Add a section to ``app.describe()``: ``fn(app)`` returns JSON-safe data."""
        _require_callable(self._plugin, "add_manifest_section()", fn)
        if not isinstance(name, str) or not name or name in _RESERVED_SECTIONS:
            raise DecoratorUsageError(
                f"plugin {self._plugin!r}: manifest section name must be a non-empty string other than "
                f"{', '.join(sorted(_RESERVED_SECTIONS))}; got {name!r}",
                detail={"reason": "invalid_plugin_contribution", "plugin": self._plugin, "got": repr(name)},
            )
        taken = self._state.sections.get(name)
        if taken is not None:
            raise _conflict(self._plugin, f"manifest section {name!r}", f"plugin {taken.plugin!r}")
        self._state.sections[name] = _Contribution(self._plugin, fn)

    def add_advisory(self, message: str, *, code: str = "advisory") -> None:
        """Record a startup advisory: logged as a warning and listed in ``app.describe()``."""
        if not isinstance(message, str) or not message:
            raise DecoratorUsageError(
                f"plugin {self._plugin!r}: add_advisory() expects a message string, got {message!r}",
                detail={
                    "reason": "invalid_plugin_contribution",
                    "plugin": self._plugin,
                    "got": repr(message),
                },
            )
        self._state.advisories.append(_Contribution(self._plugin, message, code))


def _normalized(mounts: Any) -> list[str]:
    return ["/" + str(prefix).strip("/") for prefix in mounts]


# ---------------------------------------------------------------------------
# The result of the plugin phase
# ---------------------------------------------------------------------------


def _values(items: Iterable[_Contribution]) -> list[Any]:
    return [item.value for item in items]


def _named(plugin: str, fn: Callable[[], Any]) -> Callable[[], Any]:
    """Wrap a lifecycle callback so failures and logs name its plugin."""
    label = f"{plugin}:{getattr(fn, '__name__', type(fn).__name__)}"

    def hook() -> Any:
        return fn()

    hook.__name__ = label
    return hook


@dataclass(slots=True)
class PluginRun:
    """What the plugin phase produced; ``LaurenFactory.create`` applies it at its seams."""

    plugins: tuple[tuple[str, Any], ...]
    #: The module to compile: the user's root, or a synthetic root importing it and the plugins' modules.
    root_module: type
    #: The root module the application declared.
    user_root: type
    state: _State
    #: Modules plugins marked ``is_global=True``.
    global_modules: frozenset[type] = frozenset()

    # -- applied before the graph is built ------------------------------------------

    @property
    def outermost_count(self) -> int:
        """How many plugin middlewares sit before the session engine."""
        return len(self.state.middlewares["outermost"])

    def middlewares(self, user: Iterable[type] | None) -> list[type]:
        """``outermost + outer + user + inner`` (the session engine goes after ``outermost``)."""
        state = self.state.middlewares
        return [
            *_values(state["outermost"]),
            *_values(state["outer"]),
            *(user or ()),
            *_values(state["inner"]),
        ]

    def extend(self, kind: str, user: Iterable[Any] | None) -> list[Any]:
        """The user's list followed by the plugins' ``kind`` contributions (plugin order)."""
        return [*(user or ()), *_values(getattr(self.state, kind))]

    @property
    def json_encoder(self) -> Any:
        return self.state.json_encoder.value if self.state.json_encoder is not None else None

    @property
    def error_format(self) -> str | None:
        return self.state.error_format.value if self.state.error_format is not None else None

    def extend_openapi(self, config: OpenAPIConfig) -> OpenAPIConfig:
        """``config`` with the plugins' ``extend_openapi`` functions appended as transformers."""
        if not self.state.openapi:
            return config
        import dataclasses

        extras = tuple(_openapi_transformer(item.value) for item in self.state.openapi)
        return dataclasses.replace(config, transformers=(*config.transformers, *extras))

    # -- applied to the built app ----------------------------------------------------

    def finish(self, app: LaurenApp) -> None:
        """Wire lifecycle callbacks and mounts, then call every ``on_app_built``."""
        app._plugin_run = self
        for item in self.state.mounts:
            sub, lifespan = item.extra
            app.mount(item.value, sub, lifespan=lifespan)
        app._startup_hooks.extend(_named(item.plugin, item.value) for item in self.state.startup)
        for item in self.state.shutdown:
            app.on_shutdown(_named(item.plugin, item.value))
        for advisory in self.state.advisories:
            message = f"plugin {advisory.plugin!r}: {advisory.value}"
            app.logger.warn(message, context="Plugin", plugin=advisory.plugin, code=advisory.extra)
        for name, plugin in self.plugins:
            built = getattr(plugin, "on_app_built", None)
            if built is None:
                continue
            try:
                built(app)
            except Exception as exc:
                raise plugin_error(name, "on_app_built", exc) from exc

    # -- reflection ---------------------------------------------------------------------

    def manifest_sections(self, app: LaurenApp, safe: Callable[[Any], Any]) -> dict[str, Any]:
        """The ``plugins`` section plus every plugin-contributed section (values made JSON-safe by ``safe``)."""
        positions = {
            position: [_dotted(item.value) for item in self.state.middlewares[position]]
            for position in POSITIONS
        }
        sections: dict[str, Any] = {
            "plugins": {
                "installed": [
                    {
                        "name": name,
                        "class": _dotted(type(plugin)),
                        "requires": list(getattr(plugin, "requires", ()) or ()),
                    }
                    for name, plugin in self.plugins
                ],
                "middlewares": positions,
                "modules": [
                    {"module": _dotted(item.value), "plugin": item.plugin, "global": bool(item.extra)}
                    for item in self.state.modules
                ],
                "mounts": [{"prefix": item.value, "plugin": item.plugin} for item in self.state.mounts],
                "advisories": [
                    {"plugin": item.plugin, "code": item.extra, "message": item.value}
                    for item in self.state.advisories
                ],
            }
        }
        for name, item in self.state.sections.items():
            try:
                sections[name] = safe(item.value(app))
            except Exception as exc:
                raise plugin_error(item.plugin, f"manifest section {name!r}", exc) from exc
        return sections


def _dotted(obj: Any) -> str:
    return f"{getattr(obj, '__module__', '?')}.{getattr(obj, '__qualname__', repr(obj))}"


def _openapi_transformer(
    fn: Callable[[dict[str, Any]], dict[str, Any] | None],
) -> Callable[[dict[str, Any], Any], None]:
    """Adapt ``fn(doc) -> doc`` to the in-place ``transformer(doc, ctx)`` shape of ``OpenAPIConfig``."""

    def transform(document: dict[str, Any], _context: Any) -> None:
        result = fn(document)
        if result is not None and result is not document:
            document.clear()
            document.update(result)

    transform.__name__ = getattr(fn, "__name__", "extend_openapi")
    return transform


def plugin_error(plugin: str, phase: str, exc: BaseException) -> StartupError:
    """A :class:`StartupError` naming the plugin and the phase an exception escaped from."""
    return StartupError(
        f"plugin {plugin!r} failed in {phase}: {type(exc).__name__}: {exc}",
        detail={"reason": "plugin_error", "plugin": plugin, "phase": phase, "error": type(exc).__name__},
    )


# ---------------------------------------------------------------------------
# Running the plugin phase
# ---------------------------------------------------------------------------


def _plugin_name(plugin: Any) -> str:
    name = getattr(plugin, "name", None)
    return name if isinstance(name, str) and name else type(plugin).__name__


def run_plugins(plugins: Sequence[Any], root_module: type, options: AppOptions) -> PluginRun:
    """Validate ``plugins``, run their ``on_app_init`` in order and return what they contributed.

    Raises :class:`~lauren.exceptions.StartupError` with ``detail["reason"]`` one of
    ``invalid_plugin``, ``duplicate_plugin``, ``plugin_dependency``,
    ``option_conflict`` or ``plugin_error`` (an exception inside a hook, chained).
    """
    ordered: list[tuple[str, Any]] = []
    seen: dict[str, Any] = {}
    for index, plugin in enumerate(plugins):
        if isinstance(plugin, type) or not callable(getattr(plugin, "on_app_init", None)):
            raise StartupError(
                f"plugins[{index}] is not a plugin: {plugin!r}; pass an instance with a name and "
                "an on_app_init(app: AppBuilder) method"
                + (
                    " (a class was passed; did you mean to instantiate it?)"
                    if isinstance(plugin, type)
                    else ""
                ),
                detail={"reason": "invalid_plugin", "index": index, "got": repr(plugin)},
            )
        requires = getattr(plugin, "requires", ()) or ()
        if isinstance(requires, str) or not all(isinstance(item, str) for item in requires):
            raise StartupError(
                f"plugin {_plugin_name(plugin)!r}: requires must be a tuple of plugin names, got {requires!r}",
                detail={"reason": "invalid_plugin", "plugin": _plugin_name(plugin), "index": index},
            )
        name = _plugin_name(plugin)
        earlier = seen.get(name)
        if earlier is plugin:
            continue  # the same instance listed twice is installed once
        if earlier is not None:
            raise StartupError(
                f"two different plugins are named {name!r} (plugins[{index}] and an earlier one); "
                "give them distinct names or list the same instance once",
                detail={"reason": "duplicate_plugin", "plugin": name, "index": index},
            )
        seen[name] = plugin
        ordered.append((name, plugin))

    position = {name: index for index, (name, _) in enumerate(ordered)}
    for index, (name, plugin) in enumerate(ordered):
        for required in getattr(plugin, "requires", ()) or ():
            where = position.get(required)
            if where is None or where > index:
                raise StartupError(
                    f"plugin {name!r} requires {required!r}, which "
                    + (
                        "is not installed"
                        if where is None
                        else "is listed after it; list required plugins first"
                    ),
                    detail={
                        "reason": "plugin_dependency",
                        "plugin": name,
                        "requires": required,
                        "problem": "missing" if where is None else "misordered",
                    },
                )

    state = _State()
    for name, plugin in ordered:
        try:
            plugin.on_app_init(AppBuilder(name, state, options))
        except StartupError as exc:
            if exc.detail.get("plugin") == name and exc.detail.get("phase") == "on_app_init":
                raise
            raise plugin_error(name, "on_app_init", exc) from exc
        except Exception as exc:
            raise plugin_error(name, "on_app_init", exc) from exc

    modules = [item.value for item in state.modules]
    run = PluginRun(
        plugins=tuple(ordered),
        root_module=_wrap_root(root_module, modules),
        user_root=root_module,
        state=state,
        global_modules=frozenset(item.value for item in state.modules if item.extra),
    )
    return run


def _wrap_root(root_module: type, modules: list[type]) -> type:
    """The user's root, or a synthetic root importing it together with the plugins' modules."""
    if not modules:
        return root_module
    wrapper = type("_PluginRoot", (), {"__module__": root_module.__module__, "__qualname__": "_PluginRoot"})
    module(imports=[root_module, *dict.fromkeys(modules)])(wrapper)
    return wrapper


__all__ = [
    "AppBuilder",
    "LaurenPlugin",
    "POSITIONS",
    "PluginRun",
    "Position",
    "plugin_error",
    "run_plugins",
]

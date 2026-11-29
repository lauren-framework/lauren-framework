"""Effective path composition: global prefix, module prefix, controller prefix, route path.

``global_prefix + routing-tree path + module prefix + controller prefix + route path``
is computed once in Phase 5 (HTTP routes) and Phase 5b (WebSocket gateways) by a
:class:`RouteComposer`; the router only ever sees the final template. The composer
also owns ``global_prefix_exclude=`` (modules, controllers and exact pre-prefix paths)
and enriches a route conflict with the handlers and modules involved.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import Any

from ..exceptions import RouterConflictError, StartupError


def _normalize(*parts: str) -> str:
    pieces = [stripped for part in parts if part and (stripped := part.strip("/"))]
    return "/" + "/".join(pieces) if pieces else "/"


def compose_route_path(prefixes: Sequence[str], controller_prefix: str, route_path: str) -> str:
    """Join ``prefixes`` (outermost first), the controller prefix and the route path.

    The result is normalised (one ``/`` between segments, always a leading one).
    A trailing slash is kept when the innermost declared piece ends with one: a
    route path of ``"/"`` names the prefix itself, so the slash then comes from
    the controller prefix, else from the nearest prefix that has one. The router
    drops it again under ``trailing_slash="ignore"`` (the default).
    """
    full = _normalize(*prefixes, controller_prefix, route_path)
    declared = next(
        (part for part in (route_path, controller_prefix, *reversed(prefixes)) if part.strip("/")), ""
    )
    if full != "/" and declared.endswith("/"):
        full += "/"
    return full


def check_global_prefix(value: Any) -> str:
    """Validate ``LaurenFactory.create(global_prefix=...)``: ``""``/``None`` or a path starting with ``/``."""
    if value is None:
        return ""
    problem: str | None = None
    if not isinstance(value, str):
        problem = f"global_prefix must be a string such as '/api', got {type(value).__name__}"
    elif value and not value.startswith("/"):
        problem = (
            f"global_prefix {value!r} must be empty or start with '/' (did you mean '/{value.strip('/')}'?)"
        )
    else:
        from .._routing._converters import TemplateError, parse_template

        try:
            segments = parse_template(value, None, keep_trailing_slash=True, strict_names=False)
        except TemplateError as exc:
            problem = f"global_prefix {value!r} is not a valid path template: {exc}"
        else:
            if any(segment.kind == "wildcard" for segment in segments):
                problem = f"global_prefix {value!r} may not contain a wildcard"
    if problem is not None:
        raise StartupError(problem, detail={"reason": "invalid_global_prefix", "got": repr(value)})
    return value if value.strip("/") else ""


def _key(path: str) -> str:
    return _normalize(path)


def _describe_entry(entry: Any) -> str:
    """An exclusion entry as text for error details: a path as written, a class by name."""
    if isinstance(entry, str):
        return entry
    return str(getattr(entry, "__name__", None) or repr(entry))


class RouteComposer:
    """Composes final route templates for one app's module graph.

    Built once in ``LaurenFactory.create`` after Phase 1. ``global_prefix`` is
    ``""`` for no global prefix. ``exclude`` entries are module classes (every
    route of the module's own controllers), controller classes, or exact
    pre-prefix path templates; a ``HealthModule`` never gets the global prefix,
    because load-balancer probes should not move when an API prefix is added
    (a routing-tree ``Route`` path still moves it, on purpose).
    """

    def __init__(self, graph: Any, global_prefix: str = "", exclude: Any = None) -> None:
        self._graph = graph
        self._global = global_prefix
        self._excluded_controllers: set[type] = set()
        self._excluded_paths: dict[str, Any] = {}
        self._matched_paths: set[str] = set()
        self._exclude_health_modules()
        for entry in self._entries(exclude):
            self._add_exclusion(entry)

    @staticmethod
    def _entries(exclude: Any) -> list[Any]:
        if exclude is None:
            return []
        if isinstance(exclude, (str, type)):
            return [exclude]
        if not isinstance(exclude, Iterable):
            raise StartupError(
                f"global_prefix_exclude must be a list of modules, controllers or paths, got {exclude!r}",
                detail={"reason": "unknown_prefix_exclusion", "entry": _describe_entry(exclude)},
            )
        return list(exclude)

    def _exclude_health_modules(self) -> None:
        from .._health._module import HEALTH_OPTIONS_ATTR

        for module_cls, compiled in self._graph.modules.items():
            if HEALTH_OPTIONS_ATTR in module_cls.__dict__:
                self._excluded_controllers.update(compiled.controllers)

    def _add_exclusion(self, entry: Any) -> None:
        graph = self._graph
        if isinstance(entry, str) and entry.startswith("/"):
            self._excluded_paths[_key(entry)] = entry
        elif isinstance(entry, type) and entry in graph.modules:
            self._excluded_controllers.update(graph.modules[entry].controllers)
        elif isinstance(entry, type) and entry in graph._controller_owner:
            self._excluded_controllers.add(entry)
        elif isinstance(entry, type) and entry in graph.applied_substitutions:
            return
        else:
            raise StartupError(
                f"global_prefix_exclude entry {entry!r} is not a module or controller of this app, or a path "
                "starting with '/'; list module classes, controller classes or exact pre-prefix paths",
                detail={"reason": "unknown_prefix_exclusion", "entry": _describe_entry(entry)},
            )

    @property
    def global_prefix(self) -> str:
        return self._global

    def _compose(self, ctrl_cls: type, controller_prefix: str, route_path: str) -> tuple[str, bool]:
        """``(final template, whether the global prefix was applied)``."""
        module_prefix = self._graph.route_prefix(self._graph.module_for_controller(ctrl_cls))
        pre = compose_route_path((module_prefix,), controller_prefix, route_path)
        if not self._global:
            return pre, False
        key = _key(pre)
        if key in self._excluded_paths:
            self._matched_paths.add(key)
            return pre, False
        if ctrl_cls in self._excluded_controllers:
            return pre, False
        return compose_route_path((self._global, module_prefix), controller_prefix, route_path), True

    def http_path(self, ctrl_cls: type, controller_prefix: str, route_path: str) -> str:
        """The final template of one HTTP route of ``ctrl_cls``."""
        return self._compose(ctrl_cls, controller_prefix, route_path)[0]

    def ws_path(self, ctrl_cls: type, path: str) -> str:
        """The final template of ``ctrl_cls``'s WebSocket gateway; ``path`` itself when no prefix applies."""
        final, applied = self._compose(ctrl_cls, "", path)
        if applied or self._graph.route_prefix(self._graph.module_for_controller(ctrl_cls)):
            return final
        return path

    def verify(self) -> None:
        """Fail on an exact-path exclusion that no HTTP route or gateway matched (call after Phase 5b)."""
        if not self._global:
            return
        for key, entry in self._excluded_paths.items():
            if key not in self._matched_paths:
                raise StartupError(
                    f"global_prefix_exclude path {entry!r} matches no route or gateway: write the exact "
                    "template before the global prefix (module prefix + controller prefix + route path)",
                    detail={"reason": "unknown_prefix_exclusion", "entry": entry},
                )


def describe_conflict(
    exc: RouterConflictError,
    graph: Any,
    *,
    handler_class: type | None,
    handler: Any,
    existing_class: type | None,
    existing_handler: Any,
) -> None:
    """Name both handlers and the modules that own them in a conflict's ``detail``."""

    def label(cls: type | None, fn: Any) -> str:
        name = getattr(fn, "__qualname__", None) or getattr(cls, "__qualname__", None) or repr(fn)
        return str(name)

    handlers = [label(existing_class, existing_handler)] if existing_handler is not None else []
    modules: list[str] = []
    for cls in (existing_class, handler_class):
        owner = graph.module_for_controller(cls) if cls is not None else None
        if owner is not None:
            modules.append(owner.__name__)
    handlers.append(label(handler_class, handler))
    exc.detail["handlers"] = handlers
    exc.detail["modules"] = modules


__all__ = [
    "RouteComposer",
    "check_global_prefix",
    "compose_route_path",
    "describe_conflict",
]

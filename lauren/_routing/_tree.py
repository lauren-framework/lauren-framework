"""The routing tree: :class:`Route` nodes and :meth:`RouterModule.register`.

A module's ``imports=[...]`` is a dependency-injection edge: it may legitimately
appear in many places, so it cannot carry a URL meaning. Nesting feature areas
under shared prefixes and shared policies is declared separately, NestJS-style::

    @module(
        imports=[
            RouterModule.register(
                [
                    Route("/admin", AdminModule, children=[Route("/reports", ReportsModule)]),
                    Route("/public", PublicModule),
                ]
            ),
        ],
    )
    class AppModule: ...

``register`` returns a generated ``@module`` class (like ``StaticFilesModule.for_root``)
that imports every referenced module, so each feature module is listed once. The
tree itself is plain data on that class; the module graph reads it in Phase 1 and
computes every module's effective prefix and policy chain
(:mod:`lauren._modules._routing`).
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from typing import Any

from ..decorators import MODULE_META, _check_module_path, module
from ..exceptions import DecoratorUsageError

#: The attribute a generated routing-tree module carries (a tuple of :class:`Route`).
ROUTER_TREE_META = "__lauren_router_tree__"


@dataclass(frozen=True, slots=True)
class Route:
    """One node of a routing tree: a path segment, the module mounted there and its children.

    ``path`` is ``""`` or starts with ``"/"`` and may hold ``{param}`` segments
    (no wildcard). The module's effective prefix is the concatenation of the
    ``path`` of every node from the root of the tree down to its own, followed
    by the module's own ``prefix=``. A module's policies (guards, interceptors,
    middlewares, exception handlers, tags, metadata) also apply to the modules
    of its ``children``.
    """

    path: str
    module: type
    children: Sequence[Route] = ()

    def __post_init__(self) -> None:
        _check_module_path("Route", self.module, self.path, option="path")
        if not isinstance(self.module, type):
            raise DecoratorUsageError(
                f"Route({self.path!r}, ...): the module must be a @module class, got {self.module!r}",
                detail={"decorator": "Route", "option": "module", "reason": "invalid_route_module"},
            )
        if ROUTER_TREE_META in self.module.__dict__:
            raise DecoratorUsageError(
                f"Route({self.path!r}, {self.module.__name__}): a RouterModule.register(...) result is "
                "not a feature module; list its routes in one tree instead of nesting generated modules",
                detail={"decorator": "Route", "option": "module", "reason": "nested_router_module"},
            )
        if isinstance(self.children, (str, bytes)) or not isinstance(self.children, Iterable):
            raise DecoratorUsageError(
                f"Route({self.path!r}, {self.module.__name__}): children must be a list of Route, "
                f"got {self.children!r}",
                detail={"decorator": "Route", "option": "children", "reason": "invalid_children"},
            )
        children = tuple(self.children)
        for child in children:
            if not isinstance(child, Route):
                raise DecoratorUsageError(
                    f"Route({self.path!r}, {self.module.__name__}): every child must be a Route, got {child!r}",
                    detail={"decorator": "Route", "option": "children", "reason": "invalid_children"},
                )
        object.__setattr__(self, "children", children)


def walk_routes(
    routes: Iterable[Route], ancestors: tuple[Route, ...] = ()
) -> Iterator[tuple[Route, tuple[Route, ...]]]:
    """Yield every ``(node, ancestor nodes outermost first)`` of a tree, parents before children."""
    for route in routes:
        yield route, ancestors
        yield from walk_routes(route.children, (*ancestors, route))  # type: ignore[arg-type]


class RouterModule:
    """Builds the routing tree module: ``RouterModule.register([Route(...), ...])``."""

    __slots__ = ()

    @staticmethod
    def register(routes: Sequence[Route]) -> type:
        """Return a ``@module`` class that imports every module of ``routes`` and carries the tree.

        Import the result from a module of the application (usually the root).
        A module may appear in at most one tree position across the whole
        application (``StartupError``, ``reason="module_routed_twice"``).
        """
        if isinstance(routes, (str, bytes, Route)) or not isinstance(routes, Iterable):
            raise DecoratorUsageError(
                f"RouterModule.register(...) expects a list of Route, got {routes!r}",
                detail={"decorator": "RouterModule", "option": "routes", "reason": "invalid_routes"},
            )
        tree = tuple(routes)
        if not tree:
            raise DecoratorUsageError(
                "RouterModule.register([]) needs at least one Route",
                detail={"decorator": "RouterModule", "option": "routes", "reason": "empty_routes"},
            )
        for node in tree:
            if not isinstance(node, Route):
                raise DecoratorUsageError(
                    f"RouterModule.register(...) expects Route entries, got {node!r}",
                    detail={"decorator": "RouterModule", "option": "routes", "reason": "invalid_routes"},
                )
        modules: dict[type, None] = {}
        for node, _ in walk_routes(tree):
            modules.setdefault(node.module, None)
        label = ", ".join(route.path or "/" for route in tree)
        namespace: dict[str, Any] = {
            "__doc__": "Generated routing-tree module: imports every routed module and carries the tree.",
            "__module__": __name__,
            ROUTER_TREE_META: tree,
        }
        generated: type = module(imports=list(modules))(type(f"RouterModule[{label}]", (), namespace))
        return generated


def tree_of(module_cls: type) -> tuple[Route, ...] | None:
    """The routing tree a generated module carries (its own class only), or ``None``."""
    if MODULE_META not in module_cls.__dict__:
        return None
    tree: tuple[Route, ...] | None = module_cls.__dict__.get(ROUTER_TREE_META)
    return tree


__all__ = ["ROUTER_TREE_META", "Route", "RouterModule", "tree_of", "walk_routes"]

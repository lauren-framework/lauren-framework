"""Phase 1 routing facts: tree placements, effective prefixes, policy chains, ownership checks."""

from __future__ import annotations

import pytest

from lauren import (
    DecoratorUsageError,
    Route,
    RouterConflictError,
    RouterModule,
    StartupError,
    WebSocket,
    controller,
    exception_handler,
    get,
    module,
    on_message,
    ws_controller,
)
from lauren._deadline import UNSET_TIMEOUT
from lauren._di import DIContainer
from lauren._modules import ModuleGraph
from lauren._modules._routing import NO_POLICIES, ModulePolicies
from lauren._routing import Router
from lauren._routing._compose import RouteComposer, describe_conflict
from lauren._ws_runtime import compile_gateways
from lauren.logging import NullLogger


class G1:
    async def can_activate(self, ctx) -> bool:
        return True


class G2:
    async def can_activate(self, ctx) -> bool:
        return True


class G3:
    async def can_activate(self, ctx) -> bool:
        return True


class I1:
    async def intercept(self, ctx, call_handler):
        return await call_handler.handle()


class I2:
    async def intercept(self, ctx, call_handler):
        return await call_handler.handle()


@exception_handler(KeyError)
class H1:
    def catch(self, exc, request):
        return None


@exception_handler(ValueError)
class H2:
    def catch(self, exc, request):
        return None


@exception_handler(TypeError)
class H3:
    def catch(self, exc, request):
        return None


@controller("/c")
class Ctrl:
    @get("/")
    async def index(self) -> dict:
        return {}


def compile_graph(root: type, **kwargs: object) -> ModuleGraph:
    graph = ModuleGraph()
    graph.compile(root, **kwargs)  # type: ignore[arg-type]
    return graph


def test_a_flat_module_has_its_own_prefix_and_policies() -> None:
    @module(controllers=[Ctrl], prefix="/admin", guards=[G1], tags=["admin"])
    class Admin: ...

    graph = compile_graph(Admin)

    assert graph.route_prefix(Admin) == "/admin"
    assert graph.placement(Admin) is None
    policies = graph.policies_for(Admin)
    assert policies.guards == (G1,)
    assert policies.tags == ("admin",)
    assert policies.chain == (Admin,)


def test_modules_that_declare_nothing_route_exactly_as_before() -> None:
    @module(controllers=[Ctrl])
    class Plain: ...

    graph = compile_graph(Plain)

    assert graph.route_prefix(Plain) == ""
    policies = graph.policies_for(Plain)
    assert policies == ModulePolicies(chain=(Plain,))
    assert policies.nearest("__lauren_cache_control__") is None
    assert graph.policies_for(None) == NO_POLICIES == ModulePolicies()
    assert graph.route_prefix(None) == ""
    assert graph.placement(None) is None
    assert graph.route_prefix(type("Unknown", (), {})) == ""


def test_imports_never_propagate_a_prefix_or_policies() -> None:
    @module(prefix="/inner", guards=[G1])
    class Inner: ...

    @module(imports=[Inner], prefix="/outer", guards=[G2])
    class Outer: ...

    graph = compile_graph(Outer)

    assert graph.route_prefix(Inner) == "/inner"
    assert graph.route_prefix(Outer) == "/outer"
    assert graph.policies_for(Inner).guards == (G1,)
    assert graph.policies_for(Outer).guards == (G2,)


def test_the_tree_path_comes_before_the_module_prefix() -> None:
    @module(controllers=[Ctrl], prefix="/v1")
    class Reports: ...

    @module(prefix="/ignored-by-children")
    class Admin: ...

    @module(imports=[RouterModule.register([Route("/admin", Admin, children=[Route("/reports", Reports)])])])
    class App: ...

    graph = compile_graph(App)

    assert graph.route_prefix(Admin) == "/admin/ignored-by-children"
    # An ancestor contributes its Route.path only, never its own prefix=.
    assert graph.route_prefix(Reports) == "/admin/reports/v1"
    placement = graph.placement(Reports)
    assert placement is not None
    assert (placement.tree_path, placement.ancestors) == ("/admin/reports", (Admin,))


def test_ancestor_policies_apply_outside_the_modules_own() -> None:
    @module(guards=[G1], interceptors=[I1], middlewares=[], exception_handlers=[H1], tags=["admin"])
    class Admin: ...

    @module(guards=[G2], interceptors=[I2], exception_handlers=[H2, H3])
    class Reports: ...

    @module(
        imports=[RouterModule.register([Route("/admin", Admin, children=[Route("/reports", Reports)])])],
        guards=[G3],
    )
    class App: ...

    graph = compile_graph(App)

    reports = graph.policies_for(Reports)
    assert reports.chain == (Admin, Reports)
    assert reports.guards == (G1, G2)
    assert reports.interceptors == (I1, I2)
    # Exception handlers are consulted inner to outer; a module's own list keeps its declared order.
    assert reports.exception_handlers == (H2, H3, H1)
    # Tags: the closest module of the chain that declares any.
    assert reports.tags == ("admin",)
    # The root module is not in the tree, so its guards are not ancestors' guards.
    assert graph.policies_for(App).guards == (G3,)
    assert graph.policies_for(Admin).guards == (G1,)


def test_the_closest_module_wins_tags_and_lifetime_defaults() -> None:
    @module(tags=["outer"], on_disconnect="cancel", timeout=10.0)
    class Outer: ...

    @module(tags=["inner"], timeout=None)
    class Inner: ...

    @module()
    class Silent: ...

    @module(
        imports=[
            RouterModule.register(
                [Route("/o", Outer, children=[Route("/i", Inner), Route("/s", Silent)])],
            )
        ]
    )
    class App: ...

    graph = compile_graph(App)

    inner = graph.policies_for(Inner)
    assert (inner.tags, inner.on_disconnect, inner.timeout) == (("inner",), "cancel", None)
    silent = graph.policies_for(Silent)
    assert (silent.tags, silent.on_disconnect, silent.timeout) == (("outer",), "cancel", 10.0)
    assert graph.policies_for(App).timeout is UNSET_TIMEOUT


def test_metadata_levels_are_one_per_declaring_module_outermost_first() -> None:
    @module(metadata={"audit": True})
    class Outer: ...

    @module()
    class Quiet: ...

    @module(metadata={"audit": False, "tier": 2})
    class Inner: ...

    @module(
        imports=[
            RouterModule.register(
                [Route("/o", Outer, children=[Route("/q", Quiet, children=[Route("/i", Inner)])])],
            )
        ]
    )
    class App: ...

    graph = compile_graph(App)

    levels = graph.policies_for(Inner).metadata_levels
    assert [label.split(".")[-1] for label, _, _ in levels] == ["Outer", "Inner"]
    assert [dict(values) for _, values, _ in levels] == [{"audit": True}, {"audit": False, "tier": 2}]
    assert graph.policies_for(Quiet).metadata_levels == graph.policies_for(Outer).metadata_levels


def test_policy_classes_lists_every_class_a_module_names_once() -> None:
    @module(guards=[G1], interceptors=[I1], exception_handlers=[H1])
    class A: ...

    @module(guards=[G1, G2], exception_handlers=[H2])
    class B: ...

    @module(imports=[A, B])
    class App: ...

    assert compile_graph(App).policy_classes() == [G1, I1, H1, G2, H2]


def test_a_controller_declared_in_two_modules_is_rejected_naming_both() -> None:
    @module(controllers=[Ctrl])
    class First: ...

    @module(controllers=[Ctrl])
    class Second: ...

    @module(imports=[First, Second])
    class App: ...

    with pytest.raises(StartupError) as info:
        compile_graph(App)

    assert info.value.detail == {
        "reason": "controller_declared_twice",
        "controller": "Ctrl",
        "modules": ["First", "Second"],
    }
    assert "First" in info.value.message and "Second" in info.value.message


def test_a_module_routed_twice_in_one_tree_is_rejected() -> None:
    @module()
    class Shared: ...

    @module(
        imports=[RouterModule.register([Route("/a", Shared), Route("/b", Shared)])],
    )
    class App: ...

    with pytest.raises(StartupError) as info:
        compile_graph(App)

    assert info.value.detail == {
        "reason": "module_routed_twice",
        "module": "Shared",
        "paths": ["/a", "/b"],
    }


def test_a_module_routed_in_two_trees_is_rejected() -> None:
    @module()
    class Shared: ...

    @module(imports=[RouterModule.register([Route("/one", Shared)])])
    class One: ...

    @module(imports=[RouterModule.register([Route("/two", Shared)])])
    class Two: ...

    @module(imports=[One, Two])
    class App: ...

    with pytest.raises(StartupError) as info:
        compile_graph(App)

    assert info.value.detail["reason"] == "module_routed_twice"
    assert info.value.detail["paths"] == ["/one", "/two"]


def test_routing_applies_testing_substitutions() -> None:
    @module(prefix="/old")
    class Real: ...

    @module(prefix="/fake", guards=[G1])
    class Fake: ...

    @module(imports=[RouterModule.register([Route("/x", Real)])])
    class App: ...

    graph = compile_graph(App, substitutions={Real: Fake})

    assert graph.route_prefix(Fake) == "/x/fake"
    assert graph.placement(Real) is None
    assert graph.policies_for(Fake).guards == (G1,)


def test_a_routed_module_that_is_not_decorated_fails_when_the_graph_visits_it() -> None:
    class Undecorated: ...

    @module(imports=[RouterModule.register([Route("/x", Undecorated)])])
    class App: ...

    with pytest.raises(ValueError, match="not decorated with @module"):
        compile_graph(App)


def test_router_module_register_returns_a_module_importing_every_routed_module() -> None:
    @module()
    class A: ...

    @module()
    class B: ...

    generated = RouterModule.register([Route("/a", A, children=[Route("/b", B)])])

    meta = generated.__dict__["__lauren_module__"]
    assert meta.imports == (A, B)
    assert generated.__name__ == "RouterModule[/a]"
    assert generated.__module__ == "lauren._routing._tree"


@pytest.mark.parametrize(
    ("make", "option"),
    [
        (lambda m: Route("admin", m), "path"),
        (lambda m: Route("/a/{*rest}", m), "path"),
        (lambda m: Route(5, m), "path"),  # type: ignore[arg-type]
        (lambda m: Route("/a", "not a class"), "module"),  # type: ignore[arg-type]
        (lambda m: Route("/a", m, children="nope"), "children"),  # type: ignore[arg-type]
        (lambda m: Route("/a", m, children=[m]), "children"),  # type: ignore[list-item]
        (lambda m: Route("/a", RouterModule.register([Route("/b", m)])), "module"),
    ],
)
def test_route_rejects_bad_arguments(make, option: str) -> None:  # type: ignore[no-untyped-def]
    @module()
    class M: ...

    with pytest.raises(DecoratorUsageError) as info:
        make(M)

    assert info.value.detail["decorator"] == "Route"
    assert info.value.detail["option"] == option


@pytest.mark.parametrize("bad", [[], "nope", [object()], 3])
def test_router_module_register_rejects_bad_route_lists(bad: object) -> None:
    with pytest.raises(DecoratorUsageError) as info:
        RouterModule.register(bad)  # type: ignore[arg-type]

    assert info.value.detail["decorator"] == "RouterModule"


def test_a_route_normalises_its_children_to_a_tuple() -> None:
    @module()
    class Child: ...

    @module()
    class Parent: ...

    route = Route("/p", Parent, children=[Route("/c", Child)])

    assert isinstance(route.children, tuple)
    assert route.children[0].module is Child


# ---------------------------------------------------------------------------
# The composer: global prefix, exclusions, conflict details
# ---------------------------------------------------------------------------


def test_the_composer_accepts_exclusions_of_substituted_modules_quietly() -> None:
    @module(controllers=[Ctrl])
    class Real: ...

    @module(controllers=[Ctrl], prefix="/fake")
    class Fake: ...

    @module(imports=[Real])
    class App: ...

    graph = compile_graph(App, substitutions={Real: Fake})
    composer = RouteComposer(graph, "/api", [Real])  # the replaced module is not "unknown"

    assert composer.http_path(Ctrl, "/c", "/") == "/api/fake/c"


def test_the_composer_leaves_paths_alone_without_any_prefix() -> None:
    @module(controllers=[Ctrl])
    class App: ...

    composer = RouteComposer(compile_graph(App), "")

    assert composer.ws_path(Ctrl, "") == ""
    assert composer.ws_path(Ctrl, "/chat") == "/chat"
    assert composer.http_path(Ctrl, "/c", "/x") == "/c/x"
    composer.verify()


def test_describe_conflict_handles_a_conflict_without_a_known_first_registration() -> None:
    @module(controllers=[Ctrl])
    class App: ...

    error = RouterConflictError("parameter name conflict")
    describe_conflict(
        error,
        compile_graph(App),
        handler_class=Ctrl,
        handler=Ctrl.index,
        existing_class=None,
        existing_handler=None,
    )

    assert error.detail["handlers"] == [Ctrl.index.__qualname__]
    assert error.detail["modules"] == ["App"]


def test_describe_routing_lists_effective_prefixes_and_chains_for_the_startup_log() -> None:
    @module(guards=[G1], interceptors=[I1])
    class Admin: ...

    @module(controllers=[Ctrl], prefix="/v1", guards=[G2], exception_handlers=[H1])
    class Reports: ...

    @module()
    class Quiet: ...

    @module(
        imports=[
            Quiet,
            RouterModule.register([Route("/admin", Admin, children=[Route("/reports", Reports)])]),
        ]
    )
    class App: ...

    lines = compile_graph(App).describe_routing()

    assert lines == [
        "Module Admin: prefix=/admin, guards=[G1], interceptors=[I1]",
        (
            "Module Reports: prefix=/admin/reports/v1, guards=[G1, G2], interceptors=[I1], "
            "exception_handlers=[H1], inherits from Admin"
        ),
    ]


def test_compile_gateways_without_a_composer_keeps_declared_paths() -> None:
    @ws_controller("/chat")
    class Chat:
        @on_message("ping")
        async def ping(self, ws: WebSocket) -> None: ...

    @module(controllers=[Chat], prefix="/ignored-without-a-composer", guards=[G1])
    class App: ...

    graph = compile_graph(App)
    router = Router(methods=frozenset({"WEBSOCKET"}))
    gateways = compile_gateways(graph, DIContainer(), ws_router=router, logger=NullLogger())

    assert list(gateways) == ["/chat"]
    assert gateways["/chat"].guards == (G1,)  # module policies still apply

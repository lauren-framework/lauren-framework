"""Module routing composition end to end: prefixes, the global prefix, layered policies, the routing tree."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from lauren import (
    AppState,
    ExecutionContext,
    Lauren,
    LaurenFactory,
    MetadataKey,
    OpenAPIConfig,
    Path,
    Response,
    Route,
    RouterConflictError,
    RouterModule,
    StartupError,
    WebSocket,
    cache_control,
    controller,
    etag,
    exception_handler,
    get,
    middleware,
    module,
    on_message,
    openapi_security,
    post,
    put,
    require_if_match,
    set_metadata,
    use_exception_handlers,
    use_guards,
    use_interceptors,
    use_middlewares,
    ws_controller,
)
from lauren.reflect import get_all_routes, get_all_ws_gateways
from lauren.testing import TestClient

# ---------------------------------------------------------------------------
# Recording helpers: every layer appends its name to one trace on the app state.
# ---------------------------------------------------------------------------


def trace_state() -> tuple[AppState, list[str]]:
    trace: list[str] = []
    return AppState({"trace": trace}), trace


def make_guard(name: str, *, allow: bool = True) -> type:
    class Guard:
        async def can_activate(self, ctx: ExecutionContext) -> bool:
            ctx.request.app_state["trace"].append(name)
            return allow

    Guard.__name__ = Guard.__qualname__ = name
    return Guard


def make_interceptor(name: str) -> type:
    class Interceptor:
        async def intercept(self, ctx: ExecutionContext, call_handler: Any) -> Any:
            ctx.request.app_state["trace"].append(f"{name}>")
            response = await call_handler.handle()
            ctx.request.app_state["trace"].append(f"<{name}")
            return response

    Interceptor.__name__ = Interceptor.__qualname__ = name
    return Interceptor


def make_middleware(name: str) -> type:
    @middleware()
    class Recorder:
        async def dispatch(self, request: Any, call_next: Any) -> Any:
            request.app_state["trace"].append(name)
            return await call_next(request)

    Recorder.__name__ = Recorder.__qualname__ = name
    return Recorder


def make_handler(name: str, exc_type: type[BaseException] = RuntimeError) -> Any:
    @exception_handler(exc_type)
    class Handler:
        async def catch(self, exc: BaseException, request: Any) -> Response:
            return Response.json({"handled_by": name}, status=418)

    Handler.__name__ = Handler.__qualname__ = name
    return Handler


# ---------------------------------------------------------------------------
# Paths: global prefix + routing-tree path + module prefix + controller prefix + route path
# ---------------------------------------------------------------------------


@controller("/users")
class UsersController:
    @get("/")
    async def index(self) -> dict:
        return {"users": []}

    @get("/{user_id}")
    async def show(self, user_id: Path[int]) -> dict:
        return {"id": user_id}


@controller("/health")
class PingController:
    @get("/")
    async def ping(self) -> dict:
        return {"ok": True}


def test_module_prefix_prefixes_the_modules_own_controllers() -> None:
    @module(controllers=[UsersController], prefix="/admin")
    class Admin: ...

    @module(imports=[Admin], controllers=[PingController])
    class App: ...

    with TestClient(LaurenFactory.create(App)) as client:
        assert client.get("/admin/users/7").json() == {"id": 7}
        assert client.get("/users/7").status_code == 404
        # The importing module has no prefix of its own: imports= does not route.
        assert client.get("/health").status_code == 200


def test_global_module_controller_and_route_paths_compose() -> None:
    @module(controllers=[UsersController], prefix="/admin")
    class Admin: ...

    @module(imports=[RouterModule.register([Route("/backoffice", Admin)])])
    class App: ...

    app = LaurenFactory.create(App, global_prefix="/api")

    assert {(r.method, r.path_template) for r in app.routes()} == {
        ("GET", "/api/backoffice/admin/users"),
        ("GET", "/api/backoffice/admin/users/{user_id}"),
    }
    with TestClient(app) as client:
        assert client.get("/api/backoffice/admin/users/3").json() == {"id": 3}
        assert client.get("/backoffice/admin/users/3").status_code == 404


def test_a_prefix_parameter_reaches_guards_and_handlers() -> None:
    class TenantGuard:
        async def can_activate(self, ctx: ExecutionContext) -> bool:
            return ctx.request.path_params["tenant_id"] == "acme"

    @controller("/users")
    class Tenants:
        @get("/")
        async def index(self) -> dict:
            return {}

        @get("/{user_id}")
        async def show(self, tenant_id: Path[str], user_id: Path[int]) -> dict:
            return {"tenant": tenant_id, "user": user_id}

    @module(controllers=[Tenants], prefix="/tenants/{tenant_id}", guards=[TenantGuard])
    class App: ...

    app = LaurenFactory.create(App, openapi=OpenAPIConfig(strict=True))
    with TestClient(app) as client:
        assert client.get("/tenants/acme/users/3").json() == {"tenant": "acme", "user": 3}
        assert client.get("/tenants/other/users").status_code == 403
        paths = app.openapi()["paths"]
    # The parameter is documented even for the route whose handler never reads it.
    index_params = paths["/tenants/{tenant_id}/users"]["get"]["parameters"]
    assert [(p["name"], p["in"], p["required"]) for p in index_params] == [("tenant_id", "path", True)]


def test_the_global_prefix_keeps_documentation_routes_mounts_and_exclusions_absolute() -> None:
    async def legacy(scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] != "http":  # pragma: no cover - only http is exercised
            return
        await send(
            {"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/plain")]}
        )
        await send({"type": "http.response.body", "body": b"legacy"})

    @module(controllers=[PingController])
    class Public: ...

    @module(controllers=[UsersController])
    class Private: ...

    @module(imports=[Public, Private])
    class App: ...

    app = LaurenFactory.create(
        App,
        global_prefix="/api",
        global_prefix_exclude=[Public],
        openapi_url="/openapi.json",
        docs_url="/docs",
        mounts={"/legacy": legacy},
    )
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200  # the excluded module
        assert client.get("/api/health").status_code == 404
        assert client.get("/api/users").status_code == 200
        assert client.get("/users").status_code == 404
        assert client.get("/docs").status_code == 200  # absolute
        assert client.get("/legacy/anything").text == "legacy"
        assert set(client.get("/openapi.json").json()["paths"]) == {
            "/health",
            "/api/users",
            "/api/users/{user_id}",
        }


def test_global_prefix_exclusions_can_name_controllers_and_exact_paths() -> None:
    @controller("/status")
    class Status:
        @get("/live")
        async def live(self) -> dict:
            return {}

        @get("/ready")
        async def ready(self) -> dict:
            return {}

    @module(controllers=[Status, UsersController, PingController])
    class App: ...

    app = LaurenFactory.create(
        App, global_prefix="/api", global_prefix_exclude=[PingController, "/status/live", "/users/{user_id}"]
    )

    assert sorted(r.path_template for r in app.routes()) == [
        "/api/status/ready",
        "/api/users",
        "/health",
        "/status/live",
        "/users/{user_id}",
    ]


@pytest.mark.parametrize(
    "entry",
    ["/nothing", "no-slash", 42, type("Stranger", (), {})],
)
def test_an_unknown_global_prefix_exclusion_fails_startup(entry: object) -> None:
    @module(controllers=[PingController])
    class App: ...

    with pytest.raises(StartupError) as info:
        LaurenFactory.create(App, global_prefix="/api", global_prefix_exclude=[entry])

    assert info.value.detail["reason"] == "unknown_prefix_exclusion"
    assert info.value.detail["entry"] == (
        entry if isinstance(entry, str) else getattr(entry, "__name__", repr(entry))
    )


def test_a_global_prefix_exclusion_that_is_not_a_collection_fails_startup() -> None:
    @module(controllers=[PingController])
    class App: ...

    with pytest.raises(StartupError) as info:
        LaurenFactory.create(App, global_prefix="/api", global_prefix_exclude=3)  # type: ignore[arg-type]

    assert info.value.detail["reason"] == "unknown_prefix_exclusion"


def test_a_single_exclusion_may_be_given_without_a_list() -> None:
    @module(controllers=[PingController])
    class App: ...

    app = LaurenFactory.create(App, global_prefix="/api", global_prefix_exclude=PingController)

    assert [r.path_template for r in app.routes()] == ["/health"]


@pytest.mark.parametrize("bad", ["api", 5, "/a/{*rest}", "/a/{x"])
def test_an_invalid_global_prefix_fails_startup(bad: object) -> None:
    @module(controllers=[PingController])
    class App: ...

    with pytest.raises(StartupError) as info:
        LaurenFactory.create(App, global_prefix=bad)  # type: ignore[arg-type]

    assert info.value.detail["reason"] == "invalid_global_prefix"


@pytest.mark.parametrize("empty", [None, "", "/"])
def test_an_empty_global_prefix_changes_nothing(empty: str | None) -> None:
    @module(controllers=[PingController])
    class App: ...

    plain = LaurenFactory.create(App)
    prefixed = LaurenFactory.create(App, global_prefix=empty, global_prefix_exclude=[PingController])

    assert [(r.method, r.path_template) for r in prefixed.routes()] == [
        (r.method, r.path_template) for r in plain.routes()
    ]


def test_a_path_exclusion_is_ignored_without_a_global_prefix() -> None:
    @module(controllers=[PingController])
    class App: ...

    app = LaurenFactory.create(App, global_prefix_exclude=["/health", PingController])

    assert [r.path_template for r in app.routes()] == ["/health"]


def test_health_probes_stay_unprefixed_unless_routed_on_purpose() -> None:
    from lauren.health import HealthModule

    @module(imports=[HealthModule.for_root()], controllers=[UsersController])
    class App: ...

    app = LaurenFactory.create(App, global_prefix="/api")
    paths = {r.path_template for r in app.routes()}
    assert "/health" in paths and "/health/ready" in paths
    assert "/api/users" in paths

    @module(imports=[RouterModule.register([Route("/ops", HealthModule.for_root())])])
    class Routed: ...

    # A tree path moves the probes on purpose; the global prefix still never applies to them.
    routed = LaurenFactory.create(Routed, global_prefix="/api")
    assert "/ops/health" in {r.path_template for r in routed.routes()}


def test_a_trailing_slash_route_keeps_its_slash_under_prefixes() -> None:
    @controller("/slashed/")
    class Slashed:
        @get("/")
        async def index(self) -> dict:
            return {}

    @module(controllers=[Slashed], prefix="/m")
    class App: ...

    from lauren import RoutingConfig

    app = LaurenFactory.create(App, global_prefix="/api", routing=RoutingConfig(trailing_slash="strict"))

    assert [r.path_template for r in app.routes()] == ["/api/m/slashed/"]


def test_the_imperative_app_has_the_same_prefix_surface() -> None:
    @module(controllers=[UsersController], prefix="/users-area")
    class Area: ...

    app = Lauren(global_prefix="/api", global_prefix_exclude=["/ping"])

    @app.get("/items")
    async def items() -> dict:
        return {"items": []}

    @app.get("/ping")
    async def ping() -> dict:
        return {"pong": True}

    app.include_module(Area, prefix="/m")

    with TestClient(app) as client:
        assert client.get("/api/items").status_code == 200
        assert client.get("/ping").status_code == 200
        assert client.get("/api/m/users-area/users/4").json() == {"id": 4}


class DenyAll:
    async def can_activate(self, ctx: ExecutionContext) -> bool:
        return False


def test_include_module_prefix_is_a_route_in_the_root_tree() -> None:
    @module(controllers=[UsersController], guards=[DenyAll])
    class Admin: ...

    app = Lauren()
    app.include_module(Admin, prefix="/admin")
    app.include_module(Admin, prefix="/admin")  # idempotent for the same position

    with TestClient(app) as client:
        assert client.get("/admin/users").status_code == 403
        assert client.get("/users").status_code == 404


def test_include_module_twice_with_different_positions_is_rejected() -> None:
    @module(controllers=[UsersController])
    class Admin: ...

    app = Lauren()
    app.include_module(Admin, prefix="/a")
    with pytest.raises(StartupError) as info:
        app.include_module(Admin, prefix="/b")
    assert info.value.detail == {"reason": "module_routed_twice", "module": "Admin", "paths": ["/a", "/b"]}
    with pytest.raises(StartupError) as info:
        app.include_module(Admin)
    assert info.value.detail["paths"] == ["/a", "(no prefix)"]

    other = Lauren()
    other.include_module(Admin)
    with pytest.raises(StartupError) as info:
        other.include_module(Admin, prefix="/x")
    assert info.value.detail["paths"] == ["(no prefix)", "/x"]
    with pytest.raises(StartupError):
        Lauren().include_module(Admin, prefix="bad")


def test_include_router_carries_prefixed_modules_over() -> None:
    @module(controllers=[UsersController])
    class Admin: ...

    child = Lauren()
    child.include_module(Admin, prefix="/admin")
    plain = Lauren()
    plain.include_module(PingModule)
    parent = Lauren()
    parent.include_router(child)
    parent.include_router(plain)

    with TestClient(parent) as client:
        assert client.get("/admin/users").status_code == 200
        assert client.get("/health").status_code == 200


@module(controllers=[PingController])
class PingModule: ...


# ---------------------------------------------------------------------------
# Layered policies
# ---------------------------------------------------------------------------


def test_every_policy_layer_runs_in_the_documented_order() -> None:
    state, trace = trace_state()
    guards = {name: make_guard(name) for name in ("G-global", "G-ancestor", "G-module", "G-ctrl", "G-route")}
    inters = {
        name: make_interceptor(name) for name in ("I-global", "I-ancestor", "I-module", "I-ctrl", "I-route")
    }
    mws = {name: make_middleware(name) for name in ("M-ancestor", "M-module", "M-ctrl", "M-route")}

    @use_guards(guards["G-ctrl"])
    @use_interceptors(inters["I-ctrl"])
    @use_middlewares(mws["M-ctrl"])
    @controller("/items")
    class Items:
        @get("/")
        @use_guards(guards["G-route"])
        @use_interceptors(inters["I-route"])
        @use_middlewares(mws["M-route"])
        async def index(self) -> dict:
            return {"ok": True}

    @module(
        guards=[guards["G-ancestor"]], interceptors=[inters["I-ancestor"]], middlewares=[mws["M-ancestor"]]
    )
    class Admin: ...

    @module(
        controllers=[Items],
        guards=[guards["G-module"]],
        interceptors=[inters["I-module"]],
        middlewares=[mws["M-module"]],
    )
    class Reports: ...

    @module(imports=[RouterModule.register([Route("/admin", Admin, children=[Route("/reports", Reports)])])])
    class App: ...

    app = LaurenFactory.create(
        App,
        global_guards=[guards["G-global"]],
        global_interceptors=[inters["I-global"]],
        app_state=state,
    )
    with TestClient(app) as client:
        assert client.get("/admin/reports/items").status_code == 200

    assert trace == [
        # middlewares: ancestors, module, controller, route (all after routing)
        "M-ancestor",
        "M-module",
        "M-ctrl",
        "M-route",
        # guards: global, ancestors, module, controller, route
        "G-global",
        "G-ancestor",
        "G-module",
        "G-ctrl",
        "G-route",
        # interceptors: the same nesting, global outermost, unwound in reverse
        "I-global>",
        "I-ancestor>",
        "I-module>",
        "I-ctrl>",
        "I-route>",
        "<I-route",
        "<I-ctrl",
        "<I-module",
        "<I-ancestor",
        "<I-global",
    ]

    (route,) = get_all_routes(app)
    assert [g.__name__ for g in route.guards] == ["G-ancestor", "G-module", "G-ctrl", "G-route"]
    assert [i.__name__ for i in route.interceptors] == ["I-ancestor", "I-module", "I-ctrl", "I-route"]
    assert [m.__name__ for m in route.middlewares] == ["M-ancestor", "M-module", "M-ctrl", "M-route"]
    assert route.owning_module is Reports
    assert route.full_path == "/admin/reports/items"


def test_a_module_guard_protects_every_controller_of_the_module_and_nothing_else() -> None:
    @controller("/billing")
    class Billing:
        @get("/")
        async def index(self) -> dict:
            return {}

    @controller("/shared")
    class Shared:
        @get("/")
        async def index(self) -> dict:
            return {}

    @controller("/open")
    class Open:
        @get("/")
        async def index(self) -> dict:
            return {}

    class AdminOnly:
        async def can_activate(self, ctx: ExecutionContext) -> bool:
            return ctx.request.headers.get("x-role") == "admin"

    @module(controllers=[Shared])
    class SharedModule: ...

    @module(
        controllers=[UsersController, Billing], imports=[SharedModule], prefix="/admin", guards=[AdminOnly]
    )
    class Admin: ...

    @module(imports=[Admin], controllers=[Open])
    class App: ...

    with TestClient(LaurenFactory.create(App)) as client:
        for path in ("/admin/users", "/admin/users/1", "/admin/billing"):
            assert client.get(path).status_code == 403
            assert client.get(path, headers={"x-role": "admin"}).status_code == 200
        # An imported module and a sibling are not covered: imports= is a DI edge, not a routing one.
        assert client.get("/shared").status_code == 200
        assert client.get("/open").status_code == 200


def test_ancestor_guards_cover_child_modules_but_not_siblings() -> None:
    Deny = make_guard("Deny", allow=False)

    @module(guards=[Deny])
    class Locked: ...

    @module(controllers=[UsersController])
    class Inner: ...

    @module(controllers=[PingController])
    class Sibling: ...

    @module(
        imports=[
            RouterModule.register(
                [Route("/locked", Locked, children=[Route("/in", Inner)]), Route("/free", Sibling)]
            )
        ]
    )
    class App: ...

    state, _ = trace_state()
    with TestClient(LaurenFactory.create(App, app_state=state)) as client:
        assert client.get("/locked/in/users").status_code == 403
        assert client.get("/free/health").status_code == 200


@pytest.mark.parametrize(
    "levels",
    [
        ("route", "controller", "module", "ancestor", "global"),
        ("controller", "module", "ancestor", "global"),
        ("module", "ancestor", "global"),
        ("ancestor", "global"),
        ("global",),
        ("route", "global"),
        ("controller", "ancestor"),
    ],
)
def test_exception_handlers_resolve_route_controller_module_ancestor_global(levels: tuple[str, ...]) -> None:
    handlers = {level: make_handler(f"{level}-handler") for level in levels}

    @controller("/boom")
    class Boom:
        @get("/")
        async def boom(self) -> dict:
            raise RuntimeError("boom")

    if "route" in handlers:
        use_exception_handlers(handlers["route"])(Boom.boom)
    if "controller" in handlers:
        use_exception_handlers(handlers["controller"])(Boom)

    @module(exception_handlers=[handlers["ancestor"]] if "ancestor" in handlers else [])
    class Outer: ...

    @module(controllers=[Boom], exception_handlers=[handlers["module"]] if "module" in handlers else [])
    class Inner: ...

    @module(imports=[RouterModule.register([Route("/o", Outer, children=[Route("/i", Inner)])])])
    class App: ...

    kwargs: dict[str, Any] = {}
    if "global" in handlers:
        kwargs["global_exception_handlers"] = [handlers["global"]]
    with TestClient(LaurenFactory.create(App, **kwargs)) as client:
        response = client.get("/o/i/boom")

    assert response.status_code == 418
    assert response.json() == {"handled_by": f"{levels[0]}-handler"}


def test_function_form_module_exception_handlers_are_supported() -> None:
    @exception_handler(KeyError)
    async def missing(exc: KeyError, request: Any) -> Response:
        return Response.json({"missing": True}, status=404)

    @controller("/lookup")
    class Lookup:
        @get("/")
        async def lookup(self) -> dict:
            raise KeyError("x")

    @module(controllers=[Lookup], exception_handlers=[missing])
    class App: ...

    with TestClient(LaurenFactory.create(App)) as client:
        assert client.get("/lookup").json() == {"missing": True}


def test_module_guards_accumulate_with_controller_guards_and_never_replace_them() -> None:
    state, trace = trace_state()
    module_guard = make_guard("module")
    ctrl_guard = make_guard("controller", allow=False)

    @use_guards(ctrl_guard)
    @controller("/x")
    class X:
        @get("/")
        async def index(self) -> dict:
            return {}

    @module(controllers=[X], guards=[module_guard])
    class App: ...

    with TestClient(LaurenFactory.create(App, app_state=state)) as client:
        assert client.get("/x").status_code == 403

    assert trace == ["module", "controller"]


def test_one_guard_class_may_sit_at_several_levels_without_a_duplicate_binding() -> None:
    state, trace = trace_state()
    guard = make_guard("shared")

    @use_guards(guard)
    @controller("/x")
    class X:
        @get("/")
        @use_guards(guard)
        async def index(self) -> dict:
            return {}

    @module(controllers=[X], guards=[guard])
    class App: ...

    with TestClient(LaurenFactory.create(App, app_state=state)) as client:
        assert client.get("/x").status_code == 200

    assert trace == ["shared", "shared", "shared"]


def test_module_metadata_is_the_default_and_closest_wins() -> None:
    seen: dict[str, Any] = {}

    class Reader:
        async def can_activate(self, ctx: ExecutionContext) -> bool:
            seen[ctx.request.path] = (ctx.get_metadata("audit"), ctx.get_metadata("tier"))
            return True

    @controller("/plain")
    class Plain:
        @get("/")
        async def index(self) -> dict:
            return {}

    @set_metadata("audit", "controller")
    @controller("/overridden")
    class Overridden:
        @get("/")
        async def index(self) -> dict:
            return {}

        @get("/route")
        @set_metadata("audit", "route")
        async def route(self) -> dict:
            return {}

    @module(metadata={"tier": "outer", "audit": "outer"})
    class Outer: ...

    @module(
        controllers=[Plain, Overridden],
        guards=[Reader],
        metadata={"audit": "module"},
    )
    class Inner: ...

    @module(imports=[RouterModule.register([Route("/o", Outer, children=[Route("/i", Inner)])])])
    class App: ...

    with TestClient(LaurenFactory.create(App)) as client:
        for path in ("/o/i/plain", "/o/i/overridden", "/o/i/overridden/route"):
            assert client.get(path).status_code == 200

    assert seen == {
        "/o/i/plain": ("module", "outer"),
        "/o/i/overridden": ("controller", "outer"),
        "/o/i/overridden/route": ("route", "outer"),
    }


def test_typed_metadata_keys_follow_their_merge_policy_across_module_levels() -> None:
    Pinned = MetadataKey("test.f08_pinned", default="none", merge="outer")
    Strict = MetadataKey("test.f08_strict", default="none", merge="error")
    seen: dict[str, Any] = {}

    class Reader:
        async def can_activate(self, ctx: ExecutionContext) -> bool:
            seen["pinned"] = ctx.get_metadata(Pinned)
            return True

    @Pinned("inner")
    @controller("/x")
    class X:
        @get("/")
        async def index(self) -> dict:
            return {}

    @module(metadata={Pinned: "outer"})
    class Outer: ...

    @module(controllers=[X], guards=[Reader])
    class Inner: ...

    @module(imports=[RouterModule.register([Route("/o", Outer, children=[Route("/i", Inner)])])])
    class App: ...

    with TestClient(LaurenFactory.create(App)) as client:
        client.get("/o/i/x")
    assert seen["pinned"] == "outer"  # the outermost level pins a security setting

    @Strict("controller")
    @controller("/y")
    class Y:
        @get("/")
        async def index(self) -> dict:
            return {}

    @module(controllers=[Y], metadata={Strict: "module"})
    class Conflicting: ...

    from lauren import DecoratorUsageError

    with pytest.raises(DecoratorUsageError) as info:
        LaurenFactory.create(Conflicting)
    assert info.value.detail["reason"] == "metadata_merge_conflict"


def test_a_metadata_flag_lets_a_public_route_through_a_module_guard() -> None:
    class AdminGuard:
        async def can_activate(self, ctx: ExecutionContext) -> bool:
            if ctx.get_metadata("public", False):
                return True
            return ctx.request.headers.get("x-role") == "admin"

    @controller("/auth")
    class Auth:
        @post("/login")
        @set_metadata("public", True)
        async def login(self) -> dict:
            return {"token": "t"}

        @get("/me")
        async def me(self) -> dict:
            return {"me": True}

    @module(controllers=[Auth], prefix="/admin", guards=[AdminGuard])
    class App: ...

    with TestClient(LaurenFactory.create(App)) as client:
        assert client.post("/admin/auth/login").status_code == 200
        assert client.get("/admin/auth/me").status_code == 403


def test_policies_of_an_imported_module_are_not_inherited_from_its_importer() -> None:
    state, trace = trace_state()
    guard = make_guard("importer-guard")

    @module(controllers=[PingController])
    class Leaf: ...

    @module(imports=[Leaf], guards=[guard], prefix="/importer")
    class Importer: ...

    with TestClient(LaurenFactory.create(Importer, app_state=state)) as client:
        assert client.get("/health").status_code == 200
    assert trace == []


# ---------------------------------------------------------------------------
# WebSocket gateways
# ---------------------------------------------------------------------------


@ws_controller("/chat")
class ChatGateway:
    @on_message("ping")
    async def ping(self, ws: WebSocket) -> None:
        await ws.send_json({"event": "pong"})


def test_a_gateway_under_a_prefixed_guarded_module_composes_its_path_and_is_guarded() -> None:
    state, trace = trace_state()
    allow = make_guard("ws-guard")

    class Header:
        async def can_activate(self, ctx: Any) -> bool:
            return ctx.request.headers.get("x-role") == "admin"

    @module(controllers=[ChatGateway], prefix="/rt", guards=[allow, Header])
    class Realtime: ...

    @module(imports=[RouterModule.register([Route("/admin", Realtime)])])
    class App: ...

    app = LaurenFactory.create(App, global_prefix="/api", app_state=state)

    assert [g.path_template for g in get_all_ws_gateways(app)] == []  # not started yet
    with TestClient(app) as client:
        assert [g.path_template for g in get_all_ws_gateways(app)] == ["/api/admin/rt/chat"]
        gateway = get_all_ws_gateways(app)[0]
        assert [g.__name__ for g in gateway.guards] == ["ws-guard", "Header"]
        with client.websocket_connect("/chat") as ws:
            assert not ws.accepted and ws.close_code == 1008
        with client.websocket_connect("/api/admin/rt/chat") as ws:
            assert not ws.accepted and ws.close_code == 1008  # the guard says no
        with client.websocket_connect("/api/admin/rt/chat", headers={"x-role": "admin"}) as ws:
            assert ws.accepted
            ws.send_json({"event": "ping"})
            assert ws.receive_json() == {"event": "pong"}
    assert trace.count("ws-guard") == 2


def test_module_interceptors_and_metadata_reach_gateways_and_global_prefix_exclusions_apply() -> None:
    state, trace = trace_state()
    inter = make_interceptor("ws-inter")

    @module(controllers=[ChatGateway], interceptors=[inter], metadata={"area": "chat"})
    class Realtime: ...

    app = LaurenFactory.create(
        Realtime, global_prefix="/api", global_prefix_exclude=[ChatGateway], app_state=state
    )

    with TestClient(app) as client:
        (gateway,) = get_all_ws_gateways(app)
        assert gateway.path_template == "/chat"
        assert gateway.interceptors == (inter,)
        assert gateway.owning_module is Realtime
        with client.websocket_connect("/chat") as ws:
            assert ws.accepted
    assert dict(app._ws_gateways["/chat"].metadata) == {"area": "chat"}


def test_a_gateway_path_exclusion_matches_the_pre_prefix_path() -> None:
    @module(controllers=[ChatGateway], prefix="/rt")
    class Realtime: ...

    app = LaurenFactory.create(Realtime, global_prefix="/api", global_prefix_exclude=["/rt/chat"])

    assert list(app._ws_gateways) == ["/rt/chat"]


def test_a_root_gateway_without_a_path_gets_just_the_prefixes() -> None:
    @ws_controller()
    class Root:
        @on_message("ping")
        async def ping(self, ws: WebSocket) -> None:
            await ws.send_json({"event": "pong"})

    @module(controllers=[Root], prefix="/rt")
    class Realtime: ...

    app = LaurenFactory.create(Realtime, global_prefix="/api")
    assert list(app._ws_gateways) == ["/api/rt"]

    @module(controllers=[Root])
    class Bare: ...

    assert list(LaurenFactory.create(Bare)._ws_gateways) == ["/"]
    assert list(LaurenFactory.create(Bare, global_prefix="/api")._ws_gateways) == ["/api"]


def test_two_gateways_on_one_composed_path_conflict_naming_both_modules() -> None:
    @ws_controller("/chat")
    class OtherChat:
        @on_message("ping")
        async def ping(self, ws: WebSocket) -> None: ...

    @module(controllers=[ChatGateway], prefix="/a")
    class A: ...

    @module(controllers=[OtherChat])
    class B: ...

    @module(imports=[RouterModule.register([Route("/a", B)]), A])
    class App: ...

    with pytest.raises(RouterConflictError) as info:
        LaurenFactory.create(App)

    detail = info.value.detail
    assert detail["path"] == "/a/chat"
    # The first registration, then the one that collided.
    assert [h.rsplit(".", 1)[-1] for h in detail["handlers"]] == ["OtherChat", "ChatGateway"]
    assert detail["modules"] == ["B", "A"]


# ---------------------------------------------------------------------------
# Conflicts and ownership
# ---------------------------------------------------------------------------


def test_a_conflict_after_composition_names_both_handlers_and_modules() -> None:
    @controller("/users")
    class Legacy:
        @get("/")
        async def index(self) -> dict:
            return {}

    @module(controllers=[Legacy])
    class LegacyModule: ...

    @module(controllers=[UsersController], prefix="/v1")
    class Current: ...

    # Both land on GET /v1/users: LegacyModule through its tree path, Current through its prefix.
    @module(imports=[RouterModule.register([Route("/v1", LegacyModule)]), Current])
    class Colliding: ...

    with pytest.raises(RouterConflictError) as info:
        LaurenFactory.create(Colliding)

    detail = info.value.detail
    assert detail["method"] == "GET"
    assert detail["path"] == "/v1/users"
    assert len(detail["handlers"]) == 2
    assert sorted(h.rsplit(".", 2)[-2] for h in detail["handlers"]) == ["Legacy", "UsersController"]
    assert sorted(detail["modules"]) == ["Current", "LegacyModule"]


def test_a_controller_in_two_modules_is_one_clear_error_not_a_route_conflict() -> None:
    @module(controllers=[UsersController], prefix="/a")
    class First: ...

    @module(controllers=[UsersController], prefix="/b")
    class Second: ...

    @module(imports=[First, Second])
    class App: ...

    with pytest.raises(StartupError) as info:
        LaurenFactory.create(App)

    assert not isinstance(info.value, RouterConflictError)
    assert info.value.detail["reason"] == "controller_declared_twice"
    assert info.value.detail["modules"] == ["First", "Second"]


def test_a_module_routed_twice_fails_create() -> None:
    @module(controllers=[UsersController])
    class Shared: ...

    @module(imports=[RouterModule.register([Route("/a", Shared), Route("/b", Shared)])])
    class App: ...

    with pytest.raises(StartupError) as info:
        LaurenFactory.create(App)

    assert info.value.detail["reason"] == "module_routed_twice"


# ---------------------------------------------------------------------------
# OpenAPI
# ---------------------------------------------------------------------------


def test_openapi_shows_composed_paths_module_tags_and_module_guard_security() -> None:
    @openapi_security({"bearer": []})
    class BearerGuard:
        async def can_activate(self, ctx: Any) -> bool:
            return True

    @controller("/tagged", tags=["controller-tag"])
    class Tagged:
        @get("/")
        async def index(self) -> dict:
            return {}

        @get("/own", tags=["route-tag"])
        async def own(self) -> dict:
            return {}

    @controller("/plain")
    class Plain:
        @get("/")
        async def index(self) -> dict:
            return {}

    @module(tags=["outer-tag"])
    class Outer: ...

    @module(controllers=[Tagged, Plain], guards=[BearerGuard], tags=["module-tag"], prefix="/m")
    class Inner: ...

    @module(
        controllers=[], imports=[RouterModule.register([Route("/o", Outer, children=[Route("/i", Inner)])])]
    )
    class App: ...

    app = LaurenFactory.create(App, global_prefix="/api", openapi_url="/openapi.json")
    with TestClient(app) as client:
        document = client.get("/openapi.json").json()

    paths = document["paths"]
    assert set(paths) == {"/api/o/i/m/tagged", "/api/o/i/m/tagged/own", "/api/o/i/m/plain"}
    assert paths["/api/o/i/m/tagged"]["get"]["tags"] == ["controller-tag"]
    assert paths["/api/o/i/m/tagged/own"]["get"]["tags"] == ["route-tag"]
    assert paths["/api/o/i/m/plain"]["get"]["tags"] == ["module-tag"]
    for operation in (paths[p]["get"] for p in paths):
        assert operation["security"] == [{"bearer": []}]
    assert {"module-tag", "controller-tag", "route-tag"} <= {tag["name"] for tag in document["tags"]}


def test_module_tags_fall_back_to_the_closest_ancestor() -> None:
    @controller("/plain")
    class Plain:
        @get("/")
        async def index(self) -> dict:
            return {}

    @module(tags=["ancestor"])
    class Outer: ...

    @module(controllers=[Plain])
    class Inner: ...

    @module(imports=[RouterModule.register([Route("/o", Outer, children=[Route("/i", Inner)])])])
    class App: ...

    app = LaurenFactory.create(App, openapi_url="/openapi.json")
    with TestClient(app) as client:
        assert client.get("/openapi.json").json()["paths"]["/o/i/plain"]["get"]["tags"] == ["ancestor"]


# ---------------------------------------------------------------------------
# Lifetime defaults (F32) and caching defaults (F17) at the module layer
# ---------------------------------------------------------------------------


def test_module_timeout_and_disconnect_defaults_sit_between_the_controller_and_the_app() -> None:
    @controller("/a")
    class A:
        @get("/")
        async def index(self) -> dict:
            return {}

        @get("/route", timeout=3.0)
        async def route(self) -> dict:
            return {}

    @controller("/b", timeout=4.0, on_disconnect="continue")
    class B:
        @get("/")
        async def index(self) -> dict:
            return {}

    @module(controllers=[A, B], timeout=2.0, on_disconnect="cancel")
    class Inner: ...

    @module(timeout=9.0)
    class Outer: ...

    @module(imports=[RouterModule.register([Route("/o", Outer, children=[Route("/i", Inner)])])])
    class App: ...

    app = LaurenFactory.create(App, default_timeout=60.0)
    with TestClient(app):
        routes = {r.full_path: r for r in get_all_routes(app)}

    assert (routes["/o/i/a"].timeout, routes["/o/i/a"].on_disconnect) == (2.0, "cancel")
    assert routes["/o/i/a/route"].timeout == 3.0  # route wins
    assert (routes["/o/i/b"].timeout, routes["/o/i/b"].on_disconnect) == (4.0, "continue")  # controller wins


def test_a_module_can_opt_out_of_the_app_default_timeout_and_inherit_from_ancestors() -> None:
    @controller("/a")
    class A:
        @get("/")
        async def index(self) -> dict:
            return {}

    @module(timeout=None)
    class Unbounded: ...

    @module(controllers=[A])
    class Child: ...

    @module(imports=[RouterModule.register([Route("/u", Unbounded, children=[Route("/c", Child)])])])
    class App: ...

    app = LaurenFactory.create(App, default_timeout=5.0)
    with TestClient(app):
        (route,) = get_all_routes(app)

    assert route.timeout is None


def test_a_module_timeout_answers_504_when_the_handler_runs_over() -> None:
    @controller("/slow")
    class Slow:
        @get("/")
        async def index(self) -> dict:
            await asyncio.sleep(30)
            return {}

    @module(controllers=[Slow], timeout=0.2)
    class App: ...

    with TestClient(LaurenFactory.create(App)) as client:
        response = client.get("/slow")

    assert response.status_code == 504
    assert response.json()["error"]["code"] == "request_timeout"


def test_module_cache_control_is_the_default_below_the_controller_and_above_the_app() -> None:
    @controller("/plain")
    class Plain:
        @get("/")
        async def index(self) -> dict:
            return {}

    @cache_control(max_age=10, private=True)
    @controller("/ctrl")
    class Ctrl:
        @get("/")
        async def index(self) -> dict:
            return {}

        @get("/route")
        @cache_control(no_store=True)
        async def route(self) -> dict:
            return {}

    @controller("/bare")
    class Bare:
        @get("/")
        async def index(self) -> dict:
            return {}

    @cache_control(max_age=300, private=True)
    @module(controllers=[Plain, Ctrl])
    class Cached: ...

    @module(controllers=[Bare])
    class Uncached: ...

    @module(imports=[RouterModule.register([Route("/o", Cached), Route("/u", Uncached)])])
    class App: ...

    app = LaurenFactory.create(App, default_cache_control={"no_cache": True})
    with TestClient(app) as client:
        assert client.get("/o/plain").headers["cache-control"] == "private, max-age=300"  # module
        assert client.get("/o/ctrl").headers["cache-control"] == "private, max-age=10"  # controller
        assert client.get("/o/ctrl/route").headers["cache-control"] == "no-store"  # route
        assert client.get("/u/bare").headers["cache-control"] == "no-cache"  # app default


def test_module_etag_and_require_if_match_are_defaults_of_its_routes() -> None:
    @controller("/doc")
    class Doc:
        @get("/")
        async def show(self) -> dict:
            return {"v": 1}

        @put("/")
        async def save(self) -> dict:
            return {"saved": True}

    @etag(auto=True)
    @require_if_match()
    @module(controllers=[Doc])
    class Docs: ...

    with TestClient(LaurenFactory.create(Docs)) as client:
        assert client.get("/doc").status_code == 428  # require_if_match covers every route of the module
        assert client.put("/doc").status_code == 428
        tagged = client.get("/doc", headers={"if-match": "*"})
        assert tagged.status_code == 200 and tagged.headers["etag"].startswith('W/"')
        assert client.put("/doc", headers={"if-match": "*"}).status_code == 200


def test_an_ancestor_modules_cache_control_applies_to_its_children() -> None:
    @controller("/plain")
    class Plain:
        @get("/")
        async def index(self) -> dict:
            return {}

    @cache_control(max_age=60, private=True)
    @module()
    class Outer: ...

    @module(controllers=[Plain])
    class Inner: ...

    @module(imports=[RouterModule.register([Route("/o", Outer, children=[Route("/i", Inner)])])])
    class App: ...

    with TestClient(LaurenFactory.create(App)) as client:
        assert client.get("/o/i/plain").headers["cache-control"] == "private, max-age=60"


def test_public_cache_control_on_a_guarded_module_logs_the_startup_warning(caplog: Any) -> None:
    @controller("/plain")
    class Plain:
        @get("/")
        async def index(self) -> dict:
            return {}

    @cache_control(max_age=60, public=True)
    @module(controllers=[Plain], guards=[make_guard("g")])
    class App: ...

    import logging

    with caplog.at_level(logging.WARNING, logger="lauren"):
        LaurenFactory.create(App)

    assert any("cached as public" in record.getMessage() for record in caplog.records)


# ---------------------------------------------------------------------------
# Regression: apps that use none of it
# ---------------------------------------------------------------------------


def test_an_app_without_routing_options_compiles_the_same_route_table() -> None:
    @controller("/a/")
    class A:
        @get("/")
        async def root(self) -> dict:
            return {}

        @get("/{x}/y")
        async def deep(self, x: Path[str]) -> dict:
            return {}

        @post("")
        async def create(self) -> dict:
            return {}

    @controller("")
    class B:
        @get("/b")
        async def b(self) -> dict:
            return {}

        @get("/")
        async def root(self) -> dict:
            return {}

    @module(controllers=[B])
    class Child: ...

    @module(controllers=[A], imports=[Child])
    class App: ...

    app = LaurenFactory.create(App)

    assert sorted((r.method, r.path_template) for r in app.routes()) == [
        ("GET", "/"),
        ("GET", "/a"),
        ("GET", "/a/{x}/y"),
        ("GET", "/b"),
        ("POST", "/a"),
    ]


def test_testing_overrides_replace_a_module_level_guard() -> None:
    from lauren.testing import Test

    @module(controllers=[UsersController], prefix="/admin", guards=[DenyAll])
    class Admin: ...

    @module(imports=[Admin])
    class App: ...

    with TestClient(LaurenFactory.create(App)) as client:
        assert client.get("/admin/users").status_code == 403

    testing = Test.create_testing_module(App).override_guard(DenyAll).allow().compile()
    with TestClient(testing) as client:
        assert client.get("/admin/users").status_code == 200


def test_named_routes_build_urls_under_every_prefix() -> None:
    @controller("/users", name="users")
    class Named:
        @get("/{user_id}", name="show")
        async def show(self, user_id: Path[int]) -> dict:
            return {"id": user_id}

    @module(controllers=[Named], prefix="/admin", name="accounts")
    class Accounts: ...

    @module(imports=[RouterModule.register([Route("/backoffice", Accounts)])])
    class App: ...

    app = LaurenFactory.create(App, global_prefix="/api")

    assert str(app.url_path_for("accounts.users.show", user_id=3)) == "/api/backoffice/admin/users/3"
    assert str(app.url_path_for(Named.show, user_id=4)) == "/api/backoffice/admin/users/4"


def test_a_prefix_parameter_with_a_converter_is_documented_with_its_schema() -> None:
    @controller("/items")
    class Items:
        @get("/")
        async def index(self) -> dict:
            return {}

    @module(controllers=[Items], prefix="/orgs/{org_id:int}")
    class App: ...

    app = LaurenFactory.create(App, openapi=OpenAPIConfig(strict=True))
    with TestClient(app):
        operation = app.openapi()["paths"]["/orgs/{org_id}/items"]["get"]

    assert operation["parameters"] == [
        {"name": "org_id", "in": "path", "required": True, "schema": {"type": "integer", "minimum": 0}}
    ]

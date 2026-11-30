# Module Routing & Layered Policies

> A module is a dependency-injection boundary **and** the owner of a URL namespace and a policy stack. `@module(prefix=..., guards=[...])` makes "everything in the admin area is guarded" a property of the architecture, not of thirteen decorators. Everything is composed once, at startup.

## Why modules own routing

Without this, "the whole admin area requires `AdminGuard`" means decorating *every* admin controller with `@use_guards(AdminGuard)`, and forgetting the thirteenth is a silent authorization hole. Global guards are no substitute: they also hit health checks, docs and public routes. Sub-app mounting builds a second DI container with its own singletons. A module-level prefix and policy stack fixes the hole structurally: a controller added to the module later is prefixed and guarded with no decorator beyond `@controller`.

<!-- docs-contract: run -->
```python
from lauren import ExecutionContext, LaurenFactory, controller, get, module, post
from lauren.testing import TestClient


class AdminGuard:
    async def can_activate(self, ctx: ExecutionContext) -> bool:
        return ctx.request.headers.get("x-role") == "admin"


@controller("/users")
class AdminUsers:
    @get("/")
    async def index(self) -> list[dict]:
        return [{"id": 1}]

    @post("/{user_id}/disable")
    async def disable(self, user_id: int) -> dict:
        return {"id": user_id, "disabled": True}


@controller("/billing")
class AdminBilling:
    @get("/invoices")
    async def invoices(self) -> list[dict]:
        return []


@module(
    controllers=[AdminUsers, AdminBilling],
    prefix="/admin",              # -> /admin/users, /admin/billing/invoices
    guards=[AdminGuard],          # every route of every controller above
    tags=["admin"],               # default OpenAPI tags
)
class AdminModule:
    pass


@module(imports=[AdminModule])
class AppModule:
    pass


app = LaurenFactory.create(AppModule)
with TestClient(app) as client:
    assert client.get("/admin/users").status_code == 403
    admin = {"x-role": "admin"}
    assert client.get("/admin/users", headers=admin).json() == [{"id": 1}]
    assert client.post("/admin/users/7/disable", headers=admin).json() == {"id": 7, "disabled": True}
    assert client.get("/admin/billing/invoices", headers=admin).json() == []
    assert client.get("/users").status_code == 404   # the unprefixed path does not exist
```

## The path pipeline

The effective template of a route is the normalised concatenation of five pieces:

```
global_prefix + routing-tree path + module prefix + controller prefix + route path
 (create())      (RouterModule)      (@module)       (@controller)       (@get ...)
```

A WebSocket gateway composes the same way, with `@ws_controller(path)` in place of the last two. `get_all_routes(app)` and OpenAPI report the final template.

A `prefix` is `""` or starts with `/`. It may hold `{param}` segments: `@module(prefix="/tenants/{tenant_id}")` lets a guard read `ctx.request.path_params["tenant_id"]` and a handler declare `tenant_id: Path[str]`. OpenAPI documents the parameter even for a route whose handler never reads it. A wildcard (`{*rest}`, `{rest:path}`) is rejected when the module is decorated, because a wildcard must be the last segment of a *full* route path.

A module's `prefix=` applies to its **own** `controllers=[...]` only. `imports=` never carries a prefix: a module imported by two parents would otherwise have two.

## Global prefix

<!-- docs-contract: run -->
```python
from lauren import LaurenFactory, controller, get, module
from lauren.testing import TestClient


@controller("/users")
class Users:
    @get("/")
    async def index(self) -> list[dict]:
        return []


@controller("/ping")
class Ping:
    @get("/")
    async def ping(self) -> dict:
        return {"ok": True}


@module(controllers=[Users])
class UsersModule:
    pass


@module(controllers=[Ping])
class OpsModule:
    pass


@module(imports=[UsersModule, OpsModule])
class AppModule:
    pass


app = LaurenFactory.create(
    AppModule,
    global_prefix="/api",
    global_prefix_exclude=[OpsModule],                    # modules, controllers, or exact pre-prefix paths
    openapi_url="/openapi.json",                          # documentation URLs stay absolute
)
with TestClient(app) as client:
    assert client.get("/api/users").status_code == 200
    assert client.get("/users").status_code == 404
    assert client.get("/ping").json() == {"ok": True}      # excluded module: unprefixed
```

`global_prefix_exclude` entries are module classes (every route of the module's own controllers), controller classes, or exact *pre-prefix* path templates (module prefix + controller prefix + route path, as written). An entry that names nothing fails startup with `StartupError` (`reason="unknown_prefix_exclusion"`). A `global_prefix` that is not `""` or a path starting with `/` fails with `reason="invalid_global_prefix"`.

The global prefix never applies to the documentation routes (`docs_url`, `openapi_url`, ...), to `mounts=`, or to `HealthModule` probes (a load balancer's probe path should not move when an API prefix is added; route the module through a `RouterModule` tree to move it on purpose). It works with **one** DI container, **one** lifecycle and **one** OpenAPI document, which is what separates it from `app.mount("/api", sub_app)`. The imperative `Lauren(global_prefix="/api")` takes the same options.

## Layered policies

A module can declare `guards`, `interceptors`, `middlewares`, `exception_handlers`, `tags` and `metadata`. They accept what `@use_guards`, `@use_interceptors`, `@use_middlewares` and `@use_exception_handlers` accept, are validated at decoration time with the same errors (`GuardConfigError`, ...), and drop `None` entries. Policy classes need no `@injectable`: they are registered with the DI container exactly like controller-level ones.

Each concern has one rule, and stacking **accumulates**: a module guard never replaces a controller guard, both run.

| Concern | Order / rule |
|---|---|
| Guards | global → ancestors → module → controller → route. The first `False` or raise short-circuits |
| Interceptors | global (outermost) → ancestors → module → controller → route (innermost) |
| Route middlewares | ancestors → module → controller → route. Global middlewares still run before routing; module middlewares are *route layers* that never see a 404 |
| Exception handlers | route → controller → module → ancestors (inner to outer) → global; the first match wins |
| `metadata` | module defaults ← controller ← route, per key; the closest wins (typed keys apply their own merge policy) |
| OpenAPI `tags` | route, else controller, else module, else the closest ancestor module |
| OpenAPI `security` | derived from the full guard chain, module guards included, unless a controller sets `security=` |
| `on_disconnect=` / `timeout=` | route > controller > module (closest ancestor that sets one) > the app default; `timeout=None` on a module opts out of `default_timeout` |
| `@cache_control` / `@etag` / `@require_if_match` | route > controller > module (closest ancestor) > `default_cache_control=` / `auto_etag=` |

WebSocket gateways run the module's guards and interceptors before their own and see its metadata; module `middlewares` and `exception_handlers` apply to HTTP routes only (WebSocket connections run no middleware).

`@cache_control(...)`, `@etag(...)` and `@require_if_match()` placed on the module class are its caching defaults:

<!-- docs-contract: run -->
```python
from lauren import LaurenFactory, cache_control, controller, get, module
from lauren.testing import TestClient


@controller("/catalog")
class Catalog:
    @get("/")
    async def index(self) -> list[dict]:
        return []

    @get("/me")
    @cache_control(no_store=True)         # the route wins over the module
    async def mine(self) -> dict:
        return {}


@cache_control(max_age=300, private=True)
@module(controllers=[Catalog], timeout=2.0, on_disconnect="cancel", metadata={"area": "catalog"})
class CatalogModule:
    pass


with TestClient(LaurenFactory.create(CatalogModule)) as client:
    assert client.get("/catalog").headers["cache-control"] == "private, max-age=300"
    assert client.get("/catalog/me").headers["cache-control"] == "no-store"
```

### Opting a route out of a module policy

There is deliberately **no** decorator that removes an inherited module policy: a removal makes the effective policy impossible to audit. Declare the exception as metadata that the guard reads, so it is documented, greppable and visible in `get_all_routes` / the manifest:

<!-- docs-contract: run -->
```python
from lauren import ExecutionContext, LaurenFactory, controller, module, post, set_metadata
from lauren.testing import TestClient


class AdminGuard:
    async def can_activate(self, ctx: ExecutionContext) -> bool:
        if ctx.get_metadata("public", False):
            return True
        return ctx.request.headers.get("x-role") == "admin"


@controller("/auth")
class AdminAuth:
    @post("/login")
    @set_metadata("public", True)         # documented and greppable
    async def login(self) -> dict:
        return {"token": "t"}

    @post("/rotate")
    async def rotate(self) -> dict:
        return {"rotated": True}


@module(controllers=[AdminAuth], prefix="/admin", guards=[AdminGuard])
class AdminModule:
    pass


with TestClient(LaurenFactory.create(AdminModule)) as client:
    assert client.post("/admin/auth/login").status_code == 200
    assert client.post("/admin/auth/rotate").status_code == 403
```

With typed keys (`MetadataKey`) the exemption is checked by the type system and can pin security settings with `merge="outer"` (see [Typed Metadata](typed-metadata-and-state.md)).

## The routing tree

Nested feature areas need their ancestors' prefixes **and** policies. Because `imports=` is a DI edge that may legitimately appear in many places, nesting is declared separately, NestJS-style:

<!-- docs-contract: run -->
```python
from lauren import (
    ExecutionContext,
    LaurenFactory,
    Response,
    Route,
    RouterModule,
    controller,
    exception_handler,
    get,
    module,
)
from lauren.testing import TestClient


class StaffGuard:
    async def can_activate(self, ctx: ExecutionContext) -> bool:
        return ctx.request.headers.get("x-staff") == "1"


class LedgerClosed(Exception):
    pass


@exception_handler(LedgerClosed)
class LedgerErrors:
    async def catch(self, exc: LedgerClosed, request):
        return Response.json({"error": "ledger_closed"}, status=409)


@controller("/summary")
class Reports:
    @get("/")
    async def summary(self) -> dict:
        return {"report": "summary"}


@controller("/invoices")
class Invoices:
    @get("/")
    async def index(self) -> dict:
        raise LedgerClosed()


@controller("/home")
class Home:
    @get("/")
    async def home(self) -> dict:
        return {"home": True}


@module(guards=[StaffGuard], exception_handlers=[LedgerErrors], tags=["backoffice"])
class BackofficeModule:
    pass


@module(controllers=[Reports])
class ReportsModule:
    pass


@module(controllers=[Invoices], prefix="/v1")
class BillingModule:
    pass


@module(controllers=[Home])
class PublicModule:
    pass


@module(
    imports=[
        RouterModule.register(
            [
                Route(
                    "/backoffice",
                    BackofficeModule,
                    children=[
                        Route("/reports", ReportsModule),   # /backoffice/reports/summary
                        Route("/billing", BillingModule),   # /backoffice/billing/v1/invoices
                    ],
                ),
                Route("/public", PublicModule),
            ]
        )
    ]
)
class AppModule:
    pass


with TestClient(LaurenFactory.create(AppModule)) as client:
    staff = {"x-staff": "1"}
    assert client.get("/public/home").json() == {"home": True}
    assert client.get("/backoffice/reports/summary").status_code == 403          # the ancestor's guard
    assert client.get("/backoffice/reports/summary", headers=staff).json() == {"report": "summary"}
    response = client.get("/backoffice/billing/v1/invoices", headers=staff)
    assert (response.status_code, response.json()) == (409, {"error": "ledger_closed"})  # the ancestor's handler
```

- `RouterModule.register(...)` returns a generated `@module` class that **imports every referenced module**, so each feature module is listed once.
- A module's tree path is the concatenation of `Route.path` from the root of its tree, followed by the module's own `prefix=`. An ancestor contributes its `Route.path` and its policies to its descendants, not its own `prefix=`.
- A module may hold **one** tree position across all trees (`StartupError`, `reason="module_routed_twice"`, `detail["paths"]` lists both). A module outside every tree is routed at `global_prefix + module prefix`.
- `Route.path` follows the prefix rules (parameters allowed, no wildcard).
- The imperative API shares the implementation: `app.include_module(AdminModule, prefix="/admin")` is `Route("/admin", AdminModule)` in the root tree. `include_router(other, prefix=)` keeps its meaning for buffered function routes.

Module policies resolve their dependencies like controller-level ones (any provider of the app is visible to a guard, interceptor or handler class), so an ancestor's guard may depend on a service its child modules never import.

## Startup validation

| Misuse | Where caught | Error |
|---|---|---|
| `prefix` not a string, or non-empty without a leading `/` | `@module(...)` decoration | `DecoratorUsageError` (`detail["decorator"] == "module"`) |
| `prefix` / `Route.path` with a wildcard | decoration / `Route(...)` | `DecoratorUsageError` (`reason="wildcard_in_prefix"`) |
| A guard without `can_activate` (etc.) in module policies | decoration | `GuardConfigError` / `InterceptorConfigError` / `MiddlewareConfigError` / `ExceptionHandlerConfigError` |
| A controller listed in two modules | `LaurenFactory.create` | `StartupError` (`reason="controller_declared_twice"`, both module names) |
| A module in two tree positions | `LaurenFactory.create` | `StartupError` (`reason="module_routed_twice"`) |
| Invalid `global_prefix` | `LaurenFactory.create` | `StartupError` (`reason="invalid_global_prefix"`) |
| A `global_prefix_exclude` entry that matches nothing | `LaurenFactory.create` | `StartupError` (`reason="unknown_prefix_exclusion"`) |
| Two routes collide after composition | `LaurenFactory.create` | `RouterConflictError`, `detail` names both handlers and modules |

## Introspection

`reflect_module(M)` / `get_module_metadata(M)` expose the new `ModuleMeta` fields (`prefix`, `guards`, `interceptors`, `middlewares`, `exception_handlers`, `tags`, `metadata`, `on_disconnect`, `timeout`). On a built app, `get_all_routes(app)` reports the effective `full_path`, the effective `guards` / `interceptors` / `middlewares` (module and ancestors first) and the `owning_module`. The static `reflect_routes(cls)` stays controller-relative: a controller cannot know its module before the graph is compiled.

## Coming from NestJS

| NestJS | Lauren |
|---|---|
| `RouterModule.register([{ path, module, children }])` | `RouterModule.register([Route(path, Module, children=[...])])` |
| `app.setGlobalPrefix('api', { exclude: [...] })` | `LaurenFactory.create(..., global_prefix="/api", global_prefix_exclude=[...])` |
| `consumer.apply(M).forRoutes(...)` (string patterns) | `@module(middlewares=[M])` (refactor-safe, no route strings) |
| Module `imports` | Still only DI visibility: nesting is the tree |

## Pitfalls

- **Expecting `imports=` to propagate a prefix.** It does not; use `RouterModule.register`.
- **Putting `@use_guards` on a module class.** It is ignored for routing; write `@module(guards=[...])`.
- **Reading a prefix parameter without declaring it** in the handler: it is in `request.path_params`, and guards can use it.
- **A module middleware for 404s.** Module middlewares are route layers (they run after routing); use a global middleware for traffic that matched no route.

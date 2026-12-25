# App & Factory

The top-level entry points for creating and running a Lauren application.

## LaurenFactory

::: lauren.LaurenFactory

### `LaurenFactory.create()` parameters

| Parameter | Type | Default | Description |
|---|---|---|---|
| `root_module` | `type` | *(required)* | Root `@module` class |
| `strict_lifecycle` | `bool` | `True` | Raise on double-startup/shutdown |
| `global_middlewares` | `Iterable[type]` | `None` | Middleware classes wrapping every request |
| `global_guards` | `Iterable[type]` | `None` | Guard classes running before route handlers |
| `global_interceptors` | `Iterable[type]` | `None` | Interceptor classes wrapping handler execution |
| `global_exception_handlers` | `Iterable[Any]` | `None` | Exception handlers (`@exception_handler` decorated) |
| `global_providers` | `Iterable[Any]` | `None` | DI providers visible to every module |
| `max_body_size` | `int` | `1_048_576` | App-wide request body limit in bytes (routes override it with `max_body_size=`) |
| `app_state` | `AppState` | `None` | Application-level state container |
| `logger` | `Logger` | `None` | Logger instance (defaults to `NullLogger`) |
| `openapi` | `OpenAPIConfig` | `None` | Startup-built OpenAPI contract and docs UIs ([guide](../guides/openapi.md)); cannot be combined with the `openapi_*` / `docs_url` / `redoc_url` options below |
| `openapi_info` | `dict[str, Any]` | `None` | OpenAPI info block (`title`, `version`, etc.) |
| `openapi_servers` | `list[dict[str, Any]]` | `None` | OpenAPI servers list |
| `openapi_security_schemes` | `dict[str, Any]` | `None` | OpenAPI security schemes |
| `openapi_url` | `str` | `None` | URL path for OpenAPI JSON endpoint |
| `docs_url` | `str` | `None` | URL path for Swagger UI |
| `redoc_url` | `str` | `None` | URL path for ReDoc |
| `arena` | `RequestArena` | `None` | Pre-built request arena (mutually exclusive with `arena_capacity`) |
| `arena_capacity` | `int` | `None` | Arena pool capacity (mutually exclusive with `arena`) |
| `json_encoder` | `JSONEncoder` | `None` | JSON encoder (`StdlibJSONEncoder`, `OrjsonEncoder`, `MsgspecEncoder`) |
| `signals` | `SignalBus` | `None` | Lifecycle event bus (per-app isolation) |
| `error_format` | `str` | `"default"` | Error envelope: `"default"`, `"rfc9457"` (RFC 9457 problem details) or `"rfc7807"` (legacy problem details) — see [Error Catalog](errors.md#problem-details-rfc-9457) |
| `problem_type_base` | `str` | `None` | Problem-details `type` prefix: `type = base + code` for errors without their own `problem_type` |
| `debug` | `bool \| DebugConfig` | `False` | [Debug error pages](../guides/debugging.md) for unhandled errors (development only; loopback clients by default) |
| `root_path` | `str` | `""` | ASGI root path prefix stripped from requests |
| `mounts` | `dict[str, Any]` | `None` | Pre-built sub-app mounts (`{path: app}`) |
| `sessions` | `SessionConfig` | `None` | Enable signed-cookie sessions |
| `content` | `ContentConfig` | `None` | Content policy: `strict_content_type`, `malformed_body_status`, `codecs`, `default_produces`, `strict_accept` — see [Content Negotiation & Body Limits](../guides/content-negotiation.md) |
| `routing` | `RoutingConfig` | `None` | [HTTP routing](../guides/routing.md): HEAD/OPTIONS, trailing-slash policy, converters, raw-path matching and host routing |
| `lazy_startup` | `bool` | `True` | Start on the first HTTP / WebSocket request when the server sent no lifespan events (logs a warning); `False` keeps the app cold until `await app.startup()` |
| `hosted_services` | `bool` | `True` | `False` discovers and validates `@hosted_service` classes but does not start them |
| `scheduler` | `bool` | `True` | `False` keeps scheduled jobs validated (and `SchedulerRegistry.trigger` working) but fires nothing |
| `proxy` | `ProxyConfig` | `None` | Trusted reverse proxies whose `Forwarded` / `X-Forwarded-*` headers set `request.client` / `scheme` / `host` / `root_path` — see [URLs, Proxies & Signed Links](../guides/urls-and-proxies.md#trusted-reverse-proxies) |
| `public_base_url` | `str` | `None` | The app's public URL: absolute links from `UrlBuilder` and the origin of pagination `Link` URLs |
| `url_signing` | `UrlSigningConfig` | `None` | Enables signed URLs (`UrlBuilder.signed_url_for`, the `ValidSignature` guard) |
| `on_disconnect` | `str` | `"continue"` | App default for a request whose client disconnects before the response starts: `"continue"` or `"cancel"` (a route's or controller's own `on_disconnect=` wins). Streaming responses always stop — see [Request Deadlines & Client Disconnects](../guides/request-deadlines.md) |
| `ws_shutdown` | `WsShutdown` | `None` | How WebSocket connections end at shutdown: close code, reason, grace period and spread (`None`: `1001`, 5 s, all at once) — see [When the app shuts down](../guides/websockets.md#when-the-app-shuts-down) |
| `stream_shutdown` | `StreamShutdown` | `None` | How event streams end at shutdown: whether they end or may finish, grace period and spread (`None`: they may finish) — see [When the app shuts down](../guides/server-sent-events.md#when-the-app-shuts-down) |
| `default_timeout` | `float` | `None` | Time budget in seconds of every route without its own `timeout=` (`None`: none); exhausting it answers 504 `request_timeout` |
| `send_timeout` | `float` | `60.0` | Ends the connection of a client that takes nothing of a response, a stream or a WebSocket message for so many seconds; slow clients are not affected (`None`: no limit) |
| `trust_deadline_header` | `bool` | `False` | Adopt the tighter of a route's budget and an inbound `X-Request-Deadline-Ms` header (internal services only) |
| `default_cache_control` | `Mapping[str, Any] \| str` | `None` | `Cache-Control` for `GET` / `HEAD` `2xx` responses whose route and controller declare no `@cache_control` — a directive mapping (`{"max_age": 0, "private": True}`) or a header string — see [Conditional Requests & Cache-Control](../guides/conditional-requests.md#declarative-policy-cache_control-and-etag) |
| `auto_etag` | `bool` | `False` | Give every `GET` / `HEAD` `200` response without an `ETag` a weak body-hash tag (`@etag(auto=True)` app-wide) |
| `global_prefix` | `str` | `None` | Prefix of every HTTP route and WebSocket gateway compiled from the module graph (`"/api"`), outside the routing-tree path, module `prefix=`, controller prefix and route path; documentation routes, `mounts=` and `HealthModule` probes stay absolute — see [Module Routing & Layered Policies](../guides/module-routing.md#global-prefix) |
| `global_prefix_exclude` | `Iterable[Any]` | `None` | What `global_prefix` skips: module classes, controller classes or exact pre-prefix path templates; an entry that names nothing fails with `reason="unknown_prefix_exclusion"` |
| `versioning` | `Versioning` | `None` | Where requests carry the API version (`Versioning.uri()`, `.header()`, `.query()`, `.media_type()`, `.vendor_media_type()`, `.custom()`, `.any_of()`) and its `default`, `supported`, `report` and `deprecations`; `@version("2")` without it fails with `reason="versioning_disabled"` — see [API Versioning & Deprecation](../guides/api-versioning.md) |
| `options` | `AppOptions` | `None` | Every option of this table as one frozen value, shared with `Lauren(options=...)` — see [Plugins & Application Options](../guides/plugins.md#one-options-model-appoptions); passing an option both ways raises `DecoratorUsageError` |
| `plugins` | `Sequence[LaurenPlugin]` | `()` | [Plugins](../guides/plugins.md) installed in list order before the module graph is built (global middlewares, guards, providers, modules, mounts, lifecycle callbacks, OpenAPI / manifest contributions) |
| `strict_request_scope` | `bool` | `False` | `True` raises `DIScopeViolationError` (`reason="no_active_scope"`) when a `Scope.REQUEST` provider is resolved outside a request, WebSocket connection or `app.scope()`; the default falls back to an untracked transient and warns once per provider — see [Dependency Injection](../guides/dependency-injection.md#request-scoped-providers-resolved-outside-any-scope) |

### `LaurenFactory.create_context()`

`LaurenFactory.create_context(root_module, *, hosted_services=False, scheduler=False, drain_timeout=10.0, **create_kwargs)`
builds the app with `create()` and returns an
[`ApplicationContext`](commands.md#applicationcontext): `async with` starts it
(without serving HTTP) and shuts it down. Hosted services and the scheduler
are off unless enabled. See [Commands & Scripts](../guides/commands-and-scripts.md).

## RoutingConfig and PathConverter

::: lauren.RoutingConfig

::: lauren.PathConverter

## Lauren

::: lauren.Lauren

`Lauren(...)` accepts every `LaurenFactory.create` option as a keyword argument (they are the fields of [`AppOptions`](../guides/plugins.md#one-options-model-appoptions); an unknown name is a `TypeError`) plus its own `title`, `version`, `description`, `servers` and `security_schemes`, and takes `options=AppOptions(...)` and `plugins=[...]`. Unlike the factory, `/openapi.json`, `/docs` and `/redoc` default to enabled.

FastAPI-inspired imperative API. Routes are registered via decorator methods (`@app.get`, `@app.post`, etc.) and compiled lazily — by the ASGI lifespan, `await app.startup()`, or the first request. `await app.startup()` only compiles; the ASGI lifespan — and `TestClient`, on entering `with` or on its first request, and an `ApplicationContext` (`ApplicationContext.from_lauren(app)`) — also start the app: singletons are built, their `@post_construct` hooks run, and then the `on_startup` hooks run (before hosted services start and before any request; a failing hook raises `StartupError`).

```python
from lauren import Lauren, Path

app = Lauren(title="My API", version="1.0.0")

@app.get("/items/{item_id}")
async def read_item(item_id: Path[int]) -> dict:
    return {"id": item_id}

# Include NestJS-style modules:
app.include_module(UserModule)
```

## LaurenApp

::: lauren.LaurenApp

### Key attributes

| Attribute | Type | Description |
|---|---|---|
| `router` | `Router` | Radix-tree router |
| `container` | `DIContainer` | Dependency injection container |
| `app_state` | `AppState` | Application-level state |
| `module_graph` | `ModuleGraph` | Compiled module graph |
| `arena` | `RequestArena` | Per-app request pool |
| `json_encoder` | `JSONEncoder` | Active JSON encoder |
| `signals` | `SignalBus` | Lifecycle event bus |
| `error_format` | `str` | `"default"`, `"rfc9457"` or `"rfc7807"` |
| `logger` | `Logger` | Application logger |
| `lifecycle_state` | `AppLifecycleState` | `CREATED`, `STARTING`, `READY`, `DRAINING`, `STOPPED` or `FAILED` — see [Health & Readiness Probes](../guides/health-checks.md#the-lifecycle-state) |
| `urls` | `UrlBuilder` | The app's URL builder (the instance `UrlBuilder` injects) — see [URLs, Proxies & Signed Links](../guides/urls-and-proxies.md) |

### Key methods

| Method | Description |
|---|---|
| `mount(path, app, *, lifespan=True)` | Mount an ASGI sub-application at `path`; mounted `LaurenApp` / `Lauren` apps start and stop with this app and foreign apps receive the ASGI lifespan (`lifespan=False` opts out) |
| `url_path_for(target, /, *, route=None, **params)` | App-relative path of a named route or handler reference (`/users/7`) |
| `startup()` | Run `@post_construct` hooks (then `Lauren.on_startup` hooks), start hosted services and emit lifecycle events |
| `shutdown(drain_timeout)` | Gracefully stop: drain requests, run `@pre_destruct` |
| `close_connections(timeout=None)` | End WebSocket connections and the event streams that are to end (`on_shutdown="end"`, channels), for a server that waits for them before `lifespan.shutdown`; `shutdown()` does it itself |
| `close_websockets(timeout=None)` | End every WebSocket connection as `ws_shutdown=` says and refuse new ones; `shutdown()` does it itself |
| `begin_draining(reason="")` | `READY → DRAINING`: readiness fails while requests are still served, and `RequestContext.stopping` turns `True` (idempotent) |
| `handle(request)` | Dispatch a `Request` through middleware, guards, and handler |
| `routes()` | Return compiled route list |
| `openapi()` | Return OpenAPI 3.1 document |
| `on_shutdown(callback)` | Register a shutdown callback (LIFO order) |
| `scope(name, *, values=None)` | Open an `OperationScope` for request-scoped providers outside a request |
| `context(*, hosted_services=False, scheduler=False, drain_timeout=10.0)` | Wrap the built, not yet started app in an [`ApplicationContext`](commands.md#applicationcontext) |

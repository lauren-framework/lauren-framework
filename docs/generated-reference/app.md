# App & Factory

The top-level entry points for creating and running a Lauren application.

### `LaurenFactory`

```python
class LaurenFactory
```

Produces :class:`LaurenApp` instances via the 7-phase pipeline.

#### `LaurenFactory.create`

```python
def create(root_module: type, strict_lifecycle: bool = True, global_middlewares: Iterable[type] | None = None, global_guards: Iterable[type] | None = None, global_interceptors: Iterable[type] | None = None, global_exception_handlers: Iterable[Any] | None = None, global_providers: Iterable[Any] | None = None, global_ws_guards: Iterable[type] | None = None, global_ws_interceptors: Iterable[type] | None = None, max_body_size: int = 1048576, app_state: AppState | None = None, logger: Logger | None = None, openapi_info: Any = _OPENAPI_UNSET, openapi_servers: Any = _OPENAPI_UNSET, openapi_security_schemes: Any = _OPENAPI_UNSET, openapi_url: Any = _OPENAPI_UNSET, docs_url: Any = _OPENAPI_UNSET, redoc_url: Any = _OPENAPI_UNSET, openapi: OpenAPIConfig | None = None, asyncapi: AsyncAPIConfig | None = None, asyncapi_url: str | None = None, asyncapi_docs_url: str | None = None, arena: RequestArena | None = None, arena_capacity: int | None = None, json_encoder: JSONEncoder | None = None, signals: SignalBus | None = None, error_format: str = 'default', root_path: str = '', mounts: dict[str, Any] | None = None, sessions: SessionConfig | None = None, content: ContentConfig | None = None, problem_type_base: str | None = None, debug: bool | DebugConfig = False, lazy_startup: bool = True, hosted_services: bool = True, scheduler: bool = True, validation: ValidationPolicy | None = None, strict_request_scope: bool = False, response_validation: str = 'off', json_fallback: str = 'warn', response_tuples: str = 'status', pagination: PaginationConfig | None = None, routing: RoutingConfig | None = None, proxy: ProxyConfig | None = None, public_base_url: str | None = None, url_signing: UrlSigningConfig | None = None, on_disconnect: str = 'continue', default_timeout: float | None = None, send_timeout: float | None = 60.0, trust_deadline_header: bool = False, default_cache_control: Mapping[str, Any] | str | None = None, auto_etag: bool = False, ws_limits: WsLimits | None = None, ws_shutdown: WsShutdown | None = None, stream_shutdown: StreamShutdown | None = None, observability: ObservabilityConfig | None = None, global_prefix: str | None = None, global_prefix_exclude: Iterable[Any] | None = None, versioning: Versioning | None = None, options: AppOptions | None = None, plugins: Sequence[LaurenPlugin] = ()) -> LaurenApp
```

Build a :class:`LaurenApp` from a root ``@module`` class.

The seven-phase pipeline is logged through ``logger`` (defaults to a
no-op :class:`~lauren.logging.NullLogger` when not provided, so
existing test suites remain silent). Pass
``logger=lauren.logging.default_logger()`` for a production-ready
configuration that auto-detects TTY vs JSON output.

Passing any of ``openapi_url``, ``docs_url``, or ``redoc_url``
exposes the corresponding documentation endpoint. The common
pattern is ``openapi_url='/openapi.json'``, ``docs_url='/docs'``,
``redoc_url='/redoc'`` — matching FastAPI conventions.

``global_guards`` and ``global_exception_handlers`` mirror NestJS's
app-level guards and exception handlers: every request runs through
them after the route is resolved (guards) or whenever the handler
raises (handlers). Per-route ``@use_guards`` and
``@use_exception_handlers`` declarations compose with these globals —
route handlers are tried first, then globals.

``content`` sets the request-body content policy
(:class:`~lauren.types.ContentConfig`). Left unset, apps with
``sessions=`` log mismatched JSON ``Content-Type`` values ("warn")
and other apps do not check them. It also registers body codecs
(``codecs=[MsgpackCodec()]``), the response media types of routes
without ``produces=`` (``default_produces``), the 406 policy
(``strict_accept``) and the status of malformed bodies
(``malformed_body_status``). A media type named by a route's
``consumes=`` / ``produces=`` that no codec serves fails here
(``reason="codec_not_registered"``).

``default_cache_control`` (a mapping of directives such as
``{"max_age": 0, "private": True}``, or a header string) is the
``Cache-Control`` of every ``GET`` / ``HEAD`` 2xx response whose route
and controller declare no ``@cache_control`` and whose handler set
none; ``auto_etag=True`` gives every such response without an
``ETag`` a weak body-hash tag (see :mod:`lauren.http_caching`).

``max_body_size`` is the app-wide body limit, also the ceiling for
global middleware that reads the body before routing;
``@post(..., max_body_size=...)`` and ``@controller(..., max_body_size=...)``
set a route's own limit (larger or smaller), applied right after routing.

``error_format`` picks the error wire shape: ``"default"`` (the
``{"error": {...}}`` envelope), ``"rfc9457"`` (RFC 9457 Problem
Details) or ``"rfc7807"`` (the legacy problem-details shape).
``problem_type_base`` (e.g. ``"https://errors.example.com/"``) builds
the problem-details ``type`` as ``base + code`` for errors without
their own ``problem_type``.

``debug=True`` (or a :class:`~lauren.types.DebugConfig`) enables
development error pages for unhandled exceptions, served to loopback
clients only by default. It is never enabled implicitly; ``create()``
logs a warning whenever it is on, and refuses it (``StartupError``,
``reason="debug_in_production"``) when the configuration module's
active profile is a production profile.

``lazy_startup`` (default ``True``) makes the app run :meth:`LaurenApp.startup`
on its first HTTP or WebSocket request when the ASGI server never
sent lifespan events (``httpx.ASGITransport``), logging a warning.
Pass ``False`` to keep such an app cold until ``startup()`` is awaited.

``hosted_services=False`` discovers and validates ``@hosted_service``
classes but does not start them; ``scheduler=False`` does the same for
scheduled jobs (``SchedulerRegistry.trigger`` still works). Tests and
one-off commands use them to build the full app without background work.

``validation`` (a :class:`~lauren.validation.ValidationPolicy`) sets how
request values are validated: the stdlib-model mode (``"warn"`` by
default in 1.x), JSON strictness, unknown keys, input echo and the
issue cap. Every extractor, WebSocket payload and stream item type is
compiled once here by the app's type compiler (``app.type_compiler``).

``strict_request_scope=True`` makes resolving a ``Scope.REQUEST``
provider outside any request, WebSocket connection or ``app.scope()``
raise :class:`~lauren.exceptions.DIScopeViolationError`
(``reason="no_active_scope"``). The default keeps the 1.x fallback — a
new, never torn down instance per resolution — and logs a warning once
per provider.

``response_validation`` is the default response contract of every route
(``@get(..., response_validation=...)`` overrides it): ``"off"`` (the
default) serializes the returned value as it is, ``"filter"`` projects
it onto the declared return type so undeclared fields never leave, and
``"strict"`` also validates every value. ``json_fallback`` decides what
an encoder does with an object it has no rule for: ``"dict"`` sends its
public attributes, ``"warn"`` (the default) does too and logs once per
type, ``"error"`` fails the response with a 500.

``response_tuples`` says what a returned ``(body, status)`` or
``(body, status, headers)`` tuple means. ``"status"`` (the default)
sends ``body`` with that status and those headers. With ``"data"``
every returned tuple is a JSON array, and only a ``Response``, a typed
result such as ``Created(...)`` and ``status_code=`` set a status or
headers. A return annotation such as ``-> tuple[User, int]`` then
raises :class:`~lauren.exceptions.DecoratorUsageError`. Another
tuple that looks like a status is logged once for each route. This is
for this app; mounted apps have their own setting.

``pagination`` (a :class:`~lauren.pagination.PaginationConfig`) sets the
app-wide paging defaults, maxima, parameter names, page envelope and
cursor secret; ``Annotated[OffsetPagination, PaginationConfig(...)]``
overrides per parameter. A route using ``CursorPagination`` without a
cursor secret fails here (``reason="pagination_secret_missing"``).

``routing`` (a :class:`~lauren.routing.RoutingConfig`) sets the router's
HTTP semantics: implicit ``HEAD`` (on by default) and ``OPTIONS``, the
trailing-slash policy, slash merging, raw-path matching and custom
path converters. Routing misses (404 / 405) reach the global
exception handlers before the built-in envelope is rendered.
``proxy`` (a :class:`~lauren.urls.ProxyConfig`) names the trusted
reverse proxies whose ``Forwarded`` / ``X-Forwarded-*`` headers set
``request.client`` / ``scheme`` and, with ``trust_host`` / ``trust_port`` /
``trust_prefix``, the host, port and ``root_path``; headers from any other peer
are ignored. ``public_base_url`` (``"https://api.example.com"``)
is the app's public URL, used by the injectable
:class:`~lauren.urls.UrlBuilder` for absolute links outside a request
and as the origin of pagination ``Link`` URLs. ``url_signing`` (a
:class:`~lauren.urls.UrlSigningConfig`) enables signed URLs; the
:class:`~lauren.urls.ValidSignature` guard without it fails here
(``reason="url_signing_disabled"``). Every HTTP route and WebSocket
gateway is named here; two routes with one explicit ``name=`` raise
:class:`~lauren.exceptions.RouterConflictError`
(``reason="duplicate_route_name"``).

``on_disconnect`` (``"continue"``, the default, or ``"cancel"``) is the
app-wide policy for a request whose client disconnects before the
response starts: ``"cancel"`` cancels the route's guards, interceptors
and handler and sends nothing (status 499 in telemetry); a controller's
or route's own ``on_disconnect=`` wins. Streaming responses are always
cancelled when the client leaves. ``default_timeout`` (seconds) is the
time budget of every route without its own ``timeout=`` (``None``: no
budget); an exhausted budget answers 504 ``request_timeout``.
``send_timeout`` (seconds) ends the connection of a client that takes nothing of a
response, a stream or a WebSocket message for that long; slow clients are not affected
(``None``: no limit).
``trust_deadline_header=True`` lets a caller shorten a route's budget
with ``X-Request-Deadline-Ms`` — only enable it on an internal service.

``observability`` (an :class:`~lauren.ObservabilityConfig`) configures request
ids (the inbound header and whether to trust it, ``echo_request_id``, a
custom factory), the label of an unmatched route, per-phase timings and the
``Server-Timing`` header. Every request runs under a
:class:`~lauren.RequestContext` regardless (``current_context()``); the
defaults add no header and record no timing.

``global_prefix`` (``"/api"``) prefixes every HTTP route and WebSocket
gateway compiled from the module graph, outside the routing-tree path,
module prefix, controller prefix and route path. The documentation
routes (``docs_url`` and friends), ``mounts=`` and ``HealthModule``
probes keep their own absolute URLs. ``global_prefix_exclude`` lists
what to keep unprefixed besides: module classes (every route of the
module's own controllers), controller classes, or exact pre-prefix path
templates; an entry that names nothing fails startup
(``reason="unknown_prefix_exclusion"``).

``versioning`` (``Versioning.uri(default="1")``, ``.header(...)``, ``.query(...)``,
``.media_type(...)``, ``.vendor_media_type(...)``, ``.custom(...)`` or ``.any_of(...)``;
see :mod:`lauren.versioning`) enables ``@version(...)``: several versions of a route,
selected before guards run. ``openapi_url="/openapi/{version}.json"`` then serves one
document per version. ``None`` (the default) changes nothing.

``options`` (an :class:`~lauren.AppOptions`) carries every option above
as one value, shared with ``Lauren(options=...)``; passing an option both
ways raises :class:`~lauren.exceptions.DecoratorUsageError`. ``plugins``
installs :class:`~lauren.LaurenPlugin` instances: each contributes global
middlewares, guards, providers, modules, mounts and lifecycle callbacks
through an :class:`~lauren.AppBuilder` before the module graph is built
(global middleware order: plugin ``"outermost"``, the session engine,
plugin ``"outer"``, ``global_middlewares``, plugin ``"inner"``).

#### `LaurenFactory.create_context`

```python
def create_context(root_module: type, hosted_services: bool = False, scheduler: bool = False, drain_timeout: float = 10.0, create_kwargs: Any = {}) -> ApplicationContext
```

Build the app with :meth:`create` and wrap it in an :class:`~lauren.context.ApplicationContext`.

The graph is the server's — every phase runs, routes included, so if
a command or script boots, the server boots — but nothing is served.
``async with LaurenFactory.create_context(AppModule) as ctx:`` runs
``startup()`` on enter and ``shutdown(drain_timeout=...)`` on exit.
Hosted services and the scheduler are **off** by default (pass
``hosted_services=True`` for a worker); ``create_kwargs`` go to
:meth:`create` unchanged.

### `Lauren`

```python
class Lauren(title: Any = _OPENAPI_UNSET, version: Any = _OPENAPI_UNSET, description: Any = _OPENAPI_UNSET, servers: Any = _OPENAPI_UNSET, security_schemes: Any = _OPENAPI_UNSET, options: AppOptions | None = None, plugins: Sequence[LaurenPlugin] = (), option_kwargs: Any = {})
```

A FastAPI-inspired ASGI application over lauren's module pipeline.

All constructor arguments have defaults; the canonical call is simply
``Lauren()``. Routes are added with the verb decorators
(``get`` / ``post`` / ``put`` / ``delete`` / ``patch`` / ``head`` /
``options``), modules are merged with :meth:`include_module`, and
middleware is appended with :meth:`add_middleware`.

#### `Lauren.get`

```python
def get(self, path: str = '/', kw: Any = {}) -> Callable[[Callable[..., Any]], Callable[..., Any]]
```

Register a ``GET`` route. Mirrors FastAPI's ``@app.get``.

#### `Lauren.post`

```python
def post(self, path: str = '/', kw: Any = {}) -> Callable[[Callable[..., Any]], Callable[..., Any]]
```

#### `Lauren.put`

```python
def put(self, path: str = '/', kw: Any = {}) -> Callable[[Callable[..., Any]], Callable[..., Any]]
```

#### `Lauren.patch`

```python
def patch(self, path: str = '/', kw: Any = {}) -> Callable[[Callable[..., Any]], Callable[..., Any]]
```

#### `Lauren.delete`

```python
def delete(self, path: str = '/', kw: Any = {}) -> Callable[[Callable[..., Any]], Callable[..., Any]]
```

#### `Lauren.head`

```python
def head(self, path: str = '/', kw: Any = {}) -> Callable[[Callable[..., Any]], Callable[..., Any]]
```

#### `Lauren.options`

```python
def options(self, path: str = '/', kw: Any = {}) -> Callable[[Callable[..., Any]], Callable[..., Any]]
```

#### `Lauren.route`

```python
def route(self, path: str = '/', methods: Any, kw: Any = {}) -> Callable[[Callable[..., Any]], Callable[..., Any]]
```

Register one handler for several methods, like :func:`lauren.route`.

#### `Lauren.any_method`

```python
def any_method(self, path: str = '/', kw: Any = {}) -> Callable[[Callable[..., Any]], Callable[..., Any]]
```

Register a handler for every method at ``path``, like :func:`lauren.any_method`.

#### `Lauren.include_module`

```python
def include_module(self, module_cls: type, prefix: str | None = None) -> None
```

Merge a NestJS-style ``@module`` class into this application.

Every provider declared inside the included module (and anything it
re-exports) becomes visible to the synthetic app-level module. Call
as many times as needed before :meth:`startup`.

``prefix="/admin"`` mounts the module's own controllers and gateways
under that path (before the module's own ``prefix=``), exactly like
``Route("/admin", module_cls)`` in a :class:`~lauren.RouterModule`
tree, so the module's policies apply to everything under it. A module
holds one position: including it again with a different prefix raises
``StartupError`` (``reason="module_routed_twice"``).

#### `Lauren.include_router`

```python
def include_router(self, other: 'Lauren', prefix: str = '') -> None
```

Merge another :class:`Lauren` instance's routes and modules.

Every buffered route on ``other`` is copied into ``self`` with
``prefix`` prepended, and ``other``'s included modules are pulled
in too. Neither instance compiles until :meth:`startup` runs on
``self``. ``other`` must itself be uncompiled.

#### `Lauren.add_middleware`

```python
def add_middleware(self, cls: type) -> None
```

Register a middleware class globally.

The class must be decorated with ``@middleware()`` (defining a
``dispatch(request, call_next)`` coroutine). Middleware runs in
insertion order around every request.

#### `Lauren.add_guard`

```python
def add_guard(self, cls: type) -> None
```

Register a guard class globally.

The class must define ``can_activate(context)``. Global guards
run before any per-route ``@use_guards`` chain on every request.
Equivalent to passing ``global_guards=[...]`` to
:meth:`LaurenFactory.create`.

#### `Lauren.add_interceptor`

```python
def add_interceptor(self, cls: type) -> None
```

Register an interceptor class globally.

The class must be decorated with ``@interceptor``. Global interceptors
run after guards and before route handlers on every request. Equivalent
to passing ``global_interceptors=[...]`` to :meth:`LaurenFactory.create`.

#### `Lauren.add_exception_handler`

```python
def add_exception_handler(self, handler: Any) -> None
```

Register an exception handler globally.

``handler`` must already be decorated with ``@exception_handler``.
It runs whenever a request handler raises an exception that
matches the handler's declared exception tuple, after any
per-route or controller-level handlers have been tried.

#### `Lauren.add_provider`

```python
def add_provider(self, provider: Any) -> None
```

Register a provider globally (visible to every module).

Accepts the same shapes as the module ``providers=`` list: an
``@injectable`` class, a function provider, or the result of
``use_value`` / ``use_class`` / ``use_factory`` / ``use_existing``.
Must be called before the application compiles.

#### `Lauren.mount`

```python
def mount(self, path: str, app: Any, lifespan: bool = True) -> None
```

Mount an ASGI sub-application at *path* (see :meth:`LaurenApp.mount`).

Buffered until the application compiles, like routes and modules;
calling it afterwards raises :class:`LifecycleViolationError`. A mounted
:class:`Lauren` / ``LaurenApp`` is started and stopped with this
application, and a foreign ASGI app receives the lifespan protocol
(``lifespan=False`` keeps it out).

#### `Lauren.add_plugin`

```python
def add_plugin(self, plugin: LaurenPlugin) -> None
```

Install a :class:`~lauren.LaurenPlugin`, like ``plugins=[...]`` on the constructor.

Plugins run in the order they were added (constructor ``plugins`` first)
when the application compiles; calling this afterwards raises
:class:`LifecycleViolationError`.

#### `Lauren.url_path_for`

```python
def url_path_for(self, target: Any, route: str | None = None, params: Any = {}) -> Any
```

The app-relative path of a route (see :meth:`LaurenApp.url_path_for`); compiles the app.

Routes registered with ``@app.get`` are named after their function
(``app.url_path_for("read_item", item_id=1)``) unless they pass
``name=``; the function itself works as a handler reference too.

#### `Lauren.on_startup`

```python
def on_startup(self, fn: Callable[[], Any]) -> Callable[[], Any]
```

Register a callable to run when the application starts.

Accepts both sync and async callables. Hooks run in registration order
inside ``LaurenApp.startup()`` (the ASGI lifespan, ``TestClient``, an
``ApplicationContext``) after all ``@post_construct`` hooks have fired
and before hosted services start or any request is dispatched. A
failing hook aborts startup with a :class:`StartupError`.

#### `Lauren.on_shutdown`

```python
def on_shutdown(self, fn: Callable[[], Any]) -> Callable[[], Any]
```

Register a callable to run during graceful shutdown.

Executes after in-flight requests drain and before
``@pre_destruct`` hooks on singleton providers.

#### `Lauren.startup`

```python
def startup(self) -> Any
```

Compile the application without starting it.

Safe to call multiple times — later calls return the already-compiled
:class:`LaurenApp`. Starting the app (building singletons, running
``@post_construct`` and then ``on_startup`` hooks) is the ASGI
lifespan's job; :class:`~lauren.testing.TestClient` compiles and
starts the app on its first request. Returns the underlying
:class:`LaurenApp` so tests can introspect it.

#### `Lauren.shutdown`

```python
def shutdown(self, drain_timeout: float = 10.0) -> None
```

Gracefully stop the underlying :class:`LaurenApp`.

A no-op if the app never compiled (nothing to shut down).

#### `Lauren.openapi`

```python
def openapi(self) -> dict[str, Any]
```

Return the OpenAPI 3.1 document.

Requires the app to have been compiled (either via :meth:`startup`
or an ASGI request). Raises :class:`LifecycleViolationError` if
called before compilation.

#### `Lauren.asyncapi`

```python
def asyncapi(self) -> dict[str, Any]
```

Return the AsyncAPI 3.0 document of the WebSocket gateways.

Like :meth:`openapi`, available once the app is compiled.

#### `Lauren.routes`

```python
def routes(self) -> list[Any]
```

Return the compiled route list.

Before compilation this reflects buffered routes as a list of
``(method, path, handler)`` tuples; afterwards it returns the
underlying :class:`LaurenApp`'s :class:`RouteEntry` objects for
parity with the classic API.

#### `Lauren.scope`

```python
def scope(self, name: str = 'operation', values: Mapping[Any, Any] | None = None) -> _context.OperationScope
```

Open an :class:`~lauren.context.OperationScope` on the compiled app.

Same as :meth:`LaurenApp.scope`. Raises
:class:`LifecycleViolationError` before the app has compiled.

#### `Lauren.begin_draining`

```python
def begin_draining(self, reason: str = '') -> bool
```

Same as :meth:`LaurenApp.begin_draining`; ``False`` before the app has compiled.

#### `Lauren.close_websockets`

```python
def close_websockets(self, timeout: float | None = None) -> None
```

Same as :meth:`LaurenApp.close_websockets`; does nothing before the app has compiled.

#### `Lauren.close_connections`

```python
def close_connections(self, timeout: float | None = None) -> None
```

Same as :meth:`LaurenApp.close_connections`; does nothing before the app has compiled.

### `LaurenApp`

```python
class LaurenApp(router: Router, container: DIContainer, module_graph: ModuleGraph, lifecycle: LifecycleScheduler, compiled_handlers: dict[tuple[str, str], CompiledHandler], global_middlewares: list[type], app_state: AppState, strict_lifecycle: bool = True, max_body_size: int = 1048576, logger: Logger | None = None, ws_router: Router | None = None, ws_gateways: dict[str, Any] | None = None, arena: RequestArena | None = None, signals: SignalBus | None = None, error_format: str = 'default', global_guards: list[type] | None = None, global_exception_handlers: list[Any] | None = None, global_interceptors: list[type] | None = None, global_providers: list[Any] | None = None, global_ws_guards: list[type] | None = None, global_ws_interceptors: list[type] | None = None, strict_content_type: bool | str = False, problem_type_base: str | None = None, debug: DebugConfig | None = None, guard_denials: dict[type, Any] | None = None, lazy_startup: bool = True, validation: ValidationRuntime | None = None, response_validation: str = 'off', json_fallback: str = 'warn', response_tuples: str = 'status', routing: RoutingConfig | None = None)
```

A compiled, ready-to-serve ASGI application.

Instances of this class are produced exclusively by :meth:`LaurenFactory.create`.

#### `LaurenApp.context_scope`

```python
def context_scope(self, kind: str = 'job', name: str = '', request_id: str | None = None, traceparent: str | None = None, tracestate: str | None = None, route: str | None = None, handler: str | None = None, baggage: Mapping[str, Any] | None = None) -> ContextScope
```

A block that runs with a :class:`~lauren.RequestContext` set, for work that is not a request.

``async with app.context_scope("job", request_id=job.id, traceparent=job.traceparent):``
gives a job, command or consumer the same correlation a request has:
``current_context()`` inside returns it. A ``traceparent`` persisted when the
work was queued continues that trace; without ``request_id`` a fresh one is
minted on first read. The slot is reset on exit, whatever the block does.

#### `LaurenApp.describe`

```python
def describe(self, include_metadata_values: bool = False) -> Any
```

Return the versioned manifest of this compiled app, without starting it.

Include user metadata values only when explicitly requested. Secret
wrappers stay redacted in either mode.

#### `LaurenApp.begin_draining`

```python
def begin_draining(self, reason: str = '') -> bool
```

Announce termination: move ``READY → DRAINING`` so readiness probes fail.

Requests are still served normally; the drain itself is
:meth:`shutdown`'s job. Call it before the server stops accepting
connections (a ``preStop`` window, a signal handler —
:func:`~lauren.signals.install_signal_handlers` does) so load
balancers polling readiness take the instance out of rotation first.
Running work learns of it through ``RequestContext.stopping``.
Synchronous and idempotent: returns ``True`` when it changed the
state, ``False`` in any state other than ``READY``.

#### `LaurenApp.close_connections`

```python
def close_connections(self, timeout: float | None = None) -> None
```

End what would keep a server from stopping: WebSocket connections and event streams.

WebSockets end as in :meth:`close_websockets`. The streams that
``on_shutdown="end"`` or ``StreamShutdown(event_streams="end")`` covers, and
those of :mod:`lauren.channels`, end between two events: the producer is
closed and the response completed, so that ``EventSource`` clients
reconnect. Returns when these are gone; ``timeout`` bounds the whole. The
app is ``DRAINING``; such a stream ends at once if it starts from now on.

Streams that may finish are neither ended nor waited for. A server such as
uvicorn then waits for them itself, without a limit unless its
``timeout_graceful_shutdown`` is set.

:meth:`shutdown` does this itself. Call it earlier when the server waits
for its connections before it sends ``lifespan.shutdown``, as uvicorn and
hypercorn do. A WebSocket handler or stream producer that awaits this is
left out: it would wait for itself. Lauren apps mounted in this one are
included.

#### `LaurenApp.close_websockets`

```python
def close_websockets(self, timeout: float | None = None) -> None
```

End every WebSocket connection as ``ws_shutdown=`` says and refuse new ones from now on.

Each connection gets its close frame, once the frame it is handling is
done, then ``@on_disconnect`` and teardown run; one that takes longer than
``grace`` is cancelled. Returns when all are gone, after at most
``spread + grace`` seconds and a moment for the cancelled ones; ``timeout``
shortens that. HTTP requests are still served; the app is ``DRAINING``.

:meth:`shutdown` does this itself, and :meth:`close_connections` does it
together with event streams: call that one before the server stops. Lauren
apps mounted in this one are included, each with its own settings.

#### `LaurenApp.routes`

```python
def routes(self) -> list[RouteEntry]
```

#### `LaurenApp.openapi`

```python
def openapi(self, document: str | None = None) -> dict[str, Any]
```

Return an independent copy of a cached OpenAPI document.

#### `LaurenApp.asyncapi`

```python
def asyncapi(self) -> dict[str, Any]
```

Return an independent copy of the cached AsyncAPI 3.0 document of the WebSocket gateways.

#### `LaurenApp.on_shutdown`

```python
def on_shutdown(self, callback: Callable[[], Any]) -> Callable[[], Any]
```

Register a callback to run during :meth:`shutdown`.

Complements ``@pre_destruct`` by letting callers attach arbitrary
cleanup coroutines (or plain callables) without needing to express
them as DI-scoped providers. Usable as a decorator::

    @app.on_shutdown
    async def flush_buffers() -> None:
        ...

Callbacks run in reverse registration order (LIFO) after in-flight
requests have drained and **before** ``@pre_destruct`` hooks, so
they can use the DI graph if needed.

#### `LaurenApp.mount`

```python
def mount(self, path: str, app: Any, lifespan: bool = True) -> None
```

Mount an ASGI sub-application at *path*.

All requests whose path starts with *path* (or equals it exactly) are
forwarded to *app* after stripping the prefix.  The stripped portion
is appended to ``scope["root_path"]`` so the sub-application can
reconstruct absolute URLs correctly.

Mounts are checked in descending prefix-length order so a more-specific
prefix (``/api/v2``) always wins over a shorter one (``/api``).

Example::

    app = LaurenFactory.create(AppModule)
    app.mount("/legacy", legacy_asgi_app)
    app.mount("/files", static_files_app)

The same result can be achieved at build time via
``LaurenFactory.create(..., mounts={"/legacy": legacy_asgi_app})``.

The sub-application shares this app's lifetime: :meth:`startup` starts a
mounted :class:`LaurenApp` / :class:`~lauren.Lauren` (unless it is already
running) before this app reports ready, and :meth:`shutdown` stops it
again before this app's own ``@pre_destruct`` hooks. A foreign ASGI
application receives the ASGI lifespan protocol the same way — one that
does not speak lifespan is tolerated; pass ``lifespan=False`` to keep it
out of the lifespan altogether. Mount before :meth:`startup`: an
application mounted later is routed to but never started.

#### `LaurenApp.url_path_for`

```python
def url_path_for(self, target: Any, route: str | None = None, params: Any = {}) -> URL
```

The app-relative path of a route: ``app.url_path_for("users.show", id=7)`` → ``/users/7``.

``target`` is a route name or a handler reference
(``UserController.show``); ``route=`` picks one route of a handler
that has several. No root path or mount prefix is added — use
``request.url_path_for`` inside a request, or an injected
:class:`~lauren.urls.UrlBuilder`. Raises :class:`LookupError` for an
unknown target and :class:`ValueError` for missing / unexpected path
parameters.

#### `LaurenApp.scope`

```python
def scope(self, name: str = 'operation', values: Mapping[Any, Any] | None = None) -> OperationScope
```

Open a DI scope for work outside an HTTP request or WebSocket connection.

Returns a single-use :class:`~lauren.context.OperationScope` to use as
an async context manager. ``Scope.REQUEST`` providers resolved through
it get one instance per scope, torn down on exit (``@pre_destruct``,
then ``aclose()``, newest first). ``values`` seeds framework values
(``{JobContext: ctx}``) that constructors and :meth:`OperationScope.resolve`
receive as-is. Use it while the app is running (after
:meth:`startup`), so singletons have had their ``@post_construct``::

    async with app.scope("backfill") as scope:
        db = await scope.resolve(DbSession)

#### `LaurenApp.context`

```python
def context(self, hosted_services: bool = False, scheduler: bool = False, drain_timeout: float = 10.0) -> ApplicationContext
```

Wrap this built, not yet started app in an :class:`~lauren.context.ApplicationContext`.

For tooling that only knows ``main:app``; ``async with app.context() as ctx:``
starts the app without serving HTTP and shuts it down on exit. Hosted
services and the scheduler stay off unless enabled here (and on the
app). Raises :class:`~lauren.exceptions.LifecycleViolationError` when
the app was already started: one lifecycle has one owner.

#### `LaurenApp.startup`

```python
def startup(self) -> None
```

#### `LaurenApp.shutdown`

```python
def shutdown(self, drain_timeout: float = 10.0) -> None
```

Gracefully stop the application.

Steps (each logged as an event):

1. Mark the app not-running — no new request scheduling — and move
   ``READY → DRAINING`` (a no-op after :meth:`begin_draining`); the
   scheduler stops firing (hosted services keep running).
2. End WebSocket connections and event streams (:meth:`close_connections`)
   and drain in-flight requests, together up to ``drain_timeout`` seconds.
3. Await in-flight scheduled runs (``ScheduleModule`` ``job_drain_timeout``,
   default what is left of ``drain_timeout``), then cancel them.
4. Stop hosted services in reverse start order.
5. Await running ``@on_event`` handler tasks with what is left of the
   budget (or ``EventsModule``'s ``drain_timeout``), then cancel them —
   after jobs and services, so events they emit while stopping run.
6. Await signal listeners nobody waits for (``background=True``, ``emit_sync``)
   with what is left of the budget, then cancel them.
7. Invoke user-registered ``on_shutdown`` callbacks in reverse order.
8. Run ``@pre_destruct`` hooks in reverse topological order.

The app ends ``STOPPED`` (a ``FAILED`` app stays ``FAILED``).
Idempotent: concurrent or repeated calls return as soon as the first
shutdown has completed.

#### `LaurenApp.handle`

```python
def handle(self, request: Request) -> Response
```

Dispatch a :class:`Request` through middleware, guards and handler.

Global middlewares run **before** routing so they can intercept every
request — including OPTIONS preflight — regardless of whether a
matching route exists.  Per-route and controller middlewares run after
routing (they need access to the compiled handler).

Every dispatch acquires a :class:`RequestAllocation` bundle from
the app's :class:`RequestArena`. The bundle's ``request_cache``
holds request-scoped DI instances; ``framework_values`` is
re-populated per call with the live ``Request`` so the DI
container can short-circuit ``Request`` lookups; ``kwargs``
holds handler arguments assembled from the extractor plan.

Every container returned from the lease is cleared on exit, so
pooled allocations never leak user data across requests.

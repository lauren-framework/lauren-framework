# Guides

Step-by-step recipes for the things you'll do most often as you build a real Lauren application.

<div class="grid cards" markdown>

-   :material-needle: [__Declaring an Injectable__](declaring-injectables.md)

    ---
    The full lifecycle of an injectable — `@injectable`, scopes, function-based providers, lifecycle hooks, Protocols, multi-bindings.

-   :material-cog-outline: [__Custom Providers__](custom-providers.md)

    ---
    `use_value`, `use_class`, `use_factory`, `use_existing`, `Token`, and `Inject` — when `@injectable` isn't enough.

-   :material-transit-connection-variant: [__Advanced Dependency Injection__](advanced-di.md)

    ---
    `T | None` optional injection, `ModuleRef` for dynamic resolution without a global container, `Lazy[T]` to break cycles, `Factory[T]` for a fresh instance per call, keyed providers and `dict[str, T]` registries, and single-flight singletons.

-   :material-auto-fix: [__Implicit Parameter Extraction__](implicit-params.md)

    ---
    Path params, query params, and JSON bodies auto-detected from type annotations — no `Path[…]`/`Query[…]`/`Json[…]` boilerplate unless you need it.

-   :material-check-decagram: [__Validation__](validation.md)

    ---
    Native validation of dataclasses, `TypedDict` and `NamedTuple` (no pydantic needed), `Annotated` constraints, the structured `issues` 422 payload, `ValidationPolicy` and `TypeCompiler`.

-   :material-book-open-page-variant: [__Pagination__](pagination.md)

    ---
    `OffsetPagination` / `PageNumberPagination` / `CursorPagination[C]` parameters, `Page[T]` / `CursorPage[T]` responses, one envelope per app, RFC 8288 `Link` headers and signed, rotatable cursors.

-   :material-graph-outline: [__Inspecting Apps & CI Tooling__](tooling.md)

    ---
    `describe_app` snapshots the compiled route, provider and module graphs
    before lifecycle startup; `python -m lauren check` annotates CI failures.

-   :material-routes: [__HTTP Routing__](routing.md)

    ---
    Automatic HEAD, optional OPTIONS, typed path converters, trailing slashes, raw-path matching, host routing and global 404/405 handlers.

-   :material-sitemap-outline: [__Module Routing & Layered Policies__](module-routing.md)

    ---
    `@module(prefix=..., guards=[...])` owns a URL namespace and a policy stack; `RouterModule` nests feature areas, `global_prefix=` puts the whole API under one prefix, and every concern has one documented merge rule.

-   :material-source-branch: [__API Versioning & Deprecation__](api-versioning.md)

    ---
    `@version` with path, header, query or media-type strategies, `@deprecated` with standard sunset headers, and one OpenAPI document per version.

-   :material-magnify-plus: [__Custom Extractors__](custom-extractors.md)

    ---
    Build domain extractors like `CurrentUser`, `TenantId`, or `RequestSpan` and use them as parameter annotations.

-   :material-pipe: [__Pipes__](pipes.md)

    ---
    Post-extraction transforms: validate, coerce, enrich, or replace extracted values before they reach your handler. Function-based, class-based, chainable, and DI-aware.

-   :material-upload: [__File Uploads__](file-uploads.md)

    ---
    `UploadFile` for single and multi-file multipart uploads, mixed forms with `Form[T]`, optional files, Unicode filenames.

-   :material-file-edit-outline: [__Partial Updates (JSON Merge Patch)__](merge-patch.md)

    ---
    `MergePatch[Model]` applies a `PATCH` body to the current instance and validates the result; absent and `null` stay distinct.

-   :material-file-download-outline: [__File Responses & XML__](file-responses.md)

    ---
    `await Response.file(...)` for streamed downloads with `Content-Length`, `ETag` / `304`, byte ranges and Unicode-safe filenames, browser-inline previews, and XML responses with `Response.xml(...)`.

-   :material-cached: [__Conditional Requests & Cache-Control__](conditional-requests.md)

    ---
    `with_etag` / `with_last_modified` give automatic `304`s, `@cache_control` / `@etag` declare caching policy, `IfMatch` + `@require_if_match()` stop lost updates with `412` / `428`.

-   :material-flash-outline: [__103 Early Hints__](early-hints.md)

    ---
    `request.send_early_hints(...)` and `@early_hints(...)` tell the browser what to load while the response is still being prepared.

-   :material-shape-plus: [__Custom Responses__](custom-responses.md)

    ---
    Subclass `Response`, preserve the concrete type through dispatch, and expose domain-specific response builders or streaming bodies.

-   :material-file-check-outline: [__Response Contracts__](response-contracts.md)

    ---
    `status_code=`, typed results (`Created[T]`, `NoContent`), `response_validation="filter"` so internal fields never leave, `@raises`, `response_tuples` and `json_fallback`.

-   :material-shield-key: [__Custom Guards__](custom-guards.md)

    ---
    Authentication and authorization classes, route metadata, composition with class-level guards.

-   :material-key: [__Typed Metadata, State Keys & Composition__](typed-metadata-and-state.md)

    ---
    Type-safe route policy and request-state handoff, startup provenance checks and reusable decorator bundles.

-   :material-layers-triple: [__Custom Middleware__](custom-middleware.md)

    ---
    The onion model, request-id propagation, response post-processing, error handling.

-   :material-repeat: [__Interceptors__](interceptors.md)

    ---
    AOP-style wrappers that run after routing and guards. Full `ExecutionContext` access: transform results, add headers, implement caching, catch errors, and read route metadata.

-   :material-alert-circle-outline: [__Custom Exception Handlers__](custom-exception-handlers.md)

    ---
    Catch domain errors at the right scope. Class-form (DI-injected) vs function-form. Global vs per-controller vs per-route.

-   :material-bug-outline: [__Debug Error Pages__](debugging.md)

    ---
    `debug=True` in development: traceback, route chain and a redacted request summary for unhandled errors — loopback-only, refused in production.

-   :material-lan-connect: [__WebSockets__](websockets.md)

    ---
    First-class WebSocket gateways: `@ws_controller`, `@on_message`, typed frames, request/reply with `ref`, `@emits` events, limits and heartbeats, concurrency with `$cancel`, `BroadcastGroup` rooms, in-process testing.

-   :material-forum: [__Real-Time Channels__](channels.md)

    ---
    Topics for WebSocket and SSE clients on every worker: `Channels.broadcast`, `send_to_user`, presence, `TopicPolicy` join authorization, resumable SSE history, slow-client limits, pluggable `PubSub` backends.

-   :material-broadcast: [__Server-Sent Events__](server-sent-events.md)

    ---
    One-way streaming with `EventStream` and `ServerSentEvent`: keep-alive heartbeats, `Last-Event-ID` resumability, AI text-streaming patterns.

-   :material-swap-vertical: [__Typed Streaming__](typed-streaming.md)

    ---
    `StreamingResponse[T]` for outbound content-negotiated streams and `Stream[T]` for inbound typed iterators. SSE / NDJSON / JSON Lines, discriminated unions, bidirectional pipelines.

-   :material-timer-sand: [__Request Deadlines & Client Disconnects__](request-deadlines.md)

    ---
    Stop work for clients that left: streams are cancelled on disconnect, `on_disconnect="cancel"` cancels handlers (with `request.shield()` for critical sections), and `timeout=` bounds a route (504) with an injectable `Deadline` that passes the remaining budget downstream.

-   :material-radar: [__Request Context & Observability__](observability.md)

    ---
    `current_context()` and the injectable `RequestContext` (request id, route template, trace, baggage), `ObservabilityConfig`, `RequestRouted` / `RequestFinished` and WebSocket events, W3C trace propagation, phase timings and `Server-Timing`.

-   :material-chart-line: [__Prometheus Metrics__](metrics.md)

    ---
    `MetricsModule.for_root()` from `lauren.metrics`: request count, latency, size and in-flight by route template, a scrape endpoint, and an injectable registry with bounded cardinality. No dependency.

-   :material-signal: [__Signals & Lifecycle Events__](signals.md)

    ---
    `SignalBus` for typed pub/sub: `RequestComplete`, `StartupComplete`, background-task signals. MRO dispatch, error isolation, metrics/tracing patterns.

-   :material-heart-pulse: [__Health & Readiness Probes__](health-checks.md)

    ---
    `HealthModule.for_root()` with `/health/live`, `/ready`, `/startup` and a full report: `@health_check` methods with timeouts, single-flight and caching, the public lifecycle state, `begin_draining()` and Kubernetes manifests.

-   :material-bullhorn: [__Application Events__](events.md)

    ---
    Typed domain events between modules: `@on_event` handlers discovered and validated at startup, `EventBus` / request-scoped `EventPublisher`, inline / concurrent / background delivery, priorities, error policies, after-commit emission, testing aids.

-   :material-power-plug: [__Plugins & Application Options__](plugins.md)

    ---
    Install an extension package with one line: `LaurenFactory.create(AppModule, plugins=[...])`. A `LaurenPlugin` adds global middlewares (ordered around the session engine), guards, providers, modules, mounts, lifecycle callbacks and OpenAPI / manifest sections through a validated `AppBuilder`; `AppOptions` is the one options model of `LaurenFactory.create` and `Lauren(...)`; mounted sub-apps start and stop with their parent.

-   :material-view-module: [__Configurable & Global Modules__](configurable-modules.md)

    ---
    `ConfigurableModule[Options]` for `for_root` / `for_root_async` / `feature_module`: validated options, one module per configuration, services with ordinary lifecycle, a precise error when a template is configured twice; `@module(is_global=True)` for infrastructure exports.

-   :material-puzzle: [__Socket.IO__](socketio.md)

    ---
    Engine.IO v4 / Socket.IO v5 adapter — `@socketio_controller`, `@on_socketio_event`, `SocketIOConnection`, automatic ACKs, DI injection.

-   :material-lan-pending: [__AsyncAPI for WebSockets__](asyncapi.md)

    ---
    `app.asyncapi()` builds a validated AsyncAPI 3.0 document of your gateways at startup — channels, typed events, replies, security — served with a CSP-safe docs page; `strict=True` fails CI.

-   :material-sync-circle: [__Circular Module Imports__](circular-module-imports.md)

    ---
    Break circular import cycles between feature modules using `ForwardRef("ClassName")` in `@module(imports=[...])` — resolved lazily at startup.

-   :material-api: [__OpenAPI Contracts & Docs UIs__](openapi.md)

    ---
    `OpenAPIConfig` builds a cached OpenAPI 3.1 document at startup from the compiled routes — strict mode, extra document views, webhooks, and CSP-safe Swagger / ReDoc / Scalar / Elements pages.

-   :material-shield-lock: [__OpenAPI Security from Guards__](openapi-security.md)

    ---
    Annotate guard classes with `@openapi_security({"SchemeName": []})` and Lauren populates the `security` field on every protected operation automatically — OR / AND semantics, OAuth2 scopes, explicit overrides.

-   :material-server-network: [__Proxy & Static Files__](proxy-and-static-files.md)

    ---
    Run behind a reverse proxy with `root_path`, and serve static assets with `StaticFilesModule.for_root("/static", directory="./public")` — validators, ranges, `immutable` assets, SPA fallback, precompressed files, dotfile and path traversal protection, multiple mounts.

-   :material-link-variant: [__URLs, Proxies & Signed Links__](urls-and-proxies.md)

    ---
    Named routes, `request.url_for` / `url_path_for` from a name or a handler reference, the injectable `UrlBuilder`, the request URL model behind trusted proxies (`ProxyConfig`), and expiring signed links (`ValidSignature`).

-   :material-webhook: [__Signed Webhooks__](signed-webhooks.md)

    ---
    `@use_guards(webhook_guard(secret=...))` checks who sent a webhook before the handler runs: the Standard Webhooks format, GitHub, Slack, Stripe and other HMAC headers, secret rotation, replays, and signing your own.

-   :material-api: [__Typed API Clients__](typed-clients.md)

    ---
    `ApiClient.in_process(app)` / `.http(...)` call route handlers by reference and return the declared types, typed results and the server's own error classes; contracts for consumers that cannot import the server, a sync facade, and `generate_python_client` with a drift check.

-   :material-lightning-bolt: [__Background Tasks__](background-tasks.md)

    ---
    Fire-and-forget work after the response is sent. `BackgroundTasks` extractor, `TaskHandle`, sync/async callables, `BackgroundTaskFailed` signals, graceful-shutdown drain participation.

-   :material-clock-outline: [__Scheduling & Hosted Services__](scheduling.md)

    ---
    `@hosted_service` loops started after `@post_construct` and stopped before `@pre_destruct`, with restarts and backoff; `@interval` / `@cron` / `@run_once` jobs with overlap, jitter, timeouts, misfire handling and a DI scope per run; `SchedulerRegistry`; `ManualClock` for tests.

-   :material-console: [__Commands & Scripts__](commands-and-scripts.md)

    ---
    The app's DI graph and lifecycle without HTTP: `LaurenFactory.create_context`, operation scopes, `@command` methods run with `python -m lauren exec`, the console, testing with `ctx.run_command`, workers and Kubernetes `CronJob`s.

-   :material-cookie: [__Sessions__](sessions.md)

    ---
    Signed-cookie sessions: `sessions=SessionConfig(...)`, `session: Session` injection, pluggable `SessionStore` (in-memory, stateless cookie, Redis), secure-by-default cookies, `regenerate_id()` / `invalidate()`, and startup-validated config.

-   :material-database-clock: [__Stores & Caching__](caching.md)

    ---
    One async key-value `Store` (bounded `MemoryStore` in core) behind sessions, the `Cache` service (`get_or_set` with single-flight, tags, stale-while-revalidate), `@cache_response` with correct-by-default rules, `@idempotent` idempotency keys and `Lock`.

-   :material-tune-variant: [__Typed Configuration__](configuration.md)

    ---
    Settings classes validated inside `LaurenFactory.create`: `ConfigModule.for_root` / `for_feature`, layered `.env` / TOML / environment sources, profiles, `Secret[T]` redaction, and one aggregated `ConfigValidationError`.

-   :material-sync: [__Sync vs Async Handlers__](sync-handlers.md)

    ---
    Every handler may be `def` or `async def`. Sync handlers are automatically offloaded to a thread pool — no blocking the event loop.

-   :material-function-variant: [__Custom Route Handlers__](custom-route-handlers.md)

    ---
    `@staticmethod` and `@classmethod` bindings, writing decorators with `@functools.wraps`, environment-conditional handler selection at class-body time, and the descriptor protocol for advanced use cases.

-   :material-database-import: [__DI with Data Model Types__](di-model-types.md)

    ---
    Using `@dataclass`, Pydantic `BaseModel`, SQLAlchemy `DeclarativeBase`, and `SQLModel` with the DI container.

-   :material-shield-check-outline: [__Built-in Middlewares__](middlewares.md)

    ---
    `lauren.middlewares`: CORS, rate limits, gzip, security headers, request ids, trusted hosts, access log, HTTPS redirect, body limit and timeout, in the right order and behind a proxy.

-   :material-text-box-search-outline: [__Logging Pipeline__](logging-pipeline.md)

    ---
    `LoggingModule` and `LoggingService` for application logs: structured fields, context per request, secret redaction, sampling, console / file / queue / structlog backends.

-   :material-text-box-outline: [__Logging in Production__](logging.md)

    ---
    `ConsoleLogger` for development, `JsonLogger` for production, `InMemoryLogger` for tests. Log levels, env-var config, DI injection patterns, and coexistence with Python's `logging` module.

</div>

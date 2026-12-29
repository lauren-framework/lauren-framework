# AGENTS.md — Instructions for Coding Agents

This repository welcomes contributions from AI coding agents (Claude
Code, Cursor, Aider, Codex, Continue, etc.). This file is the
human-readable mirror of `.CLAUDE.md` and is the canonical entry
point consulted by agents that follow the [agents.md][agents-md]
convention.

[agents-md]: https://agents.md

## Quick Start

```bash
pip install -e ".[dev]"

# Only the tests that cover your change (never the full suite, see below):
pytest tests/unit/test_websockets_decorators.py -v
pytest -k "di and not websocket" -q

# Build the docs site (requires docs-requirements.txt):
make docs                    # mkdocs build --strict
make docs-serve              # live-reload at http://localhost:8000

# Build a release wheel:
make build                   # → ./dist/*.whl + ./dist/*.tar.gz
make build-check             # twine check

# Derive the next semantic tag before a release:
nox -s ver_inc -- --minor
nox -s ver_dec -- --patch
```

## Test Policy: the Full Suite Runs in CI on `dev`, Never Locally

This is a repository rule, not a suggestion.

1. **Never run the full test suite locally.** That means no `pytest`,
   `pytest tests/`, `nox -s tests` or `nox -s coverage`, and no running every
   layer one after another. Run only the test files or `-k` patterns that cover
   your change, plus the static gates: `nox -s lint typecheck docs_contract
   llms_check docs`.
2. **Merge the change to `dev`.** Pushing to `dev` runs the full suite in
   GitHub Actions (`.github/workflows/tests.yml`: Linux and Windows, every
   Python version, all optional-dependency sets, and coverage). macOS runs in
   `tests-macos.yml`, because GitHub often has no macOS runner to give. A
   *cancelled* macOS job never started: rerun it, it does not block a merge.
   A *failed* one is a real failure and does.
3. **Wait for `dev` to be green** (`gh run list --branch dev`). If it is red,
   fix it on `dev` before merging anything else.
4. **Only then merge `dev` into `main`.** Never merge a red or still-running
   `dev`, and never merge a feature branch straight into `main`.

## What Agents Should Always Do

1. **Follow the test policy above.** Run the tests that cover your change
   locally; the full suite runs in GitHub Actions on `dev`.
2. **Read `.CLAUDE.md` first.** It contains the design invariants. An
   agent proposal that violates those invariants should be rejected
   even if it passes tests.
3. **Add tests for every new behaviour.** Follow the unit/integration
   split in `tests/`. Name the test after the behaviour, not the
   internal symbol being tested.
4. **Prefer smaller, focused patches.** A feature is a separate PR
   from its documentation; a refactor is a separate PR from its
   consumers.
5. **Update `llms-full.txt`, `llms.txt`, and `README.md`** whenever a
   public name changes. These files are the machine-readable
   reference; agents downstream of yours rely on them.
6. **Update `docs/`** when a feature has a teaching story that goes
   beyond the API surface — the docs site is built with MkDocs
   Material, with `mkdocs.yml` controlling the navigation. Strict
   build (`mkdocs build --strict`) must pass.

## What Agents Should Never Do

- Never call `typing.get_type_hints` in framework code. Use
  `lauren._typing.resolve_type_hints`.
- Never mutate `__dict__` on decorated objects except to set a
  `__lauren_<feature>__` sentinel.
- Never introduce global mutable state. Everything lives on the
  `DIContainer` or the `LaurenApp`.
- Never add a runtime reflection call on the request path.
- Never swallow exceptions silently. Lenient fallbacks are allowed
  only when they surface a typed sentinel (e.g. `ForwardRef`) that
  the caller can detect.
- Never accept a *bare* decorator usage (`@my_decorator` instead of
  `@my_decorator()`) when the decorator takes options — Python
  silently passes the decoratee as the first arg. Reject loudly with
  `DecoratorUsageError`; the helper `_reject_bare_usage` in
  `decorators.py` is the model.
- Never auto-inherit decoration on subclasses. The framework's strict
  inheritance rule is one of its load-bearing invariants. Subclasses
  must explicitly re-decorate to opt in.
- Never `.clear()` a per-request container that an accessor hands out by
  reference — `Request.path_params` *is* the live `self._path_params`, so
  clearing it in place mutates a dict a middleware or background task may
  still hold from an earlier request. Assign a fresh container in `reset()`
  (`self._path_params = {}`), as it already does for `State`. The router
  populating the dict `reset()` just allocated is the one sanctioned
  in-place reuse. It is safe because that dict is guaranteed fresh and
  unshared with any earlier request, and it is load-bearing: a global
  middleware snapshot taken before routing depends on the params appearing
  in that same object.

## Decorator Rules (Mandatory)

These rules apply to every decorator in the framework and to any decorator
an agent writes. They take precedence over the general cheatsheet entry
on decorators.

1. **Decorator names must be `snake_case`.** Write `@use_guards`,
   `@exception_handler`, `@ws_controller`. Never `PascalCase` or
   `camelCase` names such as `@UseGuards` or `@useGuards`.
2. **A decorator MUST NOT modify the decorated entity.** It must not wrap,
   replace, rename or reassign the function or class, change its signature,
   or change its behaviour.
3. **A decorator can ONLY attach metadata.** Attaching metadata (for example
   by setting a `__lauren_<thing>__` attribute) is the only effect a
   decorator may have on the decorated entity. It then returns the decoratee
   unchanged.

## File-by-File Ownership

| Path                              | Contract                                     |
| --------------------------------- | -------------------------------------------- |
| `lauren/__init__.py`              | Public API surface + `__all__`               |
| `lauren/_loaded.py`               | `loaded(name)`: the module of an optional subsystem when something imported it, else `None`; a leaf without lauren imports |
| `lauren/_optional.py`             | Factory hooks of the optional subsystems (channels, scheduling, health, cache, stores, config, commands, gateways, pagination): "nothing declared" while the subsystem is not imported, the real hook otherwise |
| `lauren/_app.py`                  | `Lauren` high-level class                    |
| `lauren/_asgi/__init__.py`        | ASGI adapter, the runtime scheduler          |
| `lauren/_asgi/_openapi.py`        | OpenAPI 3.1 generator                        |
| `lauren/_asgi/_lifetime.py`       | Request lifetime: `RoutePolicy` (`on_disconnect=` / `timeout=` compiled in Phase 5, run around the request stage), `send_stream` (streams stop on disconnect), the 499 outcome. To bound a route's runtime or stop work for vanished clients, start here |
| `lauren/_disconnect.py`           | Client-disconnect `Watcher`, `Shield` (`request.shield()`), `RequestLife` (per-request state behind `Request._life`) |
| `lauren/_eager.py`                | `start_task`: eager tasks on Python 3.12+, scheduled ones on 3.11; used by the channel outbox and concurrent WebSocket frames |
| `lauren/_deadline.py`             | `Deadline` (injectable time budget), `timeout=` validation helpers |
| `lauren/http_caching.py`          | Public HTTP caching surface: `@cache_control`, `@etag`, `@require_if_match`, `IfMatch`, `FileResponse`, `Preconditions` |
| `lauren/_http/_repeated.py`       | `RepeatedChoice`: the negotiated result of repeated `Accept` / `Accept-Encoding` headers, bounded |
| `lauren/_http/_early_hints.py`     | `103 Early Hints`: `Link`, `@early_hints` and the `send` behind `request.send_early_hints(...)` |
| `lauren/_http/`                   | Validators + RFC 9110 §13.2.2 preconditions (`_validators`), `Cache-Control` directives (`_cache_control`), byte ranges (`_ranges`), RFC 6266/8187 dispositions (`_disposition`), `FileResponse` (`_file`), `request.preconditions` (`_conditional`), per-route policy + the post-handler dispatch step (`_policy`) |
| `lauren/_staticfiles.py`          | `StaticFilesModule`: stat-based streamed delivery, index / SPA fallback / precompressed / immutable, dotfile + symlink policy |
| `lauren/_static_cache.py`         | `StaticFileCache`: opt-in, bounded memory cache for small static files, checked again after `check_interval` |
| `lauren/_di/__init__.py`          | DI container, provider graph, cycles; `_GeneratorContextWrapper` for generator provider lifecycle |
| `lauren/_di/_advanced.py`         | `ModuleRef`, `Lazy`, `Factory`, `Keyed`, the `T \| None` / `Lazy` / `Factory` / `dict[str, T]` dependency specs, keyed tokens and `single_flight` |
| `lauren/_di/custom.py`            | `use_value` / `use_class` / `use_factory` /  |
|                                   | `use_existing` / `Token` / `Inject`          |
| `lauren/_di/_scope.py`            | Shared request-scope finaliser (`finalize_scope`) used by HTTP, WebSocket and `OperationScope`; `register_framework_value` |
| `lauren/_discovery.py`            | Startup discovery pass (Phase 6a): marker registry, `DiscoveryIndex`, compiled `CallPlan`s for provider methods |
| `lauren/context.py`               | `OperationScope` (public; built by `app.scope()`) and `ApplicationContext` (`LaurenFactory.create_context`, `app.context()`, `from_lauren`) |
| `lauren/commands.py`              | Public command surface (`command`, `Opt`, `CommandContext`, `CommandResult`, `CommandInfo`, `CommandParameter`) |
| `lauren/_commands/`               | `@command` marker (`_meta`), Phase 6a compiler + argparse parsers + `CommandRegistry` (`_compile`), `CommandContext` / `CommandResult` (`_context`), `python -m lauren` runner and TARGET resolution (`_runner`) |
| `lauren/__main__.py`              | `python -m lauren exec \| commands \| console` entry point |
| `lauren/events.py`                | Public application-event surface (`EventBus`, `EventPublisher`, `on_event`, `EventContext`, `EmitResult`, `EventsModule`, `TransactionPhase`, `UnitOfWork`) |
| `lauren/_events/`                 | Event bus internals: `@on_event` marker (`_meta`), handler validation + dispatch table (`_plan`), `EventBus` / `EventPublisher`, task tracking, shutdown drain, factory hooks (`_bus`) |
| `lauren/scheduling.py`            | Public hosted-service / scheduling surface (`@hosted_service`, `@interval`, `@cron`, `@run_once`, `ScheduleModule`, `SchedulerRegistry`, `CronExpression`, `SchedulerLock`, `ManualClock`) |
| `lauren/_scheduling/`             | Decorators + discovery markers (`_decorators`), supervisor (`_supervisor`), scheduler + registry (`_scheduler`), cron parser (`_cron`), clocks (`_clock`), contexts (`_context`), locks (`_lock`), `ScheduleModule` + factory phases (`_module`) |
| `lauren/health.py`                | Public health surface (`HealthModule`, `health_check`, `HealthResult`, `HealthStatus`) |
| `lauren/_health/`                 | Health internals: `@health_check` marker (`_meta`), values + aggregation (`_types`), built-in indicators (`_indicators`), check validation + per-app `HealthRuntime` (`_runtime`), `HealthModule.for_root` + factory hooks (`_module`) |
| `lauren/metrics.py`               | Public Prometheus surface (`MetricsModule`, `MetricsRegistry`, `Counter`, `Gauge`, `Histogram`); loaded only when imported |
| `lauren/_metrics/`                | Metric families, series limit and text exposition (`_registry`); `MetricsModule.for_root`, the lifecycle-event recorder and the scrape endpoint (`_module`) |
| `lauren/_discriminated.py`        | `Discriminated[A\|B,"key"]` — detection, validation, OpenAPI schema |
| `lauren/_encoders/`               | Optional encoder backends (e.g. `pydantic.py`); `_models.py` writes pydantic models straight to JSON when that yields the same bytes |
| `lauren/_routing/__init__.py`     | Radix-tree router, typed converters, host routing, HEAD/OPTIONS and slash policies |
| `lauren/_modules/__init__.py`     | Module graph, imports/exports validation, controller ownership (`controller_declared_twice`), `route_prefix` / `policies_for` lookups |
| `lauren/_modules/_routing.py`     | Routing-tree placements (`module_routed_twice`) and effective module policies (`ModulePolicies`: guards, interceptors, middlewares, exception handlers, tags, metadata levels, `on_disconnect` / `timeout`) |
| `lauren/routing.py`               | Public routing surface: `RoutingConfig`, `PathConverter`, `RouterModule`, `Route` |
| `lauren/_routing/_tree.py`        | `Route` nodes and `RouterModule.register` (the generated routing-tree module) |
| `lauren/_routing/_versions.py`    | Index of all version trees: which API versions serve a path, in one walk (404 / 405 / unsupported version) |
| `lauren/_routing/_compose.py`     | Effective path composition (`global_prefix`, module prefix, controller prefix, route path), `global_prefix_exclude`, route-conflict details |
| `lauren/versioning.py`            | Public versioning surface: `@version`, `@deprecated`, `ApiVersion`, `Versioning`, `Deprecation`, `VERSION_NEUTRAL` |
| `lauren/_versioning/`             | Version rules and dates (`_model.py`), strategies (`_strategies.py`), per-app resolution, selection, headers and per-version documents (`_runtime.py`) |
| `lauren/_modules/__init__.py`     | Module graph, imports/exports validation, global modules (`is_global`) |
| `lauren/_modules/configurable.py` | `ConfigurableModule` (dynamic modules: `for_root`, `for_root_async`, `feature_module`, `module_parts`), configured-module identity, duplicate-configuration diagnostics |
| `lauren/plugins.py`               | Public plugin surface (`LaurenPlugin`, `AppBuilder`, `AppOptions`, `ConfigurableModule`, `ModuleParts`) |
| `lauren/_plugins/`                | Plugin phase of `LaurenFactory.create` (`_builder`: ordering, dedup, `requires`, conflicts, `PluginRun`) and the shared `AppOptions` model (`_options`) |
| `lauren/_asgi/_mounts.py`         | Lifecycle of mounted sub-applications: start / stop of mounted Lauren apps, lifespan relay for foreign ASGI apps |
| `lauren/_lifecycle/__init__.py`   | post_construct / pre_destruct scheduler; sync hooks run in thread pool via asyncio.to_thread (timeout-protected, event-loop-safe); second pass runs generator provider teardown (code after yield) for SINGLETON scope |
| `lauren/_typing/`                 | ForwardRef / PEP 563 resolver                |
| `lauren/_validation.py`           | Provider-agnostic type detection + the 1.x shallow `validate_as` (legacy/warn modes, config loader) |
| `lauren/validation.py`            | Public validation surface: constraint markers, `ValidationPolicy`, `ValidationIssue`, `validation_config`, `TypeCompiler`, `validate` |
| `lauren/_schema/`                 | Native validation engine: `_compiler` (`TypeCompiler`/`CompiledType`), `_nodes` (validate/project/schema), `_issues`, `_markers`, `_backends` (pydantic/msgspec + pydantic error translation), `_msgspec_errors`, `_jsonschema`, `_params` (extraction/WS/stream plans, strategies, 422 aggregation), `_merge_patch` (`MergePatch[...]`: RFC 7396 merge, model views, patch schema), `_scalars` (shared with `_config/_coerce`) |
| `lauren/_ws_runtime.py`           | WebSocket dispatch loop + `WsConnectionContext` / `WsUpgradeRequest` |
| `lauren/_stream_shutdown.py`      | `StreamShutdown`, which streams end at shutdown, and their registry behind `LaurenApp.close_connections()` |
| `lauren/_ws_shutdown.py`          | `WsShutdown` and the open-connection registry behind `LaurenApp.close_websockets()` |
| `lauren/_context.py`              | Request context (`RequestContext`, the task-local slot, `current_context`, `ObservabilityConfig`, `ContextScope`); never imports the HTTP layer |
| `lauren/_trace.py`                | W3C Trace Context parsing / propagation (`TraceContext`) |
| `lauren/observability.py`         | Public observability surface (`RequestContext`, `ObservabilityConfig`, `TraceContext`, `current_context`, the request / WebSocket events) |
| `lauren/_asgi/_observe.py`        | Dispatcher helpers: open / close the context, `RequestFinished` (`finish_http`), byte counting, response stamping, phase-timing seams |
| `lauren/reflect/`                 | Full metadata introspection API — static readers, app readers, result types, WS composers |
| `lauren/reflect/_reader.py`       | Static readers: `reflect_controller`, `reflect_routes`, `reflect_exception_handlers`, … |
| `lauren/reflect/_app_reader.py`   | App readers: `get_all_routes`, `get_all_ws_gateways`, `get_route_metadata` |
| `lauren/reflect/_types.py`        | Frozen result types: `ReflectedRoute`, `ReflectedController`, `ReflectedWsGateway`, … |
| `lauren/decorators.py`            | User-facing decorators only; route-option validation table (`_ROUTE_OPTION_VALIDATORS`); `@raises`, typed key exports, `compose` |
| `lauren/_metadata.py`             | Typed metadata / state keys, compile-time merge, `compose`, `@provides_state` provenance checks |
| `lauren/responses.py`             | Typed results: `Ok`, `Created`, `Accepted`, `NoContent`, `Status` (no framework imports) |
| `lauren/_asgi/_contracts.py`      | Response contracts: `describe_responses` (status table, startup checks), `ResponsePlan` (runtime coercion + projection), `ResponseContractViolation` |
| `lauren/_schema/_contract.py`     | Filter / strict response projectors built over compiled validator nodes |
| `lauren/extractors.py`            | Typed extractors + pipes + custom extractors |
| `lauren/exceptions.py`            | The closed error catalog (table: `docs/reference/errors.md`) |
| `lauren/sessions.py`              | Public session surface (`Session`, `SessionConfig`, stores) |
| `lauren/config.py`                | Public typed-configuration surface (`ConfigModule`, `Secret`, sources, `Profile`, `load_settings`) |
| `lauren/_config/`                 | Settings loader: coercion table (`_coerce`), sources + `.env` parser (`_sources`), layered resolution + aggregated errors (`_loader`), `ConfigModule` + factory Phase 2b (`_module`), `Secret` (`_secret`) |
| `lauren/_sessions/`               | Session engine, stores, serializer, config (signing re-exported from `lauren/_signing.py`); `_adapters` (sessions / revocation on any `Store`) |
| `lauren/stores.py`                | Public store surface (`Store`, `MemoryStore`, `PrefixedStore`, `StoresModule`, `StoreToken`, `StoreRegistry`, `Lock`, `StoreSessionStore`, `StoreRevocationStore`) |
| `lauren/_stores/`                 | Store protocol + checks (`_protocol`), bounded `TTLMap` / `MemoryStore` (`_memory`), `PrefixedStore`, `Lock`, `StoresModule` + Phase 2 `install_stores` (`_module`), lifecycle adoption (`_lifecycle`) |
| `lauren/cache.py`                 | Public caching surface (`Cache`, `TypedCache`, `CacheModule`, `CacheCodec`, `JsonCacheCodec`, `cache_response`, `idempotent`, policies) |
| `lauren/channels.py`              | Public real-time surface (`Channels`, `ChannelsModule`, `Presence`, `TopicPolicy`, `PubSub`, `PresenceStore`, …) |
| `lauren/_channels/`               | Hub (`_hub`), bounded WebSocket outbox (`_outbox`), topic policies (`_policy`), presence (`_presence`), `PubSub` protocol + in-memory backend (`_pubsub`), topics / patterns / message (`_types`), `ChannelsModule` + Phase 2 `install_channels` (`_module`) |
| `lauren/testing/channels_contract.py` | Shared `PubSub` / `PresenceStore` contract suites, for core's and any other backend |
| `lauren/codecs.py`                | Public codec surface (`Codec`, `JsonCodec`, `MsgpackCodec`, `ContentConfig`) |
| `lauren/_codecs/`                 | Media types (`_media`), RFC 9110 `Accept` parser + negotiation shared with streams (`_accept`), codecs (`_codec`), `ContentConfig` resolution and per-route `ContentGate` / `BodyDecoding` / `Negotiation` compiled in Phase 5 (`_plan`) |
| `lauren/_cache/`                  | `Cache` service (`_service`), entry layout (`_entry`), codecs + typed decode (`_codec`), names of model fields in an entry (`_names`), decorators (`_policy`), response-cache keying / store rules / interceptor (`_response`), idempotency interceptor (`_idempotency`), `CacheModule` + factory hooks (`_module`) |
| `lauren/testing/store_contract.py` | Shared `Store` contract suite (`run_store_contract`, `STORE_CONTRACT_CHECKS`) for core and extension backends |
| `lauren/testing/sessions_contract.py` | Shared `SessionStore` / `RevocationStore` contract suites, for core's and any other backend |
| `lauren/_signing.py`              | The shared HMAC signer: key rotation, constant-time verify, per-feature `namespace` (sessions, pagination cursors, signed URLs) |
| `lauren/urls.py`                  | Public URL surface (`URL`, `UrlBuilder`, `ProxyConfig`, `UrlSigningConfig`, `ValidSignature`) |
| `lauren/_urls/`                   | Route names + `RouteTable` + `UrlBuilder` (`_registry`), URL templates and the path-parameter formatting hook (`_template`), `URL` + request `url_for` accessors (`_url`), name syntax (`_names`), `ProxyConfig` + `resolve_forwarded` (`_forwarded`), URL signer (`_signing`), factory hooks (`_module`) |
| `lauren/webhooks.py`              | Signed webhooks: `webhook_guard` / `WebhookGuard`, `StandardWebhooks`, `HmacScheme` (verify and `sign`); replay protection is `@idempotent(header="webhook-id")` |
| `lauren/pagination.py`            | Public pagination surface (`OffsetPagination`, `PageNumberPagination`, `CursorPagination`, `PaginationConfig`, `Page`, `CursorPage`, `paginate_sequence`) |
| `lauren/_pagination/`             | Pagination internals: config resolution (`_config`), paging values + `PaginationPlan` (`_params`, the `"pagination"` extraction source), cursor codec (`_cursor`), `Link` URLs (`_links`), page rendering (`_page`), OpenAPI contribution (`_openapi`) |
| `lauren/streaming.py`             | StreamingResponse[T], Stream, StreamReader   |
| `lauren/sse.py`                   | EventStream, ServerSentEvent, last_event_id  |
| `lauren/types.py`                 | Request, Response, State, Headers, Scope, `Discriminated`, … |
| `lauren/websockets.py`            | @ws_controller, @on_message, BroadcastGroup  |
| `lauren/socketio.py`              | Engine.IO/Socket.IO adapter (public)         |
| `lauren/serialization.py`         | JSON encoders: `StdlibJSONEncoder`, `OrjsonEncoder`, `MsgspecEncoder`, `PydanticEncoder`; encoder threaded app-wide; `@use_encoder(enc)` overrides per-route or per-controller (method > controller > app) |
| `lauren/logging/__init__.py`      | NestJS-style framework loggers, `LogLevel`; lazy exports of the pipeline |
| `lauren/logging/`                 | Logging pipeline: `LoggingModule`, `LoggingService`, `backends/`, `processors/`, context binding, `request_logging` |
| `lauren/middlewares/`             | Built-in middlewares: CORS, rate limit, concurrency limit, compression, gzip, decompression, security headers, request id, trusted hosts, access log, HTTPS redirect, body limit, timeout |
| `lauren/signals.py`               | POSIX signal integration (`install_signal_handlers(shutdown_delay=)` drains first), `SignalBus`, lifecycle events, `AppLifecycleState` |
| `lauren/servers.py`               | `serve_hypercorn`: run an app under hypercorn with a graceful, bounded shutdown (imports hypercorn when called) |
| `lauren/testing/`                 | `TestClient` (persistent portal loop), `AsyncTestClient`, `Test.create_testing_module` overrides, cookie jar, `WsTestClient`, opt-in `pytest_plugin` |
| `lauren/client.py`                | Public typed-client surface (`ApiClient`, `SyncApiClient`, `ApiError`, `Transport`, `InProcessTransport`, `HttpxTransport`, `ClientContract`, `build_contract`, `generate_python_client`, `lauren_extensions`) |
| `lauren/_client/`                 | Client internals: request binding + wire encoding (`_encode`), response / error / stream decoding (`_decode`), transports (`_transports`), contract (`_contract`), Python code generator (`_codegen`, `_codegen_runtime`), vendor extensions (`_extensions`) |
| `lauren/reflect/_plan.py`         | `get_route_plan` / `RoutePlan` / `ParamPlan` / `BodyPlan` / `ResultPlan`: the read-only compiled route view (works before startup) |
| `lauren/_di/_overrides.py`        | Build-time override plan read by `LaurenFactory.create` (only set by `lauren.testing`) |
| `lauren/docs.py`                  | Programmatic access to llms*.txt             |
| `lauren/llms-full.txt`            | Public-API reference for AI ingestion        |
| `lauren/llms.txt`                 | Short overview (llmstxt.org convention)      |

## Conventions Cheatsheet

- Python 3.11+, PEP 604 unions, `from __future__ import annotations`
  at the top of every module.
- Tests use pytest + `pytest-asyncio`. `asyncio_mode = "auto"` is set
  in `pyproject.toml`.
- Decorators attach metadata with name `__lauren_<thing>__` and return
  the decoratee unchanged. Bare usage is rejected with
  `DecoratorUsageError`.
- Stacking metadata decorators **accumulates**, never overwrites — verb
  decorators, every `@use_*`, and `@exception_handler` (its exception
  types) all merge when stacked.
- Errors inherit from `LaurenError` and ship a `detail` dict with
  machine-parseable keys (`target`, `param`, `token`, ...).
- HTTP-mapped errors render as
  `{"error": {"code": "...", "message": "...", "detail": {...}}}` —
  the envelope is stable across the entire framework (RFC 9457 problem
  details with `error_format="rfc9457"`). Raise the built-in HTTP errors
  (`NotFoundError`, `ConflictError`, `TooManyRequestsError`, …) and subclass
  them for domain codes; errors carry `headers=`.
- Subclasses do NOT inherit `@injectable` / `@controller` / `@module`
  / `@middleware()` / `@ws_controller` / `@exception_handler` decoration.

## Extension Packages

The middlewares most services need (CORS, rate limiting, compression, security
headers, host allow-list, ...) and the log pipeline are part of the framework:
`lauren.middlewares` and `lauren.logging`. Do not hand-roll them in examples or
skills. They add no required dependency, and `import lauren` does not load them;
keep it that way (`tests/unit/test_builtin_packages.py`).

The same goes for the optional subsystems. A public name of one (`Channels`, `cron`, `reflect_routes`, ...) is
listed twice in `lauren/__init__.py`, in the `TYPE_CHECKING` block and in `_LAZY_MODULES`, and loads on first
use. Core modules never import such a subsystem at module level: a factory hook goes through
`lauren/_optional.py`, which skips it when nothing imported the subsystem. Whatever an app uses must be loaded
before its first request (`tests/unit/test_lazy_imports.py`). pydantic and msgspec
follow the same rule: recognise their types with `lauren/_validation.py`, which never imports them, and import
them only to build something for a type of theirs.

`tests/unit/test_cost_guard.py` limits the modules `import lauren` loads, the Python calls a request makes and those
each route costs `LaurenFactory.create`, which must not grow with the size of the app. If a
change exceeds a limit, move the work to startup or do it once; raise the limit only when the request or the route
really needs it.

Other cross-cutting concerns (authentication, CSRF tokens, telemetry exporters,
networked stores and brokers) belong in separate packages: before adding one
here, check whether a middleware, guard or plugin outside the framework can do
the job. An extension package ships a `LaurenPlugin` (installed with one entry in `plugins=[...]`)
and/or a `ConfigurableModule` (`for_root` / `for_root_async`); see
`skills/building-extension-packages/`.

**Never recommend an install command (`pip install`, `uv add`, …) for a package
without first checking who owns that name on PyPI.** A familiar-looking name may
be registered by someone else, or be free for anyone to register. That applies to
docs, skills, docstrings and error messages. Describe what core does not
provide and show the core extension point instead.

## How to Propose Large Changes

For anything that touches more than two modules or changes the public
surface:

1. Open an issue with the title `RFC: <feature>`.
2. Describe the user-facing shape first (code examples).
3. Describe the internal change second.
4. Link every affected file.
5. Mark test scenarios with `- [ ]` checkboxes.
6. Note any docs page (under `docs/`) that needs adding or updating.

Agents should not silently ship RFC-sized patches; always split them.

## Definition of Done

A change is ready for merge when:

- [ ] The tests covering the change pass locally, and the full suite is green in
      GitHub Actions on `dev` (never run it locally; see Test Policy).
- [ ] After changing public docstrings or signatures: `nox -s reference`, and
      commit `docs/generated-reference/`.
- [ ] `nox -s docs_contract` passes: every doc code block compiles, the
      `run` examples execute, documented attributes exist (new ones are
      added to `docs_contract.toml`), and generated fact regions are
      current (`python scripts/sync_doc_facts.py`).
- [ ] New behaviour has at least one test in the matching layer, and
      the CI coverage job on `dev` stays above its 90 % branch-coverage floor.
- [ ] Public API changes are reflected in `__all__`, `llms.txt`,
      and `llms-full.txt`.
- [ ] User-facing additions have a doc page or section under `docs/`.
- [ ] `mkdocs build --strict` passes (no broken links).
- [ ] Commit messages follow `<scope>: <imperative>` format.
- [ ] No TODO / FIXME / XXX strings remain in the diff.

## Releasing

Releases go `dev` → PR → `main` → tag → PyPI. The version comes from the git
tag (setuptools-scm), so there is nothing to edit; **the tag is the release**.
Pushing a `vX.Y.Z` tag runs `.github/workflows/release.yml`, which builds,
publishes to PyPI and creates the GitHub Release. Only release when the
maintainer asks. Full procedure: `CLAUDE.md` §13.

Update the tag with nox, push it, watch the workflow (from `main`, after the
release PR is merged):

```bash
git switch main && git pull --ff-only && git fetch --tags
nox -s ver_inc -- --minor   # or --patch / --major: prints the next tag and the commands
git tag -a vX.Y.Z -m "Release vX.Y.Z"
git push origin vX.Y.Z
gh run list --workflow release.yml --limit 1
gh run watch <run-id> --exit-status
```

Checklist:

- [ ] On `dev`: `git fetch --tags` and `nox -s ver_inc -- --minor` (or
      `--patch` for fixes only) to get the next version.
- [ ] `CHANGELOG.md`: `## [Unreleased]` becomes `## [X.Y.Z] - YYYY-MM-DD`, a
      new empty `## [Unreleased]` goes above it, and the link references at
      the bottom are updated.
- [ ] README.md, `docs/`, `skills/`, `lauren/llms.txt` and
      `lauren/llms-full.txt` describe the release; run
      `python scripts/sync_doc_facts.py` and `nox -s docs`.
- [ ] `nox -s docs_contract llms_check lint typecheck docs` passes; commit
      (`meta: prepare release vX.Y.Z`), push `dev`, and wait for the full suite
      to be green in GitHub Actions on `dev`.
- [ ] Open the PR from `dev` into `main` (check
      `git merge-tree --write-tree origin/main origin/dev` is clean first);
      wait for every GitHub Actions check to pass, then merge.
- [ ] On `main`: update the tag with `nox -s ver_inc`, `git tag -a`, and
      `git push origin vX.Y.Z`. Never tag a red build or a commit that is not on
      `main`.
- [ ] Watch `release.yml` (`gh run watch <id> --exit-status`) until it is green,
      then confirm PyPI and `gh release view vX.Y.Z`; publish any security
      advisory together with the release.
- [ ] A version already on PyPI cannot be re-uploaded: if a release is bad, ship
      the next patch.

## A Quick Tour for New Agents

If you've never touched this codebase before, this is the fastest
path to "I understand what I'm doing":

1. Read `lauren/llms-full.txt`. It's the same content the docs site
   surfaces, condensed into one file you can paste into your context
   window.
2. Skim `tests/integration/`. Each file is a real-world usage pattern
   for one feature. The shapes there are the shapes the framework
   actually supports.
3. Check that the latest GitHub Actions run on `dev` is green
   (`gh run list --branch dev`). If it is red, report that before doing
   anything else.
4. Read `CLAUDE.md` rules 3 (strict inheritance) and 8 (the closed
   error catalog). They explain decisions that look strange until you
   know why.

Welcome aboard.

## By-Task Quick Lookup

| I need to… | Read first | Copy-paste guide |
|---|---|---|
| Add a new route / controller | `lauren/_asgi/__init__.py` | `skills/building-lauren-controllers/` |
| Shape a response (status, typed results, output filtering, declared errors) | `lauren/responses.py`, `lauren/_asgi/_contracts.py` | `docs/guides/response-contracts.md` |
| Wire DI / providers / lifecycle | `lauren/_di/__init__.py` | `skills/building-lauren-services/` |
| Optional / lazy / keyed injection, `ModuleRef`, runtime resolution | `lauren/_di/_advanced.py` | `docs/guides/advanced-di.md` |
| Add a guard, middleware, or interceptor | `lauren/decorators.py` | `skills/building-lauren-guards/` |
| Prefix / guard a whole feature area, nest modules, serve the API under `/api` | `lauren/routing.py`, `lauren/_modules/_routing.py`, `lauren/_routing/_compose.py` | `docs/guides/module-routing.md`, `skills/building-lauren-apps/` §Module routing |
| Version an API, deprecate a route or a version | `lauren/versioning.py`, `lauren/_versioning/` | `docs/guides/api-versioning.md`, `skills/api-versioning/` |
| Define a custom route decorator | `compose`, `reject_bare_usage`, `MetadataKey` in `lauren/decorators.py` | `docs/guides/typed-metadata-and-state.md` |
| Pass typed guard state to a handler | `StateKey`, `@provides_state`, `Annotated[T, Key]` | `docs/guides/typed-metadata-and-state.md` |
| Add exception handlers | `lauren/decorators.py` | `skills/building-lauren-guards/` §Exception handlers |
| Add WebSocket / SSE / streaming | `lauren/websockets.py`, `lauren/sse.py` | `skills/building-lauren-streaming/` |
| Serve static files | `lauren/_staticfiles.py` | `skills/building-lauren-apps/` §Static files |
| Write unit or integration tests | `tests/integration/test_di.py` | `skills/testing-lauren-apps/` |
| Call a Lauren API from Python (typed), generate a client | `lauren/client.py`, `lauren/reflect/_plan.py` | `skills/generating-lauren-clients/` |
| Mock / replace a provider in tests | `lauren/testing/_module.py` | `Test.create_testing_module(...)` in `skills/testing-lauren-apps/` |
| Add a background task | `lauren/background.py` | `skills/building-lauren-background-tasks/` |
| Decouple modules with domain events | `lauren/events.py` | `skills/building-lauren-events/` |
| Run a hosted service or a scheduled job | `lauren/scheduling.py` | `skills/building-lauren-scheduling/` |
| Read the request id / route / trace anywhere, carry tenant ids, label metrics | `lauren/_context.py`, `lauren/observability.py` | `docs/guides/observability.md` |
| Expose Prometheus metrics, add your own | `lauren/metrics.py` | `skills/prometheus-metrics/` |
| Add liveness / readiness probes, drain before shutdown | `lauren/health.py`, `LaurenApp.lifecycle_state` | `skills/health-check-probes/` |
| Run code outside HTTP / add an admin command | `lauren/context.py`, `lauren/commands.py` | `skills/building-lauren-commands/` |
| Add session state | `lauren/sessions.py` | `skills/building-lauren-sessions/` |
| Cache data or responses, idempotency keys, shared stores | `lauren/cache.py`, `lauren/stores.py` | `skills/building-lauren-caching/` |
| Broadcast to WebSocket / SSE clients, presence, topic authorization | `lauren/channels.py` | `skills/building-lauren-channels/` |
| Paginate a list endpoint (offset, page number, cursor) | `lauren/pagination.py` | `skills/rest-crud-endpoints/` §Pagination |
| Build URLs to routes, run behind a proxy, sign links | `lauren/urls.py` | `docs/guides/urls-and-proxies.md` |
| Check signed webhooks, sign your own | `lauren/webhooks.py` | `docs/guides/signed-webhooks.md` |
| Read typed configuration / secrets | `lauren/config.py` | `skills/building-lauren-config/` |
| Add field constraints / validate payloads | `lauren/validation.py`, `lauren/_schema/` | `skills/building-lauren-controllers/` §Validation |
| List routes, audit guards, validate an app without starting it | `lauren/reflect/_manifest.py`, `lauren/_diagnostics.py` | `skills/inspecting-lauren-apps/` |
| Debug a startup error | `lauren/exceptions.py` | **Common Errors** section below |
| Port from FastAPI | `llms-full.txt` §Guards | `skills/migrating-from-fastapi/` |
| Add CORS / rate limits / security headers / access log | `lauren/middlewares/` | `docs/guides/middlewares.md`, `skills/security-headers-cors/`, `skills/api-rate-limiting/` |
| Add structured application logs | `lauren/logging/` | `docs/guides/logging-pipeline.md`, `skills/structured-json-logging/` |
| Add auth guards | `AGENTS.md` §Extension Packages | `skills/jwt-tokens/`, `skills/api-key-auth/` |
| Build a plugin or a `for_root` module for an extension package | `lauren/plugins.py`, `lauren/_modules/configurable.py` | `docs/guides/plugins.md`, `docs/guides/configurable-modules.md`, `skills/building-extension-packages/` |
| Copy a production-ready pattern | `tests/integration/` | `skills/common-patterns/` |

## Skills Quick Index

| Task | Skill directory |
|---|---|
| Project layout, `LaurenFactory`, root module | `skills/building-lauren-apps/` |
| Route handlers, extractors, pipes, serialization | `skills/building-lauren-controllers/` |
| DI scopes, custom providers, lifecycle hooks | `skills/building-lauren-services/` |
| Guards, interceptors, middleware | `skills/building-lauren-guards/` |
| SSE, WebSocket gateways, `StreamingResponse` | `skills/building-lauren-streaming/` |
| Real-time channels: topics, presence, `TopicPolicy`, multi-worker | `skills/building-lauren-channels/` |
| `BackgroundTasks`, `TaskHandle` | `skills/building-lauren-background-tasks/` |
| Domain events: `@on_event`, `EventBus`, `EventPublisher` | `skills/building-lauren-events/` |
| Hosted services, `@interval` / `@cron` / `@run_once`, `ScheduleModule` | `skills/building-lauren-scheduling/` |
| `create_context`, `@command`, `python -m lauren exec`, `ctx.run_command` | `skills/building-lauren-commands/` |
| Sessions: signed cookies, `Session` injection, pluggable store | `skills/building-lauren-sessions/` |
| Stores & caching: `Store`, `Cache.get_or_set`, `@cache_response`, `@idempotent` | `skills/building-lauren-caching/` |
| Redis behind the cache / sessions (a `Store` over `redis.asyncio`) | `skills/redis-caching/` |
| Typed configuration: `ConfigModule`, sources, profiles, `Secret[T]` | `skills/building-lauren-config/` |
| `TestClient`, async tests, mock providers | `skills/testing-lauren-apps/` |
| Typed clients: `ApiClient`, `build_contract`, `generate_python_client`, drift checks | `skills/generating-lauren-clients/` |
| FastAPI → lauren side-by-side equivalents | `skills/migrating-from-fastapi/` |
| CORS and security headers | `skills/security-headers-cors/` |
| JWT / API-key guards | `skills/jwt-tokens/`, `skills/api-key-auth/` |
| Structured logging | `skills/structured-json-logging/` |
| Copy-paste: CRUD, health check, background job, SSE | `skills/common-patterns/` |
| Liveness / readiness / startup probes, `@health_check`, draining | `skills/health-check-probes/` |
| Request context, request ids, `RequestFinished`, route labels, `Server-Timing` | `skills/using-request-context/` |
| Build an extension package | `skills/building-extension-packages/` |

Full index: [`skills/README.md`](skills/README.md)

## Docs Map

| Concept | Most relevant file |
|---|---|
| First app, guided & step-by-step | `docs/tutorial/` (companion app: `docs/tutorial/hero_hq/`) |
| Dependency injection deep-dive | `docs/guides/dependency-injection.md` |
| `T \| None`, `ModuleRef`, `Lazy`, `Factory`, keyed providers, single-flight | `docs/guides/advanced-di.md` |
| Custom extractor plugin API | `docs/guides/custom-extractors.md` |
| Guard vs middleware vs interceptor | `docs/concepts/extractors-vs-dependencies-vs-guards-vs-middlewares.md` |
| Strict inheritance rules (why subclasses must re-decorate) | `docs/core-concepts/inheritance.md` |
| WebSocket patterns | `docs/guides/websockets.md` |
| Guards on WebSocket gateways | `docs/guides/custom-guards.md` §WebSocket gateways |
| Reflect module — full introspection API | `docs/reference/reflect.md` |
| Copying decorator metadata between objects | `@propagate_metadata` in `lauren.decorators`; `docs/guides/propagate-metadata.md` |
| Module prefixes, layered module policies, `RouterModule`, `global_prefix` | `docs/guides/module-routing.md` |
| API versions, `@deprecated`, sunset headers, per-version OpenAPI | `docs/guides/api-versioning.md` |
| Enumerating all HTTP routes / WS gateways at runtime | `get_all_routes`, `get_all_ws_gateways` in `lauren.reflect` |
| SSE / streaming | `docs/guides/sse.md` |
| Channels, presence, pub/sub backends | `docs/guides/channels.md` |
| Session management | `docs/guides/sessions.md` |
| Stores, caching, response caching, idempotency keys | `docs/guides/caching.md` |
| Pagination, envelopes, `Link` headers, signed cursors | `docs/guides/pagination.md` |
| Named routes, `url_for`, trusted proxies, signed URLs | `docs/guides/urls-and-proxies.md` |
| Signed webhooks, incoming and outgoing | `docs/guides/signed-webhooks.md` |
| Domain events between modules | `docs/guides/events.md` |
| Request context, request ids, `RequestFinished`, trace propagation, `Server-Timing` | `docs/guides/observability.md` |
| Health probes, lifecycle state, draining | `docs/guides/health-checks.md` |
| Typed configuration | `docs/guides/configuration.md` |
| Plugins, `AppOptions`, mounted sub-app lifecycle | `docs/guides/plugins.md` |
| `ConfigurableModule`, global modules | `docs/guides/configurable-modules.md` |
| Built-in middlewares, their order, proxies | `docs/guides/middlewares.md` |
| `LoggingModule`, processors, backends, redaction | `docs/guides/logging-pipeline.md` |
| Hosted services & scheduled jobs | `docs/guides/scheduling.md` |
| Validation (stdlib models, constraints, `issues`, `ValidationPolicy`) | `docs/guides/validation.md` |
| Standalone contexts, commands, `python -m lauren` | `docs/guides/commands-and-scripts.md` |
| Custom response subclasses and response factories | `docs/guides/custom-responses.md` / `docs/guides/file-responses.md` |
| Status codes, typed results, response filtering, `@raises`, `json_fallback` | `docs/guides/response-contracts.md` |
| Testing playbook | `skills/testing-lauren-apps/SKILL.md` |
| Typed clients (in-process, HTTP, contract, generated package) | `docs/guides/typed-clients.md` |
| Release / versioning process | `docs/development/release.md` / `docs/development/versioning.md` |

## Common Startup Errors

| Error class | Most common cause | Fix |
|---|---|---|
| `MetadataInheritanceError` | Subclass of `@controller` / `@injectable` / `@module` not re-decorated | Re-apply the decorator on the subclass |
| `ModuleExportViolation` | Provider injected across module boundary but not listed in `exports=[]` | Add the type to `exports=` in the owning module |
| `CircularDependencyError` | A → B → A in the DI graph | Defer one edge with `Lazy[T]`, break with `use_factory`, or restructure modules |
| `DIScopeViolationError` (`reason="factory_requires_transient"`) | `Factory[T]` of a singleton / request-scoped `T` | Inject `T` directly, or declare `T` `Scope.TRANSIENT` |
| `DuplicateBindingError` (`reason="duplicate_key"`) / `MissingProviderError` (`reason="no_keyed_providers"`) | Two providers share one `key=` for a token / `dict[str, T]` with no keyed provider | One provider per `(token, key)`; register at least one keyed provider |
| `DecoratorUsageError` | `@middleware` / `@injectable` used bare without `()` | Change to `@middleware()` / `@injectable()` |
| `DuplicateRouteError` | Two handlers registered on the same method + path | Rename one route |
| `UnresolvableProviderError` | Type not registered anywhere, or owning module not imported | Import the owning module in the consumer module |
| `LifecycleConfigError` | A scheduled job without `ScheduleModule.for_root()`, a hosted service / job on a non-singleton provider, or a hook on a non-method | Import `ScheduleModule.for_root()`; make the provider a singleton; decorate methods only |
| `OpenAPISchemaError` | Invalid `OpenAPIConfig`, `openapi=` mixed with `docs_url=` / `openapi_url=`, or `strict=True` met an undescribable type | Fix the config; for a document issue read `detail.issues` (each has route, method, location, reason) |
| `SessionConfigError` | Sessions misconfigured, or `Session` injected with sessions disabled | Pass `sessions=SessionConfig(...)` / fix the unsafe cookie config |
| `DIScopeViolationError` (`reason="no_active_scope"`) | With `strict_request_scope=True`, a `Scope.REQUEST` provider resolved outside a request, WebSocket connection or `app.scope()`; also `ctx.resolve()` of a request-scoped token | Resolve it inside `async with app.scope() as scope:` / `ctx.scope()` |
| `DuplicateBindingError` (`reason="duplicate_command_name"`) / `UnresolvableParameterError` (`reason="unsupported_command_parameter"`) | Two `@command`s share a name or alias / a command parameter is neither a CLI type nor a provider visible from its module | Rename; use a CLI type, or export/import the provider |
| `ConfigValidationError` | A settings key is missing or invalid, or the profile is unknown (every problem listed in `detail["errors"]`) | Set the listed keys in the environment / `.env` / config files; tests pass `environ=` to `ConfigModule.for_root` |
| `GuardConfigError` (`reason="invalid_deny_error"`) | A guard's `deny_error` is not an `HTTPError` subclass or a zero-argument factory (e.g. an exception *instance*, `ValueError`) | `deny_error = UnauthorizedError`, or `deny_error = staticmethod(lambda: UnauthorizedError("…", challenge="…"))` |
| `StartupError` (`reason="debug_in_production"`) | `debug=` enabled while the configuration profile is production | Enable debug pages only in development |
| `StartupError` (`reason="invalid_debug_config"` / `"invalid_problem_type_base"`) | `debug=` is not a bool / valid `DebugConfig`, or `problem_type_base` is not a non-empty string | Fix the value passed to `LaurenFactory.create` |
| `UnresolvableParameterError` (`reason="bad_constraint"` / `"bad_pattern"` / `"unsupported_type"`) | A validation marker that cannot apply (`Ge` on a `str`, `MinLen > MaxLen`), an invalid `Pattern` regex, or (under `stdlib_models="enforce"`) a model field type the engine does not know | Fix the annotation named by `detail["class"]` / `["handler"]` / `["param"]` / `["field"]` |
| `StartupError` (`reason="controller_declared_twice"`) | One controller listed in two modules' `controllers=[...]` (its prefix, policies and DI visibility come from one module) — `detail["modules"]` names both | List the controller in exactly one module |
| `StartupError` (`reason="module_routed_twice"`) | A module holds two positions in `RouterModule` trees (or `include_module` was given two prefixes) — `detail["paths"]` lists both | Route each module once; `imports=` does not route |
| `StartupError` (`reason="unknown_prefix_exclusion"` / `"invalid_global_prefix"`) | A `global_prefix_exclude` entry names no module, controller or route path of the app, or `global_prefix` is not `""` / a path starting with `/` | List module / controller classes or exact pre-prefix path templates; write `"/api"` |
| `StartupError` (`reason="versioning_disabled"`) | `@version("2")` in an app without `versioning=` | Pass `versioning=Versioning.uri()` (or another strategy), or use `VERSION_NEUTRAL` |
| `StartupError` (`reason="unsupported_version_declared"` / `"invalid_versioning"`) | A declared version is not in `supported=`, or a bad `versioning=` value | Add the version to `supported=`; build the option with a `Versioning` constructor |
| `StartupError` (`reason="unknown_successor"` / `"invalid_deprecation"`) | `@deprecated(successor=...)` matches no usable route (or needs a parameter the old route lacks), or its dates / link are inconsistent | Name an existing route; use a timezone-aware `datetime` or a `date`, with `sunset` after `on` |
| `StartupError` (`reason="gateway_version_unsupported"` / `"gateway_deprecation_unsupported"`) | `@version` on a gateway without path versions, or `@deprecated` on a gateway | Version gateways with `Versioning.uri()`; announce a retirement in a message |
| `RouterConflictError` (`reason="duplicate_route_name"`) | Two routes share an explicit `name=` | Rename one (names are namespaced by `@controller(name=)` / `@module(name=)`) |
| `StartupError` (`reason="url_signing_disabled"` / `"invalid_proxy_config"`) | `ValidSignature` without `url_signing=`, or a bad `ProxyConfig(trusted=...)` entry | Pass `url_signing=UrlSigningConfig(secret=...)`; list addresses / CIDRs / `"unix"` |
| `GuardConfigError` (`reason="invalid_webhook_config"`) | An `HmacScheme` that does not fit together, or no usable webhook secret | `detail["field"]` names the option; Standard Webhooks secrets are base64, pass `bytes` for a raw key |
| `StartupError` (`reason="cache_module_missing"`) | A route uses `@cache_response` / `@idempotent` but no `Cache` is provided | Import `CacheModule.for_root()` into the app |
| `StartupError` (`reason="duplicate_store_name"` / `"invalid_store"`) | Two default stores / one store name registered twice, or a store factory that returned a non-`Store` | Configure each store once in `StoresModule.for_root(...)` |
| `StartupError` (`reason="channels_config"` / `"channels_backend_invalid"` / `"presence_backend_mismatch"` / `"invalid_topic_pattern"`) | A bad `ChannelsModule.for_root(...)` option, a backend missing methods (or without history for `history=`), a shared presence store with a per-process backend, an ambiguous policy pattern | Fix the option the message names; import one `for_root()` class per app |
| `StartupError` (`reason="pagination_secret_missing"`) | A route takes `CursorPagination` but no cursor secret is configured | `LaurenFactory.create(..., pagination=PaginationConfig(cursor_secret=...))` with a dedicated key (never the session secret) |
| `StartupError` (`reason="invalid_pagination_config"`) | A `PaginationConfig` value is invalid (`default_limit > max_limit` at one level, duplicate parameter names, `envelope` set per parameter, …) — `detail["field"]` names it | Fix the field; `envelope` / `meta_keys` belong on the app-level config |
| `StartupError` (`reason="codec_not_registered"`) | A route's `consumes=` (on a `Json[T]` body) or `produces=`, or `ContentConfig.default_produces`, names a media type no codec serves — `detail["media_type"]` / `["route"]` | Add the codec to `ContentConfig(codecs=[...])`, or read the body as `Bytes` |
| `StartupError` (`reason="codec_conflict"` / `"invalid_content_config"`) | Two codecs claim one media type, or a `ContentConfig` field is invalid | Register each media type once; fix the field named in `detail` |
| `DecoratorUsageError` (`reason="invalid_max_body_size"` / `"invalid_consumes"` / `"invalid_produces"`) | `max_body_size=` not a positive int (`"10MB"`, `0`), a media type with parameters, or a wildcard in `produces=` | `max_body_size=10 * 1024 * 1024`; bare `type/subtype` entries |
| `StartupError` (`reason="ws_reserved_event"`) | `@on_message("$x")` / `@emits(..., event="$x")` — the `$` prefix is reserved for control frames (`$cancel`, `$heartbeat`) | Rename the event |
| `StartupError` (`reason="ws_duplicate_emit"`) | Two `@emits` share an event name, or one type is declared under two events on a gateway | Declare each event and each type once |
| `StartupError` (`reason="ws_protocol_invalid"`) | `@ws_controller(protocol=...)` is not a `WsProtocol` (a class instead of an instance, a missing `decode` / `encode_*` / `heartbeat` / `on_open`, a bad `name` / `subprotocols`) — `detail["problem"]` says which | Pass a `JsonEnvelopeProtocol()` / `RawTextProtocol()` / `SocketIOProtocol()` or a complete protocol instance |
| `RouterConflictError` (`detail["namespace"]`) | Two `@socketio_controller` classes serve the same path and `namespace=` | Give each its own namespace or path |
| `StartupError` (`reason="ws_shared_path_options"`) | Socket.IO controllers on one path declare different ping / payload / attachment options, `limits=` or `heartbeat=` — they share the connection | Declare the same value on each |
| `DecoratorUsageError` (`detail["option"]` / `["field"]`) | `@on_message(reply=...)` not `"auto"` / `"always"` / `"never"`; an invalid `WsLimits` / `WsConcurrency` / `WsShutdown` / `StreamShutdown` value; a bad `@ws_controller` option (`limits=`, `heartbeat=`, `on_message_denied=`, `concurrency=`) | Fix the value named in `detail` |
| `OpenAPISchemaError` (`reason="conflicting_config"` / `"invalid_config"`) | `asyncapi=` mixed with `asyncapi_url=` / `asyncapi_docs_url=`, an invalid `AsyncAPIConfig`, or `AsyncAPIConfig(strict=True)` met a gateway it cannot describe (`detail["issues"]`) | Pass one form; fix the config or the undescribable type |
| `StartupError` (`reason="duplicate_plugin"` / `"plugin_dependency"` / `"option_conflict"` / `"invalid_plugin"` / `"plugin_error"`) | Two different plugins share a `name`; `requires=` names an absent or later plugin; two plugins (or a plugin and `json_encoder=` / `error_format=` / `mounts=`) set one exclusive option; a class or non-plugin in `plugins=[...]`; an exception inside `on_app_init` / `on_app_built` (`detail["plugin"]`, `["phase"]`) | List each plugin once with a distinct name and its requirements first; set the option in one place; pass instances; fix the plugin |
| `StartupError` (`reason="unconfigured_module"` / `"invalid_module_options"`) | A `ConfigurableModule` template was imported instead of `Template.for_root(...)`; `for_root_async` produced options the native engine rejects | Import `Template.for_root(...)`; fix the options (`detail["module"]`) |
| `ModuleExportViolation` with `detail["call_sites"]` | One `ConfigurableModule` template configured twice with different options in one graph | Configure once with `is_global=True`, share one configured module, or use `feature_module(...)` |
| `StartupError` (`reason="mount_startup_failed"`) | A mounted sub-application failed to start (`detail["mount"]` is its prefix; the cause is chained) | Fix the sub-application's startup |
| `DecoratorUsageError` (`reason="duplicate_option"`) | An application option passed both flat and inside `options=AppOptions(...)` | Pass each option once |
| `StartupError` (generic) | Missing required parameter in constructor injection | Add the type as a `@module` provider or import its module |

## Interceptor `CallHandler.handle()` contract (v1.4.2+)

`call_handler.handle()` inside an interceptor **always returns a `Response`** — the raw handler return value (dict, Pydantic model, tuple, etc.) is coerced before interceptors see it.

```python
# Correct — no isinstance guard needed:
@interceptor()
class TimingInterceptor:
    async def intercept(self, ctx, ch: CallHandler) -> Response:
        t0 = time.monotonic()
        result = await ch.handle()          # Response, always
        return result.with_header("x-ms", f"{(time.monotonic()-t0)*1000:.0f}")

# Wrong — result is never a dict:
@interceptor()
class Bad:
    async def intercept(self, ctx, ch):
        result = await ch.handle()
        if isinstance(result, dict):        # ← never True
            result["key"] = "value"
        return result
```

To modify JSON body content, parse and rebuild:

```python
import json
result = await ch.handle()
data = json.loads(result.body)
data["key"] = "value"
return result.with_body(json.dumps(data).encode())
```

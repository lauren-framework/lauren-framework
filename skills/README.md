# Lauren Skills Index

> Use `codemap find "SymbolName"` to locate any symbol before reading — it gives
> the exact file + line range and is faster than grep across the whole repo.

Each skill directory contains a `SKILL.md` entry point and optional topic-specific
reference files (e.g. `extractors.md`, `custom-providers.md`).

| Skill | Purpose |
|---|---|
| [building-lauren-apps](building-lauren-apps/) | Project layout, `LaurenFactory.create()`, root module, `StaticFilesModule`, mount system, app bootstrap |
| [building-lauren-controllers](building-lauren-controllers/) | Route handlers, HTTP method decorators, typed extractors, pipes, serialization, `@use_encoder` |
| [building-lauren-services](building-lauren-services/) | DI scopes (`SINGLETON`/`REQUEST`/`TRANSIENT`), custom providers (`Token`, `use_value`, `use_class`, `use_factory`, `use_existing`), lifecycle hooks, optional injection (`T | None`), `ModuleRef`, `Lazy[T]` / `Factory[T]`, keyed registries |
| [building-lauren-guards](building-lauren-guards/) | Guards (`can_activate`), interceptors (`CallHandler`), middleware (`dispatch`/`call_next`), `@exception_handler`, typed `MetadataKey` / `StateKey` policy, `compose`, `@provides_state`, `@use_guards` / `@use_interceptors` / `@use_middlewares` |
| [rbac-engine](rbac-engine/) / [abac-evaluation](abac-evaluation/) | Guard policies using typed metadata (`MetadataKey` / `MetadataSetKey`), typed `StateKey` and reusable `compose` bundles |
| [building-lauren-streaming](building-lauren-streaming/) | SSE (`EventStream`, `ServerSentEvent`), WebSocket gateways (`@ws_controller`), `StreamingResponse[T]`, Socket.IO adapter |
| [building-lauren-channels](building-lauren-channels/) | Real-time channels: `ChannelsModule`, `Channels` topics for WebSocket and SSE clients, `send_to_user`, presence, `TopicPolicy`, history, `PubSub` backends |
| [building-lauren-background-tasks](building-lauren-background-tasks/) | `BackgroundTasks`, `TaskHandle`, fire-and-forget patterns |
| [building-lauren-events](building-lauren-events/) | Typed domain events between modules: `@on_event` handlers, `EventBus` / `EventPublisher`, delivery modes, priorities, error policies, after-commit emission, `recording()` / `drain()` |
| [building-lauren-scheduling](building-lauren-scheduling/) | `@hosted_service` loops, `@interval` / `@cron` / `@run_once` jobs, `ScheduleModule`, `SchedulerRegistry`, `SchedulerLock`, `ManualClock` |
| [inspecting-lauren-apps](inspecting-lauren-apps/) | Lifecycle-free `describe_app` / `AppManifest`, `python -m lauren check` / `routes` / `openapi`, deterministic graph snapshots and startup-error hints |
| [building-lauren-commands](building-lauren-commands/) | The app without HTTP: `LaurenFactory.create_context`, `ctx.scope()`, `@command` + `Opt` + `CommandContext`, `python -m lauren exec` / `commands` / `console`, `ctx.run_command` in tests, workers, `strict_request_scope` |
| [building-lauren-sessions](building-lauren-sessions/) | `sessions=SessionConfig(...)`, `session: Session` injection, `SessionStore` backends, signed cookies, `regenerate_id()`/`invalidate()` |
| [building-lauren-caching](building-lauren-caching/) | Stores & caching: the `Store` protocol, bounded `MemoryStore`, `StoresModule`, `Lock`, sessions on a store, `CacheModule` / `Cache.get_or_set` (single-flight, tags, stale-while-revalidate), `@cache_response`, `@idempotent` |
| [redis-caching](redis-caching/) | A `Store` over `redis.asyncio` so the cache, response caching, idempotency keys and sessions share Redis across workers |
| [building-lauren-config](building-lauren-config/) | Typed settings validated in `LaurenFactory.create`: `ConfigModule.for_root`/`for_feature`, `.env`/TOML/environment sources, profiles, `Secret[T]`, `load_settings`, `ConfigValidationError` |
| [health-check-probes](health-check-probes/) | Liveness / readiness / startup probes: `HealthModule.for_root()`, `@health_check`, details policy, `app.lifecycle_state`, `begin_draining()`, Kubernetes manifests |
| [using-request-context](using-request-context/) | `current_context()` / `ctx: RequestContext` (request id, route template, trace, baggage), `ObservabilityConfig`, `RequestFinished` and WebSocket events, `499` / `504` outcomes, phase timings, `Server-Timing`, `context_scope` for jobs |
| [testing-lauren-apps](testing-lauren-apps/) | Lifespan-managed `TestClient` / `AsyncTestClient`, cookies & sessions, uploads, streams, `Test.create_testing_module` overrides, pytest plugin, startup-failure assertions |
| [generating-lauren-clients](generating-lauren-clients/) | Typed clients: `ApiClient.in_process` / `.http` / `.from_contract` / `SyncApiClient`, calling handlers by reference, error classes rebuilt from envelopes, `build_contract`, `generate_python_client` with a drift check, `get_route_plan` |
| [migrating-from-fastapi](migrating-from-fastapi/) | Side-by-side FastAPI → lauren equivalents (routing, DI, middleware, errors) |
| [using-companion-packages](using-companion-packages/) | CORS, auth guards (`jwt_bearer`, `api_key`), structured logging with `lauren-logging` |
| [building-companion-packages](building-companion-packages/) | Package structure, DI/module integration, `LaurenPlugin` / `ConfigurableModule`, CI/CD, `llms*.txt`, and publishing for Lauren ecosystem packages |
| [common-patterns](common-patterns/) | Copy-paste complete patterns: auth CRUD, health check, background job, typed SSE stream, module composition from examples |

## Quick nav by error

| Startup error | Go to |
|---|---|
| `MetadataInheritanceError` | [building-lauren-services](building-lauren-services/) §Strict inheritance |
| `ModuleExportViolation` | [building-lauren-apps](building-lauren-apps/) §Module wiring |
| `CircularDependencyError` | [building-lauren-services](building-lauren-services/) §Advanced injection (`Lazy[T]`) |
| `UnresolvableProviderError` | [building-lauren-apps](building-lauren-apps/) §Module imports |
| `DecoratorUsageError` | [building-lauren-guards](building-lauren-guards/) §Guards |
| `SessionConfigError` | [building-lauren-sessions](building-lauren-sessions/) §Configuration |
| `ConfigValidationError` | [building-lauren-config](building-lauren-config/) §Testing |
| `LifecycleConfigError` (scheduling) | [building-lauren-scheduling](building-lauren-scheduling/) §Startup errors |
| `DIScopeViolationError` (`no_active_scope`) | [building-lauren-commands](building-lauren-commands/) §Testing |
| `DuplicateBindingError` (`duplicate_command_name`) | [building-lauren-commands](building-lauren-commands/) §Startup errors |
| `StartupError` (`reason="cache_module_missing"`) | [building-lauren-caching](building-lauren-caching/) §Rules that bite |

## See also

- [`AGENTS.md`](../AGENTS.md) — by-task lookup, common errors, definition of done
- [`CLAUDE.md`](../CLAUDE.md) — golden rules, conventions, pattern selection guide
- [`lauren/llms-full.txt`](../lauren/llms-full.txt) — complete API reference

## Updating Docs After Code Changes

When a framework change lands, derive the documentation refresh from the git
diff since the latest release tag instead of guessing from memory:

```bash
git --no-pager log -p $(git describe --tags --abbrev=0)..HEAD
```

Use that range to update:

- `CHANGELOG.md` under `[Unreleased]`
- the relevant pages under `docs/`
- `llms.txt`, `llms-full.txt`, `AGENTS.md`, and `CLAUDE.md` when public or agent-facing behaviour changed

Validate with:

```bash
uv run nox -s docs
uv run nox -s llms_check
```

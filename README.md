<p align="center">
  <img src="https://raw.githubusercontent.com/lauren-framework/lauren-assets/refs/heads/main/framework/lauren-logo-only.png" width=40%></img>
</p>
<div align="center">
  <h1><i>lauren</i></h1>
</div>
<p align="center">
    <em>lauren framework: a metadata-first Python web framework. NestJS-style modules, Axum-style extractors, FastAPI-class ergonomics &mdash; resolved into an immutable execution graph at startup.</em>
</p>
<p align="center">
<a href="https://github.com/lauren-framework/lauren-framework/actions/workflows/tests.yml?query=branch%3Amain+event%3Apush">
    <img src="https://github.com/lauren-framework/lauren-framework/actions/workflows/tests.yml/badge.svg?branch=main&event=push" alt="Test">
</a>
<a href="https://github.com/lauren-framework/lauren-framework/actions/workflows/lint.yml?query=branch%3Amain+event%3Apush">
    <img src="https://github.com/lauren-framework/lauren-framework/actions/workflows/lint.yml/badge.svg?branch=main&event=push" alt="Lint">
</a>
<a href="https://github.com/lauren-framework/lauren-framework/actions/workflows/codeql.yml?query=branch%3Amain">
    <img src="https://github.com/lauren-framework/lauren-framework/actions/workflows/codeql.yml/badge.svg?branch=main" alt="CodeQL">
</a>
<a href="https://codecov.io/gh/lauren-framework/lauren-framework">
    <img src="https://img.shields.io/codecov/c/github/lauren-framework/lauren-framework?color=%2334D058&label=coverage" alt="Coverage">
</a>
<a href="https://pypi.org/project/lauren">
    <img src="https://img.shields.io/pypi/v/lauren?color=%2334D058&label=pypi%20package" alt="Package version">
</a>
<a href="https://pypi.org/project/lauren">
    <img src="https://img.shields.io/pypi/pyversions/lauren.svg?color=%2334D058" alt="Supported Python versions">
</a>
<a href="https://pypi.org/project/lauren">
    <img src="https://img.shields.io/pypi/dm/lauren.svg?color=%2334D058&label=downloads" alt="Downloads">
</a>
<a href="https://github.com/lauren-framework/lauren-framework/blob/main/LICENSE">
    <img src="https://img.shields.io/github/license/lauren-framework/lauren-framework.svg?color=%2334D058" alt="License">
</a>
<a href="https://github.com/astral-sh/ruff">
    <img src="https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json" alt="Ruff">
</a>
<a href="https://mypy.readthedocs.io/en/stable/">
    <img src="https://img.shields.io/badge/types-mypy-blue.svg" alt="Checked with mypy">
</a>
<a href="https://github.com/j178/prek">
    <img src="https://img.shields.io/badge/pre--commit-prek-FAB040.svg?logo=pre-commit&logoColor=white" alt="prek">
</a>
<a href="https://github.com/lauren-framework/lauren-framework/discussions">
    <img src="https://img.shields.io/github/discussions/lauren-framework/lauren-framework?color=%2334D058&label=discussions" alt="Discussions">
</a>
<a href="https://github.com/lauren-framework/lauren-framework/stargazers">
    <img src="https://img.shields.io/github/stars/lauren-framework/lauren-framework.svg?style=social&label=Star" alt="GitHub Stars">
</a>
</p>

<p align="center">
<a href="#security-warning">
    <img src="https://img.shields.io/badge/%F0%9F%9B%91%20SECURITY%20WARNING-DO%20NOT%20INSTALL%20lauren--logging%20or%20lauren--middlewares-red?style=for-the-badge&labelColor=8B0000" alt="SECURITY WARNING: do not install lauren-logging or lauren-middlewares from PyPI">
</a>
</p>

<a id="security-warning"></a>

> [!CAUTION]
> **🛑 Do NOT install `lauren-logging` or `lauren-middlewares` from PyPI. They are not ours.**
>
> Accounts unrelated to this project uploaded both packages on 2026-12-04 under names our documentation used. We
> believe this is an attempted supply-chain attack, and any future version could contain malicious code.
>
> - **Already installed one?** Run `pip uninstall lauren-logging lauren-middlewares`, remove both from your
>   requirements and lock files, and rotate any secrets that environment could read.
> - **Our packages on PyPI** are [`lauren`](https://pypi.org/project/lauren/),
>   [`lauren-ai`](https://pypi.org/project/lauren-ai/),
>   [`lauren-cli`](https://pypi.org/project/lauren-cli/),
>   [`lauren-di`](https://pypi.org/project/lauren-di/),
>   [`lauren-guards`](https://pypi.org/project/lauren-guards/),
>   [`lauren-jobs`](https://pypi.org/project/lauren-jobs/) and
>   [`lauren-mcp`](https://pypi.org/project/lauren-mcp/).
> - **To check any other `lauren-*` package**, open its PyPI page, then *Download files* and the details of a
>   file. Ours have a *Provenance* section naming a `lauren-framework/…` repository. A description, author or
>   project link proves nothing: anybody can write those.

---

**Documentation**: <a href="https://lauren.uvwx.ai" target="_blank">https://lauren.uvwx.ai</a>

**Docs MCP server** (for AI coding agents): `https://lauren.uvwx.ai/api/mcp` &mdash; <a href="https://lauren.uvwx.ai/mcp" target="_blank">setup guide</a>

**Source Code**: <a href="https://github.com/lauren-framework/lauren-framework" target="_blank">https://github.com/lauren-framework/lauren-framework</a>

---

## For AI Agents & Coding Assistants

### Install all skills in one command

```bash
# Claude Code, Cursor, Copilot, Continue, Codex CLI — auto-detected
npx skills add lauren-framework/lauren-framework
```

This copies all 60+ SKILL.md context packs into your agent's global skills
directory (`~/.claude/skills/`, `~/.cursor/skills/`, etc.).  The next time your
agent opens a Lauren project it has pre-loaded expertise on auth, database,
API patterns, observability, security, and more.

| Resource | What it contains |
|---|---|
| [`lauren/llms.txt`](https://raw.githubusercontent.com/lauren-framework/lauren-framework/refs/heads/main/lauren/llms.txt) | Framework overview — start here |
| [`lauren/llms-full.txt`](https://raw.githubusercontent.com/lauren-framework/lauren-framework/refs/heads/main/lauren/llms-full.txt) | Complete reference — all APIs, patterns, common errors |
| [`AGENTS.md`](https://github.com/lauren-framework/lauren-framework/blob/main/AGENTS.md) | Agent rules, by-task lookup, file ownership, common errors, definition of done |
| [`CLAUDE.md`](https://github.com/lauren-framework/lauren-framework/blob/main/CLAUDE.md) | Conventions, commands, golden rules, pattern selection guide |
| [`skills/`](https://github.com/lauren-framework/lauren-framework/tree/main/skills/) | 60+ copy-paste skill guides covering every common task |

### Connect your agent to the live docs (MCP)

The docs site hosts a read-only MCP server so agents can search the current
documentation instead of guessing from training data:

```bash
claude mcp add --transport http lauren-docs https://lauren.uvwx.ai/api/mcp
```

Configurations for Cursor, VS Code, Windsurf, Gemini CLI and stdio-only clients:
[lauren.uvwx.ai/mcp](https://lauren.uvwx.ai/mcp).

Full install guide and skills index: [docs/guides/agent-skills.md](https://github.com/lauren-framework/lauren-framework/blob/main/docs/guides/agent-skills.md)

---

lauren is a modern, high-performance Python web framework for building APIs
that need to **fail at startup, not in production**. It is built on these
core ideas:

* **Metadata-first.** Routes, dependency-injection bindings, module
  boundaries, lifecycle hooks, middleware, and guards are declared with
  decorators that *attach metadata*. They never rewrite your functions.
* **Startup-validated, runtime-pure.** Every misuse — circular DI, missing
  module export, malformed extractor, conflicting routes — is rejected
  inside `LaurenFactory.create(...)`, not on the first request.
* **No reflection on the request path.** The whole graph is compiled into
  immutable structures at startup; serving a request is pure traversal.
* **HTTP-correct routing.** GET routes serve HEAD automatically (headers only);
  typed path converters, host routing, trailing-slash policies and optional
  OPTIONS are configured once with `RoutingConfig`.
* **Modules own their URLs and policies.** `@module(prefix=..., guards=[...])`,
  `RouterModule` / `Route` for nested areas and `global_prefix=` put a whole
  feature area under one prefix and one guard stack, validated at startup.
* **API versions as routes, not `if` statements.** `@version("2")` gives each
  version its own typed handler (path, header, query or media-type strategy);
  `@deprecated(sunset=...)` announces its retirement with standard headers.
* **AI-ready by default.** Public surface is mirrored in
  [`llms.txt` / `llms-full.txt`](https://lauren.uvwx.ai/llms.txt) and exported
  in `__all__` — a CI hook keeps the two in lock-step.

## Features

* **Fast** — Zero per-request reflection:
  routes, DI graph, extractors, and middleware are fully compiled at startup.
* **Implicit extractors** — Path params, query strings, and JSON bodies are
  auto-detected from type annotations. Write `id: int`, `q: str`,
  `body: MyModel` without boilerplate unless you need the explicit form.
  `Query[T]` and `Json[T]` support Pydantic models, `msgspec.Struct`,
  Python `dataclass`, and `TypedDict` types — stdlib models are validated
  natively without pydantic (nested models, `Annotated[int, Ge(13)]`
  constraints), and a 422 lists every failing field as structured `issues`.
* **Partial updates** — `MergePatch[Model]` reads a JSON Merge Patch (RFC 7396)
  `PATCH` body, applies it to the current instance and validates the result, so
  an absent field and an explicit `null` stay distinct.
* **Pydantic-free discriminated unions** — `Discriminated[Cat | Dog, "kind"]`
  routes tagged-union JSON bodies to the correct variant class using only
  stdlib. Works with `@dataclass`, `TypedDict`, `msgspec.Struct`, and
  `pydantic.BaseModel`. OpenAPI emits `oneOf` + `discriminator.mapping`
  automatically.
* **Typed forms & bounded uploads** — `Form[T]` binds scalars, repeated fields,
  dataclasses, `TypedDict`, Pydantic models and msgspec structs from URL-encoded
  or multipart bodies, including mixed text and `UploadFile` fields.
  `FormField` / `UploadField` declare aliases and constraints;
  `ContentConfig(multipart=MultipartConfig(...))` bounds incremental parsing
  and temporary-file spooling. `FormData` preserves repeated text/file pairs.
  Uploads stay open through response streams and background tasks, then close
  automatically. See [Forms and File Uploads](docs/guides/file-uploads.md),
  including the cursor-based `read()` migration (`await file.seek(0)` to reread).
* **Three-scope DI** — `SINGLETON`, `REQUEST`, and `TRANSIENT` scopes with
  Protocol bindings, multi-bindings (`list[T]`), and NestJS-style custom
  providers (`use_value` / `use_class` / `use_factory` / `use_existing`).
* **Advanced DI** — optional injection (`T | None`), `ModuleRef` for runtime
  resolution with module visibility (no global container), `Lazy[T]` to break a
  provider cycle, `Factory[T]` for a fresh instance per call, keyed providers
  (`key=`, `Keyed`, `dict[str, T]` strategy registries) and singletons built
  exactly once under concurrency. See [Advanced DI](docs/guides/advanced-di.md).
* **Pipes** — Post-extraction value transforms: validate, coerce, or enrich
  parameters before they reach the handler. Function-based, class-based,
  chainable, and DI-aware.
* **Guards, Middleware & Interceptors** — All three attachment points. Guards
  run first (allow/deny); middleware wraps raw request/response bytes; interceptors
  wrap handler execution for timing, caching, and response transforms.
  `@use_guards` and `@use_interceptors` work on both HTTP `@controller` and
  WebSocket `@ws_controller` classes natively.
* **`@propagate_metadata`** — Copy `@use_guards`, `@use_interceptors`,
  `@use_middlewares`, `@use_encoder`, and `@set_metadata` annotations from a
  source class or function to a target — the `functools.wraps` equivalent for
  Lauren's decorator metadata.
* **Compiled-app inspection** — `describe_app(app)` snapshots routes, module and
  provider graphs, effective guards, WebSocket gateways and OpenAPI without
  starting lifecycle hooks. `python -m lauren check`, `routes` and `openapi`
  validate and inspect an app from CI, with source-linked startup hints.
* **`lauren.reflect`** — Full metadata introspection API: static readers
  (`reflect_controller`, `reflect_routes`, `reflect_guards`, …), app-level
  readers (`get_all_routes`, `get_all_ws_gateways`, `get_route_metadata`), and
  rich result types (`ReflectedRoute`, `ReflectedController`, …). All readers
  honour the own-class rule — no metadata inheritance.
* **WebSockets** — First-class `@ws_controller` gateways with typed validated
  frames, discriminated-union dispatch (`Discriminated[A | B, "key"]`),
  `BroadcastGroup` rooms, and native guard/interceptor enforcement via
  `WsConnectionContext` (per connection) and `WsMessageContext` (per message).
  A handler's return value is its reply (`ref` correlation, acks, error
  replies), `@emits` + `ws.emit` push typed events, `WsLimits` / `heartbeat=`
  bound frames, `ws_shutdown=WsShutdown(...)` ends connections in an orderly way
  when the app stops, and `app.asyncapi()` is a startup-built **AsyncAPI 3.0**
  document (`AsyncAPIConfig`) with a docs page.
* **Server-Sent Events** — `EventStream` with keep-alive heartbeats and
  `Last-Event-ID` resumability for AI token-streaming patterns.
* **Typed streaming** — `StreamingResponse[T]` auto-negotiates between SSE,
  NDJSON, and JSON Lines based on the client's `Accept` header.
* **Response contracts** — `status_code=` and typed results (`Ok[T]`,
  `Created[T]`, `Accepted[T]`, `NoContent`) declare a route's statuses on the
  wire and in OpenAPI. `response_validation="filter"` projects the returned
  value onto the annotated type, so returning a `UserInDB` (or an ORM row) from
  a route annotated `-> UserOut` never leaks `password_hash`; `"strict"` also
  validates it. `@raises(NotFoundError)` documents error responses.
* **Pagination** — `paging: OffsetPagination` (or `PageNumberPagination`,
  `CursorPagination[C]`) and a `Page[T]` / `CursorPage[T]` return value give
  validated parameters with hard maxima, one envelope per app, RFC 8288 `Link`
  headers, opaque HMAC-signed cursors with key rotation, and named OpenAPI
  components.
* **Named routes & URL generation** — every route has a name;
  `request.url_path_for(UserController.show, id=7)` builds links that survive
  mounts, `root_path` and proxy prefixes. `ProxyConfig(trusted=[...])` makes
  `request.client` / `scheme` / `host` honour forwarding headers from trusted
  proxies only, and `UrlSigningConfig` + `ValidSignature` give expiring,
  tamper-proof links.
* **Request deadlines & client disconnects** — streams stop producing when the
  client leaves (even on uvicorn, which never cancels the app);
  `on_disconnect="cancel"` cancels a handler for a vanished client with
  `request.shield()` for critical sections; `timeout=` bounds a route (504
  `request_timeout`) and an injectable `Deadline` carries the remaining budget
  to downstream calls.
* **Custom responses & file delivery** — Return your own `Response` subclasses,
  stream downloads with `await Response.file(...)` (`Content-Length`, `ETag` /
  `304`, `Range` → `206`, Unicode-safe filenames), or emit XML with
  `Response.xml(...)` while keeping the dispatch pipeline untouched.
* **Conditional requests & HTTP caching** — `.with_etag(...)` /
  `.with_last_modified(...)` make a `GET` answer `304 Not Modified` by itself,
  `@cache_control(...)` / `@etag(auto=True)` declare a validated policy (with a
  startup warning for `public` on a guarded route), and `IfMatch` +
  `@require_if_match()` stop lost updates with `412` / `428`. See
  [Conditional Requests](docs/guides/conditional-requests.md).
* **103 Early Hints** — `await request.send_early_hints(Link.preload(...))` or
  `@early_hints(...)` lets the browser load assets while the response is being
  prepared, on servers that support it. See
  [103 Early Hints](docs/guides/early-hints.md).
* **Background tasks** — `BackgroundTasks` extractor fires work after the
  response is sent. `TaskHandle` exposes `status`, `done`, `cancel()` (before
  the task starts) and `await result()` (from another coroutine). Signals
  notify on start, complete, and failure.
* **Application events** — typed domain events between modules: `@on_event`
  handlers on any provider, discovered and validated at startup; publish with
  the singleton `EventBus` or the request-scoped `EventPublisher` (inline
  handlers share the request's DI scope). Inline, concurrent or
  after-the-response delivery, priorities, `propagate` / `isolate` error
  policies, shutdown draining, and `recording()` / `drain()` for tests.
* **Hosted services & scheduling** — `@hosted_service()` long-running loops
  that start after `@post_construct`, restart with backoff and stop before
  `@pre_destruct`; `@interval` / `@cron` / `@run_once` jobs on singleton
  methods with overlap control, jitter, timeouts, misfire handling, a DI scope
  per run, IANA time zones and a `ManualClock` for tests.
* **Commands & scripts** — `LaurenFactory.create_context(AppModule)` runs the
  server's DI graph and lifecycle without HTTP; `ctx.scope()` gives scripts a
  request scope with deterministic teardown. `@command("db:seed")` turns a
  provider method into a CLI command — arguments derived from its signature,
  validated at startup — run with `python -m lauren exec` and tested with
  `await ctx.run_command(...)`.
* **Sessions** — first-class signed-cookie sessions via
  `LaurenFactory.create(..., sessions=SessionConfig(...))`. A mutable
  `session: Session` is injected into handlers at zero per-request cost; the
  pluggable async `SessionStore` ships with an in-memory backend and a
  stateless `SignedCookieSessionStore`. HMAC-signed, `HttpOnly`/`Secure`/
  `SameSite=Lax` by default, with `regenerate_id()` and `invalidate()`.
  Unsafe configuration is rejected at startup. Pair with
  `content=ContentConfig(strict_content_type=True)` so cross-site `text/plain`
  posts to JSON routes are rejected (415).
* **Body codecs & content negotiation** — routes declare `consumes=`,
  `produces=` and `max_body_size=` (also per controller): a 50 MiB upload
  route no longer raises the limit of every JSON route, `Content-Length` is
  checked before anything is read and every oversize body is a 413. JSON is
  decoded with msgspec when installed (pydantic bodies in one pass);
  `ContentConfig(codecs=[MsgpackCodec()])` adds MessagePack, negotiated from
  `Accept` with `Vary: Accept` (406 with `strict_accept=True`).
* **Real-time channels** — `ChannelsModule.for_root()` + `Channels`: topics that
  reach WebSocket and SSE clients on every worker, `send_to_user`, presence with
  diffs, `TopicPolicy` join authorization, `Last-Event-ID` replay and bounded
  buffers for slow clients. The backplane is a small `PubSub` protocol (in-memory
  in core) with a contract test suite for other backends.
* **Stores & caching** — one async key-value `Store` protocol (bounded
  `MemoryStore` in core; Redis and friends plug in) behind sessions, session
  revocation, the `Cache` service (`get_or_set` with single-flight, tag
  invalidation, stale-while-revalidate), `@cache_response` server-side
  response caching with correct-by-default rules, and `@idempotent`
  `Idempotency-Key` handling.
* **Typed configuration** — settings classes (frozen dataclasses, pydantic
  models, `msgspec.Struct`) loaded by `ConfigModule.for_root(...)` from `.env`,
  TOML and the environment, validated inside `LaurenFactory.create` — one
  `ConfigValidationError` lists every missing or invalid key with its source —
  and injected through DI. `Secret[T]` is redacted in logs, JSON and errors.
* **Testing toolkit** — `with TestClient(app)` runs startup and the full
  shutdown on one persistent event loop, keeps a browser-like cookie jar, sends
  forms / uploads / streamed bodies, reads endless streams event by event and
  simulates client aborts. `Test.create_testing_module(AppModule)
  .override_provider(X).use_value(fake).compile()` swaps any provider, guard,
  middleware or module and is validated by the real factory. `AsyncTestClient`
  and an opt-in pytest plugin round it out.
* **Typed clients** — `await api.call(UserController.get_user, id=42)` with
  `lauren.client.ApiClient` calls a handler **by reference** (in-process for
  tests, `httpx` between services) and returns the declared type: models,
  `Created(value, location=...)`, streams of items, and the server's own error
  classes rebuilt from the envelope. List parameters repeat their key, uploads
  go multipart, and `generate_python_client` writes a standalone typed package
  with a `--check`-style drift gate.
* **Built-in middlewares** — `lauren.middlewares` has `cors`, `rate_limit`
  (in memory or Redis), `concurrency_limit`, `compression` (Zstandard, Brotli,
  gzip), `gzip`, `decompression` (of request bodies), `security_headers`, `request_id`,
  `trusted_hosts`, `request_log`, `https_redirect`, `body_size_limit` and
  `timeout`. Forwarded headers only count from a proxy you trust. See
  [Built-in Middlewares](docs/guides/middlewares.md).
* **Structured logging** — `LoggingModule` provides an injectable
  `LoggingService`: fields, context that follows a request into its background
  tasks, secret redaction, sampling, and console, rotating-file, queue,
  `logging` and structlog backends. See
  [Logging Pipeline](docs/guides/logging-pipeline.md).
* **Static files** — `StaticFilesModule.for_root("/assets", directory="./public")`
  streams files with `ETag` / `Last-Modified` validators and `Range`,
  `immutable=` fingerprinted assets, `spa_fallback=`, `precompressed=`
  `.br` / `.gz` siblings, path-traversal protection, and dotfiles
  (`.env`, `.git/`) hidden by default (`/.well-known/` still served).
* **Socket.IO** — Engine.IO v4 / Socket.IO v5 adapter via `@socketio_controller`,
  with binary data and namespaces.
* **Stable error contract** — A closed error catalog with stable `code`s and
  the everyday HTTP errors built in (`NotFoundError`, `ConflictError`,
  `TooManyRequestsError`, `ServiceUnavailableError`, …). Errors carry headers
  (`UnauthorizedError(challenge=...)`, `retry_after=`), render as Lauren's
  `{"error": {...}}` envelope or RFC 9457 problem details
  (`error_format="rfc9457"`), and `debug=True` serves development error pages
  with the traceback and route chain.
* **OpenAPI 3.1** — Automatic schema generation from Pydantic models,
  dataclasses, `TypedDict`, and `Discriminated` unions, built and validated once
  at startup (`OpenAPIConfig(strict=True)` fails CI on drift). Swagger UI and
  ReDoc served out of the box; Scalar and Elements are one `DocsUI` away, with
  no inline scripts so a strict CSP works.
* **Health & readiness probes** — `HealthModule.for_root()` serves
  `/health/live`, `/health/ready`, `/health/startup` and a full report from the
  public `app.lifecycle_state` and `@health_check` methods on your singletons:
  per-check timeouts, concurrency, single-flight and caching, details hidden by
  default, and `app.begin_draining()` to fail readiness before the socket closes.
* **Prometheus metrics** — `MetricsModule.for_root()` from `lauren.metrics` serves
  request count, latency, size and in-flight by route *template* at `/metrics`, and
  injects a registry with bounded cardinality for your own metrics. No extra dependency.
* **Lifecycle signals** — `SignalBus` with `StartupBegin`, `StartupComplete`,
  `ShutdownBegin`, `RequestReceived`, `RequestRouted`, `RequestComplete`,
  `RequestFinished`, `LifecycleStateChanged`, and more.
* **Request context & observability hooks** — `current_context()` / an injectable
  `RequestContext` give any code the request id, the route *template*, the W3C trace
  and `baggage` (tenant, user) of the request, WebSocket connection or background task
  it runs in; `RequestFinished` reports the real end of a request (streamed bytes,
  `499` abandoned, `504` timed out), `ObservabilityConfig` adds request-id echo, phase
  timings and `Server-Timing`. Exporters are not in core. See
  [Request Context & Observability](docs/guides/observability.md).
* **Standards-based** — Built on [ASGI](https://asgi.readthedocs.io/) and
  [anyio](https://anyio.readthedocs.io/). Pydantic is optional (`pip install
  "lauren[pydantic]"`).

## Requirements

Python **3.11**, **3.12**, **3.13**, and **3.14** are supported. Hard dependencies:

* [anyio](https://anyio.readthedocs.io/) — async backend and thread-pool offload for sync handlers.

Optional extras:

* `pip install "lauren[pydantic]"` — adds `pydantic>=2.0` for Pydantic-backed validation and `PydanticEncoder`.
* `pip install "lauren[msgspec]"` — adds `msgspec>=0.18` for struct-based serialisation.
* `pip install "lauren[full]"` — installs both.
* `pip install "lauren[redis]"` — adds `redis>=5.0` for the shared rate-limit store.
* `pip install "lauren[brotli]"` — adds `brotli>=1.2` for Brotli in the `compression` and `decompression` middlewares.
* `pip install "lauren[zstd]"` — adds `backports.zstd>=1.0` for Zstandard in the same two (built into Python 3.14).
* `pip install "lauren[structlog]"` — adds `structlog>=24.0` for `StructlogBackend`.
* `pip install "lauren[otel]"` — adds `opentelemetry-api>=1.20` for `OpenTelemetryProcessor`.

## Installation

```bash
pip install lauren
# with an ASGI server:
pip install "uvicorn[standard]"
# or granian (faster on CPython):
pip install granian
```

## Quick start

```python
from pydantic import BaseModel
from lauren import LaurenFactory, controller, get, post, module, use_guards
from lauren.types import ExecutionContext


class CreateUser(BaseModel):
    name: str
    age: int


class AdminGuard:
    async def can_activate(self, ctx: ExecutionContext) -> bool:
        return ctx.request.headers.get("x-role") == "admin"


@controller("/users", tags=["users"])
class UserController:
    @get("/{id}")
    async def get_user(self, id: int) -> dict:
        return {"id": id, "found": True}

    @post("/", status_code=201)
    async def create(self, body: CreateUser) -> dict:
        return body.model_dump()

    @get("/admin")
    @use_guards(AdminGuard)
    async def admin_only(self) -> dict:
        return {"access": "granted"}


@module(controllers=[UserController])
class AppModule:
    pass


app = LaurenFactory.create(AppModule, docs_url="/docs")
```

```bash
uvicorn main:app --reload
# → http://127.0.0.1:8000/docs  (Swagger UI)
```

### Typed guard metadata and request state

Use one key on both sides of a guard/route boundary; collection metadata
accumulates across controller and route, and a state key types the value the
guard hands to the handler:

```python
from dataclasses import dataclass
from typing import Annotated
from lauren import MetadataSetKey, StateKey, provides_state, use_guards

roles = MetadataSetKey[str]("app.roles")

@dataclass
class Principal:
    id: str

CurrentUser = StateKey[Principal]("app.user", require_provider=True)

@provides_state(CurrentUser)
class AuthGuard:
    async def can_activate(self, ctx):
        ctx.request.state[CurrentUser] = Principal(id="alice")
        return "admin" in ctx.get_metadata(roles)

@roles("admin")
@use_guards(AuthGuard)
@controller("/private")
class PrivateController:
    @get("/")
    async def index(self, user: Annotated[Principal, CurrentUser]) -> dict:
        return {"id": user.id}
```

`compose(use_guards(AuthGuard), roles("admin"), name="admin")` bundles those
decorators without wrapping the handler. [Typed metadata, state keys and
composition](docs/guides/typed-metadata-and-state.md) covers merging,
provenance checks and WebSocket use.

## Dependency injection

```python
from lauren import injectable, post_construct, pre_destruct, Scope

@injectable(scope=Scope.SINGLETON)
class UserRepository:
    @post_construct
    async def warm(self) -> None:
        self.cache: dict[int, str] = {}

    @pre_destruct
    async def flush(self) -> None:
        self.cache.clear()

    async def find(self, user_id: int) -> str | None:
        return self.cache.get(user_id)

    async def upsert(self, user_id: int, name: str) -> None:
        self.cache[user_id] = name


@controller("/users")
class UserController:
    def __init__(self, repo: UserRepository) -> None:
        self.repo = repo

    @get("/{id}")
    async def get_user(self, id: int) -> dict:
        name = await self.repo.find(id)
        if name is None:
            return {"id": id, "found": False}, 404
        return {"id": id, "name": name}


@module(providers=[UserRepository], controllers=[UserController])
class AppModule:
    pass
```

## Modules

Modules are the unit of feature composition. Each module declares what it
provides, what it exports, and what it imports from other modules — similar
to NestJS:

```python
@module(
    imports=[DatabaseModule, AuthModule],
    controllers=[UserController, ProfileController],
    providers=[UserService, EmailService],
    exports=[UserService],
)
class UsersModule:
    pass
```

Circular dependency detection, missing export errors, and scope violations
are all caught at startup — before your first request.

A module also owns a URL prefix and a policy stack, so "everything in the admin
area is guarded" is a property of the module, not of thirteen decorators:

```python
@module(
    controllers=[AdminUsersController, AdminBillingController],
    prefix="/admin",              # /admin/users, /admin/billing/...
    guards=[AdminGuard],          # every route of those controllers
    tags=["admin"],
)
class AdminModule:
    pass

app = LaurenFactory.create(AppModule, global_prefix="/api")   # /api/admin/users
```

`RouterModule.register([Route("/admin", AdminModule, children=[...])])` nests
areas explicitly (`imports=` never routes); see the
[module routing guide](https://github.com/lauren-framework/lauren-framework/blob/main/docs/guides/module-routing.md).
Two generations of an endpoint live side by side as two typed controllers:

```python
@version("1")
@deprecated(sunset=date(2027, 3, 1), successor="users.show")   # Sunset + Link headers
@controller("/users", name="users")
class UsersV1: ...

@version("2")
@controller("/users", name="users")
class UsersV2: ...

app = LaurenFactory.create(AppModule, versioning=Versioning.uri())   # /v1/users, /v2/users
```

`Versioning.header()`, `.query()` and `.media_type()` keep one URL per resource; see the
[API versioning guide](https://github.com/lauren-framework/lauren-framework/blob/main/docs/guides/api-versioning.md).

A module that is configured per application is a `ConfigurableModule`
(`MailerModule.for_root(options)`, `for_root_async(...)`), and infrastructure
modules can expose their exports app-wide with `@module(is_global=True)`.

## SSE / streaming

```python
from lauren import EventStream, ServerSentEvent, get

@get("/events")
async def stream(self) -> EventStream:
    async def generate():
        for i in range(10):
            yield ServerSentEvent(data=f"tick {i}", event="tick")
            await asyncio.sleep(1)
        yield ServerSentEvent(data="done", event="close")
    return EventStream(generate(), keep_alive=15.0)
```

For typed, content-negotiated streams (SSE / NDJSON / JSON Lines):

```python
from pydantic import BaseModel
from lauren import StreamingResponse

class Tick(BaseModel):
    seq: int

@get("/ticks")
async def ticks(self) -> StreamingResponse[Tick]:
    async def gen():
        for i in range(100):
            yield Tick(seq=i)
            await asyncio.sleep(0.05)
    return StreamingResponse(gen())
```

## Static files

```python
from lauren.static_files import StaticFilesModule

@module(imports=[StaticFilesModule.for_root("/assets", directory="./public")])
class AppModule:
    pass
```

Fingerprinted bundles and single-page apps:

```python
StaticFilesModule.for_root(
    "/", directory="./dist",
    immutable=r"\.[0-9a-f]{8,}\.",   # app.3f9a1c2b.js → max-age=31536000, immutable
    spa_fallback="index.html",       # browser navigations to unknown paths get the shell
    precompressed=("br", "gzip"),    # serve app.js.br / app.js.gz per Accept-Encoding
)
```

Or mount any ASGI sub-app:

```python
app = LaurenFactory.create(AppModule)
app.mount("/static", StaticFiles(directory="static"))
```

## URL generation

```python
from lauren import controller, get, post
from lauren.responses import Created
from lauren.types import Request

@controller("/users", name="users")
class UserController:
    @get("/{id}", name="show")
    async def show(self, id: int) -> dict:
        return {"id": id}

    @post("/")
    async def create(self, request: Request) -> Created[dict]:
        # "/users/7" — or "/v1/users/7" under a mount, "/api/users/7" behind root_path
        return Created({"id": 7}, location=request.url_path_for(UserController.show, id=7))
```

Behind a load balancer, pass `proxy=ProxyConfig(trusted=["10.0.0.0/8"])` to
`LaurenFactory.create` and `request.client.host`, `request.scheme` and
`request.url_for(...)` reflect the real client and public URL.

## Sessions

```python
from lauren import LaurenFactory, SessionConfig, Session, controller, get, post, module

@controller("/account")
class AccountController:
    @get("/visits")
    async def visits(self, session: Session) -> dict:
        session["visits"] = session.get("visits", 0) + 1
        return {"visits": session["visits"]}

    @post("/login")
    async def login(self, session: Session) -> dict:
        session.regenerate_id()        # session-fixation defence
        session["user_id"] = "u-42"
        return {"ok": True}

    @post("/logout")
    async def logout(self, session: Session) -> dict:
        session.invalidate()
        return {"ok": True}

@module(controllers=[AccountController])
class AppModule:
    pass

app = LaurenFactory.create(
    AppModule,
    sessions=SessionConfig(secret="a-long-random-secret"),
)
```

The cookie is HMAC-signed and secure by default (`HttpOnly`, `Secure`,
`SameSite=Lax`). Swap `InMemorySessionStore` for the stateless
`SignedCookieSessionStore` or any shared key-value `Store` (adapted
automatically) in production.
Unsafe configuration fails inside `LaurenFactory.create`, not at runtime.

## Caching

```python
from lauren import LaurenFactory, controller, get, injectable, module, post
from lauren.cache import Cache, CacheModule, cache_response, idempotent

@injectable()
class Products:
    def __init__(self, cache: Cache) -> None:
        self._cache = cache

    async def get(self, pid: int) -> dict:
        return await self._cache.get_or_set(
            f"product:{pid}", lambda: load_product(pid), ttl=60, tags=(f"product:{pid}",)
        )

@controller("/products")
class ProductController:
    def __init__(self, products: Products) -> None:
        self._products = products

    @get("/{pid}")
    @cache_response(ttl=30, vary=("accept-language",))   # server-side; guards still run first
    async def show(self, pid: int) -> dict:
        return await self._products.get(pid)

    @post("/{pid}/orders")
    @idempotent(ttl=24 * 3600)                           # Idempotency-Key retries run once
    async def order(self, pid: int) -> dict:
        return {"ordered": pid}

@module(imports=[CacheModule.for_root()], providers=[Products], controllers=[ProductController])
class AppModule:
    pass
```

Concurrent misses share one computation, `cache.invalidate_tags(...)` evicts in
O(1) without scanning keys, and a cached response never replays a `Set-Cookie`.
Every stateful feature runs on one `Store`: `StoresModule.for_root(default=...)`
plus `SessionConfig(store=...)` share a single backend.

## Configuration

```python
from dataclasses import dataclass

from lauren import LaurenFactory, injectable, module
from lauren.config import ConfigModule, Secret

@dataclass(frozen=True)
class DatabaseSettings:
    url: str
    pool_size: int = 10

@dataclass(frozen=True)
class AppSettings:
    session_secret: Secret[str]       # redacted in repr, logs and JSON
    database: DatabaseSettings        # APP_DATABASE__URL, APP_DATABASE__POOL_SIZE
    debug: bool = False               # APP_DEBUG=yes

@injectable()
class Mailer:
    def __init__(self, settings: AppSettings) -> None:
        self.debug = settings.debug

@module(imports=[ConfigModule.for_root(AppSettings, env_prefix="APP_")], providers=[Mailer])
class AppModule:
    pass

app = LaurenFactory.create(AppModule)   # raises one ConfigValidationError listing every bad key
```

Values come from `.env`, `.env.{profile}` and the environment (the environment
always wins; `os.environ` is never written). Profiles, TOML / YAML / secret-file
sources, feature-scoped settings and `load_settings(...)` for factory kwargs:
see the [Typed Configuration guide](https://lauren.uvwx.ai/guides/configuration/).

## Testing

```python
from lauren.testing import Test, TestClient

app = Test.create_testing_module(AppModule).override_provider(Mailer).use_value(FakeMailer()).compile()

with TestClient(app) as client:                 # startup() on enter, shutdown() on exit
    client.post("/account/login")               # Set-Cookie kept in client.cookies
    assert client.get("/account/visits").json() == {"visits": 1}
    with client.stream("GET", "/events") as r:  # endless SSE, event by event
        first = next(r.iter_sse())
```

One event loop per client keeps startup-created resources (pools, `asyncio`
primitives, background tasks) alive across requests. See the
[testing guide](https://lauren.uvwx.ai/guides/testing/).

## Typed clients

```python
from lauren.client import ApiClient

async with ApiClient.in_process(app) as api:               # no sockets; lifespan runs on enter / exit
    user = await api.call(UserController.get_user, id=42)  # -> UserOut, not a dict
    created = await api.call(UserController.create, body=CreateUser(name="Ada"))  # -> Created[UserOut]
    assert created.location == f"/users/{created.value.id}"
    try:
        await api.call(UserController.get_user, id=999)
    except NotFoundError as exc:                           # the class the server raised
        assert exc.code == "not_found"
```

Parameters bind by handler parameter name through the compiled extraction plan, so the client
sends exactly what the server reads. `ApiClient.http(base_url, app=...)` does the same over `httpx`
between services, and `generate_python_client(app, package="users_client")` writes a standalone
typed package. See the [typed clients guide](https://lauren.uvwx.ai/guides/typed-clients/).

## Hosted services & scheduling

```python
from lauren import injectable, module
from lauren.scheduling import ScheduleModule, ServiceContext, cron, hosted_service, interval

@hosted_service(restart="on-failure")
class OutboxRelay:
    async def run(self, ctx: ServiceContext) -> None:
        while await ctx.sleep(1.0):          # False once shutdown asks it to stop
            ...                              # relay one batch

@injectable()
class Maintenance:
    @interval(seconds=60, jitter=5)
    async def warm_cache(self) -> None: ...

    @cron("0 3 * * *", tz="Europe/Paris", timeout=300)
    async def purge_sessions(self) -> None: ...

@module(imports=[ScheduleModule.for_root()], providers=[OutboxRelay, Maintenance])
class AppModule:
    pass
```

Services start after `@post_construct` and stop, in reverse order, before
`@pre_destruct`; jobs fire once the app is ready. Bad cron expressions, missing
`ScheduleModule`, non-singleton providers and duplicate names fail at startup.
See the [Scheduling guide](https://lauren.uvwx.ai/guides/scheduling/).

## Commands

Admin and maintenance tasks are commands, not HTTP endpoints:

```python fragment
from typing import Annotated

from lauren import injectable
from lauren.commands import CommandContext, Opt, command

@injectable()
class SeedCommands:
    def __init__(self, db: Database) -> None:
        self._db = db

    @command("db:seed", help="Insert fixture data.")
    async def seed(
        self,
        ctx: CommandContext,
        *,
        count: Annotated[int, Opt(short="-n", help="rows per table")] = 50,
        reset: bool = False,
    ) -> int:
        if reset and not ctx.confirm("Truncate every table?"):
            return 1
        ctx.echo(f"seeded {await self._db.seed(count)} rows")
        return 0
```

```console
$ python -m lauren exec app.main:AppModule db:seed -n 500 --reset --yes
seeded 500 rows
```

The command runs with the app started (`@post_construct` before,
`@pre_destruct` after) in its own DI scope; the exit code comes from the return
value. `python -m lauren commands` lists commands, `python -m lauren console`
opens an async REPL on the app, and `LaurenFactory.create_context(AppModule)`
does the same for your own scripts. See the
[Commands & Scripts guide](https://lauren.uvwx.ai/guides/commands-and-scripts/).

## Performance

Runtime is **pure traversal of pre-compiled structures** — no
`inspect.signature(...)`, no `get_type_hints(...)`, no `isinstance(...)`
walking on the hot path. The DI graph, route table, extractor bindings, and
middleware pipeline are all resolved once at startup. Each request pays only
the cost of dispatching through the already-compiled graph.

## Benchmarks

Cross-framework numbers are produced by a separate harness: `benches/bench.py`
drives every participant through the same workloads, one fresh process per
measurement, and writes `benches/results/frameworks-inprocess.json`. The figures
below are drawn straight from that committed artifact &mdash; median throughput
per workload, then the p50/p95/p99 round trip per participant &mdash; with error
bars spanning the min&ndash;max range across repeats, so the spread sits next to
the median instead of behind it. The latency error bars are capped at 2.7 ms so one
10.5 ms range cannot flatten the other workloads: that single range stops at the
cap and its true maximum is written above a break marker. The client calls
each application through
`httpx.ASGITransport`: no socket, no server process, no TLS. Read them as the
cost of the framework layer itself, not as a deployed-configuration number. The
full tables, the method and the pinned dependency set are on the
[benchmark page](https://lauren.uvwx.ai/comparisons/performance-benchmarks/).

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/lauren-framework/lauren-assets/refs/heads/main/framework/benchmarks/bench-throughput-dark.svg">
  <img alt="Median throughput by workload, one bar per participant, with error bars spanning the min&ndash;max range across the repeats" src="https://raw.githubusercontent.com/lauren-framework/lauren-assets/refs/heads/main/framework/benchmarks/bench-throughput-light.svg">
</picture>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/lauren-framework/lauren-assets/refs/heads/main/framework/benchmarks/bench-latency-dark.svg">
  <img alt="p50, p95 and p99 round trip per participant, one panel per workload, with error bars spanning the min&ndash;max range across the repeats; colour marks the participant, and the one range past the 2.7 ms cap is cut off with its true maximum written above the break" src="https://raw.githubusercontent.com/lauren-framework/lauren-assets/refs/heads/main/framework/benchmarks/bench-latency-light.svg">
</picture>

## Optional dependencies

| Package | Purpose |
|---|---|
| `uvicorn` / `hypercorn` / `granian` | ASGI server (none bundled — pick one) |
| `pydantic` / `msgspec` | Model validation and OpenAPI for those model kinds (`lauren[pydantic]`, `lauren[msgspec]`, `lauren[full]`) |
| `orjson` | Faster JSON via `OrjsonEncoder` — opt in with `json_encoder=OrjsonEncoder()` or `json_encoder=auto_encoder()` |
| `msgspec` | Alternative fast JSON encoder via `MsgspecEncoder` |
| `pyyaml` | `YamlSource` for typed configuration (`lauren[yaml]`); TOML, `.env` and the environment need nothing extra |
| `httpx` | The HTTP transport of `lauren.client` (`lauren[client]`); tests need nothing extra — `lauren.testing.TestClient` and `ApiClient.in_process` do not use it |
| `redis` | `RedisRateLimitStore` of `lauren.middlewares` (`lauren[redis]`) |
| `brotli` / `backports.zstd` | Brotli and Zstandard in `compression` and `decompression` of `lauren.middlewares` (`lauren[brotli]`, `lauren[zstd]`); Python 3.14 has Zstandard built in |
| `structlog` / `opentelemetry-api` | `StructlogBackend` and `OpenTelemetryProcessor` of `lauren.logging` (`lauren[structlog]`, `lauren[otel]`) |

Form bodies and multipart uploads are parsed in-tree; no `python-multipart` needed.

## Extension packages

CORS, rate limiting, compression, security headers, host allow-lists and structured logging are
[built in](https://lauren.uvwx.ai/guides/middlewares/). CSRF tokens, authentication schemes and
telemetry exporters are not. Write them as a
[middleware](https://lauren.uvwx.ai/guides/custom-middleware/) or
[guard](https://lauren.uvwx.ai/guides/custom-guards/), or let the reverse proxy handle them.

To reuse one across applications, package it as a `LaurenPlugin` (global
middlewares, providers, modules and lifecycle callbacks behind one validated
`AppBuilder`) and/or a `ConfigurableModule`. It then installs with one line:

```python
app = LaurenFactory.create(
    AppModule,
    plugins=[TenancyPlugin(header="x-tenant")],  # your plugin
)
```

See [Plugins & Application Options](https://lauren.uvwx.ai/guides/plugins/).

## Deployment

lauren is a standard ASGI application — deploy exactly like FastAPI or Starlette:

```bash
# Uvicorn
uvicorn main:app --host 0.0.0.0 --port 8000 --workers 4

# Granian (Rust-based, faster on CPython)
granian --interface asgi main:app --host 0.0.0.0 --port 8000

# Hypercorn (HTTP/2 + HTTP/3)
hypercorn main:app --bind 0.0.0.0:8000
```

Import `HealthModule.for_root()` and point the orchestrator's probes at it —
liveness never checks dependencies, readiness fails before startup completes
and while draining:

```yaml
startupProbe:   {httpGet: {path: /health/startup, port: 8000}, periodSeconds: 2, failureThreshold: 30}
livenessProbe:  {httpGet: {path: /health/live, port: 8000}, periodSeconds: 10}
readinessProbe: {httpGet: {path: /health/ready, port: 8000}, periodSeconds: 5}
lifecycle:
  preStop: {exec: {command: ["sleep", "5"]}}
```

See the [health checks guide](https://lauren.uvwx.ai/guides/health-checks/) for draining and `@health_check`.

## Contributing

We welcome contributions of every size, from typo fixes to whole subsystems.
Read first:

1. [`CONTRIBUTING.md`](https://github.com/lauren-framework/lauren-framework/blob/main/CONTRIBUTING.md) — setup, branch & commit conventions, and the quality bar.
2. [`AGENTS.md`](https://github.com/lauren-framework/lauren-framework/blob/main/AGENTS.md) — the design invariants every PR must respect, whether the author is human or an AI agent.

```bash
uv tool install prek      # one-time
prek install              # wires up the git hook
nox                       # lint + tests + typecheck
```

## License

MIT — see [LICENSE](https://github.com/lauren-framework/lauren-framework/blob/main/LICENSE).

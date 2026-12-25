# Cheat Sheet

A single-page reference of every common pattern in Lauren.

## Application

```python
import asyncio
from lauren import LaurenFactory, module
from lauren.logging import default_logger

@module(controllers=[...], providers=[...])
class AppModule: ...

app = LaurenFactory.create(AppModule, logger=default_logger())
# Serve with uvicorn / hypercorn / granian.
```

## Routing

<!-- docs-contract: fragment -->
```python
@controller("/users", tags=["users"])
class UserController:
    @get("/{id}")           async def show(self, id: Path[int]) -> UserOut: ...
    @post("/")              async def create(self, body: Json[CreateUser]) -> tuple[UserOut, int]: ...
    @put("/{id}")           async def replace(self, id: Path[int], body: Json[UserIn]): ...
    @patch("/{id}")         async def update(self, id: Path[int], changes: MergePatch[User]): ...
    @delete("/{id}")        async def destroy(self, id: Path[int]) -> None: ...
    @head("/{id}")          async def head(self, id: Path[int]) -> None: ...
    @options("/")           async def options(self) -> None: ...
```

Multiple route decorators on the same method register multiple routes:

```python
@get("/ping")
@get("/health")
async def ping(self) -> dict: return {"ok": True}
```

## Extractors

```python
async def h(
    self,
    id: Path[int],                                # path parameter
    q: Query[str],                                # query string
    sid: Cookie[str],                             # cookie
    body: Json[CreateUser],                       # JSON body, validated (pydantic, dataclass, …)
    repo: Depends[UserRepo],                      # DI container
    page: Query[int] = QueryField(default=1, ge=1, le=100),
    auth: Header[str] = HeaderField(alias="x-auth"),
) -> UserOut: ...
# Other body sources (one per handler): form: Form[Login], raw: Bytes,
# stream: ByteStream, file: UploadFile. A value a guard put on request.state: user: State[User]
```

## Field constraints

```python
QueryField(default=..., ge=1, le=200, gt=0, lt=1000,
           min_length=1, max_length=128, pattern=r"^[a-z]+$",
           alias="other_name")
HeaderField(alias="x-trace-id")
CookieField(default="")
PathField(...)
```

## Injectables

<!-- docs-contract: fragment -->
```python
@injectable(scope=Scope.SINGLETON)        # default
@injectable(scope=Scope.REQUEST)
@injectable(scope=Scope.TRANSIENT)

@injectable(provides=[EmailSender])               # Protocol binding
@injectable(provides=[EmailSender], multi=True)   # multi-binding
```

Constructor or class-field injection:

```python
@injectable()
class A:
    def __init__(self, dep: Dep) -> None: ...

@injectable()
class B:
    dep: Dep                                       # equivalent
```

Non-class tokens:

```python
from typing import Annotated
from lauren import Inject, Token

DB_URL = Token("DB_URL")

@injectable()
class C:
    def __init__(self, url: Annotated[str, Inject(DB_URL)]) -> None: ...
```

## Custom providers

```python
from lauren import use_value, use_class, use_factory, use_existing, OptionalDep

@module(providers=[
    use_value(provide=DB_URL, value="postgres://..."),
    use_class(provide=ConfigService, use=ProductionConfig, scope=Scope.SINGLETON),
    use_factory(provide=Engine, factory=make_engine, inject=[DB_URL]),
    use_factory(provide=Pool, factory=make_pool, inject=[DB_URL, OptionalDep("METRICS")]),
    use_existing(provide="LegacyLogger", existing=LoggerService),
])
class AppModule: ...
```

## Modules

```python
@module(
    controllers=[UserController],
    providers=[UserRepo, Db],
    imports=[SharedModule],
    exports=[UserRepo],
)
class UsersModule: ...
```

## Lifecycle hooks

```python
@injectable()
class Db:
    @post_construct
    async def open(self) -> None: ...

    @pre_destruct
    async def close(self) -> None: ...
```

`aclose(self)` on a request-scoped injectable is awaited automatically after each request.

## Guards

```python
from lauren import ExecutionContext, injectable

@injectable()
class AdminGuard:
    async def can_activate(self, ctx: ExecutionContext) -> bool:
        return ctx.request.headers.get("x-role") == "admin"

# Attach:
@use_guards(AdminGuard)
@controller("/admin")
class AdminController: ...

@get("/x")
@use_guards(AdminGuard)
async def x(self): ...

# Parametric:
@get("/x")
@use_guards(RoleGuard)
@set_metadata("required_role", "admin")
async def x(self): ...
```

## Middleware

```python
@middleware()
class RequestId:
    async def dispatch(self, request, call_next):
        request.state.rid = uuid.uuid4().hex
        resp = await call_next(request)
        return resp.with_header("x-request-id", request.state.rid)

# Global, with built-in ones (first = outermost):
from lauren.middlewares import cors, security_headers
app = LaurenFactory.create(AppModule, global_middlewares=[
    RequestId, security_headers(), cors(allow_origins=["https://app.example.com"]),
])

# Controller / route:
@use_middlewares(Timing)
@controller("/api")
class API: ...

@get("/x")
@use_middlewares(CacheControl)
async def x(self): ...
```

## Interceptors

```python
from lauren import interceptor, use_interceptors, ExecutionContext, CallHandler, Response

@interceptor()
class AuditLog:
    async def intercept(self, ctx: ExecutionContext, call_handler: CallHandler) -> Response:
        response = await call_handler.handle()
        print(f"{ctx.request.method} {ctx.request.path} → {response.status_code}")
        return response

# Global:
app = LaurenFactory.create(AppModule, global_interceptors=[AuditLog])

# Controller / route:
@use_interceptors(AuditLog)
@controller("/api")
class API: ...

@get("/x")
@use_interceptors(TimingInterceptor)
async def x(self): ...
```

Interceptors wrap the **handler** (run after guards, before response is sent). Use them
for cross-cutting logic that needs to read or transform the response — audit logs, timing,
response envelope injection. For transport-layer concerns (auth headers, CORS), use middleware.

## Background Tasks

```python
from lauren import BackgroundTasks, TaskHandle

@post("/orders")
async def create(self, body: Json[Order], tasks: BackgroundTasks) -> dict:
    order = await self._repo.create(body)
    handle: TaskHandle = tasks.add_task(notify_warehouse, order_id=order.id)
    return {"id": order.id, "task_id": handle.task_id}
```

- `add_task(fn, *args, **kwargs)` — enqueue work to run **after** the response is sent.
- Sync callables are auto-offloaded via `anyio.to_thread.run_sync`.
- `TaskHandle.status`: `"pending"` → `"running"` → `"done"` | `"failed"`.
- Signals: `BackgroundTaskStarted`, `BackgroundTaskComplete`, `BackgroundTaskFailed`.
- **Do not pass `Scope.REQUEST` DI instances** — use plain values or singletons.

## Exception handlers

```python
@exception_handler(NotFoundError, ConflictError)   # built-in classes; claims subclasses too
class DomainErrors:
    def __init__(self, log: Logger) -> None: self.log = log
    async def catch(self, exc, request) -> Response:
        return Response.json({"error": str(exc)}, status=400)

@exception_handler(ValueError)
async def handle_value_error(exc, request) -> Response:
    return Response.json({"detail": str(exc)}, status=422)

# Attach:
@use_exception_handlers(DomainErrors)
@controller("/x")
class X: ...

@get("/y")
@use_exception_handlers(handle_value_error)
async def y(self): ...

# Or globally:
app = LaurenFactory.create(AppModule, global_exception_handlers=[DomainErrors])
```

## Custom extractors

```python
from lauren.extractors import Extraction, ExtractionMarker
from lauren.exceptions import UnauthorizedError
from lauren.types import ExecutionContext

class CurrentUser(ExtractionMarker):
    source = "app.current_user"

    async def extract(
        self,
        execution_context: ExecutionContext,
        extraction: Extraction,
    ) -> object:
        uid = execution_context.request.state.get("user_id")
        if uid is None:
            raise UnauthorizedError("missing auth")
        ...   # lookup uid in DB; raise UnauthorizedError if missing

@get("/me")
async def me(self, user: CurrentUser) -> dict: ...
```

For DI-injected extractors (constructor deps), add `@injectable` and list the class in `providers=`. The `extract` signature is identical:

```python
from lauren import injectable, Scope

@injectable(scope=Scope.REQUEST)
class CurrentUser(ExtractionMarker):
    source = "app.current_user"

    def __init__(self, repo: UserRepository) -> None:
        self._repo = repo

    async def extract(self, execution_context: ExecutionContext, extraction: Extraction) -> User:
        uid = execution_context.request.state.get("user_id")
        return await self._repo.get(uid)
```

## Auto-serialization

| Return | Result |
|---|---|
| `dict` / `list` | JSON 200 |
| `str` | text/plain 200 |
| `None` | 204 No Content |
| Pydantic model | JSON 200 (`model_dump(mode="json")`) |
| `list[BaseModel]` | JSON array |
| `(body, status)` | body + status |
| `(body, status, headers)` | body + status + headers |
| `Response.json(...)` etc. | passed through |
| `Page[T]` / `CursorPage[T]` | the app's page envelope + `Link` (and `X-Total-Count`) headers |

## Pagination

```python
from lauren import CursorPage, CursorPagination, OffsetPagination, Page, PaginationConfig

@get("/users")
async def users(self, paging: OffsetPagination) -> Page[UserOut]:          # ?limit=&offset= (422 above max)
    rows, total = await self.repo.list(limit=paging.limit, offset=paging.offset)
    return Page.of(rows, paging, total=total)                              # or Page.from_rows(limit + 1 rows)

@get("/events")
async def events(self, paging: CursorPagination[EventKey]) -> CursorPage[EventOut]:
    rows = await self.repo.page(paging.cursor, paging.direction, paging.limit + 1)
    return CursorPage.from_rows(rows, paging, key=lambda e: EventKey(id=e.id))

app = LaurenFactory.create(AppModule, pagination=PaginationConfig(max_limit=200, cursor_secret=key))
```

## HTTP errors

```python
from lauren import NotFoundError, TooManyRequestsError, UnauthorizedError

raise NotFoundError("user not found", detail={"id": user_id})

class UserNotFound(NotFoundError):          # domain code, same 404
    code = "user_not_found"

raise UnauthorizedError("bad token", challenge='Bearer realm="api"')   # WWW-Authenticate
raise TooManyRequestsError("slow down", retry_after=30)                # Retry-After: 30
```

Renders as:
```json
{"error": {"code": "not_found", "message": "user not found", "detail": {"id": 7}}}
```

Built in: `BadRequestError` 400, `UnauthorizedError` 401, `ForbiddenError` 403,
`NotFoundError` 404, `MethodNotAllowedError` 405, `NotAcceptableError` 406,
`ConflictError` 409, `GoneError` 410, `PreconditionFailedError` 412,
`UnsupportedMediaTypeError` 415, `PreconditionRequiredError` 428, `TooManyRequestsError` 429,
`ServiceUnavailableError` 503, `RequestTimeoutError` 504. Problem details:
`LaurenFactory.create(..., error_format="rfc9457")`. Dev error pages:
`LaurenFactory.create(..., debug=True)`.

## Streaming

<!-- docs-contract: fragment -->
```python
# Raw bytes:
return Response.stream(async_iterable, media_type="application/octet-stream")

# SSE (auto-promote dicts/strings to ServerSentEvent):
return Response.sse(async_iterable_of_events)

# SSE with keep-alive (long-lived browser streams):
from lauren import EventStream, ServerSentEvent
return EventStream(producer(), keep_alive=15.0)
```

## Typed streaming (`StreamingResponse[T]` / `Stream[T]`)

```python
from lauren import Stream, StreamingResponse

# Outbound — content-negotiated SSE / NDJSON / JSON Lines:
@post("/transcribe")
async def transcribe(self) -> StreamingResponse[Transcript]:
    async def produce():
        yield Transcript(text="hello", confidence=0.9)
    return produce()

# Inbound — typed async iterator:
@post("/ingest")
async def ingest(self, records: Stream[Record]) -> dict:
    count = 0
    async for record in records:   # record is a validated Record
        await self._repo.save(record)
        count += 1
    return {"saved": count}

# Bidirectional:
@post("/pipeline")
async def pipeline(self, inbound: Stream[Input]) -> StreamingResponse[Output]:
    async def produce():
        async for item in inbound:
            yield transform(item)
    return produce()
```

Wire formats: `Accept: text/event-stream` → SSE, `application/x-ndjson` → NDJSON,
`application/json+stream` or absent → JSON Lines (default).

## File uploads

```python
from lauren import UploadFile, Form

# Single file:
@post("/avatar")
async def upload(self, avatar: UploadFile) -> dict:
    data = await avatar.read()
    return {"filename": avatar.filename, "size": len(data)}

# Multiple files (same field name):
@post("/gallery")
async def gallery(self, photos: list[UploadFile]) -> dict: ...

# Mixed: file + text fields:
@post("/doc")
async def create(self, meta: Form[Meta], file: UploadFile) -> dict: ...

# Optional file:
@post("/profile")
async def update(self, avatar: UploadFile | None = None) -> dict: ...
```

## Signals

```python
from lauren.signals import (
    RequestComplete, RequestReceived,
    StartupBegin, StartupComplete, ShutdownBegin,
    BackgroundTaskFailed,
    SignalBus,
)

# Subscribe (app-owned bus):
@app.signals.on(RequestComplete)
def on_complete(event: RequestComplete) -> None:
    metrics.record("req.duration", event.duration_s, status=event.status)

# Without holding up the response; cancelled after 5 s:
@app.signals.on(RequestComplete, background=True, timeout=5)
async def audit(event: RequestComplete) -> None:
    await audit_api.send(event.request.path, event.status)

# Unsubscribe:
app.signals.off(RequestComplete, on_complete)

# Module-level registration (seeds every new app):
from lauren.signals import on

@on(StartupComplete)
async def warmup(event: StartupComplete) -> None:
    await event.app.container.resolve(CacheWarmer).warm()

# Firehose — catches every event:
@app.signals.on(LifecycleEvent)
def trace_all(event): ...

# Background task failures:
@app.signals.on(BackgroundTaskFailed)
async def alert(event: BackgroundTaskFailed) -> None:
    await pagerduty.trigger(str(event.error))
```

## Application events

```python
from dataclasses import dataclass
from lauren.events import EventBus, EventContext, EventPublisher, EventsModule, TransactionPhase, on_event

@dataclass(frozen=True)
class UserRegistered:
    user_id: str
    email: str

@injectable()
class Mailer:
    @on_event(mode="background")                   # class from the annotation; after the response
    async def welcome(self, event: UserRegistered) -> None: ...

    @on_event(UserRegistered, priority=10, errors="isolate")   # inline, isolated failures
    async def audit(self, event: object, db: DbSession, ctx: EventContext) -> None: ...

# Publish from a service (singleton) …
result = await bus.emit(UserRegistered("u1", "a@b.c"), wait=True)   # EmitResult(handled, scheduled, errors)
# … or from a request: inline handlers share the request's DI scope
await publisher.emit(UserRegistered("u1", "a@b.c"))
await publisher.emit(UserRegistered("u1", "a@b.c"), after=TransactionPhase.COMMIT)

# Tests
with bus.recording() as rec:
    ...
    await bus.drain()
rec.of(UserRegistered); rec.handler_calls(Mailer.welcome)
with bus.disabled(Mailer.welcome): ...

# Optional tuning
@module(imports=[EventsModule.for_root(max_depth=16, drain_timeout=None)])
class AppModule: ...
```

## Logging

```python
from lauren.logging import default_logger, ConsoleLogger, JsonLogger, LogLevel

app = LaurenFactory.create(AppModule, logger=default_logger())   # TTY-aware
app = LaurenFactory.create(AppModule, logger=ConsoleLogger(level="DEBUG"))
app = LaurenFactory.create(AppModule, logger=JsonLogger(level=LogLevel.INFO))
```

Env vars: `LAUREN_LOG_LEVEL` (`DEBUG`/`VERBOSE`/`INFO`/`WARN`/`ERROR`), `LAUREN_LOG_FORMAT` (`console`/`json`).

## Graceful shutdown

```python
@app.on_shutdown
async def flush() -> None:
    await metrics.flush()

from lauren.signals import install_signal_handlers, wait_for_shutdown

event = install_signal_handlers(app, drain_timeout=30)
await wait_for_shutdown(event)
```

Phases: drain → `on_shutdown` callbacks (LIFO) → `@pre_destruct` hooks (reverse topo) → goodbye. Idempotent.

## Contexts & commands

<!-- docs-contract: fragment -->
```python
from lauren import LaurenFactory, injectable
from lauren.commands import CommandContext, command

async with LaurenFactory.create_context(AppModule) as ctx:   # startup / shutdown, no HTTP
    svc = ctx.get(UserService)                                # constructed singleton
    async with ctx.scope("job") as scope:                     # request scope without a request
        db = await scope.resolve(DbSession)

@injectable()
class Seed:
    @command("db:seed")
    async def seed(self, ctx: CommandContext, *, count: int = 50) -> int:
        ctx.echo(f"seeded {count}")
        return 0

result = await ctx.run_command("db:seed", "--count", "3")   # CommandResult(exit_code, value, stdout, stderr)
```

Shell: `python -m lauren exec app.main:AppModule db:seed --count 3`, `python -m lauren commands app.main:AppModule`, `python -m lauren console app.main:AppModule`. Exit codes: 0 ok, 1 error, 2 usage, 3 cannot start, 130/143 signal.

## Testing

```python
from lauren.testing import TestClient

c = TestClient(app)
r = c.get("/users/1", headers={"Authorization": "Bearer ..."})
assert r.status_code == 200
assert r.json()["id"] == 1
```

Methods: `get / post / put / patch / delete / options / head / request(...)`. `TestResponse`: `status_code`, `headers`, `body`, `text`, `json()`, `header(name)`, `headers_all(name)`.

## OpenAPI

```python
@get("/users/{id}", response_model=UserOut, operation_id="getUser",
     summary="Fetch a user", tags=["users"])
async def show(self, id: Path[int]) -> UserOut: ...

schema = app.openapi()      # OpenAPI 3.1 dict — feed to Swagger UI / ReDoc
```

## Manual container ops (mostly for tests)

```python
app.container.register(SomeClass)
app.container.compile()
inst = await app.container.resolve(SomeClass)
app.container.set_singleton(Clock, FakeClock())
app.container.has_provider(Clock)        # bool
app.container.get_provider(Clock)        # Provider metadata
```

## AI-readable docs

```python
from lauren import docs
print(docs.llms_full_txt())     # the complete reference — paste into your AI assistant's context
```

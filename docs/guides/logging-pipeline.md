# Logging Pipeline

> `LoggingModule` gives your services an injectable `LoggingService`: fields instead of
> formatted strings, context that follows a request, secret redaction, sampling, and backends
> for the console, files, Python's `logging` or structlog.

`lauren.logging` has two halves. Pick by who writes the line:

| | The framework logger | The logging pipeline (this page) |
|---|---|---|
| For | Lauren's own lines (startup, routes, requests, shutdown), and small services | your application's lines |
| Set up with | `LaurenFactory.create(logger=ConsoleLogger())` | `imports=[LoggingModule.for_root(config)]` |
| You inject | `Logger` | `LoggingService` |
| One line is a | `LogRecord` | `LogEvent` |
| Guide | [Logging in Production](logging.md) | here |

They work side by side and share `LogLevel`. The framework does not write its own lines through
the pipeline. The pipeline is part of `pip install lauren`; its modules load when you first use
one of the names below.

Every Python block on this page runs as written, in order.

## Choose a configuration

`LoggingConfig` has three presets:

<!-- docs-contract: run -->
```python
from lauren.logging import ConsoleBackend, LoggingConfig, QueueBackend

# ConsoleBackend at DEBUG, coloured on a terminal.
development = LoggingConfig.for_development()

# Your backend at INFO, with ContextvarsProcessor() and RedactSecrets().
production = LoggingConfig.for_production(QueueBackend(ConsoleBackend()))

# (config, InMemoryBackend) at DEBUG; errors inside logging are raised.
testing, captured = LoggingConfig.for_testing()
```

Or spell it out:

<!-- docs-contract: run -->
```python
from lauren.logging import ContextvarsProcessor, RedactSecrets, StdlibBackend

config = LoggingConfig(
    backend=StdlibBackend(format="json"),
    level="INFO",
    processors=[ContextvarsProcessor(), RedactSecrets()],
    global_tags={"service": "billing", "env": "production"},
)
```

## Inject the logger

<!-- docs-contract: run -->
```python
from lauren import LaurenFactory, injectable, module
from lauren.logging import LoggingModule, LoggingService


@injectable()
class BillingService:
    def __init__(self, log: LoggingService) -> None:
        self.log = log.getChild("billing").bind(component="billing")

    def charge(self, customer: int) -> None:
        try:
            raise TimeoutError("gateway")
        except TimeoutError:
            self.log.exception("charge failed", customer=customer)


@module(imports=[LoggingModule.for_root(config)], providers=[BillingService])
class AppModule:
    pass


app = LaurenFactory.create(AppModule)
```

Keyword arguments become fields. `message` and, for `error()` and `critical()`, `exc` are
parameter names, so they cannot be used as field names.

## Build the configuration from settings

Use `for_root_async()` when the configuration depends on other providers. `injects` lists
the factory's parameters in order, `imports` the modules that export them.

<!-- docs-contract: run -->
```python
from lauren import injectable, module
from lauren.logging import LoggingConfig, LoggingModule, StdlibBackend


@injectable()
class Settings:
    def __init__(self) -> None:
        self.log_level = "INFO"


@module(providers=[Settings], exports=[Settings])
class CoreModule:
    pass


async def make_config(settings: Settings) -> LoggingConfig:
    return LoggingConfig(backend=StdlibBackend(), level=settings.log_level)


LogModule = LoggingModule.for_root_async(
    make_config, injects=[Settings], imports=[CoreModule]
)
```

To inject the service everywhere without importing the module each time, pass
`is_global=True` to `for_root()` or `for_root_async()`.

## Test what was logged

<!-- docs-contract: run -->
```python
from lauren.logging import LoggingConfig, LoggingService

config, captured = LoggingConfig.for_testing()
LoggingService(config).info("item created", name="widget")

assert captured.messages() == ["item created"]
assert captured.find("created")[0].extra == {"name": "widget"}
```

## Shut down

The service flushes its backend when the application shuts down, so records waiting in a
`QueueBackend` are written. It does not close the backend, because several applications in
one process may share it; call `LoggingService.close()` (or the backend's own `close()`)
if you need the file handle or the thread released.

## Backends

A backend writes a `LogEvent` somewhere.

| Backend | Writes | Notes |
|---|---|---|
| `ConsoleBackend` | one readable line to a stream | coloured on a terminal, `stderr` by default |
| `StdlibBackend` | to Python's `logging` | `format="text"` or `"json"` |
| `StructlogBackend` | to `structlog` | `pip install "lauren[structlog]"` |
| `FileBackend` | one JSON object per line | append mode |
| `RotatingFileBackend` | the same, rotated by size | `max_bytes=10 MiB`, `backups=5` |
| `FanOutBackend` | to several backends | a failing one does not affect the others |
| `QueueBackend` | to another backend, from a thread | for slow destinations |
| `InMemoryBackend` | to a list | for tests; grows without limit |
| `NullBackend` | nowhere | |

<!-- docs-contract: fragment -->
```python
from lauren.logging import (
    ConsoleBackend,
    FanOutBackend,
    QueueBackend,
    RotatingFileBackend,
)

backend = FanOutBackend(
    [
        ConsoleBackend(),
        QueueBackend(RotatingFileBackend("logs/app.log", max_bytes=50_000_000)),
    ]
)
```

### Blocking

Every backend except `QueueBackend` writes before `emit` returns, and a handler that is a
coroutine calls it on the event loop. That is fine for a terminal or a local disk under
moderate load. Put anything slower (a network call, a busy disk) behind a `QueueBackend`.

### QueueBackend

- **Overflow.** At most `max_queue` records (10,000) wait. When the queue is full, the new
  record is dropped, `backend.dropped` is incremented, and one warning goes to stderr.
  `drop_on_full=False` waits instead, up to `put_timeout` seconds; that blocks the event
  loop, so it suits batch jobs, not request handlers.
- **Shutdown.** The queue is flushed when the application shuts down, and drained for up
  to five seconds when the interpreter exits. `close()` drains, stops the thread and closes
  the wrapped backend. Records still unwritten are counted in `dropped`.
- **Snapshots.** Dicts, lists, tuples and sets are copied when you log them, so changing
  one afterwards does not change the line. Other objects are not copied.
- **Forking servers.** A worker forked after the backend was created starts its own thread
  and queue on its first record.

### Files

The file backends always write valid JSON: `NaN` becomes a string, a circular reference and
an object whose `str()` fails become placeholders. A field that collides with `ts`,
`level`, `logger`, `message` or `exception` is written as `extra_<name>`.

Give every process its own `RotatingFileBackend` path: two processes rotating one file
rename it under each other. With `logrotate`, use `copytruncate`, because the backends keep
the file open.

### StdlibBackend

If the named logger, or a parent of it below the root, already has a handler, that handler
receives the records. Otherwise the backend attaches one of its own to `stream`. Passing
`stream=` always attaches one, and `attach_default_handler=False` never does. The default
logger name is `lauren`, which a few framework warnings also use, so they appear there too.
Change it with `LoggingConfig(name=...)`.

Two `StdlibBackend`s do not write each other's records, and `close()` detaches the
handlers a backend attached.

### StructlogBackend

An application that has already called `structlog.configure()` keeps its configuration.
Otherwise the backend installs a JSON pipeline on the first record. Pass `processors=` to
install your own, or `configure=False` to never configure anything.

### Safe text output

`ConsoleBackend` and `StdlibBackend(format="text")` escape control characters in messages,
keys and values, so a value containing a newline or a terminal escape sequence stays on
its line. Tracebacks are indented for the same reason.

### Your own backend

Any object with `emit(record)` works. It may be called from several threads.

<!-- docs-contract: run -->
```python
from lauren.logging import LoggingConfig, LogEvent


class PrintBackend:
    def emit(self, record: LogEvent) -> None:
        print(record.level.name, record.message, record.extra)

    def flush(self) -> None:
        """Optional: called when the application shuts down."""

    def close(self) -> None:
        """Optional: called by LoggingService.close() and by wrapping backends."""


config = LoggingConfig(backend=PrintBackend())
```

Prefer `record.exception` to `record.exc_info` when you write an exception: after redaction
only the former is left.

## Context binding

Bind a value once and every line logged by the current task carries it, provided the
configuration has a `ContextvarsProcessor`.

<!-- docs-contract: run -->
```python
from lauren.logging import bind_context, clear_context, get_context, scope

bind_context(tenant="acme", user_id=42)
assert get_context() == {"tenant": "acme", "user_id": 42}

with scope(operation="charge"):  # an ordinary `with`, also inside a coroutine
    assert get_context()["operation"] == "charge"
assert "operation" not in get_context()

clear_context()
assert get_context() == {}
```

`bind_context()` returns a token; `reset_context(token)` undoes that one binding.

### How long a binding lasts

A binding made while a request is served belongs to that
request. It stays visible through the handler, a streamed response body and the request's
background tasks, and is gone afterwards. You do not have to clear anything.

| Where you bind | Visible in | Until |
|---|---|---|
| a request (middleware, guard, handler) | the rest of the request, its stream and background tasks | the request ends |
| a background task | that task | the task ends |
| outside a request | the current task and tasks it starts | it is reset or cleared |

`contextvars` rules apply: a sync handler runs in a worker thread with a copy of the
context, so what it binds is visible inside it but not to the middleware around it. The
same is true for `asyncio.create_task()`.

### What the processor adds

`ContextvarsProcessor` also adds what the [request context](observability.md) knows:

| Field | Value |
|---|---|
| `request_id` | the framework's request id |
| `route` | the route template, such as `/users/{id}` |
| `trace_id` | from an inbound W3C `traceparent` header |

This works for WebSocket gateways and jobs too, without any middleware. Turn it off with
`ContextvarsProcessor(request_context=False)`.

Fields already on the record (global tags, `bind()` tags, the call's own arguments) win over
bindings, and bindings win over the request context.

## Processors

A processor is a callable that receives a `LogEvent` and returns a record, or `None` to
drop it. They run in order, between the level filter and the backend.

| Processor | Does |
|---|---|
| `ContextvarsProcessor` | adds the [bound context](#context-binding) and the request's id, route and trace id |
| `RedactSecrets` | masks credentials |
| `Sampler` | keeps every `rate`-th record below `threshold` (`WARN`) |
| `RateLimit` | limits repeats of one message with a token bucket |
| `TimestampProcessor` | writes the timestamp to a field (`@timestamp`) |
| `OpenTelemetryProcessor` | adds the active span's trace and span ids (`pip install "lauren[otel]"`) |

### Order matters

<!-- docs-contract: run -->
```python
from lauren.logging import (
    ConsoleBackend,
    ContextvarsProcessor,
    LoggingConfig,
    RateLimit,
    RedactSecrets,
)

config = LoggingConfig(
    backend=ConsoleBackend(),
    processors=[
        RateLimit(burst=20, per_second=5),  # first: a dropped record costs nothing
        ContextvarsProcessor(),
        RedactSecrets(),  # last: it only cleans what is already on the record
    ],
)
```

`RedactSecrets` **must come after** every processor that adds fields. Placed before
`ContextvarsProcessor`, it never sees the bound values.

`OpenTelemetryProcessor()` goes after `ContextvarsProcessor()`: its trace id then replaces the
inbound one. Creating it without `opentelemetry-api` installed raises an
`ImportError` that names the extra.

### RedactSecrets

It masks:

- the value of any field, at any depth, whose name ends in a credential word: `password`,
  `secret`, `token`, `api_key`, `authorization`, `cookie`, `session_id`, `private_key`,
  `credit_card` and so on, with any prefix (`db_password`, `X-Api-Key`);
- the value of a `(name, value)` tuple with such a name, the shape of raw headers;
- in the message, in string values, and in exception messages and tracebacks: bearer and
  basic credentials, JWTs, `token=...`-style parameters, the password in a URL, and card
  numbers.

<!-- docs-contract: run -->
```python
from lauren.logging import LogLevel, LogEvent, RedactSecrets

record = LogEvent(
    level=LogLevel.INFO,
    message="callback",
    logger_name="demo",
    extra={
        "url": "/callback?code=1&access_token=abc",
        "headers": {"X-Api-Key": "abc", "accept": "*/*"},
    },
)
assert RedactSecrets()(record).extra == {
    "url": "/callback?code=1&access_token=[REDACTED]",
    "headers": {"X-Api-Key": "[REDACTED]", "accept": "*/*"},
}
```

A numeric id that happens to look like a card number is masked as well, and so is a field
such as `next_page_token`. `key_patterns=` and `message_patterns=` replace the defaults;
`scrub_values=False` limits the text patterns to the message.

This is a safety net. It cannot recognise a secret with neither a telling name nor a
telling shape, so do not log credentials on purpose.

If `RedactSecrets` itself fails, the record is replaced by a placeholder rather than
written unredacted. Give your own processor a class attribute `fail_closed = True` for the
same treatment; any other processor that fails is skipped.

### Your own processor

<!-- docs-contract: run -->
```python
from lauren.logging import LogEvent


def drop_health_checks(record: LogEvent) -> LogEvent | None:
    if record.extra.get("path") == "/health":
        return None
    return record


def add_region(record: LogEvent) -> LogEvent | None:
    return record.evolve(extra={**record.extra, "region": "eu-west-1"})
```

Records are immutable: return a changed copy with `evolve()`.

## Request logging

`request_logging()` returns a middleware class that gives each request an id and logs one
summary line for it.

<!-- docs-contract: run -->
```python
from lauren import LaurenFactory, controller, get, module
from lauren.testing import TestClient
from lauren.logging import ContextvarsProcessor, LoggingConfig, LoggingModule, request_logging

config, captured = LoggingConfig.for_testing(processors=[ContextvarsProcessor()])


@controller("/ping")
class PingController:
    @get("/")
    async def ping(self) -> dict:
        return {"ok": True}


@module(imports=[LoggingModule.for_root(config)], controllers=[PingController])
class AppModule:
    pass


app = LaurenFactory.create(AppModule, global_middlewares=[request_logging()])

response = TestClient(app).get("/ping/", headers={"x-request-id": "abc-123"})
assert response.header("x-request-id") == "abc-123"

[line] = captured.records
assert line.message == "request"
assert line.extra["method"] == "GET"
assert line.extra["status"] == 200
assert line.extra["request_id"] == "abc-123"
```

The application must import a `LoggingModule`; without one it fails to start.

### The summary line

| Field | Meaning |
|---|---|
| `method`, `path` | from the request; the query string is not logged |
| `route` | the route template |
| `status` | the response status, or 500 when the handler raised |
| `duration_ms` | up to the response, or to the end of a streamed body |
| `streamed`, `completed` | only for streamed bodies; `completed` is `false` when it stopped early |
| `error` | the exception type when a streamed body failed (logged at ERROR) |
| `cancelled` | `true`, with status 499, when the request was cancelled before a response existed |

For a streamed response, server-sent events included, the line is written when the stream
ends. File responses are logged when they are ready, because the server may send the file
itself.

### The request id

The inbound header is used when it is 1 to 128 characters of `[A-Za-z0-9._:-]`; any other
value is replaced, because the id ends up in logs and in a response header. The
id becomes the framework's `current_context().request_id`, so the framework's own log lines
carry the same one. It is echoed on the response, set on
`request.state.request_id`, and bound for `ContextvarsProcessor`.

Clients can choose the id they send. Do not use it for anything but correlation, or pass
`trust_inbound=False` to always make a new one. Behind
[`request_id()`](middlewares.md#request-id), the id that one chose is kept.

### Options

<!-- docs-contract: run -->
```python
from lauren.logging import LogLevel

middleware = request_logging(
    header_name="x-request-id",
    state_attr="request_id",
    trust_inbound=True,
    log_summary=True,
    summary_level_2xx=LogLevel.INFO,
    summary_level_4xx=LogLevel.WARN,
    summary_level_5xx=LogLevel.ERROR,
    extra_extractor=lambda request, response, seconds: {
        "tenant": request.headers.get("x-tenant"),
    },
)
```

`generator=` makes new ids for this middleware. `ObservabilityConfig(request_id_factory=...)`
does so for the whole application, WebSocket connections included.

To leave health checks out of the log, drop them in a
[processor](#your-own-processor).

## See also

- [Logging reference](../reference/logging.md)
- [Logging in Production](logging.md): the framework logger
- [Request Context & Observability](observability.md)
- [Built-in Middlewares](middlewares.md)

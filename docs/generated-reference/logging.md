# Logging

The framework loggers and the logging pipeline for application code.

## Levels

### `LogLevel`

```python
class LogLevel
```

Log severity. Values chosen to match Python's ``logging`` levels.

#### `LogLevel.parse`

```python
def parse(cls, value: 'str | int | LogLevel') -> 'LogLevel'
```

A level from an enum member, a number or a case-insensitive name.

Anything unknown is ``INFO``: the value often comes from an environment
variable, and a typo there must not silence the application.

## Framework loggers

### `Logger`

```python
class Logger
```

Structural interface for lauren loggers.

Implementations only need to expose :meth:`log_record` (or the sugar
wrappers below) and :attr:`level`.

#### `Logger.log_record`

```python
def log_record(self, record: LogRecord) -> None
```

#### `Logger.log`

```python
def log(self, message: str, context: str = '', extra: Any = {}) -> None
```

#### `Logger.info`

```python
def info(self, message: str, context: str = '', extra: Any = {}) -> None
```

#### `Logger.debug`

```python
def debug(self, message: str, context: str = '', extra: Any = {}) -> None
```

#### `Logger.verbose`

```python
def verbose(self, message: str, context: str = '', extra: Any = {}) -> None
```

#### `Logger.warn`

```python
def warn(self, message: str, context: str = '', extra: Any = {}) -> None
```

#### `Logger.warning`

```python
def warning(self, message: str, context: str = '', extra: Any = {}) -> None
```

#### `Logger.error`

```python
def error(self, message: str, context: str = '', extra: Any = {}) -> None
```

### `LogRecord`

```python
class LogRecord(level: LogLevel, message: str, context: str = '', timestamp: datetime = (lambda: datetime.now(timezone.utc))(), extra: dict[str, Any] = dict(), pid: int = os.getpid())
```

A single log event. Passed to :class:`Logger` implementations.

### `ConsoleLogger`

```python
class ConsoleLogger(level: 'str | int | LogLevel' = LogLevel.INFO, stream: TextIO | None = None, use_colour: bool | None = None, name: str = 'Lauren', show_pid: bool = False)
```

Human-readable logger with optional ANSI colour.

Output format::

    [Lauren] 18:22:01.123  INFO  [RouterExplorer] Mapped {GET /users}

Colours auto-enable only when the destination stream is a TTY; override
with ``use_colour=True/False`` to force a choice.

#### `ConsoleLogger.log_record`

```python
def log_record(self, record: LogRecord) -> None
```

### `JsonLogger`

```python
class JsonLogger(level: 'str | int | LogLevel' = LogLevel.INFO, stream: TextIO | None = None, name: str = 'Lauren')
```

One JSON object per line, for production log aggregators.

Schema::

    {
      "ts": "2026-04-24T18:22:01.123456+00:00",
      "level": "info",
      "logger": "Lauren",
      "context": "RouterExplorer",
      "message": "Mapped route",
      "pid": 12345,
      "method": "GET",
      "path": "/users"
    }

``extra`` keys are merged into the top-level object so log processors
can index them directly.

#### `JsonLogger.log_record`

```python
def log_record(self, record: LogRecord) -> None
```

### `NullLogger`

```python
class NullLogger(level: 'str | int | LogLevel' = LogLevel.SILENT)
```

Discards everything. Use in tests or when lauren must stay quiet.

#### `NullLogger.log_record`

```python
def log_record(self, record: LogRecord) -> None
```

### `InMemoryLogger`

```python
class InMemoryLogger(level: 'str | int | LogLevel' = LogLevel.DEBUG)
```

Collects records in a list for unit tests.

#### `InMemoryLogger.log_record`

```python
def log_record(self, record: LogRecord) -> None
```

#### `InMemoryLogger.messages`

```python
def messages(self, level: LogLevel | None = None) -> list[str]
```

#### `InMemoryLogger.contexts`

```python
def contexts(self) -> list[str]
```

#### `InMemoryLogger.clear`

```python
def clear(self) -> None
```

### `default_logger`

```python
def default_logger(level: 'str | int | LogLevel' = LogLevel.INFO, format: str = 'auto', stream: TextIO | None = None, name: str = 'Lauren') -> Logger
```

Return a logger pre-configured from ``format``.

* ``format="console"`` → coloured :class:`ConsoleLogger`.
* ``format="json"`` → structured :class:`JsonLogger`.
* ``format="silent"`` → :class:`NullLogger`.
* ``format="auto"`` (default) → console if stdout is a TTY or the
  ``LAUREN_LOG_FORMAT`` env var is unset; otherwise JSON. Also honours
  the ``LAUREN_LOG_LEVEL`` env var.

## Logging pipeline

### `LoggingModule`

```python
class LoggingModule
```

Provides :class:`LoggingService`; import what ``for_root`` returns, not this class.

Example::

    LogModule = LoggingModule.for_root(
        LoggingConfig(
            level="INFO",
            backend=StdlibBackend(format="json"),
            global_tags={"service": "billing"},
        )
    )

    @module(imports=[LogModule], controllers=[BillingController])
    class AppModule: ...

The configuration itself is reachable as ``LoggingService.config``.

#### `LoggingModule.for_root`

```python
def for_root(cls, options: Any = None, is_global: bool = False) -> type
```

Return the module that provides a service configured with ``options``.

``options`` is a :class:`LoggingConfig`. ``is_global=True`` lets every module
inject the service without importing this one.

#### `LoggingModule.for_root_async`

```python
def for_root_async(cls, factory: Callable[..., Any] | None = None, use_factory: Callable[..., Any] | None = None, injects: Iterable[Any] = (), imports: Iterable[Any] = (), is_global: bool = False) -> type
```

Build the configuration at startup from injected dependencies.

``factory`` (or ``use_factory=``, the name every configurable module accepts) is
called with the providers named in ``injects``, in that order, and returns a
:class:`LoggingConfig`; it may be ``async``. ``imports`` lists the modules that
export those providers::

    def make_config(settings: Settings) -> LoggingConfig:
        return LoggingConfig(level=settings.log_level, backend=StdlibBackend())

    LogModule = LoggingModule.for_root_async(
        make_config, injects=[Settings], imports=[CoreModule]
    )

### `LoggingConfig`

```python
class LoggingConfig(backend: Backend, level: LogLevel | str | int = LogLevel.INFO, global_tags: dict[str, Any] = ..., processors: Sequence[Processor] = ..., propagate_uncaught: bool = True, name: str = 'lauren')
```

Immutable logging configuration.

Attributes:
    backend: The :class:`Backend` implementation that actually writes
        log records. Required — there is no implicit default,
        because choosing the right backend is an explicit decision
        (stdlib for simple apps, structlog for production, etc.).
    level: Minimum severity that will be emitted. Records below
        this threshold are dropped before they reach the backend.
        Accepts a :class:`LogLevel`, a string (``"INFO"``,
        ``"DEBUG"``, …) or an integer.
    global_tags: Key/value pairs merged into every log record's
        ``extra`` dictionary. Typical use: ``{"service": "api",
        "env": "production", "version": "1.4.2"}`` so a single
        log aggregator can split records across deployments.
    processors: Sequence of :class:`Processor` callables applied
        in order between the service and the backend. Each
        processor may transform the record (returning a new one
        via ``record.evolve(...)``) or drop it (returning
        ``None``). Built-in processors live in
        :mod:`lauren.logging.processors` —
        :class:`ContextvarsProcessor`, :class:`RedactSecrets`,
        :class:`Sampler`, :class:`RateLimit`,
        :class:`OpenTelemetryProcessor`,
        :class:`TimestampProcessor`. Order matters: put
        :class:`RedactSecrets` after every processor that adds
        fields (:class:`ContextvarsProcessor` in particular), or
        what they add is never redacted. Put sampling and rate
        limiting first, so dropped records cost nothing.
    propagate_uncaught: If ``True`` (default), an exception raised
        by a processor or the backend is reported on ``stderr``
        and *not* re-raised: logging failures must not crash request
        handling. ``False`` re-raises it, which is what tests
        want. (The name reads the other way round; it is kept for
        compatibility.)
    name: Logical logger name. Surfaces in the backend output
        (``"%(name)s"`` for stdlib, ``logger`` field for structlog).
        Defaults to ``"lauren"``.

#### `LoggingConfig.for_development`

```python
def for_development(cls, level: LogLevel | str | int = LogLevel.DEBUG, processors: Sequence[Processor] = (), global_tags: dict[str, Any] | None = None, name: str = 'lauren') -> LoggingConfig
```

A :class:`ConsoleBackend` at ``DEBUG``, coloured on a terminal.

#### `LoggingConfig.for_production`

```python
def for_production(cls, backend: Backend, level: LogLevel | str | int = LogLevel.INFO, processors: Sequence[Processor] | None = None, global_tags: dict[str, Any] | None = None, name: str = 'lauren') -> LoggingConfig
```

Your ``backend`` at ``INFO``; logging failures never reach a request.

Without ``processors`` the pipeline is ``ContextvarsProcessor()`` then
``RedactSecrets()``. Passing ``processors`` replaces it, redaction
included.

#### `LoggingConfig.for_testing`

```python
def for_testing(cls, level: LogLevel | str | int = LogLevel.DEBUG, processors: Sequence[Processor] = (), global_tags: dict[str, Any] | None = None, name: str = 'lauren') -> tuple[LoggingConfig, InMemoryBackend]
```

``(config, backend)``: records are captured, logging failures raise.

### `LoggingService`

```python
class LoggingService(config: LoggingConfig)
```

Singleton injectable that fans out log events to the configured backend.

The class is created exactly once per application by lauren's DI
container; constructor parameters resolve through DI just like
any other singleton. The service must therefore depend only on
other singletons — typically just :class:`LoggingConfig`.

.. note::
    Per-request context (a request id, the authenticated user)
    should ride on top of this singleton via :meth:`bind` (returns
    a new :class:`BoundLogger`) **or** via the contextvars-based
    :func:`lauren.logging.bind_context` paired with the
    :class:`ContextvarsProcessor`. The first is explicit and
    local; the second is transparent and global to the async
    task. Both ride on top of the same singleton without racing.

#### `LoggingService.flush`

```python
def flush(self) -> None
```

Push buffered records to their destination.

Called for you when the application shuts down. May block (a
:class:`~lauren.logging.QueueBackend` waits up to five seconds for its
queue to drain), so do not call it from a coroutine.

#### `LoggingService.close`

```python
def close(self) -> None
```

Flush and release the backend (file handles, the queue's thread).

Not called automatically: a backend may be shared by several apps in
one process. Records logged afterwards are discarded.

#### `LoggingService.is_enabled`

```python
def is_enabled(self, level: LogLevel) -> bool
```

``True`` iff a record at ``level`` would actually be emitted.

Useful for callers that want to skip expensive payload-building
when the log line would be dropped by the level filter anyway::

    if log.is_enabled(LogLevel.DEBUG):
        log.debug("graph", payload=expensive_dump())

#### `LoggingService.bind`

```python
def bind(self, tags: Any = {}) -> BoundLogger
```

Return a child logger that adds ``tags`` to every record.

The returned object exposes the same surface as the service.
Bindings stack: ``log.bind(req=1).bind(user=2)`` produces a
logger that emits both ``req=1`` and ``user=2``.

#### `LoggingService.getChild`

```python
def getChild(self, suffix: str) -> BoundLogger
```

Return a child logger with a derived ``logger_name``.

Mirrors :meth:`logging.Logger.getChild`. Records emitted
through the child carry ``"<parent>.<suffix>"`` as their
``logger_name``. Useful for per-component tagging without
rebinding the logger every call::

    self.log = log.getChild("billing")
    self.log.info("charged")          # logger=lauren.billing

The child is itself a :class:`BoundLogger` so all of
:meth:`bind` / :meth:`info` / :meth:`exception` work on it.

#### `LoggingService.debug`

```python
def debug(self, message: str, extra: Any = {}) -> None
```

#### `LoggingService.verbose`

```python
def verbose(self, message: str, extra: Any = {}) -> None
```

#### `LoggingService.info`

```python
def info(self, message: str, extra: Any = {}) -> None
```

#### `LoggingService.warn`

```python
def warn(self, message: str, extra: Any = {}) -> None
```

#### `LoggingService.error`

```python
def error(self, message: str, exc: BaseException | None = None, extra: Any = {}) -> None
```

#### `LoggingService.critical`

```python
def critical(self, message: str, exc: BaseException | None = None, extra: Any = {}) -> None
```

#### `LoggingService.exception`

```python
def exception(self, message: str, extra: Any = {}) -> None
```

Log at ``ERROR`` and auto-attach the *current* exception.

Equivalent to :func:`logging.Logger.exception`. Call from
inside an ``except:`` block; ``sys.exc_info()`` is grabbed
automatically::

    try:
        charge()
    except StripeError:
        log.exception("charge failed", customer=42)

If called outside an ``except:`` (i.e. there is no live
exception), the call degrades to a regular ``error`` with no
``exc`` attached.

### `BoundLogger`

```python
class BoundLogger(_owner: LoggingService, _tags: dict[str, Any], _name: str)
```

Service view that adds a fixed set of tags to every record.

Returned by :meth:`LoggingService.bind` and
:meth:`LoggingService.getChild`. Has no DI presence — it's a
plain object that delegates back to its owning service. Stacking
``.bind`` calls produces nested objects whose ``_tags`` are merged
on each emission, so accumulated bindings are O(depth) per call;
typical depth is 1 or 2.

#### `BoundLogger.is_enabled`

```python
def is_enabled(self, level: LogLevel) -> bool
```

#### `BoundLogger.bind`

```python
def bind(self, tags: Any = {}) -> BoundLogger
```

#### `BoundLogger.getChild`

```python
def getChild(self, suffix: str) -> BoundLogger
```

#### `BoundLogger.debug`

```python
def debug(self, message: str, extra: Any = {}) -> None
```

#### `BoundLogger.verbose`

```python
def verbose(self, message: str, extra: Any = {}) -> None
```

#### `BoundLogger.info`

```python
def info(self, message: str, extra: Any = {}) -> None
```

#### `BoundLogger.warn`

```python
def warn(self, message: str, extra: Any = {}) -> None
```

#### `BoundLogger.error`

```python
def error(self, message: str, exc: BaseException | None = None, extra: Any = {}) -> None
```

#### `BoundLogger.critical`

```python
def critical(self, message: str, exc: BaseException | None = None, extra: Any = {}) -> None
```

#### `BoundLogger.exception`

```python
def exception(self, message: str, extra: Any = {}) -> None
```

### `request_logging`

```python
def request_logging(header_name: str = 'x-request-id', state_attr: str = 'request_id', generator: Callable[[], str] | None = None, trust_inbound: bool = True, log_summary: bool = True, summary_level_2xx: LogLevel = LogLevel.INFO, summary_level_4xx: LogLevel = LogLevel.WARN, summary_level_5xx: LogLevel = LogLevel.ERROR, extra_extractor: Callable[[Any, Any, float], dict[str, Any]] | None = None) -> type
```

Build a configured request-logging middleware class.

Parameters
----------
header_name:
    HTTP header read from the incoming request and written on
    the outgoing response. Default ``x-request-id``.
state_attr:
    Attribute name to set on ``request.state``, and the key the id
    is logged under. Default ``request_id``.
generator:
    Callable returning a fresh request id when there is no usable
    inbound one. By default the framework's request id is used: a
    32-char UUIDv4 hex, unless
    ``ObservabilityConfig(request_id_factory=...)`` says otherwise.
trust_inbound:
    When ``True`` (default), use the inbound header's value when it is
    1 to 128 characters of ``[A-Za-z0-9._:-]``; anything else is
    replaced. Set ``False`` to never use the client's value. An id that
    a middleware further out (``request_id()``) already chose is kept.
log_summary:
    When ``True`` (default), emit one log line per request, when the
    response is ready or, for a streamed one, when the stream ends.
summary_level_2xx / summary_level_4xx / summary_level_5xx:
    Severity used for the summary line based on response status.
    Defaults: INFO / WARN / ERROR.
extra_extractor:
    Optional callable ``(request, response, duration_seconds) ->
    dict``. The returned mapping is merged into the summary log
    line's extras. Use this for tenant ids, user ids, etc.
    ``response`` is ``None`` when the request failed. An error raised
    here is reported as ``extra_error=True``.

### `LogEvent`

```python
class LogEvent(level: LogLevel, message: str, logger_name: str, timestamp: datetime = (lambda: datetime.now(UTC))(), extra: dict[str, Any] = dict(), exc_info: BaseException | None = None, exception: ExceptionInfo | None = None, trace_id: str | None = None, span_id: str | None = None)
```

One log event passed from :class:`LoggingService` to a backend.

Backends may freely ignore fields they don't care about; the
structure is the *superset* of useful information. ``extra`` is the
user's free-form payload (already merged with the config's
``global_tags`` and any contextual tags from ``service.bind(...)``).

The record is *immutable* — processors return a new record via
:meth:`evolve` rather than mutating in place. This keeps the
pipeline reasoning simple: at any point you can inspect a record
and know nothing else can change underneath you.

#### `LogEvent.evolve`

```python
def evolve(self, changes: Any = {}) -> LogEvent
```

Return a copy with ``changes`` applied.

Tiny convenience wrapper around :func:`dataclasses.replace`
that processors and middleware use to patch records in flight.
Keeping the method here means callers don't have to import
``dataclasses`` themselves and get the right type hint back.

### `ExceptionInfo`

```python
class ExceptionInfo(type: str, message: str, traceback: str, cause: BaseException | None = None)
```

Structured representation of an exception for log aggregators.

Backends that emit JSON benefit from a stable shape they can index
on (``error.type``, ``error.message``, ``error.traceback``)
independent of the original exception object's identity. This
record carries the three fields virtually every aggregator wants
plus the live exception (``cause``) for backends that prefer the
raw object.

#### `ExceptionInfo.from_exception`

```python
def from_exception(cls, exc: BaseException) -> ExceptionInfo
```

Build a serialisable record from a live exception.

``traceback.format_exception`` walks the chained ``__cause__``
and ``__context__`` for us, so the resulting string is the
same the Python interpreter would print on an unhandled error.
Never raises: an exception whose own ``__str__`` is broken still
produces a record.

#### `ExceptionInfo.to_dict`

```python
def to_dict(self) -> dict[str, Any]
```

Render as a JSON-friendly dict (no live exception object).

## Context

### `bind_context`

```python
def bind_context(kwargs: Any = {}) -> contextvars.Token[Any]
```

Add ``kwargs`` to the current task's logging context.

Returns a :class:`contextvars.Token` that callers can pass to
:func:`reset_context` to undo this single binding while leaving
earlier bindings in place. For request-scoped middleware the
simpler :func:`clear_context` (or the :func:`scope` context
manager) is usually enough.

Example::

    async def handler(req):
        bind_context(request_id=req.headers["x-request-id"])
        await downstream()        # any log line in here picks it up

Bindings are *additive*: calling ``bind_context(a=1)`` and then
``bind_context(b=2)`` results in ``{a: 1, b: 2}``. Re-binding the
same key overwrites the previous value.

### `reset_context`

```python
def reset_context(token: contextvars.Token[Any]) -> None
```

Roll back the context to the state before ``token`` was created.

### `clear_context`

```python
def clear_context() -> None
```

Clear *all* bindings on the current task's context.

Idempotent — calling it on an already-empty context is a no-op.

### `get_context`

```python
def get_context() -> dict[str, Any]
```

Return a copy of the current task's logging context.

The returned dict is a shallow copy so callers cannot accidentally
mutate the contextvar's stored value.

### `scope`

```python
def scope(kwargs: Any = {}) -> Generator[None]
```

Bind ``kwargs`` for the duration of the ``with`` block.

Restores the previous context on exit, even if the block raised.
It is an ordinary (not async) context manager: write ``with``, also inside
a coroutine. For bindings that should last for the whole request, use
:func:`bind_context`.

Example::

    with scope(operation="charge", customer=42):
        log.info("starting")
        do_work()
        log.info("done")

## Backends

### `Backend`

```python
class Backend
```

Structural protocol every backend must satisfy.

Implementations only need to expose :meth:`emit`. The service is
in charge of level filtering and tag merging, so backends stay
minimal: take the record, write it.

Two methods are optional and called when present: ``flush()`` (when the
application shuts down) and ``close()`` (when a wrapping backend or
:meth:`LoggingService.close <lauren.logging.LoggingService.close>` closes).

#### `Backend.emit`

```python
def emit(self, record: LogEvent) -> None
```

### `ConsoleBackend`

```python
class ConsoleBackend(stream: TextIO | None = None, colour: bool | None = None, show_logger_name: bool = True, show_timestamp: bool = True)
```

Pretty-print log records to a stream.

Args:
    stream: Where to write. Default ``sys.stderr``.
    colour: Force-enable / disable ANSI colour. ``None`` (default)
        auto-detects via ``stream.isatty()``.
    show_logger_name: When ``True`` (default), include the logger
        name in each line. Set ``False`` for compact single-app
        output.
    show_timestamp: When ``True`` (default), prefix each line
        with the record's timestamp (``HH:MM:SS.mmm``). Set
        ``False`` if your log shipper adds its own.

#### `ConsoleBackend.emit`

```python
def emit(self, record: LogEvent) -> None
```

### `StdlibBackend`

```python
class StdlibBackend(format: str = 'text', stream: TextIO | None = None, attach_default_handler: bool = True)
```

Push records into a stdlib :class:`logging.Logger`.

Args:
    format: ``"text"`` (default) emits a one-line human-readable
        record; ``"json"`` emits a single JSON object per line.
        Both formats include the ``extra`` payload so structured
        tags survive into the logs.
    stream: File-like to write to. Defaults to ``sys.stderr`` to
        match stdlib's default and stay out of the way of
        application stdout.
    attach_default_handler: If ``True`` (default), and the named
        stdlib logger has no operator-installed handler, attach a
        :class:`~logging.StreamHandler` to ``stream`` with the chosen
        formatter. Set to ``False`` when the operator owns all
        handler configuration; ``stream`` and ``format`` then only
        matter for handlers without a formatter of their own.

#### `StdlibBackend.flush`

```python
def flush(self) -> None
```

Flush the handlers this backend attached.

#### `StdlibBackend.close`

```python
def close(self) -> None
```

Detach the handlers this backend attached. The stream stays open.

#### `StdlibBackend.emit`

```python
def emit(self, record: LogEvent) -> None
```

### `StructlogBackend`

```python
class StructlogBackend(configure: bool = True, processors: list[Any] | None = None, wrapper_class: Any = None)
```

Push records into a ``structlog`` logger.

Args:
    configure: When ``True`` (the default), call
        :func:`structlog.configure` once with a sensible default
        processor chain so the backend works out of the box. Set
        to ``False`` to defer all configuration to the caller —
        useful when the application already wires structlog at
        boot time and just wants this backend to call into it.
        An application that has already configured structlog is left
        alone either way, unless ``processors`` or ``wrapper_class``
        is given.
    processors: Custom processor list passed to
        :func:`structlog.configure` when ``configure=True``.
        Ignored when ``configure=False``.
    wrapper_class: Optional override for the bound-logger class.

#### `StructlogBackend.emit`

```python
def emit(self, record: LogEvent) -> None
```

### `FileBackend`

```python
class FileBackend(path: str | os.PathLike[str], encoding: str = 'utf-8', ensure_ascii: bool = False)
```

Append one JSON record per line to a file.

Args:
    path: Filesystem path. Parent directories are created if
        missing. The file is opened in append mode.
    encoding: Text encoding. Defaults to UTF-8.
    ensure_ascii: When ``True`` (default ``False``), non-ASCII
        characters in the JSON output are escaped — disable for
        human-readable Japanese / emoji output.

#### `FileBackend.emit`

```python
def emit(self, record: LogEvent) -> None
```

#### `FileBackend.close`

```python
def close(self) -> None
```

Flush and close the file handle. Idempotent.

### `RotatingFileBackend`

```python
class RotatingFileBackend(path: str | os.PathLike[str], max_bytes: int = 10 * 1024 * 1024, backups: int = 5, encoding: str = 'utf-8')
```

Append one JSON record per line, rotating on size threshold.

On each emit, if writing the new record would push the file past
``max_bytes``, the file is rolled: ``log`` becomes ``log.1``,
``log.1`` becomes ``log.2``, …, the oldest beyond ``backups`` is
deleted, and a fresh file is opened.

Args:
    path: Active log file path.
    max_bytes: Size threshold for rotation. Default 10 MiB.
    backups: Number of historic files to retain. Default 5.
    encoding: Text encoding. Defaults to UTF-8.

#### `RotatingFileBackend.emit`

```python
def emit(self, record: LogEvent) -> None
```

#### `RotatingFileBackend.close`

```python
def close(self) -> None
```

Flush and close. Idempotent.

### `FanOutBackend`

```python
class FanOutBackend(backends: Iterable[Backend], fail_silently: bool = True)
```

Emit each record to every wrapped backend.

Args:
    backends: Iterable of :class:`Backend` instances. At least
        one is required — calling ``FanOutBackend([])`` raises
        :class:`ValueError` because a sink with no children is
        usually a configuration mistake (the user almost
        certainly meant :class:`NullBackend`).
    fail_silently: When ``True`` (default), exceptions from a
        child backend are caught and reported to ``stderr`` so
        the rest of the fan-out continues. ``False`` re-raises
        the first failure — useful in tests that want to assert
        on the underlying error.

#### `FanOutBackend.emit`

```python
def emit(self, record: LogEvent) -> None
```

#### `FanOutBackend.flush`

```python
def flush(self) -> None
```

Flush every child that has a ``flush()``.

#### `FanOutBackend.close`

```python
def close(self) -> None
```

Close every child that has a ``close()``.

### `QueueBackend`

```python
class QueueBackend(wrapped: Backend, max_queue: int = 10000, drop_on_full: bool = True, put_timeout: float | None = None)
```

Non-blocking facade around another backend.

Args:
    wrapped: The real backend that receives records. May do
        blocking I/O — that's the whole point.
    max_queue: Maximum number of records buffered before
        :meth:`emit` either drops or blocks (depending on
        ``drop_on_full``). Default 10 000 — large enough that
        realistic bursts don't trip the limit, small enough
        that a hung downstream doesn't eat memory.
    drop_on_full: When ``True`` (default), records arriving on
        a full queue are discarded; a counter is incremented
        and the operator is warned once via stderr. ``False`` makes
        :meth:`emit` block instead.
    put_timeout: When ``drop_on_full`` is ``False``, how long
        :meth:`emit` waits for queue space before raising
        :class:`queue.Full`. ``None`` means unbounded.

#### `QueueBackend.emit`

```python
def emit(self, record: LogEvent) -> None
```

#### `QueueBackend.flush`

```python
def flush(self, timeout: float | None = 5.0) -> bool
```

Block until the queue is drained (or timeout elapses).

Returns ``True`` when every record queued so far was forwarded
within the timeout, ``False`` otherwise. ``None`` waits forever.

#### `QueueBackend.close`

```python
def close(self, drain_timeout: float | None = 5.0) -> None
```

Drain the queue, stop the thread and close the wrapped backend.

Idempotent. Records that could not be written within
``drain_timeout`` seconds are lost and added to :attr:`dropped`; the
wrapped backend is then left open, because the thread is still using it.

### `InMemoryBackend`

```python
class InMemoryBackend()
```

Captures records in memory. Use in tests.

Nothing is ever discarded, so memory grows with every record: do not use it
as the backend of a long-running service.

Records are appended in emission order. Helpers are provided for
the most common assertions (count by level, last message, find by
substring) so tests don't reinvent them in every fixture.

#### `InMemoryBackend.emit`

```python
def emit(self, record: LogEvent) -> None
```

#### `InMemoryBackend.messages`

```python
def messages(self, level: LogLevel | None = None) -> list[str]
```

#### `InMemoryBackend.find`

```python
def find(self, substring: str) -> list[LogEvent]
```

#### `InMemoryBackend.levels`

```python
def levels(self) -> list[LogLevel]
```

#### `InMemoryBackend.clear`

```python
def clear(self) -> None
```

### `NullBackend`

```python
class NullBackend
```

Discards every record. ``emit`` returns immediately.

#### `NullBackend.emit`

```python
def emit(self, record: LogEvent) -> None
```

## Processors

### `Processor`

```python
class Processor
```

Callable transformation between service and backend.

Returning ``None`` drops the event (the backend never sees it).
Returning a new :class:`~lauren.logging.LogEvent` (typically via
``evolve``) replaces it for downstream processors and the backend.

### `ContextvarsProcessor`

Merge the current task's contextvars bindings into ``record.extra``.

Fields already on the record win over bindings. That includes
``global_tags`` and ``bind()`` tags as well as per-call extras, so a binding
cannot replace a global tag of the same name.

The framework's own request context is merged too,
below the bindings: ``request_id``, the ``route`` template once routing has
run, and the ``trace_id`` of an inbound W3C ``traceparent``. Lines logged by
WebSocket gateways, jobs and background tasks are therefore correlated even
without the request-logging middleware.

Args:
    prefix: Optional prefix prepended to every merged key. Useful when
        you want to keep request-context fields visually distinct in the
        JSON output (e.g. ``ctx.request_id``).
    request_context: Set ``False`` to merge only what was bound with
        :func:`~lauren.logging.bind_context`.

### `RedactSecrets`

Processor that scrubs sensitive values from records.

Args:
    marker: String the redacted values are replaced with.
        Default: ``"[REDACTED]"``.
    key_patterns: Iterable of regex patterns matched (``fullmatch``)
        against keys in ``record.extra``. Matching keys' *values* are
        replaced with ``marker``. Replaces the defaults; pass ``[]`` to
        disable key-based redaction.
    message_patterns: Iterable of regex patterns applied to
        ``record.message`` and to other text (see ``scrub_values``). Each
        match is replaced with ``marker``, except for a group named
        ``keep``. Replaces the defaults; pass ``[]`` to disable text
        redaction.
    recurse: When ``True`` (default) nested dicts, lists, tuples and
        sets in ``extra`` are searched too.
    scrub_values: When ``True`` (default) the text patterns are also
        applied to the values in ``extra`` and to the exception message
        and traceback, not only to the message.

If this processor fails, the service withholds the record's content instead of
writing it unredacted.

### `Sampler`

Keep 1 in every ``rate`` records below ``threshold``.

Records *at or above* ``threshold`` (default ``WARN``) are always
kept — sampling errors would defeat the point of having them.
Records below the threshold are sampled deterministically: the Nth
matching record is kept; the others are dropped (return ``None``).

Args:
    rate: Sample 1 out of every ``rate`` matching records.
        ``rate=1`` keeps everything (no-op). Must be ``>= 1``.
    threshold: Records at this level or higher are *never* sampled
        and always kept. Default: :attr:`LogLevel.WARN`.

### `RateLimit`

Token-bucket rate-limit per ``(level, logger_name, message)`` triple.

Every distinct triple gets its own bucket of capacity
``burst``. Once the bucket is empty, further records are dropped
until tokens replenish at ``per_second``. The classic use case:
during an outage, a hot loop logs the same ERROR thousands of
times per second; this processor squashes the flood without
losing the signal that something is wrong.

The bucket cache is bounded — the LRU keeps at most
``cache_size`` distinct triples, so an attacker can't blow up
memory by varying the message.

Args:
    burst: Bucket capacity. Default 5 — enough to capture the
        initial flurry plus one repeat after refill.
    per_second: Refill rate (tokens / second). Default 1.0.
    cache_size: Maximum number of distinct buckets to track.
        Default 10 000.

### `TimestampProcessor`

Stamp ``record.extra[key]`` with the record's timestamp.

Args:
    key: Extras key to write to. Default ``"@timestamp"`` —
        matches Elastic Common Schema and many SIEM tools.
    format: ``"iso"`` (default) writes
        ``2026-04-25T12:34:56.789012+00:00``. ``"epoch"`` writes
        seconds-since-epoch as a float. ``"epoch_ms"`` writes
        milliseconds as an integer.
    utc: When ``True`` (default) timestamps are converted to UTC
        before formatting. Setting to ``False`` preserves the
        original timezone — useful in tests but rarely correct
        for production aggregators.

### `OpenTelemetryProcessor`

Attach the active OTel span's trace and span ids to every record.

The span is fetched via ``trace.get_current_span()`` which is
contextvar-aware and therefore safe under asyncio. When no span
is active, the ``INVALID_SPAN`` sentinel is returned and the
processor leaves the record unchanged — no garbage trace ids.

Args:
    write_extras: When ``True`` (default), also writes ``trace_id``
        / ``span_id`` keys into ``record.extra`` so backends that
        only render ``extra`` (without inspecting the dataclass
        fields) still surface the correlation ids in their JSON
        output.

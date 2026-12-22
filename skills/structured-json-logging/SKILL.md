---
name: structured-json-logging
description: Adds structured logging to a Lauren application with the built-in LoggingModule - JSON lines, request ids and summary lines, context that follows a request, secret redaction, choosing and combining backends, custom processors, and asserting on logs in tests. Use when asked to add logging or request logging, to correlate log lines with a request or trace, to keep secrets out of logs, or to debug missing, duplicated or uncorrelated log lines.
---

# Structured JSON Logging

`lauren.logging` ships with `pip install lauren`. Do not write a JSON formatter, a correlation-id
`ContextVar` or a request-id middleware by hand.

## Wire it

```python run
from lauren import LaurenFactory, controller, get, module
from lauren.logging import (
    LoggingConfig, LoggingModule, LoggingService, QueueBackend, StdlibBackend, request_logging,
)

# for_production() adds ContextvarsProcessor() and RedactSecrets().
LogModule = LoggingModule.for_root(
    LoggingConfig.for_production(
        QueueBackend(StdlibBackend(format="json")), global_tags={"service": "orders"}
    ),
    is_global=True,                    # every module can inject LoggingService
)

@controller("/orders")
class OrdersController:
    def __init__(self, log: LoggingService) -> None:
        self.log = log.bind(component="orders")

    @get("/{order_id:int}")
    async def show(self, order_id: int) -> dict:
        self.log.info("order read", order_id=order_id)
        return {"id": order_id}

@module(imports=[LogModule], controllers=[OrdersController])
class AppModule: ...

app = LaurenFactory.create(AppModule, global_middlewares=[request_logging()])
```

Each line carries `request_id` and `route`. `request_logging()` returns the id in `X-Request-ID`
and writes one summary line per request. For another header use
`request_logging(header_name="x-correlation-id")`; at the edge, `trust_inbound=False`.

## Rules

1. Log a constant message and put the data in fields: `log.info("order placed", order_id=7)`.
2. `RedactSecrets()` goes last. It cannot clean what a later processor adds.
3. Bind request data in a middleware, guard or async handler with `bind_context(tenant=...)`. It
   ends with the request, after background tasks. A sync handler's bindings stay in its thread.
4. Use `with scope(...)`, never `async with`.
5. Put network or slow disk destinations behind `QueueBackend`.
6. Use `log.exception("...")` in an `except` block, not `log.error(str(exc))`.
7. One request line is enough: `request_logging()` or `lauren.middlewares.request_log()`, not both.

Records here are `LogEvent`; `LogRecord` belongs to the framework's own logger
(`LaurenFactory.create(logger=JsonLogger())`), which writes Lauren's startup and request lines.

## Test it

```python run
from lauren.testing import TestClient

config, captured = LoggingConfig.for_testing()

@module(imports=[LoggingModule.for_root(config)], controllers=[OrdersController])
class TestModule: ...

TestClient(LaurenFactory.create(TestModule)).get("/orders/7")
assert captured.find("order read")[0].extra == {"component": "orders", "order_id": 7}
```

## Troubleshoot

| Symptom | Cause |
|---|---|
| No `request_id` on lines | `ContextvarsProcessor` is missing |
| A bound secret is not masked | `RedactSecrets` comes before `ContextvarsProcessor` |
| `[record withheld: ...]` | That processor raised; stderr has the exception type |
| Records missing under load | `QueueBackend.dropped` is not zero |
| Nothing is written, no error | The level, or a processor returning `None`; `for_testing()` raises errors |

structlog (`lauren[structlog]`), OpenTelemetry (`lauren[otel]`), files and custom backends:
[Logging Pipeline](../../docs/guides/logging-pipeline.md).

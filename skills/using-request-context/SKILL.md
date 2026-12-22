---
name: using-request-context
description: Reads and extends the per-request context of a Lauren application — current_context() for the request id, route template, trace and baggage from anywhere, ObservabilityConfig for request-id echo, phase timings and Server-Timing, and the RequestRouted / RequestFinished / WebSocket events for metrics and tracing. Use when correlating logs, passing a tenant or user id to library code, labelling metrics or spans without high-cardinality paths, continuing a W3C trace into outgoing calls or jobs, or detecting abandoned (499) and timed-out (504) requests.
---

> Use `codemap find "current_context"` to see which code already reads the context before adding another `ContextVar`.

# Request Context & Observability

Every request, WebSocket connection and background task already runs under a
`RequestContext`. Do not keep your own `ContextVar` for the tenant or the request id.

```python
from __future__ import annotations

from lauren import (
    ExecutionContext, LaurenFactory, ObservabilityConfig, RequestContext, RequestFinished,
    controller, current_context, get, injectable, module, use_guards,
)


class TenantGuard:
    async def can_activate(self, ctx: ExecutionContext) -> bool:
        ctx.request_context.baggage["tenant_id"] = ctx.request.headers.get("x-tenant")   # write once
        return True


@injectable()
class AuditLog:                                     # library code: no request parameter
    def line(self, action: str) -> str:
        ctx = current_context()                     # None outside a request / job / connection
        return f"{action} tenant={ctx.baggage.get('tenant_id')} route={ctx.route} id={ctx.request_id}"


@use_guards(TenantGuard)
@controller("/orders")
class OrderController:
    def __init__(self, audit: AuditLog) -> None:
        self._audit = audit

    @get("/{order_id}")
    async def show(self, order_id: str, ctx: RequestContext) -> dict:    # injected natively
        return {"audit": self._audit.line("show")}


@module(controllers=[OrderController], providers=[AuditLog])
class AppModule: ...


app = LaurenFactory.create(AppModule, observability=ObservabilityConfig(echo_request_id=True))


@app.signals.on(RequestFinished)
def record(event: RequestFinished) -> None:
    # The route TEMPLATE is the label. ``event.context.path`` is one series per id: never use it.
    ...
```

## What to use

| Need | Use |
|---|---|
| Request id / route / trace in any code | `current_context()` (or `require_context()` when absence is a bug) |
| A handler or WebSocket hook wants it | a `ctx: RequestContext` parameter |
| A guard or interceptor wants it | `ctx.request_context` on its `ExecutionContext` |
| Tenant or user for code further down | `ctx.baggage["tenant_id"] = ...` (guard / middleware writes) |
| Echo the id to the client | `ObservabilityConfig(echo_request_id=True)` (header `x-request-id`; a valid inbound id is adopted) |
| Metric / span label | `ctx.route` (`/orders/{order_id}`, `"<unmatched>"` for 404 / 405) |
| "The request is really over" | `RequestFinished` (after streaming; `bytes_sent`, `streamed`) |
| Abandoned / timed out | `RequestFinished.client_disconnected` (status `499`, never sent) / `.timed_out` (status `504`) |
| Slow request breakdown | `ObservabilityConfig(phase_timings=True)` → `ctx.timings`; `server_timing="debug"` adds the header |
| Continue the caller's trace | `ctx.trace.child().to_headers()` on an outgoing call or a queued job |
| Context for a job / command | `async with app.context_scope("job", request_id=..., traceparent=...):` |
| Request-scoped provider from a singleton | `await module_ref.resolve(T)` inside a request |

## Rules

- **Label by `route`, never `path`.** `RequestFinished.context.route` is bounded; the raw path is not.
  Compute an error rate from `4xx` / `5xx` **without** `499`; treat `504` with `timed_out=True` as a latency-budget breach.
- **`RequestComplete` is not "sent".** It fires when the response is produced; a streamed body is not in its
  `duration_s`. Use `RequestFinished` for latency and bytes.
- **Never store the `Request` in `baggage`** (requests are pooled). Copy values: `ctx.baggage["order"] = order.id`.
- **Background tasks get a child context** (same id and trace, a copy of the baggage), so their log lines stay
  correlated; write baggage *before* `tasks.add_task`.
- The id is minted lazily; reading `ctx.request_id` in a logger is what forces it. An inbound id is accepted only
  if it is at most 128 characters of `[A-Za-z0-9._:-]` (the rest is replaced; the original stays in
  `baggage["inbound_request_id"]`).
- Log lines: `lauren.logging`'s `ContextvarsProcessor` adds `request_id`, `route` and `trace_id`
  ([`structured-json-logging`](../structured-json-logging/SKILL.md)).
- Exporters are not in core: build spans and metrics from `RequestRouted` / `RequestFinished`.

Test with `client.capture(RequestFinished)` (`TestClient`, `AsyncTestClient`, `WsTestClient`): it yields the
events in order with the same `context` objects the listeners see.

See `docs/guides/observability.md`.

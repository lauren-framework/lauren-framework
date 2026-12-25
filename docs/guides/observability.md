# Request Context & Observability

Every request, WebSocket connection and background task Lauren serves runs under a
**request context**: one small object with the request id, the route *template*
(`/users/{id}`, never the raw path), the handler, the W3C trace context and a
`baggage` dict for tenant and user ids. Code that has no request in hand — a
repository, an ORM hook, an HTTP-client wrapper, a log formatter — reads it with
`current_context()`.

| You want to… | Use |
|---|---|
| Know which request / route / trace you are serving, anywhere | `current_context()` |
| Pass the tenant or user to library code without a parameter | `ctx.baggage["tenant_id"] = ...` |
| Correlate logs and responses by one id | `ObservabilityConfig(echo_request_id=True)`, `ctx.request_id` |
| Expose Prometheus metrics | [`MetricsModule.for_root()`](metrics.md) |
| Label metrics and spans without high-cardinality paths | `ctx.route`, `RequestFinished.context.route` |
| Know when a request is really over (streams, disconnects, 504) | the `RequestFinished` event |
| Continue the caller's trace in outgoing calls and jobs | `ctx.trace.child().to_headers()` |
| See where a slow request spent its time | `phase_timings=True`, `Server-Timing` |
| Watch WebSocket connections and messages | `WebSocketConnected` / `WebSocketMessageHandled` / `WebSocketClosed` |

The request path only carries the context and emits events. [`lauren.metrics`](metrics.md) turns
them into Prometheus metrics when you import it; an exporter for OpenTelemetry spans is separate code
that subscribes to the events below. See [What is not in core](#what-is-not-in-core).

---

## The request context

<!-- docs-contract: run -->
```python
from lauren import (
    ExecutionContext, LaurenFactory, RequestContext, controller, current_context, get, injectable,
    module, use_guards,
)
from lauren.testing import TestClient


class TenantGuard:
    async def can_activate(self, ctx: ExecutionContext) -> bool:
        # Guards and interceptors read it from ``ctx.request_context``: no lookup needed.
        ctx.request_context.baggage["tenant_id"] = ctx.request.headers.get("x-tenant")
        return True


@injectable()
class AuditLog:
    """Library code: no request parameter, yet it knows which request it serves."""

    def line(self, action: str) -> str:
        ctx = current_context()          # None outside any request / job / connection
        return f"{action} tenant={ctx.baggage['tenant_id']} route={ctx.route} id={ctx.request_id}"


@use_guards(TenantGuard)
@controller("/orders")
class OrderController:
    def __init__(self, audit: AuditLog) -> None:
        self._audit = audit

    @get("/{order_id}")
    async def show(self, order_id: str, ctx: RequestContext) -> dict:   # injected natively
        return {"audit": self._audit.line("show"), "handler": ctx.handler, "path": ctx.path}


@module(controllers=[OrderController], providers=[AuditLog])
class AppModule: ...


with TestClient(LaurenFactory.create(AppModule)) as client:
    body = client.get("/orders/42", headers={"x-tenant": "acme", "x-request-id": "req-7"}).json()

assert body == {
    "audit": "show tenant=acme route=/orders/{order_id} id=req-7",
    "handler": "OrderController.show",
    "path": "/orders/42",
}
assert current_context() is None         # nothing outlives the request
```

`RequestContext` fields:

| Field | Meaning |
|---|---|
| `kind` | `"http"`, `"websocket"`, `"background"`, `"job"` or `"command"` |
| `method`, `path` | Copied at creation. `path` is the raw path: **never** a metric label |
| `route` | The route template, set once routing finishes; `"<unmatched>"` for a 404 / 405 / redirect or a request a middleware answered first |
| `handler`, `controller`, `module` | `"OrderController.show"`, `"OrderController"`, `"AppModule"` (derived from the matched route) |
| `request_id` | The id (see [Request ids](#request-ids)), minted on first read |
| `trace` | The inbound W3C [`TraceContext`](#trace-context), or `None` |
| `baggage` | Your values (`tenant_id`, `user_id`, ...); a guard or middleware writes, anything downstream reads |
| `started_at` | `time.perf_counter()` at creation |
| `parent` | The context this one derives from (a background task's request) |
| `deadline` | The route's [`Deadline`](request-deadlines.md) (`timeout=`), `None` otherwise |
| `client_disconnected` | The client is known to be gone (set the moment Lauren sees it) |
| `stopping`, `await wait_stopping()` | The app is about to stop: [end long work yourself](server-sent-events.md#ending-long-work-yourself) |
| `timings` | Phase → seconds with `phase_timings=True`, else `None` |

The context never holds the `Request` (requests are pooled and reset between uses):
it copies the method and path and reads the inbound headers lazily. Use `require_context()`
instead of `current_context()` when absence is a bug: it raises `RuntimeError`.

!!! note "A task-local slot, not global state"
    The context lives in one `contextvars.ContextVar`. `LaurenApp` sets it with a token
    around the whole lifecycle (handler, streamed body, background tasks) and resets it in a
    `finally`, so no value survives a request and two apps — or two concurrent requests —
    never see each other's context. `asyncio` and `anyio` copy it into tasks and worker
    threads, so **sync handlers see it too**.

### Where it flows

- **HTTP:** the handler, sync handlers (worker thread), guards, interceptors, a streamed
  body (`EventStream`, `StreamingResponse`, files) and background tasks.
- **Background tasks:** each task runs under `ctx.child("background")`: same request id,
  same trace id with a new span id, a copy of the baggage and `parent` set to the request's
  context. `BackgroundTaskStarted/Complete/Failed` carry it as `event.context`.
- **WebSockets:** the connection has a `kind="websocket"` context whose `route` is the
  gateway's path template, available to guards, `@on_connect` and `@on_disconnect`
  (a `ctx: RequestContext` parameter works in every hook). Each inbound frame runs under a
  child context whose `baggage["event"]` is the event name and whose `handler` is
  `"ChatGateway.send"`.
- **Mounted apps:** a Lauren sub-app keeps the parent request's id and trace and prefixes its
  route with the mount prefix (`/api/items/{id}`); a foreign ASGI app mounted with
  `mounts=` sees `route == "<mount:/prefix>"`.
- **Jobs and commands:** `async with app.context_scope("job", request_id=..., traceparent=...)`
  gives them the same correlation (see [Jobs, commands and consumers](#jobs-commands-and-consumers)).

---

## Request ids

The id is **minted lazily** — only when something reads `ctx.request_id` or you ask for
`echo_request_id` — so an app with no consumer pays nothing.

<!-- docs-contract: run -->
```python
from lauren import LaurenFactory, ObservabilityConfig, RequestContext, controller, get, module
from lauren.testing import TestClient


@controller("/ping")
class PingController:
    @get("/")
    async def ping(self, ctx: RequestContext) -> dict:
        return {"id": ctx.request_id}


@module(controllers=[PingController])
class AppModule: ...


app = LaurenFactory.create(
    AppModule,
    observability=ObservabilityConfig(
        request_id_header="x-request-id",   # read from the request, written to the response
        trust_inbound_request_id=True,      # accept a valid inbound id (<= 128 chars of [A-Za-z0-9._:-])
        echo_request_id=True,               # add the header to every response, errors included
        request_id_factory=None,            # default: uuid4().hex
    ),
)

with TestClient(app) as client:
    echoed = client.get("/ping/", headers={"x-request-id": "edge-1f3a"})
    assert echoed.headers["x-request-id"] == "edge-1f3a" and echoed.json() == {"id": "edge-1f3a"}

    # A value that could inject into logs (spaces, control characters, > 128 chars) is replaced.
    replaced = client.get("/ping/", headers={"x-request-id": "bad id\twith spaces"})
    assert replaced.headers["x-request-id"] != "bad id\twith spaces"
    assert len(replaced.headers["x-request-id"]) == 32
```

- A rejected inbound value is kept (truncated) as `ctx.baggage["inbound_request_id"]`.
- Edge services that must not honour client ids set `trust_inbound_request_id=False`.
- A response that already has the header (set by your code or by a middleware) is not
  overridden, and a response object shared between requests is never mutated: a copy is stamped.
- Invalid `ObservabilityConfig` values raise `StartupError` with
  `detail["reason"] == "observability_config"` and `detail["field"]` naming the field.
- Defaults add no header and mint nothing.

---

## Trace context

Core parses the inbound W3C `traceparent` / `tracestate` with no dependencies and exposes
them as a `TraceContext`. It never creates spans: use the
OpenTelemetry SDK and its propagators for that.

<!-- docs-contract: run -->
```python
from lauren import TraceContext

inbound = TraceContext.parse(
    "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01", "vendor=state"
)
assert inbound is not None and inbound.sampled

outgoing = inbound.child()               # same trace, a fresh span id: for an outgoing call
headers = outgoing.to_headers()          # {"traceparent": "00-...", "tracestate": "vendor=state"}
assert headers["traceparent"].startswith("00-4bf92f3577b34da6a3ce929d0e0e4736-")

assert TraceContext.parse("garbage") is None          # invalid input is None, never an error
assert TraceContext.parse("00-" + "0" * 32 + "-00f067aa0ba902b7-01") is None   # all-zero trace id
```

Parsing follows Trace Context Level 1: lowercase hex, exact lengths, the all-zero
and `ff` invalid values, and the forward-compatibility rule for versions above `00`. Inside a
handler, `ctx.trace` is the caller's context; pass `ctx.trace.child().to_headers()` to the next
service, and persist it with a job (`app.context_scope(..., traceparent=...)` continues it).

---

## Events

`RequestContext` rides on every event, so a metrics or tracing listener labels by route:

| Event | When | Payload |
|---|---|---|
| `RequestReceived` | the ASGI scope became a request | `request`, `context` |
| `RequestRouted` | right after a route matched (not for 404 / 405) | `context`, `route`, `handler`, `controller` |
| `RequestComplete` | the response object was **produced**, just before it is sent | `request`, `response`, `status`, `duration_s`, `error`, `client_disconnected`, `context`, `route` |
| `RequestFinished` | the request is **over**: last byte sent, client gone, or timed out — exactly once | `context`, `status`, `bytes_sent`, `streamed`, `client_disconnected`, `timed_out`, `duration_s`, `error` |
| `BackgroundTaskStarted/Complete/Failed` | around each background task | `task_id`, `func`, `context` (the child) |
| `WebSocketConnected` | the connection was accepted | `context`, `subprotocol` |
| `WebSocketMessageHandled` | after each frame was dispatched | `context` (the frame's), `event`, `duration_s`, `error` |
| `WebSocketClosed` | once per `WebSocketConnected`, after `@on_disconnect` and scope teardown; `close_code` is `1001` when the connection's task was cancelled | `context`, `close_code`, `duration_s` |

!!! warning "`RequestComplete` is not 'sent'"
    `RequestComplete` fires when the pipeline has *produced* the response, before anything is
    written: for a streamed body its `duration_s` excludes the whole stream. Use
    **`RequestFinished`** for latency, bytes and outcome. (`RequestComplete` keeps its timing and
    fields: only `context` and `route` were added.)

`RequestFinished` reports abandoned and timed-out requests honestly (the statuses follow
[Request Deadlines & Client Disconnects](request-deadlines.md)):

| Outcome | `status` | `client_disconnected` | `timed_out` | `error` |
|---|---|---|---|---|
| Completed | the status sent | `False` | `False` | the captured error, if any |
| Client left before the response started | `499` (never sent) | `True` | `False` | `None` |
| Client left mid-stream | the status already sent (`200`) | `True` | `False` | `None` |
| Route `timeout=` expired | `504` | `False` | `True` | the `RequestTimeoutError` |
| Request task cancelled (server shutdown) | `499` | `False` | `False` | `None` |

It fires before the request's background tasks run, and `current_context()` inside the
listener is the request's context. **Label guidance:** `499` is a distinct, low-cardinality
status; compute an "error rate" from `4xx` / `5xx` *without* `499`, and treat `504` with
`timed_out=True` as a latency-budget breach.

<!-- docs-contract: run -->
```python
from lauren import (
    EventStream, LaurenFactory, RequestComplete, RequestFinished, RequestRouted, controller, get, module,
)
from lauren.testing import TestClient


@controller("/users")
class UserController:
    @get("/{user_id}")
    async def show(self, user_id: str) -> dict:
        return {"id": user_id}

    @get("/{user_id}/feed")
    async def feed(self, user_id: str) -> EventStream:
        async def events():
            for n in range(3):
                yield f"tick {n}"

        return EventStream(events())


@module(controllers=[UserController])
class AppModule: ...


app = LaurenFactory.create(AppModule)
latencies: dict[str, float] = {}


@app.signals.on(RequestFinished)
def record(event: RequestFinished) -> None:
    # The route template, never ``context.path``: ``/users/{user_id}`` is one series, not one per user.
    latencies[event.context.route] = event.duration_s


with TestClient(app) as client:
    with client.capture(RequestRouted, RequestComplete, RequestFinished) as events:
        client.get("/users/7")
        client.get("/users/7/feed")
        client.get("/nope")

assert set(latencies) == {"/users/{user_id}", "/users/{user_id}/feed", "<unmatched>"}
finished = [event for event in events if isinstance(event, RequestFinished)]
assert [event.status for event in finished] == [200, 200, 404]
assert finished[1].streamed and finished[1].bytes_sent > 0
assert [event for event in events if isinstance(event, RequestRouted)][0].handler == "UserController.show"
```

`app.signals.wants(EventType)` tells whether anyone listens: the dispatcher asks before
*building* an event, so an app without listeners pays nothing for these events.

---

## Phase timings and `Server-Timing`

`ObservabilityConfig(phase_timings=True)` records `time.perf_counter()` deltas at seams that
already exist; they are on `ctx.timings` and therefore on every event's `context`:

| Phase | What it covers |
|---|---|
| `routing` | the router lookup |
| `guards` | the guard chain (global guards, then the route's) |
| `extraction` | resolving the controller (DI) and binding the handler's parameters |
| `handler` | the handler call (a sync handler's thread included) |
| `serialization` | coercing and encoding the return value into a response |
| `send` | writing the response, streaming included (set before `RequestFinished`) |
| `total` | context creation → `RequestFinished` |

Disabled, each seam costs one branch. `server_timing="debug"` adds
`Server-Timing: routing;dur=0.04, guards;dur=0.31, extraction;dur=0.08, handler;dur=12.50, serialization;dur=0.40`
to responses only when the app runs with `debug=`; `"always"` adds it unconditionally (it leaks
timing information: do not use it on public endpoints). `send` and `total` cannot be in the
header (it is already sent) and are reported through `RequestFinished`. `server_timing` implies
the timings it needs, even with `phase_timings=False`.

---

## Jobs, commands and consumers

<!-- docs-contract: run -->
```python
import asyncio
from lauren import LaurenFactory, current_context, module


@module()
class AppModule: ...


async def main() -> None:
    app = LaurenFactory.create(AppModule)
    # A job queued by a request carries the request's id and traceparent in its metadata.
    async with app.context_scope(
        "job", name="send-receipt", request_id="req-7",
        traceparent="00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01",
        baggage={"tenant_id": "acme"},
    ) as ctx:
        assert current_context() is ctx and ctx.kind == "job"
        assert ctx.request_id == "req-7" and ctx.baggage == {"tenant_id": "acme"}
        assert ctx.trace.trace_id == "4bf92f3577b34da6a3ce929d0e0e4736"
    assert current_context() is None


asyncio.run(main())
```

`context_scope` also works as a plain `with`, nests (the inner context is a child of the
enclosing one unless it brings its own `request_id` or `traceparent`) and resets the slot
whatever the block does. Core does not wrap your commands and scheduled jobs in a context on
its own; open one where the work starts.

---

## Request-scoped providers from singletons

Inside a request or WebSocket connection, `ModuleRef.resolve` can build a request-scoped
token: the context points at that request's DI scope, so the instance is the one the handler
was given, and it is torn down with the request. Outside one (a singleton's startup, a
background task, a script) it still raises `LifecycleViolationError`
(`reason="request_scope_unavailable"`); use `app.scope()` there.

```python
@injectable()
class Notifier:                                  # a singleton
    def __init__(self, refs: ModuleRef) -> None:
        self._refs = refs

    async def notify(self) -> None:
        db = await self._refs.resolve(DbSession)  # the current request's DbSession
```

---

## Logging

The built-in per-request log line (`DEBUG`, `WARN` for 4xx, `ERROR` for 5xx, `INFO` for an
abandoned 499) now carries `route` and `request_id` next to `path` and `handler`. They are added
only when the record passes the level filter, so a filtered request log mints nothing. The
[logging pipeline](logging-pipeline.md)'s `ContextvarsProcessor` reads
`current_context()` to stamp `request_id`, `route` and the trace on **every** log line, including
those from background tasks, which keep the request's id through their child context.

---

## Testing

`client.capture(*event_types)` (on `TestClient`, `AsyncTestClient` and `WsTestClient`) collects the
events emitted inside the block, in order, with the same context objects the listeners see:

```python
with client.capture(RequestRouted, RequestFinished) as events:
    client.get("/users/7")
assert [type(event).__name__ for event in events] == ["RequestRouted", "RequestFinished"]
assert events[1].context.route == "/users/{user_id}"
```

For WebSockets, `WsTestClient(app).capture(...)` records the connection events;
`async with ws_client.connect(...)` waits for the server side on exit, so `WebSocketClosed` is
recorded by the time the block ends.

---

## Cost

| Situation | Added work per request |
|---|---|
| Defaults, no listeners, nothing reads the context | one slotted `RequestContext`, one `ContextVar` set / reset, two string assignments after routing; the event objects `RequestReceived` / `RequestComplete` are no longer built when nobody listens |
| `echo_request_id=True` | one `uuid4().hex` and one header (a copy of the response) |
| Listeners on the new events | event construction and listener calls, only for subscribed types; a `RequestFinished` listener adds a thin byte-counting wrapper around `send` |
| `phase_timings=True` | at most seven `perf_counter()` calls and one small dict |

## What is not in core

Core ships the context, ids, trace propagation, events, timings and
[Prometheus metrics](metrics.md). It has no OpenTelemetry exporter: build spans (named
`{method} {http.route}`) and HTTP-semantic-convention metrics from `RequestRouted` / `RequestFinished`. Log lines get the ids from the
[logging pipeline](logging-pipeline.md), whose `OpenTelemetryProcessor` adds the active span's.
The events above are the integration point. Label by `event.context.route`, never by the request
path, which creates a time series or span name per id.

## See also

- [Prometheus Metrics](metrics.md): request metrics, an endpoint and a registry for your own
- [Signals & Lifecycle Events](signals.md): the event bus
- [Request Deadlines & Client Disconnects](request-deadlines.md): the `499` / `504` outcomes
- [Logging](logging.md): the framework logger, and the [Logging Pipeline](logging-pipeline.md)
- [Built-in Middlewares](middlewares.md#request-id): `request_id()`, whose id is this context's
- [WebSockets](websockets.md) and [Background Tasks](background-tasks.md)

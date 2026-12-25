# Signals & Lifecycle Events

> Lauren's `SignalBus` is an in-process pub/sub bus for typed **lifecycle events**. It
> lets you plug in metrics, tracing, audit logging, or any other cross-cutting concern
> without touching framework internals. Listeners are sync or async, error-isolated,
> and dispatched in MRO order so a base-class listener is a firehose of every event.

!!! note "Signals vs events"
    `SignalBus` carries telemetry **about the framework** (startup, requests,
    background tasks). For **domain events** between your own modules
    (`UserRegistered`, `OrderPlaced`) use the application
    [`EventBus`](events.md): its `@on_event` handlers are DI components
    validated at startup, inline handlers can fail the publishing operation,
    and deferred handlers run concurrently or after the response. Never
    subclass `LifecycleEvent` for a domain event. Handler failures on the
    event bus are reported here, as the `EventHandlerFailed` signal.

---

## Two surfaces, one module

`lauren.signals` exposes two related but independent surfaces:

| Surface | What it is | How you use it |
|---|---|---|
| **`SignalBus`** + typed events | In-process pub/sub | Subscribe to `StartupComplete`, `RequestComplete`, etc. |
| **`install_signal_handlers`** | OS signal → graceful shutdown | Wire `SIGTERM` / `SIGINT` to `app.shutdown()` |

This guide focuses on the event bus. For graceful shutdown see
[Graceful Shutdown](../core-concepts/lifecycle.md) and the cheat sheet.

---

## Accessing the bus

Every `LaurenApp` owns a `SignalBus` at `app.signals`:

```python
from lauren import LaurenFactory, module

@module(...)
class AppModule: ...

app = LaurenFactory.create(AppModule)
bus = app.signals           # app-owned SignalBus
```

For process-global registration (before the app is created), use the module-level
`on` decorator which registers against a **default bus** that gets seeded into every
new `LaurenApp`:

```python
from lauren.signals import on, RequestComplete

@on(RequestComplete)
def log_slow(event: RequestComplete) -> None:
    if event.duration_s > 1.0:
        print(f"SLOW: {event.request.path} took {event.duration_s:.2f}s")
```

---

## Built-in events

The framework emits these events automatically:

| Event | When fired | Key fields |
|---|---|---|
| `StartupBegin` | First `lifespan.startup` message; `@post_construct` not yet run | `app` |
| `StartupComplete` | Every `@post_construct` hook finished; app ready | `app`, `duration_s` |
| `RequestReceived` | ASGI scope decoded; router not yet run | `request`, `context` |
| `RequestRouted` | A route matched (not fired for a 404 / 405) | `context`, `route`, `handler`, `controller` |
| `RequestComplete` | Final response **produced** (success and error paths); emitted just **before** it is sent, so `duration_s` excludes a streamed body | `request`, `response`, `status`, `duration_s`, `error`, `client_disconnected`, `context`, `route` |
| `RequestFinished` | The request is **over**: last byte sent, client gone or timed out; exactly once, before background tasks run | `context`, `status`, `bytes_sent`, `streamed`, `client_disconnected`, `timed_out`, `duration_s`, `error` |
| `ShutdownBegin` | `lifespan.shutdown` or OS signal received | `app` |

`RequestComplete` is **not** "sent": it fires when the response object exists. Use
`RequestFinished` for latency including streaming, bytes sent and the abandoned (`499`) or timed-out
(`504`) outcomes; both carry the request's `context` (route template, request id, trace, baggage). See
[Request Context & Observability](observability.md).

Three additional events relate to background tasks:

| Event | When fired | Key fields |
|---|---|---|
| `BackgroundTaskStarted` | Just before a background task executes | `task_id`, `func`, `context` |
| `BackgroundTaskComplete` | After successful completion | `task_id`, `func`, `duration_s`, `context` |
| `BackgroundTaskFailed` | After an exception is raised | `task_id`, `func`, `error`, `context` |

`context` is the task's own request context (`kind="background"`): a child of the request that queued it.

WebSocket connections emit three more ([WebSockets](websockets.md)):

| Event | When fired | Key fields |
|---|---|---|
| `WebSocketConnected` | The connection was accepted | `context`, `subprotocol` |
| `WebSocketMessageHandled` | After each inbound frame was dispatched | `context` (the frame's), `event`, `duration_s`, `error` |
| `WebSocketClosed` | Once per `WebSocketConnected`, after `@on_disconnect` and scope teardown, also when the connection's task is cancelled | `context`, `close_code`, `duration_s` |

The [application event bus](events.md) adds one more:

| Event | When fired | Key fields |
|---|---|---|
| `EventHandlerFailed` | An `@on_event` handler raised, or was cancelled at shutdown | `event_type`, `handler`, `error`, `mode`, `event` |

Hosted services and scheduled jobs ([Scheduling & Hosted Services](scheduling.md)) add:

| Event | When fired | Key fields |
|---|---|---|
| `HostedServiceStarted` | Each time a hosted service's `run()` starts (restarts too) | `name` |
| `HostedServiceStopped` | The service ended for good (stopped, returned, out of restarts) | `name`, `duration_s` |
| `HostedServiceFailed` | `run()` raised | `name`, `error`, `restart_count`, `will_restart` |
| `JobStarted` | A scheduled run begins | `name`, `scheduled_at` |
| `JobCompleted` | The run returned | `name`, `duration_s`, `scheduled_at` |
| `JobFailed` | The run raised, timed out (`TimeoutError`) or was cancelled at shutdown | `name`, `error`, `duration_s`, `scheduled_at` |
| `JobSkipped` | A fire did not run | `name`, `reason` (`overlap`, `locked`, `misfire`, `disabled`), `scheduled_at` |

The application lifecycle state and [health checks](health-checks.md) add two more:

| Event | When fired | Key fields |
|---|---|---|
| `LifecycleStateChanged` | `app.lifecycle_state` changed (`STARTING`, `READY`, `DRAINING`, `STOPPED`, `FAILED`) | `app`, `previous`, `current`, `reason` |
| `HealthChanged` | A health check's status, or the report's aggregate (`name=None`), changed | `app`, `name`, `previous`, `current`, `details` |

All events inherit from `LifecycleEvent` which carries a `timestamp: float` (monotonic)
so listeners can compute deltas without recording wall-clock time themselves.

---

## Subscribing to events

### Decorator form (most common)

```python
from lauren.signals import RequestComplete

@app.signals.on(RequestComplete)
def on_complete(event: RequestComplete) -> None:
    metrics.record("request.duration", event.duration_s, tags={"status": event.status})
```

### Call form

```python
def my_listener(event: RequestComplete) -> None: ...

app.signals.on(RequestComplete)(my_listener)
```

Both forms are idempotent — registering the same `(event_type, fn)` pair twice is a
no-op. Useful during development with module reloads.

### Async listeners

Async listeners are awaited sequentially in registration order:

```python
@app.signals.on(RequestComplete)
async def async_listener(event: RequestComplete) -> None:
    await audit_db.record(event.request.path, event.status)
```

Sync and async listeners can be freely mixed on the same event type.

The request waits for them: a slow `RequestComplete` listener delays the response.

### Background listeners

`background=True` runs each call in a task of its own, and nothing waits for it:

```python
@app.signals.on(RequestComplete, background=True, timeout=5)
async def audit(event: RequestComplete) -> None:
    await audit_api.send(event.request.path, event.status)
```

* **Order.** Calls start in the order of the events, but they overlap and may finish in any order. The listeners
  after it do not see its effects. Keep a listener in the foreground if either matters.
* **Limit.** A listener may have `max_running` unfinished calls (default 1000). Further events are dropped for this
  listener, not queued. One warning says that it started dropping, another how many it dropped once half of the
  calls are done. A `timeout` keeps a service that hangs from filling the limit.
* **Context.** It sees the context variables as they were at the event, so `current_context()` and the log fields
  of the request work. What it sets stays in its own task. The request is probably over by the time it runs: read what
  you need from the event, and do not use request-scoped services.
* **Cancellation.** A client that disconnects does not cancel it.
* **`def` functions** run in a worker thread.
* **Shutdown.** `app.shutdown()` waits for running calls with what is left of `drain_timeout`, before the `on_shutdown`
  callbacks, and cancels the rest.

Work that must not be lost belongs in a job queue: a crash loses the calls that are running.

### Time limit

`timeout=` works with and without `background`. After that many seconds the call is cancelled and logged as a
failure of the listener, and the next listener runs:

```python
@app.signals.on(RequestComplete, timeout=0.2)
async def tag(event: RequestComplete) -> None:
    await tracer.flush()
```

Python cannot interrupt a `def` function. Without `background` it therefore has no limit; with it, the bus stops
waiting and the thread runs to its end.

Registering the same function again for the same event replaces its options.

### Module-level registration with `@on`

For libraries or startup code that runs before the app is constructed:

```python
from lauren.signals import on, StartupComplete

@on(StartupComplete)
async def warmup(event: StartupComplete) -> None:
    await event.app.container.resolve(CacheWarmer).warm()
```

---

## MRO dispatch — base-class listeners as firehoses

A listener registered on a **base class** receives every subclass event. This makes
`LifecycleEvent` a complete firehose:

```python
from lauren.signals import LifecycleEvent

@app.signals.on(LifecycleEvent)
def trace_all(event: LifecycleEvent) -> None:
    print(type(event).__name__, event.timestamp)
```

Conversely, a listener on a specific subclass (`RequestComplete`) does **not** fire for
sibling events (`StartupComplete`). The MRO walk is most-specific-first:

```python
# Listener on RequestComplete fires ONLY for RequestComplete events.
# Listener on LifecycleEvent fires for ALL events (RequestComplete, StartupBegin, …).
```

---

## Error isolation

Errors inside listeners are **logged but swallowed**. Observability code must not be
able to break the request path. The next listener in registration order always runs,
even if a previous one raised:

```python
@app.signals.on(RequestComplete)
def bad_listener(event: RequestComplete) -> None:
    raise RuntimeError("kaboom")           # logged, swallowed

@app.signals.on(RequestComplete)
def good_listener(event: RequestComplete) -> None:
    metrics.increment("requests")          # still runs
```

---

## Unsubscribing

```python
def my_handler(event: RequestComplete) -> None: ...

app.signals.on(RequestComplete)(my_handler)
# Later:
removed = app.signals.off(RequestComplete, my_handler)   # True if found and removed
```

`off()` returns `True` when removed, `False` when the listener wasn't registered.
Never raises — safe to call unconditionally in teardown code.

### Clear all listeners

```python
app.signals.clear()     # removes every listener from every event type
```

Primarily useful between tests when the same `SignalBus` is reused.

---

## Checking listener count

```python
count = app.signals.listener_count(RequestComplete)
```

Counts all listeners that would fire, including those registered on base classes (same
MRO walk as `emit`). Useful in tests and diagnostics.

---

## `emit_sync` — calling from synchronous contexts

The startup / shutdown phases are not fully async; `emit_sync` is the sync-context
variant. Async listeners are scheduled on the running loop when one is available, or
skipped (with their coroutines closed to prevent "never awaited" warnings) if not:

```python
bus.emit_sync(StartupBegin(app=app))
```

The bus keeps the listeners it starts this way until they finish and logs their failures
like any other listener's. `app.shutdown()` waits for them with what is left of
`drain_timeout`, before the `on_shutdown` callbacks, and cancels the rest.

A background or `emit_sync` listener may call `app.shutdown()` itself, also as `asyncio.wait_for(app.shutdown(), 5)`.
The shutdown does not wait for that listener, even if the listener only starts it and goes on with something else.

User code rarely calls `emit_sync` directly; the framework uses it internally.

---

## Practical patterns

### Metrics sink on every request

```python
from lauren.signals import RequestComplete

@injectable(scope=Scope.SINGLETON)
class MetricsSink:
    def __init__(self, app: LaurenApp, client: MetricsClient) -> None:
        self._client = client
        app.signals.on(RequestComplete)(self._record)

    def _record(self, event: RequestComplete) -> None:
        self._client.histogram(
            "request.duration",
            event.duration_s,
            tags={"status": str(event.status), "path": event.request.path},
        )
```

Register `MetricsSink` as a singleton provider. The constructor wires itself into the
bus — no explicit subscription call at startup needed.

### Readiness from the lifecycle state

Do not hand-roll a readiness flag: `app.lifecycle_state` is already the source
of truth, and it fails readiness while the app drains too. Prefer
[`HealthModule.for_root()`](health-checks.md); to react to transitions, listen
for `LifecycleStateChanged`:

```python
from lauren import AppLifecycleState, LifecycleStateChanged

@app.signals.on(LifecycleStateChanged)
def announce(event: LifecycleStateChanged) -> None:
    if event.current is AppLifecycleState.DRAINING:
        registry.deregister(instance_id)   # e.g. a service registry
```

### Background task failure alerting

```python
from lauren.signals import BackgroundTaskFailed

@app.signals.on(BackgroundTaskFailed)
async def alert(event: BackgroundTaskFailed) -> None:
    await pagerduty.trigger(
        f"Background task {event.task_id!r} failed: {event.error}"
    )
```

### Slow request alerting via error field

```python
from lauren.signals import RequestComplete

@app.signals.on(RequestComplete)
def detect_errors(event: RequestComplete) -> None:
    if event.error is not None:
        sentry.capture_exception(event.error)
    if event.status >= 500:
        oncall.page(f"5xx on {event.request.path}")
```

---

## Real-world: routing agent signals to WebSocket clients

An AI chat backend can wire a `SignalBus` to a WebSocket gateway so that every LLM token usage, tool call, and fund transfer is pushed to the browser in real time — without the HTTP SSE channel having to know about WebSockets at all.

### Shared bus singleton

Both `main.py` and `ai_module.py` need the same bus instance. Rather than importing from either of those (which would create a circular dependency), a dedicated module holds the singleton:

```python title="app/ai/signals.py"
from lauren.signals import SignalBus

# One instance for the whole application.
# Centralising it here avoids circular imports between main.py and ai_module.py.
signal_bus: SignalBus = SignalBus()
```

### Application-defined events

The events are your own `LifecycleEvent` subclasses; the agent loop emits them with
`await signal_bus.emit(...)`:

```python title="app/ai/events.py"
from dataclasses import dataclass

from lauren.signals import LifecycleEvent


@dataclass
class TokenUsage:
    input_tokens: int = 0
    output_tokens: int = 0


@dataclass
class ModelCallComplete(LifecycleEvent):
    model: str = ""
    usage: TokenUsage | None = None
    cost_usd: float = 0.0
    duration_ms: float = 0.0


@dataclass
class ToolCallStarted(LifecycleEvent):
    tool_name: str = ""
    tool_use_id: str = ""


@dataclass
class ToolCallComplete(LifecycleEvent):
    tool_name: str = ""
    tool_use_id: str = ""


@dataclass
class AgentRunComplete(LifecycleEvent):
    turns: int = 0
    total_cost_usd: float = 0.0
    total_usage: TokenUsage | None = None
```

### Wiring signals to WebSocket delivery

`EventForwarder` is a `Scope.SINGLETON` injectable that subscribes to every agent-lifecycle event in its constructor. Because it's a singleton, the subscription happens once at startup and the handler list is stable for the application's lifetime:

```python title="app/ws/event_forwarder.py"
from lauren import Scope, injectable

from app.ai.events import AgentRunComplete, ModelCallComplete, ToolCallComplete, ToolCallStarted
from app.ai.signals import signal_bus
from app.ws.context import current_user_id


@injectable(scope=Scope.SINGLETON)
class EventForwarder:
    def __init__(self, db: BankDatabase) -> None:
        self._connections: dict[str, list[WebSocket]] = {}
        self._lock = asyncio.Lock()

        # All four subscriptions happen here — pure DI wiring, no @post_construct.
        signal_bus.on(ModelCallComplete)(self._on_model_complete)
        signal_bus.on(ToolCallStarted)(self._on_tool_started)
        signal_bus.on(ToolCallComplete)(self._on_tool_complete)
        signal_bus.on(AgentRunComplete)(self._on_run_complete)

    async def _on_model_complete(self, event: ModelCallComplete) -> None:
        user_id = current_user_id.get()   # which user's browser should receive this?
        if not user_id:
            return
        await self.send_to_user(user_id, {
            "type": "token_usage",
            "model": event.model,
            "input_tokens": event.usage.input_tokens if event.usage else 0,
            "output_tokens": event.usage.output_tokens if event.usage else 0,
            "cost_usd": event.cost_usd,
            "duration_ms": round(event.duration_ms),
        })

    async def _on_tool_started(self, event: ToolCallStarted) -> None:
        user_id = current_user_id.get()
        if not user_id:
            return
        await self.send_to_user(user_id, {
            "type": "tool_started",
            "tool_name": event.tool_name,
            "tool_use_id": event.tool_use_id,
        })

    async def _on_run_complete(self, event: AgentRunComplete) -> None:
        user_id = current_user_id.get()
        if not user_id:
            return
        usage = event.total_usage
        await self.send_to_user(user_id, {
            "type": "run_complete",
            "turns": event.turns,
            "total_cost_usd": event.total_cost_usd,
            "total_tokens": (usage.input_tokens + usage.output_tokens) if usage else 0,
        })
```

### Routing to the right user with `ContextVar`

The handlers above call `current_user_id.get()` — a `contextvars.ContextVar` — to find out which user is currently running an agent. `SignalBus.emit` uses `asyncio.gather` internally, which **copies the calling task's `Context` into every spawned coroutine**. This means any `ContextVar` set before `emit` is visible inside the listeners without any extra wiring.

The HTTP chat controller sets the variable before running the agent loop (`AgentRunner` stands for your own):

```python title="app/ai/chat_banking_controller.py (excerpt)"
async def generate():
    # Pin the authenticated user so every signal handler fired during
    # the agent loop can call current_user_id.get() to route its payload.
    current_user_id.set(account.user_id)

    response = await self._runner.run(
        self._crm_agent,
        full_prompt,
        execution_context=exec_ctx,
    )
    ...
```

And the variable is defined in its own module to prevent import cycles:

```python title="app/ws/context.py"
from contextvars import ContextVar

# asyncio.gather() copies ContextVar state into spawned tasks, so this
# value is visible inside SignalBus handlers called via emit().
current_user_id: ContextVar[str | None] = ContextVar("ws_current_user_id", default=None)
```

### Why this works without explicit passing

The flow end-to-end:

```
HTTP POST /api/banking/chat
  └─ BankingChatController.stream()
       └─ current_user_id.set("alice")      ← pins context
       └─ AgentRunner.run(crm_agent, ...)
            └─ tool calls → LLM → tool calls
            └─ signal_bus.emit(ModelCallComplete(...))
                 └─ asyncio.gather copies Context
                 └─ EventForwarder._on_model_complete()
                      └─ current_user_id.get() → "alice"  ← reads from copied context
                      └─ ws.send_json({"type": "token_usage", ...})
                           └─ browser receives event on WS /ws/banking?token=...
```

No signal argument carries the user id. No global lock is needed. The async task scheduler propagates it automatically.

### Database callbacks as pseudo-signals

The `BankDatabase` transfer listener follows the same delivery pattern, but uses a plain Python callback list instead of a `SignalBus`:

```python title="app/ws/event_forwarder.py (excerpt)"
# Registered in EventForwarder.__init__:
db.add_transfer_listener(self._on_transfer)

async def _on_transfer(self, tx: Transaction, from_balance: float, to_balance: float) -> None:
    """Broadcast balance update to ALL connected users after any transfer."""
    await self.broadcast({
        "type": "balance_changed",
        "from_user": tx.from_user,
        "to_user": tx.to_user,
        "amount": tx.amount,
        "balances": {tx.from_user: from_balance, tx.to_user: to_balance},
    })
```

Balance changes are broadcast (not unicast) because every connected user's UI should refresh — the person who received the transfer should see their new balance immediately, not just the sender.

See the [WebSockets guide](websockets.md#real-world-ai-agent-event-push) for the corresponding gateway, token service, and module wiring.

---

## Snapshot semantics

During `emit`, a snapshot of the current listener list is taken before iteration
begins. A listener that registers a new sibling during emit does **not** see the
new sibling fire in the same `emit` call — it fires on the next one:

```python
@bus.on(StartupBegin)
def registrar(event: LifecycleEvent) -> None:
    bus.on(StartupBegin)(late_listener)  # registers, but late_listener won't fire yet
```

This prevents accidentally creating unbounded dispatch loops.

---

## Testing with signals

```python
from lauren.signals import RequestComplete, BackgroundTaskFailed

# Capture events in a list:
events: list[RequestComplete] = []
app.signals.on(RequestComplete)(events.append)

client = TestClient(app)
client.get("/users/1")

assert len(events) == 1
assert events[0].status == 200

# Don't forget to clear between tests:
app.signals.clear()
```

---

## OS signal integration (graceful shutdown)

```python
from lauren.signals import install_signal_handlers, wait_for_shutdown

# SIGTERM / SIGINT: app.begin_draining(), keep serving 10 s, then app.shutdown():
event = install_signal_handlers(app, drain_timeout=30, shutdown_delay=10)

# In your main loop:
await wait_for_shutdown(event)
```

`install_signal_handlers` returns an `asyncio.Event` that fires when a signal is
received. `wait_for_shutdown` is a thin wrapper for `await event.wait()`.

`hand_over=True` is for uvicorn, which handles the signals itself: the app's
WebSocket connections are closed first, then uvicorn's own handler stops the
server (see [Servers that close the connections first](websockets.md#servers-that-close-the-connections-first)).

Without it, uvicorn's handlers are replaced: the app stops and the server keeps
running. A `RuntimeWarning` tells you when that happens. The Ctrl-C handler of
`asyncio.run()` does not count as a server's.

The handlers are idempotent — multiple signals don't trigger multiple shutdowns.
During `shutdown_delay` the app is `DRAINING`: readiness probes answer 503 while
requests are still served, so load balancers stop routing to it before the
socket closes. Running work can read this from `ctx.stopping` and
[end itself](server-sent-events.md#ending-long-work-yourself) (see [Draining before the socket closes](health-checks.md#draining-before-the-socket-closes)).

See also the [Lifecycle Hooks](../core-concepts/lifecycle.md) guide for the full
shutdown sequence.

---

## See also

* [WebSockets](websockets.md) — the gateway, `EventForwarder`, and token service from the real-world example above.
* [Background Tasks](background-tasks.md) — `BackgroundTaskStarted/Complete/Failed` signals.
* [Application Events](events.md) — the domain event bus (`@on_event`, `EventBus`, `EventPublisher`) and its `EventHandlerFailed` signal.
* [Scheduling & Hosted Services](scheduling.md) — `HostedService*` and `Job*` signals.
* [Health & Readiness Probes](health-checks.md) — `app.lifecycle_state`, `begin_draining()`, `HealthModule` and `HealthChanged`.
* [Lifecycle Hooks](../core-concepts/lifecycle.md) — `@post_construct` / `@pre_destruct` and shutdown phases.
* [Reference → Cheat Sheet](../reference/cheat-sheet.md) — one-line signal patterns.

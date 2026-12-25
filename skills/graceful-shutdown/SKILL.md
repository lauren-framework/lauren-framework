---
name: graceful-shutdown
description: Shows how to implement graceful shutdown with connection draining in a Lauren application using @post_construct, @pre_destruct lifecycle hooks, and app.on_shutdown() callbacks. Use when you need to safely drain in-flight requests, close database connections, or flush queues before the process exits.
---

> Use `codemap find "pre_destruct"` to locate existing shutdown hooks before adding new ones.

# Graceful Shutdown with Connection Draining

Lauren's lifecycle hooks give you two entry points:

| Hook | Fires | Use for |
|---|---|---|
| `@post_construct` | After DI wires the singleton | Open connection pools, warm caches, register health checks |
| `@pre_destruct` | During `app.shutdown()` | Drain in-flight requests, close DB connections, flush buffers |

Additionally, `app.on_shutdown(callback)` adds ad-hoc shutdown hooks without touching the service class.

## ConnectionPool example

```python
from __future__ import annotations

import asyncio
from lauren import injectable, Scope, post_construct, pre_destruct

@injectable(scope=Scope.SINGLETON)
class ConnectionPool:
    """Simulates a database connection pool with lifecycle management."""

    DRAIN_TIMEOUT = 30.0  # seconds

    def __init__(self) -> None:
        self._connections: list[str] = []
        self._active_requests: int = 0
        self.is_started: bool = False
        self.is_stopped: bool = False

    @post_construct
    async def start(self) -> None:
        """Open connections at startup — called once after DI wiring."""
        self._connections = ["conn1", "conn2", "conn3"]
        self.is_started = True

    @pre_destruct
    async def shutdown(self) -> None:
        """Drain in-flight requests, then close all connections."""
        deadline = asyncio.get_event_loop().time() + self.DRAIN_TIMEOUT
        while self._active_requests > 0:
            if asyncio.get_event_loop().time() >= deadline:
                # Log a warning in production: some requests were forcibly cut
                break
            await asyncio.sleep(0.05)
        self._connections.clear()
        self.is_stopped = True

    def acquire(self) -> str:
        self._active_requests += 1
        return self._connections[0] if self._connections else "none"

    def release(self) -> None:
        self._active_requests = max(0, self._active_requests - 1)
```

## Controller

```python
from lauren import controller, get, module

@controller("/api")
class ApiController:
    def __init__(self, pool: ConnectionPool) -> None:
        self._pool = pool

    @get("/status")
    async def status(self) -> dict:
        return {
            "started": self._pool.is_started,
            "connections": len(self._pool._connections),
        }

@module(controllers=[ApiController], providers=[ConnectionPool])
class AppModule:
    pass
```

## Ad-hoc shutdown hooks

Use `app.on_shutdown(callback)` to register cleanup logic that lives outside any service class:

```python
import asyncio
from lauren import LaurenFactory

app = LaurenFactory.create(AppModule)

async def flush_analytics():
    # ... flush buffered events to analytics backend ...
    pass

app.on_shutdown(flush_analytics)        # async callbacks supported
app.on_shutdown(lambda: print("bye"))   # sync lambdas too
```

## Long work that ends itself

`ctx.stopping` turns `True` when the app is about to stop (`app.begin_draining()` or `app.shutdown()`). A long
stream, handler or background task checks it between two steps, or awaits `ctx.wait_stopping()`:

```python
from lauren import EventStream, RequestContext, ServerSentEvent, controller, get

@controller("/exports")
class ExportController:
    @get("/")
    async def export(self, ctx: RequestContext) -> EventStream:
        async def rows():
            for number in range(100_000):
                if ctx.stopping:
                    yield ServerSentEvent(event="interrupted", data={"resume_at": number})
                    return
                yield f"row {number}"

        return EventStream(rows())
```

## Triggering shutdown in tests

Call `asyncio.run(app.shutdown())` directly — or use `TestClient` which triggers startup when constructed:

```python
import asyncio
from lauren import LaurenFactory
from lauren.testing import TestClient

def test_post_construct_fires():
    app = LaurenFactory.create(AppModule)
    pool = app.container.resolve(ConnectionPool)
    client = TestClient(app)              # startup fires here
    r = client.get("/api/status")
    assert r.json()["started"] is True

def test_pre_destruct_fires():
    app = LaurenFactory.create(AppModule)
    pool = app.container.resolve(ConnectionPool)
    TestClient(app).get("/api/status")    # trigger startup
    asyncio.run(app.shutdown())
    assert pool.is_stopped is True
```

## Production POSIX signal handling

The server handles `SIGTERM` and `SIGINT`, and sends `lifespan.shutdown` **last**. That event runs `app.shutdown()`,
and with it every `@pre_destruct` hook. How much has to be wired depends on what the app serves:

| App serves | Under uvicorn |
|---|---|
| Only short requests | Nothing to do. uvicorn finishes them, then sends `lifespan.shutdown`. |
| Event streams or other long responses | uvicorn waits for them, without a limit unless `--timeout-graceful-shutdown` is set. Hooks do not run until they end. |
| WebSockets | uvicorn closes them itself (`1012`, all at once), so `ws_shutdown=` has no effect. |

For the last two, act before the server does. Register this before the app starts:

```python
from lauren import LaurenFactory
from lauren.signals import StartupComplete, install_signal_handlers

app = LaurenFactory.create(AppModule)

@app.signals.on(StartupComplete)
async def handle_signals(event: StartupComplete) -> None:
    install_signal_handlers(app, hand_over=True, shutdown_delay=10)
```

On the signal, readiness fails and requests are still served for `shutdown_delay` seconds. Then WebSockets and event
streams end, and uvicorn's own handler runs. Mistakes to avoid:

- `hand_over=True` is required under uvicorn. Without it, the handlers replace uvicorn's and the server never stops.
- Install them from `StartupComplete`, not at import: uvicorn's handlers have to be in place first.
- Other long responses (downloads, handlers that wait) are not ended. Let them watch `ctx.stopping`, and set
  `--timeout-graceful-shutdown` as the limit.
- Do not fail readiness in a `@pre_destruct` hook: by then the server has stopped listening. Without signal handlers,
  call `app.begin_draining()` from a Kubernetes `preStop` window (`READY → DRAINING`, requests are still served).

Under hypercorn use `lauren.servers.serve_hypercorn(app, config, shutdown_delay=10)`: its own command never stops
while a WebSocket or stream stays open. See the `health-check-probes` skill.

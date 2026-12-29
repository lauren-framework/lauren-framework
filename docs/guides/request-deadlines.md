# Request Deadlines & Client Disconnects

A client that goes away is invisible to most ASGI servers: uvicorn (and every
server that advertises HTTP ASGI spec 2.3) neither cancels your handler nor
raises from `send()` — it silently drops the bytes and only answers
`receive()` with `http.disconnect`. Without help, an abandoned LLM request keeps
spending tokens and a closed browser tab leaks an SSE producer.

Lauren reads that signal for you:

| You want to… | Use |
|---|---|
| Stop streaming producers when the client leaves | nothing — it always happens |
| Stop a handler's work for a vanished client | `on_disconnect="cancel"` |
| Finish a payment even if the client leaves | `async with request.shield():` |
| Poll from a sync handler or a loop | `request.disconnected` / `await request.is_disconnected()` |
| Bound how long a route may run | `timeout=` (answers 504) |
| Pass the remaining budget to a downstream call | a `deadline: Deadline` parameter |

Nothing changes for existing apps: handlers still run to completion by default,
and a route that neither opts in nor streams takes exactly the code path it took
before.

---

## Streams stop when the client leaves

`EventStream`, `StreamingResponse[T]`, `Response.stream(...)` and `Response.file(...)`
are cancelled the moment the client disconnects, whatever the route's
`on_disconnect` policy: nobody consumes the rest of the stream. The producer
gets `CancelledError` at its next `await` — or `aclose()` if it is suspended at a
`yield` — so a `try`/`finally` always runs:

<!-- docs-contract: run -->
```python
import asyncio
from lauren import EventStream, LaurenFactory, controller, get, module
from lauren.testing import TestClient

produced: list[int] = []
cleaned_up: list[bool] = []

@controller("/feed")
class FeedController:
    @get("/")
    async def feed(self) -> EventStream:
        async def producer():
            try:
                for tick in range(10_000):
                    produced.append(tick)
                    yield {"data": tick}
                    await asyncio.sleep(0.001)
            finally:
                cleaned_up.append(True)  # the model call, the subscription, the cursor…

        return EventStream(producer())

@module(controllers=[FeedController])
class FeedModule:
    pass

with TestClient(LaurenFactory.create(FeedModule)) as client:
    client.get("/feed/", disconnect_after=0.05)  # the simulated client leaves after 50 ms

assert cleaned_up == [True]
assert len(produced) < 10_000
```

For an LLM-backed endpoint this is the difference between paying for a whole
completion and paying for the tokens the user actually saw.

---

## `on_disconnect`: cancel a handler for a client that is gone

`on_disconnect` takes `"continue"` (the default — today's behaviour) or
`"cancel"`. Set it on a route, on a controller (the default of its routes) or for
the whole app; the narrowest level wins:

```python
@controller("/ai", on_disconnect="cancel")            # every route of the controller
class AiController:
    @post("/complete")                                # inherits "cancel"
    async def complete(self, body: Json[Prompt], llm: LlmClient) -> Completion:
        return await llm.complete(body.prompt)        # cancelled if the client leaves

    @post("/charge")                                  # inherits "cancel", but...
    async def charge(self, body: Json[Charge], request: Request) -> Receipt:
        async with request.shield():                  # ...the capture is never cancelled half-way
            receipt = await self.payments.capture(body)
        return receipt

    @post("/import", on_disconnect="continue")        # a route can opt out: finish the work
    async def import_rows(self, body: Json[Rows]) -> Summary: ...

app = LaurenFactory.create(AppModule, on_disconnect="continue")   # the app default
```

With `"cancel"`, the route's whole request stage — guards, interceptors,
parameter extraction and the handler — runs inside one cancel scope. When the
client leaves:

- the stage is cancelled at its next `await` (`CancelledError`, `finally` blocks run);
- **nothing is sent** — no response, no error envelope;
- `RequestComplete` fires with `status=499` ("client closed request") and
  `client_disconnected=True`, and the request log line is written at `INFO`;
- queued [`BackgroundTasks`](background-tasks.md) are discarded and their handles
  marked `"cancelled"`: they run *after a response is sent*, and none was.

Request-scoped providers are still finalised, and global middleware still sees
the (empty, 499) response as it unwinds.

!!! warning "Cancelling a handler mid-transaction"
    A cancelled handler stops at an arbitrary `await`. Wrap anything that must
    not be half-done — a payment capture, a commit, a message publish — in
    `request.shield()`, or keep the route on `"continue"`. The cancellation
    takes effect at the first `await` after the shielded block.

### Reading the flag yourself

<!-- docs-contract: run -->
```python
import asyncio
from lauren import LaurenFactory, Request, controller, get, module
from lauren.testing import TestClient

seen: dict[str, object] = {}

@controller("/export")
class ExportController:
    @get("/")
    async def export(self, request: Request) -> dict:
        rows = 0
        while rows < 100 and not await request.is_disconnected():
            rows += 1                      # one unit of work per iteration
            await asyncio.sleep(0.005)
        seen["rows"], seen["gone"] = rows, request.disconnected
        return {"rows": rows}

@module(controllers=[ExportController])
class ExportModule:
    pass

with TestClient(LaurenFactory.create(ExportModule)) as client:
    client.get("/export/", disconnect_after=0.05)

assert seen["gone"] is True and seen["rows"] < 100
```

| Member | Meaning |
|---|---|
| `request.disconnected` | A plain flag — safe to read from a sync handler or a thread. It is only ever set by something that is listening (a running watcher, `is_disconnected()`, a truncated body). |
| `await request.is_disconnected()` | Non-blocking. While the request body is still incomplete it returns the flag without touching `receive()`, so it can never swallow a body chunk. |
| `await request.wait_disconnected()` | Resolves when the client goes away; starts the request's watcher on first use. |
| `request.shield()` | `with` / `async with` block that a disconnect or an expired deadline cannot interrupt. |

!!! note "When is a request watched?"
    The watcher is the only code that calls `receive()` after the request body,
    and it never starts reading before the body is complete — a body chunk is
    never stolen. A body counts as complete once `body()`, `stream()` or a
    `ByteStream` has read its last chunk, or when the headers prove there is
    none (`Content-Length: 0`, or no length at all on `GET` / `HEAD` / `OPTIONS` /
    `DELETE`). A handler that declares a body it never reads — say a `POST`
    without `Content-Length` that ignores its payload — is not watched until the
    body is read. Browsers, `httpx` and `requests` send `Content-Length: 0` for a
    body-less `POST`; a bare `curl -X POST` does not.

### Sync handlers

A sync handler runs in a worker thread, and a thread cannot be interrupted. Under
`on_disconnect="cancel"` (or `timeout=`) the request is *released* — the response
is abandoned and the thread's result dropped — while the thread runs to
completion in the background. The factory logs a startup warning for such routes.
Poll `request.disconnected` from the thread to stop early, and do not rely on
request-scoped providers after the response is abandoned: they are finalised
while the thread may still be running. (The `Request` object is kept out of the
arena's pool in that case, so the thread never sees another request's data.)

---

## Truncated request bodies are errors

A client that disconnects mid-upload used to produce a *shorter* body that looked
complete — a `ByteStream` handler could persist half a file and report success.
Now `Request.body()`, `Request.stream()` and `ByteStream` raise the standard
library's `ConnectionResetError("client disconnected before the request body was
complete")` and set `request.disconnected`.

The dispatcher treats a `ConnectionError` raised while the client is known to be
gone as the client-gone outcome above (no response, `status=499`); it adds no
class to the [error catalog](../reference/errors.md). Code that catches the error
itself sees it like any other exception.

The typed streaming-*request* reader (`StreamReader[T]`, the `Stream[T]` extractor)
still ends its iteration when the client closes the connection between two records —
for an endless client-to-server feed that *is* how the stream ends — but sets
`request.disconnected` too. In the middle of a record it raises the same
`ConnectionResetError`.

---

## Time budgets: `timeout=`

`timeout=` (seconds) bounds a route's request stage — guards, interceptors,
parameter extraction and the handler. It does not cover global middleware or a
streaming response body (a long SSE stream is not "slow"). When the budget runs
out the stage is cancelled and `RequestTimeoutError` — 504 with the
`request_timeout` code — enters the normal error pipeline, so an
`@exception_handler(RequestTimeoutError)` can remap it, and
[`error_format="rfc9457"`](../reference/errors.md#problem-details-rfc-9457) renders it as problem details.

<!-- docs-contract: run -->
```python
import asyncio
from lauren import Deadline, LaurenFactory, controller, get, module
from lauren.testing import TestClient

@controller("/search", timeout=0.05)                  # a 50 ms budget for the whole controller
class SearchController:
    @get("/")
    async def search(self, q: str, deadline: Deadline) -> dict:
        assert 0 < deadline.remaining() <= 0.05       # what is left, to hand to a downstream call
        await asyncio.sleep(30)                       # a backend that is far too slow
        return {}

    @get("/export", timeout=None)                     # opt out: long exports are not "slow"
    async def export(self) -> dict:
        await asyncio.sleep(0.1)
        return {"rows": 1}

@module(controllers=[SearchController])
class SearchModule:
    pass

with TestClient(LaurenFactory.create(SearchModule)) as client:
    slow = client.get("/search/?q=lauren")
    assert slow.status_code == 504
    assert slow.json()["error"]["code"] == "request_timeout"
    assert client.get("/search/export").json() == {"rows": 1}
```

Levels, narrowest wins: the route (`@get(..., timeout=2.0)`), the controller
(`@controller(..., timeout=2.0)`), then `LaurenFactory.create(default_timeout=2.0)`.
`timeout=None` on a route or controller *opts out* of the level above. A bad value
(zero, negative, infinite, not a number) fails when the decorator runs
(`DecoratorUsageError`, `reason="invalid_timeout"`) or at `create()` (`StartupError`).

`on_disconnect="cancel"` and `timeout=` compose; a client that leaves wins over a
deadline that has not expired (the outcome is 499, not 504).

### The `Deadline` parameter

Declare `deadline: Deadline` in any handler to read the request's budget. A route
without `timeout=` still receives one, with `remaining() == math.inf`.

| Member | Meaning |
|---|---|
| `deadline.remaining()` | Seconds left (never negative; `math.inf` without a budget). |
| `deadline.expires_at` | The instant the budget runs out, on the `time.monotonic()` clock. |
| `deadline.expired` | `True` once the budget is used up. |
| `async with deadline.child(0.5) as budget:` | A nested, tighter budget for one block: `min(0.5, remaining())`. When *only* the child runs out, `RequestTimeoutError` is raised from the `async with` — catch it to degrade gracefully. When the request's own deadline runs out first, the request answers 504. |
| `deadline.shield()` | A block neither the deadline nor a disconnect may interrupt. |
| `deadline.as_header()` | `{"x-request-deadline-ms": "<remaining>"}` for an outgoing call (`{}` without a budget). |
| `deadline.cancel_scope` | The `anyio.CancelScope` enforcing it (`None` without a budget) — an escape hatch. |

<!-- docs-contract: run -->
```python
import asyncio
from lauren import Deadline, RequestTimeoutError, LaurenFactory, controller, get, module
from lauren.testing import TestClient

@controller("/lookup", timeout=5)
class LookupController:
    @get("/")
    async def lookup(self, deadline: Deadline) -> dict:
        try:
            async with deadline.child(0.02):          # the cache gets 20 ms
                await asyncio.sleep(30)               # ...and is much slower
        except RequestTimeoutError:
            return {"source": "fallback"}             # the request itself carries on
        return {"source": "cache"}

@module(controllers=[LookupController])
class LookupModule:
    pass

with TestClient(LaurenFactory.create(LookupModule)) as client:
    assert client.get("/lookup/").json() == {"source": "fallback"}
```

### Sharing a budget between services

`LaurenFactory.create(..., trust_deadline_header=True)` lets an *internal* service
adopt the budget of its caller (gRPC style): a request carrying
`X-Request-Deadline-Ms: 250` gets at most 250 ms — the tighter of that and the
route's own `timeout=`; a route with `timeout=None` ignores it, and a malformed,
negative or infinite value is ignored. It is off by default because the header
is client-chosen: enable it only behind your own edge, and forward the budget
with `deadline.as_header()`.

---

## What the app reports

- `RequestComplete.client_disconnected` is `True` whenever the client was known
  to be gone while the request was handled. A request that ended before a
  response started reports `status=499`; one that finished anyway (policy
  `"continue"`, a shielded section) keeps its real status.
- A deadline that expires is a normal 504: `RequestComplete.status == 504` with
  `error` set to the `RequestTimeoutError`.
- `lauren routes --with-chain` prints a `policy:` line for routes that cancel on
  disconnect or have a budget, `lauren routes --json` and `app.describe()` carry
  `on_disconnect` and `timeout` for every route, and
  `reflect_routes(...)` / `get_all_routes(app)` expose them on `ReflectedRoute`.
- Mid-stream disconnects (after the headers were sent) leave the response status
  as it was: the producer is cancelled and `request.disconnected` is set.

## Testing

`TestClient` blocks `receive()` after the request body and delivers
`http.disconnect` only when the simulated client leaves — exactly like a real
server — so these paths are testable in-process:

- `client.get(path, disconnect_after=0.05)` abandons the request after 50 ms and
  returns once the app has finished (`response.aborted` is `True`);
- `with client.stream(...) as response:` disconnects when the block exits.

See the [Testing guide](testing.md#streaming-responses). The uvicorn-level
contract (spec 2.3: no cancellation, silent `send()`) is covered by an end-to-end
test that starts a real server.

## Servers

The watcher relies only on the ASGI-standard `http.disconnect` message, so it is
not tied to one server (the end-to-end test runs against uvicorn). Servers that
advertise spec 2.4 raise `OSError` from `send()` once the connection is closed: a
streaming response treats that exactly like a disconnect and closes the producer.

## What is not covered

- WebSockets: their disconnects are already event-driven (`@on_disconnect`).
- Server-level timeouts (header, read and keep-alive timeouts) belong to the server.
- Mid-execution cancellation of *sync* handlers (see above).
- A module-level default (`@module(on_disconnect=..., timeout=...)`) is not
  available yet; use the controller, route or app level.

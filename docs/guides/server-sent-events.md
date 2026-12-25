# Server-Sent Events

> **Server-Sent Events** (SSE) are a one-way streaming protocol layered on plain HTTP. They give browsers a `text/event-stream` feed they can consume with `new EventSource(url)`, which automatically reconnects on transport errors and forwards a `Last-Event-ID` header for resumability. Lauren ships first-class SSE primitives (`EventStream`, `ServerSentEvent`, `last_event_id`) that slot directly into the existing handler-return pipeline.

## When to choose SSE over WebSockets

SSE and WebSockets are often presented as alternatives, but they target different shapes of problem:

| Choose **SSE** when… | Choose **WebSockets** when… |
|---|---|
| Traffic is **server → browser only** | Traffic is **bidirectional** |
| You want **automatic reconnect + resumability** in the browser for free | You need binary frames or heavy custom protocols |
| You're behind plain HTTP/1.1 infrastructure (load balancers, CDNs) | You control the deployment all the way to the edge |
| Each event is small and JSON-shaped | Per-frame size and structure vary widely |
| You need **a few hundred** concurrent streams per server | You need many thousands of long-lived sockets |

A non-exhaustive list of perfect fits for SSE: **live notifications**, **dashboard ticks**, **progress reporting** for long-running jobs, **chat-message read** receipts, **AI text-streaming responses** ("typing…" tokens), **log tail**, **build/CI feed**.

If you also need the browser to *send* messages back, reach for [WebSockets](websockets.md) instead.

## A minimal SSE endpoint

```python title="app/feeds.py"
import asyncio
from lauren import EventStream, ServerSentEvent, controller, get

@controller("/feed")
class FeedController:
    @get("/")
    async def stream(self) -> EventStream:
        async def producer():
            for i in range(10):
                yield ServerSentEvent(
                    event="tick",
                    data={"seq": i, "value": i * 0.5},
                )
                await asyncio.sleep(1.0)
        return EventStream(producer())
```

That's a complete, working endpoint. The browser side is just as small:

```javascript
const es = new EventSource("/feed/");
es.addEventListener("tick", (event) => {
    const payload = JSON.parse(event.data);
    console.log(payload.seq, payload.value);
});
```

What `EventStream` does for you:

* Sets the `Content-Type: text/event-stream; charset=utf-8` header.
* Sets `Cache-Control: no-cache`, `Connection: keep-alive`, and `X-Accel-Buffering: no` (the nginx opt-out).
* Frames each yielded item per the [HTML living standard](https://html.spec.whatwg.org/multipage/server-sent-events.html).
* Optionally inserts keep-alive heartbeats so idle connections survive proxy timeouts.

JSON values emitted by `EventStream` and `Response.sse(...)` use the active Lauren
JSON encoder rather than a hardcoded stdlib fallback. That means app-wide
`json_encoder=` configuration and route/controller `@use_encoder(...)` overrides
apply to SSE payloads too.

## What you can yield from the producer

The async iterable wrapped by `EventStream` accepts five shapes — **mix them freely**:

| Yielded value | Wire result |
|---|---|
| `ServerSentEvent(...)` | Emitted as-is with whatever `event`/`id`/`retry`/`data`/`comment` you set. |
| `str` | Wrapped in `ServerSentEvent(data=...)`. |
| `bytes` | Decoded as UTF-8 and wrapped. |
| `dict` (mapping) | Promoted via `ServerSentEvent.from_dict(...)` — keys `data`/`event`/`id`/`retry`/`comment` recognised. |
| any other value | JSON-encoded (Pydantic models, dataclasses, datetimes, UUIDs, …) and wrapped as `data`. |

```python
from datetime import datetime
from pydantic import BaseModel

class Tick(BaseModel):
    seq: int
    at: datetime

async def producer():
    yield "hello"                                      # plain string
    yield {"event": "init", "data": {"ready": True}}   # dict
    yield Tick(seq=1, at=datetime.now())               # Pydantic — auto-JSON
    yield ServerSentEvent(                             # explicit
        event="batch",
        id="evt-42",
        data={"items": [1, 2, 3]},
    )
```

## Choosing the JSON encoder for SSE

If your SSE payloads are mostly Pydantic models, you can route them through
`pydantic-core` directly:

```python
from lauren import controller, get, use_encoder
from lauren.serialization import PydanticEncoder

@controller("/train")
@use_encoder(PydanticEncoder())
class TrainController:
    @get("/events")
    async def events(self) -> EventStream:
        async def producer():
            yield {"event": "ready", "data": {"ok": True}}
            yield ServerSentEvent(event="tick", data=Tick(seq=1, at=datetime.now()))
        return EventStream(producer(), keep_alive=15.0)
```

Without `@use_encoder(...)`, the route falls back to the controller-level
encoder, then the app-wide `LaurenFactory.create(..., json_encoder=...)`
setting.

## The `ServerSentEvent` envelope

Per the SSE spec, only `data` is meaningful to clients on its own; the other fields are optional dispatch hints:

| Field | Purpose |
|---|---|
| `data` | The payload. Multiline strings are split into multiple `data:` lines per spec, and the client gets `\n` for every `\n`, `\r\n` or `\r`; non-string values are JSON-encoded. |
| `event` | Becomes `event.type` on the browser side. Lets `EventSource.addEventListener("foo", …)` route the message. |
| `id` | Sent back as the `Last-Event-ID` header on automatic reconnect — the canonical hook for resumable streams. |
| `retry` | Advises the client's reconnect backoff (milliseconds). Sets the browser's internal retry timer. |
| `comment` | Emits a non-data `: text\n\n` line. Browsers ignore comment frames; useful for keep-alives or transport markers. |

```python
ServerSentEvent(
    event="user.joined",
    id="evt-1234",
    data={"user_id": 42, "name": "Ada"},
    retry=5000,           # browser will retry after 5s on disconnect
)
```

The dataclass is **frozen** because event values flow through asyncio queues and broadcast registries where mutability would be a correctness hazard.

## Keep-alive heartbeats

Network intermediaries (load balancers, reverse proxies, mobile radios) frequently kill idle connections after 30–60 seconds. Pass `keep_alive=N` (seconds) to make `EventStream` emit a comment frame every `N` seconds when the producer has nothing to send:

<!-- docs-contract: fragment -->
```python
return EventStream(producer(), keep_alive=15.0)
```

The default heartbeat text is `"keep-alive"` — change it via `keep_alive_comment="…"` if you want a more descriptive marker. Comment frames are spec-mandated to be ignored by the browser's `EventSource` consumer, so they keep the TCP connection live without polluting the application event stream.

**Rule of thumb:** if your producer goes idle for longer than ~30 seconds at a time, set `keep_alive` to roughly half your shortest proxy timeout. For most deployments `keep_alive=15.0` is a safe default.

## Resumability with `Last-Event-ID`

When a client's connection drops, the browser's `EventSource` automatically reconnects and replays the most recently observed `id:` value as the `Last-Event-ID` header. Read it with the `last_event_id` helper to resume a server-side cursor:

```python
from lauren import EventStream, Request, ServerSentEvent, last_event_id

@controller("/notifications")
class NotificationsController:
    def __init__(self, repo: NotificationRepo) -> None:
        self.repo = repo

    @get("/")
    async def stream(self, request: Request) -> EventStream:
        cursor = last_event_id(request.headers) or "0"

        async def producer():
            async for event in self.repo.tail(after=cursor):
                yield ServerSentEvent(
                    event=event.kind,
                    id=str(event.id),               # crucial: lets the client resume
                    data=event.payload,
                )
        return EventStream(producer(), keep_alive=15.0)
```

Two responsibilities for the producer:

1. **Always set `id`** on events the client should be able to resume from. Without `id`, the browser cannot tell the server where it left off.
2. **Respect the inbound cursor**. `last_event_id(request.headers)` returns the previous `id` on reconnect, or `None` on a brand-new connection.

The browser handles the rest — automatic reconnect and replaying the header.

For events that your application publishes while clients are connected, [`channels.stream(...)`](channels.md#server-sent-events) is a ready-made producer: fan-out to any number of clients, bounded buffers and `Last-Event-ID` replay.

## End-of-stream and cancellation

`EventStream` finishes when its producer's iterator is exhausted. After that the browser sees the connection close and `EventSource` fires its standard reconnect logic — which is usually exactly what you want.

If the client disconnects first, the runtime cancels the producer: it reads the ASGI `http.disconnect` message itself (uvicorn never cancels the app, and its `send()` silently drops the data), so the producer gets `CancelledError` at its next `await` — or `aclose()` while suspended at a `yield` — within a tick of the disconnect. This is what keeps an abandoned LLM stream from spending tokens for nobody; see [Request Deadlines & Client Disconnects](request-deadlines.md). Wrap any cleanup in a `try`/`finally`:

```python
async def producer():
    handle = await acquire_some_resource()
    try:
        while True:
            yield ServerSentEvent(data=await handle.next_event())
    finally:
        # Runs on normal completion AND on client disconnect.
        await handle.release()
```

A producer that always has the next item and never waits does not block the worker: the stream lets other work run every
20 ms.

A client that stays connected but takes nothing for `send_timeout` seconds (60, an option of `LaurenFactory.create`) is
treated like one that left; see [Clients that take nothing](websockets.md#clients-that-take-nothing).

For an explicit "end of stream" signal that the browser will respect (no automatic reconnect), the conventional pattern is to send a sentinel event the client knows to handle:

<!-- docs-contract: fragment -->
```python
yield ServerSentEvent(event="end", data={"final": True})
```

…and have the client `es.close()` itself when it sees that event. The SSE spec has no formal "stream is done" frame; this is the idiomatic substitute.

## When the app shuts down

A streaming response may finish while the app shuts down, for at most `drain_timeout` seconds. That suits a download or a generated answer. A feed that never ends by itself uses up the whole `drain_timeout` and is then cut off. Give it `on_shutdown="end"`:

<!-- docs-contract: fragment -->
```python
@get("/notifications", on_shutdown="end")
async def notifications(self) -> EventStream:
    return EventStream(self.events.subscribe())
```

It then ends between two events. The producer gets `CancelledError` where it waits, its `finally` runs, and the response is completed. The browser's `EventSource` sees a normal end and reconnects, to another instance by then.

!!! tip "Endless feeds should end"
    Use `on_shutdown="end"` for every feed without an end of its own. Deployments get faster and clients reconnect at once.

    Do not use it for a stream that ends by itself, such as an answer generated token by token. The client would receive the first half and then a normal end of the response, with no error. Unless your protocol marks the end, for example with a final `done` event, it takes half an answer for the whole one.

The most specific setting wins:

1. **The response:** `EventStream(..., on_shutdown=...)` or `Response.stream(..., on_shutdown=...)`.
2. **The route:** `@get("/feed", on_shutdown="end")`. This is the one for `StreamingResponse[T]`, which has no response object of its own.
3. **The app:** `StreamShutdown(event_streams="end")` for all `text/event-stream` responses. It suits an app that streams only feeds; answers then need `on_shutdown="finish"`.

| Response without `on_shutdown=` | At shutdown |
|---|---|
| `EventStream(channels.stream(...))` | ends: a [channel](channels.md#server-sent-events) is known to be endless, whatever `event_streams` says |
| any other `text/event-stream` body, `StreamingResponse[T]` as SSE included | may finish, or ends with `event_streams="end"` |
| `Response.stream(...)`, files, NDJSON and JSON Lines | may finish |

A body with a `Content-Length` always may finish, even with `on_shutdown="end"`.

A stream that outlives `drain_timeout` is cut off without its final chunk, so the client sees an error. Make `drain_timeout` longer than your longest answer. If you set `--timeout-graceful-shutdown` on uvicorn, it needs to be at least as long. In [debug mode](debugging.md), the log names each route whose event stream was cut off this way without a setting.

`stream_shutdown=` sets the app-wide choice and the pace at which streams end:

<!-- docs-contract: fragment -->
```python
from lauren import LaurenFactory, StreamShutdown

app = LaurenFactory.create(AppModule, stream_shutdown=StreamShutdown(event_streams="end", grace=5, spread=10))
```

* `grace` (default `5.0`): seconds each stream has, once told to end, for its cleanup and the final chunk. Its request is cancelled afterwards.
* `spread` (default `0.0`): tell the streams one after the other over this many seconds, so that the clients do not all reconnect at once.
* `event_streams` (default `"finish"`): what happens to event streams without an `on_shutdown=` of their own.
* `drain_timeout` bounds `spread` and `grace`; a longer spread is shortened first.

A stream that is to end and starts during the shutdown, or has no first item yet, answers with an empty `200`. `EventSource` retries after that, but gives up for good after an error status.

### Ending long work yourself

A long answer can also end itself, with a last event that tells the client where to go on. `ctx.stopping` turns `True` when the app is about to stop:

<!-- docs-contract: run -->
```python
import asyncio

from lauren import EventStream, LaurenFactory, RequestContext, ServerSentEvent, controller, get, module
from lauren.testing import TestClient


@controller("/answers")
class AnswerController:
    @get("/")
    async def answer(self, ctx: RequestContext) -> EventStream:
        async def tokens():
            for number in range(1_000_000):
                if ctx.stopping:
                    yield ServerSentEvent(event="interrupted", data={"resume_at": number})
                    return
                yield f"token {number}"
                await asyncio.sleep(0.01)
            yield ServerSentEvent(event="done", data={})

        return EventStream(tokens())


@module(controllers=[AnswerController])
class AnswerModule:
    pass


with TestClient(LaurenFactory.create(AnswerModule)) as client:
    with client.stream("GET", "/answers") as response:
        events = response.iter_sse()
        assert next(events).data == "token 0"
        client.shutdown(drain_timeout=5)
        assert list(events)[-1].event == "interrupted"
        assert response.aborted is False
```

`await ctx.wait_stopping()` waits for that moment. Both work wherever there is a [`RequestContext`](observability.md): in handlers, stream producers, WebSocket handlers, background tasks and jobs, as a `ctx: RequestContext` parameter or through `current_context()`. A sync handler reads `ctx.stopping` between two steps. A worker that does something every 30 seconds sleeps like this:

<!-- docs-contract: fragment -->
```python
while not ctx.stopping:
    await self.refresh()
    try:
        await asyncio.wait_for(ctx.wait_stopping(), timeout=30)
    except asyncio.TimeoutError:
        pass
```

* It turns `True` with `app.begin_draining()`, so already at the start of `shutdown_delay`, and at the latest when `app.shutdown()` begins. It never turns back. New requests that arrive until the server stops see `True` as well.
* From `app.shutdown()` on, the work has `drain_timeout` seconds left; the handler of a WebSocket frame has the `grace` of [`WsShutdown`](websockets.md#when-the-app-shuts-down).
* `on_shutdown="end"` cancels the producer, usually before it can send a last event. Leave it out for a stream that ends itself.
* uvicorn and hypercorn on their own tell the app only after the open responses have ended. The app must hear of the signal first, see the next paragraph.

!!! warning "The server waits for open streams"
    uvicorn and hypercorn send `lifespan.shutdown` only after every response has ended, so one open event stream keeps them running. uvicorn waits without a limit unless you set `--timeout-graceful-shutdown`. End the streams before the server stops: `install_signal_handlers(app, hand_over=True)` under uvicorn, `serve_hypercorn(app, config)` for hypercorn. Both also close WebSockets. They only end the streams that are to end: uvicorn still waits for the others, up to `--timeout-graceful-shutdown`. See [Servers that close the connections first](websockets.md#servers-that-close-the-connections-first).

## Heterogeneous vs typed streams

`EventStream` is **untyped** by design: it lets you mix event names freely, control the envelope explicitly, and stream JSON payloads of any shape. That's the right tool when the stream represents a *log* of events with varying types.

For a **homogeneous** stream — same Pydantic schema every time — Lauren has a typed alternative, `StreamingResponse[T]`, that content-negotiates between SSE / NDJSON / JSON Lines from the client's `Accept` header:

```python
from typing import AsyncIterator
from pydantic import BaseModel
from lauren import StreamingResponse

class Tick(BaseModel):
    seq: int
    value: float

@get("/ticks")
async def ticks(self) -> StreamingResponse[Tick]:
    async def gen() -> AsyncIterator[Tick]:
        for i in range(100):
            yield Tick(seq=i, value=i * 0.5)
            await asyncio.sleep(0.05)
    return StreamingResponse(gen())
```

A browser client requesting `/ticks` with `Accept: text/event-stream` gets SSE; a `curl` client with `Accept: application/x-ndjson` gets newline-delimited JSON; the same handler. Pick:

* **`EventStream`** when you want explicit `event:` names, custom `id:` values for resumability, or a heterogeneous payload.
* **`StreamingResponse[T]`** when you have one Pydantic schema and want format-flexibility from `Accept`.

## Composing with dependency injection

Producers can take any DI dependency through the controller's constructor. A common pattern is a *queue* injectable that several handlers fan out from:

```python
import asyncio
from lauren import EventStream, ServerSentEvent, injectable

@injectable()
class EventQueue:
    """Pub/sub fan-out. One queue per subscriber."""

    def __init__(self) -> None:
        self._subs: list[asyncio.Queue] = []

    def publish(self, event: dict) -> None:
        for q in list(self._subs):
            q.put_nowait(event)

    async def subscribe(self):
        q: asyncio.Queue = asyncio.Queue(maxsize=1024)
        self._subs.append(q)
        try:
            while True:
                yield await q.get()
        finally:
            self._subs.remove(q)


@controller("/events")
class EventsController:
    def __init__(self, queue: EventQueue) -> None:
        self._queue = queue

    @get("/")
    async def stream(self) -> EventStream:
        async def producer():
            async for event in self._queue.subscribe():
                yield ServerSentEvent(event=event["kind"], data=event["data"])
        return EventStream(producer(), keep_alive=15.0)
```

Any other handler (HTTP POST, internal task, lifecycle hook) can inject `EventQueue` and call `publish(...)` to fan out to every connected SSE client.

## Authorisation

SSE is plain HTTP, so the standard guards work without modification:

```python
@controller("/private/feed")
@use_guards(AuthenticatedGuard)
class PrivateFeedController:
    @get("/")
    async def stream(self) -> EventStream: ...
```

A few SSE-specific notes:

* The browser's `EventSource` constructor **cannot set custom headers** — including `Authorization`. The standard workarounds are session cookies (already sent automatically) or signed query parameters (`?token=...`).
* Native fetch-streaming (`fetch(url, { headers: ... })`) *can* set headers, but you lose `EventSource`'s auto-reconnect — you have to implement it yourself.
* For tokens passed via cookies, make sure the cookie has `SameSite=Lax` (the default) or `SameSite=None; Secure` if the SSE endpoint is on a different origin.

## Testing

A plain `client.get(...)` buffers the whole response, which makes assertions on
a *finite* SSE body fully deterministic: the exact wire bytes, including the
spec-mandated double newline that terminates each event, are what you assert on.

```python
from lauren.testing import TestClient

def test_feed_emits_three_events():
    with TestClient(app) as client:
        r = client.get("/feed/")
    assert r.status_code == 200
    assert r.headers["content-type"] == "text/event-stream; charset=utf-8"

    # Parse the body into individual events. ``parse_sse_body`` is a tiny
    # helper from tests/integration/test_sse.py, ~25 lines of code.
    events = parse_sse_body(r.body)
    assert len(events) == 3
    assert events[0]["event"] == "tick"
    assert events[0]["data"] == '{"seq": 0, "value": 0.0}'
```

For an endless stream — or to assert on events as they arrive — use
`client.stream(...)`. `iter_sse()` yields `lauren.ServerSentEvent` objects, the
client `timeout` bounds the wait for each chunk, and leaving the block delivers
`http.disconnect` so the producer's `finally` runs:

```python
def test_live_feed():
    with TestClient(app) as client:
        with client.stream("GET", "/feed/live") as response:
            events = response.iter_sse()
            first, second = next(events), next(events)
    assert first.event == "tick"
```

`AsyncTestClient` offers the same with `async with client.stream(...)` and
`aiter_sse()`. See the [Testing guide](testing.md#streaming-responses).

## Best practices

* **Always set `id` on resumable events.** Without `id` the browser can't replay `Last-Event-ID` on reconnect. If you don't need resumability, fine — but think about it explicitly.
* **Set `keep_alive` for any long-lived stream.** `15.0` seconds is a safe default for most production proxies.
* **Use `event` names**, not custom JSON discriminators inside `data`. Browsers route on `event:` natively via `addEventListener`, which is much cleaner client-side than parsing `data` and dispatching manually.
* **Disable response buffering** on intermediaries. The headers `EventStream` sets are correct for nginx; if you're behind another proxy (HAProxy, AWS ALB), check its docs for the equivalent opt-out.
* **Cap concurrent streams.** SSE connections are long-lived; without a per-process limit, a misconfigured client can pin file descriptors. Core has no such limit: enforce one in a middleware or guard, or in an upstream load balancer.
* **Serve under HTTP/2 if you can.** HTTP/1.1 limits each origin to ~6 concurrent connections per browser, which SSE streams can quickly saturate. HTTP/2 multiplexes many streams over one TCP connection and removes the limit.
* **Don't put real-time business logic in the producer.** The producer should be a *transport* — pull from a queue, broadcast registry, or database tail and frame as SSE. The work that *generates* events belongs in a service the producer subscribes to.

## Common patterns

### Progress for a long-running job

```python
@get("/jobs/{job_id}/progress")
async def progress(self, job_id: Path[str], jobs: Depends[JobService]) -> EventStream:
    async def producer():
        async for update in jobs.watch(job_id):
            yield ServerSentEvent(
                event=update.kind,                      # "progress" / "complete" / "failed"
                id=str(update.seq),
                data={"percent": update.percent, "message": update.message},
            )
            if update.terminal:
                return                                  # ends the stream cleanly
    return EventStream(producer(), keep_alive=15.0)
```

### AI text-streaming response

```python
@get("/chat/completions/stream")
async def completions(self, llm: Depends[LLMClient]) -> EventStream:
    async def producer():
        async for token in llm.stream_completion(prompt="..."):
            yield ServerSentEvent(event="token", data=token)
        yield ServerSentEvent(event="done", data={"finished": True})
    return EventStream(producer(), keep_alive=10.0)
```

### Server time / heartbeat-only stream

```python
@get("/time")
async def time(self) -> EventStream:
    async def producer():
        while True:
            yield ServerSentEvent(
                event="time",
                data={"now": datetime.now(timezone.utc).isoformat()},
            )
            await asyncio.sleep(1.0)
    return EventStream(producer())
```

## Errors and edge cases

* **No HTTP error codes mid-stream.** Once the response headers are sent (status 200), the protocol is committed. Detect failure conditions in the *producer* and emit an error-event the client will handle:

  <!-- docs-contract: fragment -->
  ```python
  try:
      ...
  except Exception as e:
      yield ServerSentEvent(event="error", data={"message": str(e)})
      return
  ```

* **Validation belongs at the entry point.** Validate query parameters / headers / authentication *before* you `return EventStream(...)` so failures still produce conventional 4xx responses. Once the stream is open, you can no longer change the status code.

* **`StreamingResponse[T]` for typed schemas.** When the stream emits one Pydantic model on every iteration, `StreamingResponse[T]` is more explicit and gets you content negotiation (NDJSON, JSON Lines) for free.

## See also

* [WebSockets](websockets.md) — for bidirectional traffic and binary frames.
* [Request & Response](../core-concepts/request-response.md) — `Response.stream(...)` for non-SSE streaming and `Response.sse(...)` for ad-hoc cases that don't need the keep-alive plumbing.
* [Custom Guards](custom-guards.md) — for HTTP-style authorisation; SSE guards work identically.
* [Reference → Cheat Sheet](../reference/cheat-sheet.md) — one-line reminders for all the streaming primitives.

# WebSockets

> Lauren makes WebSockets a **first-class peer of HTTP**: same module-and-controller mental model, same DI container, same strict-inheritance rule, same in-process test client. Declare a class with `@ws_controller(path)`, annotate its methods with `@on_connect` / `@on_message("event")` / `@on_disconnect`, and the framework builds an immutable dispatch table at startup.

## When to reach for WebSockets

A few signs your feature wants a WebSocket gateway rather than a plain HTTP route:

* The browser needs **server-pushed updates** (live chat, presence, notifications, stock tickers, multiplayer state).
* Each client maintains **session state** the server cares about (current room, subscriptions, cursor positions).
* The traffic is **bidirectional and chatty** — many small messages each way, where the HTTP request/response framing would be wasteful.

For one-way push (server → browser only), [Server-Sent Events](server-sent-events.md) are usually a simpler fit. Reach for WebSockets when the client also needs to send.

## A minimal echo gateway

```python title="app/gateways.py"
from lauren import WebSocket, ws_controller, on_connect, on_message

@ws_controller("/echo")
class EchoGateway:
    @on_connect
    async def joined(self, ws: WebSocket) -> None:
        await ws.accept()
        await ws.send_json({"event": "hello", "msg": "connected"})

    @on_message("ping")
    async def ping(self, ws: WebSocket) -> None:
        await ws.send_json({"event": "pong"})
```

Register the gateway in a module's `controllers` list — exactly the same as an HTTP controller:

```python title="app/main.py"
from lauren import LaurenFactory, module
from .gateways import EchoGateway

@module(controllers=[EchoGateway])
class AppModule:
    pass

import asyncio
app = LaurenFactory.create(AppModule)
# app is an ASGI callable — serve with uvicorn:  uvicorn app.main:app
```

That's it. A WebSocket client connecting to `ws://localhost:8000/echo` receives the `hello` frame on connect and gets a `pong` for every `{"event": "ping"}` it sends.

## What `@ws_controller` does

`@ws_controller(path)` attaches a `WsControllerMeta` payload to the class and **auto-marks the class as `@injectable(scope=Scope.REQUEST)`**. That means:

* Each WebSocket connection gets its own gateway instance.
* The constructor can take any DI dependency — singletons, request-scoped services, the `BroadcastGroup` provider — exactly like an HTTP controller.
* The `path` may contain `{name}` parameters; they're parsed out and made available via `ws.path_params`.
* `@ws_controller` also takes `protocol=`, `limits=`, `heartbeat=`, `on_message_denied=`, `strict_events=`, `validate_outbound=` and `concurrency=` — see [Wire protocols](#wire-protocols-and-subprotocols), [Limits](#limits-and-heartbeats) and [Concurrency](#concurrency-and-cancellation) below.

```python
@ws_controller("/chat/{room_id}")
class ChatGateway:
    def __init__(self, repo: ChatRepository) -> None:
        self.repo = repo

    @on_connect
    async def joined(self, ws: WebSocket) -> None:
        room = ws.path_params["room_id"]
        await ws.accept()
```

## Lifecycle hooks

Three method-level decorators describe a connection's lifecycle:

| Decorator | Runs when | Notes |
|---|---|---|
| `@on_connect` | After the ASGI handshake completes | Call `await ws.accept()` to accept; return without accepting to reject. |
| `@on_message("event")` | A frame with `{"event": "name", ...}` arrives | One method per event name. Multiple decorators stack. |
| `@on_disconnect` | The connection ends: the peer or the server closed it, or its task was cancelled | Once for every connection whose `@on_connect` completed. Exceptions are logged. |
| `@on_error` | Any exception other than `WebSocketDisconnect` escapes a handler | Returning normally resumes the dispatch loop. |

```python
from lauren import on_connect, on_disconnect, on_error, on_message

@ws_controller("/feed")
class FeedGateway:
    @on_connect
    async def joined(self, ws: WebSocket) -> None: ...

    @on_message("subscribe")
    async def subscribe(self, ws: WebSocket, body: Json[Subscribe]) -> None: ...

    @on_message("unsubscribe")
    async def unsubscribe(self, ws: WebSocket) -> None: ...

    @on_disconnect
    async def left(self, ws: WebSocket) -> None: ...

    @on_error
    async def caught(self, ws: WebSocket, exc: Exception) -> None:
        await ws.send_json({"error": {"code": "internal", "message": str(exc)}})
```

## Typed messages with Pydantic

Just like HTTP `Json[Model]`, a `@on_message` handler that takes `body: Json[T]` runs through Pydantic validation. The validator is built **once** at startup; per-frame dispatch is pure traversal.

```python
from pydantic import BaseModel
from lauren import Json

class ChatMessage(BaseModel):
    text: str
    mentions: list[str] = []

@ws_controller("/chat/{room_id}")
class ChatGateway:
    @on_message("chat.send")
    async def send(self, ws: WebSocket, body: Json[ChatMessage]) -> None:
        # body is a fully-validated ChatMessage instance
        ...
```

Wire format: every inbound frame is a JSON object with at least an `event` key. The remaining fields are the Pydantic payload. A frame `{"event": "chat.send", "text": "hi", "mentions": []}` matches the handler above.

### Discriminated unions

For heterogeneous payloads under the same event name, use `Discriminated[A | B, "key"]` — no pydantic required:

```python
from dataclasses import dataclass
from typing import Literal
from lauren import Discriminated, Json, on_message, ws_controller, WebSocket


@dataclass
class ImageEvent:
    kind: Literal["image"] = "image"
    url: str = ""


@dataclass
class TextEvent:
    kind: Literal["text"] = "text"
    content: str = ""


Event = Discriminated[ImageEvent | TextEvent, "kind"]


@ws_controller("/feed")
class FeedGateway:
    @on_message("post")
    async def post(self, ws: WebSocket, body: Json[Event]) -> None:
        if isinstance(body, ImageEvent):
            ...
        else:
            ...
```

Works equally with `TypedDict`, `msgspec.Struct`, and `pydantic.BaseModel` variants.
For the pydantic path, `Annotated[Union[A, B], Field(discriminator="kind")]` is also
accepted.

### The wildcard handler and binary frames

Two reserved event names extend the dispatch surface:

* `@on_message("*")` — matches any event without a more specific handler. Useful for catch-all logging or compatibility shims.
* `@on_message("__binary__")` — receives **binary** frames as raw `bytes` (rather than decoded JSON text frames).

```python
@ws_controller("/files")
class FilesGateway:
    @on_message("__binary__")
    async def chunk(self, ws: WebSocket, data: bytes) -> None:
        # data is the raw bytes from a binary frame.
        ...

    @on_message("*")
    async def fallback(self, ws: WebSocket, body: dict) -> None:
        # Handles any event name we didn't explicitly route above.
        await ws.send_json({"error": "unknown_event"})
```

## The `WebSocket` API

`WebSocket` instances are constructed by the runtime and passed to handlers that declare a `ws: WebSocket` parameter. User code never instantiates the class directly.

### Reception

```python
text = await ws.receive_text()        # next text frame
binary = await ws.receive_bytes()     # next binary frame
data = await ws.receive_json()        # next text frame, JSON-decoded
msg = await ws.receive()              # raw ASGI message
```

The dispatcher already calls these for typed `@on_message` handlers — most user code only needs them for advanced patterns (stream uploads, custom protocols).

### Emission

```python
await ws.send_text("hi")
await ws.send_bytes(b"\x00\x01")
await ws.send_json({"event": "chat.recv", "text": "hi"})
```

`send_json` handles Pydantic models, dataclasses, datetimes, UUIDs, and the rest of Lauren's permissive JSON encoder set.

`await ws.emit(...)` sends a protocol-framed server push — `await ws.emit(TokenUsage(...))` for a type declared with [`@emits`](#outbound-events), `await ws.emit("event", data)` for an explicit name.

Unlike early releases, `send_json(...)` also respects the app-wide encoder you
pass to `LaurenFactory.create(..., json_encoder=...)`. If the rest of your app
uses `OrjsonEncoder`, `MsgspecEncoder`, or `PydanticEncoder`, WebSocket JSON
frames now use the same encoder family instead of silently falling back to the
stdlib path.

### Termination

```python
await ws.close(code=1000, reason="bye")
```

Idempotent — calling `close` after the connection already terminated is a no-op. The close code and reason are preserved on the instance for `@on_disconnect` hooks.

### Properties

| Property | Purpose |
|---|---|
| `ws.path` | Concrete request path (e.g. `/chat/42`). |
| `ws.path_template` | Templated path (e.g. `/chat/{room_id}`). |
| `ws.path_params` | Parsed path parameters as a dict. |
| `ws.headers` | Case-insensitive headers map. |
| `ws.query_string` | Raw query bytes. |
| `ws.state` | Per-connection state — same shape as `Request.state`. |
| `ws.app_state` | Sealed app-level state. |
| `ws.client_subprotocols` | Tuple of subprotocols the client offered. |
| `ws.subprotocol` | The one the server selected (set during `accept()`). |
| `ws.connected` | `True` while the connection is open. |
| `ws.connection_state` | `"connecting"` / `"open"` / `"closed"`. |
| `ws.close_code` / `ws.close_reason` | Filled in on close. |

## Authorisation

Reject unauthenticated connections by `close()`-ing without `accept()`:

```python
@ws_controller("/private")
class PrivateGateway:
    def __init__(self, jwt: JwtService) -> None:
        self.jwt = jwt

    @on_connect
    async def auth(self, ws: WebSocket) -> None:
        token = ws.headers.get("authorization", "")
        if not token.startswith("Bearer "):
            await ws.close(code=4401, reason="unauthorised")
            return
        try:
            claims = self.jwt.decode(token[7:])
        except InvalidToken:
            await ws.close(code=4401, reason="invalid token")
            return
        ws.state.set("user_id", claims["sub"])
        await ws.accept()
```

WebSocket close codes in the **4000–4999** range are reserved for application-defined protocols — `4401` for "unauthorised" is a common convention.

## Broadcasting and rooms

`BroadcastGroup` maintains named sets of subscribers. It's the substrate for chat rooms, presence, real-time dashboards, and any other "fan-out a message to N connections" pattern. An app with a gateway has one shared instance to inject; to replace it, provide your own subclass with `@injectable(provides=[BroadcastGroup])`. A connection leaves its groups when it ends.

```python
from lauren import BroadcastGroup

@ws_controller("/chat/{room_id}")
class ChatGateway:
    def __init__(self, rooms: BroadcastGroup) -> None:
        self._rooms = rooms

    @on_connect
    async def joined(self, ws: WebSocket) -> None:
        await ws.accept()
        room_id = ws.path_params["room_id"]
        await self._rooms.subscribe(room_id, ws)
        await self._rooms.broadcast(
            room_id,
            {"event": "presence", "type": "joined"},
            exclude=ws,
        )

    @on_message("chat.send")
    async def send(self, ws: WebSocket, body: Json[ChatMessage]) -> None:
        room_id = ws.path_params["room_id"]
        await self._rooms.broadcast(
            room_id,
            {"event": "chat.recv", "text": body.text},
            exclude=ws,
        )

    @on_disconnect
    async def left(self, ws: WebSocket) -> None:
        # ``ws`` is unsubscribed after this hook; exclude it from the announcement.
        room_id = ws.path_params.get("room_id")
        if room_id:
            await self._rooms.broadcast(
                room_id,
                {"event": "presence", "type": "left"},
                exclude=ws,
            )

@module(controllers=[ChatGateway])
class AppModule:
    pass
```

`BroadcastGroup` API at a glance:

| Method | Purpose |
|---|---|
| `await group.subscribe(name, ws)` | Add `ws` to `name`. Idempotent. |
| `await group.unsubscribe(name, ws)` | Remove. Safe even if not a member. |
| `await group.unsubscribe_all(ws)` | Leave every group. Runs by itself after `@on_disconnect`. |
| `await group.broadcast(name, msg, *, as_bytes=False, exclude=None)` | Send to every subscriber. Returns the count of frames actually sent. Detects and prunes dead sockets automatically. A message that cannot be encoded raises, and nobody gets it. |
| `await group.emit(name, event, *args, exclude=None)` | Send a named event, in each subscriber's own wire format. Plain gateways get what `ws.emit(event, data)` sends; for Socket.IO see [its guide](socketio.md#broadcasting-with-broadcastgroup). |
| `group.groups()` | List active group names. |
| `group.member_count(name)` | Count subscribers in a group. |

A gateway may subscribe a connection before `ws.accept()`, or leave accepting to the framework. The connection is a member
from then on, but it cannot receive anything yet: a `broadcast` or `emit` sent before `accept()` skips it, does not count
it and does not remove it. Accept first when the client must not miss anything. With `ChannelsModule`, such messages wait
and go out after `accept()`.

**A client that does not read.** All members are sent to at the same time, and the call returns when each has taken the
message. A client can keep its connection open without reading; when its buffers are full, it takes nothing any more.
After `send_timeout` seconds (20 by default) such a client is disconnected with code `1013`, and the call returns.
A Socket.IO client with [recovery](socketio.md) can come back and gets what it missed. The limit applies to one
message, with those that wait in front of it: raise it if your clients need longer, for large messages or on slow
networks. With `None` one client can hold up everybody who writes to the room, until the app's
[`send_timeout`](#clients-that-take-nothing) ends it.

```python
from lauren import BroadcastGroup, injectable


@injectable(provides=[BroadcastGroup])
class Rooms(BroadcastGroup):
    send_timeout = 60.0
```

List the class in the `providers` of a module. With `ChannelsModule` a broadcast never waits for clients; its own
[`send_timeout`](channels.md#slow-clients) applies.

### Multi-worker production

The default `BroadcastGroup` connects the clients of **one process**. Import `ChannelsModule` with a networked backend and the injected `BroadcastGroup` reaches every worker, with no change to the gateway:

<!-- docs-contract: fragment -->
```python
from lauren import ChannelsModule

@module(imports=[ChannelsModule.for_root(pubsub=MyPubSub(url))], controllers=[ChatGateway])
class AppModule: ...
```

Its groups are then topics of [Real-Time Channels](channels.md), which also bring presence, private messages to a user, join policies and bounded buffers for slow clients. `members`, `member_count` and the count `broadcast` returns still describe the local process.

## Connection-scoped state

`ws.state` is a `State` instance — same surface as `request.state` on the HTTP side. Use it to stash per-connection data that handlers should re-read on every frame:

```python
@ws_controller("/feed")
class FeedGateway:
    @on_connect
    async def joined(self, ws: WebSocket) -> None:
        await ws.accept()
        ws.state.set("subscribed_topics", set())

    @on_message("subscribe")
    async def subscribe(self, ws: WebSocket, body: Json[SubscribeMsg]) -> None:
        topics = ws.state.get("subscribed_topics")
        topics.add(body.topic)

    @on_message("unsubscribe")
    async def unsubscribe(self, ws: WebSocket, body: Json[UnsubscribeMsg]) -> None:
        topics = ws.state.get("subscribed_topics")
        topics.discard(body.topic)
```

For *application*-level data that's read-only after startup (config, registries), inject providers via the gateway's constructor instead.

## Real-world: AI agent event push

An AI chat backend can use a WebSocket gateway as a live side-channel for agent observability events — tool calls, token usage, balance changes — while the primary response flows over SSE.

### The problem

Browsers cannot set custom HTTP headers during a WebSocket upgrade (the `Upgrade` request is browser-controlled). Passing credentials in the URL query string is therefore the standard workaround for authenticated WebSocket connections.

The backend solves this with two endpoints:

1. `POST /api/banking/ws-token` — issues a short-lived, HMAC-signed token (120-second TTL). The browser calls this over the already-authenticated HTTP path before opening the socket.
2. `WS /ws/banking?token=<token>` — the gateway reads the token from the query string, verifies it, and accepts.

### Token issuance (HTTP → WebSocket handoff)

```python title="app/ws/ws_token_controller.py"
@use_guards(SignatureGuard)
@controller("/api/banking")
class WsTokenController:
    def __init__(self, token_service: WsTokenService) -> None:
        self._svc = token_service

    @post("/ws-token")
    async def issue_token(self, body: Json[WsTokenRequest]) -> dict:
        token = self._svc.create_token(body.user_id)
        return {"token": token, "expires_in": 120}
```

### The gateway

`BankingWsGateway` uses Lauren's `Query[str]` extractor to pluck the token from the query string — no `@on_connect` body parsing needed:

```python title="app/ws/ws_gateway.py"
from lauren import Query
from lauren.websockets import WebSocket, WebSocketDisconnect, on_connect, on_disconnect, ws_controller

from app.ws.event_forwarder import EventForwarder
from app.ws.token_service import WsTokenService


@ws_controller("/ws/banking")
class BankingWsGateway:
    def __init__(self, forwarder: EventForwarder, token_service: WsTokenService) -> None:
        self._forwarder = forwarder
        self._token_service = token_service
        self._user_id: str | None = None

    @on_connect
    async def connect(self, ws: WebSocket, token: Query[str]) -> None:
        user_id = self._token_service.verify_token(token)
        if not user_id:
            await ws.close(code=4401, reason="invalid or expired token")
            raise WebSocketDisconnect("unauthorized", close_code=4401)
        self._user_id = user_id
        await self._forwarder.register(user_id, ws)

    @on_disconnect
    async def disconnect(self, ws: WebSocket) -> None:
        if self._user_id:
            await self._forwarder.unregister(self._user_id, ws)
```

Two points worth noting:

* The gateway is `Scope.REQUEST` (the `@ws_controller` default) — each connection has its own instance, so `self._user_id` is connection-private.
* Authentication is entirely in `@on_connect`. If verification fails the connection is closed before `register()` is ever called.

### EventForwarder — the signal-to-socket bridge

`EventForwarder` is a **singleton** that holds all live WebSocket registrations and subscribes to `SignalBus` events in its constructor (the event classes are the application's own, defined in the [Signals guide](signals.md#application-defined-events)):

```python title="app/ws/event_forwarder.py"
from lauren import Scope, injectable
from lauren.websockets import WebSocket

from app.ai.events import AgentRunComplete, ModelCallComplete, ToolCallComplete, ToolCallStarted
from app.ai.signals import signal_bus
from app.banking.bank_db import BankDatabase, Transaction
from app.ws.context import current_user_id


@injectable(scope=Scope.SINGLETON)
class EventForwarder:
    def __init__(self, db: BankDatabase) -> None:
        self._connections: dict[str, list[WebSocket]] = {}
        self._lock = asyncio.Lock()

        # Register agent lifecycle signal handlers once at construction time.
        signal_bus.on(ModelCallComplete)(self._on_model_complete)
        signal_bus.on(ToolCallStarted)(self._on_tool_started)
        signal_bus.on(ToolCallComplete)(self._on_tool_complete)
        signal_bus.on(AgentRunComplete)(self._on_run_complete)

        # Balance changes broadcast to ALL connected users.
        db.add_transfer_listener(self._on_transfer)

    async def register(self, user_id: str, ws: WebSocket) -> None:
        async with self._lock:
            self._connections.setdefault(user_id, []).append(ws)

    async def unregister(self, user_id: str, ws: WebSocket) -> None:
        async with self._lock:
            bucket = self._connections.get(user_id)
            if bucket and ws in bucket:
                bucket.remove(ws)

    async def send_to_user(self, user_id: str, payload: dict) -> None:
        """Unicast to every socket registered for this user; prune dead ones."""
        async with self._lock:
            targets = list(self._connections.get(user_id, []))
        dead: list[WebSocket] = []
        for ws in targets:
            try:
                await ws.send_json(payload)
            except Exception:
                dead.append(ws)
        if dead:
            async with self._lock:
                bucket = self._connections.get(user_id, [])
                for ws in dead:
                    if ws in bucket:
                        bucket.remove(ws)

    async def broadcast(self, payload: dict) -> None:
        """Multicast to every connected socket across all users."""
        async with self._lock:
            all_ws = [ws for bucket in self._connections.values() for ws in bucket]
        for ws in all_ws:
            try:
                await ws.send_json(payload)
            except Exception:
                pass  # dead socket — ignored; cleanup happens on the user's next send

    async def _on_model_complete(self, event: ModelCallComplete) -> None:
        user_id = current_user_id.get()          # ContextVar set by the HTTP handler
        if not user_id:
            return
        usage = event.usage
        await self.send_to_user(user_id, {
            "type": "token_usage",
            "model": event.model,
            "input_tokens": usage.input_tokens if usage else 0,
            "output_tokens": usage.output_tokens if usage else 0,
            "cost_usd": event.cost_usd,
        })

    async def _on_transfer(self, tx: Transaction, from_balance: float, to_balance: float) -> None:
        await self.broadcast({
            "type": "balance_changed",
            "from_user": tx.from_user,
            "to_user": tx.to_user,
            "amount": tx.amount,
            "balances": {tx.from_user: from_balance, tx.to_user: to_balance},
        })
```

!!! tip
    [Channels](channels.md) do this for you, on every worker: `identify(ws, user_id)` and `send_to_user(user_id, ...)`.

Key design decisions:

* **Dead-socket pruning inside `send_to_user`.** Rather than a background sweeper, dead sockets are detected and removed lazily on the next send attempt. This keeps the cleanup O(1) per message.
* **`broadcast` swallows send errors.** Balance-changed notifications are best-effort; a failing socket is cleaned up the next time `send_to_user` runs for that user.
* **Constructor wiring.** Registering signal handlers in `__init__` makes the wiring explicit and DI-traceable — no `@post_construct` or startup hook needed.

### Routing events to the right user with `ContextVar`

The HTTP chat handler sets a `ContextVar` **before** calling `AgentRunner.run()`. `SignalBus.emit` uses `asyncio.gather` internally, which copies the current `contextvars.Context` into every spawned coroutine — so signal handlers fired inside the agent loop automatically inherit the right `user_id`:

```python title="app/ws/context.py"
from contextvars import ContextVar

# Holds the authenticated user_id for the duration of an agent run.
# asyncio.gather() copies ContextVar state into spawned tasks, so
# this value is visible inside SignalBus handlers called via emit().
current_user_id: ContextVar[str | None] = ContextVar("ws_current_user_id", default=None)
```

```python title="app/ai/chat_banking_controller.py (excerpt)"
async def generate():
    current_user_id.set(account.user_id)   # ← pins the user for signal handlers
    response = await self._runner.run(
        self._crm_agent,
        full_prompt,
        execution_context=exec_ctx,
    )
    ...
```

!!! note "Why not reset() the ContextVar?"
    `EventStream`'s keep-alive path wraps each `__anext__()` in a fresh `asyncio.Task`. Every task gets a **copy** of the context at the point it's spawned, so `reset()` with a `Token` from a different task raises `ValueError("created in a different Context")`. Since each task's context copy is discarded automatically on exit, no manual reset is needed.

### Module wiring

```python title="app/ws/ws_module.py"
@module(
    imports=[CryptoModule, BankingModule],
    providers=[EventForwarder, WsTokenService],
    controllers=[BankingWsGateway, WsTokenController],
    exports=[EventForwarder],
)
class WsModule:
    pass
```

`EventForwarder` is exported so `AIModule` (which owns the chat controller that sets the `ContextVar`) can import it if needed. `BankingModule` is imported to satisfy `EventForwarder`'s `BankDatabase` dependency.

See the [Signals guide](signals.md#real-world-routing-agent-signals-to-websocket-clients) for the corresponding `SignalBus` setup.

---

## Strict inheritance — opt-in only

Like every other class-level decorator in Lauren, `@ws_controller` does **not** propagate to subclasses. A subclass that wants to be a gateway has to redecorate.

```python
@ws_controller("/v1/chat")
class ChatV1: ...

class ChatV2(ChatV1):
    pass    # NOT a gateway. Registering it raises MetadataInheritanceError.

@ws_controller("/v2/chat")
class ChatV2(ChatV1):
    pass    # OK — explicit opt-in.
```

Method-level markers (`@on_connect`, `@on_message`, `@on_disconnect`, `@on_error`) attach to the function itself. A subclass that **overrides** a method without re-applying the decorator loses the marker — symmetric with how `@get` and `@post` work on HTTP controllers.

See [Class Inheritance Rules](../core-concepts/inheritance.md) for the full justification.

## Error handling

Lauren ships four WebSocket-specific error classes, all subclassing `WebSocketError`:

| Class | Meaning |
|---|---|
| `WebSocketError` | Base class. |
| `WebSocketDisconnect(close_code=...)` | The peer closed. Raised by `ws.receive_*` calls; treat as the loop-exit signal. |
| `WebSocketValidationError` | A frame failed Pydantic validation. The runtime sends a structured error frame back to the client and continues. |
| `WebSocketRouteNotFoundError` | No gateway matched the path during the handshake. |

`@on_error` is the catch-all hook for **anything else** raised inside a `@on_message` handler. Returning normally from `@on_error` resumes the dispatch loop — useful for sending error frames without dropping the connection:

```python
@on_error
async def caught(self, ws: WebSocket, exc: Exception) -> None:
    await ws.send_json({
        "error": {
            "code": "internal_error",
            "message": str(exc),
        }
    })
```

## Testing

Drive a real app through `WsTestClient` — no real socket, no timing flakiness:

```python
import asyncio
from lauren import LaurenFactory, module
from lauren.testing import WsTestClient
from app.gateways import EchoGateway

@module(controllers=[EchoGateway])
class AppModule:
    pass

async def test_ping_pong():
    app = LaurenFactory.create(AppModule)
    client = WsTestClient(app)
    async with client.connect("/echo") as ws:
        # ``hello`` event from @on_connect:
        hello = await ws.receive_json()
        assert hello["event"] == "hello"
        # Round-trip:
        await ws.send_json({"event": "ping"})
        reply = await ws.receive_json()
        assert reply["event"] == "pong"
```

Connection options include `headers={...}`, `subprotocols=[...]`, and `query_string="..."`, mirroring what a real client would send. The session context-manager guarantees the server task is awaited at exit, so any unhandled server-side exception propagates into the test harness instead of getting silently swallowed.

Sessions have helpers for the [request/reply](#replies-and-acknowledgements) flow:

```python
client = WsTestClient(app, timeout=5.0)               # bounds every wait (default 2 seconds)
async with client.connect("/chat/1") as ws:
    history = await ws.request("history.get", {"limit": 10})   # sends a fresh ref, returns the reply's data
    await ws.send_event("generate", {"text": "hi"}, ref="7")
    token = await ws.expect_event("token", timeout=1.0)        # skips other frames, which stay buffered
    await ws.cancel("7")                                       # the $cancel control frame
```

`request` raises `WsReplyError` (`.code`, `.error`, `.frame`) when the reply says
`ok: false` and `TimeoutError` when nothing arrives; `expect_event` returns the
event's `data`. Sessions validate outbound `@emits` payloads, so a wrong payload
fails the test instead of a client. `TestClient.websocket_connect(...)` sessions
have the same helpers, synchronously.

## Rejection patterns

There are three idiomatic ways to reject a connection inside `@on_connect`:

| Pattern | Code | Notes |
|---------|------|-------|
| `close()` then `return` | `await ws.close(code=4401); return` | Preferred. Sends close frame, exits hook cleanly. |
| `raise WebSocketDisconnect` | `raise WebSocketDisconnect("reason", close_code=4401)` | Equivalent — the runtime sends the close frame for you. |
| `close()` then `raise` | `await ws.close(...); raise WebSocketDisconnect(...)` | Also safe. The runtime detects the connection is already closed and skips the second close frame. |

All three patterns produce the same client-visible close code. Mixing `close()` with `raise WebSocketDisconnect` in the same handler is safe because Lauren tracks connection state internally and never sends a duplicate close frame to the ASGI transport.

## Guards & Interceptors

`@use_guards` and `@use_interceptors` work on gateways at two levels, and *when*
they run depends on where they are declared:

| Declared on | Guards run | Interceptors wrap |
|---|---|---|
| `global_ws_guards` / `global_ws_interceptors` | once, before accepting the connection | `@on_connect` |
| the `@ws_controller` class | once, before accepting the connection | `@on_connect` |
| the `@on_connect` method | once, after the global and class guards | `@on_connect`, inside the class-level ones |
| an `@on_message` method | **for every frame** routed to that handler | only that handler |

Connection-level guards run *before* accepting the connection — rejected
clients never complete the handshake (close code `1008`, with the guard's
`deny_error` code — `"forbidden"` by default — as the close reason; see
[Custom Guards](custom-guards.md#choosing-the-denial-error)).

```python
from lauren import (
    injectable, Scope, use_guards, use_interceptors,
    ws_controller, on_connect, WebSocket, WsConnectionContext,
)

@injectable(scope=Scope.SINGLETON)
class TokenGuard:
    async def can_activate(self, ctx: WsConnectionContext) -> bool:
        return ctx.request.headers.get("x-token") == "valid"

@use_guards(TokenGuard)
@ws_controller("/secure")
class SecureGateway:
    @on_connect
    async def on_open(self, ws: WebSocket) -> None:
        await ws.send_json({"event": "welcome"})
```

Guards receive a [`WsConnectionContext`](../reference/reflect.md) which
duck-types with `ExecutionContext` — the same guard class works for both HTTP and
WebSocket without modification.

Apply guards across every gateway in the application with `global_ws_guards`:

```python
app = LaurenFactory.create(AppModule, global_ws_guards=[TokenGuard])
```

Guard and interceptor classes are registered with the DI container
automatically, exactly like HTTP route guards — they do not need to be listed in
a module's `providers`.

### Per-message guards and interceptors

Protect a privileged event by decorating its handler. The guard runs for every
frame routed to the handler, after the payload has been validated, and receives
a `WsMessageContext` — a `WsConnectionContext` plus the frame's `event`, the
validated `payload`, the handler in `handler_func`, and the class and method
`@set_metadata` merged (the method wins):

```python
from dataclasses import dataclass

from lauren import (
    CallHandler, Json, WebSocket, WsMessageContext,
    on_message, set_metadata, use_guards, use_interceptors, ws_controller,
)

@dataclass
class Kick:
    user_id: str

class ModeratorOnly:
    async def can_activate(self, ctx: WsMessageContext) -> bool:
        return ctx.connection.state.get("role") == ctx.get_metadata("role")

class Audit:
    async def intercept(self, ctx: WsMessageContext, call_handler: CallHandler):
        result = await call_handler.handle()   # the handler's raw return value
        print("audited", ctx.event, ctx.payload)
        return result

@ws_controller("/room/{room_id}")
class RoomGateway:
    @on_message("room.kick")
    @use_guards(ModeratorOnly)
    @use_interceptors(Audit)
    @set_metadata("role", "moderator")
    async def kick(self, ws: WebSocket, body: Json[Kick]) -> None: ...
```

Per frame, the order is: payload validation → the handler's guards → its
interceptors (outermost first) → the handler. A guard that returns `False`
answers with an error frame and the handler does **not** run; the connection
stays open, exactly like a validation error:

```json
{"error": {"code": "forbidden", "message": "guard ModeratorOnly denied the message",
           "detail": {"guard": "ModeratorOnly", "event": "room.kick"}}}
```

A guard that declares `deny_error` (e.g. `deny_error = UnauthorizedError`)
answers with that error's code instead of `forbidden`. A guard may also raise an
`HTTPError` (for example `UnauthorizedError("token expired")`) to answer with
that error's envelope. Any other exception is treated
like a handler error (`@on_error`, or an `internal error` frame) — the handler
still does not run. Unlike HTTP, a WS interceptor's `call_handler.handle()`
returns the handler's raw return value: a WebSocket has no `Response`.

### What is rejected at startup

Placements that WebSockets cannot honour fail `LaurenFactory.create` instead of
being silently ignored:

| Declaration | Error |
|---|---|
| `@use_middlewares` on any hook method — frames have no middleware chain | `MiddlewareConfigError` |
| `@use_guards` on `@on_disconnect` / `@on_error` | `GuardConfigError` |
| `@use_interceptors` on `@on_disconnect` / `@on_error` | `InterceptorConfigError` |
| `@use_exception_handlers` on any hook method — handle WS errors in `@on_error` | `ExceptionHandlerConfigError` |
| `@use_encoder` on any hook method — frames use the app `json_encoder` | `DecoratorUsageError` |
| `@use_guards` / `@use_interceptors` / `@use_middlewares` on a Socket.IO `@on_socketio_event` handler | `GuardConfigError` / `InterceptorConfigError` / `MiddlewareConfigError` (at class decoration) |

Class-level `@use_middlewares` on a gateway logs a startup warning; it is stored for introspection
(`reflect_middlewares`) and never runs — use guards and interceptors for
WebSocket cross-cutting concerns.

See [Custom Guards → WebSocket gateways](custom-guards.md#guards-on-websocket-gateways)
for the full pattern including interceptors, metadata access, and testing.

## Replies and acknowledgements

A handler's **return value is its reply**. Give a frame an optional `ref` — a
correlation id, a string of up to 64 characters or an integer — and the client
gets exactly one frame back: the value, an acknowledgement, or the error. No more
hand-written `{"id": ...}` plumbing.

| Direction | Frame |
|---|---|
| client → server | `{"event": "history.get", "data": {"limit": 10}, "ref": "42"}` |
| reply (ok) | `{"event": "history.get", "ref": "42", "ok": true, "data": [...]}` |
| acknowledgement | `{"event": "typing", "ref": "43", "ok": true, "data": null}` — the handler returned `None` |
| reply (error) | `{"event": "history.get", "ref": "42", "ok": false, "error": {"code", "message", "detail"}}` |
| server push | `{"event": "token_usage", "data": {...}}` |
| error without a `ref` | `{"error": {"code", "message", "detail"}}` |

The `error` object is the one HTTP uses (`LaurenError.to_payload()["error"]`): a
`WebSocketError` or an `HTTPError` raised by the handler keeps its own `code`, a
validation failure is `websocket_validation_error`, a denied per-message guard is
`forbidden`, and any other exception is `internal_error` — its message never
leaves the server. The connection stays open after every error reply.

<!-- docs-contract: run -->
```python
from dataclasses import dataclass

from lauren import Json, LaurenFactory, WsReply, module, on_message, ws_controller
from lauren.testing import WsReplyError, WsTestClient


@dataclass
class Page:
    limit: int


@ws_controller("/messages/{room_id}")
class MessagesGateway:
    @on_message("history.get")                       # reply="auto" (the default)
    async def history(self, body: Json[Page], room_id: str) -> list[dict]:
        return [{"room": room_id, "n": n} for n in range(body.limit)]

    @on_message("typing", reply="never")             # fire-and-forget, even if the client sends a ref
    async def typing(self) -> None: ...

    @on_message("ping", reply="always")              # replies even without a ref
    async def ping(self) -> dict:
        return {"pong": True}

    @on_message("rename")
    async def rename(self) -> WsReply:
        return WsReply({"name": "new"}, event="renamed")   # choose the reply's event name


@module(controllers=[MessagesGateway])
class MessagesModule: ...


messages_app = LaurenFactory.create(MessagesModule)
async with WsTestClient(messages_app).connect("/messages/r1") as ws:
    rows = await ws.request("history.get", {"limit": 2})   # sends a ref, returns the reply's data
    assert rows == [{"room": "r1", "n": 0}, {"room": "r1", "n": 1}]
    try:
        await ws.request("history.get", {"limit": "many"})
    except WsReplyError as error:                           # an ok=false reply
        assert error.code == "websocket_validation_error"
```

| Inbound `ref` | `reply=` | Handler outcome | Frame sent |
|---|---|---|---|
| present | `auto` / `always` | returns `x` | `{"event", "ref", "ok": true, "data": x}` |
| present | `auto` / `always` | returns `None` | the same with `"data": null` (the ack) |
| present | `auto` / `always` | raises a `WebSocketError` / `HTTPError` | `{"event", "ref", "ok": false, "error": …}` |
| present | `auto` / `always` | raises anything else | the same with `internal_error` (`@on_error` still runs) |
| absent | `auto` | any | **nothing** — exactly 1.x behaviour; errors are uncorrelated error frames |
| absent | `always` | returns `x` | `{"event", "ok": true, "data": x}` (no `ref` key) |
| any | `never` | any | nothing; errors are still reported, uncorrelated |

Event names beginning with `$` are reserved for control frames (`$cancel`,
`$heartbeat`, `$heartbeat_ack`); declaring `@on_message("$x")` fails
`LaurenFactory.create` with `StartupError` (`detail.reason="ws_reserved_event"`).
The `ref` field can be renamed on the wire with `JsonEnvelopeProtocol(ref_field="id")`.

## Outbound events

Declare the events a gateway pushes with `@emits` and send them with `ws.emit`:

```python
from dataclasses import dataclass

from lauren import WebSocket, emits, on_message, ws_controller


@dataclass
class TokenUsage:
    model: str
    input_tokens: int
    output_tokens: int


@emits(TokenUsage, event="token_usage")         # stacking accumulates
@ws_controller("/ws/assistant")
class AssistantGateway:
    @on_message("run")
    async def run(self, ws: WebSocket) -> None:
        await ws.emit(TokenUsage(model="m", input_tokens=10, output_tokens=3))   # the event comes from the registry
        await ws.emit("balance_changed", {"amount": 5})                          # the untyped form
```

`ws.emit` encodes through the gateway's protocol and the app's JSON encoder, so
the frame is `{"event": "token_usage", "data": {...}}` for the default protocol.
The registry is attached to the connection: code outside the gateway that holds
the `WebSocket` (an event forwarder, say) behaves the same.

* `@ws_controller(..., strict_events=True)` makes emitting an event name the
  gateway never declared raise `WebSocketError`; emitting an object whose type
  has no `@emits` always does.
* `@ws_controller(..., validate_outbound=True)` validates declared payloads
  before they are sent (`WebSocketValidationError`). The default is **on** under
  `debug=` and in `WsTestClient` sessions and **off** in production.
* Two `@emits` with the same event, or one type under two events, fail startup
  with `detail.reason="ws_duplicate_emit"`. `@emits` is read from the gateway's
  own `__dict__` — a subclass declares its own.

## Wire protocols and subprotocols

The frames above are the default `JsonEnvelopeProtocol` (`"lauren.json.v1"`).
The wire format of a gateway is a `WsProtocol` — an object with `decode`,
`encode_event`, `encode_reply`, `encode_error`, `heartbeat` and an `on_open`
handshake hook — chosen per gateway:

```python
from lauren import InboundFrame, RawTextProtocol, WebSocket, on_message, ws_controller


@ws_controller("/raw", protocol=RawTextProtocol())
class RawGateway:
    @on_message("*")                                   # every text frame, undecoded
    async def any_frame(self, ws: WebSocket, frame: InboundFrame) -> None:
        await ws.send_text(frame.data.upper())
```

Built in: `JsonEnvelopeProtocol(ref_field="ref")`, `RawTextProtocol()` and
`SocketIOProtocol(ping_interval=25.0, ping_timeout=20.0, max_payload=1_000_000, max_attachments=10, namespace="/")`
(what `@socketio_controller` uses — see [Socket.IO](socketio.md)). Write your own
for MessagePack or another framing: a protocol is shared by every connection, so
keep per-connection state on `ws.state`. An object that is not a valid protocol
fails startup (`detail.reason="ws_protocol_invalid"`). Parameters annotated
`InboundFrame` receive the decoded frame (`event`, `data`, `ref`, `raw`). The `ref` your `decode` sets must be
a string, an integer or `None` (the client expects no reply); `$cancel` finds a frame by comparing it with `==`.

**Subprotocols.** When the client sends `Sec-WebSocket-Protocol`, `accept()`
selects the first of the protocol's `subprotocols` that the client offered (the
JSON envelope accepts `"lauren.json.v1"` and clients that offer none; an explicit
`ws.accept(subprotocol=...)` always wins). A protocol whose `subprotocols` does
not include `""` rejects a client that offers none of them with close code `1002`.

## Limits and heartbeats

```python
from lauren import WsLimits, ws_controller


@ws_controller(
    "/chat",
    limits=WsLimits(max_message_bytes=64_000, messages_per_second=20, burst=40, idle_timeout=120.0),
    heartbeat=30.0,
)
class LimitedGateway: ...
```

| Limit | Behaviour | Close code |
|---|---|---|
| `max_message_bytes` | a frame larger than the limit closes the connection (`message_too_big`) | `1009` |
| `messages_per_second` / `burst` | a token bucket per connection; a frame over budget is dropped and answered with a `rate_limited` error (correlated when it has a `ref`); a client that keeps going until it is `burst` frames over budget is closed | `1008` |
| `idle_timeout` | no inbound frame for N seconds closes the connection | `1001` |
| `heartbeat=` | every N seconds the protocol's heartbeat frame is sent — `{"event": "$heartbeat"}` for the JSON envelope; a client's `$heartbeat` is answered with `$heartbeat_ack`. Off by default for the JSON envelope; a protocol that waits for an acknowledgement (Socket.IO's `PONG`) closes the connection when it is missing | `1001` |

`LaurenFactory.create(..., ws_limits=WsLimits(...))` is the app-wide default; a
gateway's own `limits=` wins. `on_message_denied="close"` closes the connection
(`1008`) when a per-message guard denies a frame instead of answering with an
error. A sequential handler that is still running cannot read frames, so a
missed heartbeat acknowledgement is not held against the client meanwhile.

A client that takes nothing is disconnected as well: the close frame gets one second to go out, and a heartbeat with an
acknowledgement has to be taken within its timeout. With uvicorn the TCP connection ends at once. Other servers keep the
socket until the client reads or leaves, but the handler, the groups and the request-scoped providers are released.

### Clients that take nothing

A client can keep its connection open without reading. Once the buffers are full, whatever is sent to it waits. After
`send_timeout` seconds (60 by default) lauren gives such a client up, on WebSockets as well as for event streams,
downloads and all other responses:

<!-- docs-contract: fragment -->
```python
app = LaurenFactory.create(AppModule, send_timeout=120.0)  # None: no limit
```

- A `send` that waits in a WebSocket handler raises `ConnectionAbortedError`, `@on_disconnect` runs with code `1013`, and
  the producer of a stream is closed as it is when a client leaves.
- A client that reads slowly is left alone. On uvicorn without TLS, any progress counts; on other systems than Linux it
  is seen only when the system takes more data, which can be a megabyte at a time. Elsewhere lauren cannot see it, so a
  message gets one more second for every 8 KB.
- A client that takes a little every minute keeps its connection. Limit the number of connections per client in your
  proxy if that matters to you.
- A phone that sleeps for longer than that with a full buffer has to reconnect. For event streams, support
  `Last-Event-ID`.

These are *application* limits. Transport-level pings stay the ASGI server's
job: `uvicorn --ws-ping-interval --ws-ping-timeout`, hypercorn's
`websocket_ping_interval`, granian's `--ws-ping-interval`.

## Concurrency and cancellation

By default a connection handles **one frame at a time**: a handler that streams
a 30-second completion delays the next frame — including the client's "stop"
request. Opt in to concurrency per gateway:

```python
from lauren import Json, WebSocket, WsConcurrency, on_message, ws_controller


@ws_controller("/assistant", concurrency=WsConcurrency(max_in_flight=8, ordered=("chat.send",)))
class ConcurrentAssistant:
    @on_message("generate")
    async def generate(self, ws: WebSocket, body: Json[dict]) -> None:
        async for token in self.llm.stream(body["text"]):
            await ws.emit("token", {"text": token})
```

```text
client → {"event": "generate", "ref": "17", "data": {"text": "…"}}
client → {"event": "$cancel", "ref": "17"}           # read immediately; the handler is cancelled
server → {"event": "generate", "ref": "17", "ok": false, "error": {"code": "cancelled", ...}}
```

* Up to `max_in_flight` frames run at once. When the limit is reached the
  reader stops reading (it looks ahead by at most `max_in_flight` frames), so a
  slow server pushes back on the transport instead of buffering without bound.
* On Python 3.12+ a handler starts as its frame is read and runs up to its first
  `await` that has to wait; one that never waits has answered before the next frame is read.
* `$cancel` cancels the frame with that `ref`, running or still queued: the
  handler sees `asyncio.CancelledError`, the client gets a `cancelled` error reply
  (nothing for a `reply="never"` handler). An unknown `ref` is ignored.
* `ordered=("a", "b")` makes those events run strictly one after another in
  arrival order (one FIFO lane); everything else interleaves.
  `ordering_key=lambda event, data: data["room"]` is the general form: frames with
  equal keys run FIFO, `None` means unordered.
* On disconnect every in-flight frame is cancelled and given `drain_timeout`
  seconds (default 5) before `@on_disconnect` runs, then the request scope is torn down.
* **Request-scoped providers stay per connection**, so concurrent handlers share
  them — keep them safe to share (or use singletons with their own locks). Sends
  on one connection are serialised while concurrency is on.
* `max_in_flight=1` (the default) is today's sequential loop, with no extra cost.

## When the app shuts down

`app.shutdown()` tells every WebSocket connection to end: the frame being handled is finished, the client gets a close frame, then `@on_disconnect` and the scope teardown run as usual. `ws_shutdown=` says how:

<!-- docs-contract: fragment -->
```python
from lauren import LaurenFactory, WsShutdown

app = LaurenFactory.create(
    AppModule,
    ws_shutdown=WsShutdown(code=1012, reason="deploy", grace=5, spread=3),
)
```

| Field | Default | Meaning |
|---|---|---|
| `code` | `1001` | `1001` (going away), `1012` (service restart), `1013` (try again later), `1000`, or a code of your own in `3000`-`4999` |
| `reason` | `"server shutting down"` | at most 123 bytes in UTF-8 |
| `grace` | `5.0` | seconds each connection has, once told to close, for its running handler, `@on_disconnect` and teardown; then its task is cancelled |
| `spread` | `0.0` | tell the connections one after the other over this many seconds, so that the clients do not all reconnect at once |

* `drain_timeout` of `shutdown()` bounds the whole: if `spread + grace` is longer, the spread is shortened first. A connection cut short may miss part of its cleanup.
* With `WsConcurrency`, the frames that were already read finish too.
* A handler that works for a long time can [end itself](server-sent-events.md#ending-long-work-yourself): `ctx.stopping` of its `ctx: RequestContext` turns `True`, and what it still sends arrives before the close frame.
* New upgrades are refused with a `503`, or a rejected handshake (`403`) on servers without the ASGI extension `websocket.http.response`.
* `app.begin_draining()` alone only fails readiness: connections stay open and upgrades are accepted.
* Socket.IO and channel connections are included. Socket.IO clients see the transport close, without a `disconnect` packet, and reconnect by themselves. A connection with several [namespaces](socketio.md#namespaces) is one connection here: it closes once, after the handlers of every namespace finished. Mounted Lauren apps are included, each with its own `ws_shutdown=`.

### Servers that close the connections first

On SIGTERM, uvicorn closes every WebSocket itself (`1012`, no reason, all at once) and sends `lifespan.shutdown` only when the connections are gone. `app.shutdown()` then finds nothing to close, and `ws_shutdown=` has no effect. Hypercorn also sends `lifespan.shutdown` last. The app has to act **before** the server does.

**uvicorn:** `hand_over=True` ends WebSocket connections and event streams on the signal and then calls uvicorn's own handler:

<!-- docs-contract: fragment -->
```python
from lauren.signals import StartupComplete, install_signal_handlers

@app.signals.on(StartupComplete)
async def handle_signals(event: StartupComplete) -> None:
    install_signal_handlers(app, hand_over=True, shutdown_delay=5)
```

Install it while the app starts, as here: uvicorn's handlers are in place then. During `shutdown_delay` readiness fails and everything is still served. A second signal goes straight to uvicorn. Without `hand_over=True`, the handlers replace uvicorn's, and the server keeps running after the app has stopped; a `RuntimeWarning` says so.

**hypercorn:** start it from Python with `serve_hypercorn`:

<!-- docs-contract: fragment -->
```python
import asyncio

from hypercorn.config import Config
from lauren.servers import serve_hypercorn

config = Config()
config.bind = ["0.0.0.0:8000"]
config.graceful_timeout = 20  # seconds the remaining requests have; hypercorn's default is 3

asyncio.run(serve_hypercorn(app, config, shutdown_delay=5))
```

On the first signal readiness fails and everything is still served for `shutdown_delay` seconds. Then `app.close_connections()` runs and hypercorn stops accepting connections. Requests that are still open, such as downloads, get `graceful_timeout` seconds and are then cancelled. `app.shutdown()` runs last. A second signal skips the waiting and cancels the open requests at once. The server also stops this way after `config.max_requests`.

The `hypercorn` command cannot do this. On Python 3.12.1 or newer, hypercorn (0.18) waits for every open connection *before* its `graceful_timeout` starts, whatever the app. One client that stays connected keeps the server running, further signals are ignored, and `lifespan.shutdown` never arrives. `install_signal_handlers` cannot call hypercorn's own handler, which belongs to the event loop, and warns if you try.

`serve_hypercorn` runs one process and needs a Lauren app as the outermost one. For several workers, start several processes, for example as replicas.

**Your own runner:** await `app.close_connections()` before the server stops. With hypercorn that is the place for it when another ASGI app wraps yours:

<!-- docs-contract: fragment -->
```python
from hypercorn.asyncio import serve

async def stop_requested() -> None:
    await sigterm.wait()  # an asyncio.Event that your signal handler sets
    await app.close_connections()

await serve(wrapped_app, config, shutdown_trigger=stop_requested)
```

This does not bound the other requests: a stream that is neither finite nor set to end still keeps hypercorn running.

`close_connections()` ends the WebSocket connections and the [event streams that are to end](server-sent-events.md#when-the-app-shuts-down) (`on_shutdown="end"`, and those of channels), which keep a server running just as long. It does not wait for other responses; the server does. `close_websockets()` does only the first.

Either call puts the app in `DRAINING`, refuses new upgrades and returns when the connections are gone, after `spread + grace` seconds at most (plus a second for handlers that ignore their cancellation). HTTP requests are still served meanwhile. Allow for this time in `terminationGracePeriodSeconds` or the equivalent of your platform.

## AsyncAPI

`app.asyncapi()` is the machine-readable contract of every gateway — its
channel, the events clients may send with their payload schemas and replies, and
the events the server pushes — built once at startup. See the
[AsyncAPI guide](asyncapi.md).

## Best practices

* **Accept explicitly when authorising.** Calling `await ws.accept()` is the contract that signals "the handshake succeeded". Calling `close()` *before* `accept()` rejects the connection with the `4xxx` code you choose. Skip both, and the framework will accept by default — convenient for trivial gateways but error-prone for anything authenticated.
* **Use `BroadcastGroup` or [`Channels`](channels.md) for fan-out, not a list of WebSockets.** Dead-socket detection, race-safe membership, disconnect cleanup and multi-worker delivery come for free.
* **Keep `@on_message` handlers small.** They're the hot path. Expensive work (DB writes, blocking I/O) should be wrapped in an async task that doesn't block the dispatch loop.
* **Disconnect cleanup is best-effort.** Don't put logic that *must* succeed inside `@on_disconnect` — the connection is already gone and the hook may itself fail. Lifecycle-critical work belongs in a `@pre_destruct` on a singleton service that the gateway uses.
* **Mind the close codes.** `1000` is normal close; `1003` is "unexpected payload type"; `1011` is "internal error"; `4000–4999` is the application range. The browser receives them as `event.code` on `EventSource`/`WebSocket` close events, so consistency matters for client-side reconnection logic.

## See also

* [Server-Sent Events](server-sent-events.md) — for one-way push when you don't need bidirectional traffic.
* [Signals & Lifecycle Events](signals.md) — `SignalBus` and the `ContextVar` routing pattern shown in the real-world example above.
* [Class Inheritance Rules](../core-concepts/inheritance.md) — why subclassing a `@ws_controller` doesn't auto-mount.
* [Custom Guards](custom-guards.md) — `@use_guards` works natively on `@ws_controller` classes (checked before `@on_connect` with a `WsConnectionContext` that duck-types with `ExecutionContext`) and on `@on_message` handlers (checked per frame with a `WsMessageContext`). The manual `@on_connect` close pattern is still available for inline one-off checks.
* [AsyncAPI](asyncapi.md) — the generated, validated contract of your gateways: channels, events, replies and security.
* [Socket.IO](socketio.md) — the Engine.IO / Socket.IO adapter, built on the same `WsProtocol` seam.
* [Reference → Error Catalog](../reference/errors.md) — every framework error class.

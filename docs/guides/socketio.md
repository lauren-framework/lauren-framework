# Socket.IO

> Lauren ships a first-class **Socket.IO v5 / Engine.IO v4** adapter. The official
> Socket.IO JavaScript, TypeScript, Swift, and Kotlin clients connect with no
> wire-level work in your code. The adapter reuses the existing WebSocket runtime —
> DI, lifecycle hooks, middleware, and strict inheritance rules all apply.

## When to reach for Socket.IO

Socket.IO adds its own protocol on top of WebSockets (session IDs, acknowledgements,
automatic reconnect). Reach for it when:

* You ship an **official Socket.IO client** (the JS/TS npm package, the mobile SDKs)
  and want first-class ACK support.
* You need **event namespacing** via the Socket.IO event name rather than building your
  own dispatch protocol on top of raw WebSocket frames.

For raw WebSocket gateways (custom protocols, non-Socket.IO clients), use
[`@ws_controller`](websockets.md) directly.

---

## A minimal Socket.IO controller

```python title="app/gateways.py"
from lauren.socketio import socketio_controller, on_socketio_event, SocketIOConnection

@socketio_controller("/socket.io/")
class ChatGateway:
    @on_socketio_event("connect")
    async def on_connect(self, conn: SocketIOConnection) -> None:
        await conn.emit("welcome", {"sid": conn.sid})

    @on_socketio_event("chat:message")
    async def on_message(self, conn: SocketIOConnection, payload: dict) -> dict:
        # Returning a value sends an ACK back to the sender automatically.
        return {"echo": payload}

    @on_socketio_event("disconnect")
    async def on_disconnect(self, conn: SocketIOConnection) -> None:
        print(f"Client {conn.sid} disconnected")
```

Register it in a module exactly like an HTTP controller or WebSocket gateway:

```python title="app/main.py"
from lauren import LaurenFactory, module
from app.gateways import ChatGateway

@module(controllers=[ChatGateway])
class AppModule: pass

app = LaurenFactory.create(AppModule)
```

JavaScript client:

```javascript
import { io } from "socket.io-client";

const socket = io("http://localhost:8000", { transports: ["websocket"] });

socket.on("connect", () => console.log("connected", socket.id));
socket.on("welcome", (data) => console.log("welcome", data));

// Emit with an ACK callback:
socket.emit("chat:message", { text: "hi" }, (ack) => {
    console.log("echo:", ack);  // { "echo": { "text": "hi" } }
});
```

!!! note "WebSocket-only transport"
    The adapter implements the **WebSocket transport** of Engine.IO v4 only. Long-polling
    fallback is out of scope. Pass `transports: ["websocket"]` in the client to skip the
    polling upgrade handshake.

---

## `@socketio_controller(path, ...)`

Mounts a class as a Socket.IO endpoint.

```python
@socketio_controller(
    "/socket.io/",
    ping_interval_ms=25_000,   # Engine.IO ping interval (default 25 s)
    ping_timeout_ms=20_000,    # Engine.IO ping timeout (default 20 s)
    max_payload_bytes=1_000_000,  # Advertised maxPayload; caps a packet's attachments (1 MB)
    max_attachments=10,        # Max attachments of one inbound binary packet (default 10)
    max_auth_bytes=65_536,     # Max size of the client's auth, as JSON (64 KB)
    namespace="/",             # Socket.IO namespace the class serves (default: the root)
    recovery=None,             # SocketIORecovery(): restore clients that lost their connection
)
class MyGateway:
    ...
```

Under the hood, `@socketio_controller` is
`@ws_controller(path, protocol=SocketIOProtocol(...))` plus the event mapping:

1. It discovers all `@on_socketio_event`-marked methods (reading each handler's
   signature once, at decoration — nothing is inspected per event).
2. It attaches the resulting event table to the class as metadata.
3. It applies `@ws_controller(path, protocol=SocketIOProtocol(...))`, so the existing
   WebSocket runtime (DI, lifecycle, limits, heartbeat) mounts the route.

The Engine.IO / Socket.IO wire format is a [`WsProtocol`](websockets.md#wire-protocols-and-subprotocols):
the runtime has no Socket.IO special case and patches nothing at import time. You can
use the protocol directly with a plain `@ws_controller("/x", protocol=SocketIOProtocol())`
and an `@on_message("*")` handler that takes an `InboundFrame`.

The decorator adds metadata only, never methods, and returns the same class. At startup the
framework reads the event table and supplies the `@on_connect` / `@on_message("*")` /
`@on_disconnect` hooks that turn the protocol's lifecycle and Socket.IO packets into calls of
your handlers. Lauren's **strict inheritance rule** applies: a subclass must be decorated itself.

### Heartbeat

In Engine.IO v4 the **server** sends a `PING` every `pingInterval` and the client answers
with `PONG`; a client that sees no `PING` within `pingInterval + pingTimeout` considers the
connection dead and reconnects. `SocketIOProtocol` runs that heartbeat for you: it sends the
`PING` every `ping_interval_ms` and closes the connection with code `1001` when no `PONG`
follows within `ping_timeout_ms` (a handler that is still running cannot read the `PONG`, so
it is not held against the client meanwhile). A client `PING` is still answered with `PONG`.
Transport-level pings (`uvicorn --ws-ping-interval`) are a separate, server-side knob.
`max_payload_bytes` is advertised in the handshake; enforce it with
`@ws_controller(limits=WsLimits(max_message_bytes=...))` on a `SocketIOProtocol` gateway.

A handler that raises is reported to the client as a Socket.IO `error` event
(`["error", {"code", "message", "detail"}]`) after its ack, so the client keeps parsing the stream.

### Namespaces

Controllers that share a path form one endpoint. Each serves one
[namespace](https://socket.io/docs/v4/namespaces/), and a client joins any of them over a single
connection:

<!-- docs-contract: run -->
```python
from lauren import LaurenFactory, module, use_guards
from lauren.socketio import SocketIOAuth, SocketIOConnection, on_socketio_event, socketio_controller

class AdminOnly:
    async def can_activate(self, ctx) -> bool:
        return ctx.request.state[SocketIOAuth].get("token") == "s3cret"

@socketio_controller("/socket.io/")
class ChatGateway:
    @on_socketio_event("chat:message")
    async def on_message(self, conn: SocketIOConnection, payload: dict) -> dict:
        return {"echo": payload}

@use_guards(AdminOnly)
@socketio_controller("/socket.io/", namespace="/admin")
class AdminGateway:
    @on_socketio_event("connect")
    async def on_connect(self, conn: SocketIOConnection) -> None:
        await conn.emit("hello", {"namespace": conn.namespace, "sid": conn.sid})

@module(controllers=[ChatGateway, AdminGateway])
class AppModule: ...

app = LaurenFactory.create(AppModule)
```

```javascript
const chat = io("http://localhost:8000", { transports: ["websocket"] });
const admin = io("http://localhost:8000/admin", { transports: ["websocket"], auth: { token: "s3cret" } });
admin.on("connect_error", (err) => console.log(err.message, err.data));  // "forbidden", { code: 1008 }
```

To its controller, each namespace a client joins is a connection of its own. It has its own `sid`,
`auth` payload, guards, interceptors, controller instance, DI scope and `"connect"` /
`"disconnect"` events, and namespaces do not wait for each other's handlers.

| Event | What happens |
|---|---|
| The client joins a declared namespace | Global and class guards run, then the client gets its `sid`, then the `"connect"` handler runs |
| A guard refuses, or the namespace is not declared | `CONNECT_ERROR` for that namespace only. `err.data.code` is the close code a guard chose (`1008` by default) |
| The `"connect"` handler raises | `CONNECT_ERROR` with the exception's message, after the `sid` was sent, as on the root namespace |
| The client joins a namespace again | It keeps the connection it has; if it is just leaving, it joins anew afterwards |
| An event arrives before the client was accepted | Dropped |
| `conn.disconnect()`, or the client's `socket.disconnect()` | Ends that namespace; the others stay connected |
| The transport closes | The `"disconnect"` handler of every joined namespace runs once |

`conn.websocket` also belongs to the namespace: its `state`, `BroadcastGroup` and Channels
memberships, `emit` and `close()` concern only that one.

A few things to know:

* The ping, payload and attachment options and `WsLimits` apply to the connection, so controllers
  that share a path must declare the same values. Otherwise startup fails.
* Two controllers with the same path and namespace fail startup with `RouterConflictError`.
* An endpoint that serves only `/`, without [`recovery=`](#connection-state-recovery), sends the `CONNECT` answer as soon as the socket opens, and its
  guards run during the WebSocket handshake. Once a path has another namespace, the server waits for the
  client's `CONNECT`, as the protocol specifies, and guards run then, also for `/`. Official clients
  work with both.
* A client that is in no namespace for 45 seconds is disconnected (`1008`).
* Up to 16 events wait for a namespace that is still busy. After that, the server stops reading
  from the client until it catches up (up to 64 while a [`call`](#callevent-args-timeout100) is pending).
  It also stops once the waiting events of all namespaces together take more than 32 MB of memory, attachments
  included. One event alone may be larger.
* When the app [shuts down](websockets.md#when-the-app-shuts-down), the connection is told to end once. Events that
  were already read are handled, then the WebSocket closes with the code of `ws_shutdown=`, and every namespace's
  `"disconnect"` handler runs. No `disconnect` packet is sent, so official clients reconnect to all their namespaces.
  A client that a guard is still deciding on is not let in.
* The `WebSocketConnected` and `WebSocketClosed` signals, and the connection counts of
  [`lauren.metrics`](metrics.md), count every joined namespace: a client in two namespaces is two connections, and
  one that has joined none is not counted.

### Connection state recovery

A client that loses its network for a moment normally comes back as a new connection: it has a new `sid`, is in no
room, and has missed what was sent in between. With `recovery=`, Lauren does what the official server does with
[`connectionStateRecovery`](https://socket.io/docs/v4/connection-state-recovery) and restores the client:

<!-- docs-contract: run -->
```python
from lauren import LaurenFactory, module
from lauren.channels import Channels, ChannelsModule
from lauren.socketio import SocketIOConnection, SocketIORecovery, on_socketio_event, socketio_controller

@socketio_controller("/socket.io/", recovery=SocketIORecovery(max_disconnection=120))
class NewsGateway:
    def __init__(self, channels: Channels) -> None:
        self._channels = channels

    @on_socketio_event("connect")
    async def on_connect(self, conn: SocketIOConnection) -> None:
        if not conn.recovered:  # otherwise it is in its rooms, and has what it missed
            await self._channels.join(conn, "news")
            await conn.emit("snapshot", {"headlines": []})

@module(controllers=[NewsGateway], imports=[ChannelsModule.for_root()])
class AppModule: ...

app = LaurenFactory.create(AppModule)
```

```javascript
socket.on("connect", () => console.log(socket.recovered));  // true: nothing to load again
```

What a recovered client gets back:

* its `sid` and `conn.websocket.state` (a value that a guard has just set wins over the old one),
* its Channels topics and `BroadcastGroup` groups. [Topic policies](channels.md) decide again, and a topic they now
  refuse is left out,
* the events it missed, in order and before any newer one: events for its rooms, and `conn.emit` on the old connection.

The `"disconnect"` handler runs when the connection is lost, and `"connect"` when the client is back, always in that order.
While the client is away it is not counted as a member of its rooms. [Presence](channels.md) ends with the connection, so
track it in the `"connect"` handler, recovered or not.

**Always handle a client that is not recovered.** Recovery saves work, but does not guarantee delivery. The client gets a
plain new connection (`conn.recovered` is `False`) when:

| Reason | Detail |
|---|---|
| It was away too long | `max_disconnection`, 120 seconds by default |
| It missed too much | More than `max_events` (500) or `max_bytes` (256 000) have to be sent again |
| Too many clients are away | `max_sessions` (10 000) per namespace; the one that has been away longest goes first |
| One side ended the connection | `socket.disconnect()`, `conn.disconnect()`, `conn.websocket.close()`, a limit or a slow consumer |
| Its credentials changed | The `auth` payload or the `Authorization` or `Cookie` header differs from last time |
| The server does not know it | The process was restarted, or another one answers (see [several workers](#recovery-with-several-workers) and [deploys](#recovery-after-a-deploy)) |
| The server has not noticed the loss yet | The old connection still counts as open, until the heartbeat times out |

Things to know before you turn it on:

* **In memory.** A shutdown forgets everybody, unless you give it a [store](#recovery-after-a-deploy). With several workers, a client is only recovered if the load balancer
  leads it back to the same worker, unless you turn on [`shared=True`](#recovery-with-several-workers).
* **Memory.** The latest events are kept for connected clients too, because the server cannot know what a lost connection
  still delivered. Plan with up to `max_bytes` for every client, connected or away.
* **An extra argument.** As with the official server, every event without an acknowledgement carries its offset as an
  additional last argument. Client handlers with a fixed number of parameters do not notice; `(...args)` does.
* **The private id.** The `CONNECT` answer contains a random `pid`, which the client sends back. Treat it like a session
  cookie: it does not appear in `conn.auth`, is never logged, and works once for every lost connection, together with
  the same credentials. `pid` and `offset` are therefore reserved keys in the `auth` payload.
* **Guards always run**, also for a recovered client, before anything is restored. (The official server skips its
  middlewares by default.)
* An `auth` payload that changes with every connection, such as a fresh token each time, prevents recovery.
* `conn.call`, acknowledgements and frames other than Socket.IO events are not kept.
* An endpoint that serves only `/` waits for the client's `CONNECT`, like one with several
  [namespaces](#namespaces), because the client sends its private id there. `recovery=` is set per namespace.

#### Recovery with several workers

With `shared=True` a client may come back to any worker. The worker it was connected to hands over its `sid`, state,
Channels topics and missed events, in order and once, and then forgets them:

<!-- docs-contract: fragment -->
```python
@socketio_controller("/socket.io/", recovery=SocketIORecovery(shared=True, ask_timeout=1.0))
class NewsGateway: ...


@module(controllers=[NewsGateway], imports=[ChannelsModule.for_root(pubsub=lambda: MyPubSub(url))])
class AppModule: ...
```

It needs `ChannelsModule` with a `PubSub` backend that [connects the workers](channels.md#several-workers); without one,
startup fails. All workers must run with this setting. Nothing is stored in between: a room's broadcast gets a short key,
`conn.emit` costs nothing extra, and a client that returns to another worker costs a few messages.

**A deploy or a crash still gives clients a new connection.** The state is in the memory of the old worker, so that worker
must still be running. For a deploy, see [below](#recovery-after-a-deploy).

| Case | Result |
|---|---|
| The old worker still counts the client as connected | It closes the old connection, waits up to 5 seconds for its `"disconnect"` handler, and hands over |
| The old worker is gone, or does not answer within `ask_timeout` seconds | New connection. The client waits for that long |
| The backend is down or slow | New connection, after the same time limits |
| The state is not plain JSON, or larger than `max_bytes` | New connection, and a warning. A value must be the same after JSON, so no `tuple`, `bytes` or objects. What your guards set again on every connection does not count |
| The client was in rooms of a plain `BroadcastGroup` (without `ChannelsModule`) | Recovered, but without these rooms, which exist in one process only. The old worker logs a warning once |
| Two connections come back with the same id | One is recovered, the other is new |
| More than 10,000 clients of one worker wait for an answer | Further ones connect as new at once, so made-up ids cannot pile up |

The private id contains a random name for the worker that issued it, nothing about its host or process. As before, the id
only counts together with the same credentials.

**The backend must deliver in one order.** A subscription has to receive the messages of all its topics in the order in
which the backend accepted them, or a client can miss a message while it changes workers. This is more than Channels asks
of a backend otherwise. According to its documentation, Redis delivers this way:
[subscribers receive the messages in the order that the messages are published](https://redis.io/docs/latest/develop/pubsub/).
What breaks it: sharded Pub/Sub or a cluster in which topics live on different nodes, more than one connection for a
subscription, or publishing over several brokers. Check your backend with `ORDER_CONTRACT_CHECKS`:

<!-- docs-contract: fragment -->
```python
from lauren.testing.channels_contract import ORDER_CONTRACT_CHECKS, run_pubsub_contract


async def test_my_backend_keeps_one_order() -> None:
    await run_pubsub_contract(make_nodes, checks=ORDER_CONTRACT_CHECKS)
```

#### Recovery after a deploy

With `store=`, a worker that shuts down puts its clients into a [store](caching.md#the-store-model), and whichever worker a client reaches
next continues from there:

<!-- docs-contract: fragment -->
```python
@socketio_controller(
    "/socket.io/", recovery=SocketIORecovery(shared=True, store="default", save_timeout=5.0)
)
class NewsGateway: ...


@module(
    controllers=[NewsGateway],
    imports=[
        ChannelsModule.for_root(pubsub=lambda: MyPubSub(url), history={"*": HistoryConfig(size=200, ttl=300)}),
        StoresModule.for_root(default=lambda: MyStore(url)),
    ],
)
class AppModule: ...
```

`store` is the name of a store in `StoresModule`, which all workers must share. The guarantees are those of `shared=True`:
every missed event once and in order, or a plain new connection.

**Rooms need a history.** Between the shutdown and the client's return no worker listens for it. What is sent to its rooms
in that time comes from the [history of the topics](channels.md#server-sent-events), which the `PubSub` backend must
keep. If one of a client's topics has no history, the whole client connects as new, because there would be a gap nobody
notices; the shutdown logs a warning with the name of the topic. It is the same when more was sent than the history
keeps, so choose `size` and `ttl` for the longest time a deploy takes a client.

**Saving takes time.** It begins after connections, jobs and `on_shutdown` callbacks have ended, and is given up after
`save_timeout` seconds. `drain_timeout` (or the server's own time limit) plus `save_timeout` must fit into the time your
process manager allows before it kills the process: `terminationGracePeriodSeconds` in Kubernetes (30 seconds by default),
`TimeoutStopSec` in systemd. A worker needs one message for each topic that has a client, and one store call for each
client, 200 at a time. How long that takes depends mostly on the client library. On a busy machine, with `redis-py` and
one command for each call, 2,000 clients in 2,000 rooms took 4 to 8 seconds, two of them CPU time. With a backend that
answers every call after 1 ms and costs nothing else, 10,000 clients took 3 to 5 seconds. Measure it with your own, and
raise `save_timeout` when a worker has more than about 1,000 clients.

**Everybody comes back at once.** A worker restores 50 clients at a time; the others wait up to 15 seconds for their turn
and then connect as new. In the same measurement, 2,000 clients that returned to one worker together were all restored
within 7 seconds. `WsShutdown(spread=...)` tells the clients one after the other to leave, which spreads the load.

| Case | Result |
|---|---|
| The store is slow or down at shutdown | Clients not saved in time connect as new. One warning says how many were saved |
| One call to the store fails or takes longer than `ask_timeout` when clients return (twice that for the call that takes the client out) | It is tried once more. If the store answered nobody in that time, all clients wait for a second first |
| The store stays slow or down | New connection, usually after two times `ask_timeout` and that second. One warning for each worker |
| Two workers get the same client at once | One restores it, the other gives it a new connection. An entry is deleted by the worker that takes it |
| Restoring fails after that | New connection; the entry does not come back |
| The client returns before its worker has saved it | The worker hands it over, as [above](#recovery-with-several-workers) |
| A worker crashes, or is killed before it has saved | New connection |

Things to know:

* **What is stored** can be read by whoever can read the store: `ws.state`, topics and the kept events of each client, up to
  `max_bytes` twice. The private id and the credentials are only there as hashes. An entry expires when the client has
  been away for `max_disconnection` seconds.
* `presence.diff` events are never in a history. Call `presence.track` in the `"connect"` handler, recovered or not; the
  client then gets the full list.
* While a worker runs, nothing is stored and nothing else is sent.
* At shutdown a worker publishes an empty message, a *marker*, to the history of the topics. Clients, streams and
  `Last-Event-ID` never see it, but code that calls the `PubSub` backend directly does (header `lauren-marker`), and so do
  workers with an older version of Lauren, which pass it on. Update all workers first, then turn on `store=`.
* Right after a deploy, a new worker can be so busy with returning clients that it does not get the answer of the store
  within `ask_timeout` (1 second by default) and gives some of them a new connection: if you see that, raise
  `ask_timeout`.

### Strict inheritance

Like every other class-level decorator in Lauren, `@socketio_controller` does **not**
propagate to subclasses. A subclass must re-decorate:

```python
@socketio_controller("/v1/chat")
class ChatV1: ...

class ChatV2(ChatV1):
    pass   # NOT a Socket.IO controller — registering raises MetadataInheritanceError

@socketio_controller("/v2/chat")
class ChatV2(ChatV1):
    pass   # OK — explicit opt-in
```

---

## `@on_socketio_event(event_name)`

Marks a method as the handler for a named Socket.IO event. Always requires parentheses.

```python
@on_socketio_event("chat:message")
async def handle(self, conn: SocketIOConnection, payload: dict) -> dict:
    ...
```

### Reserved names

Two names map to lifecycle hooks rather than inbound events:

| Name | Runs when | Notes |
|---|---|---|
| `"connect"` | After the Socket.IO handshake completes | Raise an exception to reject the connection with `CONNECT_ERROR` |
| `"disconnect"` | When the client leaves the namespace or the transport closes (peer or server) | Cleanup subscriptions, broadcast "user left", etc. |

### Handler signature

1. `self` — the controller instance (DI-built, request-scoped).
2. `conn: SocketIOConnection` — the per-connection facade.
3. **Positional payload args** — the JSON arguments the client sent with `socket.emit(event, ...args)`.
   Binary values arrive as `bytes` (see [Binary data](#binary-data)).

Excess inbound args are silently dropped. Missing declared args are padded with `None`.

**Annotations alone check nothing.** With `payload: dict` or `payload: ChatIn` the handler gets whatever the client sent.
Mark a parameter with `Json[...]` to have it validated.

### Validated arguments

`Json[...]` takes the same types as in a [plain gateway](websockets.md): the argument is validated and converted before the
handler runs.

<!-- docs-contract: run -->
```python
import asyncio
from dataclasses import dataclass

from lauren import Json, LaurenFactory, module
from lauren.socketio import SocketIOConnection, on_socketio_event, socketio_controller
from lauren.testing import WsTestClient

@dataclass
class ChatIn:
    room: str
    text: str

@socketio_controller("/socket.io/")
class ChatGateway:
    @on_socketio_event("chat")
    async def chat(self, conn: SocketIOConnection, body: Json[ChatIn], reply_to: Json[int] | None) -> str:
        return f"{body.room}: {body.text}"

@module(controllers=[ChatGateway])
class ChatModule: ...

async def main() -> None:
    async with WsTestClient(LaurenFactory.create(ChatModule)).connect("/socket.io/") as ws:
        await ws.receive_text()  # the Engine.IO handshake
        await ws.receive_text()  # the CONNECT answer
        await ws.send_text('421["chat",{"room":"lobby","text":"hi"}]')
        assert await ws.receive_text() == '431["lobby: hi"]'
        await ws.send_text('422["chat",{"room":"lobby"}]')
        assert (await ws.receive_text()).startswith('432[{"error":"validation error",')

asyncio.run(main())
```

Any type that works in `Json[...]` elsewhere does here: Pydantic models, `msgspec.Struct`, dataclasses, `TypedDict`,
unions, `Discriminated[...]`, lists, `bytes`. Each parameter is marked on its own, and the others keep getting what the
client sent.

| The client sends | The handler |
|---|---|
| A value that is not valid | Does not run |
| Fewer arguments | Gets the parameter's default, or `None` for `Json[T] \| None`. Otherwise it does not run (issue type `missing`) |
| More arguments | Runs; the surplus is dropped |
| `null` or `undefined` (they arrive the same) | Runs only if the type allows `None`; a default is not used |

**A refused event** is reported like a handler that raises, and the connection stays open:

* With an acknowledgement callback, the callback gets
  `{"error": "validation error", "code": "websocket_validation_error", "detail": {"event", "issues", "errors"}}`.
* With or without one, the client gets an `error` event with `{"code", "message", "detail"}`.

`detail.issues` lists the issues of all arguments. Each `loc` starts with the argument's position:
`["args", 0, "text"]`. As for HTTP, the refused values themselves are only included in debug mode. If a validator breaks,
the callback gets `{"error": "internal error"}` and the reason is only logged.

```javascript
socket.emit("chat", { room: "lobby" }, (answer) => {
    if (answer?.error) console.log(answer.detail.issues);  // [{ loc: ["args", 0, "text"], type: "missing", ... }]
});
```

Things to know:

* Marked arguments are always enforced, with or without Pydantic installed. `ValidationPolicy(stdlib_models=...)`, by
  which a plain gateway may only log an invalid dataclass, `TypedDict` or scalar and accept it, has no effect here. Its
  other options apply.
* Strict Pydantic models take the JSON form of dates, UUIDs, ... An argument that contains binary data is not JSON, so there
  a strict model needs native types: send the binary data as an argument of its own, or give the other fields
  `Field(strict=False)`.
* `"connect"` and `"disconnect"` carry no arguments, so `Json[...]` there fails startup. The client's `auth` payload is
  `conn.auth`, which is not validated.
* `Json[...]` on `*args` or a keyword-only parameter, with a name that cannot be resolved, or combined with a pipe or
  `QueryField(...)`-style constraints also fails startup. Put constraints into the type.
* The [AsyncAPI document](asyncapi.md) lists every event with a marked argument as the array
  `[event, *arguments]`. Other events are not listed one by one.

### ACKs (automatic)

Return a value from the handler and Lauren forwards it as the ACK args when the client
supplied an ACK callback (`socket.emit(event, payload, callback)`):

```python
@on_socketio_event("ping")
async def ping(self, conn: SocketIOConnection) -> dict:
    return {"pong": True}     # automatically sent as the ACK
```

Return a `tuple` to send multiple ACK args:

```python
@on_socketio_event("echo")
async def echo(self, conn: SocketIOConnection, value: str) -> tuple:
    return (value, len(value))    # two ACK args
```

Returning `None` sends a single `null` arg to the ACK callback.

### Binary data

A `Buffer`, `ArrayBuffer`, typed array or `Blob` that the client emits, at any depth of the
payload, reaches the handler as `bytes`. In the other direction, `bytes`, `bytearray` and
`memoryview` values in an ACK or an `emit` are sent as Socket.IO binary attachments:

```python
@on_socketio_event("upload")
async def upload(self, conn: SocketIOConnection, file: dict) -> dict:
    data: bytes = file["data"]
    await conn.emit("preview", {"name": file["name"], "head": data[:16]})
    return {"size": len(data), "sha256": hashlib.sha256(data).digest()}
```

One inbound packet may carry up to `max_attachments` attachments and `max_payload_bytes` of
them in total. Lauren closes the connection when a packet exceeds a limit or breaks the
protocol, as the reference server does:

| Client sends | Close code |
|---|---|
| More than `max_payload_bytes` of attachments in one packet | `1009` |
| Too many attachments, a malformed binary packet or an invalid placeholder | `1003` |
| Another packet before the last attachment, or a binary frame that belongs to no packet | `1003` |

`WsLimits` also applies to each frame. Every attachment counts towards `messages_per_second`,
and dropping one breaks its packet, so leave room for them in `burst`.

The official JS client refuses packets with more than 10 attachments by default. `ws.emit(...)`
and [Channels](channels.md) carry JSON only: use `conn.emit` for binary data.

---

## `SocketIOConnection`

The per-connection facade passed to every event handler.

### Properties

| Property | Type | Description |
|---|---|---|
| `conn.sid` | `str` | Stable session identifier, generated at handshake time. |
| `conn.namespace` | `str` | Socket.IO namespace: the controller's `namespace=` (`"/"` by default). |
| `conn.auth` | `dict` | The client's `auth` payload for this namespace, `{}` when it sent none. On an endpoint that serves only `/` it arrives after the `"connect"` handler was called, and a client whose `auth` is too large sees `connect` first and then `connect_error`. |
| `conn.recovered` | `bool` | `True` when the client is back after a lost connection and was [restored](#connection-state-recovery). |
| `conn.connected` | `bool` | `True` while the client is in the namespace and the transport is open. |
| `conn.websocket` | `WebSocket` | Escape hatch to the Lauren `WebSocket` (one per [namespace](#namespaces)). |
| `conn.app_state` | `State` | App-level state (sealed after startup). |

### `emit(event, *args)`

Send a Socket.IO event to this client:

```python
await conn.emit("notification", {"type": "mention", "user": "ada"})
await conn.emit("batch", item1, item2, item3)   # multiple args
```

Values that plain JSON does not know, such as Pydantic models, dataclasses and datetimes, are encoded by the app's
JSON encoder. That also holds for `call`, `send_ack` and the acknowledgement a handler returns.

Outbound emits go through a per-connection `asyncio.Lock` so concurrent calls from
different coroutines never interleave frames. A binary packet and its attachments are
always sent together, with no other frame in between.

### `call(event, *args, timeout=10.0)`

Emit an event and wait for the client's acknowledgement, like `socket.emitWithAck` in the other
direction:

```python
from lauren.socketio import SocketIOCallError, SocketIOCallTimeout

@on_socketio_event("delete")
async def delete(self, conn: SocketIOConnection, item: str) -> str:
    try:
        sure = await conn.call("confirm", f"Delete {item}?", timeout=30)
    except SocketIOCallTimeout:        # also a TimeoutError
        return "no answer"
    except SocketIOCallError as exc:   # exc.reason: "disconnected", "shutdown", ...
        return exc.reason
    return "deleted" if sure else "kept"
```

```javascript
socket.on("confirm", (question, callback) => callback(window.confirm(question)));
```

The result is what the client passed to the callback: `None` for no argument, the value for one,
a `tuple` for several. Binary values are `bytes`. Every [namespace](#namespaces) has its own calls.

You can call from any handler, `"connect"` included, and from a background task. A connection runs one
handler at a time, and acknowledgements are read past it, so a waiting handler gets its answer. The
client's other events are kept until the handler is done. This has two consequences:

* The client must be able to answer without the server handling another of its events first. A client
  that emits with an acknowledgement of its own, and waits for that before it calls back, waits for
  the handler that waits for it, until `timeout`. Call from a background task in such a case, and let the
  handler end.
* If 64 other events, or more than 32 MB of them, wait for the handler that called, the call fails at
  once with the reason `"too_many_events"`. A call from a background task does not, once the handler that
  started the task has ended.

A call from a background task still depends on the other handlers. While one of them runs and that many events
wait for it, the server does not read from the client: the call ends with `SocketIOCallTimeout`, and a client that
leaves is noticed only when the handler is done.

| Raised | When |
|---|---|
| `SocketIOCallTimeout` | No acknowledgement within `timeout` seconds (sending included). A late one is ignored. |
| `SocketIOCallError`, `"disconnected"` | The client left, the server disconnected it, or it was gone already. |
| `SocketIOCallError`, `"shutdown"` | The app is [shutting down](websockets.md#when-the-app-shuts-down). The call fails at once, so the handler can still finish within the grace. |
| `SocketIOCallError`, `"too_many_calls"` | The client has 100 calls to acknowledge already. |
| `SocketIOCallError`, `"too_many_events"` | See above. |

A handler may let the error pass. When its own client left, nothing is logged.

### `send_ack(ack_id, *args)`

Manually send an ACK for an event the client emitted with a callback. Most code doesn't
call this directly — returning from the handler triggers it automatically. Use
`send_ack` when you need to acknowledge asynchronously after kicking off a background
task:

```python
@on_socketio_event("start_job")
async def start_job(self, conn: SocketIOConnection, config: dict) -> None:
    handle = self._scheduler.queue(config, on_done=lambda r: asyncio.create_task(
        conn.send_ack(ack_id, r)
    ))
    # Return None — ACK is sent asynchronously when the job completes.
```

### `disconnect()`

Gracefully close the connection from the server side:

```python
await conn.disconnect()
```

Sends the Socket.IO `DISCONNECT` packet, the Engine.IO `CLOSE` packet, and closes the
underlying WebSocket in sequence. Idempotent. When the path has
[several namespaces](#namespaces), only this one is left and the WebSocket stays open.

---

## Dependency injection

`@socketio_controller` auto-applies `@injectable(scope=Scope.REQUEST)` via
`@ws_controller`. Each connection gets its own gateway instance. The constructor can
take any DI dependency:

```python
from lauren import injectable, Scope
from lauren.socketio import socketio_controller, on_socketio_event, SocketIOConnection

@socketio_controller("/socket.io/")
class RoomGateway:
    def __init__(self, repo: RoomRepository) -> None:
        self._repo = repo

    @on_socketio_event("connect")
    async def joined(self, conn: SocketIOConnection) -> None:
        rooms = await self._repo.list_public()
        await conn.emit("rooms", rooms)
```

Register `RoomRepository` as a provider in the module:

```python
@module(controllers=[RoomGateway], providers=[RoomRepository])
class AppModule: pass
```

---

## Broadcasting with `BroadcastGroup`

Rooms are [`BroadcastGroup`](websockets.md#broadcasting-and-rooms) groups, shared with plain WebSocket gateways. Inject
the group via the constructor, subscribe `conn`, and `emit` to the room. A connection leaves its rooms when it
ends. A client that does not take an event within `BroadcastGroup.send_timeout` (20 seconds) is disconnected.

<!-- docs-contract: run -->
```python
import asyncio

from lauren import BroadcastGroup, LaurenFactory, module
from lauren.socketio import SocketIOConnection, on_socketio_event, socketio_controller
from lauren.testing import WsTestClient

@socketio_controller("/socket.io/")
class ChatGateway:
    def __init__(self, rooms: BroadcastGroup) -> None:
        self._rooms = rooms

    @on_socketio_event("join")
    async def join_room(self, conn: SocketIOConnection, room: str) -> None:
        await self._rooms.subscribe(room, conn)
        await self._rooms.emit(room, "joined", {"sid": conn.sid}, exclude=conn)

    @on_socketio_event("say")
    async def say(self, conn: SocketIOConnection, room: str, text: str) -> None:
        await self._rooms.emit(room, "said", text, {"by": conn.sid})

@module(controllers=[ChatGateway])
class ChatModule: ...

async def main() -> None:
    client = WsTestClient(LaurenFactory.create(ChatModule))
    async with client.connect("/socket.io/") as ws:
        await ws.receive_text()  # the Engine.IO handshake
        await ws.receive_text()  # the CONNECT answer
        await ws.send_text('42["join","lobby"]')
        await ws.send_text('42["say","lobby","hello"]')
        assert (await ws.receive_text()).startswith('42["said","hello",{"by":')

asyncio.run(main())
```

```javascript
socket.emit("join", "lobby");
socket.on("said", (text, { by }) => console.log(by, text));
```

`await rooms.emit(room, event, *args, exclude=None)` returns how many members got the event:

* It takes any number of arguments, like `conn.emit`. `bytes`, `bytearray` and `memoryview` values, also inside lists and
  dicts, arrive as binary data.
* Each member gets it in the namespace it subscribed from. `exclude` is the connection to skip.
* The arguments are encoded once for the whole room.
* With [`recovery=`](#connection-state-recovery), a client that is away gets the event when it is back.
* With [`ChannelsModule`](channels.md), a room is a topic: the event reaches the members on every worker, and
  `Channels.broadcast(room, data, event=...)` reaches the same clients with a single argument.

**Rooms with plain WebSocket members** work too. Those receive what `ws.emit(event, data)` sends,
`{"event": "said", "data": ...}` by default, and several arguments arrive as a list. JSON cannot carry binary data, so
`emit` with a binary value raises `WebSocketError` before anybody gets it. With `ChannelsModule`, plain members on *other*
workers are left out instead, and an error is logged there.

**`rooms.broadcast(room, message)`** has no event name. Socket.IO clients receive it as a `"message"` event, plain
WebSockets as before. Two things are sent unchanged:

* Text that already is an encoded event, such as `'42["news",1]'`. So never `broadcast` text that a user wrote: they
  could choose the event. `emit` always sends it as an argument.
* `as_bytes=True`. It only makes sense for the attachments of a packet you encoded yourself: official clients disconnect
  when any other binary frame arrives. Use `emit`.

---

## Error handling

### Connection rejection

Raise any exception in the `"connect"` handler to reject the connection. The adapter
sends a `CONNECT_ERROR` packet so the JS client's `connect_error` listener fires:

```python
@on_socketio_event("connect")
async def on_connect(self, conn: SocketIOConnection) -> None:
    token = conn.websocket.headers.get("authorization", "")
    if not token.startswith("Bearer "):
        raise PermissionError("missing token")   # → CONNECT_ERROR to client
    conn.websocket.state.set("user_id", self._jwt.decode(token[7:])["sub"])
    await conn.emit("welcome", {"sid": conn.sid})
```

### Event handler errors

Exceptions from event handlers (other than `"connect"`) are caught by the adapter. If
the event had an ACK callback, the error is forwarded as `{"error": str(exc)}`. (For refused arguments see
[Validated arguments](#validated-arguments).) The
framework's `@on_error` hook on the underlying `@ws_controller` is not automatically
fired — the Socket.IO adapter manages its own error lifecycle.

---

## Out-of-scope limitations

| Feature | Status |
|---|---|
| HTTP long-polling transport | Not supported — use `transports: ["websocket"]` |
| Recovery after a crash | Not supported — [recovery](#connection-state-recovery) keeps its state in the memory of the worker, which saves it [when it shuts down](#recovery-after-a-deploy) |
| Dynamic namespaces (regular expressions) | Not supported — declare one `@socketio_controller` per [namespace](#namespaces) |
| Client-side `socket.rooms` membership | Not built-in — use `BroadcastGroup` or [Channels](channels.md) |

---

## Testing

Drive a Socket.IO controller through `WsTestClient`:

```python
import asyncio, json
from lauren.testing import WsTestClient

async def test_chat_echo():
    app = LaurenFactory.create(AppModule)
    client = WsTestClient(app)
    async with client.connect("/socket.io/") as ws:
        # Engine.IO OPEN frame
        open_frame = await ws.receive_text()
        # Socket.IO CONNECT ack
        connect_ack = await ws.receive_text()

        # Send a chat:message event (Socket.IO wire format)
        payload = json.dumps([4, "chat:message", {"text": "hello"}])
        await ws.send_text("4" + json.dumps(["chat:message", {"text": "hello"}]))

        # Read ACK
        raw = await ws.receive_text()
        ...
```

!!! tip
    For simpler integration tests, consider using the actual `socket.io-client` npm
    package in a subprocess or via `anyio.run_process`. The WsTestClient works but
    requires manual Engine.IO / Socket.IO framing.

---

## See also

* [WebSockets](websockets.md) — raw WebSocket gateways for custom protocols or non-Socket.IO clients.
* [Custom Guards](custom-guards.md) — HTTP-style guard composition (authentication checks belong in the `"connect"` handler for Socket.IO).
* [Reference → Cheat Sheet](../reference/cheat-sheet.md) — one-line patterns.

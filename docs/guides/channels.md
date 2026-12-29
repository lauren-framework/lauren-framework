# Real-Time Channels

Channels deliver a message to everybody interested in a **topic**: WebSocket and
SSE clients, on every worker. On top of topics you get private messages to a
user, presence ("who is here"), join authorization and resumable SSE streams.

Reach for them when you have rooms, dashboards, notifications or any other
"tell everyone who is watching" feature. For one process with a handful of
groups, the injected [`BroadcastGroup`](websockets.md#broadcasting-and-rooms) is
enough, and that code keeps working unchanged when you add channels later.

## Quick start

Import `ChannelsModule.for_root()` once, in any module, and inject `Channels`
wherever you need it.

<!-- docs-contract: run -->
```python
import asyncio

from lauren import (
    Channels, ChannelsModule, Json, LaurenFactory, Path, WebSocket,
    module, on_connect, on_message, ws_controller,
)
from lauren.testing import WsTestClient


@ws_controller("/chat/{room_id}")
class ChatGateway:
    def __init__(self, channels: Channels) -> None:
        self.channels = channels

    @on_connect
    async def joined(self, ws: WebSocket, room_id: Path[str]) -> None:
        await self.channels.join(ws, f"room:{room_id}")

    @on_message("chat.send")
    async def send(self, ws: WebSocket, room_id: Path[str], body: Json[dict]) -> None:
        await self.channels.broadcast(f"room:{room_id}", body, event="chat.new", exclude=ws)


@module(imports=[ChannelsModule.for_root()], controllers=[ChatGateway])
class AppModule: ...


async def main() -> None:
    client = WsTestClient(LaurenFactory.create(AppModule))
    async with client.connect("/chat/1") as ann, client.connect("/chat/1") as bob:
        await ann.send_event("chat.send", {"text": "hi"})
        assert await bob.receive_event() == {"event": "chat.new", "data": {"text": "hi"}}


asyncio.run(main())
```

There is no cleanup code: a connection leaves its topics when it ends, however
it ends.

## Topics

A topic is any printable string of up to 512 characters. By convention its
segments are separated by `:` (`room:42`, `org:7:alerts`). Three prefixes mean
something to the framework:

| Topic | Meaning |
|---|---|
| `user:{id}` | Every connection identified as that user. Joined by `identify`. |
| `conn:{connection_id}` | For one connection (`ws.connection_id`), which may join its own. |
| `$...` | Reserved; using one is an error. |

| Call | Effect |
|---|---|
| `await channels.join(ws, topic)` | Subscribe. Idempotent. |
| `await channels.leave(ws, topic)` / `leave_all(ws)` | Unsubscribe. |
| `await channels.identify(ws, user_id)` | Record a **verified** user id and join `user:{id}`. |
| `await channels.broadcast(topic, data, event=..., exclude=...)` | Send to all subscribers on all nodes. |
| `await channels.send_to_user(user_id, data, event=...)` | Send to all tabs and devices of a user. |
| `channels.stream(topic, ..., last_event_id=...)` | Subscribe an SSE response. |
| `channels.local_topics()` / `local_members(topic)` / `local_count(topic)` | What this process holds. |

`broadcast` works from anywhere: HTTP handlers, jobs, event handlers. It returns
how many subscribers *of this process* the message was queued for. The payload is
encoded once, whatever the size of the audience, and each client receives it in
its gateway's wire format. Without `event=` the event is named `message`.

## Who may join: topic policies

By default a client joins any topic your code calls `join` with. As soon as the
topic comes from the client, declare a policy:

<!-- docs-contract: fragment -->
```python
from lauren import TopicPolicy, injectable


@injectable()
class RoomPolicy(TopicPolicy):
    pattern = "room:{room_id}"

    def __init__(self, rooms: RoomRepository) -> None:
        self.rooms = rooms

    async def can_join(self, ctx, room_id: str) -> bool:
        return await self.rooms.is_member(room_id, ctx.connection.state.get("user_id"))

    async def can_publish(self, ctx, room_id: str) -> bool:
        return not await self.rooms.is_read_only(room_id)


ChannelsModule.for_root(policies=[RoomPolicy], default_policy="deny")
```

- `{name}` matches one segment, a trailing `*` matches the rest. When two
  patterns match, the narrower one decides; two patterns of which neither is
  narrower fail startup.
- `ctx` is the connection's `WsConnectionContext`. Policies are singletons with
  constructor injection; the module that provides their dependencies must export them.
- A refused join raises `ForbiddenError`. The client gets a `forbidden` error
  reply, or close code 1008 when it happens in `@on_connect`.
- `can_publish` applies to broadcasts made from a WebSocket hook, on behalf of
  that client. Pass `authorize=False` for a message the server sends on its own
  account. Broadcasts from HTTP handlers and jobs are not checked.
- `default_policy="deny"` refuses every topic without a policy.
- `user:` and `conn:` topics that are not the connection's own are always
  refused unless a policy allows them.

## Presence

<!-- docs-contract: fragment -->
```python
@on_connect
async def joined(self, ws: WebSocket, room_id: Path[str]) -> None:
    topic = f"room:{room_id}"
    await self.channels.join(ws, topic)
    await self.channels.presence.track(ws, topic, key=ws.state.user_id, meta={"device": "web"})
```

The tracked client receives `presence.state` with everybody on the topic; all
members then receive `presence.diff` events:

```json
{"event": "presence.diff", "data": {"joins": {"ann": {"metas": [{"device": "web", "ref": "a1"}]}}, "leaves": {}}}
```

A key has one meta per connection, so a user with two tabs is still there after
closing one. Each meta has a unique `ref`: remove the `ref`s in `leaves`, add the
ones in `joins`, and a repeated diff changes nothing. `presence.update(ws, topic,
meta=...)` merges into the connection's meta (typing indicators, status);
`await presence.list(topic)` returns the roster of all nodes, for an HTTP endpoint
for example. `Presence` can also be injected directly.

Leaving the topic or disconnecting untracks. When a whole worker dies, the others
announce its users as gone within about `PresenceConfig(ttl=30)` seconds plus a
third of it. A change that could not be announced, because the backend was down, is
announced again every third of `ttl` until it works; clients may then see it twice.
A store that does not answer a renewal within a sixth of `ttl` is asked again with the
next one. `track` and `update` raise `TimeoutError` when a call to the store takes longer
than 5 seconds, or a sixth of `ttl` if that is more. Give the store's client a time limit of its own
as well, such as `socket_timeout` on Redis: `presence.list` waits as long as the client does.

When a worker lost its subscription for a while, its clients may have missed who came
and left. Once it is subscribed again, it compares the store with what it told them
and sends the difference as `presence.diff`: who came within about a third of `ttl`, who
left after another third. It waits that long because a store that lost its data lists the
users of the other workers only after these have registered them again. This works for
topics on which this worker tracks somebody, not for those whose members only listen.

!!! note "Presence data is visible to the whole topic"
    Every member sees every `key` and `meta`. Do not put e-mail addresses or
    tokens in them.

## Server-Sent Events

<!-- docs-contract: fragment -->
```python
@get("/rooms/{room_id}/events")
async def events(self, room_id: Path[str], request: Request, ctx: ExecutionContext) -> EventStream:
    topic = f"room:{room_id}"
    await self.channels.authorize(ctx, topic)       # policies do not run by themselves here
    return EventStream(
        self.channels.stream(topic, last_event_id=last_event_id(request.headers)),
        keep_alive=15.0,
    )
```

The stream carries the same broadcasts as the WebSockets; `data` is the JSON text
of the payload. It subscribes when the response starts and unsubscribes when the
client goes away. Binary messages are skipped.

To let clients resume, keep some history for the topics that need it:

<!-- docs-contract: fragment -->
```python
ChannelsModule.for_root(history={"room:*": HistoryConfig(size=100, ttl=300)})
```

Events on those topics carry an `id`, which browsers send back as
`Last-Event-ID`. The client then gets what it missed, once and in order, followed
by live events. If the missed part is no longer kept it gets one `channels.gap`
event (`{"topic": ...}`) instead: reload the state. The default backend keeps
history in process memory, so a restart is a gap too.

[Socket.IO recovery after a deploy](socketio.md#recovery-after-a-deploy) reads the same history.

## Slow clients

A broadcast never waits for a client. Each has a bounded buffer:

| Option of `for_root` | Default | Bounds |
|---|---|---|
| `outbox_size` | `256` | Messages waiting for one WebSocket |
| `slow_consumer` | `"drop_oldest"` | Full outbox: drop the oldest, or `"close"` with code 1013 |
| `send_timeout` | `10.0` | Seconds one frame may take before the connection is closed, also for an SSE client that fell behind |
| `stream_buffer` | `256` | Messages waiting for one SSE stream |
| `max_topics_per_connection` | `1000` | Topics one WebSocket may join |

A client that lost messages gets a `channels.lagged` event, `{"dropped": n}`,
before the ones that follow; treat it like a gap. An SSE client that lets a whole
buffer go by unread is disconnected and can resume: it gets what is already on its way, and if it takes nothing for
`send_timeout` seconds, the response is cut off.

## What is guaranteed

- **At most once.** A client that is offline, or drops messages, does not get
  them later, except through SSE history. Keep what must not be lost in your
  database, and use channels to say that it changed.
- **Order.** Messages one task broadcasts to a topic one after the other arrive in
  that order. On a topic with `history=`, all subscribers on all workers get all
  messages in one order, that of the history. Nothing is promised between publishers
  on other topics, or between a broadcast and a frame sent directly with `ws.send_json`.
- **Failures.** While the backend is unreachable, `broadcast` raises after
  delivering locally (on a topic with history: before). Subscriptions are
  restored with backoff; messages of other nodes in between are lost, except that
  [presence](#presence) catches up. SSE streams on
  topics with history then get a `channels.gap`. A client that reconnects while the
  subscription is down may get messages twice, but misses none that are still kept.
  A `broadcast` that raised may still have been published: then all workers deliver
  it, this one too when the topic has history. There is no time limit for the backend
  to take a message, so give its client one, such as `socket_timeout` on Redis.
- **Shutdown.** Open streams end, at the pace `stream_shutdown=` sets, so they do not
  use up the drain time. `on_shutdown="finish"` on the route or `EventStream` keeps one open
  (see [Server-Sent Events](server-sent-events.md#when-the-app-shuts-down)).
  Rosters are cleaned before the backend is closed.

## Several workers

The default backend connects the clients of **one process**. For several, pass a
networked `PubSub`, and a shared store if you use presence:

<!-- docs-contract: fragment -->
```python
ChannelsModule.for_root(
    pubsub=lambda: MyPubSub(url),
    presence=PresenceConfig(store=lambda: MyPresenceStore(url)),
)
```

Core ships no networked backend: use an extension package or your own
implementation of the protocol. A backend implements `PubSub` (`node_id`,
`start`, `close`, `publish`, `subscribe`), plus `HistoryPubSub` for `history=`, and
sends `message.to_wire()` / `ChannelMessage.from_wire(raw)`.

On Redis, a subscription holds one connection for as long as it is open. The app opens one per
worker, but every further `subscribe()` takes another out of the pool. Once subscriptions hold all
`max_connections` of a `BlockingConnectionPool`, a `publish` waits for the pool's `timeout` and fails.
Give subscriptions a client of their own, or add their number to `max_connections`.

Prove a backend with the suite that core's own backends pass:

<!-- docs-contract: fragment -->
```python
from lauren.testing.channels_contract import PUBSUB_CONTRACT_CHECKS, run_pubsub_contract


@pytest.mark.parametrize("check", PUBSUB_CONTRACT_CHECKS)
async def test_my_backend(check: str) -> None:
    await run_pubsub_contract(make_nodes, checks=[check])   # make_nodes(n) -> n linked backends
```

A backend with history must append and publish in one atomic step (one Lua script on
Redis). In two steps, messages of two workers can swap in between, and a client that
resumes after the second never gets the first. Subscriptions must also return the
node's own messages, with their `headers`: `broadcast` waits up to 5 seconds for them. If
none ever comes back, only the first `broadcast` waits, and messages get no place in the history.

`HISTORY_CONTRACT_CHECKS` covers history and this order, which is one per topic.
`ORDER_CONTRACT_CHECKS` covers one order over all topics, which
[Socket.IO recovery with several workers](socketio.md#recovery-with-several-workers) needs, `run_presence_store_contract` a presence
store. Anyone who can publish to the backend can address every client, so protect
it like your database.

## Testing

`WsTestClient` and `TestClient` need no setup. To test two workers in one process,
link two in-memory backends:

<!-- docs-contract: run -->
```python
from lauren import ChannelsModule, InMemoryPubSub, PresenceConfig
from lauren.channels import InMemoryPresenceStore

node_a, node_b = InMemoryPubSub.cluster(2)
store = InMemoryPresenceStore(distributed=True)
worker_a = ChannelsModule.for_root(pubsub=node_a, presence=PresenceConfig(store=store))
worker_b = ChannelsModule.for_root(pubsub=node_b, presence=PresenceConfig(store=store))
```

Start both apps (`await app.startup()`): an app that was never started delivers
locally only. `PresenceConfig(clock=ManualClock())` makes expiry deterministic.

## Documenting the events in AsyncAPI

Declare what a gateway pushes with `@emits`, the framework's events included:

<!-- docs-contract: fragment -->
```python
from lauren.channels import PresenceDiff


@emits(ChatMessage, event="chat.new")
@emits(PresenceDiff, event="presence.diff")
@ws_controller("/chat/{room_id}")
class ChatGateway: ...
```

## What fails at startup

| `StartupError` reason | Cause |
|---|---|
| `channels_config` | An option is out of range, or `for_root()` was imported twice with different settings |
| `channels_backend_invalid` | The backend or store lacks a method, or `history=` with a backend that keeps none |
| `presence_backend_mismatch` | A shared presence store with a per-process backend, or the reverse |
| `invalid_topic_pattern` | A malformed or ambiguous pattern, or a policy method that does not take its parameters |
| `reserved_topic` | A pattern starting with `$` |

`lauren.reflect.get_channels(app)` returns the resulting configuration.

## See also

[WebSockets](websockets.md) · [Server-Sent Events](server-sent-events.md) ·
[API reference](../reference/channels.md)

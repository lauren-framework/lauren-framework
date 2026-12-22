---
name: building-lauren-channels
description: Adds real-time channels to a Lauren application - topics, private user messages, presence, join policies, resumable SSE feeds and a multi-worker pub/sub backplane - with ChannelsModule, Channels, Presence and TopicPolicy. Use when building chat, notifications, live dashboards, "who is online" lists, or when WebSocket broadcasts must reach clients on other workers.
---

> Use `codemap find "ChannelsModule"` to check whether the app already imports it: one `for_root()` per app.

# Real-time channels

Full guide: `docs/guides/channels.md`. For groups inside one process, plain
`BroadcastGroup` (see `skills/websocket-rooms/`) is enough.

## Minimal setup

```python
from lauren import Channels, ChannelsModule, Json, Path, WebSocket, module, on_connect, on_message, ws_controller

@ws_controller("/chat/{room_id}")
class ChatGateway:
    def __init__(self, channels: Channels) -> None:
        self.channels = channels

    @on_connect
    async def joined(self, ws: WebSocket, room_id: Path[str]) -> None:
        await self.channels.identify(ws, ws.state.user_id)          # an id a guard verified
        await self.channels.join(ws, f"room:{room_id}")             # left automatically on disconnect
        await self.channels.presence.track(ws, f"room:{room_id}", key=ws.state.user_id)

    @on_message("chat.send")
    async def send(self, ws: WebSocket, room_id: Path[str], body: Json[dict]) -> None:
        await self.channels.broadcast(f"room:{room_id}", body, event="chat.new", exclude=ws)

@module(imports=[ChannelsModule.for_root()], controllers=[ChatGateway])
class ChatModule: ...
```

From an HTTP handler or a job: `await channels.send_to_user(user_id, data, event="note")`.

## Authorize joins

```python
@injectable()
class RoomPolicy(TopicPolicy):
    pattern = "room:{room_id}"

    async def can_join(self, ctx, room_id: str) -> bool:          # denied unless overridden
        return room_id in ctx.connection.state.rooms

ChannelsModule.for_root(policies=[RoomPolicy], default_policy="deny")
```

## Resumable SSE

```python
@get("/rooms/{room_id}/events")
async def events(self, room_id: Path[str], request: Request, ctx: ExecutionContext) -> EventStream:
    await self.channels.authorize(ctx, f"room:{room_id}")
    return EventStream(self.channels.stream(f"room:{room_id}", last_event_id=last_event_id(request.headers)))

ChannelsModule.for_root(history={"room:*": HistoryConfig(size=100, ttl=300)})
```

## Rules

- Join a client-supplied topic only with a policy covering it.
- Delivery is at most once. Store what matters in the database; treat
  `channels.lagged` and `channels.gap` as "reload the state".
- `identify` trusts its argument: pass an authenticated id, never one from a frame.
- `stream()` checks no policy; call `authorize()` or guard the route.
- `presence.list(topic)` covers all nodes; `local_members(topic)` this process only.
- Several workers need a networked `pubsub=` and a shared `PresenceConfig(store=...)`.
  Test a backend with `lauren.testing.channels_contract`.
- In tests, `InMemoryPubSub.cluster(2)` links two started apps in one process.

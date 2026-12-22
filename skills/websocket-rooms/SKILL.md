---
name: websocket-rooms
description: Implements WebSocket connection pooling and room-based broadcast in a Lauren application using BroadcastGroup. Use when building chat rooms, live feeds, or any feature where multiple WebSocket connections need to receive the same messages.
---

> For rooms across several workers, presence, or messages to a user, use `skills/building-lauren-channels/` instead.

# WebSocket Connection Pool & Room Management

`BroadcastGroup` is Lauren's built-in injectable for managing named rooms. Each room is identified by a string key; connections subscribe and receive broadcasts atomically.

## Gateway implementation

```python
from __future__ import annotations
from lauren import module, Json
from lauren.websockets import (
    ws_controller, on_connect, on_message,
    WebSocket, BroadcastGroup,
)
from pydantic import BaseModel

class ChatMessage(BaseModel):
    room: str
    content: str

@ws_controller("/ws/chat")
class ChatGateway:
    def __init__(self, rooms: BroadcastGroup) -> None:
        self._rooms = rooms

    @on_connect
    async def connect(self, ws: WebSocket) -> None:
        pass  # accept is implicit; add auth checks here

    @on_message("join")
    async def join_room(self, ws: WebSocket, body: Json[dict]) -> None:
        room = body.get("room", "general")
        await self._rooms.subscribe(room, ws)
        await ws.send_json({"event": "joined", "room": room})

    @on_message("send")
    async def send_message(self, ws: WebSocket, body: Json[ChatMessage]) -> None:
        await self._rooms.broadcast(body.room, {"event": "message", "content": body.content})

    @on_message("leave")
    async def leave_room(self, ws: WebSocket, body: Json[dict]) -> None:
        room = body.get("room", "general")
        await self._rooms.unsubscribe(room, ws)
        await ws.send_json({"event": "left", "room": room})

    # No @on_disconnect needed: the connection leaves its rooms when it ends.

@module(controllers=[ChatGateway])
class ChatModule:
    pass
```

## Module registration

```python
from lauren import module

@module(imports=[ChatModule])
class AppModule:
    pass
```

## Testing with WsTestClient

```python
import asyncio
from lauren import LaurenFactory
from lauren.testing import WsTestClient

app = LaurenFactory.create(ChatModule)

async def test_join_and_broadcast():
    async with WsTestClient(app).connect("/ws/chat") as ws1:
        async with WsTestClient(app).connect("/ws/chat") as ws2:
            # Both clients join the same room
            await ws1.send_json({"event": "join", "room": "lobby"})
            r1 = await ws1.receive_json()
            assert r1["event"] == "joined"

            await ws2.send_json({"event": "join", "room": "lobby"})
            r2 = await ws2.receive_json()
            assert r2["event"] == "joined"

            # ws1 sends a message; both should receive it
            await ws1.send_json({"event": "send", "room": "lobby", "content": "hello"})
            msg1 = await ws1.receive_json()
            msg2 = await ws2.receive_json()
            assert msg1["content"] == "hello"
            assert msg2["content"] == "hello"

asyncio.run(test_join_and_broadcast())
```

## Key points

- One shared `BroadcastGroup` is injectable in every app with a gateway. Provide a subclass with `@injectable(provides=[BroadcastGroup])` to replace it.
- `subscribe(room, ws)` is idempotent — calling it twice for the same connection has no effect.
- `unsubscribe_all(ws)` removes the connection from every room it joined; it runs by itself after `@on_disconnect`.
- The default `BroadcastGroup` is in-process only. Import `ChannelsModule.for_root(pubsub=...)` with a networked backend and the same injected `BroadcastGroup` reaches every worker.
- Message routing is event-name based: `{"event": "join", ...}` dispatches to the `@on_message("join")` handler.
- A handler's return value is the reply to a frame that carries a `ref` (`{"event", "ref", "ok", "data"}`); push typed events with `@emits(Model, event=...)` + `await ws.emit(...)`, and use `await ws.request(...)` in tests.

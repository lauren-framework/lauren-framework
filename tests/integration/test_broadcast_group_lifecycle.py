"""A WebSocket leaves its ``BroadcastGroup`` groups by itself, however it ends."""

from __future__ import annotations

import asyncio

import pytest

from lauren import (
    BroadcastGroup,
    LaurenFactory,
    WebSocket,
    WebSocketDisconnect,
    module,
    on_connect,
    on_disconnect,
    on_message,
    ws_controller,
)
from lauren.testing import WsTestClient


@ws_controller("/room")
class RoomGateway:
    """The reference example: injects ``BroadcastGroup`` and never cleans up."""

    def __init__(self, rooms: BroadcastGroup) -> None:
        self.rooms = rooms

    @on_connect
    async def joined(self, ws: WebSocket) -> None:
        await self.rooms.subscribe("r1", ws)
        if ws.query_string == b"reject":
            raise WebSocketDisconnect("no", close_code=4000)
        if ws.query_string == b"crash":
            raise RuntimeError("boom")
        if ws.query_string == b"hang":
            await asyncio.Event().wait()

    @on_message("say")
    async def say(self, ws: WebSocket) -> None:
        await self.rooms.broadcast("r1", {"event": "said"})

    @on_message("quit")
    async def quit(self, ws: WebSocket) -> None:
        await ws.close(code=4001)

    @on_disconnect
    async def left(self, ws: WebSocket) -> None:
        # Still a member here: the group is cleaned up after this hook.
        assert self.rooms.member_count("r1") >= 1
        if ws.query_string == b"bad-hook":
            raise RuntimeError("hook failed")


@module(controllers=[RoomGateway])
class AppModule: ...


@pytest.fixture
async def rooms_and_client() -> tuple[BroadcastGroup, WsTestClient]:
    app = LaurenFactory.create(AppModule)
    return await app.container.resolve(BroadcastGroup), WsTestClient(app)


async def test_a_disconnected_client_is_no_longer_a_member(rooms_and_client) -> None:
    rooms, client = rooms_and_client
    async with client.connect("/room") as one, client.connect("/room"):
        assert rooms.member_count("r1") == 2
        await one.send_event("say")
        assert await one.receive_event() == {"event": "said"}
        await one.close()
        assert rooms.member_count("r1") == 1

    assert rooms.groups() == []


@pytest.mark.parametrize("how", ["reject", "crash", "bad-hook"])
async def test_abnormal_endings_clean_up_too(rooms_and_client, how: str) -> None:
    rooms, client = rooms_and_client
    async with client.connect("/room", query_string=how):
        pass

    assert rooms.groups() == []


async def test_a_server_side_close_cleans_up(rooms_and_client) -> None:
    rooms, client = rooms_and_client
    async with client.connect("/room") as ws:
        await ws.send_event("quit")
        assert (await ws.receive())["code"] == 4001

    assert rooms.groups() == []


@pytest.mark.parametrize("query", [b"hang", b""])
async def test_cancelling_the_connection_task_cleans_up(query: bytes) -> None:
    app = LaurenFactory.create(AppModule)
    rooms = await app.container.resolve(BroadcastGroup)
    inbox: asyncio.Queue[dict] = asyncio.Queue()
    inbox.put_nowait({"type": "websocket.connect"})

    async def send(message: dict) -> None: ...

    scope = {"type": "websocket", "path": "/room", "headers": [], "query_string": query}
    connection = asyncio.create_task(app(scope, inbox.get, send))
    while not rooms.member_count("r1"):
        await asyncio.sleep(0)

    connection.cancel()
    await asyncio.wait({connection})

    assert connection.cancelled()
    assert rooms.groups() == []


async def test_subscribing_after_the_disconnect_leaks_nothing() -> None:
    seen: list[WebSocket] = []

    @ws_controller("/late")
    class Late:
        @on_connect
        async def keep(self, ws: WebSocket) -> None:
            seen.append(ws)

    @module(controllers=[Late])
    class LateModule: ...

    app = LaurenFactory.create(LateModule)
    async with WsTestClient(app).connect("/late"):
        pass
    group = BroadcastGroup()

    await group.subscribe("r", seen[0])

    assert group.groups() == []

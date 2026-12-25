"""A connection that joins a group before ``accept()`` is a member that gets what is sent afterwards."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from lauren import BroadcastGroup, LaurenFactory, WebSocket, module, on_connect, on_message, ws_controller
from lauren.channels import ChannelsModule

from .test_ws_closed_event import Connection


async def settle() -> None:
    for _ in range(200):
        await asyncio.sleep(0)


class Server:
    def __init__(self, channels: bool, refuse: bool = False) -> None:
        self.accept = asyncio.Event()
        self.rooms: Any = None
        server = self

        @ws_controller("/ws")
        class Gateway:
            def __init__(self, rooms: BroadcastGroup) -> None:
                server.rooms = rooms

            @on_connect
            async def joined(self, ws: WebSocket) -> None:
                await server.rooms.subscribe("room", ws)
                await server.accept.wait()
                if refuse:
                    await ws.close(code=4001)

            @on_message("noop")
            async def noop(self) -> None: ...

        @module(controllers=[Gateway], imports=[ChannelsModule.for_root()] if channels else [])
        class AppModule: ...

        self.app = LaurenFactory.create(AppModule)

    async def connect(self) -> Connection:
        client = Connection(self.app, "/ws")
        client.task = asyncio.create_task(client.run())  # type: ignore[attr-defined]
        await settle()
        return client


def received(client: Connection) -> list[Any]:
    return [json.loads(m["text"]) for m in client.sent if m["type"] == "websocket.send"]


@pytest.mark.parametrize(
    ("channels", "early"),
    [(False, []), (True, [["early"], {"event": "early", "data": 1}])],
    ids=["one-process", "channels"],
)
async def test_an_early_member_stays_and_gets_what_follows(channels: bool, early: list[Any]) -> None:
    server = Server(channels)
    await server.app.startup()
    client = await server.connect()
    sent = [await server.rooms.broadcast("room", ["early"]), await server.rooms.emit("room", "early", 1)]
    assert sent == [len(early) // 2] * 2
    assert server.rooms.member_count("room") == 1
    assert client.sent == []

    server.accept.set()
    await settle()
    assert await server.rooms.broadcast("room", ["after"]) == 1
    assert await server.rooms.emit("room", "after", 2) == 1
    await settle()
    assert received(client) == [*early, ["after"], {"event": "after", "data": 2}]

    client.disconnect()
    await client.task  # type: ignore[attr-defined]
    assert server.rooms.member_count("room") == 0
    await server.app.shutdown()


@pytest.mark.parametrize("channels", [False, True], ids=["one-process", "channels"])
async def test_an_early_member_that_is_refused_leaves(channels: bool) -> None:
    server = Server(channels, refuse=True)
    await server.app.startup()
    client = await server.connect()
    await server.rooms.broadcast("room", ["early"])
    server.accept.set()
    client.disconnect()
    await client.task  # type: ignore[attr-defined]
    assert received(client) == [] and client.close_frames == [4001]
    assert server.rooms.member_count("room") == 0
    await server.app.shutdown()

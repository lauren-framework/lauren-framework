"""``BroadcastGroup`` on Socket.IO endpoints: ``emit(group, event, *args)`` and ``broadcast``.

Every test runs with the group of one process and with the one made of Channels topics.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest

from lauren import BroadcastGroup, LaurenFactory, WebSocket, WebSocketError, module, on_connect, ws_controller
from lauren.channels import Channels, ChannelsModule, HistoryConfig, InMemoryPubSub
from lauren.socketio import SocketIOConnection, SocketIORecovery, on_socketio_event, socketio_controller
from lauren.websockets import RawTextProtocol

from .test_ws_closed_event import Connection


async def settle() -> None:
    for _ in range(1000):
        await asyncio.sleep(0)


class Client(Connection):
    def __init__(self, app: Any, path: str) -> None:
        super().__init__(app, path)
        self.task = asyncio.create_task(self.run())

    def send(self, packet: str) -> None:
        self.inbox.put_nowait({"type": "websocket.receive", "text": packet})

    @property
    def frames(self) -> list[str | bytes]:
        """What was sent after the handshake."""
        found = [m.get("text") or m.get("bytes") for m in self.sent if m["type"] == "websocket.send"]
        return [f for f in found if isinstance(f, bytes) or not f.startswith(("0", "40"))]


class App:
    """``/sio/`` with the namespaces ``/`` and ``/admin``, ``/solo/``, ``/back/`` with recovery, and
    the plain gateways ``/json`` and ``/raw``. Everybody joins the group ``room``."""

    def __init__(self, channels: bool) -> None:
        self.channels = channels
        self.sockets: dict[str, WebSocket] = {}
        self.rooms: Any = None
        self.app: Any = None

    @asynccontextmanager
    async def running(self, **options: Any) -> AsyncIterator[App]:
        outer = self

        def sio(path: str, **options: Any) -> type:
            @socketio_controller(path, **options)
            class Gateway:
                def __init__(self, rooms: BroadcastGroup) -> None:
                    outer.rooms = rooms

                @on_socketio_event("connect")
                async def hello(self, conn: SocketIOConnection) -> None:
                    outer.sockets[path + conn.namespace] = conn.websocket
                    if not conn.recovered:
                        await outer.rooms.subscribe("room", conn.websocket)

            return Gateway

        def plain(path: str, protocol: Any = None) -> type:
            @ws_controller(path, protocol=protocol)
            class Gateway:
                def __init__(self, rooms: BroadcastGroup) -> None:
                    outer.rooms = rooms

                @on_connect
                async def hello(self, ws: WebSocket) -> None:
                    await ws.accept()
                    outer.sockets[path] = ws
                    await outer.rooms.subscribe("room", ws)

            return Gateway

        gateways = [
            sio("/sio/"),
            sio("/sio/", namespace="/admin"),
            sio("/solo/"),
            sio("/back/", recovery=SocketIORecovery()),
            plain("/json"),
            plain("/raw", RawTextProtocol()),
        ]

        @module(controllers=gateways, imports=[ChannelsModule.for_root(**options)] if self.channels else [])
        class AppModule: ...

        self.app = LaurenFactory.create(AppModule)
        await self.app.startup()
        try:
            yield self
        finally:
            await self.app.shutdown()

    async def join(self, path: str, *packets: str) -> Client:
        client = Client(self.app, path)
        for packet in packets:
            client.send(packet)
        await settle()
        assert client.frames == []
        return client


@pytest.fixture(params=[False, True], ids=["one-process", "channels"])
def app(request: pytest.FixtureRequest) -> App:
    return App(request.param)


async def test_an_event_reaches_every_namespace_with_all_its_arguments(app: App) -> None:
    async with app.running():
        solo, both = await app.join("/solo/"), await app.join("/sio/", "40", "40/admin,")
        for args in ((), (1,), (None,), ("a", {"b": [2]}, None)):
            assert await app.rooms.emit("room", "news", *args) == 3
        await settle()
        expected = ['["news"]', '["news",1]', '["news",null]', '["news","a",{"b":[2]},null]']
        assert solo.frames == ["42" + text for text in expected]
        assert [f for f in both.frames if "/admin" not in str(f)] == solo.frames
        assert [f for f in both.frames if "/admin" in str(f)] == ["42/admin," + text for text in expected]


async def test_binary_arguments_follow_their_packet(app: App) -> None:
    async with app.running():
        solo, admin = await app.join("/solo/"), await app.join("/sio/", "40/admin,")
        sent = await asyncio.gather(
            *(app.rooms.emit("room", "file", {"parts": (b"\x01", [bytearray(b"\x02")])}, n) for n in range(5))
        )
        assert sent == [2] * 5
        await settle()
        for client, prefix in ((solo, "452-"), (admin, "452-/admin,")):
            frames = client.frames
            assert len(frames) == 15
            for n in range(5):
                head = str(frames[3 * n])
                assert head.startswith(prefix)
                assert json.loads(head[len(prefix) :]) == [
                    "file",
                    {"parts": [{"_placeholder": True, "num": 0}, [{"_placeholder": True, "num": 1}]]},
                    n,
                ]
                assert frames[3 * n + 1 : 3 * n + 3] == [b"\x01", b"\x02"]


async def test_exclude_skips_one_namespace_of_a_client(app: App) -> None:
    async with app.running():
        both, solo = await app.join("/sio/", "40", "40/admin,"), await app.join("/solo/")
        assert await app.rooms.emit("room", "news", 1, exclude=app.sockets["/sio//"]) == 2
        await settle()
        assert both.frames == ['42/admin,["news",1]'] and solo.frames == ['42["news",1]']
        assert await app.rooms.emit("nobody", "news") == 0


async def test_a_client_that_lost_its_connection_gets_the_events_when_it_is_back(app: App) -> None:
    async with app.running():
        first = await app.join("/back/", "40")
        await app.rooms.emit("room", "n", 0)
        await settle()
        pid = json.loads([m["text"] for m in first.sent if m.get("text", "").startswith("40")][0][2:])["pid"]
        offset = json.loads(str(first.frames[0])[2:])[-1]
        first.disconnect(1006)
        await settle()
        await app.rooms.emit("room", "n", 1, 2)
        await app.rooms.emit("room", "n", b"x")
        await app.rooms.broadcast("room", {"three": 3})

        second = Client(app.app, "/back/")
        second.send("40" + json.dumps({"pid": pid, "offset": offset}))
        await settle()
        texts = [str(f) for f in second.frames if isinstance(f, str)]
        assert [json.loads(t[t.index("[") :])[:-1] for t in texts] == [
            ["n", 1, 2],
            ["n", {"_placeholder": True, "num": 0}],
            ["message", {"three": 3}],
        ]
        assert second.frames[2] == b"x"
        await app.rooms.emit("room", "n", 4)
        await settle()
        assert str(second.frames[-1]).startswith('42["n",4,')


async def test_plain_websockets_get_the_event_in_their_own_format(app: App) -> None:
    async with app.running():
        solo, plain, raw = await app.join("/solo/"), await app.join("/json"), await app.join("/raw")
        for args in ((), ({"a": 1},), (None,), (1, 2)):
            assert await app.rooms.emit("room", "news", *args) == 3
        await settle()
        assert solo.frames == ['42["news"]', '42["news",{"a":1}]', '42["news",null]', '42["news",1,2]']
        assert [json.loads(f) for f in plain.frames] == [
            {"event": "news", "data": data} for data in (None, {"a": 1}, None, [1, 2])
        ]
        assert [json.loads(f) for f in raw.frames] == [None, {"a": 1}, None, [1, 2]]


async def test_binary_values_for_a_plain_member_are_refused_before_anybody_gets_them(app: App) -> None:
    async with app.running():
        solo, plain = await app.join("/solo/"), await app.join("/json")
        with pytest.raises(WebSocketError, match="plain WebSocket members"):
            await app.rooms.emit("room", "file", b"x")
        assert app.rooms.member_count("room") == 2
        assert await app.rooms.emit("room", "file", b"x", exclude=app.sockets["/json"]) == 1
        await settle()
        assert solo.frames == ['451-["file",{"_placeholder":true,"num":0}]', b"x"] and plain.frames == []


async def test_a_broadcast_is_a_message_event(app: App) -> None:
    """Anything but a packet makes the official client disconnect."""
    async with app.running():
        solo, both = await app.join("/solo/"), await app.join("/sio/", "40/admin,")
        plain, raw = await app.join("/json"), await app.join("/raw")
        messages: list[Any] = [
            {"event": "x"},
            [1],
            2,
            None,
            "hello",
            "2",
            "42",
            "41",
            "42 is it",
            '"',
            "430[]",
        ]
        for message in messages:
            assert await app.rooms.broadcast("room", message) == 4
        await settle()
        assert [json.loads(str(f)[2:]) for f in solo.frames] == [["message", m] for m in messages]
        assert [json.loads(str(f)[len("42/admin,") :]) for f in both.frames] == [
            ["message", m] for m in messages
        ]
        expected = [m if isinstance(m, str) else json.dumps(m) for m in messages]
        for client in (plain, raw):
            assert [str(f).replace(" ", "") for f in client.frames] == [m.replace(" ", "") for m in expected]


async def test_an_encoded_event_is_still_sent_as_it_is(app: App) -> None:
    async with app.running():
        solo = await app.join("/solo/")
        await app.rooms.broadcast("room", '42["news",{"a": 1}]')
        await app.rooms.broadcast("room", '451-["file",{"_placeholder":true,"num":0}]')
        await app.rooms.broadcast("room", b"x", as_bytes=True)
        await settle()
        assert solo.frames == ['42["news",{"a": 1}]', '451-["file",{"_placeholder":true,"num":0}]', b"x"]


@pytest.mark.parametrize("event", ["", "$cancel", None, 7])
async def test_an_event_needs_a_name(app: App, event: Any) -> None:
    async with app.running():
        await app.join("/solo/")
        with pytest.raises(ValueError, match="nonempty name"):
            await app.rooms.emit("room", event)


async def test_the_arguments_are_encoded_once(app: App, monkeypatch: pytest.MonkeyPatch) -> None:
    from lauren import websockets
    from lauren.channels import Channels as Hub

    count = 0
    encode, encode_hub = websockets._encode_json, Hub._encode

    def counting(*args: Any, **kwargs: Any) -> str:
        nonlocal count
        count += 1
        return encode(*args, **kwargs)

    def counting_hub(self: Any, data: Any) -> bytes:
        nonlocal count
        count += 1
        return encode_hub(self, data)

    async with app.running():
        clients = [await app.join("/solo/") for _ in range(5)] + [await app.join("/sio/", "40", "40/admin,")]
        monkeypatch.setattr(websockets, "_encode_json", counting)
        monkeypatch.setattr(Hub, "_encode", counting_hub)
        assert await app.rooms.emit("room", "n", {"a": 1}, 2) == 7
        assert count == 1
        await app.rooms.broadcast("room", {"a": 1})
        assert count <= 1 + (1 if app.channels else 3)  # at most one for each namespace
        await settle()
        assert all(len(client.frames) >= 2 for client in clients)


async def test_a_dead_member_is_dropped_and_the_others_get_the_event() -> None:
    app = App(channels=False)
    async with app.running():
        dead, alive = await app.join("/json"), await app.join("/solo/")
        app.sockets["/json"]._state_code = WebSocket.STATE_CLOSED
        assert await app.rooms.emit("room", "n", 1) == 1
        assert app.rooms.member_count("room") == 1 and alive.frames == ['42["n",1]'] and dead.frames == []


async def test_other_nodes_and_sse_streams_get_the_arguments_too() -> None:
    one, two = InMemoryPubSub.cluster(2)
    here, there = App(channels=True), App(channels=True)
    history = {"room": HistoryConfig(size=10, ttl=60)}
    async with here.running(pubsub=one, history=history), there.running(pubsub=two, history=history):
        solo, plain = await there.join("/solo/"), await there.join("/json")
        await here.join("/solo/")
        hub = await there.app.container.resolve(Channels)
        stream = hub.stream("room")
        first = asyncio.ensure_future(anext(stream))
        await settle()
        assert await here.rooms.emit("room", "n", 1, [2]) == 1
        assert await here.rooms.emit("room", "file", b"x") == 1  # no plain member on this node
        assert await here.rooms.emit("room", "n", 3) == 1
        await settle()
        assert solo.frames == [
            '42["n",1,[2]]',
            '451-["file",{"_placeholder":true,"num":0}]',
            b"x",
            '42["n",3]',
        ]
        assert [json.loads(f)["data"] for f in plain.frames] == [[1, [2]], 3]
        assert (await first).data == "[1,[2]]" and (await anext(stream)).data == "3"
        await stream.aclose()  # type: ignore[attr-defined]

"""Socket.IO binary events and acks through the whole WebSocket stack."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from lauren import LaurenFactory, WsLimits, module
from lauren.socketio import SocketIOConnection, on_socketio_event, socketio_controller
from lauren.testing import WsTestClient

HEADER = '451-["put",{"_placeholder":true,"num":0}]'


def _client(gateway: type, **kwargs: Any) -> WsTestClient:
    @module(controllers=[gateway])
    class AppModule: ...

    return WsTestClient(LaurenFactory.create(AppModule, **kwargs))


async def _handshake(ws: Any) -> None:
    await ws.receive_text()  # Engine.IO OPEN
    await ws.receive_text()  # Socket.IO CONNECT


async def _next(ws: Any) -> dict[str, Any]:
    return await asyncio.wait_for(ws.receive(), timeout=5)


def _recorder(**options: Any) -> tuple[type, list[Any]]:
    seen: list[Any] = []

    @socketio_controller("/sio/", **options)
    class Gateway:
        @on_socketio_event("put")
        async def put(self, conn: SocketIOConnection, *args: Any) -> None:
            seen.append("put")

        @on_socketio_event("disconnect")
        async def bye(self, conn: SocketIOConnection) -> None:
            seen.append("disconnect")

    return Gateway, seen


async def test_a_binary_event_reaches_the_handler_and_is_acked_with_binary() -> None:
    @socketio_controller("/sio/")
    class Gateway:
        @on_socketio_event("put")
        async def put(self, conn: SocketIOConnection, body: dict, tail: bytes) -> tuple:
            await conn.emit("seen", {"deep": [bytearray(body["file"])]})
            return body["file"] + tail, {"n": 1}

    async with _client(Gateway).connect("/sio/") as ws:
        await _handshake(ws)
        await ws.send_text(
            '452-9["put",{"file":{"_placeholder":true,"num":0}},{"_placeholder":true,"num":1}]'
        )
        await ws.send_bytes(b"\x00\xff")
        await ws.send_text("2")  # an Engine.IO PING is not part of the packet
        assert await ws.receive_text() == "3"
        await ws.send_bytes(b"end")

        assert await ws.receive_text() == '451-["seen",{"deep":[{"_placeholder":true,"num":0}]}]'
        assert await ws.receive_bytes() == b"\x00\xff"
        assert await ws.receive_text() == '461-9[{"_placeholder":true,"num":0},{"n":1}]'
        assert await ws.receive_bytes() == b"\x00\xffend"


async def test_a_failing_binary_handler_acks_the_error() -> None:
    @socketio_controller("/sio/")
    class Gateway:
        @on_socketio_event("put")
        async def put(self, conn: SocketIOConnection, data: bytes) -> None:
            raise ValueError(f"bad {len(data)}")

    async with _client(Gateway).connect("/sio/") as ws:
        await _handshake(ws)
        await ws.send_text('451-4["put",{"_placeholder":true,"num":0}]')
        await ws.send_bytes(b"abc")

        assert await ws.receive_text() == '434[{"error":"bad 3"}]'
        assert json.loads((await ws.receive_text())[2:])[0] == "error"


@pytest.mark.parametrize(
    ("frames", "code"),
    [
        ([b"stray"], 1003),
        ([HEADER, '42["put"]'], 1003),
        ([HEADER, "41"], 1003),
        (['453-["put"]'], 1003),
        (['45x-["put"]'], 1003),
        (['451-["put",{"_placeholder":true,"num":5}]', b"x"], 1003),
        ([HEADER, b"x" * 65], 1009),
        (['452-["put"]', b"x" * 40, b"x" * 40], 1009),
    ],
)
async def test_a_broken_binary_packet_closes_the_connection(frames: list[Any], code: int) -> None:
    gateway, seen = _recorder(max_attachments=2, max_payload_bytes=64)
    async with _client(gateway).connect("/sio/") as ws:
        await _handshake(ws)
        for frame in frames:
            await (ws.send_bytes(frame) if isinstance(frame, bytes) else ws.send_text(frame))
        closed = await _next(ws)

    assert (closed["type"], closed["code"]) == ("websocket.close", code)
    assert seen == ["disconnect"]


async def test_an_extra_attachment_closes_after_the_event_was_handled() -> None:
    gateway, seen = _recorder()
    async with _client(gateway).connect("/sio/") as ws:
        await _handshake(ws)
        for frame in (HEADER, b"one"):
            await (ws.send_bytes(frame) if isinstance(frame, bytes) else ws.send_text(frame))
        await ws.send_bytes(b"two")
        closed = await _next(ws)

    assert closed["code"] == 1003
    assert seen == ["put", "disconnect"]


async def test_disconnecting_in_the_middle_of_a_packet_releases_its_attachments() -> None:
    kept: list[SocketIOConnection] = []
    seen: list[str] = []

    @socketio_controller("/sio/")
    class Gateway:
        @on_socketio_event("put")
        async def put(self, conn: SocketIOConnection) -> None:
            seen.append("put")

        @on_socketio_event("disconnect")
        async def bye(self, conn: SocketIOConnection) -> None:
            kept.append(conn)

    async with _client(Gateway).connect("/sio/") as ws:
        await _handshake(ws)
        await ws.send_text('452-["put"]')
        await ws.send_bytes(b"x")

    decoder = kept[0].websocket.state.get("__sio_decoder__")
    assert (decoder._pending, decoder._buffers, seen) == (None, [], [])


async def test_ws_limits_apply_to_attachments() -> None:
    gateway, seen = _recorder()
    client = _client(gateway, ws_limits=WsLimits(max_message_bytes=100))
    async with client.connect("/sio/") as ws:
        await _handshake(ws)
        await ws.send_text(HEADER)
        await ws.send_bytes(b"x" * 101)
        closed = await _next(ws)

    assert (closed["code"], closed["reason"]) == (1009, "message_too_big")
    assert seen == ["disconnect"]


# ---------------------------------------------------------------------------
# Outbound atomicity, against a transport that yields inside every send
# ---------------------------------------------------------------------------


def _assert_packets_are_whole(frames: list[dict[str, Any]]) -> int:
    """Every binary header is followed at once by exactly its attachments; returns the packet count."""
    packets = 0
    position = 0
    while position < len(frames):
        text = frames[position].get("text")
        assert text is not None, "an attachment without its header"
        position += 1
        if text.startswith("45"):
            packets += 1
            for number in range(int(text[2 : text.index("-")])):
                expected = f"{json.loads(text[text.index('[') :])[0]}:{number}".encode()
                assert frames[position].get("bytes") == expected
                position += 1
    return packets


def _slow_transport(conn: SocketIOConnection) -> list[dict[str, Any]]:
    """Record what reaches the server, yielding to other tasks before and after each frame."""
    frames: list[dict[str, Any]] = []
    send = conn.websocket._send

    async def slow(message: dict[str, Any]) -> None:
        await asyncio.sleep(0)
        frames.append(message)
        await send(message)
        await asyncio.sleep(0)

    conn.websocket._send = slow
    return frames


async def test_no_frame_interleaves_with_a_binary_packet() -> None:
    frames: list[dict[str, Any]] = []

    @socketio_controller("/sio/", ping_interval_ms=1, ping_timeout_ms=5_000)
    class Gateway:
        @on_socketio_event("go")
        async def go(self, conn: SocketIOConnection) -> str:
            recorded = _slow_transport(conn)
            await asyncio.gather(
                *(conn.emit(f"e{n}", *(f"e{n}:{i}".encode() for i in range(3))) for n in range(10)),
                *(conn.emit("json", n) for n in range(10)),
                *(conn.websocket.emit("raw", n) for n in range(10)),
                *(conn.websocket.send_text("6") for _ in range(10)),
            )
            frames.extend(recorded)
            return "done"

    async with _client(Gateway).connect("/sio/") as ws:
        await _handshake(ws)
        await ws.send_text('421["go"]')
        while (await _next(ws)).get("text") != '431["done"]':
            pass

    assert _assert_packets_are_whole(frames) == 10
    assert sum(1 for frame in frames if frame.get("text") == "6") == 10


async def test_a_cancelled_emit_still_finishes_the_packet_it_started() -> None:
    outcome: list[Any] = []

    @socketio_controller("/sio/")
    class Gateway:
        @on_socketio_event("go")
        async def go(self, conn: SocketIOConnection) -> str:
            recorded = _slow_transport(conn)
            first = asyncio.create_task(conn.emit("a", b"a:0", b"a:1", b"a:2"))
            while not recorded:
                await asyncio.sleep(0)
            waiting = asyncio.create_task(conn.emit("b", b"b:0"))
            await asyncio.sleep(0)
            waiting.cancel()  # it has sent nothing yet, so it must send nothing at all
            first.cancel()
            results = await asyncio.gather(first, waiting, return_exceptions=True)
            await conn.emit("after")
            outcome.append((results, recorded))
            return "done"

    async with _client(Gateway).connect("/sio/") as ws:
        await _handshake(ws)
        await ws.send_text('421["go"]')
        while (await _next(ws)).get("text") != '431["done"]':
            pass

    results, recorded = outcome[0]
    assert all(isinstance(result, asyncio.CancelledError) for result in results)
    assert _assert_packets_are_whole(recorded) == 1
    assert '42["after"]' in [frame.get("text") for frame in recorded]

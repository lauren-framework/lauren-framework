"""Socket.IO on the WsProtocol seam: server heartbeat, no runtime patching, protocol framing."""

from __future__ import annotations

import asyncio
import inspect
import json
from typing import Any

import pytest

from lauren import (
    InboundFrame,
    LaurenFactory,
    SocketIOProtocol,
    WebSocket,
    module,
    on_message,
    ws_controller,
)
from lauren._socketio import (
    EIO_MESSAGE,
    EIO_PING,
    EIO_PONG,
    SIO_ACK,
    SIO_EVENT,
    decode_engineio,
    decode_socketio,
)
from lauren.exceptions import DecoratorUsageError
from lauren.socketio import SocketIOConnection, on_socketio_event, socketio_controller
from lauren.testing import WsTestClient


def _app(gateway: type, **kwargs: Any) -> Any:
    @module(controllers=[gateway])
    class AppModule: ...

    return LaurenFactory.create(AppModule, **kwargs)


async def _text(ws: Any) -> str:
    return await asyncio.wait_for(ws.receive_text(), timeout=5)


async def _handshake(ws: Any) -> None:
    await _text(ws)  # Engine.IO OPEN
    await _text(ws)  # Socket.IO CONNECT


def _event(frame: str) -> list[Any]:
    packet = decode_socketio(decode_engineio(frame).inner)
    assert packet.type == SIO_EVENT
    return packet.data


# ---------------------------------------------------------------------------
# The runtime holds no Socket.IO special case
# ---------------------------------------------------------------------------


def test_importing_the_adapter_leaves_the_runtime_unpatched() -> None:
    import lauren._ws_runtime as runtime
    import lauren.socketio  # noqa: F401

    assert not hasattr(runtime, "__sio_hook_installed__")
    assert runtime._dispatch_text.__module__ == "lauren._ws_runtime"
    assert runtime._dispatch_text.__qualname__ == "_dispatch_text"


def test_socketio_controller_is_a_ws_controller_with_the_protocol() -> None:
    @socketio_controller("/sio/", ping_interval_ms=1500, ping_timeout_ms=900, max_payload_bytes=2048)
    class Gateway: ...

    protocol = Gateway.__dict__["__lauren_ws_controller__"].protocol

    assert isinstance(protocol, SocketIOProtocol)
    assert (protocol.ping_interval, protocol.ping_timeout, protocol.max_payload) == (1.5, 0.9, 2048)
    assert (protocol.heartbeat_interval, protocol.heartbeat_timeout) == (1.5, 0.9)


async def test_handler_signatures_are_read_once_not_per_event(monkeypatch: pytest.MonkeyPatch) -> None:
    @socketio_controller("/sio/")
    class Gateway:
        @on_socketio_event("sum")
        async def total(self, conn: SocketIOConnection, a: int, b: int) -> int:
            return a + b

    app = _app(Gateway)

    class NoSignature:
        """``inspect`` as lauren.socketio sees it, minus ``signature``."""

        def __getattr__(self, name: str) -> Any:
            if name == "signature":
                raise AssertionError("inspect.signature ran on the event path")
            return getattr(inspect, name)

    monkeypatch.setattr("lauren.socketio.inspect", NoSignature())
    async with WsTestClient(app).connect("/sio/") as ws:
        await _handshake(ws)
        await ws.send_text('421["sum",2,3]')

        packet = decode_socketio(decode_engineio(await _text(ws)).inner)

    assert (packet.type, packet.ack_id, packet.data) == (SIO_ACK, 1, [5])


# ---------------------------------------------------------------------------
# Server-driven heartbeat (Engine.IO v4)
# ---------------------------------------------------------------------------


async def test_the_server_sends_pings_at_the_configured_interval() -> None:
    @socketio_controller("/sio/", ping_interval_ms=20, ping_timeout_ms=5_000)
    class Gateway: ...

    async with WsTestClient(_app(Gateway)).connect("/sio/") as ws:
        await _handshake(ws)
        first = await _text(ws)
        await ws.send_text(EIO_PONG)
        second = await _text(ws)

    assert first == second == EIO_PING


async def test_a_client_that_answers_pings_stays_connected() -> None:
    @socketio_controller("/sio/", ping_interval_ms=20, ping_timeout_ms=5_000)
    class Gateway:
        @on_socketio_event("hello")
        async def hello(self, conn: SocketIOConnection, name: str) -> str:
            return f"hi {name}"

    async with WsTestClient(_app(Gateway)).connect("/sio/") as ws:
        await _handshake(ws)
        for _ in range(3):
            assert await _text(ws) == EIO_PING
            await ws.send_text(EIO_PONG)
        await ws.send_text('427["hello","amy"]')
        while True:
            frame = await _text(ws)
            if frame != EIO_PING:
                break
            await ws.send_text(EIO_PONG)

    packet = decode_socketio(decode_engineio(frame).inner)
    assert (packet.type, packet.ack_id, packet.data) == (SIO_ACK, 7, ["hi amy"])


async def test_a_missing_pong_closes_the_connection_with_1001() -> None:
    @socketio_controller("/sio/", ping_interval_ms=20, ping_timeout_ms=40)
    class Gateway: ...

    async with WsTestClient(_app(Gateway)).connect("/sio/") as ws:
        await _handshake(ws)
        assert await _text(ws) == EIO_PING  # never answered

        closed = await asyncio.wait_for(ws.receive(), timeout=5)

    assert (closed["type"], closed["code"], closed["reason"]) == (
        "websocket.close",
        1001,
        "heartbeat_timeout",
    )


async def test_the_disconnect_handler_still_runs_after_a_heartbeat_timeout() -> None:
    seen: list[str] = []

    @socketio_controller("/sio/", ping_interval_ms=20, ping_timeout_ms=40)
    class Gateway:
        @on_socketio_event("disconnect")
        async def gone(self, conn: SocketIOConnection) -> None:
            seen.append(conn.sid)

    async with WsTestClient(_app(Gateway)).connect("/sio/") as ws:
        await _handshake(ws)
        await asyncio.wait_for(ws.receive(), timeout=5)  # PING
        await asyncio.wait_for(ws.receive(), timeout=5)  # close

    assert len(seen) == 1


async def test_a_client_close_packet_ends_the_connection() -> None:
    @socketio_controller("/sio/")
    class Gateway: ...

    async with WsTestClient(_app(Gateway)).connect("/sio/") as ws:
        await _handshake(ws)
        await ws.send_text("1")  # Engine.IO CLOSE

        closed = await asyncio.wait_for(ws.receive(), timeout=5)

    assert (closed["type"], closed["code"]) == ("websocket.close", 1000)


async def test_non_message_engineio_packets_are_ignored() -> None:
    @socketio_controller("/sio/")
    class Gateway:
        @on_socketio_event("ok")
        async def ok(self, conn: SocketIOConnection) -> str:
            return "still here"

    async with WsTestClient(_app(Gateway)).connect("/sio/") as ws:
        await _handshake(ws)
        await ws.send_text("6")  # NOOP
        await ws.send_text("")  # empty frame: not valid Engine.IO
        await ws.send_text("9nonsense")  # unknown packet type
        await ws.send_text('421["ok"]')

        packet = decode_socketio(decode_engineio(await _text(ws)).inner)

    assert packet.data == ["still here"]


# ---------------------------------------------------------------------------
# Errors reach the client as an event, not as a frame it cannot parse
# ---------------------------------------------------------------------------


async def test_a_failing_handler_is_reported_as_an_error_event() -> None:
    @socketio_controller("/sio/")
    class Gateway:
        @on_socketio_event("crash")
        async def crash(self, conn: SocketIOConnection) -> None:
            raise ValueError("boom")

    async with WsTestClient(_app(Gateway)).connect("/sio/") as ws:
        await _handshake(ws)
        await ws.send_text('42["crash"]')
        error = await _text(ws)

    event = _event(error)
    assert error.startswith(EIO_MESSAGE)  # a valid Engine.IO MESSAGE, never a bare JSON object
    assert event[0] == "error"
    assert event[1]["code"] == "websocket_error"


# ---------------------------------------------------------------------------
# SocketIOProtocol as a plain WsProtocol
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("field", ["ping_interval", "ping_timeout", "max_payload"])
@pytest.mark.parametrize("value", [0, -1, True, "5"])
def test_socketio_protocol_validates_its_numbers(field: str, value: Any) -> None:
    with pytest.raises(DecoratorUsageError):
        SocketIOProtocol(**{field: value})


@pytest.mark.parametrize("value", [0, -1, True, "5", 1.5])
def test_socketio_protocol_validates_max_attachments(value: Any) -> None:
    with pytest.raises(DecoratorUsageError, match="max_attachments"):
        SocketIOProtocol(max_attachments=value)


def test_socketio_protocol_framing() -> None:
    protocol = SocketIOProtocol()
    encode = json.dumps

    assert protocol.heartbeat() == EIO_PING
    assert protocol.decode("2").kind == "heartbeat"  # type: ignore[union-attr]
    assert protocol.decode("2").reply == EIO_PONG  # type: ignore[union-attr]
    assert protocol.decode("3").kind == "heartbeat_ack"  # type: ignore[union-attr]
    assert protocol.decode("1").kind == "close"  # type: ignore[union-attr]
    assert protocol.decode("0{}") is None
    assert protocol.decode(b"binary") is None
    frame = protocol.decode('42["e",1]')
    assert isinstance(frame, InboundFrame)
    assert (frame.event, frame.data, frame.raw.inner) == ("*", '42["e",1]', '2["e",1]')
    assert protocol.encode_event("tick", {"n": 1}, encode=encode) == '42["tick", {"n": 1}]'
    assert protocol.encode_event("tick", None, encode=encode) == '42["tick"]'
    assert protocol.encode_error({"code": "c"}, encode=encode) == '42["error", {"code": "c"}]'
    ack = protocol.encode_reply(InboundFrame("e", None, 12), ok=True, data={"a": 1}, encode=encode)
    assert ack == '4312[{"a": 1}]'
    failed = protocol.encode_reply(InboundFrame("e", None, 12), ok=False, error={"code": "c"}, encode=encode)
    assert failed == '4312[{"error": {"code": "c"}}]'
    pushed = protocol.encode_reply(
        InboundFrame("e", None, "x"), ok=True, data=1, event="renamed", encode=encode
    )
    assert pushed == '42["renamed", 1]'


async def test_a_handler_without_parameters_is_called_bare() -> None:
    @socketio_controller("/sio/")
    class Gateway:
        @on_socketio_event("bare")
        async def bare() -> str:  # type: ignore[misc]
            return "no self, no conn"

    async with WsTestClient(_app(Gateway)).connect("/sio/") as ws:
        await _handshake(ws)
        await ws.send_text('425["bare"]')

        packet = decode_socketio(decode_engineio(await _text(ws)).inner)

    assert (packet.type, packet.ack_id, packet.data) == (SIO_ACK, 5, ["no self, no conn"])


def test_socketio_protocol_repr() -> None:
    assert repr(SocketIOProtocol(ping_interval=1, ping_timeout=2, max_payload=3)) == (
        "SocketIOProtocol(ping_interval=1.0, ping_timeout=2.0, max_payload=3, max_attachments=10)"
    )


async def test_the_protocol_works_without_socketio_controller() -> None:
    seen: list[str] = []

    @ws_controller("/raw-sio", protocol=SocketIOProtocol(ping_interval=60, ping_timeout=60))
    class Gateway:
        @on_message("*")
        async def any(self, ws: WebSocket, frame: InboundFrame) -> None:
            seen.append(frame.data)
            await ws.emit("seen", {"n": len(seen)})

    async with WsTestClient(_app(Gateway)).connect("/raw-sio") as ws:
        await _handshake(ws)
        await ws.send_text('42["x"]')
        pushed = _event(await _text(ws))

    assert seen == ['42["x"]']
    assert pushed == ["seen", {"n": 1}]

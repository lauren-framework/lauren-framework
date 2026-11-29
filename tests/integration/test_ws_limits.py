"""Per-connection limits, heartbeat, subprotocol negotiation and per-message denial policy."""

from __future__ import annotations

import asyncio
import json
from typing import Any, ClassVar

import pytest

from lauren import (
    JsonEnvelopeProtocol,
    LaurenFactory,
    WebSocket,
    WsLimits,
    module,
    on_connect,
    on_disconnect,
    on_message,
    use_guards,
    ws_controller,
)
from lauren.testing import WsTestClient


def _app(gateway: type, **kwargs: Any) -> Any:
    @module(controllers=[gateway])
    class AppModule: ...

    return LaurenFactory.create(AppModule, **kwargs)


async def _next(ws: Any) -> dict[str, Any]:
    return await asyncio.wait_for(ws.receive(), timeout=5)


async def _frame(ws: Any) -> dict[str, Any]:
    return await asyncio.wait_for(ws.receive_json(), timeout=5)


def _gateway(path: str, **options: Any) -> type:
    @ws_controller(path, **options)
    class Gateway:
        @on_message("echo")
        async def echo(self, ws: WebSocket) -> dict:
            return {"echo": True}

        @on_message("__binary__")
        async def blob(self, data: bytes) -> None: ...

    return Gateway


# ---------------------------------------------------------------------------
# max_message_bytes
# ---------------------------------------------------------------------------


async def test_an_oversized_text_frame_closes_with_1009() -> None:
    app = _app(_gateway("/ws", limits=WsLimits(max_message_bytes=100)))

    async with WsTestClient(app).connect("/ws") as ws:
        await ws.send_text(json.dumps({"event": "echo", "data": "x" * 200}))

        closed = await _next(ws)

    assert closed["type"] == "websocket.close"
    assert (closed["code"], closed["reason"]) == (1009, "message_too_big")


async def test_a_frame_at_the_limit_is_accepted_and_one_byte_more_is_not() -> None:
    request = json.dumps({"event": "echo", "data": None, "ref": "1"})  # what ``ws.request`` sends
    app = _app(_gateway("/ws", limits=WsLimits(max_message_bytes=len(request))))

    async with WsTestClient(app).connect("/ws") as ws:
        reply = await ws.request("echo")
        await ws.send_text(request + " ")  # one byte over

        closed = await _next(ws)

    assert reply == {"echo": True}
    assert closed["code"] == 1009


async def test_the_limit_counts_utf8_bytes_not_characters() -> None:
    # 30 characters of 2 bytes each: under a 50-char limit, over a 50-byte one.
    text = '{"event":"echo","data":"' + "é" * 14 + '"}'
    assert len(text) < 50 < len(text.encode())
    app = _app(_gateway("/ws", limits=WsLimits(max_message_bytes=50)))

    async with WsTestClient(app).connect("/ws") as ws:
        await ws.send_text(text)

        closed = await _next(ws)

    assert closed["code"] == 1009


async def test_an_oversized_binary_frame_closes_with_1009() -> None:
    app = _app(_gateway("/ws", limits=WsLimits(max_message_bytes=8)))

    async with WsTestClient(app).connect("/ws") as ws:
        await ws.send_bytes(b"x" * 9)

        closed = await _next(ws)

    assert closed["code"] == 1009


# ---------------------------------------------------------------------------
# messages_per_second / burst
# ---------------------------------------------------------------------------

# A refill of 0.001 tokens a second is nothing across a test: the bucket is its burst, once.
SLOW = WsLimits(messages_per_second=0.001, burst=2)


async def test_frames_over_the_rate_are_answered_with_rate_limited_then_the_connection_closes() -> None:
    app = _app(_gateway("/ws", limits=SLOW))

    async with WsTestClient(app).connect("/ws") as ws:
        await ws.send_event("echo", ref="1")
        await ws.send_event("echo", ref="2")
        accepted = [await _frame(ws), await _frame(ws)]
        limited: list[dict[str, Any]] = []
        closed: dict[str, Any] = {}
        for number in range(3, 13):  # keep hammering until the connection is closed
            await ws.send_event("echo", ref=str(number))
            message = await _next(ws)
            if message["type"] == "websocket.close":
                closed = message
                break
            limited.append(json.loads(message["text"]))

    assert [frame["ok"] for frame in accepted] == [True, True]
    assert 1 <= len(limited) <= 2  # the bucket's debt allows at most ``burst`` rejected frames
    assert limited[0]["ref"] == "3"
    assert limited[0]["ok"] is False
    assert limited[0]["error"]["code"] == "rate_limited"
    assert limited[0]["error"]["detail"] == {"messages_per_second": 0.001, "burst": 2}
    assert (closed["code"], closed["reason"]) == (1008, "rate_limited")


async def test_a_rate_limited_frame_without_a_ref_gets_an_uncorrelated_error() -> None:
    app = _app(_gateway("/ws", limits=SLOW))

    async with WsTestClient(app).connect("/ws") as ws:
        await ws.send_event("echo")
        await ws.send_event("echo")
        await ws.send_event("echo")
        frame = await _frame(ws)

    assert set(frame) == {"error"}
    assert frame["error"]["code"] == "rate_limited"


async def test_a_binary_frame_over_the_rate_is_rejected_too() -> None:
    app = _app(_gateway("/ws", limits=SLOW))

    async with WsTestClient(app).connect("/ws") as ws:
        for _ in range(3):
            await ws.send_bytes(b"x")
        frame = await _frame(ws)

    assert frame["error"]["code"] == "rate_limited"


async def test_the_app_default_limits_cover_gateways_without_their_own() -> None:
    app = _app(_gateway("/ws"), ws_limits=WsLimits(max_message_bytes=10))

    async with WsTestClient(app).connect("/ws") as ws:
        await ws.send_text(json.dumps({"event": "echo", "data": "x" * 50}))

        closed = await _next(ws)

    assert closed["code"] == 1009


async def test_a_gateway_limit_wins_over_the_app_default() -> None:
    app = _app(
        _gateway("/ws", limits=WsLimits(max_message_bytes=10_000)), ws_limits=WsLimits(max_message_bytes=10)
    )

    async with WsTestClient(app).connect("/ws") as ws:
        reply = await ws.request("echo", {"pad": "x" * 100})

    assert reply == {"echo": True}


# ---------------------------------------------------------------------------
# idle_timeout
# ---------------------------------------------------------------------------


async def test_an_idle_connection_closes_with_1001_and_runs_on_disconnect() -> None:
    disconnected: list[int | None] = []

    @ws_controller("/idle", limits=WsLimits(idle_timeout=0.05))
    class Gateway:
        @on_disconnect
        async def gone(self, ws: WebSocket) -> None:
            disconnected.append(ws.close_code)

    async with WsTestClient(_app(Gateway)).connect("/idle") as ws:
        closed = await _next(ws)

    assert (closed["type"], closed["code"], closed["reason"]) == ("websocket.close", 1001, "idle_timeout")
    assert disconnected == [1001]


async def test_traffic_keeps_a_connection_from_idling() -> None:
    app = _app(_gateway("/ws", limits=WsLimits(idle_timeout=30)))

    async with WsTestClient(app).connect("/ws") as ws:
        first = await ws.request("echo")
        second = await ws.request("echo")

    assert first == second == {"echo": True}


# ---------------------------------------------------------------------------
# heartbeat
# ---------------------------------------------------------------------------


async def test_the_gateway_heartbeat_sends_the_protocol_frame_periodically() -> None:
    app = _app(_gateway("/ws", heartbeat=0.02))

    async with WsTestClient(app).connect("/ws") as ws:
        first = await _frame(ws)
        second = await _frame(ws)

    assert first == second == {"event": "$heartbeat"}


async def test_a_client_heartbeat_is_acknowledged() -> None:
    async with WsTestClient(_app(_gateway("/ws"))).connect("/ws") as ws:
        await ws.send_event("$heartbeat")

        ack = await _frame(ws)

    assert ack == {"event": "$heartbeat_ack"}


async def test_a_heartbeat_ack_is_accepted_silently() -> None:
    async with WsTestClient(_app(_gateway("/ws"))).connect("/ws") as ws:
        await ws.send_event("$heartbeat_ack")

        assert await ws.request("echo") == {"echo": True}


async def test_a_protocol_without_a_heartbeat_frame_sends_none() -> None:
    class Silent(JsonEnvelopeProtocol):
        def heartbeat(self) -> None:
            return None

    app = _app(_gateway("/ws", protocol=Silent(), heartbeat=0.01))

    async with WsTestClient(app).connect("/ws") as ws:
        await asyncio.sleep(0.05)
        reply = await ws.request("echo")

    assert reply == {"echo": True}


async def test_a_protocol_heartbeat_timeout_closes_a_silent_client() -> None:
    class Strict(JsonEnvelopeProtocol):
        heartbeat_interval: ClassVar[float | None] = 0.02
        heartbeat_timeout: ClassVar[float | None] = 0.05

    app = _app(_gateway("/ws", protocol=Strict()))

    async with WsTestClient(app).connect("/ws") as ws:
        ping = await _frame(ws)
        closed = await _next(ws)

    assert ping == {"event": "$heartbeat"}
    assert (closed["code"], closed["reason"]) == (1001, "heartbeat_timeout")


async def test_a_client_that_acknowledges_heartbeats_stays_connected() -> None:
    class Strict(JsonEnvelopeProtocol):
        heartbeat_interval: ClassVar[float | None] = 0.02
        heartbeat_timeout: ClassVar[float | None] = 5.0

    app = _app(_gateway("/ws", protocol=Strict()))

    async with WsTestClient(app).connect("/ws") as ws:
        for _ in range(3):
            assert (await _frame(ws)) == {"event": "$heartbeat"}
            await ws.send_event("$heartbeat_ack")
        reply = await ws.request("echo")

    assert reply == {"echo": True}


async def test_a_running_handler_is_not_held_against_a_missed_heartbeat_ack() -> None:
    release = asyncio.Event()

    class Strict(JsonEnvelopeProtocol):
        heartbeat_interval: ClassVar[float | None] = 0.01
        heartbeat_timeout: ClassVar[float | None] = 0.02

    @ws_controller("/slow", protocol=Strict())
    class Gateway:
        @on_message("slow")
        async def slow(self) -> dict:
            await release.wait()
            return {"done": True}

    async with WsTestClient(_app(Gateway)).connect("/slow") as ws:
        await ws.send_event("slow", ref="s")
        await asyncio.sleep(0.1)  # many heartbeat periods while the sequential handler runs
        release.set()

        reply = None
        frames = []
        while True:
            frame = await _frame(ws)
            if frame.get("ref") == "s":
                reply = frame
                break
            frames.append(frame)

    assert reply == {"event": "slow", "ref": "s", "ok": True, "data": {"done": True}}
    assert frames  # heartbeats were sent meanwhile; the connection survived them


# ---------------------------------------------------------------------------
# Subprotocol negotiation
# ---------------------------------------------------------------------------


async def test_the_default_protocol_selects_its_own_subprotocol_when_offered() -> None:
    async with WsTestClient(_app(_gateway("/ws"))).connect("/ws", subprotocols=["x", "lauren.json.v1"]) as ws:
        selected = ws.accepted_subprotocol

    assert selected == "lauren.json.v1"


async def test_the_default_protocol_accepts_clients_that_offer_nothing_it_knows() -> None:
    async with WsTestClient(_app(_gateway("/ws"))).connect("/ws", subprotocols=["chat"]) as ws:
        assert ws.accepted_subprotocol is None
        assert await ws.request("echo") == {"echo": True}


class _Custom(JsonEnvelopeProtocol):
    name = "custom"
    subprotocols = ("custom.v2", "custom.v1")


async def test_a_protocol_that_requires_a_subprotocol_picks_the_first_it_prefers() -> None:
    app = _app(_gateway("/ws", protocol=_Custom()))

    async with WsTestClient(app).connect("/ws", subprotocols=["custom.v1", "custom.v2"]) as ws:
        assert ws.accepted_subprotocol == "custom.v2"


@pytest.mark.parametrize("offered", [[], ["something.else"]])
async def test_a_protocol_that_requires_a_subprotocol_rejects_mismatches_with_1002(
    offered: list[str],
) -> None:
    app = _app(_gateway("/ws", protocol=_Custom()))

    ws = WsTestClient(app).connect("/ws", subprotocols=offered)
    async with ws:
        assert (ws.close_code, ws.close_reason) == (1002, "subprotocol_mismatch")


async def test_an_explicit_accept_subprotocol_wins_over_negotiation() -> None:
    @ws_controller("/ws")
    class Gateway:
        @on_connect
        async def hello(self, ws: WebSocket) -> None:
            await ws.accept(subprotocol="chat")

    async with WsTestClient(_app(Gateway)).connect("/ws", subprotocols=["chat", "lauren.json.v1"]) as ws:
        assert ws.accepted_subprotocol == "chat"


# ---------------------------------------------------------------------------
# on_message_denied
# ---------------------------------------------------------------------------


class _DenyAll:
    async def can_activate(self, ctx: Any) -> bool:
        return False


async def test_on_message_denied_close_ends_the_connection_with_1008() -> None:
    @ws_controller("/deny", on_message_denied="close")
    class Gateway:
        @on_message("admin.kick")
        @use_guards(_DenyAll)
        async def kick(self) -> None:
            raise AssertionError("a denied handler must not run")

    async with WsTestClient(_app(Gateway)).connect("/deny") as ws:
        await ws.send_event("admin.kick", ref="1")

        closed = await _next(ws)

    assert (closed["type"], closed["code"], closed["reason"]) == ("websocket.close", 1008, "forbidden")


async def test_on_message_denied_reply_keeps_the_connection_open() -> None:
    @ws_controller("/deny")
    class Gateway:
        @on_message("admin.kick")
        @use_guards(_DenyAll)
        async def kick(self) -> None:
            raise AssertionError("a denied handler must not run")

        @on_message("ok")
        async def ok(self) -> str:
            return "fine"

    async with WsTestClient(_app(Gateway)).connect("/deny") as ws:
        await ws.send_event("admin.kick")
        denied = await _frame(ws)
        still_open = await ws.request("ok")

    assert denied["error"]["code"] == "forbidden"
    assert still_open == "fine"

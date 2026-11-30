"""Typed outbound events: ``@emits`` and ``ws.emit``."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any

import pytest

from lauren import (
    Json,
    LaurenFactory,
    WebSocket,
    WebSocketError,
    WebSocketValidationError,
    emits,
    module,
    on_connect,
    on_message,
    ws_controller,
)
from lauren.testing import WsTestClient


@dataclass
class TokenUsage:
    model: str
    input_tokens: int
    output_tokens: int


@dataclass
class ToolStarted:
    tool: str


@dataclass
class Unregistered:
    x: int


@dataclass
class Command:
    kind: str


def _app(gateway: type, **kwargs: Any) -> Any:
    @module(controllers=[gateway])
    class AppModule: ...

    return LaurenFactory.create(AppModule, **kwargs)


async def _frame(ws: Any) -> dict[str, Any]:
    return await asyncio.wait_for(ws.receive_json(), timeout=2)


@emits(TokenUsage, event="token_usage")
@emits(ToolStarted, event="tool_started")
@ws_controller("/ws/banking")
class Banking:
    @on_message("usage")
    async def usage(self, ws: WebSocket) -> None:
        await ws.emit(TokenUsage(model="m", input_tokens=10, output_tokens=3))

    @on_message("untyped")
    async def untyped(self, ws: WebSocket) -> None:
        await ws.emit("balance_changed", {"amount": 5})

    @on_message("bare")
    async def bare(self, ws: WebSocket) -> None:
        await ws.emit("heartbeat")

    @on_message("dict_form")
    async def dict_form(self, ws: WebSocket) -> None:
        await ws.emit("token_usage", {"model": "m", "input_tokens": 1, "output_tokens": 2})

    @on_message("bad_dict")
    async def bad_dict(self, ws: WebSocket) -> None:
        await ws.emit("token_usage", {"model": "m"})

    @on_message("unregistered")
    async def unregistered(self, ws: WebSocket) -> None:
        await ws.emit(Unregistered(1))

    @on_message("both")
    async def both(self, ws: WebSocket) -> None:
        await ws.emit(ToolStarted("grep"), {"extra": 1})  # type: ignore[call-overload]


async def test_a_typed_emit_uses_the_registered_event_name() -> None:
    async with WsTestClient(_app(Banking)).connect("/ws/banking") as ws:
        await ws.send_event("usage")

        frame = await _frame(ws)

    assert frame == {"event": "token_usage", "data": {"model": "m", "input_tokens": 10, "output_tokens": 3}}


async def test_the_untyped_form_is_allowed_by_default() -> None:
    async with WsTestClient(_app(Banking)).connect("/ws/banking") as ws:
        await ws.send_event("untyped")
        await ws.send_event("bare")

        pushed = await ws.expect_event("balance_changed")
        bare = await _frame(ws)

    assert pushed == {"amount": 5}
    assert bare == {"event": "heartbeat", "data": None}


async def test_expect_event_skips_other_frames_but_leaves_them_buffered() -> None:
    async with WsTestClient(_app(Banking)).connect("/ws/banking") as ws:
        await ws.send_event("untyped")
        await ws.send_event("usage")

        usage = await ws.expect_event("token_usage")
        skipped = await _frame(ws)

    assert usage["input_tokens"] == 10
    assert skipped["event"] == "balance_changed"


async def test_expect_event_times_out() -> None:
    async with WsTestClient(_app(Banking)).connect("/ws/banking") as ws:
        with pytest.raises(TimeoutError, match="token_usage"):
            await ws.expect_event("token_usage", timeout=0.05)


async def test_a_type_without_a_declaration_cannot_be_emitted() -> None:
    errors: list[Exception] = []

    @emits(TokenUsage, event="token_usage")
    @ws_controller("/ws/x")
    class Gateway:
        @on_message("go")
        async def go(self, ws: WebSocket) -> None:
            try:
                await ws.emit(Unregistered(1))
            except WebSocketError as exc:
                errors.append(exc)
                raise

    async with WsTestClient(_app(Gateway)).connect("/ws/x") as ws:
        await ws.send_event("go")
        frame = await _frame(ws)

    assert "Unregistered" in errors[0].message
    assert errors[0].detail["declared"] == ["token_usage"]
    assert "error" in frame


async def test_emit_takes_data_only_with_an_event_name() -> None:
    async with WsTestClient(_app(Banking)).connect("/ws/banking") as ws:
        await ws.send_event("both")
        frame = await _frame(ws)

    assert frame["error"]["detail"] == {"type": "TypeError"}


# ---------------------------------------------------------------------------
# strict_events and outbound validation
# ---------------------------------------------------------------------------


@emits(TokenUsage, event="token_usage")
@ws_controller("/ws/strict", strict_events=True)
class Strict:
    @on_message("known")
    async def known(self, ws: WebSocket) -> None:
        await ws.emit("token_usage", {"model": "m", "input_tokens": 1, "output_tokens": 1})

    @on_message("unknown")
    async def unknown(self, ws: WebSocket) -> None:
        await ws.emit("surprise", {})


async def test_strict_events_accepts_declared_and_rejects_undeclared_events() -> None:
    async with WsTestClient(_app(Strict)).connect("/ws/strict") as ws:
        await ws.send_event("known")
        known = await _frame(ws)
        await ws.send_event("unknown")
        refused = await _frame(ws)

    assert known["event"] == "token_usage"
    assert refused["error"]["code"] == "websocket_error"
    assert "strict_events" in refused["error"]["message"]
    assert refused["error"]["detail"] == {"event": "surprise", "declared": ["token_usage"]}


async def test_ws_test_client_validates_declared_payloads() -> None:
    caught: list[Exception] = []

    @emits(TokenUsage, event="token_usage")
    @ws_controller("/ws/v")
    class Gateway:
        @on_message("bad")
        async def bad(self, ws: WebSocket) -> None:
            try:
                await ws.emit("token_usage", {"model": "m"})  # input/output tokens missing
            except WebSocketValidationError as exc:
                caught.append(exc)

        @on_message("fine")
        async def fine(self, ws: WebSocket) -> None:
            await ws.emit("token_usage", {"model": "m", "input_tokens": 1, "output_tokens": 2})

    async with WsTestClient(_app(Gateway)).connect("/ws/v") as ws:
        await ws.send_event("bad")
        await ws.send_event("fine")
        fine = await ws.expect_event("token_usage")

    assert fine["output_tokens"] == 2
    assert len(caught) == 1
    assert "token_usage" in caught[0].message
    assert caught[0].detail["event"] == "token_usage"
    assert {issue["loc"][-1] for issue in caught[0].detail["issues"]} == {"input_tokens", "output_tokens"}


async def test_validation_is_off_outside_tests_and_debug() -> None:
    # A real ASGI call (no ``WsTestClient`` marker in the scope) sends the payload unvalidated.
    @emits(TokenUsage, event="token_usage")
    @ws_controller("/ws/v")
    class Gateway:
        @on_message("bad")
        async def bad(self, ws: WebSocket) -> None:
            await ws.emit("token_usage", {"model": "m"})

    app = _app(Gateway)
    sent: list[dict[str, Any]] = []
    inbox = [{"type": "websocket.connect"}, {"type": "websocket.receive", "text": '{"event": "bad"}'}]

    async def receive() -> dict[str, Any]:
        if inbox:
            return inbox.pop(0)
        await asyncio.sleep(0.05)
        return {"type": "websocket.disconnect", "code": 1000}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    await app(
        {"type": "websocket", "path": "/ws/v", "query_string": b"", "headers": [], "subprotocols": []},
        receive,
        send,
    )

    texts = [m["text"] for m in sent if m["type"] == "websocket.send"]
    assert texts == ['{"event":"token_usage","data":{"model":"m"}}']


async def test_validate_outbound_true_validates_in_production_too() -> None:
    caught: list[Exception] = []

    @emits(TokenUsage, event="token_usage")
    @ws_controller("/ws/v", validate_outbound=True)
    class Gateway:
        @on_message("bad")
        async def bad(self, ws: WebSocket) -> None:
            try:
                await ws.emit("token_usage", {"model": "m"})
            except WebSocketValidationError as exc:
                caught.append(exc)

    app = _app(Gateway)
    inbox = [{"type": "websocket.connect"}, {"type": "websocket.receive", "text": '{"event": "bad"}'}]

    async def receive() -> dict[str, Any]:
        if inbox:
            return inbox.pop(0)
        await asyncio.sleep(0.05)
        return {"type": "websocket.disconnect", "code": 1000}

    async def send(message: dict[str, Any]) -> None:
        return None

    await app(
        {"type": "websocket", "path": "/ws/v", "query_string": b"", "headers": [], "subprotocols": []},
        receive,
        send,
    )

    assert len(caught) == 1


async def test_validate_outbound_false_wins_over_the_test_client() -> None:
    @emits(TokenUsage, event="token_usage")
    @ws_controller("/ws/v", validate_outbound=False)
    class Gateway:
        @on_message("bad")
        async def bad(self, ws: WebSocket) -> None:
            await ws.emit("token_usage", {"model": "m"})

    async with WsTestClient(_app(Gateway)).connect("/ws/v") as ws:
        await ws.send_event("bad")

        data = await ws.expect_event("token_usage")

    assert data == {"model": "m"}


async def test_debug_turns_outbound_validation_on() -> None:
    caught: list[Exception] = []

    @emits(TokenUsage, event="token_usage")
    @ws_controller("/ws/v")
    class Gateway:
        @on_message("bad")
        async def bad(self, ws: WebSocket) -> None:
            try:
                await ws.emit("token_usage", {"model": "m"})
            except WebSocketValidationError as exc:
                caught.append(exc)

    app = _app(Gateway, debug=True)
    inbox = [{"type": "websocket.connect"}, {"type": "websocket.receive", "text": '{"event": "bad"}'}]

    async def receive() -> dict[str, Any]:
        if inbox:
            return inbox.pop(0)
        await asyncio.sleep(0.05)
        return {"type": "websocket.disconnect", "code": 1000}

    async def send(message: dict[str, Any]) -> None:
        return None

    await app(
        {"type": "websocket", "path": "/ws/v", "query_string": b"", "headers": [], "subprotocols": []},
        receive,
        send,
    )

    assert len(caught) == 1


async def test_emit_works_from_code_outside_the_gateway() -> None:
    # The registry is attached to the connection, so a helper holding the socket behaves the same.
    async def forward(ws: WebSocket) -> None:
        await ws.emit(ToolStarted(tool="grep"))

    @emits(ToolStarted, event="tool_started")
    @ws_controller("/ws/fwd")
    class Gateway:
        @on_connect
        async def joined(self, ws: WebSocket) -> None:
            await ws.accept()
            await forward(ws)

    async with WsTestClient(_app(Gateway)).connect("/ws/fwd") as ws:
        pushed = await ws.expect_event("tool_started")

    assert pushed == {"tool": "grep"}


async def test_typed_models_serialize_with_the_app_encoder() -> None:
    @emits(Command, event="command")
    @ws_controller("/ws/enc")
    class Gateway:
        @on_message("go")
        async def go(self, ws: WebSocket, body: Json[Command]) -> None:
            await ws.emit(body)

    async with WsTestClient(_app(Gateway)).connect("/ws/enc") as ws:
        await ws.send_event("go", {"kind": "run"})

        pushed = await ws.expect_event("command")

    assert pushed == {"kind": "run"}

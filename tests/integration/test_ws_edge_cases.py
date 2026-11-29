"""Edge cases of the WebSocket frame path: failures that must still answer, closes, odd messages."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

import pytest

import lauren._ws_runtime as runtime
from lauren import (
    InboundFrame,
    JsonEnvelopeProtocol,
    LaurenFactory,
    WebSocket,
    WebSocketDisconnect,
    WebSocketError,
    WsConcurrency,
    WsLimits,
    emits,
    module,
    on_message,
    use_guards,
    ws_controller,
)
from lauren._wsproto import ControlFrame
from lauren.testing import WsReplyError, WsTestClient
from lauren.websockets import WebSocketValidationError


def _app(gateway: type, **kwargs: Any) -> Any:
    @module(controllers=[gateway])
    class AppModule: ...

    return LaurenFactory.create(AppModule, **kwargs)


async def _next(ws: Any) -> dict[str, Any]:
    return await asyncio.wait_for(ws.receive(), timeout=5)


async def _frame(ws: Any) -> dict[str, Any]:
    return await asyncio.wait_for(ws.receive_json(), timeout=5)


class DenyAll:
    async def can_activate(self, ctx: Any) -> bool:
        return False


@dataclass
class Item:
    tokens: int


class Opaque:
    """A class the schema engine cannot describe."""


# ---------------------------------------------------------------------------
# Outbound events with unusual declarations
# ---------------------------------------------------------------------------


async def test_a_non_class_model_is_emitted_by_name_and_validated() -> None:
    caught: list[Exception] = []

    @emits(list[Item], event="batch")
    @ws_controller("/batch")
    class Gateway:
        @on_message("good")
        async def good(self, ws: WebSocket) -> None:
            await ws.emit("batch", [{"tokens": 1}, {"tokens": 2}])

        @on_message("bad")
        async def bad(self, ws: WebSocket) -> None:
            try:
                await ws.emit("batch", [{"tokens": "many"}])
            except WebSocketValidationError as exc:
                caught.append(exc)

    async with WsTestClient(_app(Gateway)).connect("/batch") as ws:
        await ws.send_event("good")
        pushed = await ws.expect_event("batch")
        await ws.send_event("bad")
        assert await ws.request("good") is None

    assert pushed == [{"tokens": 1}, {"tokens": 2}]
    assert len(caught) == 1


async def test_an_undescribable_model_is_declared_but_not_validated() -> None:
    @emits(Opaque, event="opaque")
    @ws_controller("/opaque", validate_outbound=True)
    class Gateway:
        @on_message("go")
        async def go(self, ws: WebSocket) -> None:
            await ws.emit("opaque", {"anything": 1})

    app = _app(Gateway)

    async with WsTestClient(app).connect("/opaque") as ws:
        await ws.send_event("go")

        assert await ws.expect_event("opaque") == {"anything": 1}


async def test_a_protocol_may_frame_pushes_as_bytes() -> None:
    class BinaryPush(JsonEnvelopeProtocol):
        def encode_event(self, event: str, data: Any, *, encode: Any) -> bytes:  # type: ignore[override]
            return event.encode() + b":" + encode(data).encode()

    @ws_controller("/bin", protocol=BinaryPush())
    class Gateway:
        @on_message("go")
        async def go(self, ws: WebSocket) -> None:
            await ws.emit("tick", {"n": 1})

    async with WsTestClient(_app(Gateway)).connect("/bin") as ws:
        await ws.send_event("go")

        assert await asyncio.wait_for(ws.receive_bytes(), 5) == b'tick:{"n":1}'


def test_the_context_types_are_importable_from_lauren_websockets() -> None:
    import lauren.websockets as websockets

    assert websockets.WsMessageContext is runtime.WsMessageContext
    assert websockets.WsConnectionContext is runtime.WsConnectionContext
    assert websockets.WsUpgradeRequest is runtime.WsUpgradeRequest
    with pytest.raises(AttributeError):
        websockets.NoSuchName  # noqa: B018


# ---------------------------------------------------------------------------
# Failures that must still answer
# ---------------------------------------------------------------------------


async def test_a_handler_raising_disconnect_ends_the_connection_quietly() -> None:
    @ws_controller("/quit")
    class Gateway:
        @on_message("quit")
        async def quit(self, ws: WebSocket) -> None:
            raise WebSocketDisconnect("bye", close_code=4001)

    async with WsTestClient(_app(Gateway)).connect("/quit") as ws:
        await ws.send_event("quit", ref="q")

        closed = await _next(ws)

    assert (closed["type"], closed["code"]) == ("websocket.close", 1000)


async def test_an_error_after_the_handler_closed_the_socket_sends_nothing() -> None:
    @ws_controller("/closed")
    class Gateway:
        @on_message("close.then.fail")
        async def go(self, ws: WebSocket) -> None:
            await ws.close(4003, "done")
            raise WebSocketError("too late")

    async with WsTestClient(_app(Gateway)).connect("/closed") as ws:
        await ws.send_event("close.then.fail", ref="1")

        closed = await _next(ws)

    assert (closed["code"], closed["reason"]) == (4003, "done")


async def test_an_error_the_encoder_cannot_serialise_still_answers_the_ref() -> None:
    circular: dict[str, Any] = {}
    circular["self"] = circular

    @ws_controller("/odd")
    class Gateway:
        @on_message("odd")
        async def odd(self) -> None:
            raise WebSocketError("cannot show details", detail=circular)

    async with WsTestClient(_app(Gateway)).connect("/odd") as ws:
        with pytest.raises(WsReplyError) as caught:
            await ws.request("odd")

    assert caught.value.error == {"code": "websocket_error", "message": "cannot show details", "detail": {}}


async def test_a_legacy_dispatcher_that_runs_a_guarded_handler_reports_the_denial(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    @ws_controller("/legacy")
    class Gateway:
        @on_message("wipe")
        @use_guards(DenyAll)
        async def wipe(self) -> None: ...

    async def legacy_dispatch(gateway: Any, run_hook: Any, text: str, ws: Any) -> None:
        compiled = gateway.messages["wipe"]
        await run_hook(compiled.handler_fn, compiled.extractions, message=(compiled, "wipe", None))

    monkeypatch.setattr(runtime, "_dispatch_text", legacy_dispatch)
    async with WsTestClient(_app(Gateway)).connect("/legacy") as ws:
        await ws.send_event("wipe")

        frame = await _frame(ws)

    assert frame["error"]["code"] == "forbidden"


# ---------------------------------------------------------------------------
# Odd messages under limits and concurrency
# ---------------------------------------------------------------------------


async def _send_raw(ws: Any, message: dict[str, Any]) -> None:
    await ws._to_server.put({"type": "websocket.receive", "text": None, "bytes": None, **message})


async def test_a_message_with_neither_text_nor_bytes_is_ignored_under_limits() -> None:
    @ws_controller("/odd", limits=WsLimits(max_message_bytes=100))
    class Gateway:
        @on_message("echo")
        async def echo(self) -> str:
            return "ok"

    async with WsTestClient(_app(Gateway)).connect("/odd") as ws:
        await _send_raw(ws, {})

        assert await ws.request("echo") == "ok"


async def test_a_rate_limited_malformed_frame_gets_an_uncorrelated_error() -> None:
    @ws_controller("/rate", limits=WsLimits(messages_per_second=0.001, burst=1))
    class Gateway:
        @on_message("echo")
        async def echo(self) -> str:
            return "ok"

    async with WsTestClient(_app(Gateway)).connect("/rate") as ws:
        await ws.send_event("echo", ref="1")
        await _frame(ws)
        await ws.send_text("{not json")

        frame = await _frame(ws)

    assert set(frame) == {"error"}
    assert frame["error"]["code"] == "rate_limited"


async def test_concurrent_gateways_ignore_empty_messages_and_answer_heartbeats() -> None:
    @ws_controller("/conc", concurrency=WsConcurrency(max_in_flight=2))
    class Gateway:
        @on_message("echo")
        async def echo(self) -> str:
            return "ok"

    async with WsTestClient(_app(Gateway)).connect("/conc") as ws:
        await _send_raw(ws, {})
        await ws.send_event("$heartbeat")
        ack = await _frame(ws)
        await ws.send_event("$heartbeat_ack")

        assert await ws.request("echo") == "ok"

    assert ack == {"event": "$heartbeat_ack"}


async def test_concurrent_gateways_drop_frames_the_protocol_drops() -> None:
    class Dropping(JsonEnvelopeProtocol):
        def decode(self, message: Any) -> Any:
            return None if message == "ignore me" else super().decode(message)

    @ws_controller("/conc", protocol=Dropping(), concurrency=WsConcurrency(max_in_flight=2))
    class Gateway:
        @on_message("echo")
        async def echo(self) -> str:
            return "ok"

    async with WsTestClient(_app(Gateway)).connect("/conc") as ws:
        await ws.send_text("ignore me")

        assert await ws.request("echo") == "ok"


async def test_a_concurrent_handler_that_disconnects_ends_its_frame_quietly() -> None:
    @ws_controller("/conc", concurrency=WsConcurrency(max_in_flight=2))
    class Gateway:
        @on_message("quit")
        async def quit(self) -> None:
            raise WebSocketDisconnect("bye")

        @on_message("echo")
        async def echo(self) -> str:
            return "ok"

    async with WsTestClient(_app(Gateway)).connect("/conc") as ws:
        await ws.send_event("quit", ref="q")

        assert await ws.request("echo") == "ok"


async def test_a_control_frame_without_a_reply_is_acknowledged_by_no_one() -> None:
    class Pinging(JsonEnvelopeProtocol):
        def decode(self, message: Any) -> Any:
            return ControlFrame("heartbeat") if message == "ping" else super().decode(message)

    @ws_controller("/ping", protocol=Pinging())
    class Gateway:
        @on_message("echo")
        async def echo(self) -> str:
            return "ok"

    async with WsTestClient(_app(Gateway)).connect("/ping") as ws:
        await ws.send_text("ping")

        assert await ws.request("echo") == "ok"


# ---------------------------------------------------------------------------
# Runtime helpers on their own
# ---------------------------------------------------------------------------


class _Blocked:
    """A stand-in socket whose ``receive`` never returns; records that it was cancelled."""

    def __init__(self) -> None:
        self.cancelled = False

    async def receive(self) -> Any:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise


async def test_the_reader_cancels_its_receive_when_the_connection_task_is_cancelled() -> None:
    socket = _Blocked()
    reader = runtime._Reader(socket, asyncio.Event(), None)  # type: ignore[arg-type]
    waiting = asyncio.ensure_future(reader.next())
    await asyncio.sleep(0)

    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    await asyncio.sleep(0)
    reader.close()

    assert socket.cancelled


async def test_the_reader_reports_a_stop_before_any_frame() -> None:
    socket = _Blocked()
    stop = asyncio.Event()
    reader = runtime._Reader(socket, stop, None)  # type: ignore[arg-type]
    stop.set()

    assert await reader.next() is None
    reader.close()
    assert socket.cancelled


async def test_the_heartbeat_loop_ends_quietly_when_a_send_fails() -> None:
    class Gone:
        connected = True
        _heartbeat_ack = asyncio.Event()
        _busy = False

        async def send_frame(self, frame: Any) -> None:
            raise WebSocketError("transport gone")

    await asyncio.wait_for(
        runtime._heartbeat_loop(Gone(), JsonEnvelopeProtocol(), 0.001, None, None),  # type: ignore[arg-type]
        timeout=5,
    )


def test_validate_payload_supports_adapters_without_the_app_engine() -> None:
    class Adapter:
        def validate_python(self, value: Any) -> Any:
            if value == "bad":
                raise ValueError("nope")
            return ("validated", value)

    class WithErrors(Exception):
        def errors(self) -> list[str]:
            return ["boom"]

    class Raising:
        def validate_python(self, value: Any) -> Any:
            raise WithErrors("boom")

    def message(adapter: Any) -> Any:
        return SimpleNamespace(payload_adapter=adapter)

    frame = InboundFrame("e", "x", None, True, {"event": "e"})

    assert runtime._validate_payload(message(Adapter()), frame) == ("validated", "x")  # type: ignore[arg-type]
    with pytest.raises(WebSocketValidationError) as plain:
        runtime._validate_payload(message(Adapter()), InboundFrame("e", "bad"))  # type: ignore[arg-type]
    with pytest.raises(WebSocketValidationError) as rich:
        runtime._validate_payload(message(Raising()), frame)  # type: ignore[arg-type]

    assert plain.value.detail["errors"] == ["nope"]
    assert rich.value.detail["errors"] == ["boom"]


# ---------------------------------------------------------------------------
# The test client
# ---------------------------------------------------------------------------


async def test_expect_event_skips_non_json_and_binary_frames() -> None:
    @ws_controller("/mixed")
    class Gateway:
        @on_message("go")
        async def go(self, ws: WebSocket) -> None:
            await ws.send_text("plain text")
            await ws.send_bytes(b"\x00")
            await ws.send_json([1, 2])
            await ws.emit("wanted", 1)

    async with WsTestClient(_app(Gateway)).connect("/mixed") as ws:
        await ws.send_event("go")

        assert await ws.expect_event("wanted") == 1
        assert await ws.receive_text() == "plain text"
        assert await ws.receive_bytes() == b"\x00"
        assert await ws.receive_json() == [1, 2]


async def test_receive_works_while_another_waiter_is_reading() -> None:
    @ws_controller("/waiters")
    class Gateway:
        @on_message("go")
        async def go(self, ws: WebSocket) -> None:
            await ws.emit("one", 1)
            await ws.emit("two", 2)

    async with WsTestClient(_app(Gateway)).connect("/waiters") as ws:
        waiting = asyncio.ensure_future(ws.expect_event("two"))
        await asyncio.sleep(0)
        await ws.send_event("go")
        first = await ws.receive_json()

        assert first["event"] == "one"
        assert await waiting == 2


# ---------------------------------------------------------------------------
# Value-object conveniences
# ---------------------------------------------------------------------------


async def test_protocol_reprs_and_noop_handshakes() -> None:
    from lauren import RawTextProtocol

    assert repr(JsonEnvelopeProtocol(ref_field="id")) == "JsonEnvelopeProtocol(ref_field='id')"
    assert repr(RawTextProtocol()) == "RawTextProtocol()"
    assert await RawTextProtocol().on_open(None) is None
    assert RawTextProtocol().heartbeat() is None

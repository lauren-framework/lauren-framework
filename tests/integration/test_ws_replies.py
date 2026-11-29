"""Request/reply over WebSockets: ``ref`` correlation, reply modes, error replies, ``WsReply``."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any

import pytest

from lauren import (
    HTTPError,
    Json,
    LaurenFactory,
    NotFoundError,
    WebSocket,
    WebSocketError,
    WsConcurrency,
    WsReply,
    module,
    on_error,
    on_message,
    use_guards,
    ws_controller,
)
from lauren.testing import WsReplyError, WsTestClient


@dataclass
class HistoryQuery:
    limit: int


@dataclass
class Item:
    id: int


class DenyAll:
    async def can_activate(self, ctx: Any) -> bool:
        return False


@ws_controller("/chat/{room_id}")
class ChatGateway:
    @on_message("history.get")
    async def history(self, body: Json[HistoryQuery], room_id: str) -> list[Item]:
        return [Item(id=i) for i in range(body.limit)]

    @on_message("typing", reply="never")
    async def typing(self, ws: WebSocket) -> dict:
        return {"ignored": True}

    @on_message("ping", reply="always")
    async def ping(self) -> dict:
        return {"pong": True}

    @on_message("ack")
    async def ack(self) -> None:
        return None

    @on_message("rename")
    async def rename(self) -> WsReply:
        return WsReply({"name": "new"}, event="renamed")

    @on_message("missing")
    async def missing(self) -> None:
        raise NotFoundError("no such thing")

    @on_message("ws.error")
    async def ws_error(self) -> None:
        raise WebSocketError("nope", detail={"why": "test"})

    @on_message("boom")
    async def boom(self) -> None:
        raise RuntimeError("secret internals")

    @on_message("typing_error", reply="never")
    async def typing_error(self) -> None:
        raise NotFoundError("hidden")

    @on_message("always_boom", reply="always")
    async def always_boom(self) -> None:
        raise RuntimeError("x")

    @on_message("denied")
    @use_guards(DenyAll)
    async def denied(self) -> dict:
        return {"ran": True}


def _app(gateway: type = ChatGateway, **kwargs: Any) -> Any:
    @module(controllers=[gateway])
    class AppModule: ...

    return LaurenFactory.create(AppModule, **kwargs)


async def _frame(ws: Any) -> dict[str, Any]:
    return await asyncio.wait_for(ws.receive_json(), timeout=2)


async def _silence(ws: Any, *, then: str = "ping") -> None:
    """Assert nothing was sent so far by round-tripping a ``ping`` (the next frame is its reply)."""
    await ws.send_event(then)
    assert (await _frame(ws))["event"] == then


# ---------------------------------------------------------------------------
# The reply matrix of the PRD, one row per test
# ---------------------------------------------------------------------------


async def test_a_value_is_the_correlated_reply() -> None:
    async with WsTestClient(_app()).connect("/chat/r1") as ws:
        await ws.send_event("history.get", {"limit": 2}, ref="42")

        reply = await _frame(ws)

    assert reply == {"event": "history.get", "ref": "42", "ok": True, "data": [{"id": 0}, {"id": 1}]}


async def test_none_is_an_acknowledgement() -> None:
    async with WsTestClient(_app()).connect("/chat/r1") as ws:
        await ws.send_event("ack", ref=7)

        reply = await _frame(ws)

    assert reply == {"event": "ack", "ref": 7, "ok": True, "data": None}


async def test_ws_reply_chooses_the_event_name() -> None:
    async with WsTestClient(_app()).connect("/chat/r1") as ws:
        await ws.send_event("rename", ref="1")

        reply = await _frame(ws)

    assert reply == {"event": "renamed", "ref": "1", "ok": True, "data": {"name": "new"}}


async def test_a_lauren_error_is_an_error_reply_and_the_connection_stays_open() -> None:
    async with WsTestClient(_app()).connect("/chat/r1") as ws:
        await ws.send_event("missing", ref="m")
        failed = await _frame(ws)
        await ws.send_event("ws.error", ref="w")
        also_failed = await _frame(ws)
        await _silence(ws)

    assert failed["event"] == "missing"
    assert failed["ref"] == "m"
    assert failed["ok"] is False
    assert failed["error"]["code"] == "not_found"
    assert failed["error"]["message"] == "no such thing"
    assert also_failed["error"] == {"code": "websocket_error", "message": "nope", "detail": {"why": "test"}}


async def test_any_other_exception_is_an_internal_error_reply_without_leaking_it() -> None:
    async with WsTestClient(_app()).connect("/chat/r1") as ws:
        await ws.send_event("boom", ref="b")

        reply = await _frame(ws)
        await _silence(ws)

    assert reply == {
        "event": "boom",
        "ref": "b",
        "ok": False,
        "error": {"code": "internal_error", "message": "internal error", "detail": {"type": "RuntimeError"}},
    }
    assert "secret" not in str(reply)


async def test_a_validation_failure_replies_with_the_ref() -> None:
    async with WsTestClient(_app()).connect("/chat/r1") as ws:
        await ws.send_event("history.get", {"limit": "many"}, ref="v")

        reply = await _frame(ws)

    assert reply["ref"] == "v"
    assert reply["ok"] is False
    assert reply["error"]["code"] == "websocket_validation_error"
    assert reply["error"]["detail"]["event"] == "history.get"


async def test_an_unknown_event_with_a_ref_still_gets_one_reply() -> None:
    async with WsTestClient(_app()).connect("/chat/r1") as ws:
        await ws.send_event("nope", ref="u")

        reply = await _frame(ws)

    assert (reply["event"], reply["ref"], reply["ok"]) == ("nope", "u", False)


async def test_a_denied_guard_is_a_forbidden_reply_and_the_handler_does_not_run() -> None:
    async with WsTestClient(_app()).connect("/chat/r1") as ws:
        await ws.send_event("denied", ref="d")

        reply = await _frame(ws)
        await _silence(ws)

    assert (reply["event"], reply["ref"], reply["ok"]) == ("denied", "d", False)
    assert reply["error"]["code"] == "forbidden"


async def test_frames_without_a_ref_get_no_reply_under_auto() -> None:
    async with WsTestClient(_app()).connect("/chat/r1") as ws:
        await ws.send_event("history.get", {"limit": 1})
        await ws.send_event("ack")
        await ws.send_event("rename")

        await _silence(ws)


async def test_errors_without_a_ref_are_uncorrelated_error_frames_as_before() -> None:
    async with WsTestClient(_app()).connect("/chat/r1") as ws:
        await ws.send_event("missing")
        not_found = await _frame(ws)
        await ws.send_event("boom")
        internal = await _frame(ws)
        await ws.send_text("{not json")
        malformed = await _frame(ws)

    # An HTTPError raised by a handler stays an "internal error" frame for ref-less frames.
    assert set(not_found) == {"error"}
    assert not_found["error"]["code"] == "websocket_error"
    assert internal["error"]["detail"] == {"type": "RuntimeError"}
    assert set(malformed) == {"error"}
    assert malformed["error"]["code"] == "websocket_validation_error"


async def test_reply_always_answers_frames_without_a_ref() -> None:
    async with WsTestClient(_app()).connect("/chat/r1") as ws:
        await ws.send_event("ping")
        bare = await _frame(ws)
        await ws.send_event("ping", ref="p")
        correlated = await _frame(ws)

    assert bare == {"event": "ping", "ok": True, "data": {"pong": True}}
    assert correlated == {"event": "ping", "ref": "p", "ok": True, "data": {"pong": True}}


async def test_reply_always_without_a_ref_reports_failures_as_error_frames() -> None:
    async with WsTestClient(_app()).connect("/chat/r1") as ws:
        await ws.send_event("always_boom")

        frame = await _frame(ws)

    assert set(frame) == {"error"}


async def test_reply_never_sends_nothing_even_with_a_ref() -> None:
    async with WsTestClient(_app()).connect("/chat/r1") as ws:
        await ws.send_event("typing", ref="t")

        await _silence(ws)


async def test_reply_never_still_reports_errors_uncorrelated() -> None:
    async with WsTestClient(_app()).connect("/chat/r1") as ws:
        await ws.send_event("typing_error", ref="t")

        frame = await _frame(ws)

    assert set(frame) == {"error"}


async def test_binary_handlers_reply_only_when_asked_to() -> None:
    @ws_controller("/bin")
    class Binary:
        @on_message("__binary__", reply="always")
        async def blob(self, data: bytes) -> dict:
            return {"size": len(data)}

    async with WsTestClient(_app(Binary)).connect("/bin") as ws:
        await ws.send_bytes(b"12345")

        reply = await _frame(ws)

    assert reply == {"event": "__binary__", "ok": True, "data": {"size": 5}}


# ---------------------------------------------------------------------------
# @on_error and the test helpers
# ---------------------------------------------------------------------------


async def test_on_error_runs_and_the_correlated_reply_is_still_sent() -> None:
    seen: list[str] = []

    @ws_controller("/err")
    class Gateway:
        @on_message("boom")
        async def boom(self) -> None:
            raise RuntimeError("x")

        @on_error
        async def handler(self, exc: Exception) -> None:
            seen.append(type(exc).__name__)

    async with WsTestClient(_app(Gateway)).connect("/err") as ws:
        await ws.send_event("boom", ref="1")
        reply = await _frame(ws)

    assert seen == ["RuntimeError"]
    assert reply["ok"] is False
    assert reply["error"]["code"] == "internal_error"


async def test_a_broken_on_error_hook_does_not_lose_the_reply() -> None:
    @ws_controller("/err")
    class Gateway:
        @on_message("boom")
        async def boom(self) -> None:
            raise RuntimeError("x")

        @on_error
        async def handler(self, exc: Exception) -> None:
            raise ValueError("handler is broken too")

    async with WsTestClient(_app(Gateway)).connect("/err") as ws:
        await ws.send_event("boom", ref="1")
        reply = await _frame(ws)

    assert reply["error"]["code"] == "internal_error"


async def test_request_returns_the_reply_data() -> None:
    async with WsTestClient(_app()).connect("/chat/r1") as ws:
        items = await ws.request("history.get", {"limit": 3})
        nothing = await ws.request("ack")

    assert items == [{"id": 0}, {"id": 1}, {"id": 2}]
    assert nothing is None


async def test_request_raises_on_an_error_reply() -> None:
    async with WsTestClient(_app()).connect("/chat/r1") as ws:
        with pytest.raises(WsReplyError) as excinfo:
            await ws.request("missing")

    assert excinfo.value.code == "not_found"
    assert excinfo.value.event == "missing"
    assert excinfo.value.error["message"] == "no such thing"
    assert excinfo.value.frame["ok"] is False


async def test_request_times_out_when_nothing_answers() -> None:
    async with WsTestClient(_app()).connect("/chat/r1") as ws:
        with pytest.raises(TimeoutError, match="typing"):
            await ws.request("typing", timeout=0.05)


async def test_request_keeps_unrelated_frames_buffered_in_order() -> None:
    async with WsTestClient(_app()).connect("/chat/r1") as ws:
        await ws.send_event("ping")  # reply="always": a bare reply frame arrives first
        items = await ws.request("history.get", {"limit": 1})
        bare = await ws.receive_json()

    assert items == [{"id": 0}]
    assert bare == {"event": "ping", "ok": True, "data": {"pong": True}}


async def test_requests_use_distinct_refs() -> None:
    async with WsTestClient(_app()).connect("/chat/r1") as ws:
        first, second = await asyncio.gather(ws.request("ack"), ws.request("ack"))

    assert first is None and second is None


async def test_concurrent_waiters_each_get_their_own_frame() -> None:
    # A request waiting in the background must not steal (or hide) frames another waiter looks for.
    release = asyncio.Event()

    @ws_controller("/waiters", concurrency=WsConcurrency(max_in_flight=4))
    class Gateway:
        @on_message("late")
        async def late(self) -> str:
            await release.wait()
            return "late"

        @on_message("burst")
        async def burst(self, ws: WebSocket) -> int:
            for index in range(3):
                await ws.emit("tick", index)
            return 3

    async with WsTestClient(_app(Gateway)).connect("/waiters") as ws:
        pending = asyncio.ensure_future(ws.request("late"))
        first_tick = asyncio.ensure_future(ws.expect_event("tick"))
        assert await ws.request("burst") == 3
        assert await first_tick == 0
        release.set()
        assert await pending == "late"
        assert [await ws.expect_event("tick"), await ws.expect_event("tick")] == [1, 2]


async def test_a_waiter_fails_fast_when_the_connection_closes_before_its_frame() -> None:
    @ws_controller("/bye", on_message_denied="close")
    class Gateway:
        @on_message("secret")
        @use_guards(DenyAll)
        async def secret(self) -> None: ...

    async with WsTestClient(_app(Gateway)).connect("/bye") as ws:
        with pytest.raises(RuntimeError, match="closed before"):
            await ws.request("secret")
        assert ws.close_code == 1008


# ---------------------------------------------------------------------------
# HTTPError subclasses and the connection staying usable
# ---------------------------------------------------------------------------


async def test_domain_errors_keep_their_code() -> None:
    class RoomClosed(HTTPError):
        status_code = 409
        code = "room_closed"

    @ws_controller("/dom")
    class Gateway:
        @on_message("join")
        async def join(self) -> None:
            raise RoomClosed("the room is closed", detail={"room": "r1"})

    async with WsTestClient(_app(Gateway)).connect("/dom") as ws:
        with pytest.raises(WsReplyError) as excinfo:
            await ws.request("join")

    assert excinfo.value.error == {
        "code": "room_closed",
        "message": "the room is closed",
        "detail": {"room": "r1"},
    }

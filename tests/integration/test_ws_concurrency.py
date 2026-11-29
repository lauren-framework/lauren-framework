"""Concurrent frame handling: bounded in-flight work, ``$cancel``, FIFO lanes, drain on disconnect."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any

import pytest

from lauren import (
    Json,
    LaurenFactory,
    WebSocket,
    WsConcurrency,
    module,
    on_disconnect,
    on_message,
    ws_controller,
)
from lauren.testing import WsReplyError, WsTestClient


def _app(gateway: type, **kwargs: Any) -> Any:
    @module(controllers=[gateway])
    class AppModule: ...

    return LaurenFactory.create(AppModule, **kwargs)


async def _settle(turns: int = 25) -> None:
    """Let every ready task run; no wall-clock involved."""
    for _ in range(turns):
        await asyncio.sleep(0)


async def _frame(ws: Any) -> dict[str, Any]:
    return await asyncio.wait_for(ws.receive_json(), timeout=5)


@dataclass
class Named:
    name: str


class Probe:
    """What the gateway's handlers did, in order; gates are opened by the test."""

    def __init__(self) -> None:
        self.log: list[str] = []
        self.gates: dict[str, asyncio.Event] = {}
        self.running = 0
        self.peak = 0

    def gate(self, name: str) -> asyncio.Event:
        return self.gates.setdefault(name, asyncio.Event())


def _make(probe: Probe, concurrency: WsConcurrency | None, **options: Any) -> type:
    @ws_controller("/c", concurrency=concurrency, **options)
    class Gateway:
        @on_message("block")
        async def block(self, body: Json[Named]) -> dict:
            name = body.name
            probe.log.append(f"start:{name}")
            probe.running += 1
            probe.peak = max(probe.peak, probe.running)
            try:
                await probe.gate(name).wait()
            except asyncio.CancelledError:
                probe.log.append(f"cancelled:{name}")
                raise
            finally:
                probe.running -= 1
            probe.log.append(f"end:{name}")
            return {"name": name}

        @on_message("quick")
        async def quick(self) -> str:
            probe.log.append("quick")
            return "done"

        @on_message("silent", reply="never")
        async def silent(self, body: Json[Named]) -> None:
            probe.log.append(f"start:{body.name}")
            await probe.gate(body.name).wait()

        @on_message("fail")
        async def fail(self) -> None:
            raise RuntimeError("nope")

        @on_message("__binary__")
        async def blob(self, data: bytes) -> int:
            return len(data)

        @on_disconnect
        async def gone(self) -> None:
            probe.log.append("disconnect")

    return Gateway


async def _replies(ws: Any, count: int) -> dict[Any, dict[str, Any]]:
    out: dict[Any, dict[str, Any]] = {}
    for _ in range(count):
        frame = await _frame(ws)
        out[frame["ref"]] = frame
    return out


# ---------------------------------------------------------------------------
# Sequential by default
# ---------------------------------------------------------------------------


async def test_without_concurrency_a_slow_frame_blocks_the_next_one() -> None:
    probe = Probe()
    async with WsTestClient(_app(_make(probe, None))).connect("/c") as ws:
        await ws.send_event("block", {"name": "a"}, ref="a")
        await ws.send_event("quick", ref="q")
        await _settle()

        assert probe.log == ["start:a"]  # ``quick`` is not even read yet
        probe.gate("a").set()
        replies = await _replies(ws, 2)

    assert probe.log == ["start:a", "end:a", "quick", "disconnect"]
    assert set(replies) == {"a", "q"}


async def test_max_in_flight_one_keeps_the_sequential_loop() -> None:
    probe = Probe()
    gateway = _make(probe, WsConcurrency(max_in_flight=1))
    async with WsTestClient(_app(gateway)).connect("/c") as ws:
        await ws.send_event("block", {"name": "a"}, ref="a")
        await ws.send_event("quick", ref="q")
        await _settle()

        assert probe.log == ["start:a"]
        probe.gate("a").set()
        await _replies(ws, 2)


# ---------------------------------------------------------------------------
# Concurrent frames
# ---------------------------------------------------------------------------


async def test_frames_run_concurrently_and_replies_follow_completion_not_arrival() -> None:
    probe = Probe()
    async with WsTestClient(_app(_make(probe, WsConcurrency(max_in_flight=4)))).connect("/c") as ws:
        await ws.send_event("block", {"name": "slow"}, ref="slow")
        await ws.send_event("quick", ref="q")

        first = await _frame(ws)  # the quick frame overtakes the blocked one
        probe.gate("slow").set()
        second = await _frame(ws)

    assert (first["ref"], first["data"]) == ("q", "done")
    assert (second["ref"], second["data"]) == ("slow", {"name": "slow"})


async def test_no_more_than_max_in_flight_frames_run_at_once() -> None:
    probe = Probe()
    async with WsTestClient(_app(_make(probe, WsConcurrency(max_in_flight=2)))).connect("/c") as ws:
        for name in "abc":
            await ws.send_event("block", {"name": name}, ref=name)
        await _settle()

        assert (probe.running, sorted(probe.log)) == (2, ["start:a", "start:b"])
        probe.gate("a").set()
        await _settle()
        assert sorted(probe.log) == ["end:a", "start:a", "start:b", "start:c"]
        probe.gate("b").set()
        probe.gate("c").set()
        await _replies(ws, 3)

    assert probe.peak == 2


async def test_the_reader_stops_reading_when_the_limit_is_reached() -> None:
    probe = Probe()
    names = "abcdefgh"
    async with WsTestClient(_app(_make(probe, WsConcurrency(max_in_flight=2)))).connect("/c") as ws:
        for name in names:
            await ws.send_event("block", {"name": name}, ref=name)
        await _settle(100)

        # a, b run; c waits for a slot; d, e fill the lookahead queue; f is held by the blocked
        # reader. g and h are still in the transport: nothing is buffered without bound.
        assert probe.running == 2
        assert ws._to_server.qsize() == 2

        for name in names:
            probe.gate(name).set()
        replies = await _replies(ws, len(names))

    assert set(replies) == set(names)


async def test_concurrent_errors_are_reported_per_frame() -> None:
    probe = Probe()
    async with WsTestClient(_app(_make(probe, WsConcurrency(max_in_flight=3)))).connect("/c") as ws:
        await ws.send_event("block", {"name": "a"}, ref="a")
        await ws.send_event("fail", ref="f")

        failed = await _frame(ws)
        probe.gate("a").set()
        ok = await _frame(ws)

    assert (failed["ref"], failed["ok"], failed["error"]["code"]) == ("f", False, "internal_error")
    assert (ok["ref"], ok["ok"]) == ("a", True)


async def test_decode_errors_and_binary_frames_work_under_concurrency() -> None:
    probe = Probe()
    async with WsTestClient(_app(_make(probe, WsConcurrency(max_in_flight=2)))).connect("/c") as ws:
        await ws.send_text("{not json")
        malformed = await _frame(ws)
        await ws.send_bytes(b"12345")
        await ws.send_text("{}")  # a frame without an event: also an uncorrelated error
        missing = await _frame(ws)

    assert malformed["error"]["code"] == "websocket_validation_error"
    assert missing["error"]["code"] == "websocket_validation_error"


async def test_binary_frames_are_handled_concurrently_too() -> None:
    probe = Probe()
    async with WsTestClient(_app(_make(probe, WsConcurrency(max_in_flight=2)))).connect("/c") as ws:
        await ws.send_bytes(b"12345")
        await ws.send_event("quick", ref="q")

        reply = await _frame(ws)

    assert reply["ref"] == "q"  # ``__binary__`` replies only when asked to


async def test_sends_are_serialised_only_when_frames_run_concurrently() -> None:
    seen: dict[str, Any] = {}

    def gateway(path: str, concurrency: WsConcurrency | None) -> type:
        @ws_controller(path, concurrency=concurrency)
        class Gateway:
            @on_message("peek")
            async def peek(self, ws: WebSocket) -> None:
                seen[path] = ws._send_lock

        return Gateway

    @module(controllers=[gateway("/seq", None), gateway("/par", WsConcurrency(max_in_flight=2))])
    class AppModule: ...

    app = LaurenFactory.create(AppModule)
    for path in ("/seq", "/par"):
        async with WsTestClient(app).connect(path) as ws:
            await ws.request("peek")

    assert seen["/seq"] is None
    assert isinstance(seen["/par"], asyncio.Lock)


# ---------------------------------------------------------------------------
# $cancel
# ---------------------------------------------------------------------------


async def test_cancel_reaches_the_in_flight_handler_and_answers_cancelled() -> None:
    probe = Probe()
    async with WsTestClient(_app(_make(probe, WsConcurrency(max_in_flight=2)))).connect("/c") as ws:
        await ws.send_event("block", {"name": "gen"}, ref="17")
        await _settle()
        await ws.cancel("17")

        reply = await _frame(ws)

    assert probe.log[:2] == ["start:gen", "cancelled:gen"]
    assert reply == {
        "event": "block",
        "ref": "17",
        "ok": False,
        "error": {"code": "cancelled", "message": "the frame was cancelled", "detail": {"event": "block"}},
    }


async def test_request_raises_for_a_cancelled_frame() -> None:
    probe = Probe()
    async with WsTestClient(_app(_make(probe, WsConcurrency(max_in_flight=2)))).connect("/c") as ws:
        pending = asyncio.ensure_future(ws.request("block", {"name": "x"}, ref="9"))
        await _settle()
        await ws.cancel("9")

        with pytest.raises(WsReplyError) as caught:
            await pending

    assert caught.value.code == "cancelled"


async def test_a_cancel_frees_its_slot_for_the_next_frame() -> None:
    probe = Probe()
    async with WsTestClient(_app(_make(probe, WsConcurrency(max_in_flight=2)))).connect("/c") as ws:
        await ws.send_event("block", {"name": "a"}, ref="a")
        await ws.send_event("block", {"name": "b"}, ref="b")
        await ws.send_event("block", {"name": "c"}, ref="c")
        await _settle()
        assert probe.running == 2
        await ws.cancel("a")
        await _settle()

        assert "start:c" in probe.log
        probe.gate("b").set()
        probe.gate("c").set()
        replies = await _replies(ws, 3)

    assert replies["a"]["error"]["code"] == "cancelled"
    assert replies["b"]["ok"] and replies["c"]["ok"]


async def test_cancelling_an_unknown_ref_is_ignored() -> None:
    probe = Probe()
    async with WsTestClient(_app(_make(probe, WsConcurrency(max_in_flight=2)))).connect("/c") as ws:
        await ws.cancel("nobody")
        await ws.cancel(12345)

        assert await ws.request("quick") == "done"


async def test_a_queued_frame_can_be_cancelled_before_it_starts() -> None:
    probe = Probe()
    async with WsTestClient(_app(_make(probe, WsConcurrency(max_in_flight=2)))).connect("/c") as ws:
        for name in ("a", "b", "c"):
            await ws.send_event("block", {"name": name}, ref=name)
        await _settle()
        await ws.cancel("c")  # waiting for a slot, never started
        await _settle()
        probe.gate("a").set()
        probe.gate("b").set()

        replies = await _replies(ws, 3)

    assert replies["c"]["error"]["code"] == "cancelled"
    assert "start:c" not in probe.log
    assert replies["a"]["ok"] and replies["b"]["ok"]


async def test_a_cancelled_reply_never_frame_sends_nothing() -> None:
    probe = Probe()
    async with WsTestClient(_app(_make(probe, WsConcurrency(max_in_flight=2)))).connect("/c") as ws:
        await ws.send_event("silent", {"name": "s"}, ref="s")
        await _settle()
        await ws.cancel("s")
        await _settle()

        assert await ws.request("quick") == "done"  # the next frame the client sees is its own reply


async def test_cancel_without_concurrency_is_ignored() -> None:
    probe = Probe()
    async with WsTestClient(_app(_make(probe, None))).connect("/c") as ws:
        await ws.cancel("1")

        assert await ws.request("quick") == "done"


# ---------------------------------------------------------------------------
# Ordered lanes
# ---------------------------------------------------------------------------


async def test_ordered_events_run_one_at_a_time_in_arrival_order() -> None:
    probe = Probe()
    concurrency = WsConcurrency(max_in_flight=4, ordered=("block",))
    async with WsTestClient(_app(_make(probe, concurrency))).connect("/c") as ws:
        await ws.send_event("block", {"name": "1"}, ref="1")
        await ws.send_event("block", {"name": "2"}, ref="2")
        await ws.send_event("block", {"name": "3"}, ref="3")
        await ws.send_event("quick", ref="q")
        await _settle()

        assert probe.log == ["start:1", "quick"]  # 2 and 3 wait for their lane; ``quick`` is free
        probe.gate("1").set()
        await _settle()
        assert probe.log[-2:] == ["end:1", "start:2"]
        probe.gate("2").set()
        probe.gate("3").set()
        await _replies(ws, 4)

    assert [entry for entry in probe.log if entry.startswith("start:")] == ["start:1", "start:2", "start:3"]
    assert probe.peak == 1


async def test_an_ordering_key_makes_one_lane_per_key() -> None:
    probe = Probe()

    def room(event: str, data: Any) -> Any:
        return data["name"][0] if event == "block" else None  # "a1", "a2" share room "a"

    concurrency = WsConcurrency(max_in_flight=4, ordering_key=room)
    async with WsTestClient(_app(_make(probe, concurrency))).connect("/c") as ws:
        for name in ("a1", "a2", "b1"):
            await ws.send_event("block", {"name": name}, ref=name)
        await _settle()

        assert sorted(probe.log) == ["start:a1", "start:b1"]  # a2 waits for a1, b1 does not
        probe.gate("a1").set()
        probe.gate("a2").set()
        probe.gate("b1").set()
        await _replies(ws, 3)


async def test_a_failing_ordering_key_answers_that_frame_with_an_error() -> None:
    probe = Probe()

    def broken(event: str, data: Any) -> Any:
        raise KeyError("no lane")

    concurrency = WsConcurrency(max_in_flight=2, ordering_key=broken)
    async with WsTestClient(_app(_make(probe, concurrency))).connect("/c") as ws:
        await ws.send_event("quick", ref="q")

        frame = await _frame(ws)

    assert set(frame) == {"error"}  # reported like any frame failure, never silently dropped


# ---------------------------------------------------------------------------
# Disconnect
# ---------------------------------------------------------------------------


async def test_disconnect_cancels_in_flight_frames_before_on_disconnect_runs() -> None:
    probe = Probe()
    async with WsTestClient(_app(_make(probe, WsConcurrency(max_in_flight=3)))).connect("/c") as ws:
        await ws.send_event("block", {"name": "a"}, ref="a")
        await ws.send_event("block", {"name": "b"}, ref="b")
        await _settle()

    assert probe.log[:2] == ["start:a", "start:b"]
    assert sorted(probe.log[2:4]) == ["cancelled:a", "cancelled:b"]
    assert probe.log[-1] == "disconnect"


async def test_a_handler_that_ignores_cancellation_is_abandoned_after_the_drain_timeout(
    caplog: pytest.LogCaptureFixture,
) -> None:
    release = asyncio.Event()
    log: list[str] = []

    @ws_controller("/stubborn", concurrency=WsConcurrency(max_in_flight=2, drain_timeout=0.05))
    class Gateway:
        @on_message("stuck")
        async def stuck(self) -> None:
            while not release.is_set():
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    log.append("ignored")

        @on_disconnect
        async def gone(self) -> None:
            log.append("disconnect")

    with caplog.at_level(logging.WARNING, logger="lauren"):
        async with WsTestClient(_app(Gateway)).connect("/stubborn") as ws:
            await ws.send_event("stuck", ref="1")
            await _settle()
        release.set()
        await _settle()

    assert log == ["ignored", "disconnect"]
    assert any("ignored cancellation" in record.getMessage() for record in caplog.records)


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


def test_the_effective_concurrency_is_part_of_the_compiled_gateway() -> None:
    policy = WsConcurrency(max_in_flight=3, ordered=("a", "b"))

    app = _app(_make(Probe(), policy))

    assert next(iter(app._ws_gateways.values())).concurrency is policy

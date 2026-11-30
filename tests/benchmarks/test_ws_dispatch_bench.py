"""Benchmarks for the WebSocket frame path (excluded from the default run: ``-m benchmark``).

Per-frame dispatch of a sequential gateway with and without a ``ref`` (reply overhead), and the
throughput of a slow handler with and without ``WsConcurrency``. The assertions only guard the
shape (a reply costs the same order as the frame; concurrency is faster than sequential on a
sleeping handler); the numbers are printed for inspection.
"""

from __future__ import annotations

import asyncio
import time

import pytest

from lauren import LaurenFactory, WsConcurrency, module, on_message, ws_controller
from lauren.testing import WsTestClient

FRAMES = 300


def _app(concurrency: WsConcurrency | None = None, *, delay: float = 0.0):
    @ws_controller("/bench", concurrency=concurrency)
    class Gateway:
        @on_message("echo")
        async def echo(self) -> dict:
            if delay:
                await asyncio.sleep(delay)
            return {"ok": True}

    @module(controllers=[Gateway])
    class AppModule: ...

    return LaurenFactory.create(AppModule)


async def _drive(app, *, ref: bool, frames: int) -> float:
    async with WsTestClient(app).connect("/bench") as ws:
        started = time.perf_counter()
        for number in range(frames):
            await ws.send_event("echo", ref=str(number) if ref else None)
        if ref:
            for _ in range(frames):
                await ws.receive_json()
        else:
            await ws.send_event("echo", ref="end")
            await ws.receive_json()
        return time.perf_counter() - started


@pytest.mark.benchmark
def test_reply_overhead_per_frame() -> None:
    without = asyncio.run(_drive(_app(), ref=False, frames=FRAMES))
    with_reply = asyncio.run(_drive(_app(), ref=True, frames=FRAMES))
    print(
        f"\nframe dispatch: {without / FRAMES * 1e6:.1f} us, with a correlated reply: {with_reply / FRAMES * 1e6:.1f} us"
    )

    assert with_reply < without * 20  # a reply is one encode and one send, never an order of magnitude more


@pytest.mark.benchmark
def test_concurrency_throughput_with_a_slow_handler() -> None:
    frames = 40
    sequential = asyncio.run(_drive(_app(delay=0.005), ref=True, frames=frames))
    concurrent = asyncio.run(
        _drive(_app(WsConcurrency(max_in_flight=16), delay=0.005), ref=True, frames=frames)
    )
    print(
        f"\nslow handler, {frames} frames: sequential {sequential:.3f}s, max_in_flight=16 {concurrent:.3f}s"
    )

    assert concurrent < sequential

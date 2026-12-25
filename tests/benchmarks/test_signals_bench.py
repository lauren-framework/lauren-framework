"""What :class:`lauren.signals.SignalBus` costs per event and per request.

    pytest tests/benchmarks/test_signals_bench.py -s -m benchmark

The listener counts take turns in short slices and only this process' CPU time counts, so
a busy machine disturbs all of them alike. The numbers are printed; the assertions only
catch a gross regression.
"""

from __future__ import annotations

import asyncio
import gc
import statistics
import time
from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from lauren import LaurenFactory, controller, get, module
from lauren.signals import RequestFinished, RequestReceived, SignalBus

pytestmark = pytest.mark.benchmark

LISTENERS = (0, 1, 4)


@controller("/b")
class _Bench:
    @get("/{item}")
    async def read(self, item: int) -> dict:
        return {"ok": True}


@module(controllers=[_Bench])
class _App: ...


async def _request(app: Any) -> None:
    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict[str, Any]) -> None: ...

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/b/1",
        "raw_path": b"/b/1",
        "query_string": b"",
        "root_path": "",
        "headers": [(b"host", b"bench")],
        "client": ("127.0.0.1", 1),
        "server": ("127.0.0.1", 80),
    }
    await app(scope, receive, send)


def _listen(bus: SignalBus, event_type: type, count: int) -> list[int]:
    """Register ``count`` distinct listeners; returns the list they count their calls in."""
    calls = [0]

    def make() -> Callable[[Any], None]:
        def listener(event: Any) -> None:
            calls[0] += 1

        return listener

    for _ in range(count):
        bus.on(event_type)(make())
    return calls


async def _interleave(
    operations: dict[int, Callable[[], Awaitable[None]]], *, count: int, rounds: int
) -> dict[int, list[float]]:
    """CPU microseconds per call of each operation, one sample per round."""
    samples: dict[int, list[float]] = {key: [] for key in operations}
    order = list(operations.items())
    gc.collect()
    for number in range(rounds + 10):
        order.append(order.pop(0))
        for key, operation in order:
            started = time.process_time()
            for _ in range(count):
                await operation()
            if number >= 10:
                samples[key].append((time.process_time() - started) / count * 1e6)
    return samples


def _report(title: str, samples: dict[int, list[float]]) -> dict[int, float]:
    """Print the medians; returns what each listener count adds to none."""
    base = samples[0]
    extra = {
        key: statistics.median(value - other for value, other in zip(values, base))
        for key, values in samples.items()
    }
    print(f"\n{title}")
    for key, values in samples.items():
        print(f"{key} listeners {statistics.median(values):8.3f} us CPU  {extra[key]:+7.3f}")
    return extra


def test_emit() -> None:
    event = RequestFinished()
    buses = {count: SignalBus() for count in LISTENERS}
    calls = {count: _listen(bus, RequestFinished, count) for count, bus in buses.items()}
    count, rounds = 500, 80
    samples = asyncio.run(
        _interleave(
            {key: (lambda bus=bus: bus.emit(event)) for key, bus in buses.items()},
            count=count,
            rounds=rounds,
        )
    )
    _report("SignalBus.emit", samples)
    for key, (seen,) in calls.items():
        assert seen == key * count * (rounds + 10)
    assert statistics.median(samples[0]) < 5
    assert statistics.median(samples[4]) < 50


def test_request_overhead() -> None:
    """One request emits ``RequestReceived`` and ``RequestFinished``."""
    apps = {count: LaurenFactory.create(_App) for count in LISTENERS}
    calls = {
        key: [_listen(app.signals, event, key) for event in (RequestReceived, RequestFinished)]
        for key, app in apps.items()
    }
    count, rounds = 50, 80

    async def run() -> dict[int, list[float]]:
        for app in apps.values():
            await app.startup()
        return await _interleave(
            {key: (lambda app=app: _request(app)) for key, app in apps.items()}, count=count, rounds=rounds
        )

    extra = _report("request, listeners per event", asyncio.run(run()))
    for key, (received, finished) in calls.items():
        assert received == finished == [key * count * (rounds + 10)]
    assert extra[4] < 100

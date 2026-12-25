"""What ``concurrency_limit`` costs an idle application, and what it does for an overloaded one.

Both tests drive ``LaurenApp`` in process, without a server or a network::

    pytest tests/benchmarks/test_concurrency_limit_bench.py -s -m benchmark

The numbers depend on the machine and are printed; the assertions only pin the shape. In
the overload test requests arrive on a fixed schedule, whether or not the application
keeps up, and latency counts from the scheduled arrival.
"""

from __future__ import annotations

import asyncio
import gc
import statistics
import time
from typing import Any

import pytest

from lauren import LaurenFactory, Request, controller, get, middleware, module
from lauren.middlewares import concurrency_limit

pytestmark = pytest.mark.benchmark

#: A response later than this is worthless to the client.
OBJECTIVE_S = 0.25


@controller("/b")
class _Bench:
    @get("/noop")
    async def noop(self) -> dict:
        return {"ok": True}

    @get("/work")
    async def work(self) -> dict:
        """2 ms of CPU, in slices that take turns with the other requests."""
        for _ in range(4):
            until = time.perf_counter() + 0.0005
            while time.perf_counter() < until:
                pass
            await asyncio.sleep(0)
        return {"ok": True}


@module(controllers=[_Bench])
class _BenchModule: ...


@middleware()
class _PassThrough:
    async def dispatch(self, request: Request, call_next: Any) -> Any:
        return await call_next(request)


def _app(*middlewares: type) -> Any:
    return LaurenFactory.create(_BenchModule, global_middlewares=list(middlewares))


async def _request(app: Any, path: str) -> int:
    status = 0
    body = [{"type": "http.request", "body": b"", "more_body": False}]

    async def receive() -> dict[str, Any]:
        if body:
            return body.pop()
        await asyncio.Event().wait()
        raise AssertionError

    async def send(message: dict[str, Any]) -> None:
        nonlocal status
        if message["type"] == "http.response.start":
            status = message["status"]

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [(b"host", b"bench")],
        "client": ("127.0.0.1", 1),
        "server": ("127.0.0.1", 80),
    }
    await app(scope, receive, send)
    return status


def test_fast_path_overhead() -> None:
    apps = {
        "no middleware": _app(),
        "empty middleware": _app(_PassThrough),
        "concurrency_limit": _app(concurrency_limit(max_in_flight=100)),
    }
    count, rounds = 500, 40

    async def run() -> dict[str, float]:
        samples: dict[str, list[float]] = {name: [] for name in apps}
        for number in range(rounds + 5):
            for name, app in apps.items():
                started = time.perf_counter()
                for _ in range(count):
                    await _request(app, "/b/noop")
                if number >= 5:
                    samples[name].append((time.perf_counter() - started) / count * 1e6)
        return {name: statistics.median(values) for name, values in samples.items()}

    gc.collect()
    result = asyncio.run(run())
    base = result["no middleware"]
    print()
    for name, micros in result.items():
        print(f"{name:20} {micros:7.2f} us/request  {micros - base:+6.2f}")
    assert result["concurrency_limit"] - result["empty middleware"] < 50


async def _overload(app: Any, rate: float, seconds: float) -> dict[str, float]:
    total = int(rate * seconds)
    served: list[float] = []
    refused: list[float] = []

    async def one(due: float) -> None:
        status = await _request(app, "/b/work")
        (served if status == 200 else refused).append(time.perf_counter() - due)

    tasks = []
    start = time.perf_counter()
    for number in range(total):
        due = start + number / rate
        while (left := due - time.perf_counter()) > 0:
            await asyncio.sleep(left)
        tasks.append(asyncio.create_task(one(due)))
        if number % 4 == 3:
            await asyncio.sleep(0)  # a late generator catches up without starving the application
    await asyncio.gather(*tasks)
    cuts = statistics.quantiles(served, n=100)
    return {
        "goodput": sum(1 for latency in served if latency <= OBJECTIVE_S) / seconds,
        "served": len(served),
        "refused": len(refused),
        "p50_ms": cuts[49] * 1000,
        "p99_ms": cuts[98] * 1000,
        "refused_p99_ms": statistics.quantiles(refused, n=100)[98] * 1000 if len(refused) > 1 else 0.0,
    }


def test_goodput_and_latency_at_twice_the_capacity() -> None:
    async def capacity(app: Any) -> float:
        started = time.perf_counter()
        for _ in range(50):
            await asyncio.gather(*(_request(app, "/b/work") for _ in range(8)))
        return 400 / (time.perf_counter() - started)

    async def run() -> tuple[float, dict[str, dict[str, float]]]:
        plain = _app()
        limited = _app(concurrency_limit(max_in_flight=8, max_queue=32, queue_timeout=0.2))
        measured = await capacity(plain)
        return measured, {
            "without": await _overload(plain, measured * 2, 4),
            "with": await _overload(limited, measured * 2, 4),
        }

    measured, results = asyncio.run(run())
    print(f"\ncapacity {measured:.0f} req/s, offered {measured * 2:.0f} req/s, objective {OBJECTIVE_S}s")
    for name, row in results.items():
        print(f"{name:8}", "  ".join(f"{key}={value:.0f}" for key, value in row.items()))
    assert results["with"]["goodput"] > 2 * results["without"]["goodput"]
    assert results["with"]["p99_ms"] < results["without"]["p50_ms"]

"""What ``MetricsModule`` costs a request, and what a scrape costs.

    pytest tests/benchmarks/test_metrics_bench.py -s -m benchmark

Requests go through ``LaurenApp`` in process. The three applications take turns in short
slices and only this process' CPU time counts, so a busy machine disturbs all of them
alike. The numbers are printed; the assertions only catch a gross regression.
"""

from __future__ import annotations

import asyncio
import gc
import statistics
import time
from typing import Any

import pytest

from lauren import LaurenFactory, controller, get, module
from lauren.metrics import MetricsModule, MetricsRegistry
from lauren.signals import RequestFinished, RequestReceived

pytestmark = pytest.mark.benchmark


@controller("/b")
class _Bench:
    @get("/{item}")
    async def read(self, item: int) -> dict:
        return {"ok": True}


@module(controllers=[_Bench])
class _Plain: ...


@module(controllers=[_Bench], imports=[MetricsModule.for_root()])
class _Measured: ...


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


def test_request_overhead() -> None:
    apps = {
        "no metrics": LaurenFactory.create(_Plain),
        "events, empty listeners": LaurenFactory.create(_Plain),
        "MetricsModule": LaurenFactory.create(_Measured),
    }
    for event in (RequestReceived, RequestFinished):
        apps["events, empty listeners"].signals.on(event)(lambda _: None)
    count, rounds = 50, 80

    async def run() -> dict[str, list[float]]:
        for app in apps.values():
            await app.startup()
        samples: dict[str, list[float]] = {name: [] for name in apps}
        order = list(apps.items())
        for number in range(rounds + 10):
            order.append(order.pop(0))
            for name, app in order:
                started = time.process_time()
                for _ in range(count):
                    await _request(app)
                if number >= 10:
                    samples[name].append((time.process_time() - started) / count * 1e6)
        return samples

    gc.collect()
    samples = asyncio.run(run())
    base = samples["no metrics"]
    print()
    for name, values in samples.items():
        extra = statistics.median(value - other for value, other in zip(values, base))
        print(f"{name:24} {statistics.median(values):7.2f} us CPU/request  {extra:+6.2f}")
    assert statistics.median(samples["MetricsModule"]) - statistics.median(base) < 100


def test_scrape_cost() -> None:
    registry = MetricsRegistry()
    durations = registry.histogram("seconds", "Seconds.", labels=["method", "route", "status"])
    for number in range(500):
        durations.labels(method="GET", route=f"/items/{number}/{{id}}", status=200).observe(0.1)
    samples = []
    for _ in range(20):
        started = time.process_time()
        text = registry.render()
        samples.append((time.process_time() - started) * 1e3)
    print(f"\n500 histogram series: {len(text) / 1024:.0f} KiB in {statistics.median(samples):.2f} ms CPU")
    assert statistics.median(samples) < 500

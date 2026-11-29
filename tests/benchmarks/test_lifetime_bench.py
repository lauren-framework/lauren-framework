"""Benchmarks for the request-lifetime machinery (F32): ``on_disconnect=`` / ``timeout=`` / stream cancellation.

The design promise is that a route which neither opts in nor streams takes the
exact code path it took before: ``compiled.lifetime is None`` and no watcher task
exists. These benchmarks drive ``LaurenApp`` directly (no ``TestClient``, no
threads) and print what each opt-in costs *per request*, so the numbers can be
compared before and after a change::

    pytest tests/benchmarks/test_lifetime_bench.py -s -m ''

The assertions only pin the structural promise (no per-request state for plain
routes) and a very generous ceiling on the opt-in cost; the timings are
printed, not asserted tightly, because wall-clock numbers depend on the host.
"""

from __future__ import annotations

import asyncio
import gc
import time
from typing import Any

from lauren import EventStream, LaurenFactory, Request, controller, get, module, post


@controller("/b")
class _Bench:
    @get("/plain")
    async def plain(self) -> dict:
        return {"ok": True}

    @get("/request")
    async def with_request(self, request: Request) -> dict:
        return {"path": request.path}

    @get("/cancel", on_disconnect="cancel")
    async def cancel(self) -> dict:
        return {"ok": True}

    @get("/timeout", timeout=30)
    async def timeout(self) -> dict:
        return {"ok": True}

    @get("/stream")
    async def stream(self) -> EventStream:
        async def events() -> Any:
            for index in range(3):
                yield {"data": index}

        return EventStream(events(), keep_alive=None)

    @post("/echo")
    async def echo(self, request: Request) -> dict:
        return {"n": len(await request.body())}


@module(controllers=[_Bench])
class _BenchModule:
    pass


def _scope(method: str, path: str, body: bytes) -> dict[str, Any]:
    headers = [(b"host", b"bench")]
    if method == "POST":
        headers.append((b"content-length", str(len(body)).encode()))
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": headers,
        "client": ("127.0.0.1", 1),
        "server": ("127.0.0.1", 80),
    }


async def _per_request_micros(app: Any, method: str, path: str, body: bytes = b"", n: int = 1500) -> float:
    async def send(message: dict[str, Any]) -> None:
        return None

    async def one() -> None:
        delivered = False

        async def receive() -> dict[str, Any]:
            nonlocal delivered
            if not delivered:
                delivered = True
                return {"type": "http.request", "body": body, "more_body": False}
            await asyncio.Event().wait()
            raise AssertionError("unreachable")  # pragma: no cover

        await app(_scope(method, path, body), receive, send)

    for _ in range(100):
        await one()
    runs = []
    for _ in range(5):
        gc.collect()
        started = time.perf_counter()
        for _ in range(n):
            await one()
        runs.append((time.perf_counter() - started) / n * 1e6)
    return min(runs)


def test_opt_in_cost_per_request_is_printed_and_bounded() -> None:
    async def run() -> dict[str, float]:
        app = LaurenFactory.create(_BenchModule)
        await app.startup()
        results = {
            "GET plain": await _per_request_micros(app, "GET", "/b/plain"),
            "GET with Request": await _per_request_micros(app, "GET", "/b/request"),
            "GET on_disconnect=cancel": await _per_request_micros(app, "GET", "/b/cancel"),
            "GET timeout=30": await _per_request_micros(app, "GET", "/b/timeout"),
            "GET EventStream (3 events)": await _per_request_micros(app, "GET", "/b/stream"),
            "POST read body": await _per_request_micros(app, "POST", "/b/echo", b'{"a": 1}'),
        }
        await app.shutdown()
        return results

    results = asyncio.run(run())
    width = max(map(len, results))
    print("\n\n=== request lifetime: per-request cost (min of 5 runs) ===")
    for name, micros in results.items():
        print(f"  {name:<{width}}  {micros:9.2f} us")
    print(
        f"  {'cancel - plain':<{width}}  {results['GET on_disconnect=cancel'] - results['GET plain']:9.2f} us"
    )
    print(f"  {'timeout - plain':<{width}}  {results['GET timeout=30'] - results['GET plain']:9.2f} us")
    print()

    # Opting in costs a scope (and a watcher task for "cancel"): microseconds, not milliseconds.
    assert results["GET on_disconnect=cancel"] - results["GET plain"] < 2000
    assert results["GET timeout=30"] - results["GET plain"] < 2000


def test_a_plain_route_carries_no_policy_and_no_per_request_state() -> None:
    app = LaurenFactory.create(_BenchModule)
    compiled = {c.handler_fn.__name__: c for c in app._handlers.values()}
    assert compiled["plain"].lifetime is None
    assert compiled["with_request"].lifetime is None
    assert compiled["cancel"].lifetime is not None
    assert compiled["timeout"].lifetime is not None

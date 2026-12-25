"""Time each middleware adds to one request (``nox -s benchmark``).

The middleware's ``dispatch`` runs around a handler that does nothing, so the numbers are
its own cost without routing or the test client. They depend on the machine: compare runs
on the same one with ``--benchmark-save`` and ``--benchmark-compare``.
"""

from __future__ import annotations

import asyncio

import pytest
from lauren import Response

from lauren.middlewares import (
    body_size_limit,
    compression,
    concurrency_limit,
    cors,
    gzip,
    rate_limit,
    request_id,
    security_headers,
    timeout,
    trusted_hosts,
)

from tests.middleware_helpers import build_request, call_next_returning

pytestmark = pytest.mark.benchmark

RESPONSE = Response.json({"items": ["x" * 20] * 200})
HEADERS = {
    "accept-encoding": "gzip",
    "host": "example.com",
    "origin": "https://example.com",
}

MIDDLEWARES = {
    "baseline": None,
    "body_size_limit": body_size_limit(max_bytes=1000),
    "concurrency_limit": concurrency_limit(max_in_flight=100),
    "cors": cors(allow_origins=["https://example.com"]),
    "compression_gzip_4kb": compression(algorithms="gzip"),
    "gzip_4kb": gzip(),
    "rate_limit": rate_limit(per_second=1_000_000),
    "request_id": request_id(),
    "security_headers": security_headers(),
    "timeout": timeout(seconds=30),
    "trusted_hosts": trusted_hosts(allowed_hosts=["example.com"]),
}


@pytest.mark.parametrize("name", MIDDLEWARES)
def test_overhead(benchmark, name):
    middleware = MIDDLEWARES[name]
    call_next = call_next_returning(RESPONSE)
    dispatch = middleware().dispatch if middleware else lambda request, inner: inner(request)

    with asyncio.Runner() as runner:

        async def hundred_requests() -> None:
            for _ in range(100):
                await dispatch(build_request("GET", "/x", HEADERS), call_next)

        benchmark(lambda: runner.run(hundred_requests()))

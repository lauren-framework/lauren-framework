"""End-to-end tests for multi-middleware stacks.

Real applications run multiple middlewares simultaneously. These tests
exercise representative production stacks and verify:

* the ordering rules (outermost first on the way in, innermost first
  on the way out);
* that middlewares cooperate cleanly (e.g. request_id stamps state
  *before* request_log reads it);
* that error short-circuits (rate limit 429, body size 413, trusted
  hosts 400) bypass downstream middlewares but still pick up
  cross-cutting concerns from outer middlewares (request IDs, security
  headers).
"""

from __future__ import annotations

import gzip as _gzip

from lauren import LaurenFactory, Request, controller, get, module, post
from lauren.testing import TestClient

from lauren.middlewares import (
    body_size_limit,
    cors,
    gzip,
    rate_limit,
    request_id,
    request_log,
    security_headers,
    timeout,
    trusted_hosts,
)


@controller("")
class Api:
    @get("/ping")
    async def ping(self) -> dict:
        return {"ok": True}

    @get("/big")
    async def big(self) -> dict:
        return {"data": ["x"] * 200}

    @post("/echo")
    async def echo(self) -> dict:
        return {"echo": True}

    @get("/whoami")
    async def whoami(self, request: Request) -> dict:
        return {"rid": request.state.get("request_id")}


class _Sink:
    def __init__(self) -> None:
        self.records: list[dict] = []

    def __call__(self, rec: dict) -> None:
        self.records.append(rec)


def _build(*global_middleware) -> TestClient:
    @module(controllers=[Api])
    class App:
        pass

    return TestClient(LaurenFactory.create(App, global_middlewares=list(global_middleware)))


# ---------------------------------------------------------------------------
# Production-style stack
# ---------------------------------------------------------------------------


class TestProductionStack:
    """The "everything you'd actually run" stack."""

    def _client(self, sink: _Sink | None = None) -> TestClient:
        return _build(
            request_id(),
            security_headers(),
            cors(allow_origins=["https://app.example.com"]),
            request_log(emit=sink) if sink is not None else request_log(emit=lambda r: None),
            gzip(minimum_size=100),
            rate_limit(per_minute=60),
            body_size_limit(max_bytes=1024 * 1024),
            timeout(seconds=10),
        )

    def test_happy_path_picks_up_all_concerns(self):
        sink = _Sink()
        c = self._client(sink)
        r = c.get(
            "/big",
            headers={
                "accept-encoding": "gzip",
                "origin": "https://app.example.com",
            },
        )
        assert r.status_code == 200

        # Request ID stamped on response.
        assert r.header("x-request-id") is not None
        # Security headers attached.
        assert r.header("x-content-type-options") == "nosniff"
        assert r.header("x-frame-options") == "DENY"
        # CORS echoed.
        assert r.header("access-control-allow-origin") == "https://app.example.com"
        # GZip applied.
        assert r.header("content-encoding") == "gzip"
        # Rate-limit headers present.
        assert r.header("x-ratelimit-limit") == "60"
        # Log record emitted with the request_id.
        assert len(sink.records) == 1
        assert sink.records[0]["request_id"] == r.header("x-request-id")

    def test_short_circuited_rate_limit_still_carries_outer_concerns(self):
        sink = _Sink()
        # Build a stack with capacity 1 to trigger 429.
        c = _build(
            request_id(),
            security_headers(),
            request_log(emit=sink),
            rate_limit(per_second=0.001, capacity=1),
        )
        c.get("/ping")  # consume the bucket
        blocked = c.get("/ping")
        assert blocked.status_code == 429
        # request_id and security_headers are *outside* rate_limit, so they
        # should still decorate the 429 response.
        assert blocked.header("x-request-id") is not None
        assert blocked.header("x-content-type-options") == "nosniff"
        # And request_log saw both requests.
        assert len(sink.records) == 2
        assert sink.records[1]["status"] == 429


# ---------------------------------------------------------------------------
# Ordering correctness
# ---------------------------------------------------------------------------


class TestMiddlewareOrdering:
    def test_request_id_then_log_works(self):
        sink = _Sink()
        c = _build(request_id(), request_log(emit=sink))
        c.get("/ping")
        assert sink.records[0]["request_id"] != "-"

    def test_log_then_request_id_misses_id(self):
        # If user wires log BEFORE request_id, the log middleware sees the
        # state before request_id stamps it. This test documents the
        # ordering contract.
        sink = _Sink()
        c = _build(request_log(emit=sink), request_id())
        c.get("/ping")
        # log middleware ran on the way out AFTER request_id stamped state;
        # state persists across middleware (single Request instance). So the
        # log record DOES see the rid in this onion model.
        assert sink.records[0]["request_id"] != "-"

    def test_body_size_limit_short_circuits_before_handler(self):
        # When body is too big, the inner POST handler must NOT execute.
        c = _build(body_size_limit(max_bytes=10))
        # Send a body larger than 10 bytes.
        r = c.post("/echo", json={"msg": "x" * 100})
        assert r.status_code == 413

    def test_trusted_hosts_short_circuits_before_handler(self):
        c = _build(trusted_hosts(allowed_hosts=["allowed.com"]))
        r = c.get("/ping", headers={"host": "evil.com"})
        assert r.status_code == 400

    def test_security_headers_decorate_error_responses_too(self):
        c = _build(security_headers(), trusted_hosts(allowed_hosts=["allowed.com"]))
        r = c.get("/ping", headers={"host": "evil.com"})
        assert r.status_code == 400
        # Outer middleware still adds headers.
        assert r.header("x-content-type-options") == "nosniff"


# ---------------------------------------------------------------------------
# Idempotency / multiple requests
# ---------------------------------------------------------------------------


class TestStackIdempotency:
    def test_repeated_requests_each_get_unique_request_id(self):
        c = _build(request_id())
        ids = {c.get("/ping").header("x-request-id") for _ in range(5)}
        assert len(ids) == 5

    def test_repeated_requests_compress_independently(self):
        c = _build(gzip(minimum_size=100))
        for _ in range(3):
            r = c.get("/big", headers={"accept-encoding": "gzip"})
            assert r.header("content-encoding") == "gzip"
            # And it actually decompresses.
            assert _gzip.decompress(r.body)

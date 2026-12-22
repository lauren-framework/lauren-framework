"""Unit tests for rate-limit middleware."""

from __future__ import annotations

import asyncio

import pytest

from lauren.middlewares import (
    InMemoryRateLimitStore,
    MiddlewareOptionError,
    client_ip_key,
    rate_limit,
)

from tests.middleware_helpers import build_request, passthrough

# ---------------------------------------------------------------------------
# Configuration / construction
# ---------------------------------------------------------------------------


class TestRateLimitConfiguration:
    def test_factory_returns_decorated_class(self):
        cls = rate_limit(per_minute=60)
        assert hasattr(cls, "dispatch")
        assert "__lauren_middleware__" in cls.__dict__

    def test_requires_a_rate_window(self):
        with pytest.raises(ValueError, match="exactly one"):
            rate_limit()

    def test_at_most_one_rate_window(self):
        with pytest.raises(ValueError, match="only one"):
            rate_limit(per_second=1, per_minute=60)

    def test_capacity_must_be_positive(self):
        with pytest.raises(ValueError, match="capacity"):
            rate_limit(per_minute=60, capacity=0)

    def test_per_second_sets_correct_refill_rate(self):
        cls = rate_limit(per_second=10)
        assert cls._rate_limit_config["refill_per_second"] == pytest.approx(10.0)

    def test_per_minute_sets_correct_refill_rate(self):
        cls = rate_limit(per_minute=60)
        assert cls._rate_limit_config["refill_per_second"] == pytest.approx(1.0)

    def test_per_hour_sets_correct_refill_rate(self):
        cls = rate_limit(per_hour=3600)
        assert cls._rate_limit_config["refill_per_second"] == pytest.approx(1.0)

    def test_explicit_capacity_overrides_default(self):
        cls = rate_limit(per_second=1, capacity=100)
        assert cls._rate_limit_config["capacity"] == 100


# ---------------------------------------------------------------------------
# In-memory store unit tests
# ---------------------------------------------------------------------------


class TestInMemoryRateLimitStore:
    async def test_first_request_consumes_token(self):
        store = InMemoryRateLimitStore()
        allowed, remaining, _ = await store.consume("k", capacity=2, refill_per_second=1.0)
        assert allowed
        assert remaining == pytest.approx(1.0, abs=0.01)

    async def test_consume_until_empty(self):
        store = InMemoryRateLimitStore()
        for _ in range(5):
            allowed, _, _ = await store.consume("k", 5, 0.0001)  # very slow refill
            assert allowed
        # Sixth request: bucket empty.
        allowed, remaining, reset = await store.consume("k", 5, 0.0001)
        assert not allowed
        assert remaining < 1.0
        assert reset > 0

    async def test_separate_keys_have_separate_buckets(self):
        store = InMemoryRateLimitStore()
        for k in ("a", "b", "c"):
            allowed, _, _ = await store.consume(k, 1, 0.001)
            assert allowed
        # Each key should now be empty.
        for k in ("a", "b", "c"):
            allowed, _, _ = await store.consume(k, 1, 0.001)
            assert not allowed

    async def test_refill_replenishes_tokens_over_time(self):
        store = InMemoryRateLimitStore()
        # Drain.
        for _ in range(3):
            await store.consume("k", 3, 100.0)  # fast refill
        # Wait for refill (100 tokens/s ⇒ should refill quickly).
        await asyncio.sleep(0.05)
        allowed, _, _ = await store.consume("k", 3, 100.0)
        assert allowed

    async def test_concurrent_consumers_serialize(self):
        store = InMemoryRateLimitStore()
        # Capacity 1 with no meaningful refill — exactly one request can win.
        results = await asyncio.gather(*[store.consume("k", 1, 0.0001) for _ in range(20)])
        granted = sum(1 for allowed, _, _ in results if allowed)
        assert granted == 1


# ---------------------------------------------------------------------------
# Dispatch behaviour
# ---------------------------------------------------------------------------


class TestRateLimitDispatch:
    async def test_under_limit_passes_with_headers(self):
        mw = rate_limit(per_minute=60)()
        request = build_request("GET", "/x", client_host="1.2.3.4")
        response = await mw.dispatch(request, passthrough)
        assert response.status == 200
        assert response.headers["x-ratelimit-limit"] == "60"
        assert "x-ratelimit-remaining" in response.headers
        assert "x-ratelimit-reset" in response.headers

    async def test_over_limit_returns_429(self):
        # Capacity 1, fast-but-not-instant refill.
        mw = rate_limit(per_second=0.001, capacity=1)()
        request = build_request("GET", "/x", client_host="1.2.3.4")

        first = await mw.dispatch(request, passthrough)
        assert first.status == 200

        second = await mw.dispatch(request, passthrough)
        assert second.status == 429

    async def test_429_envelope_shape(self):
        import json

        mw = rate_limit(per_second=0.001, capacity=1)()
        request = build_request("GET", "/x", client_host="1.2.3.4")
        await mw.dispatch(request, passthrough)
        blocked = await mw.dispatch(request, passthrough)
        body = json.loads(blocked.body)
        assert body["error"]["code"] == "rate_limited"
        assert "retry_after" in body["error"]["detail"]

    async def test_429_includes_retry_after_header(self):
        mw = rate_limit(per_second=0.001, capacity=1)()
        request = build_request("GET", "/x", client_host="1.2.3.4")
        await mw.dispatch(request, passthrough)
        blocked = await mw.dispatch(request, passthrough)
        assert blocked.status == 429
        assert "retry-after" in blocked.headers
        assert blocked.headers["x-ratelimit-remaining"] == "0"

    async def test_separate_clients_get_separate_buckets(self):
        mw = rate_limit(per_second=0.001, capacity=1)()
        for ip in ("1.1.1.1", "2.2.2.2", "3.3.3.3"):
            req = build_request("GET", "/x", client_host=ip)
            response = await mw.dispatch(req, passthrough)
            assert response.status == 200, f"client {ip} should pass first time"

    async def test_custom_key_function(self):
        mw = rate_limit(
            per_second=0.001,
            capacity=1,
            key=lambda req: req.headers.get("x-api-key") or "anon",
        )()
        # Two different api keys → two buckets.
        r1 = build_request("GET", "/x", {"x-api-key": "k1"})
        r2 = build_request("GET", "/x", {"x-api-key": "k2"})
        a1 = await mw.dispatch(r1, passthrough)
        a2 = await mw.dispatch(r2, passthrough)
        assert a1.status == 200
        assert a2.status == 200

        # Same key second time → 429.
        b1 = await mw.dispatch(r1, passthrough)
        assert b1.status == 429

    async def test_exempt_callback_skips_rate_limit(self):
        mw = rate_limit(
            per_second=0.001,
            capacity=1,
            exempt=lambda req: req.path.startswith("/health"),
        )()
        # Hit /health a bunch of times → never throttled.
        for _ in range(5):
            req = build_request("GET", "/health")
            response = await mw.dispatch(req, passthrough)
            assert response.status == 200

    async def test_x_forwarded_for_never_chooses_the_bucket(self):
        # Over a Unix socket there is no client address. The header is client-controlled.
        mw = rate_limit(per_second=0.001, capacity=1)()
        statuses = [
            (
                await mw.dispatch(
                    build_request("GET", "/x", {"x-forwarded-for": ip}, client_host=None),
                    passthrough,
                )
            ).status
            for ip in ("9.9.9.9", "8.8.8.8")
        ]
        assert statuses == [200, 429]

    async def test_async_key_and_exempt_are_awaited(self):
        # An un-awaited coroutine is truthy: an async exempt() used to turn the limit off.
        async def key(request) -> str:
            return "everyone"

        async def exempt(request) -> bool:
            return request.path == "/health"

        mw = rate_limit(per_second=0.001, capacity=1, key=key, exempt=exempt)()
        paths = ["/x", "/health", "/x"]
        statuses = [
            (await mw.dispatch(build_request("GET", p, client_host=str(i)), passthrough)).status
            for i, p in enumerate(paths)
        ]
        assert statuses == [200, 200, 429]

    async def test_retry_after_is_rounded_up(self):
        mw = rate_limit(per_minute=60 / 1.4, capacity=1)()
        request = build_request("GET", "/x")
        await mw.dispatch(request, passthrough)
        assert (await mw.dispatch(request, passthrough)).headers["retry-after"] == "2"

    async def test_long_keys_are_hashed(self):
        store = InMemoryRateLimitStore()
        mw = rate_limit(per_minute=1, key=lambda r: "k" * 10_000, store=store)()
        await mw.dispatch(build_request(), passthrough)
        ((key, _, _),) = store._buckets
        assert len(key) == 64

    async def test_names_separate_equal_limits_in_one_store(self):
        store = InMemoryRateLimitStore()
        for name in ("login", "search"):
            mw = rate_limit(per_hour=1, store=store, name=name)()
            assert (await mw.dispatch(build_request(), passthrough)).status == 200

    async def test_different_limits_in_one_store_do_not_mix(self):
        store = InMemoryRateLimitStore()
        for limit in (1, 5):
            mw = rate_limit(per_hour=limit, store=store)()
            response = await mw.dispatch(build_request(), passthrough)
            assert response.headers["x-ratelimit-remaining"] == str(limit - 1)


class _BrokenStore:
    async def consume(self, key, capacity, refill_per_second):
        raise ConnectionError("redis is down")


class TestStoreFailure:
    async def test_propagates_by_default(self):
        with pytest.raises(ConnectionError):
            await rate_limit(per_minute=1, store=_BrokenStore())().dispatch(build_request(), passthrough)

    async def test_fail_open_logs_and_lets_the_request_through(self, caplog):
        mw = rate_limit(per_minute=1, store=_BrokenStore(), fail_open=True)()
        assert (await mw.dispatch(build_request(), passthrough)).status == 200
        assert "request not limited" in caplog.text


class TestClientIpKey:
    @pytest.mark.parametrize(
        ("host", "key"),
        [
            ("203.0.113.7", "203.0.113.7"),
            ("::ffff:203.0.113.7", "203.0.113.7"),
            ("2001:db8:1:2:aaaa::1", "2001:db8:1:2::/64"),
            ("2001:db8:1:2:bbbb::2", "2001:db8:1:2::/64"),
            ("fe80::1%eth0", "fe80::/64"),
            ("not:an:address", "not:an:address"),
            ("testclient", "testclient"),
            (None, "anonymous"),
        ],
    )
    def test_key(self, host, key):
        assert client_ip_key(build_request(client_host=host)) == key


class TestRateLimitOptions:
    @pytest.mark.parametrize("rate", [0, -1, float("nan"), float("inf")])
    def test_rate_must_be_finite_and_positive(self, rate):
        with pytest.raises(MiddlewareOptionError, match="refill rate"):
            rate_limit(per_second=rate)

    @pytest.mark.parametrize(
        "options", [{"ttl_seconds": -1}, {"eviction_interval_seconds": -1}, {"max_entries": 0}]
    )
    def test_store_options(self, options):
        with pytest.raises(MiddlewareOptionError):
            InMemoryRateLimitStore(**options)

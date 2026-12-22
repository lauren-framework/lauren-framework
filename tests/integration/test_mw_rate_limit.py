"""End-to-end rate-limit tests through the Lauren TestClient."""

from __future__ import annotations

from lauren import LaurenFactory, controller, get, module
from lauren.testing import TestClient

from lauren.middlewares import rate_limit


@controller("")
class Api:
    @get("/ping")
    async def ping(self) -> dict:
        return {"ok": True}

    @get("/health")
    async def health(self) -> dict:
        return {"status": "ok"}


def _build(*global_middleware) -> TestClient:
    @module(controllers=[Api])
    class App:
        pass

    return TestClient(LaurenFactory.create(App, global_middlewares=list(global_middleware)))


class TestRateLimitIntegration:
    def test_under_limit_passes(self):
        c = _build(rate_limit(per_minute=60))
        r = c.get("/ping")
        assert r.status_code == 200
        assert r.header("x-ratelimit-limit") == "60"
        assert int(r.header("x-ratelimit-remaining")) >= 0

    def test_burst_then_throttle(self):
        # Capacity 2, slow refill.
        c = _build(rate_limit(per_second=0.001, capacity=2))
        # First two: pass.
        assert c.get("/ping").status_code == 200
        assert c.get("/ping").status_code == 200
        # Third: 429.
        r = c.get("/ping")
        assert r.status_code == 429
        assert r.header("retry-after") is not None
        body = r.json()
        assert body["error"]["code"] == "rate_limited"

    def test_exempt_paths_never_throttled(self):
        c = _build(
            rate_limit(
                per_second=0.001,
                capacity=1,
                exempt=lambda req: req.path == "/health",
            )
        )
        # /health: 5 requests all pass.
        for _ in range(5):
            assert c.get("/health").status_code == 200

        # /ping: first passes, second throttled.
        assert c.get("/ping").status_code == 200
        assert c.get("/ping").status_code == 429

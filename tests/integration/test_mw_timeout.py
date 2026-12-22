"""End-to-end timeout tests through the Lauren TestClient."""

from __future__ import annotations

import asyncio

from lauren import LaurenFactory, controller, get, module
from lauren.testing import TestClient

from lauren.middlewares import timeout


@controller("")
class Api:
    @get("/fast")
    async def fast(self) -> dict:
        return {"ok": True}

    @get("/slow")
    async def slow(self) -> dict:
        await asyncio.sleep(0.5)
        return {"ok": True}


def _build(*global_middleware) -> TestClient:
    @module(controllers=[Api])
    class App:
        pass

    return TestClient(LaurenFactory.create(App, global_middlewares=list(global_middleware)))


class TestTimeoutIntegration:
    def test_fast_handler_passes_through(self):
        c = _build(timeout(seconds=1.0))
        r = c.get("/fast")
        assert r.status_code == 200

    def test_slow_handler_returns_504(self):
        c = _build(timeout(seconds=0.05))
        r = c.get("/slow")
        assert r.status_code == 504
        body = r.json()
        assert body["error"]["code"] == "request_timeout"

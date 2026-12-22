"""End-to-end GZip tests through the Lauren TestClient."""

from __future__ import annotations

import gzip as _gzip

from lauren import LaurenFactory, controller, get, module
from lauren.testing import TestClient

from lauren.middlewares import gzip


@controller("")
class Api:
    @get("/big")
    async def big(self) -> dict:
        # ~3 KB JSON body — well above default 500B threshold.
        return {"data": ["item-" + str(i) for i in range(200)]}

    @get("/small")
    async def small(self) -> dict:
        return {"a": 1}


def _build(*global_middleware) -> TestClient:
    @module(controllers=[Api])
    class App:
        pass

    return TestClient(LaurenFactory.create(App, global_middlewares=list(global_middleware)))


class TestGZipIntegration:
    def test_compresses_when_client_accepts_gzip(self):
        c = _build(gzip(minimum_size=100))
        r = c.get("/big", headers={"accept-encoding": "gzip"})
        assert r.status_code == 200
        assert r.header("content-encoding") == "gzip"
        # Decompresses to a valid JSON payload.
        plain = _gzip.decompress(r.body)
        assert b'"data"' in plain

    def test_skips_when_no_accept_encoding(self):
        c = _build(gzip(minimum_size=100))
        r = c.get("/big")  # no Accept-Encoding
        assert r.header("content-encoding") is None

    def test_skips_small_body(self):
        c = _build(gzip(minimum_size=10_000))
        r = c.get("/small", headers={"accept-encoding": "gzip"})
        assert r.header("content-encoding") is None

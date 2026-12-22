"""End-to-end body-size-limit tests through the Lauren TestClient."""

from __future__ import annotations

import pytest
from lauren import Bytes, ByteStream, LaurenFactory, controller, get, module, post
from lauren.testing import TestClient

from lauren.middlewares import body_size_limit


@controller("")
class Api:
    @get("/ping")
    async def ping(self) -> dict:
        return {"ok": True}

    @post("/upload")
    async def upload(self) -> dict:
        return {"ok": True}


def _build(*global_middleware) -> TestClient:
    @module(controllers=[Api])
    class App:
        pass

    return TestClient(LaurenFactory.create(App, global_middlewares=list(global_middleware)))


class TestBodySizeLimitIntegration:
    def test_under_limit_passes(self):
        c = _build(body_size_limit(max_bytes=100))
        r = c.post("/upload", json={"a": 1})
        assert r.status_code == 200

    def test_over_limit_returns_413(self):
        c = _build(body_size_limit(max_bytes=10))
        # JSON body bigger than 10 bytes.
        r = c.post("/upload", json={"data": "x" * 100})
        assert r.status_code == 413
        body = r.json()
        assert body["error"]["code"] == "request_body_too_large"
        assert body["error"]["detail"]["limit"] == 10

    def test_get_requests_unaffected(self):
        c = _build(body_size_limit(max_bytes=10))
        r = c.get("/ping")
        assert r.status_code == 200


@controller("")
class Reader:
    @post("/buffered")
    async def buffered(self, body: Bytes) -> dict:
        return {"size": len(body)}

    @post("/streamed")
    async def streamed(self, body: ByteStream) -> dict:
        return {"size": sum([len(chunk) async for chunk in body])}


@pytest.mark.parametrize("path", ["/buffered", "/streamed"])
class TestChunkedBodies:
    """No ``Content-Length``: the limit has to hold while the route reads the body."""

    @staticmethod
    def _post(path: str, chunks: list[bytes]):
        @module(controllers=[Reader])
        class App:
            pass

        app = LaurenFactory.create(App, global_middlewares=[body_size_limit(max_bytes=10)])
        return TestClient(app).post(path, content=iter(chunks))

    def test_over_limit_returns_413(self, path):
        response = self._post(path, [b"x" * 6, b"x" * 6])
        assert response.status_code == 413
        assert response.json()["error"]["code"] == "request_body_too_large"

    def test_under_limit_reaches_the_handler_complete(self, path):
        response = self._post(path, [b"x" * 6, b"x" * 4])
        assert response.json() == {"size": 10}

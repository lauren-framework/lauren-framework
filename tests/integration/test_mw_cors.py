"""End-to-end CORS tests through the Lauren TestClient."""

from __future__ import annotations

from lauren import LaurenFactory, controller, get, module, post
from lauren.testing import TestClient

from lauren.middlewares import cors


@controller("/api")
class ApiController:
    @get("/ping")
    async def ping(self) -> dict:
        return {"ok": True}

    @post("/echo")
    async def echo(self) -> dict:
        return {"echo": True}

    # No @options handler needed — global middlewares run before routing, so
    # the cors() middleware intercepts OPTIONS preflights before the router
    # can return 405.


def _build(*global_middleware) -> TestClient:
    @module(controllers=[ApiController])
    class App:
        pass

    return TestClient(LaurenFactory.create(App, global_middlewares=list(global_middleware)))


class TestCorsIntegration:
    def test_simple_request_with_explicit_origin(self):
        c = _build(cors(allow_origins=["https://example.com"]))
        r = c.get("/api/ping", headers={"origin": "https://example.com"})
        assert r.status_code == 200
        assert r.header("access-control-allow-origin") == "https://example.com"

    def test_preflight_short_circuits(self):
        # Global middlewares run before routing, so cors() intercepts OPTIONS
        # even though /api/echo only has a POST handler registered.
        c = _build(cors(allow_origins=["https://example.com"]))
        r = c.options(
            "/api/echo",
            headers={
                "origin": "https://example.com",
                "access-control-request-method": "POST",
                "access-control-request-headers": "content-type",
            },
        )
        assert r.status_code == 204
        assert r.header("access-control-allow-origin") == "https://example.com"
        assert "POST" in r.header("access-control-allow-methods")

    def test_preflight_works_without_explicit_options_route(self):
        # Regression guard: no @options handler exists on /api/ping (GET-only),
        # but the cors() middleware must still return 204 for OPTIONS.
        c = _build(cors(allow_origins=["https://example.com"]))
        r = c.options(
            "/api/ping",
            headers={
                "origin": "https://example.com",
                "access-control-request-method": "GET",
            },
        )
        assert r.status_code == 204
        assert r.header("access-control-allow-origin") == "https://example.com"

    def test_disallowed_origin_no_cors_headers(self):
        c = _build(cors(allow_origins=["https://allowed.com"]))
        r = c.get("/api/ping", headers={"origin": "https://evil.com"})
        # Request still succeeded (200), but no Access-Control-Allow-Origin
        # → browser will reject.
        assert r.status_code == 200
        assert r.header("access-control-allow-origin") is None

    def test_credentials_with_explicit_origin(self):
        c = _build(
            cors(
                allow_origins=["https://app.example.com"],
                allow_credentials=True,
            )
        )
        r = c.get("/api/ping", headers={"origin": "https://app.example.com"})
        assert r.header("access-control-allow-origin") == "https://app.example.com"
        assert r.header("access-control-allow-credentials") == "true"

    def test_no_origin_header_no_cors_response(self):
        c = _build(cors(allow_origins=["https://x.com"]))
        r = c.get("/api/ping")
        assert r.status_code == 200
        assert r.header("access-control-allow-origin") is None

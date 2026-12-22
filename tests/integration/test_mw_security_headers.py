"""End-to-end security-headers tests through the Lauren TestClient."""

from __future__ import annotations

from lauren import LaurenFactory, controller, get, module
from lauren.testing import TestClient

from lauren.middlewares import security_headers


@controller("")
class Api:
    @get("/ping")
    async def ping(self) -> dict:
        return {"ok": True}


def _build(*global_middleware) -> TestClient:
    @module(controllers=[Api])
    class App:
        pass

    return TestClient(LaurenFactory.create(App, global_middlewares=list(global_middleware)))


class TestSecurityHeadersIntegration:
    def test_default_headers_present_on_every_response(self):
        c = _build(security_headers())
        r = c.get("/ping")
        assert r.status_code == 200
        assert "max-age" in r.header("strict-transport-security")
        assert r.header("x-content-type-options") == "nosniff"
        assert r.header("x-frame-options") == "DENY"
        assert r.header("referrer-policy") == "strict-origin-when-cross-origin"

    def test_csp_attached_when_configured(self):
        c = _build(security_headers(csp="default-src 'self'"))
        r = c.get("/ping")
        assert r.header("content-security-policy") == "default-src 'self'"

    def test_individual_header_can_be_disabled(self):
        c = _build(security_headers(hsts=None))
        r = c.get("/ping")
        assert r.header("strict-transport-security") is None
        # Other headers still on.
        assert r.header("x-content-type-options") == "nosniff"

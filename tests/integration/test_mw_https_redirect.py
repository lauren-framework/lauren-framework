"""End-to-end HTTPS-redirect tests through the Lauren TestClient."""

from __future__ import annotations

from lauren import LaurenFactory, controller, get, module
from lauren.testing import TestClient
from lauren.urls import ProxyConfig

from lauren.middlewares import https_redirect


@controller("")
class Api:
    @get("/ping")
    async def ping(self) -> dict:
        return {"ok": True}

    @get("/health")
    async def health(self) -> dict:
        return {"ok": True}


def _build(*global_middleware) -> TestClient:
    @module(controllers=[Api])
    class App:
        pass

    return TestClient(LaurenFactory.create(App, global_middlewares=list(global_middleware)))


class TestHttpsRedirectIntegration:
    def test_http_request_redirected_to_https(self):
        c = _build(https_redirect())
        r = c.get("/ping", headers={"host": "example.com", "x-forwarded-proto": "http"})
        assert r.status_code == 307
        assert r.header("location").startswith("https://example.com")

    def test_https_request_passes_through(self):
        c = _build(https_redirect(trusted_proxies="*"))
        r = c.get("/ping", headers={"host": "example.com", "x-forwarded-proto": "https"})
        assert r.status_code == 200

    def test_exempt_paths_pass_through(self):
        c = _build(https_redirect(exempt_paths=("/health",)))
        r = c.get(
            "/health",
            headers={"host": "example.com", "x-forwarded-proto": "http"},
        )
        assert r.status_code == 200

    def test_uses_the_scheme_lauren_resolved_from_a_trusted_proxy(self):
        @module(controllers=[Api])
        class App:
            pass

        app = LaurenFactory.create(
            App,
            global_middlewares=[https_redirect()],
            proxy=ProxyConfig(trusted=["10.0.0.1"]),
        )
        headers = {"host": "example.com", "x-forwarded-proto": "https"}
        assert TestClient(app, client=("10.0.0.1", 1)).get("/ping", headers=headers).status_code == 200

        app = LaurenFactory.create(
            App,
            global_middlewares=[https_redirect()],
            proxy=ProxyConfig(trusted=["10.0.0.1"]),
        )
        spoofed = TestClient(app, client=("203.0.113.9", 1)).get(
            "/ping", headers=headers, follow_redirects=False
        )
        assert spoofed.status_code == 307

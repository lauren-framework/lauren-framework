"""End-to-end trusted-hosts tests through the Lauren TestClient."""

from __future__ import annotations

from lauren import LaurenFactory, controller, get, module
from lauren.testing import TestClient
from lauren.urls import ProxyConfig

from lauren.middlewares import trusted_hosts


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


class TestTrustedHostsIntegration:
    def test_allowed_host_passes(self):
        c = _build(trusted_hosts(allowed_hosts=["example.com"]))
        r = c.get("/ping", headers={"host": "example.com"})
        assert r.status_code == 200

    def test_disallowed_host_returns_400(self):
        c = _build(trusted_hosts(allowed_hosts=["example.com"]))
        r = c.get("/ping", headers={"host": "evil.com"})
        assert r.status_code == 400
        assert r.json()["error"]["code"] == "untrusted_host"

    def test_subdomain_wildcard(self):
        c = _build(trusted_hosts(allowed_hosts=["*.example.com"]))
        for host in ("api.example.com", "deep.api.example.com"):
            r = c.get("/ping", headers={"host": host})
            assert r.status_code == 200, f"{host} should match"

    def test_forwarded_host_is_checked_when_the_proxy_is_trusted(self):
        # request.host, and every URL built from it, uses the forwarded value.
        @module(controllers=[Api])
        class App:
            pass

        app = LaurenFactory.create(
            App,
            global_middlewares=[trusted_hosts(allowed_hosts=["example.com"])],
            proxy=ProxyConfig(trusted=["10.0.0.1"], trust_host=True),
        )
        client = TestClient(app, client=("10.0.0.1", 1))
        for forwarded, status in (("example.com", 200), ("evil.com", 400)):
            headers = {"host": "app.internal", "x-forwarded-host": forwarded}
            assert client.get("/ping", headers=headers).status_code == status

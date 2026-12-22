"""Unit tests for HTTPS-redirect middleware."""

from __future__ import annotations

import pytest

from lauren.middlewares import (
    LOOPBACK_PROXIES,
    HttpsRedirectMiddleware,
    MiddlewareOptionError,
    https_redirect,
)

from tests.middleware_helpers import build_request, passthrough


class TestHttpsRedirectConfiguration:
    def test_invalid_status_rejected(self):
        with pytest.raises(ValueError, match="status"):
            https_redirect(status=200)

    def test_permanent_flag_sets_301(self):
        cls = https_redirect(permanent=True)
        assert cls._https_redirect_config["status"] == 301


class TestHttpsRedirectBehaviour:
    async def test_https_request_passes_through(self):
        mw = https_redirect(trusted_proxies=LOOPBACK_PROXIES)()
        request = build_request(
            "GET",
            "/x",
            {"host": "example.com", "x-forwarded-proto": "https"},
        )
        response = await mw.dispatch(request, passthrough)
        assert response.status == 200

    async def test_http_request_redirected(self):
        mw = HttpsRedirectMiddleware()
        request = build_request(
            "GET",
            "/x",
            {"host": "example.com", "x-forwarded-proto": "http"},
        )
        response = await mw.dispatch(request, passthrough)
        assert response.status == 307
        assert response.headers["location"].startswith("https://example.com")

    async def test_default_status_is_307(self):
        mw = HttpsRedirectMiddleware()
        request = build_request("GET", "/x", {"host": "example.com", "x-forwarded-proto": "http"})
        response = await mw.dispatch(request, passthrough)
        assert response.status == 307

    async def test_permanent_uses_301(self):
        mw = https_redirect(permanent=True)()
        request = build_request("GET", "/x", {"host": "example.com", "x-forwarded-proto": "http"})
        response = await mw.dispatch(request, passthrough)
        assert response.status == 301

    async def test_exempt_paths_passes_through(self):
        mw = https_redirect(exempt_paths=("/health",))()
        request = build_request(
            "GET",
            "/health",
            {"host": "example.com", "x-forwarded-proto": "http"},
        )
        response = await mw.dispatch(request, passthrough)
        # Passthrough — got the 200 from the chained handler.
        assert response.status == 200

    async def test_value_written_by_the_direct_peer_wins(self):
        mw = https_redirect(trusted_proxies=LOOPBACK_PROXIES)()
        request = build_request(
            "GET",
            "/x",
            {"host": "example.com", "x-forwarded-proto": "https, http"},
        )
        response = await mw.dispatch(request, passthrough)
        # The client may have sent "https" itself; the proxy appended "http".
        assert response.status == 307

    async def test_no_host_falls_through(self):
        # Without a Host header we can't build a useful Location; pass through.
        mw = HttpsRedirectMiddleware()
        request = build_request("GET", "/x", {"x-forwarded-proto": "http"})
        response = await mw.dispatch(request, passthrough)
        assert response.status == 200


class TestTrustedProxy:
    @staticmethod
    async def _status(client_host: str | None, **options) -> int:
        request = build_request(
            "GET",
            "/x",
            {"host": "example.com", "x-forwarded-proto": "https"},
            client_host=client_host,
        )
        return (await https_redirect(**options)().dispatch(request, passthrough)).status

    @pytest.mark.parametrize(
        ("peer", "trusted"),
        [
            ("10.1.2.3", ["10.0.0.0/8"]),
            ("127.0.0.1", LOOPBACK_PROXIES),
            ("::1", LOOPBACK_PROXIES),
            ("::ffff:10.1.2.3", ["10.0.0.0/8"]),
            (None, "unix"),
            ("203.0.113.9", "*"),
        ],
    )
    async def test_trusted_peer_is_believed(self, peer, trusted):
        assert await self._status(peer, trusted_proxies=trusted) == 200

    @pytest.mark.parametrize("peer", ["192.168.1.1", "testclient", None])
    async def test_untrusted_peer_cannot_skip_the_redirect(self, peer):
        assert await self._status(peer, trusted_proxies=["10.0.0.0/8"]) == 307

    async def test_header_is_ignored_by_default_and_logged_once(self, caplog):
        mw = https_redirect()()
        for _ in range(2):
            request = build_request("GET", "/x", {"host": "example.com", "x-forwarded-proto": "https"})
            assert (await mw.dispatch(request, passthrough)).status == 307
        assert [r.name for r in caplog.records] == ["lauren.middlewares.https_redirect"]
        assert "redirect loop" in caplog.text

    def test_invalid_proxy_rejected(self):
        with pytest.raises(MiddlewareOptionError, match=r"proxy\.internal"):
            https_redirect(trusted_proxies=["proxy.internal"])


class TestLocation:
    @staticmethod
    async def _redirect(path: str, host: str = "example.com", query: bytes = b""):
        request = build_request("GET", path, {"host": host}, raw_query_string=query)
        return await https_redirect()().dispatch(request, passthrough)

    async def test_query_string_is_kept(self):
        response = await self._redirect("/search", query=b"q=a%20b&page=2")
        assert response.headers["location"] == "https://example.com/search?q=a%20b&page=2"

    async def test_decoded_path_is_encoded_again(self):
        # ASGI servers hand over the decoded path; "%0d%0a" must not split the header.
        response = await self._redirect("/a b/\r\nset-cookie: x/caf\u00e9")
        location = response.headers["location"]
        assert location == "https://example.com/a%20b/%0D%0Aset-cookie:%20x/caf%C3%A9"

    async def test_double_slash_path_stays_on_the_host(self):
        response = await self._redirect("//evil.com")
        assert response.headers["location"] == "https://example.com//evil.com"

    @pytest.mark.parametrize(
        ("host", "expected"),
        [
            ("example.com:80", "https://example.com/x"),
            ("example.com:8443", "https://example.com:8443/x"),
            ("[::1]:80", "https://[::1]/x"),
        ],
    )
    async def test_port(self, host, expected):
        assert (await self._redirect("/x", host)).headers["location"] == expected

    @pytest.mark.parametrize("host", ["user@evil.com", "evil.com/path", "a b", "[::1"])
    async def test_malformed_host_is_rejected(self, host):
        assert (await self._redirect("/x", host)).status == 400

"""Unit tests for security-headers middleware."""

from __future__ import annotations

import pytest
from lauren import Response

from lauren.middlewares import SecurityHeadersMiddleware, security_headers

from tests.middleware_helpers import build_request, call_next_returning, passthrough


class TestSecurityHeadersDefaults:
    async def test_default_class_sets_all_headers(self):
        mw = SecurityHeadersMiddleware()
        request = build_request("GET", "/x")
        response = await mw.dispatch(request, passthrough)

        assert "max-age" in response.headers["strict-transport-security"]
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["x-frame-options"] == "DENY"
        assert "strict-origin" in response.headers["referrer-policy"]
        assert "camera" in response.headers["permissions-policy"]
        assert response.headers["cross-origin-opener-policy"] == "same-origin"
        assert response.headers["cross-origin-resource-policy"] == "same-origin"
        # CSP is not set by default.
        assert response.headers.get("content-security-policy") is None


class TestSecurityHeadersConfiguration:
    async def test_disable_individual_header_with_none(self):
        mw = security_headers(hsts=None)()
        request = build_request("GET", "/x")
        response = await mw.dispatch(request, passthrough)
        assert response.headers.get("strict-transport-security") is None
        # Other defaults still present.
        assert response.headers["x-content-type-options"] == "nosniff"

    async def test_custom_csp(self):
        mw = security_headers(csp="default-src 'self'")()
        request = build_request("GET", "/x")
        response = await mw.dispatch(request, passthrough)
        assert response.headers["content-security-policy"] == "default-src 'self'"

    async def test_custom_frame_options(self):
        mw = security_headers(frame_options="SAMEORIGIN")()
        request = build_request("GET", "/x")
        response = await mw.dispatch(request, passthrough)
        assert response.headers["x-frame-options"] == "SAMEORIGIN"

    async def test_extra_headers_supported(self):
        mw = security_headers(extra={"x-custom": "v"})()
        request = build_request("GET", "/x")
        response = await mw.dispatch(request, passthrough)
        assert response.headers["x-custom"] == "v"


class TestSecurityHeadersDoNotOverrideHandler:
    async def test_handler_set_value_is_preserved(self):
        # Defense-in-depth: a handler that explicitly sets x-frame-options
        # to something else (e.g. SAMEORIGIN for an embedded iframe view)
        # must win.
        mw = SecurityHeadersMiddleware()
        cn = call_next_returning(Response.json({"ok": True}).with_header("x-frame-options", "SAMEORIGIN"))
        request = build_request("GET", "/x")
        response = await mw.dispatch(request, cn)
        assert response.headers["x-frame-options"] == "SAMEORIGIN"


class TestSecurityHeadersValidation:
    @pytest.mark.parametrize(
        "options",
        [
            {"csp": "default-src 'self'\r\nset-cookie: x"},
            {"hsts": "max-age=\u0661"},
            {"extra": {"bad name": "x"}},
            {"extra": {"": "x"}},
        ],
    )
    def test_unsendable_headers_fail_at_startup(self, options):
        with pytest.raises(ValueError, match="security_headers"):
            security_headers(**options)

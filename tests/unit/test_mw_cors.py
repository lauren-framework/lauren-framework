"""Unit tests for CORS middleware."""

from __future__ import annotations

import pytest
from lauren import Response
from lauren.types import Headers

from lauren.middlewares import CorsMiddleware, MiddlewareOptionError, cors

from tests.middleware_helpers import build_request, call_next_returning, passthrough

# ---------------------------------------------------------------------------
# Configuration / construction
# ---------------------------------------------------------------------------


class TestCorsConfiguration:
    def test_factory_returns_decorated_class(self):
        cls = cors()
        assert hasattr(cls, "dispatch")
        assert "__lauren_middleware__" in cls.__dict__
        assert "__lauren_injectable__" in cls.__dict__

    def test_default_class_is_usable(self):
        # CorsMiddleware is the no-config factory result.
        assert hasattr(CorsMiddleware, "dispatch")
        assert "__lauren_middleware__" in CorsMiddleware.__dict__

    def test_credentials_with_wildcard_origin_rejected(self):
        # Spec violation; reject at config time so users find the bug fast.
        with pytest.raises(ValueError, match="allow_credentials=True"):
            cors(allow_credentials=True)

    def test_credentials_with_explicit_origins_accepted(self):
        cls = cors(allow_credentials=True, allow_origins=["https://app.example.com"])
        assert cls is not None

    def test_credentials_with_regex_accepted(self):
        cls = cors(
            allow_credentials=True,
            allow_origin_regex=r"https://[^.]+\.example\.com",
        )
        assert cls is not None

    def test_config_stored_on_class(self):
        cls = cors(allow_origins=["https://a.com", "https://b.com"], max_age=900)
        assert cls._cors_config["allow_origins"] == ("https://a.com", "https://b.com")
        assert cls._cors_config["max_age"] == 900


# ---------------------------------------------------------------------------
# Pass-through behaviour
# ---------------------------------------------------------------------------


class TestCorsPassThrough:
    async def test_no_origin_header_passes_through(self):
        cls = cors()
        mw = cls()
        request = build_request("GET", "/x")
        response = await mw.dispatch(request, passthrough)
        # No Origin in request → no CORS headers in response.
        assert "access-control-allow-origin" not in response.headers
        assert response.status == 200

    async def test_disallowed_origin_passes_through_without_cors_headers(self):
        cls = cors(allow_origins=["https://allowed.com"])
        mw = cls()
        request = build_request("GET", "/x", {"origin": "https://evil.com"})
        response = await mw.dispatch(request, passthrough)
        # Origin not echoed back → browser will reject.
        assert "access-control-allow-origin" not in response.headers


# ---------------------------------------------------------------------------
# Simple / actual requests
# ---------------------------------------------------------------------------


class TestCorsActualRequest:
    async def test_wildcard_origin_echoes_star(self):
        mw = cors()()
        request = build_request("GET", "/x", {"origin": "https://anywhere.com"})
        response = await mw.dispatch(request, passthrough)
        assert response.headers["access-control-allow-origin"] == "*"

    async def test_explicit_origin_match_echoes_origin(self):
        mw = cors(allow_origins=["https://a.com", "https://b.com"])()
        request = build_request("GET", "/x", {"origin": "https://b.com"})
        response = await mw.dispatch(request, passthrough)
        assert response.headers["access-control-allow-origin"] == "https://b.com"

    async def test_regex_origin_match(self):
        mw = cors(allow_origin_regex=r"https://[a-z]+\.example\.com")()
        request = build_request("GET", "/x", {"origin": "https://api.example.com"})
        response = await mw.dispatch(request, passthrough)
        assert response.headers["access-control-allow-origin"] == "https://api.example.com"

    async def test_credentials_echo_specific_origin(self):
        mw = cors(allow_origins=["https://app.example.com"], allow_credentials=True)()
        request = build_request("GET", "/x", {"origin": "https://app.example.com"})
        response = await mw.dispatch(request, passthrough)
        assert response.headers["access-control-allow-origin"] == "https://app.example.com"
        assert response.headers["access-control-allow-credentials"] == "true"

    async def test_expose_headers(self):
        mw = cors(expose_headers=["x-trace-id", "x-rate-limit"])()
        request = build_request("GET", "/x", {"origin": "https://x.com"})
        response = await mw.dispatch(request, passthrough)
        assert response.headers["access-control-expose-headers"] == "x-trace-id, x-rate-limit"

    async def test_vary_header_added(self):
        mw = cors()()
        request = build_request("GET", "/x", {"origin": "https://x.com"})
        response = await mw.dispatch(request, passthrough)
        assert "Origin" in response.headers["vary"]

    async def test_existing_vary_header_preserved(self):
        mw = cors()()
        # Build a response whose Vary already mentions Accept-Encoding.
        existing = Response.json({"ok": True}).with_header("vary", "Accept-Encoding")

        async def cn(req):
            return existing

        request = build_request("GET", "/x", {"origin": "https://x.com"})
        response = await mw.dispatch(request, cn)
        # Both should be there.
        assert "Accept-Encoding" in response.headers["vary"]
        assert "Origin" in response.headers["vary"]


# ---------------------------------------------------------------------------
# Preflight requests
# ---------------------------------------------------------------------------


class TestCorsPreflight:
    async def test_preflight_short_circuits_with_204(self):
        mw = cors(allow_methods=["GET", "POST"])()
        request = build_request(
            "OPTIONS",
            "/x",
            {
                "origin": "https://x.com",
                "access-control-request-method": "POST",
            },
        )

        called = False

        async def should_not_be_called(req):
            nonlocal called
            called = True
            return Response.json({"ok": True})

        response = await mw.dispatch(request, should_not_be_called)
        assert response.status == 204
        assert not called

    async def test_preflight_emits_allow_methods(self):
        mw = cors(allow_methods=["GET", "POST"])()
        request = build_request(
            "OPTIONS",
            "/x",
            {
                "origin": "https://x.com",
                "access-control-request-method": "POST",
            },
        )
        response = await mw.dispatch(request, passthrough)
        assert "access-control-allow-methods" in response.headers
        methods = response.headers["access-control-allow-methods"]
        assert "GET" in methods and "POST" in methods

    async def test_preflight_emits_max_age(self):
        mw = cors(max_age=1234)()
        request = build_request(
            "OPTIONS",
            "/x",
            {
                "origin": "https://x.com",
                "access-control-request-method": "GET",
            },
        )
        response = await mw.dispatch(request, passthrough)
        assert response.headers["access-control-max-age"] == "1234"

    async def test_preflight_method_not_allowed_returns_204_without_cors(self):
        mw = cors(allow_methods=["GET"])()
        request = build_request(
            "OPTIONS",
            "/x",
            {
                "origin": "https://x.com",
                "access-control-request-method": "DELETE",
            },
        )
        response = await mw.dispatch(request, passthrough)
        # 204 with no CORS headers → browser rejects (fail-closed).
        assert response.status == 204
        assert "access-control-allow-origin" not in response.headers

    async def test_preflight_wildcard_headers_emits_star(self):
        mw = cors(allow_headers=["*"])()
        request = build_request(
            "OPTIONS",
            "/x",
            {
                "origin": "https://x.com",
                "access-control-request-method": "GET",
            },
        )
        response = await mw.dispatch(request, passthrough)
        assert response.headers.get("access-control-allow-headers") == "*"

    async def test_preflight_explicit_headers(self):
        mw = cors(allow_headers=["authorization", "content-type"])()
        request = build_request(
            "OPTIONS",
            "/x",
            {
                "origin": "https://x.com",
                "access-control-request-method": "POST",
            },
        )
        response = await mw.dispatch(request, passthrough)
        h = response.headers["access-control-allow-headers"]
        assert "authorization" in h
        assert "content-type" in h

    async def test_preflight_with_credentials_echoes_request_origin(self):
        mw = cors(allow_origins=["https://app.example.com"], allow_credentials=True)()
        request = build_request(
            "OPTIONS",
            "/x",
            {
                "origin": "https://app.example.com",
                "access-control-request-method": "POST",
            },
        )
        response = await mw.dispatch(request, passthrough)
        assert response.headers["access-control-allow-origin"] == "https://app.example.com"
        assert response.headers["access-control-allow-credentials"] == "true"

    async def test_options_without_request_method_is_not_a_preflight(self):
        # An OPTIONS request without Access-Control-Request-Method is just an
        # OPTIONS, not a preflight — must call through.
        mw = cors()()
        request = build_request("OPTIONS", "/x", {"origin": "https://x.com"})

        called = False

        async def cn(req):
            nonlocal called
            called = True
            return Response.json({"ok": True})

        await mw.dispatch(request, cn)
        assert called


class TestCorsRegexDoesNotImplyWildcard:
    """A pattern alone used to leave ``allow_origins`` at ``*``, allowing every origin."""

    @pytest.mark.parametrize("credentials", [False, True])
    @pytest.mark.parametrize("method", ["GET", "OPTIONS"])
    async def test_other_origins_are_rejected(self, credentials, method):
        mw = cors(allow_origin_regex=r"https://[a-z]+\.example\.com", allow_credentials=credentials)()
        request = build_request(
            method,
            "/x",
            {"origin": "https://evil.com", "access-control-request-method": "GET"},
        )
        response = await mw.dispatch(request, passthrough)
        assert "access-control-allow-origin" not in response.headers
        assert "access-control-allow-credentials" not in response.headers

    async def test_the_pattern_must_match_the_whole_origin(self):
        mw = cors(allow_origin_regex=r"https://[a-z]+\.example\.com")()
        for origin in ("https://a.example.com.evil.com", "https://evil.com/https://a.example.com"):
            response = await mw.dispatch(build_request("GET", "/", {"origin": origin}), passthrough)
            assert "access-control-allow-origin" not in response.headers

    def test_explicit_wildcard_with_credentials_is_rejected_despite_a_pattern(self):
        with pytest.raises(MiddlewareOptionError, match="allow_credentials=True"):
            cors(allow_origins=["*"], allow_origin_regex="https://a", allow_credentials=True)


class TestCorsOptions:
    async def test_single_string_and_untidy_origin(self):
        mw = cors(allow_origins="HTTPS://App.example.com/")()
        request = build_request("GET", "/", {"origin": "https://app.example.com"})
        response = await mw.dispatch(request, passthrough)
        assert response.headers["access-control-allow-origin"] == "https://app.example.com"

    async def test_wildcard_method(self):
        mw = cors(allow_methods="*")()
        request = build_request(
            "OPTIONS", "/", {"origin": "https://x.com", "access-control-request-method": "PURGE"}
        )
        response = await mw.dispatch(request, passthrough)
        assert response.headers["access-control-allow-methods"] == "PURGE"

    @pytest.mark.parametrize("requested", ["x-custom, authorization", None])
    async def test_wildcard_headers_with_credentials_echo_the_request(self, requested):
        mw = cors(allow_origins="https://x.com", allow_credentials=True)()
        headers = {"origin": "https://x.com", "access-control-request-method": "GET"}
        if requested:
            headers["access-control-request-headers"] = requested
        response = await mw.dispatch(build_request("OPTIONS", "/", headers), passthrough)
        assert response.headers.get("access-control-allow-headers") == requested


class TestCorsVary:
    @pytest.mark.parametrize("headers", [{}, {"origin": "https://evil.com"}])
    async def test_vary_is_sent_when_no_cors_headers_are(self, headers):
        # Otherwise a cache serves this copy to an allowed origin, and the browser rejects it.
        mw = cors(allow_origins=["https://a.com"])()
        response = await mw.dispatch(build_request("GET", "/", headers), passthrough)
        assert response.headers["vary"] == "Origin"

    async def test_no_vary_without_origin_when_every_origin_gets_the_same(self):
        response = await cors()().dispatch(build_request("GET", "/"), passthrough)
        assert "vary" not in response.headers

    async def test_preflight_varies_on_what_it_depends_on(self):
        mw = cors(allow_origins=["https://a.com"], allow_methods=["GET"])()
        for method in ("GET", "DELETE"):
            request = build_request(
                "OPTIONS", "/", {"origin": "https://a.com", "access-control-request-method": method}
            )
            vary = (await mw.dispatch(request, passthrough)).headers["vary"]
            assert vary == ("Origin, Access-Control-Request-Method, Access-Control-Request-Headers")

    async def test_repeated_vary_headers_are_all_kept(self):
        repeated = Response(b"", headers=Headers([("vary", "Accept"), ("vary", "Cookie, origin")]))
        request = build_request("GET", "/", {"origin": "https://a.com"})
        response = await cors()().dispatch(request, call_next_returning(repeated))
        assert ", ".join(response.headers.getall("vary")) == "Accept, Cookie, origin"

    async def test_vary_star_is_left_alone(self):
        star = Response(b"").with_header("vary", "*")
        request = build_request("GET", "/", {"origin": "https://a.com"})
        response = await cors()().dispatch(request, call_next_returning(star))
        assert response.headers["vary"] == "*"

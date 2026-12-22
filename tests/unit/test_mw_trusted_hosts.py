"""Unit tests for trusted-hosts middleware."""

from __future__ import annotations

import json

import pytest

from lauren.middlewares import TrustedHostsMiddleware, trusted_hosts

from tests.middleware_helpers import build_request, passthrough


class TestTrustedHostsConfiguration:
    def test_requires_at_least_one_host(self):
        with pytest.raises(ValueError, match="at least one"):
            trusted_hosts(allowed_hosts=[])


class TestTrustedHostsExactMatch:
    async def test_exact_match_allowed(self):
        mw = trusted_hosts(allowed_hosts=["example.com"])()
        request = build_request("GET", "/x", {"host": "example.com"})
        response = await mw.dispatch(request, passthrough)
        assert response.status == 200

    async def test_with_port_stripped(self):
        mw = trusted_hosts(allowed_hosts=["example.com"])()
        request = build_request("GET", "/x", {"host": "example.com:8080"})
        response = await mw.dispatch(request, passthrough)
        assert response.status == 200

    async def test_unmatched_host_returns_400(self):
        mw = trusted_hosts(allowed_hosts=["example.com"])()
        request = build_request("GET", "/x", {"host": "evil.com"})
        response = await mw.dispatch(request, passthrough)
        assert response.status == 400
        body = json.loads(response.body)
        assert body["error"]["code"] == "untrusted_host"

    async def test_missing_host_returns_400(self):
        mw = trusted_hosts(allowed_hosts=["example.com"])()
        request = build_request("GET", "/x")
        response = await mw.dispatch(request, passthrough)
        assert response.status == 400
        body = json.loads(response.body)
        assert body["error"]["code"] == "missing_host_header"

    async def test_case_insensitive(self):
        mw = trusted_hosts(allowed_hosts=["EXAMPLE.com"])()
        request = build_request("GET", "/x", {"host": "Example.COM"})
        response = await mw.dispatch(request, passthrough)
        assert response.status == 200


class TestTrustedHostsWildcard:
    async def test_subdomain_wildcard(self):
        mw = trusted_hosts(allowed_hosts=["*.example.com"])()
        for host in ("api.example.com", "deep.api.example.com"):
            request = build_request("GET", "/x", {"host": host})
            response = await mw.dispatch(request, passthrough)
            assert response.status == 200, f"{host} should match"

    async def test_subdomain_wildcard_does_not_match_apex(self):
        # *.example.com does NOT match example.com (matches NestJS / Starlette).
        mw = trusted_hosts(allowed_hosts=["*.example.com"])()
        request = build_request("GET", "/x", {"host": "example.com"})
        response = await mw.dispatch(request, passthrough)
        assert response.status == 400

    async def test_apex_can_be_added_alongside_wildcard(self):
        mw = trusted_hosts(allowed_hosts=["example.com", "*.example.com"])()
        for host in ("example.com", "api.example.com"):
            request = build_request("GET", "/x", {"host": host})
            response = await mw.dispatch(request, passthrough)
            assert response.status == 200

    async def test_full_wildcard_matches_anything(self):
        with pytest.warns(UserWarning, match="disables"):
            mw = trusted_hosts(allowed_hosts=["*"])()
        for host in ("example.com", "anything.tld", "192.0.2.1"):
            request = build_request("GET", "/x", {"host": host})
            response = await mw.dispatch(request, passthrough)
            assert response.status == 200


class TestTrustedHostsIPv6:
    async def test_ipv6_host_supported(self):
        mw = trusted_hosts(allowed_hosts=["[::1]"])()
        request = build_request("GET", "/x", {"host": "[::1]:8080"})
        response = await mw.dispatch(request, passthrough)
        assert response.status == 200


class TestWildcardWarning:
    def test_explicit_host_does_not_warn(self):
        trusted_hosts(allowed_hosts=["example.com"])  # warnings are errors in this suite

    def test_wildcard_among_others_warns_too(self):
        with pytest.warns(UserWarning, match="disables"):
            trusted_hosts(allowed_hosts=["example.com", "*"])

    async def test_default_class_warns_when_used_and_says_so(self):
        with pytest.warns(UserWarning, match="disables"):
            mw = TrustedHostsMiddleware()
        assert "NO protection" in (TrustedHostsMiddleware.__doc__ or "")
        request = build_request("GET", "/x", {"host": "anything.tld"})
        assert (await mw.dispatch(request, passthrough)).status == 200


class TestTrustedHostsEdgeCases:
    @pytest.mark.parametrize(
        "host",
        [
            "example.com.evil.com",
            "evilexample.com",
            "example.com@evil.com",
            "example.com/x",
            ".example.com",
        ],
    )
    async def test_lookalikes_are_rejected(self, host):
        mw = trusted_hosts(allowed_hosts=["example.com", "*.example.com"])()
        response = await mw.dispatch(build_request("GET", "/x", {"host": host}), passthrough)
        assert response.status == 400

    async def test_trailing_dot_is_the_same_host(self):
        mw = trusted_hosts(allowed_hosts="example.com")()
        request = build_request("GET", "/x", {"host": "example.com."})
        assert (await mw.dispatch(request, passthrough)).status == 200

    async def test_server_address_does_not_stand_in_for_a_refused_host(self):
        # Lauren answers request.host with the server's address when it refuses the header.
        mw = trusted_hosts(allowed_hosts=["testserver"])()
        request = build_request("GET", "/x", {"host": "evil..com"})
        assert (await mw.dispatch(request, passthrough)).status == 400

    @pytest.mark.parametrize(
        "pattern", ["example.com:8000", "https://example.com", "a.*.com", "*.", "", "exa*"]
    )
    def test_pattern_that_can_never_match_is_rejected(self, pattern):
        with pytest.raises(ValueError, match="never match"):
            trusted_hosts(allowed_hosts=[pattern])


class TestWwwRedirect:
    async def test_keeps_port_path_and_query(self):
        mw = trusted_hosts(allowed_hosts=["example.com"], www_redirect=True)()
        request = build_request("GET", "/a b", {"host": "www.example.com:8080"}, raw_query_string=b"q=1")
        response = await mw.dispatch(request, passthrough)
        assert response.status == 301
        assert response.headers["location"] == "//example.com:8080/a%20b?q=1"

    async def test_only_to_an_allowed_host(self):
        mw = trusted_hosts(allowed_hosts=["example.com"], www_redirect=True)()
        request = build_request("GET", "/", {"host": "www.evil.com"})
        assert (await mw.dispatch(request, passthrough)).status == 400

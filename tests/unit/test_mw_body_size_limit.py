"""Unit tests for body-size-limit middleware."""

from __future__ import annotations

import json

import pytest
from lauren import Response

from lauren.middlewares import BodySizeLimitMiddleware, body_size_limit

from tests.middleware_helpers import build_request, passthrough


class TestBodySizeLimitConfiguration:
    def test_max_bytes_must_be_positive(self):
        with pytest.raises(ValueError, match="max_bytes"):
            body_size_limit(max_bytes=0)


class TestBodySizeLimitDispatch:
    async def test_under_limit_passes(self):
        mw = body_size_limit(max_bytes=1000)()
        request = build_request("POST", "/x", {"content-length": "500", "content-type": "application/json"})
        response = await mw.dispatch(request, passthrough)
        assert response.status == 200

    async def test_at_exactly_limit_passes(self):
        mw = body_size_limit(max_bytes=1000)()
        request = build_request("POST", "/x", {"content-length": "1000", "content-type": "application/json"})
        response = await mw.dispatch(request, passthrough)
        assert response.status == 200

    async def test_over_limit_returns_413(self):
        mw = body_size_limit(max_bytes=1000)()
        request = build_request("POST", "/x", {"content-length": "2000", "content-type": "application/json"})
        response = await mw.dispatch(request, passthrough)
        assert response.status == 413
        body = json.loads(response.body)
        assert body["error"]["code"] == "request_body_too_large"
        assert body["error"]["detail"]["limit"] == 1000
        assert body["error"]["detail"]["declared"] == 2000

    async def test_get_passthrough(self):
        # GET requests are not validated.
        mw = body_size_limit(max_bytes=10)()
        request = build_request("GET", "/x", {"content-length": "9999"})
        response = await mw.dispatch(request, passthrough)
        assert response.status == 200

    async def test_invalid_content_length_returns_400(self):
        mw = body_size_limit(max_bytes=1000)()
        request = build_request("POST", "/x", {"content-length": "not-a-number"})
        response = await mw.dispatch(request, passthrough)
        assert response.status == 400
        body = json.loads(response.body)
        assert body["error"]["code"] == "invalid_content_length"

    async def test_missing_content_length_falls_through(self):
        # Chunked / unknown — let the framework handle it.
        mw = body_size_limit(max_bytes=1000)()
        request = build_request("POST", "/x")
        response = await mw.dispatch(request, passthrough)
        assert response.status == 200

    async def test_custom_methods(self):
        mw = body_size_limit(max_bytes=10, methods_with_body=("DELETE",))()
        # POST is now NOT validated:
        post_req = build_request("POST", "/x", {"content-length": "999"})
        post_resp = await mw.dispatch(post_req, passthrough)
        assert post_resp.status == 200

        # DELETE is:
        del_req = build_request("DELETE", "/x", {"content-length": "999"})
        del_resp = await mw.dispatch(del_req, passthrough)
        assert del_resp.status == 413


class TestBodySizeLimitDefault:
    async def test_default_class_has_1mib_limit(self):
        mw = BodySizeLimitMiddleware()
        request = build_request("POST", "/x", {"content-length": str(2 * 1024 * 1024)})
        response = await mw.dispatch(request, passthrough)
        assert response.status == 413


class TestBodySizeLimitUndeclared:
    @staticmethod
    async def _read(request) -> Response:
        return Response.json({"size": len(await request.body())})

    async def test_over_the_limit(self):
        request = build_request("POST", "/x", body_chunks=[b"x" * 6, b"x" * 6])
        response = await body_size_limit(max_bytes=10)().dispatch(request, self._read)
        assert response.status == 413
        assert json.loads(response.body)["error"]["detail"] == {"limit": 10}

    async def test_at_the_limit(self):
        request = build_request("POST", "/x", body_chunks=[b"x" * 6, b"x" * 4])
        response = await body_size_limit(max_bytes=10)().dispatch(request, self._read)
        assert json.loads(response.body) == {"size": 10}

    async def test_a_low_content_length_does_not_help(self):
        request = build_request("POST", "/x", {"content-length": "1"}, body_chunks=[b"x" * 6, b"x" * 6])
        response = await body_size_limit(max_bytes=10)().dispatch(request, self._read)
        assert response.status == 413

    async def test_nothing_is_read_unless_the_application_reads(self):
        request = build_request("POST", "/x", body_chunks=[b"x" * 100])
        response = await body_size_limit(max_bytes=10)().dispatch(request, passthrough)
        assert response.status == 200

    async def test_other_methods_are_not_inspected(self):
        request = build_request("GET", "/x", body_chunks=[b"x" * 100])
        response = await body_size_limit(max_bytes=10)().dispatch(request, self._read)
        assert response.status == 200

    @pytest.mark.parametrize(("size", "status"), [(10, 200), (11, 413)])
    async def test_a_body_an_outer_middleware_already_read(self, size, status):
        request = build_request("POST", "/x", body_chunks=[b"x" * size])
        await request.body()
        response = await body_size_limit(max_bytes=10)().dispatch(request, self._read)
        assert response.status == status


class TestContentLengthSyntax:
    @pytest.mark.parametrize("value", ["-1", "+5", "1_0", "\u0665", "", "5, 5"])
    async def test_only_ascii_digits_are_accepted(self, value):
        request = build_request("POST", "/x", {"content-length": value})
        response = await body_size_limit(max_bytes=10)().dispatch(request, passthrough)
        assert response.status == 400

    async def test_absurdly_long_number_is_too_large(self):
        request = build_request("POST", "/x", {"content-length": "9" * 5000})
        response = await body_size_limit(max_bytes=10)().dispatch(request, passthrough)
        assert response.status == 413

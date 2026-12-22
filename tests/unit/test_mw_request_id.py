"""Unit tests for request-id middleware."""

from __future__ import annotations

import re

import pytest
from lauren import Response

from lauren.middlewares import RequestIdMiddleware, request_id

from tests.middleware_helpers import build_request, call_next_returning, passthrough

_UUID_HEX = re.compile(r"^[0-9a-f]{32}$")


class TestRequestIdGeneration:
    async def test_generates_id_when_header_absent(self):
        mw = RequestIdMiddleware()
        request = build_request("GET", "/x")
        response = await mw.dispatch(request, passthrough)
        assert _UUID_HEX.match(response.headers["x-request-id"])

    async def test_id_stored_on_request_state(self):
        mw = RequestIdMiddleware()
        request = build_request("GET", "/x")
        captured = {}

        async def cn(req):
            captured["rid"] = req.state.get("request_id")
            return Response.json({"ok": True})

        response = await mw.dispatch(request, cn)
        assert captured["rid"] is not None
        assert response.headers["x-request-id"] == captured["rid"]


class TestRequestIdPropagation:
    async def test_inbound_id_is_propagated(self):
        mw = RequestIdMiddleware()
        rid = "abcdef0123456789"
        request = build_request("GET", "/x", {"x-request-id": rid})
        response = await mw.dispatch(request, passthrough)
        assert response.headers["x-request-id"] == rid

    async def test_trust_inbound_false_always_mints_new(self):
        mw = request_id(trust_inbound=False)()
        rid = "client-supplied-id"
        request = build_request("GET", "/x", {"x-request-id": rid})
        response = await mw.dispatch(request, passthrough)
        assert response.headers["x-request-id"] != rid
        assert _UUID_HEX.match(response.headers["x-request-id"])


class TestRequestIdConfiguration:
    async def test_custom_header_name(self):
        mw = request_id(header_name="X-Trace-Id")()
        request = build_request("GET", "/x", {"x-trace-id": "abc"})
        response = await mw.dispatch(request, passthrough)
        assert response.headers.get("x-trace-id") == "abc"
        assert response.headers.get("x-request-id") is None

    async def test_custom_state_attr(self):
        mw = request_id(state_attr="trace_id")()
        request = build_request("GET", "/x")
        captured = {}

        async def cn(req):
            captured["trace"] = req.state.get("trace_id")
            captured["default"] = req.state.get("request_id")
            return Response.json({"ok": True})

        await mw.dispatch(request, cn)
        assert captured["trace"] is not None
        assert captured["default"] is None

    async def test_custom_generator(self):
        mw = request_id(generator=lambda: "fixed-id")()
        request = build_request("GET", "/x")
        response = await mw.dispatch(request, passthrough)
        assert response.headers["x-request-id"] == "fixed-id"


class TestRequestIdDoesNotOverrideHandler:
    async def test_handler_set_id_wins(self):
        mw = RequestIdMiddleware()
        cn = call_next_returning(Response.json({"ok": True}).with_header("x-request-id", "handler-id"))
        request = build_request("GET", "/x")
        response = await mw.dispatch(request, cn)
        assert response.headers["x-request-id"] == "handler-id"


class TestInboundIdIsChecked:
    @pytest.mark.parametrize(
        "rid",
        ["a" * 200, "Root=1-67891233-abcdef;Parent=53995c3f", "req_01HX+/=.:~|,@", "f47ac10b-58cc"],
    )
    async def test_well_formed(self, rid):
        request = build_request("GET", "/x", {"x-request-id": rid})
        response = await RequestIdMiddleware().dispatch(request, passthrough)
        assert response.headers["x-request-id"] == rid

    @pytest.mark.parametrize("rid", ["a" * 201, "a b", "<script>", 'a"b', "a\nb", "caf\u00e9", ""])
    async def test_anything_else_is_replaced(self, rid):
        request = build_request("GET", "/x", {"x-request-id": rid})
        response = await RequestIdMiddleware().dispatch(request, passthrough)
        assert _UUID_HEX.match(response.headers["x-request-id"])

    def test_async_generator_function_is_rejected(self):
        async def generate() -> str:
            return "id"

        with pytest.raises(ValueError, match="generator"):
            request_id(generator=generate)

    def test_empty_header_name_is_rejected(self):
        with pytest.raises(ValueError, match="header_name"):
            request_id(header_name="")

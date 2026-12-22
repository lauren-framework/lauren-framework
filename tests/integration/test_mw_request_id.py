"""End-to-end request-id tests through the Lauren TestClient."""

from __future__ import annotations

import re

from lauren import LaurenFactory, Request, controller, get, module
from lauren.testing import TestClient

from lauren.middlewares import request_id


@controller("")
class Api:
    @get("/whoami")
    async def whoami(self, request: Request) -> dict:
        # Read the ID set by the middleware.
        return {"rid": request.state.get("request_id")}


def _build(*global_middleware) -> TestClient:
    @module(controllers=[Api])
    class App:
        pass

    return TestClient(LaurenFactory.create(App, global_middlewares=list(global_middleware)))


class TestRequestIdIntegration:
    def test_id_set_on_state_and_echoed_in_response(self):
        c = _build(request_id())
        r = c.get("/whoami")
        rid = r.json()["rid"]
        assert re.match(r"^[0-9a-f]{32}$", rid)
        assert r.header("x-request-id") == rid

    def test_inbound_id_propagated(self):
        c = _build(request_id())
        r = c.get("/whoami", headers={"x-request-id": "abcdef0123456789"})
        assert r.json()["rid"] == "abcdef0123456789"
        assert r.header("x-request-id") == "abcdef0123456789"

    def test_trust_inbound_false_always_mints_new(self):
        c = _build(request_id(trust_inbound=False))
        r = c.get("/whoami", headers={"x-request-id": "client-supplied"})
        assert r.json()["rid"] != "client-supplied"
        assert r.header("x-request-id") != "client-supplied"

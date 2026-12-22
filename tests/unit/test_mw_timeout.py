"""Unit tests for timeout middleware."""

from __future__ import annotations

import asyncio
import contextvars
import json

import pytest
from lauren import Response

from lauren.middlewares import TimeoutMiddleware, timeout

from tests.middleware_helpers import build_request, passthrough


class TestTimeoutConfiguration:
    def test_seconds_must_be_positive(self):
        with pytest.raises(ValueError, match="seconds"):
            timeout(seconds=0)
        with pytest.raises(ValueError, match="seconds"):
            timeout(seconds=-1)


class TestTimeoutDispatch:
    async def test_fast_handler_passes_through(self):
        mw = timeout(seconds=1.0)()
        request = build_request("GET", "/x")
        response = await mw.dispatch(request, passthrough)
        assert response.status == 200

    async def test_slow_handler_returns_504(self):
        mw = timeout(seconds=0.05)()

        async def slow(req):
            await asyncio.sleep(0.5)
            return Response.json({"ok": True})

        request = build_request("GET", "/x")
        response = await mw.dispatch(request, slow)
        assert response.status == 504
        body = json.loads(response.body)
        assert body["error"]["code"] == "request_timeout"
        assert body["error"]["detail"]["timeout_seconds"] == 0.05

    async def test_handler_finishing_just_in_time(self):
        mw = timeout(seconds=0.5)()

        async def finishes(req):
            await asyncio.sleep(0.05)
            return Response.json({"ok": True})

        request = build_request("GET", "/x")
        response = await mw.dispatch(request, finishes)
        assert response.status == 200

    async def test_handler_exception_propagates(self):
        # A handler raising before the timeout should raise out of the middleware,
        # so other layers (exception handlers) can do their thing.
        mw = timeout(seconds=1.0)()

        async def boom(req):
            raise ValueError("explode")

        request = build_request("GET", "/x")
        with pytest.raises(ValueError, match="explode"):
            await mw.dispatch(request, boom)

    async def test_default_class_thirty_seconds(self):
        # Sanity check on the default class — fast handler passes.
        mw = TimeoutMiddleware()
        request = build_request("GET", "/x")
        response = await mw.dispatch(request, passthrough)
        assert response.status == 200

    @pytest.mark.parametrize("seconds", [float("nan"), float("inf")])
    def test_seconds_must_be_finite(self, seconds):
        with pytest.raises(ValueError, match="seconds"):
            timeout(seconds=seconds)

    async def test_the_application_s_own_timeout_error_is_not_a_504(self):
        async def upstream_timed_out(req):
            raise TimeoutError("database")

        with pytest.raises(TimeoutError, match="database"):
            await timeout(seconds=5)().dispatch(build_request(), upstream_timed_out)

    async def test_handler_is_cancelled_and_cleans_up_before_the_504(self):
        events = []

        async def slow(req):
            try:
                await asyncio.sleep(10)
            finally:
                events.append("released")

        response = await timeout(seconds=0.01)().dispatch(build_request(), slow)
        assert (response.status, events) == (504, ["released"])

    async def test_outer_cancellation_is_not_swallowed(self):
        async def slow(req):
            await asyncio.sleep(10)

        task = asyncio.create_task(timeout(seconds=5)().dispatch(build_request(), slow))
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    async def test_context_variables_set_downstream_stay_visible(self):
        # asyncio.wait_for ran the chain in a new task (Python 3.11), which lost them.
        user = contextvars.ContextVar("user", default="nobody")

        async def handler(req):
            user.set("ada")
            return Response.json({})

        await timeout(seconds=5)().dispatch(build_request(), handler)
        assert user.get() == "ada"

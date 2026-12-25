"""Per-route / controller / app time budgets (``timeout=``) and the injectable ``Deadline`` (F32)."""

from __future__ import annotations

import asyncio
import math
import threading
from typing import Any, AsyncIterator

import anyio
import anyio.from_thread
import pytest

from lauren import (
    Deadline,
    EventStream,
    Json,
    Lauren,
    LaurenFactory,
    Request,
    RequestComplete,
    Response,
    controller,
    exception_handler,
    get,
    middleware,
    module,
    post,
    use_guards,
    use_interceptors,
)
from lauren.exceptions import RequestTimeoutError
from lauren.logging import InMemoryLogger, LogLevel
from lauren.testing import TestClient
from lauren.types import ExecutionContext


def build(*controllers: type, **options: Any) -> Any:
    @module(controllers=list(controllers))
    class AppModule:
        pass

    return LaurenFactory.create(AppModule, **options)


# ---------------------------------------------------------------------------
# The 504
# ---------------------------------------------------------------------------


def test_route_timeout_answers_504_request_timeout_and_cancels_the_handler() -> None:
    seen: list[str] = []

    @controller("/t")
    class Slow:
        @get("/slow", timeout=0.05)
        async def slow(self) -> dict:
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                seen.append("cancelled")
                raise
            return {}

    with TestClient(build(Slow)) as client:
        response = client.get("/t/slow")
    assert response.status_code == 504
    error = response.json()["error"]
    assert error["code"] == "request_timeout"
    assert error["detail"] == {"timeout": 0.05}
    assert seen == ["cancelled"]


def test_timeout_goes_through_the_error_pipeline_so_a_handler_can_remap_it() -> None:
    @exception_handler(RequestTimeoutError)
    class Remap:
        async def catch(self, exc: Exception, request: Request) -> Response:
            return Response.json({"busy": True}, status=503)

    @controller("/t")
    class Slow:
        @get("/slow", timeout=0.02)
        async def slow(self) -> dict:
            await asyncio.sleep(30)
            return {}

    app = build(Slow, global_exception_handlers=[Remap])
    with TestClient(app) as client:
        response = client.get("/t/slow")
    assert (response.status_code, response.json()) == (503, {"busy": True})


def test_timeout_renders_as_problem_details_too() -> None:
    @controller("/t")
    class Slow:
        @get("/slow", timeout=0.02)
        async def slow(self) -> dict:
            await asyncio.sleep(30)
            return {}

    with TestClient(build(Slow, error_format="rfc9457")) as client:
        response = client.get("/t/slow")
    assert response.status_code == 504
    assert response.headers["content-type"].startswith("application/problem+json")
    assert response.json()["status"] == 504


def test_request_complete_reports_the_504_with_its_error() -> None:
    @controller("/t")
    class Slow:
        @get("/slow", timeout=0.02)
        async def slow(self) -> dict:
            await asyncio.sleep(30)
            return {}

    app = build(Slow)
    seen: list[RequestComplete] = []

    @app.signals.on(RequestComplete)
    def _record(event: RequestComplete) -> None:
        seen.append(event)

    with TestClient(app) as client:
        client.get("/t/slow")
    (event,) = seen
    assert event.status == 504
    assert isinstance(event.error, RequestTimeoutError)
    assert event.client_disconnected is False


def test_a_global_middleware_sees_the_504_response_of_the_inner_stage() -> None:
    statuses: list[int] = []

    @middleware()
    class Spy:
        async def dispatch(self, request: Request, call_next: Any) -> Response:
            response = await call_next(request)
            statuses.append(response.status)
            return response

    @controller("/t")
    class Slow:
        @get("/slow", timeout=0.02)
        async def slow(self) -> dict:
            await asyncio.sleep(30)
            return {}

    with TestClient(build(Slow, global_middlewares=[Spy])) as client:
        assert client.get("/t/slow").status_code == 504
    assert statuses == [504]


# ---------------------------------------------------------------------------
# Levels and opt-out
# ---------------------------------------------------------------------------


def test_controller_timeout_applies_to_its_routes_and_a_route_can_override_it() -> None:
    @controller("/t", timeout=0.02)
    class Budgeted:
        @get("/inherits")
        async def inherits(self) -> dict:
            await asyncio.sleep(30)
            return {}

        @get("/roomy", timeout=30)
        async def roomy(self) -> dict:
            await asyncio.sleep(0.05)
            return {"ok": True}

        @get("/free", timeout=None)
        async def free(self) -> dict:
            await asyncio.sleep(0.05)
            return {"ok": True}

    with TestClient(build(Budgeted)) as client:
        assert client.get("/t/inherits").status_code == 504
        assert client.get("/t/roomy").json() == {"ok": True}
        assert client.get("/t/free").json() == {"ok": True}


def test_default_timeout_applies_everywhere_and_none_opts_out() -> None:
    @controller("/t")
    class Plain:
        @get("/slow")
        async def slow(self) -> dict:
            await asyncio.sleep(30)
            return {}

        @get("/export", timeout=None)
        async def export(self) -> dict:
            await asyncio.sleep(0.05)
            return {"ok": True}

    with TestClient(build(Plain, default_timeout=0.02)) as client:
        assert client.get("/t/slow").status_code == 504
        assert client.get("/t/export").status_code == 200


def test_the_deadline_covers_guards_and_interceptors_not_just_the_handler() -> None:
    class SlowGuard:
        async def can_activate(self, context: ExecutionContext) -> bool:
            await asyncio.sleep(30)
            return True

    class SlowInterceptor:
        async def intercept(self, context: ExecutionContext, call_handler: Any) -> Any:
            await asyncio.sleep(30)
            return await call_handler.handle()

    @controller("/t")
    class Guarded:
        @get("/g", timeout=0.02)
        @use_guards(SlowGuard)
        async def g(self) -> dict:  # pragma: no cover - never reached
            return {}

        @get("/i", timeout=0.02)
        @use_interceptors(SlowInterceptor)
        async def i(self) -> dict:  # pragma: no cover - never reached
            return {}

    with TestClient(build(Guarded)) as client:
        assert client.get("/t/g").status_code == 504
        assert client.get("/t/i").status_code == 504


def test_the_streaming_body_is_not_covered_by_the_deadline() -> None:
    @controller("/t")
    class Streams:
        @get("/sse", timeout=0.02)
        async def sse(self) -> EventStream:
            async def events() -> AsyncIterator[Any]:
                for index in range(3):
                    await asyncio.sleep(0.03)  # longer than the whole budget in total
                    yield {"data": index}

            return EventStream(events())

    with TestClient(build(Streams)) as client:
        response = client.get("/t/sse")
    assert response.status_code == 200
    assert response.text.count("data:") == 3


# ---------------------------------------------------------------------------
# The Deadline injectable
# ---------------------------------------------------------------------------


def test_deadline_remaining_shrinks_and_never_exceeds_the_budget() -> None:
    seen: dict[str, Any] = {}

    @controller("/t")
    class Budget:
        @get("/b", timeout=30)
        async def b(self, deadline: Deadline) -> dict:
            first = deadline.remaining()
            await asyncio.sleep(0.01)
            seen.update(
                first=first,
                second=deadline.remaining(),
                expired=deadline.expired,
                scope=deadline.cancel_scope is not None,
            )
            return {}

    with TestClient(build(Budget)) as client:
        assert client.get("/t/b").status_code == 200
    assert seen["first"] <= 30
    assert 0 < seen["second"] < seen["first"]
    assert seen["expired"] is False and seen["scope"] is True


def test_a_route_without_a_budget_still_gets_an_unbounded_deadline() -> None:
    seen: dict[str, Any] = {}

    @controller("/t")
    class Free:
        @get("/f")
        async def f(self, deadline: Deadline) -> dict:
            seen.update(remaining=deadline.remaining(), expired=deadline.expired, header=deadline.as_header())
            return {}

        @get("/sync")
        def sync(self, deadline: Deadline) -> dict:
            seen["sync"] = deadline.remaining()
            return {}

    with TestClient(build(Free)) as client:
        assert client.get("/t/f").status_code == 200
        assert client.get("/t/sync").status_code == 200
    assert seen["remaining"] == math.inf and seen["expired"] is False and seen["header"] == {}
    assert seen["sync"] == math.inf


def test_a_sync_handler_can_read_its_deadline_from_the_worker_thread() -> None:
    seen: dict[str, float] = {}

    @controller("/t")
    class Sync:
        @get("/s", timeout=30)
        def s(self, deadline: Deadline) -> dict:
            seen["remaining"] = deadline.remaining()
            return {}

    with TestClient(build(Sync)) as client:
        assert client.get("/t/s").status_code == 200
    assert 0 < seen["remaining"] <= 30


def test_the_imperative_lauren_api_takes_the_same_options() -> None:
    app = Lauren(on_disconnect="cancel", default_timeout=0.02, trust_deadline_header=True)

    @app.get("/slow")
    async def slow() -> dict:
        await asyncio.sleep(30)
        return {}

    @app.get("/roomy", timeout=30, on_disconnect="continue")
    async def roomy(deadline: Deadline) -> dict:
        return {"budgeted": deadline.remaining() > 1}

    with TestClient(app) as client:
        assert client.get("/slow").status_code == 504
        assert client.get("/roomy").json() == {"budgeted": True}
        policies = {
            c.path_template: (c.disconnect_policy, c.timeout) for c in app._compiled._handlers.values()
        }
    assert policies["/slow"] == ("cancel", 0.02)
    assert policies["/roomy"] == ("continue", 30)


def test_openapi_documents_the_504_only_for_routes_that_can_time_out() -> None:
    @controller("/t")
    class Doc:
        @get("/budgeted", timeout=5)
        async def budgeted(self) -> dict:
            return {}

        @get("/free")
        async def free(self) -> dict:
            return {}

        @get("/opted-out", timeout=None)
        async def opted_out(self) -> dict:
            return {}

    paths = build(Doc, default_timeout=None).openapi()["paths"]
    assert "504" in paths["/t/budgeted"]["get"]["responses"]
    assert "504" not in paths["/t/free"]["get"]["responses"]
    trusting = build(Doc, trust_deadline_header=True).openapi()["paths"]
    assert "504" in trusting["/t/free"]["get"]["responses"]  # an inbound budget can end it too
    assert "504" not in trusting["/t/opted-out"]["get"]["responses"]


def test_deadline_is_not_an_openapi_parameter() -> None:
    @controller("/t")
    class Doc:
        @get("/d", timeout=5)
        async def d(self, deadline: Deadline, q: int = 1) -> dict:
            return {}

    app = build(Doc)
    parameters = app.openapi()["paths"]["/t/d"]["get"].get("parameters", [])
    assert [p["name"] for p in parameters] == ["q"]


def test_child_budget_expiry_is_catchable_and_the_request_carries_on() -> None:
    @controller("/t")
    class Fallback:
        @get("/f", timeout=30)
        async def f(self, deadline: Deadline) -> dict:
            try:
                async with deadline.child(0.02):
                    await asyncio.sleep(30)
            except RequestTimeoutError as exc:
                return {"fallback": True, "scope": exc.detail["scope"]}
            return {"fallback": False}  # pragma: no cover

    with TestClient(build(Fallback)) as client:
        assert client.get("/t/f").json() == {"fallback": True, "scope": "child"}


def test_child_budget_never_extends_the_parent_one() -> None:
    @controller("/t")
    class Roomy:
        @get("/r", timeout=0.03)
        async def r(self, deadline: Deadline) -> dict:
            async with deadline.child(60) as child:
                assert child.remaining() <= 0.03
                await asyncio.sleep(30)
            return {}  # pragma: no cover

    with TestClient(build(Roomy)) as client:
        assert client.get("/t/r").status_code == 504  # the request's own deadline won


def test_a_child_budget_that_finishes_in_time_is_transparent() -> None:
    @controller("/t")
    class Quick:
        @get("/q", timeout=30)
        async def q(self, deadline: Deadline) -> dict:
            async with deadline.child(5) as child:
                await asyncio.sleep(0)
                return {"child_remaining_lt_parent": child.remaining() <= deadline.remaining()}

    with TestClient(build(Quick)) as client:
        assert client.get("/t/q").json() == {"child_remaining_lt_parent": True}


def test_a_shielded_section_may_outlive_the_deadline_but_the_next_await_is_cancelled() -> None:
    seen: list[str] = []

    @controller("/t")
    class Critical:
        @get("/c", timeout=0.02)
        async def c(self, deadline: Deadline) -> dict:
            with deadline.shield():
                await asyncio.sleep(0.06)  # beyond the budget
                seen.append("committed")
            await asyncio.sleep(0)
            seen.append("unreachable")  # pragma: no cover
            return {}  # pragma: no cover

    with TestClient(build(Critical)) as client:
        assert client.get("/t/c").status_code == 504
    assert seen == ["committed"]


# ---------------------------------------------------------------------------
# Sync handlers, disconnects and timeouts together
# ---------------------------------------------------------------------------


def test_a_sync_handler_times_out_on_time_while_its_thread_keeps_running() -> None:
    started = threading.Event()
    release = threading.Event()
    finished: list[str] = []

    def run_out(deadline: Deadline) -> None:
        assert deadline.cancel_scope is not None
        deadline.cancel_scope.deadline = anyio.current_time()

    @controller("/t")
    class Blocking:
        @get("/b", timeout=60)
        def b(self, deadline: Deadline) -> dict:
            started.set()
            # The budget ends now: a short one could be over before a busy machine starts the thread.
            anyio.from_thread.run_sync(run_out, deadline)
            release.wait(10)
            finished.append("done")
            return {}

    logger = InMemoryLogger()
    app = build(Blocking, logger=logger)
    assert any("sync handler" in message for message in logger.messages(level=LogLevel.WARN))
    with TestClient(app) as client:
        response = client.get("/t/b")
        assert response.status_code == 504  # answered while the thread is still blocked
        assert started.is_set() and finished == []
        release.set()


def test_a_disconnect_wins_over_a_pending_deadline() -> None:
    @controller("/t")
    class Both:
        @get("/both", timeout=60, on_disconnect="cancel")
        async def both(self) -> dict:
            await asyncio.sleep(30)
            return {}

    app = build(Both)
    seen: list[RequestComplete] = []

    @app.signals.on(RequestComplete)
    def _record(event: RequestComplete) -> None:
        seen.append(event)

    with TestClient(app) as client:
        response = client.get("/t/both", disconnect_after=0.05)
    assert response.aborted is True and response.status_code is None
    assert (seen[0].status, seen[0].client_disconnected) == (499, True)


def test_testclient_disconnect_cancels_a_handler_under_the_cancel_policy() -> None:
    """The realistic path: ``TestClient`` blocks ``receive()`` until the simulated client leaves."""
    events: list[str] = []

    @controller("/t")
    class Ai:
        @post("/complete", on_disconnect="cancel")
        async def complete(self, body: Json[dict]) -> dict:
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                events.append("cancelled")
                raise
            return {}

    with TestClient(build(Ai)) as client:
        response = client.post("/t/complete", json={"prompt": "hi"}, disconnect_after=0.05)
    assert response.aborted is True and response.status_code is None
    assert events == ["cancelled"]


def test_testclient_sse_producer_is_cancelled_when_the_client_leaves() -> None:
    """PRD probe 2: the producer must not run to completion for a client that is gone."""
    log: list[str] = []

    @controller("/t")
    class Events:
        @get("/sse")
        async def sse(self) -> EventStream:
            async def produce() -> AsyncIterator[Any]:
                try:
                    for index in range(10_000):
                        log.append(f"produced {index}")
                        yield {"data": index}
                        await asyncio.sleep(0.001)
                finally:
                    log.append("finally")

            return EventStream(produce())

    with TestClient(build(Events)) as client:
        response = client.get("/t/sse", disconnect_after=0.05)
    assert response.aborted is True
    assert log[-1] == "finally"
    assert len(log) < 10_000  # stopped long before the producer's natural end


# ---------------------------------------------------------------------------
# Inbound budgets (trust_deadline_header=True)
# ---------------------------------------------------------------------------


def _inbound_app(**options: Any) -> Any:
    @controller("/t")
    class Service:
        @get("/s")
        async def s(self, deadline: Deadline) -> dict:
            await asyncio.sleep(0.05)
            return {"remaining_ms": deadline.as_header().get("x-request-deadline-ms")}

        @get("/capped", timeout=0.02)
        async def capped(self) -> dict:
            await asyncio.sleep(0.05)  # longer than the route's own budget
            return {}

        @get("/free", timeout=None)
        async def free(self) -> dict:
            await asyncio.sleep(0.05)
            return {"ok": True}

    return build(Service, **options)


def test_a_trusted_inbound_budget_shortens_a_route_without_one() -> None:
    with TestClient(_inbound_app(trust_deadline_header=True)) as client:
        assert client.get("/t/s", headers={"x-request-deadline-ms": "10"}).status_code == 504
        generous = client.get("/t/s", headers={"x-request-deadline-ms": "60000"})
        assert generous.status_code == 200
        assert 0 < int(generous.json()["remaining_ms"]) <= 60000
        assert client.get("/t/s").status_code == 200  # no header: no budget


def test_an_inbound_budget_never_extends_the_routes_own() -> None:
    with TestClient(_inbound_app(trust_deadline_header=True)) as client:
        assert client.get("/t/capped", headers={"x-request-deadline-ms": "60000"}).status_code == 504


@pytest.mark.parametrize("value", ["soon", "-5", "nan", "inf", ""])
def test_invalid_inbound_budgets_are_ignored(value: str) -> None:
    with TestClient(_inbound_app(trust_deadline_header=True)) as client:
        assert client.get("/t/s", headers={"x-request-deadline-ms": value}).status_code == 200


def test_an_already_expired_inbound_budget_answers_504_without_running_long() -> None:
    with TestClient(_inbound_app(trust_deadline_header=True)) as client:
        assert client.get("/t/s", headers={"x-request-deadline-ms": "0"}).status_code == 504


def test_the_inbound_header_is_ignored_unless_trusted() -> None:
    with TestClient(_inbound_app()) as client:
        assert client.get("/t/s", headers={"x-request-deadline-ms": "1"}).status_code == 200


def test_a_route_with_timeout_none_ignores_the_inbound_header() -> None:
    with TestClient(_inbound_app(trust_deadline_header=True)) as client:
        assert client.get("/t/free", headers={"x-request-deadline-ms": "1"}).status_code == 200

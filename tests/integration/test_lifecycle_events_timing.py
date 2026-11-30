"""``RequestFinished`` and friends: ordering, streaming, disconnects, deadlines, phase timings (F18)."""

from __future__ import annotations

import asyncio
import re
from typing import Any, AsyncIterator

import pytest

from lauren import (
    BackgroundTasks,
    LaurenFactory,
    ObservabilityConfig,
    RequestComplete,
    RequestContext,
    RequestFinished,
    RequestReceived,
    RequestRouted,
    Response,
    SignalBus,
    controller,
    current_context,
    get,
    interceptor,
    module,
    use_guards,
    use_interceptors,
)
from lauren.exceptions import NotFoundError, RequestTimeoutError
from lauren.testing import TestClient
from lauren.types import ExecutionContext, Request

from .disconnect_harness import Harness
from .observability_helpers import names, of


def build(*controllers: type, **options: Any) -> Any:
    @module(controllers=list(controllers))
    class AppModule:
        pass

    return LaurenFactory.create(AppModule, **options)


async def until(event: asyncio.Event) -> None:
    await asyncio.wait_for(event.wait(), timeout=10)


@controller("/t")
class Plain:
    @get("/ok")
    async def ok(self) -> dict:
        return {"ok": True}

    @get("/missing")
    async def missing(self) -> dict:
        raise NotFoundError("gone")

    @get("/boom")
    async def boom(self) -> dict:
        raise RuntimeError("boom")

    @get("/stream")
    async def stream(self) -> Response:
        async def chunks() -> AsyncIterator[bytes]:
            for part in (b"aaaa", b"bb", b"c"):
                yield part

        return Response.stream(chunks())


# ---------------------------------------------------------------------------
# Ordering and payload
# ---------------------------------------------------------------------------


def test_events_arrive_in_lifecycle_order() -> None:
    app = build(Plain)
    with TestClient(app) as client:
        with client.capture(RequestReceived, RequestRouted, RequestComplete, RequestFinished) as events:
            client.get("/t/ok")

    assert names(events) == ["RequestReceived", "RequestRouted", "RequestComplete", "RequestFinished"]


def test_request_finished_fires_exactly_once_with_the_full_picture() -> None:
    app = build(Plain)
    with TestClient(app) as client, client.capture(RequestFinished) as events:
        response = client.get("/t/ok")

    (finished,) = events
    assert finished.status == 200
    assert finished.bytes_sent == len(response.content) > 0
    assert finished.streamed is False
    assert (finished.client_disconnected, finished.timed_out, finished.error) == (False, False, None)
    assert finished.duration_s >= 0.0
    assert finished.context.route == "/t/ok"


def test_a_handled_http_error_is_reported_on_the_event() -> None:
    app = build(Plain)
    with TestClient(app) as client, client.capture(RequestFinished) as events:
        client.get("/t/missing")
        client.get("/t/boom")

    missing, boom = events
    assert (missing.status, type(missing.error).__name__, missing.timed_out) == (404, "NotFoundError", False)
    assert (boom.status, type(boom.error).__name__) == (500, "RuntimeError")


def test_a_streamed_response_reports_its_bytes_and_streamed_flag() -> None:
    app = build(Plain)
    with TestClient(app) as client, client.capture(RequestFinished) as events:
        client.get("/t/stream")

    (finished,) = events
    assert finished.streamed is True
    assert finished.bytes_sent == 7
    assert finished.status == 200


def test_a_head_request_finishes_with_no_body_bytes() -> None:
    app = build(Plain)
    with TestClient(app) as client, client.capture(RequestFinished) as events:
        client.head("/t/ok")

    assert events[0].bytes_sent == 0 and events[0].status == 200


def test_request_finished_fires_before_background_tasks_run() -> None:
    order: list[str] = []

    def task() -> None:
        order.append("task")

    @controller("/bg")
    class Bg:
        @get("/x")
        async def x(self, tasks: BackgroundTasks) -> dict:
            tasks.add_task(task)
            return {}

    app = build(Bg)
    app.signals.on(RequestFinished)(lambda event: order.append("finished"))
    with TestClient(app) as client:
        client.get("/bg/x")

    assert order == ["finished", "task"]


async def test_the_request_context_is_current_while_request_finished_listeners_run() -> None:
    seen: list[Any] = []
    app = build(Plain)
    app.signals.on(RequestFinished)(lambda event: seen.append((current_context(), event.context)))
    await app.startup()
    harness = await Harness(app, "GET", "/t/ok").run()

    assert harness.status == 200
    ((current, carried),) = seen
    assert current is carried and current is not None
    assert current_context() is None


def test_a_failing_listener_does_not_break_the_request() -> None:
    app = build(Plain)

    def bad(event: Any) -> None:
        raise RuntimeError("listener bug")

    app.signals.on(RequestFinished)(bad)
    with TestClient(app) as client:
        assert client.get("/t/ok").status_code == 200


def test_no_listener_means_no_event_is_built() -> None:
    # ``wants`` is what lets the dispatcher skip the allocation: with only an unrelated listener
    # registered nothing is delivered for the request events.
    app = build(Plain)
    bus: SignalBus = app.signals
    bus.on(RequestRouted)(lambda event: None)
    assert bus.wants(RequestFinished) is False and bus.wants(RequestReceived) is False
    with TestClient(app) as client:
        assert client.get("/t/ok").status_code == 200


# ---------------------------------------------------------------------------
# RequestComplete versus RequestFinished
# ---------------------------------------------------------------------------


async def test_request_complete_precedes_the_first_chunk_and_finished_includes_streaming() -> None:
    gate = asyncio.Event()
    order: list[str] = []

    @controller("/s")
    class S:
        @get("/slow")
        async def slow(self) -> Response:
            async def chunks() -> AsyncIterator[bytes]:
                await asyncio.wait_for(gate.wait(), timeout=10)  # opens when RequestComplete is delivered
                order.append("first-chunk")
                yield b"one"
                await asyncio.sleep(0.02)
                yield b"two"

            return Response.stream(chunks())

    app = build(S)
    app.signals.on(RequestReceived)(lambda event: order.append("received"))
    app.signals.on(RequestRouted)(lambda event: order.append("routed"))
    completed: list[RequestComplete] = []
    finished: list[RequestFinished] = []

    def on_complete(event: RequestComplete) -> None:
        order.append("complete")
        completed.append(event)
        gate.set()

    def on_finished(event: RequestFinished) -> None:
        order.append("finished")
        finished.append(event)

    app.signals.on(RequestComplete)(on_complete)
    app.signals.on(RequestFinished)(on_finished)
    await app.startup()
    harness = await Harness(app, "GET", "/s/slow").run()

    assert order == ["received", "routed", "complete", "first-chunk", "finished"]
    assert harness.body == b"onetwo"
    assert finished[0].duration_s >= completed[0].duration_s
    assert finished[0].bytes_sent == 6 and finished[0].streamed is True


# ---------------------------------------------------------------------------
# Disconnects (F32)
# ---------------------------------------------------------------------------


@controller("/p")
class Blocking:
    probe: dict[str, Any] = {}

    @get("/slow", on_disconnect="cancel")
    async def slow(self) -> dict:
        Blocking.probe["started"].set()
        await Blocking.probe["release"].wait()
        return {}

    @get("/plain")
    async def plain(self) -> dict:
        Blocking.probe["started"].set()
        await Blocking.probe["release"].wait()
        return {"ok": True}

    @get("/aware")
    async def aware(self, request: Request, ctx: RequestContext) -> dict:
        Blocking.probe["started"].set()
        await Blocking.probe["release"].wait()
        Blocking.probe["before"] = ctx.client_disconnected
        Blocking.probe["seen"] = await request.is_disconnected()
        Blocking.probe["after"] = ctx.client_disconnected
        return {"ok": True}


def arm() -> None:
    Blocking.probe = {"started": asyncio.Event(), "release": asyncio.Event()}


async def test_a_client_that_leaves_before_the_response_is_reported_as_499() -> None:
    arm()
    app = build(Blocking)
    flag_at_event: list[bool] = []
    app.signals.on(RequestFinished)(lambda event: flag_at_event.append(event.context.client_disconnected))
    completes: list[RequestComplete] = []
    app.signals.on(RequestComplete)(completes.append)
    finishes: list[RequestFinished] = []
    app.signals.on(RequestFinished)(finishes.append)
    harness = Harness(app, "GET", "/p/slow").start()
    await until(Blocking.probe["started"])

    harness.disconnect()
    await asyncio.wait_for(harness.task, 10)

    (finished,) = finishes
    assert (finished.status, finished.client_disconnected, finished.bytes_sent) == (499, True, 0)
    assert (finished.timed_out, finished.error, finished.streamed) == (False, None, False)
    assert flag_at_event == [True]
    assert completes[0].client_disconnected is True and completes[0].status == 499
    assert harness.sent == []  # nothing went on the wire


async def test_the_context_flag_flips_as_soon_as_the_disconnect_is_seen() -> None:
    arm()
    app = build(Blocking)
    finishes: list[RequestFinished] = []
    app.signals.on(RequestFinished)(finishes.append)
    harness = Harness(app, "GET", "/p/aware").start()
    await until(Blocking.probe["started"])

    harness.disconnect()  # no cancel policy: nothing watches until the handler looks
    Blocking.probe["release"].set()
    await asyncio.wait_for(harness.task, 10)

    assert Blocking.probe["before"] is False
    assert Blocking.probe["seen"] is True and Blocking.probe["after"] is True
    (finished,) = finishes
    # The handler ran to completion and the (spec 2.3) server swallowed the response.
    assert (finished.status, finished.client_disconnected, finished.error) == (200, True, None)


async def test_without_anyone_watching_a_vanished_client_goes_unnoticed() -> None:
    arm()
    app = build(Blocking)
    finishes: list[RequestFinished] = []
    app.signals.on(RequestFinished)(finishes.append)
    harness = Harness(app, "GET", "/p/plain").start()
    await until(Blocking.probe["started"])

    harness.disconnect()
    await harness.ticks()
    Blocking.probe["release"].set()
    await asyncio.wait_for(harness.task, 10)

    (finished,) = finishes
    assert (finished.status, finished.client_disconnected) == (200, False)  # spec 2.3: no signal, no flag


async def test_a_client_that_leaves_mid_stream_reports_the_status_already_sent() -> None:
    @controller("/s")
    class S:
        @get("/many")
        async def many(self) -> Response:
            async def chunks() -> AsyncIterator[bytes]:
                for _ in range(40):
                    yield b"x" * 8
                    await asyncio.sleep(0)

            return Response.stream(chunks())

    app = build(S)
    finishes: list[RequestFinished] = []
    app.signals.on(RequestFinished)(finishes.append)
    harness = Harness(app, "GET", "/s/many", disconnect_after_chunks=3)
    await harness.run()

    (finished,) = finishes
    delivered = len([m for m in harness.sent if m["type"] == "http.response.body"])
    assert finished.status == 200 and finished.client_disconnected is True
    assert finished.bytes_sent == 8 * delivered
    assert finished.streamed is True and finished.timed_out is False and finished.error is None


async def test_a_truncated_request_body_is_an_abandoned_request() -> None:
    from lauren import Json, post

    @controller("/u")
    class U:
        @post("/")
        async def create(self, body: Json[dict]) -> dict:
            return body

    app = build(U)
    finishes: list[RequestFinished] = []
    app.signals.on(RequestFinished)(finishes.append)
    harness = Harness(
        app,
        "POST",
        "/u/",
        body=[b'{"a":', b" 1}"],
        truncate_body_after=1,
        headers=[(b"content-type", b"application/json")],
    )
    await harness.run()

    (finished,) = finishes
    assert (finished.status, finished.client_disconnected, finished.bytes_sent) == (499, True, 0)


async def test_a_cancelled_request_task_still_finishes_the_request_once() -> None:
    arm()
    app = build(Blocking)
    finishes: list[RequestFinished] = []
    app.signals.on(RequestFinished)(finishes.append)
    harness = Harness(app, "GET", "/p/plain").start()
    await until(Blocking.probe["started"])

    harness.task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await harness.task

    (finished,) = finishes
    assert finished.status == 499 and finished.bytes_sent == 0
    assert finished.client_disconnected is False  # the server cancelled us; nobody saw a disconnect
    assert current_context() is None


async def test_send_failing_with_os_error_before_the_response_starts_is_a_499() -> None:
    app = build(Plain)
    finishes: list[RequestFinished] = []
    app.signals.on(RequestFinished)(finishes.append)
    await app.startup()
    scope = Harness(app, "GET", "/t/ok").scope

    async def receive() -> dict:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict) -> None:
        raise ConnectionResetError("peer reset")  # an OSError

    await app(scope, receive, send)

    (finished,) = finishes
    assert (finished.status, finished.client_disconnected, finished.bytes_sent) == (499, True, 0)


# ---------------------------------------------------------------------------
# Deadlines (F32)
# ---------------------------------------------------------------------------


def test_a_route_timeout_is_reported_as_a_504_timeout() -> None:
    seen: dict[str, Any] = {}

    @controller("/d")
    class D:
        @get("/slow", timeout=0.05)
        async def slow(self, ctx: RequestContext) -> dict:
            seen["deadline"] = current_context().deadline
            seen["remaining"] = seen["deadline"].remaining()
            await asyncio.sleep(30)
            return {}

    app = build(D)
    with TestClient(app) as client, client.capture(RequestFinished, RequestComplete) as events:
        response = client.get("/d/slow")

    assert response.status_code == 504
    (finished,) = of(events, RequestFinished)
    assert (finished.status, finished.timed_out, finished.client_disconnected) == (504, True, False)
    assert isinstance(finished.error, RequestTimeoutError)
    assert (
        0.0 <= seen["remaining"] <= 0.05
    )  # never more than the budget (a loaded machine may have used it all)


def test_routes_without_a_budget_have_no_deadline_on_the_context() -> None:
    seen: dict[str, Any] = {}

    @controller("/d")
    class D:
        @get("/x")
        async def x(self, ctx: RequestContext) -> dict:
            seen["deadline"] = ctx.deadline
            return {}

    with TestClient(build(D)) as client:
        client.get("/d/x")

    assert seen["deadline"] is None


# ---------------------------------------------------------------------------
# Phase timings and Server-Timing
# ---------------------------------------------------------------------------


PHASES = {"routing", "guards", "extraction", "handler", "serialization", "send", "total"}


class _AllowAll:
    async def can_activate(self, ctx: ExecutionContext) -> bool:
        return True


@interceptor()
class _Pass:
    async def intercept(self, ctx: ExecutionContext, call_handler: Any) -> Response:
        return await call_handler.handle()


@use_interceptors(_Pass)
@use_guards(_AllowAll)
@controller("/ph")
class Phased:
    @get("/x")
    async def x(self) -> dict:
        return {"ok": True}

    @get("/sync")
    def sync(self) -> dict:
        return {"ok": True}

    @get("/stream")
    async def stream(self) -> Response:
        async def chunks() -> AsyncIterator[bytes]:
            yield b"abc"

        return Response.stream(chunks())


@pytest.mark.parametrize("path", ["/ph/x", "/ph/sync", "/ph/stream"])
def test_phase_timings_record_every_phase_and_sum_to_at_most_the_total(path: str) -> None:
    app = LaurenFactory.create(_module(Phased), observability=ObservabilityConfig(phase_timings=True))
    with TestClient(app) as client, client.capture(RequestFinished) as events:
        client.get(path)

    timings = events[0].context.timings
    assert set(timings) == PHASES
    assert all(value >= 0.0 for value in timings.values())
    assert sum(value for key, value in timings.items() if key != "total") <= timings["total"] + 1e-9


def _module(*controllers: type) -> type:
    @module(controllers=list(controllers), providers=[_Pass])
    class PhasedModule:
        pass

    return PhasedModule


def test_phase_timings_are_off_by_default() -> None:
    app = LaurenFactory.create(_module(Phased))
    with TestClient(app) as client, client.capture(RequestFinished) as events:
        response = client.get("/ph/x")

    assert events[0].context.timings is None
    assert "server-timing" not in response.headers


def test_a_failed_route_still_has_the_phases_that_ran() -> None:
    @controller("/f")
    class F:
        @get("/boom")
        async def boom(self) -> dict:
            raise RuntimeError("boom")

    app = build(F, observability=ObservabilityConfig(phase_timings=True))
    with TestClient(app) as client, client.capture(RequestFinished) as events:
        client.get("/f/boom")
        client.get("/f/missing")

    boom, missing = (event.context.timings for event in events)
    assert {"routing", "guards", "extraction", "handler", "send", "total"} <= set(boom)
    assert "serialization" not in boom
    assert set(missing) == {"send", "total"}


SERVER_TIMING = re.compile(
    r"routing;dur=\d+\.\d\d, guards;dur=\d+\.\d\d, extraction;dur=\d+\.\d\d, handler;dur=\d+\.\d\d, "
    r"serialization;dur=\d+\.\d\d"
)


def test_server_timing_always_emits_the_header_before_send_phases() -> None:
    app = LaurenFactory.create(_module(Phased), observability=ObservabilityConfig(server_timing="always"))
    with TestClient(app) as client:
        header = client.get("/ph/x").headers["server-timing"]

    assert SERVER_TIMING.fullmatch(header)
    assert "send" not in header and "total" not in header


def test_server_timing_debug_needs_a_debug_app() -> None:
    config = ObservabilityConfig(server_timing="debug")
    plain = LaurenFactory.create(_module(Phased), observability=config)
    debugging = LaurenFactory.create(_module(Phased), observability=config, debug=True)

    with TestClient(plain) as client:
        assert "server-timing" not in client.get("/ph/x").headers
    with TestClient(debugging) as client:
        assert SERVER_TIMING.fullmatch(client.get("/ph/x").headers["server-timing"])


def test_server_timing_never_overrides_an_existing_header() -> None:
    from lauren.types import Headers

    @controller("/st")
    class St:
        @get("/x")
        async def x(self) -> Response:
            return Response(b"{}", headers=Headers([("server-timing", "app;dur=1")]))

    app = build(St, observability=ObservabilityConfig(server_timing="always"))
    with TestClient(app) as client:
        assert client.get("/st/x").headers["server-timing"] == "app;dur=1"


def test_a_request_with_no_header_phases_gets_no_server_timing() -> None:
    app = build(Plain, observability=ObservabilityConfig(server_timing="always"))
    with TestClient(app) as client:
        assert "server-timing" not in client.get("/nothing").headers


def test_server_timing_and_echo_compose() -> None:
    config = ObservabilityConfig(server_timing="always", echo_request_id=True)
    app = LaurenFactory.create(_module(Phased), observability=config)
    with TestClient(app) as client:
        response = client.get("/ph/x", headers={"x-request-id": "both-1"})

    assert response.headers["x-request-id"] == "both-1"
    assert SERVER_TIMING.fullmatch(response.headers["server-timing"])

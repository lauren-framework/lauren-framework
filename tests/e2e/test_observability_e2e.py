"""End-to-end observability: one app, one scripted session, the full event stream (F18).

An app with a guard that writes ``baggage``, a handler that queues a background task, a streaming
endpoint, a timed route and a WebSocket gateway is driven through the real test clients; a recording
listener on the app's bus checks the events, ids, routes and parent links of the whole session.
"""

from __future__ import annotations

import asyncio
from typing import Any, AsyncIterator

from lauren import (
    BackgroundTaskComplete,
    BackgroundTaskStarted,
    BackgroundTasks,
    ExecutionContext,
    LaurenFactory,
    ObservabilityConfig,
    RequestComplete,
    RequestContext,
    RequestFinished,
    RequestReceived,
    RequestRouted,
    Response,
    WebSocketClosed,
    WebSocketConnected,
    WebSocketMessageHandled,
    controller,
    current_context,
    get,
    injectable,
    module,
    on_message,
    post,
    use_guards,
    ws_controller,
)
from lauren.testing import TestClient, WsTestClient

TRACEPARENT = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
LOG: list[tuple[str, str | None, str | None]] = []


class UserGuard:
    async def can_activate(self, ctx: ExecutionContext) -> bool:
        ctx.request_context.baggage["user_id"] = ctx.request.headers.get("x-user", "anonymous")
        return True


@injectable()
class Repository:
    """Library code two layers below the handler: it never receives the request."""

    def save(self, item: str) -> None:
        ctx = current_context()
        LOG.append((f"save:{item}", ctx.route, ctx.baggage.get("user_id")))


def deliver(order_id: str) -> None:
    ctx = current_context()
    LOG.append((f"deliver:{order_id}", ctx.kind, ctx.baggage.get("user_id")))


@use_guards(UserGuard)
@controller("/orders")
class Orders:
    def __init__(self, repo: Repository) -> None:
        self._repo = repo

    @post("/{order_id}")
    async def create(self, order_id: str, tasks: BackgroundTasks) -> dict:
        self._repo.save(order_id)
        tasks.add_task(deliver, order_id)
        return {"order": order_id}

    @get("/{order_id}/feed")
    async def feed(self, order_id: str) -> Response:
        async def chunks() -> AsyncIterator[bytes]:
            for part in (b"one", b"two", b"three"):
                yield part
                await asyncio.sleep(0)

        return Response.stream(chunks())

    @get("/slow", timeout=0.05)
    async def slow(self) -> dict:
        await asyncio.sleep(30)
        return {}


@ws_controller("/rooms/{room}")
class Rooms:
    @on_message("say")
    async def say(self, ctx: RequestContext) -> dict:
        LOG.append(("say", ctx.route, ctx.baggage["event"]))
        return {"ok": True}


@module(controllers=[Orders, Rooms], providers=[Repository])
class AppModule: ...


async def test_a_scripted_session_produces_the_full_event_stream() -> None:
    LOG.clear()
    app = LaurenFactory.create(
        AppModule, observability=ObservabilityConfig(echo_request_id=True, phase_timings=True)
    )
    events: list[Any] = []
    for event_type in (
        RequestReceived,
        RequestRouted,
        RequestComplete,
        RequestFinished,
        BackgroundTaskStarted,
        BackgroundTaskComplete,
        WebSocketConnected,
        WebSocketMessageHandled,
        WebSocketClosed,
    ):
        app.signals.on(event_type)(events.append)

    with TestClient(app) as client:
        created = client.post(
            "/orders/o-1",
            headers={"x-user": "ada", "x-request-id": "session-1", "traceparent": TRACEPARENT},
        )
        feed = client.get("/orders/o-1/feed", headers={"x-user": "ada"})
        timed_out = client.get("/orders/slow", headers={"x-user": "ada"})
        missing = client.get("/orders/o-1/nothing/here")

    async with WsTestClient(app).connect("/rooms/lobby", headers={"x-request-id": "ws-1"}) as ws:
        await ws.send_event("say", ref="1")
        await ws.receive_json()

    assert (created.status_code, feed.content, timed_out.status_code, missing.status_code) == (
        200,
        b"onetwothree",
        504,
        404,
    )
    assert created.headers["x-request-id"] == "session-1"

    # Library code and the background task saw the guard's baggage through the context alone.
    assert LOG == [
        ("save:o-1", "/orders/{order_id}", "ada"),
        ("deliver:o-1", "background", "ada"),
        ("say", "/rooms/{room}", "say"),
    ]

    http_finished = [e for e in events if isinstance(e, RequestFinished)]
    assert [(e.context.route, e.status) for e in http_finished] == [
        ("/orders/{order_id}", 200),
        ("/orders/{order_id}/feed", 200),
        ("/orders/slow", 504),
        ("<unmatched>", 404),
    ]
    assert [e.streamed for e in http_finished] == [False, True, False, False]
    assert http_finished[1].bytes_sent == len(b"onetwothree")
    assert http_finished[2].timed_out is True and http_finished[2].error is not None
    assert all(e.client_disconnected is False for e in http_finished)
    assert all(set(e.context.timings) >= {"send", "total"} for e in http_finished)

    # Per-request order: received -> routed -> complete -> finished (routed absent for the 404).
    first_request = [e for e in events if getattr(e, "context", None) is http_finished[0].context]
    assert [type(e).__name__ for e in first_request] == [
        "RequestReceived",
        "RequestRouted",
        "RequestComplete",
        "RequestFinished",
    ]

    # The background task: after RequestFinished, a child of the request that carries its id and trace.
    names = [type(e).__name__ for e in events]
    assert (
        names.index("RequestFinished")
        < names.index("BackgroundTaskStarted")
        < names.index("BackgroundTaskComplete")
    )
    started = next(e for e in events if isinstance(e, BackgroundTaskStarted))
    request_context = http_finished[0].context
    assert started.context.parent is request_context
    assert started.context.request_id == request_context.request_id == "session-1"
    assert (
        started.context.trace.trace_id == request_context.trace.trace_id == "4bf92f3577b34da6a3ce929d0e0e4736"
    )

    # The WebSocket session: connect, one message (a child with its event), close.
    ws_events = [
        e for e in events if isinstance(e, (WebSocketConnected, WebSocketMessageHandled, WebSocketClosed))
    ]
    assert [type(e).__name__ for e in ws_events] == [
        "WebSocketConnected",
        "WebSocketMessageHandled",
        "WebSocketClosed",
    ]
    connected, handled, closed = ws_events
    assert connected.context is closed.context and connected.context.route == "/rooms/{room}"
    assert connected.context.request_id == "ws-1"
    assert handled.context.parent is connected.context and handled.event == "say" and handled.error is None
    assert closed.close_code == 1000

    assert current_context() is None

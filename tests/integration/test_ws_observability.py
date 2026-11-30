"""WebSocket connections and messages under a request context, with lifecycle events (F18)."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from lauren import (
    LaurenFactory,
    ModuleRef,
    ObservabilityConfig,
    RequestContext,
    Scope,
    WebSocket,
    WebSocketClosed,
    WebSocketConnected,
    WebSocketMessageHandled,
    WebSocketError,
    current_context,
    injectable,
    module,
    on_connect,
    on_disconnect,
    on_message,
    use_guards,
    ws_controller,
)
from lauren.testing import WsTestClient

from .observability_helpers import names

TRACEPARENT = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
seen: dict[str, Any] = {}


class AllowAll:
    async def can_activate(self, ctx: Any) -> bool:
        seen["guard"] = ctx.request_context
        return True


class DenyAll:
    async def can_activate(self, ctx: Any) -> bool:
        return False


@injectable(scope=Scope.REQUEST)
class PerConnection:
    pass


@injectable()
class Locator:
    def __init__(self, refs: ModuleRef) -> None:
        self.refs = refs


@use_guards(AllowAll)
@ws_controller("/chat/{room}")
class Chat:
    def __init__(self, locator: Locator, per_connection: PerConnection) -> None:
        self._locator = locator
        self._per_connection = per_connection

    @on_connect
    async def connect(self, ws: WebSocket, ctx: RequestContext) -> None:
        seen["connect"] = (ctx, current_context())

    @on_message("send")
    async def send(self, ctx: RequestContext) -> dict:
        resolved = await self._locator.refs.resolve(PerConnection)
        seen["send"] = (ctx, current_context(), resolved is self._per_connection)
        return {"event": ctx.baggage["event"], "route": ctx.route, "handler": ctx.handler}

    @on_message("boom")
    async def boom(self) -> None:
        raise RuntimeError("secret")

    @on_message("typed_error")
    async def typed_error(self) -> None:
        raise WebSocketError("nope")

    @on_disconnect
    async def disconnect(self, ctx: RequestContext) -> None:
        seen["disconnect"] = current_context()


@ws_controller("/closed")
class ClosesItself:
    @on_connect
    async def connect(self, ws: WebSocket) -> None:
        await ws.close(code=4401)


@use_guards(DenyAll)
@ws_controller("/denied")
class Denied:
    @on_message("x")
    async def x(self) -> None: ...


def app_with(*gateways: type, **options: Any) -> Any:
    @module(controllers=list(gateways), providers=[Locator, PerConnection])
    class AppModule: ...

    return LaurenFactory.create(AppModule, **options)


@pytest.fixture(autouse=True)
def _reset() -> None:
    seen.clear()


async def test_a_connection_and_its_messages_run_under_websocket_contexts() -> None:
    app = app_with(Chat)
    async with WsTestClient(app).connect(
        "/chat/lobby", headers={"x-request-id": "ws-rid", "traceparent": TRACEPARENT}
    ) as ws:
        await ws.send_event("send", ref="1")
        reply = await asyncio.wait_for(ws.receive_json(), timeout=5)

    connection, current = seen["connect"]
    assert connection is current and connection.kind == "websocket"
    assert (connection.route, connection.method, connection.request_id) == ("/chat/{room}", None, "ws-rid")
    assert (connection.controller, connection.module) == ("Chat", "AppModule")
    assert seen["guard"] is connection  # guards read it through ``ctx.request_context``

    message, current, same_scope = seen["send"]
    assert message is current and message is not connection
    assert message.parent is connection and message.kind == "websocket"
    assert message.request_id == "ws-rid" and message.baggage["event"] == "send"
    assert message.trace.trace_id == connection.trace.trace_id == "4bf92f3577b34da6a3ce929d0e0e4736"
    assert reply["data"] == {"event": "send", "route": "/chat/{room}", "handler": "Chat.send"}
    assert same_scope is True  # ModuleRef reaches the connection's request scope
    assert seen["disconnect"] is connection
    assert current_context() is None


async def test_lifecycle_events_cover_connect_each_message_and_close() -> None:
    app = app_with(Chat)
    with WsTestClient(app).capture(WebSocketConnected, WebSocketMessageHandled, WebSocketClosed) as events:
        async with WsTestClient(app).connect("/chat/lobby") as ws:
            await ws.send_event("send", ref="1")
            await ws.receive_json()
            await ws.send_event("send", ref="2")
            await ws.receive_json()

    assert names(events) == [
        "WebSocketConnected",
        "WebSocketMessageHandled",
        "WebSocketMessageHandled",
        "WebSocketClosed",
    ]
    connected, first, second, closed = events
    connection = connected.context
    assert connected.subprotocol is None and closed.context is connection
    assert [first.event, second.event] == ["send", "send"]
    assert first.context is not second.context
    assert first.context.parent is connection and first.context.baggage["event"] == "send"
    assert first.error is None and first.duration_s >= 0.0
    assert closed.close_code == 1000 and closed.duration_s >= first.duration_s >= 0.0


async def test_a_failing_message_reports_its_error() -> None:
    app = app_with(Chat)
    with WsTestClient(app).capture(WebSocketMessageHandled) as events:
        async with WsTestClient(app).connect("/chat/lobby") as ws:
            await ws.send_event("boom", ref="1")
            await ws.receive_json()
            await ws.send_event("typed_error", ref="2")
            await ws.receive_json()
            await ws.send_event("unknown.event")
            await ws.receive_json()

    boom, typed, unknown = events
    assert isinstance(boom.error, RuntimeError) and boom.event == "boom"
    assert isinstance(typed.error, WebSocketError)
    assert unknown.event == "unknown.event" and unknown.error is not None
    assert unknown.context.handler is None  # no handler matched


async def test_a_rejected_connection_emits_no_connection_events() -> None:
    app = app_with(Denied, ClosesItself)
    with WsTestClient(app).capture(WebSocketConnected, WebSocketClosed, WebSocketMessageHandled) as events:
        for path in ("/denied", "/closed"):
            try:
                async with WsTestClient(app).connect(path):
                    pass
            except Exception:  # the handshake is refused; what the client sees is not under test
                pass

    assert events == []
    assert current_context() is None


async def test_an_unmatched_websocket_path_leaves_no_context_behind() -> None:
    app = app_with(Chat)

    with WsTestClient(app).capture(WebSocketConnected, WebSocketClosed) as events:
        try:
            async with WsTestClient(app).connect("/nowhere"):
                pass
        except Exception:  # the handshake is refused; what the client sees is not under test
            pass

    assert events == []
    assert current_context() is None


async def test_connections_do_not_share_contexts() -> None:
    app = app_with(Chat)
    contexts: list[RequestContext] = []

    @app.signals.on(WebSocketConnected)
    def record(event: WebSocketConnected) -> None:
        contexts.append(event.context)

    async def one(room: str) -> None:
        async with WsTestClient(app).connect(f"/chat/{room}") as ws:
            await ws.send_event("send", ref="1")
            await ws.receive_json()

    await asyncio.gather(one("a"), one("b"))

    assert len(contexts) == 2 and contexts[0] is not contexts[1]
    assert contexts[0].request_id != contexts[1].request_id
    assert current_context() is None


async def test_the_connection_context_is_the_requests_when_served_inside_one() -> None:
    app = app_with(Chat, observability=ObservabilityConfig(request_id_factory=lambda: "minted-ws"))
    async with app.context_scope("job", request_id="outer-job"):
        async with WsTestClient(app).connect("/chat/lobby") as ws:
            await ws.send_event("send", ref="1")
            await ws.receive_json()

    connection, _ = seen["connect"]
    assert connection.request_id == "outer-job" and connection.parent is not None
    assert connection.parent.kind == "job"

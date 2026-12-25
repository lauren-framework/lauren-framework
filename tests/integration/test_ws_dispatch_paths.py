"""The per-frame shortcuts of the WebSocket runtime answer exactly like the general path."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

import lauren._ws_runtime as runtime
from lauren import (
    Depends,
    ForbiddenError,
    InboundFrame,
    Json,
    LaurenFactory,
    Query,
    Scope,
    WebSocket,
    WsConcurrency,
    injectable,
    module,
    on_message,
    use_guards,
    use_interceptors,
    ws_controller,
)
from lauren._context import _CURRENT, RequestContext
from lauren.testing import WsTestClient

pydantic = pytest.importorskip("pydantic")


class Item(pydantic.BaseModel):
    n: int


@injectable(scope=Scope.REQUEST)
class Session: ...


def _app(*gateways: type, providers: tuple[type, ...] = (), **options: Any) -> Any:
    @module(controllers=list(gateways), providers=list(providers))
    class AppModule: ...

    return LaurenFactory.create(AppModule, **options)


# -- Arguments: all local to the frame, or some produced by the extractor pipeline -----------------


def _work(body: Item) -> dict[str, int]:
    if body.n == 1:
        raise ForbiddenError("no ones")
    if body.n == 2:
        raise RuntimeError("boom")
    return {"n": body.n}


class Passing:
    async def intercept(self, ctx: Any, call_handler: Any) -> Any:
        return await call_handler.handle()


FRAMES: list[dict[str, Any]] = [
    {"data": {"n": 0}},
    {"data": {"n": 1}},
    {"data": {"n": 2}},
    {"data": {"n": 3}},
    {"data": {"n": "not a number"}},
    {"data": None},
    {},
    {"data": {"n": 4}},
]


@pytest.mark.parametrize("concurrency", [None, WsConcurrency(max_in_flight=4, ordered=("local", "general"))])
@pytest.mark.parametrize("ref", [True, False])
async def test_a_handler_with_only_frame_arguments_answers_like_one_with_extracted_ones(
    ref: bool, concurrency: WsConcurrency | None
) -> None:
    @ws_controller("/twins", concurrency=concurrency)
    class Twins:
        @on_message("local", reply="always" if not ref else "auto")
        async def local(self, ws: WebSocket, body: Json[Item]) -> dict:
            return _work(body)

        @on_message("general", reply="always" if not ref else "auto")
        async def general(self, ws: WebSocket, q: Query[str], body: Json[Item], s: Depends[Session]) -> dict:
            assert (q, type(s)) == ("yes", Session)
            return _work(body)

        @on_message("chained", reply="always" if not ref else "auto")
        @use_interceptors(Passing)
        async def chained(self, ws: WebSocket, body: Json[Item]) -> dict:
            return _work(body)

    async def answers(event: str) -> list[Any]:
        async with WsTestClient(app).connect("/twins", query_string="q=yes") as ws:
            out = []
            for number, frame in enumerate(FRAMES):
                await ws.send_json({"event": event, **frame, **({"ref": number} if ref else {})})
                out.append(str(await ws.receive_json()).replace(event, "<event>"))
            return out

    app = _app(Twins, providers=(Session,))
    local = await answers("local")

    assert len(set(local)) >= 5  # successes and several kinds of failure
    assert local == await answers("general") == await answers("chained")


def test_a_validator_that_breaks_is_not_reported_as_a_validation_error() -> None:
    class Broken:
        strategy = "native"
        has_strict_model = False

        def validate(self, payload: Any) -> Any:
            raise RuntimeError("bug in the validator")

    compiled: Any = SimpleNamespace(payload_adapter=Broken())
    with pytest.raises(RuntimeError, match="bug in the validator"):
        runtime._validate_payload(compiled, InboundFrame("x", {}))


async def test_a_socket_without_an_app_encoder_uses_the_active_one() -> None:
    sent: list[Any] = []

    async def send(message: Any) -> None:
        sent.append(message)

    async def receive() -> Any: ...

    ws = WebSocket(scope={}, receive=receive, send=send, path_template="/", path_params={})
    await ws.accept()
    await ws.send_json({"a": 1})

    assert sent[-1] == {"type": "websocket.send", "text": '{"a":1}'}


# -- Guards: a kept instance is reused, anything else is resolved per frame --------------------------


@pytest.mark.parametrize(
    ("scope", "expected"),
    [
        (Scope.SINGLETON, 1),
        (Scope.REQUEST, 2),  # one per connection
        (Scope.TRANSIENT, 6),  # one per frame
    ],
)
async def test_a_message_guard_lives_as_long_as_its_scope(scope: Scope, expected: int) -> None:
    built: list[Any] = []

    @injectable(scope=scope)
    class Guard:
        def __init__(self) -> None:
            built.append(self)

        async def can_activate(self, ctx: Any) -> bool:
            return ctx.payload != "deny"

    @ws_controller("/guarded")
    class Gateway:
        @on_message("x")
        @use_guards(Guard)
        async def x(self, body: Json[str]) -> str:
            return body

    app = _app(Gateway, providers=(Guard,))
    for _ in range(2):
        async with WsTestClient(app).connect("/guarded") as ws:
            for body, code in (("a", None), ("deny", "forbidden"), ("b", None)):
                await ws.send_event("x", body, ref="r")
                answer = await ws.receive_json()
                assert answer.get("error", {}).get("code") == code

    assert len(built) == expected


@pytest.mark.parametrize(
    ("scope", "expected"),
    [(Scope.SINGLETON, 1), (Scope.REQUEST, 2), (Scope.TRANSIENT, 6)],
)
async def test_a_message_interceptor_lives_as_long_as_its_scope(scope: Scope, expected: int) -> None:
    built: list[Any] = []

    @injectable(scope=scope)
    class Inner:
        def __init__(self) -> None:
            built.append(self)

        async def intercept(self, ctx: Any, call_handler: Any) -> Any:
            return f"inner({await call_handler.handle()})"

    @injectable()
    class Outer:
        async def intercept(self, ctx: Any, call_handler: Any) -> Any:
            return f"outer({await call_handler.handle()})"

    @ws_controller("/wrapped")
    class Gateway:
        @on_message("x")
        @use_interceptors(Outer, Inner)
        async def x(self, body: Json[str]) -> str:
            return body

    app = _app(Gateway, providers=(Outer, Inner))
    for _ in range(2):
        async with WsTestClient(app).connect("/wrapped") as ws:
            for body in ("a", "b", "c"):
                assert await ws.request("x", body) == f"outer(inner({body}))"

    assert len(built) == expected


async def test_a_replaced_singleton_interceptor_takes_effect_on_an_open_connection() -> None:
    @injectable()
    class Tag:
        name = "old"

        async def intercept(self, ctx: Any, call_handler: Any) -> Any:
            return f"{self.name}:{await call_handler.handle()}"

    @ws_controller("/swap")
    class Gateway:
        @on_message("x")
        @use_interceptors(Tag)
        async def x(self) -> str:
            return "ran"

    app = _app(Gateway, providers=(Tag,))
    async with WsTestClient(app).connect("/swap") as ws:
        assert await ws.request("x") == "old:ran"
        replacement = Tag()
        replacement.name = "new"
        app.container.set_singleton(Tag, replacement)
        assert await ws.request("x") == "new:ran"


async def test_a_replaced_singleton_guard_takes_effect_on_an_open_connection() -> None:
    @injectable()
    class Guard:
        allow = True

        async def can_activate(self, ctx: Any) -> bool:
            return self.allow

    @ws_controller("/swap")
    class Gateway:
        @on_message("x")
        @use_guards(Guard)
        async def x(self) -> str:
            return "ran"

    app = _app(Gateway, providers=(Guard,))
    async with WsTestClient(app).connect("/swap") as ws:
        await ws.send_event("x", ref=1)
        assert (await ws.receive_json())["ok"] is True
        closed = Guard()
        closed.allow = False
        app._container.set_singleton(Guard, closed)
        await ws.send_event("x", ref=2)
        assert (await ws.receive_json())["ok"] is False


# -- The frame's request context -----------------------------------------------------------------------


@pytest.mark.parametrize("handler", ["Gateway.x", None])
@pytest.mark.parametrize("labels", [{}, {"controller": "Gateway", "module": "App", "handler": "outer"}])
@pytest.mark.parametrize("baggage", [None, {"tenant": "t1", "event": "outer"}])
def test_the_frame_context_is_the_connection_context_child(handler: Any, labels: Any, baggage: Any) -> None:
    connection = RequestContext("websocket", None, "/p", route="/{x}", baggage=baggage, **labels)
    connection._lease = object()
    connection._on_finish = [lambda: None]  # the connection's own: never run by a frame

    fast = connection._message("evt", handler)
    general = connection.child("websocket", handler=handler, baggage={"event": "evt"})
    general._lease = connection._lease

    for slot in RequestContext.__slots__:
        if slot != "started_at":
            assert getattr(fast, slot) == getattr(general, slot), slot
    assert fast.request_id == connection.request_id
    assert fast._on_finish is None
    assert connection._baggage == baggage


async def test_frames_do_not_share_a_context() -> None:
    seen: list[Any] = []

    @ws_controller("/ctx")
    class Gateway:
        @on_message("x")
        async def x(self, body: Json[int]) -> None:
            context = _CURRENT.get()
            assert context is not None
            context.baggage["mine"] = body
            seen.append(context)

    async with WsTestClient(_app(Gateway)).connect("/ctx") as ws:
        for number in range(2):
            await ws.send_event("x", number, ref=number)
            await ws.receive_json()

    assert [context.baggage for context in seen] == [{"event": "x", "mine": 0}, {"event": "x", "mine": 1}]
    assert seen[0].parent is seen[1].parent and "mine" not in seen[0].parent.baggage

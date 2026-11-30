"""The request context through a real app: injection, propagation, ids, isolation, mounts (F18)."""

from __future__ import annotations

import asyncio
from typing import Any, AsyncIterator

import pytest

from lauren import (
    BackgroundTaskStarted,
    BackgroundTasks,
    EventStream,
    ExecutionContext,
    Lauren,
    LaurenFactory,
    ModuleRef,
    ObservabilityConfig,
    RequestComplete,
    RequestContext,
    RequestFinished,
    RequestReceived,
    RequestRouted,
    Response,
    Scope,
    SignalBus,
    controller,
    current_context,
    get,
    injectable,
    module,
    use_guards,
    use_interceptors,
)
from lauren.exceptions import LifecycleViolationError, StartupError
from lauren.routing import RoutingConfig
from lauren.logging import InMemoryLogger, LogLevel
from lauren.testing import AsyncTestClient, TestClient
from lauren.types import Headers, Request

from .observability_helpers import of

TRACEPARENT = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"


def build(*controllers: type, providers: list[Any] | None = None, **options: Any) -> Any:
    @module(controllers=list(controllers), providers=providers or [])
    class AppModule:
        pass

    return LaurenFactory.create(AppModule, **options)


# ---------------------------------------------------------------------------
# Injection and lookup
# ---------------------------------------------------------------------------


def test_the_injected_context_is_the_current_context_with_the_route_template() -> None:
    seen: dict[str, Any] = {}

    @controller("/users")
    class Users:
        @get("/{id}")
        async def one(self, id: str, ctx: RequestContext) -> dict:
            seen["injected"] = ctx
            seen["current"] = current_context()
            return {"route": ctx.route, "path": ctx.path, "method": ctx.method, "kind": ctx.kind}

    with TestClient(build(Users)) as client:
        body = client.get("/users/42").json()

    assert seen["injected"] is seen["current"]
    assert body == {"route": "/users/{id}", "path": "/users/42", "method": "GET", "kind": "http"}


def test_handler_controller_and_module_labels_are_low_cardinality_names() -> None:
    @controller("/users")
    class Users:
        @get("/{id}")
        async def one(self, id: str, ctx: RequestContext) -> dict:
            return {"handler": ctx.handler, "controller": ctx.controller, "module": ctx.module}

    with TestClient(build(Users)) as client:
        body = client.get("/users/42").json()

    assert body == {"handler": "Users.one", "controller": "Users", "module": "AppModule"}


def test_a_sync_handler_sees_the_same_context_in_its_worker_thread() -> None:
    seen: dict[str, Any] = {}

    @controller("/sync")
    class Sync:
        @get("/{id}")
        def one(self, id: str, ctx: RequestContext) -> dict:
            seen["current"] = current_context()
            seen["ctx"] = ctx
            return {}

    with TestClient(build(Sync)) as client:
        client.get("/sync/1")

    assert seen["current"] is seen["ctx"] and seen["ctx"] is not None


def test_library_code_reads_the_context_without_being_handed_it() -> None:
    @injectable()
    class Audit:
        def label(self) -> str:
            ctx = current_context()
            return f"{ctx.route}|{ctx.request_id}" if ctx else "none"

    @controller("/a")
    class A:
        def __init__(self, audit: Audit) -> None:
            self._audit = audit

        @get("/x")
        async def x(self) -> dict:
            return {"label": self._audit.label()}

    with TestClient(build(A, providers=[Audit])) as client:
        label = client.get("/a/x", headers={"x-request-id": "rid-1"}).json()["label"]

    assert label == "/a/x|rid-1"
    assert current_context() is None


def test_execution_context_carries_the_request_context_for_guards_and_interceptors() -> None:
    seen: dict[str, Any] = {}

    class Guard:
        async def can_activate(self, ctx: ExecutionContext) -> bool:
            seen["guard"] = ctx.request_context
            return True

    @injectable()
    class Spy:
        async def intercept(self, ctx: ExecutionContext, call_handler: Any) -> Response:
            seen["interceptor"] = ctx.request_context
            return await call_handler.handle()

    @use_interceptors(Spy)
    @use_guards(Guard)
    @controller("/g")
    class G:
        @get("/x")
        async def x(self, ctx: RequestContext) -> dict:
            seen["handler"] = ctx
            return {}

    with TestClient(build(G, providers=[Spy])) as client:
        client.get("/g/x")

    assert seen["guard"] is seen["handler"] is seen["interceptor"]
    assert seen["guard"].route == "/g/x"


def test_a_guard_writes_baggage_that_the_handler_and_library_code_read() -> None:
    class TenantGuard:
        async def can_activate(self, ctx: ExecutionContext) -> bool:
            ctx.request_context.baggage["tenant_id"] = ctx.request.headers.get("x-tenant")
            return True

    @use_guards(TenantGuard)
    @controller("/t")
    class T:
        @get("/x")
        async def x(self) -> dict:
            return {"tenant": current_context().baggage["tenant_id"]}

    with TestClient(build(T)) as client:
        assert client.get("/t/x", headers={"x-tenant": "acme"}).json() == {"tenant": "acme"}
        assert client.get("/t/x", headers={"x-tenant": "globex"}).json() == {"tenant": "globex"}


def test_baggage_does_not_leak_between_requests() -> None:
    @controller("/b")
    class B:
        @get("/x")
        async def x(self, ctx: RequestContext) -> dict:
            before = dict(ctx.baggage)
            ctx.baggage["seen"] = True
            return {"before": before}

    with TestClient(build(B)) as client:
        assert client.get("/b/x").json() == {"before": {}}
        assert client.get("/b/x").json() == {"before": {}}


def test_a_context_subclass_annotation_is_injected_too() -> None:
    class Custom(RequestContext):
        __slots__ = ()

    @controller("/c")
    class C:
        @get("/x")
        async def x(self, ctx: RequestContext) -> dict:
            return {"type": type(ctx).__name__}

    with TestClient(build(C)) as client:
        assert client.get("/c/x").json() == {"type": "RequestContext"}


async def test_a_direct_handle_call_gets_a_detached_context() -> None:
    @controller("/d")
    class D:
        @get("/x")
        async def x(self, ctx: RequestContext) -> dict:
            return {"kind": ctx.kind, "path": ctx.path, "current": current_context() is None}

    app = build(D)
    await app.startup()

    response = await app.handle(Request(method="GET", path="/d/x"))

    assert response.status == 200
    assert response.body == b'{"kind":"http","path":"/d/x","current":true}'


# ---------------------------------------------------------------------------
# Streaming, background tasks
# ---------------------------------------------------------------------------


def test_a_streamed_body_runs_under_the_request_context() -> None:
    seen: list[Any] = []

    @controller("/s")
    class S:
        @get("/events")
        async def events(self) -> EventStream:
            async def produce() -> AsyncIterator[str]:
                seen.append(current_context())
                yield "one"
                seen.append(current_context())
                yield "two"

            return EventStream(produce())

    with TestClient(build(S)) as client:
        client.get("/s/events")

    assert len(seen) == 2
    assert seen[0] is seen[1] and seen[0].route == "/s/events"


def test_a_background_task_runs_under_a_child_context_linked_to_the_request() -> None:
    seen: dict[str, Any] = {}

    def task() -> None:
        seen["ctx"] = current_context()

    async def async_task() -> None:
        seen["async_ctx"] = current_context()

    @controller("/bg")
    class Bg:
        @get("/x")
        async def x(self, ctx: RequestContext, tasks: BackgroundTasks) -> dict:
            seen["request"] = ctx
            tasks.add_task(task)
            tasks.add_task(async_task)
            return {}

    app = build(Bg)
    with TestClient(app) as client, client.capture(BackgroundTaskStarted) as events:
        client.get("/bg/x", headers={"x-request-id": "bg-rid", "traceparent": TRACEPARENT})

    request = seen["request"]
    for key in ("ctx", "async_ctx"):
        child = seen[key]
        assert child.kind == "background"
        assert child.parent is request
        assert child.request_id == request.request_id == "bg-rid"
        assert child.route == "/bg/x"
        assert child.trace.trace_id == request.trace.trace_id
        assert child.trace.parent_id != request.trace.parent_id
    assert seen["ctx"].handler.endswith("task")
    assert [event.context for event in events] == [seen["ctx"], seen["async_ctx"]]
    assert current_context() is None


def test_a_background_tasks_baggage_is_a_snapshot_of_the_requests() -> None:
    seen: dict[str, Any] = {}

    def task() -> None:
        seen["baggage"] = dict(current_context().baggage)
        current_context().baggage["task_only"] = True

    @controller("/bg")
    class Bg:
        @get("/x")
        async def x(self, ctx: RequestContext, tasks: BackgroundTasks) -> dict:
            ctx.baggage["tenant"] = "acme"
            tasks.add_task(task)
            seen["request"] = ctx
            return {}

    with TestClient(build(Bg)) as client:
        client.get("/bg/x")

    assert seen["baggage"] == {"tenant": "acme"}
    assert "task_only" not in seen["request"].baggage


# ---------------------------------------------------------------------------
# Unmatched routes, ids, trace
# ---------------------------------------------------------------------------


def test_a_404_and_a_405_carry_the_unmatched_label_and_emit_no_routed_event() -> None:
    @controller("/known")
    class Known:
        @get("/x")
        async def x(self) -> dict:
            return {}

    app = build(Known)
    with TestClient(app) as client, client.capture(RequestRouted, RequestComplete, RequestFinished) as events:
        assert client.get("/nope/123").status_code == 404
        assert client.post("/known/x").status_code == 405

    assert of(events, RequestRouted) == []
    assert [event.route for event in of(events, RequestComplete)] == ["<unmatched>", "<unmatched>"]
    finished = of(events, RequestFinished)
    assert [event.status for event in finished] == [404, 405]
    assert [event.context.route for event in finished] == ["<unmatched>", "<unmatched>"]
    assert all(event.context.path != "<unmatched>" for event in finished)


def test_the_unmatched_label_is_configurable() -> None:
    app = build(observability=ObservabilityConfig(unmatched_route_label="no-route"))
    with TestClient(app) as client, client.capture(RequestFinished) as events:
        client.get("/anything")

    assert events[0].context.route == "no-route"


def test_a_trailing_slash_redirect_is_unmatched() -> None:
    @controller("/r")
    class R:
        @get("/x")
        async def x(self) -> dict:
            return {}

    app = build(R, routing=RoutingConfig(trailing_slash="redirect"))
    with TestClient(app) as client, client.capture(RequestFinished) as events:
        response = client.get("/r/x/", follow_redirects=False)

    assert response.status_code in (301, 307, 308)
    assert events[0].context.route == "<unmatched>"


def test_a_request_answered_before_routing_is_unmatched() -> None:
    from lauren import middleware

    @middleware()
    class ShortCircuit:
        async def dispatch(self, request: Request, call_next: Any) -> Response:
            return Response(b"stop", status=429)

    @controller("/m")
    class M:
        @get("/x")
        async def x(self) -> dict:
            return {}

    app = build(M, global_middlewares=[ShortCircuit])
    with TestClient(app) as client, client.capture(RequestComplete, RequestFinished) as events:
        assert client.get("/m/x").status_code == 429

    assert of(events, RequestComplete)[0].route == "<unmatched>"
    assert of(events, RequestFinished)[0].context.route == "<unmatched>"


def test_echo_request_id_echoes_a_valid_inbound_id_and_mints_otherwise() -> None:
    @controller("/e")
    class E:
        @get("/x")
        async def x(self) -> dict:
            return {}

    app = build(E, observability=ObservabilityConfig(echo_request_id=True))
    with TestClient(app) as client:
        echoed = client.get("/e/x", headers={"x-request-id": "client-chosen-1"})
        minted = client.get("/e/x")
        replaced = client.get("/e/x", headers={"x-request-id": "bad id with spaces"})
        missing = client.get("/missing")
        another = client.get("/e/x")

    assert echoed.headers["x-request-id"] == "client-chosen-1"
    assert len(minted.headers["x-request-id"]) == 32
    assert (
        replaced.headers["x-request-id"] != "bad id with spaces"
        and len(replaced.headers["x-request-id"]) == 32
    )
    assert len(missing.headers["x-request-id"]) == 32  # error responses are stamped too
    assert minted.headers["x-request-id"] != another.headers["x-request-id"]


def test_the_request_id_header_name_and_factory_are_configurable() -> None:
    counter = iter(range(1, 100))

    @controller("/e")
    class E:
        @get("/x")
        async def x(self, ctx: RequestContext) -> dict:
            return {"id": ctx.request_id}

    config = ObservabilityConfig(
        request_id_header="X-Correlation-Id",
        echo_request_id=True,
        request_id_factory=lambda: f"req-{next(counter)}",
    )
    with TestClient(build(E, observability=config)) as client:
        first = client.get("/e/x")
        second = client.get("/e/x", headers={"x-correlation-id": "mine"})

    assert first.headers["x-correlation-id"] == "req-1" and first.json() == {"id": "req-1"}
    assert second.headers["x-correlation-id"] == "mine" and second.json() == {"id": "mine"}


def test_echo_never_overrides_a_header_the_application_set() -> None:
    @controller("/e")
    class E:
        @get("/x")
        async def x(self) -> Response:
            return Response(b"{}", headers=Headers([("x-request-id", "app-set")]))

    with TestClient(build(E, observability=ObservabilityConfig(echo_request_id=True))) as client:
        assert client.get("/e/x").headers["x-request-id"] == "app-set"


def test_echo_does_not_mutate_a_response_the_handler_shares_between_requests() -> None:
    shared = Response(b'{"shared":true}', headers=Headers([("content-type", "application/json")]))

    @controller("/e")
    class E:
        @get("/x")
        async def x(self) -> Response:
            return shared

    with TestClient(build(E, observability=ObservabilityConfig(echo_request_id=True))) as client:
        first = client.get("/e/x").headers["x-request-id"]
        second = client.get("/e/x").headers["x-request-id"]

    assert first != second
    assert "x-request-id" not in shared.headers


def test_the_default_config_adds_no_header_and_mints_nothing() -> None:
    minted: list[int] = []

    @controller("/e")
    class E:
        @get("/x")
        async def x(self) -> dict:
            return {}

    app = build(E, observability=ObservabilityConfig(request_id_factory=lambda: minted.append(1) or "x"))
    with TestClient(app) as client:
        response = client.get("/e/x")

    assert "x-request-id" not in response.headers
    assert minted == []


def test_the_inbound_trace_context_is_available_to_the_handler() -> None:
    @controller("/tr")
    class Tr:
        @get("/x")
        async def x(self, ctx: RequestContext) -> dict:
            trace = ctx.trace
            return (
                {"trace": trace.trace_id, "parent": trace.parent_id, "sampled": trace.sampled}
                if trace
                else {}
            )

    with TestClient(build(Tr)) as client:
        traced = client.get("/tr/x", headers={"traceparent": TRACEPARENT}).json()
        untraced = client.get("/tr/x").json()
        garbage = client.get("/tr/x", headers={"traceparent": "garbage"}).json()

    assert traced == {
        "trace": "4bf92f3577b34da6a3ce929d0e0e4736",
        "parent": "00f067aa0ba902b7",
        "sampled": True,
    }
    assert untraced == {} and garbage == {}


# ---------------------------------------------------------------------------
# Events carry the context
# ---------------------------------------------------------------------------


def test_events_carry_the_same_context_object() -> None:
    @controller("/ev")
    class Ev:
        @get("/{id}")
        async def x(self, id: str) -> dict:
            return {}

    app = build(Ev)
    with TestClient(app) as client:
        with client.capture(RequestReceived, RequestRouted, RequestComplete, RequestFinished) as events:
            client.get("/ev/9")

    contexts = {id(event.context) for event in events}
    assert len(contexts) == 1
    routed = of(events, RequestRouted)[0]
    assert (routed.route, routed.handler, routed.controller) == ("/ev/{id}", "Ev.x", "Ev")


# ---------------------------------------------------------------------------
# Isolation
# ---------------------------------------------------------------------------


async def test_two_apps_served_concurrently_never_see_each_others_context() -> None:
    gate = asyncio.Event()
    arrived = asyncio.Event()
    inside = 0
    seen: dict[str, Any] = {}

    def make(name: str) -> Any:
        @controller(f"/{name}")
        class Ctl:
            @get("/x")
            async def x(self, ctx: RequestContext) -> dict:
                nonlocal inside
                inside += 1
                if inside == 2:
                    arrived.set()
                await gate.wait()
                seen[name] = (ctx, current_context())
                return {"route": current_context().route}

        return build(Ctl)

    app_a, app_b = make("a"), make("b")
    async with AsyncTestClient(app_a) as client_a, AsyncTestClient(app_b) as client_b:
        first = asyncio.create_task(client_a.get("/a/x"))
        second = asyncio.create_task(client_b.get("/b/x"))
        await asyncio.wait_for(arrived.wait(), timeout=10)
        assert current_context() is None  # nothing leaked into this task meanwhile
        gate.set()
        responses = await asyncio.gather(first, second)

    assert [r.json()["route"] for r in responses] == ["/a/x", "/b/x"]
    assert seen["a"][0] is seen["a"][1] and seen["b"][0] is seen["b"][1]
    assert seen["a"][0] is not seen["b"][0]
    assert current_context() is None


async def test_the_slot_is_empty_again_after_every_kind_of_request() -> None:
    @controller("/o")
    class O:
        @get("/ok")
        async def ok(self) -> dict:
            return {}

        @get("/boom")
        async def boom(self) -> dict:
            raise RuntimeError("boom")

    async with AsyncTestClient(build(O)) as client:
        for path in ("/o/ok", "/o/boom", "/o/missing"):
            await client.get(path)
            assert current_context() is None


async def test_concurrent_requests_each_get_their_own_context() -> None:
    @controller("/c")
    class C:
        @get("/{n}")
        async def x(self, n: str, ctx: RequestContext) -> dict:
            await asyncio.sleep(0)
            ctx.baggage["n"] = n
            await asyncio.sleep(0)
            return {"n": n, "baggage": current_context().baggage["n"], "id": ctx.request_id}

    async with AsyncTestClient(build(C)) as client:
        responses = await asyncio.gather(*(client.get(f"/c/{n}") for n in range(20)))

    bodies = [r.json() for r in responses]
    assert [b["n"] for b in bodies] == [str(n) for n in range(20)]
    assert all(b["baggage"] == b["n"] for b in bodies)
    assert len({b["id"] for b in bodies}) == 20


# ---------------------------------------------------------------------------
# Mounts
# ---------------------------------------------------------------------------


def test_a_mounted_lauren_app_keeps_the_request_id_and_prefixes_the_route() -> None:
    @controller("/items")
    class Items:
        @get("/{id}")
        async def one(self, id: str, ctx: RequestContext) -> dict:
            return {"route": ctx.route, "id": ctx.request_id, "parent_kind": ctx.parent.kind}

    sub = build(Items)
    parent = build(mounts={"/api": sub})
    with TestClient(parent) as client:
        body = client.get("/api/items/5", headers={"x-request-id": "mount-rid"}).json()

    assert body == {"route": "/api/items/{id}", "id": "mount-rid", "parent_kind": "http"}


def test_the_sub_app_emits_on_its_own_bus_with_the_prefixed_route() -> None:
    @controller("/items")
    class Items:
        @get("/{id}")
        async def one(self, id: str) -> dict:
            return {}

    sub = build(Items)
    parent = build(mounts={"/api": sub})
    sub_events: list[RequestFinished] = []
    sub.signals.on(RequestFinished)(sub_events.append)
    with TestClient(parent) as client, client.capture(RequestFinished) as parent_events:
        client.get("/api/items/5")

    assert [e.context.route for e in sub_events] == ["/api/items/{id}"]
    assert parent_events == []


def test_a_nested_mount_accumulates_prefixes() -> None:
    @controller("/leaf")
    class Leaf:
        @get("/x")
        async def x(self, ctx: RequestContext) -> dict:
            return {"route": ctx.route}

    inner = build(Leaf)
    middle = build(mounts={"/inner": inner})
    outer = build(mounts={"/middle": middle})
    with TestClient(outer) as client:
        assert client.get("/middle/inner/leaf/x").json() == {"route": "/middle/inner/leaf/x"}


async def test_a_foreign_asgi_mount_sees_the_mount_label() -> None:
    seen: dict[str, Any] = {}

    async def foreign(scope: dict, receive: Any, send: Any) -> None:
        context = current_context()
        seen["route"] = context.route
        seen["path"] = context.path
        seen["id"] = context.request_id
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    parent = build(mounts={"/legacy": foreign})
    async with AsyncTestClient(parent) as client:
        response = await client.get("/legacy/thing", headers={"x-request-id": "foreign-1"})

    assert response.status_code == 204
    assert seen == {"route": "<mount:/legacy>", "path": "/legacy/thing", "id": "foreign-1"}
    assert current_context() is None


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------


def test_the_request_log_line_carries_route_and_request_id() -> None:
    log = InMemoryLogger(level=LogLevel.DEBUG)

    @controller("/l")
    class L:
        @get("/{id}")
        async def x(self, id: str) -> dict:
            return {}

    with TestClient(build(L, logger=log)) as client:
        client.get("/l/3", headers={"x-request-id": "log-1"})
        client.get("/nowhere")

    lines = [r for r in log.records if r.context == "Request"]
    assert lines[0].extra["route"] == "/l/{id}" and lines[0].extra["request_id"] == "log-1"
    assert lines[0].extra["path"] == "/l/3"
    assert lines[1].extra["route"] == "<unmatched>"


def test_filtered_request_logs_never_mint_an_id() -> None:
    minted: list[int] = []

    @controller("/l")
    class L:
        @get("/x")
        async def x(self) -> dict:
            return {}

    log = InMemoryLogger(level=LogLevel.ERROR)
    app = build(
        L, logger=log, observability=ObservabilityConfig(request_id_factory=lambda: minted.append(1) or "x")
    )
    with TestClient(app) as client:
        client.get("/l/x")

    assert minted == []


# ---------------------------------------------------------------------------
# Context scopes, ModuleRef
# ---------------------------------------------------------------------------


async def test_app_context_scope_gives_a_job_the_same_correlation() -> None:
    app = build(observability=ObservabilityConfig(request_id_factory=lambda: "job-minted"))

    async with app.context_scope("job", name="nightly", traceparent=TRACEPARENT, baggage={"k": 1}) as ctx:
        assert current_context() is ctx
        assert ctx.kind == "job" and ctx.path == "nightly"
        assert ctx.request_id == "job-minted"
        assert ctx.trace.trace_id == "4bf92f3577b34da6a3ce929d0e0e4736"
        assert ctx.baggage == {"k": 1}

    assert current_context() is None


@injectable(scope=Scope.REQUEST)
class PerRequest:
    pass


@injectable()
class Locator:
    def __init__(self, refs: ModuleRef) -> None:
        self.refs = refs


def test_module_ref_resolves_a_request_scoped_token_inside_a_request() -> None:
    seen: dict[str, Any] = {}

    @controller("/r")
    class R:
        def __init__(self, locator: Locator) -> None:
            self._locator = locator

        @get("/x")
        async def x(self, injected: PerRequest) -> dict:
            first = await self._locator.refs.resolve(PerRequest)
            second = await self._locator.refs.resolve(PerRequest)
            seen["same"] = first is second is injected
            return {}

    with TestClient(build(R, providers=[Locator, PerRequest])) as client:
        assert client.get("/r/x").status_code == 200

    assert seen["same"] is True


def test_a_request_scoped_dynamic_resolution_is_torn_down_with_the_request() -> None:
    closed: list[int] = []

    @injectable(scope=Scope.REQUEST)
    class Closing:
        async def aclose(self) -> None:
            closed.append(1)

    @controller("/r")
    class R:
        def __init__(self, locator: Locator) -> None:
            self._locator = locator

        @get("/x")
        async def x(self) -> dict:
            await self._locator.refs.resolve(Closing)
            assert closed == []
            return {}

    with TestClient(build(R, providers=[Locator, Closing])) as client:
        client.get("/r/x")

    assert closed == [1]


async def test_a_request_scoped_token_is_still_refused_outside_a_request() -> None:
    app = build(providers=[Locator, PerRequest])
    refs = (await app.container.resolve(Locator)).refs

    with pytest.raises(LifecycleViolationError) as excinfo:
        await refs.resolve(PerRequest)

    assert excinfo.value.detail["reason"] == "request_scope_unavailable"


def test_a_background_task_cannot_resolve_a_request_scoped_token() -> None:
    outcome: dict[str, Any] = {}

    @controller("/r")
    class R:
        def __init__(self, locator: Locator) -> None:
            self._locator = locator

        @get("/x")
        async def x(self, tasks: BackgroundTasks) -> dict:
            async def later() -> None:
                try:
                    await self._locator.refs.resolve(PerRequest)
                except LifecycleViolationError as exc:
                    outcome["reason"] = exc.detail["reason"]

            tasks.add_task(later)
            return {}

    with TestClient(build(R, providers=[Locator, PerRequest])) as client:
        client.get("/r/x")

    assert outcome == {"reason": "request_scope_unavailable"}


# ---------------------------------------------------------------------------
# Configuration plumbing
# ---------------------------------------------------------------------------


def test_an_invalid_observability_config_fails_startup() -> None:
    with pytest.raises(StartupError) as excinfo:
        build(observability=ObservabilityConfig(server_timing="loud"))  # type: ignore[arg-type]

    assert excinfo.value.detail["reason"] == "observability_config"
    assert excinfo.value.detail["field"] == "server_timing"


def test_the_lauren_application_passes_the_config_through() -> None:
    app = Lauren(
        observability=ObservabilityConfig(echo_request_id=True),
        signals=SignalBus(),
    )

    @app.get("/ping")
    async def ping() -> dict:
        return {}

    with TestClient(app) as client:
        assert len(client.get("/ping").headers["x-request-id"]) == 32

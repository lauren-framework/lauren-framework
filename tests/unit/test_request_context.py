"""``RequestContext``, ``ObservabilityConfig``, the context slot and ``SignalBus.wants``."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from lauren import (
    LifecycleEvent,
    ObservabilityConfig,
    RequestComplete,
    RequestContext,
    RequestFinished,
    RequestReceived,
    SignalBus,
    TraceContext,
    current_context,
    require_context,
)
from lauren._context import (
    DEFAULT_RUNTIME,
    ContextScope,
    ObservabilityRuntime,
    ScopeRef,
    check_observability_config,
    header_value,
    header_values,
)
from lauren.exceptions import StartupError

TRACEPARENT = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"


def make(
    headers: Any = None, *, runtime: ObservabilityRuntime | None = None, **kwargs: Any
) -> RequestContext:
    context = RequestContext("http", "GET", "/users/7", runtime=runtime, **kwargs)
    context._hdr = headers
    return context


def runtime(**options: Any) -> ObservabilityRuntime:
    return ObservabilityRuntime(ObservabilityConfig(**options), SignalBus())


# ---------------------------------------------------------------------------
# Request id
# ---------------------------------------------------------------------------


def test_the_request_id_is_minted_lazily_and_stays_stable() -> None:
    minted: list[str] = []

    def factory() -> str:
        minted.append("id")
        return f"minted-{len(minted)}"

    context = make(runtime=runtime(request_id_factory=factory))

    assert minted == []  # nothing reads it, nothing is minted
    assert context.request_id == "minted-1"
    assert context.request_id == "minted-1"
    assert minted == ["id"]


def test_the_default_id_is_a_uuid_hex() -> None:
    rid = make().request_id

    assert len(rid) == 32 and int(rid, 16) >= 0


def test_a_valid_inbound_id_is_adopted() -> None:
    context = make([(b"host", b"x"), (b"x-request-id", b"abc.DEF_123:4-5")])

    assert context.request_id == "abc.DEF_123:4-5"
    assert context._baggage is None


@pytest.mark.parametrize(
    "bad",
    [b"has space", b"line\r\nbreak", b"a" * 129, b"semi;colon", b"slash/ed", b"", "ünï".encode("latin-1")],
)
def test_an_invalid_inbound_id_is_replaced_and_kept_in_baggage(bad: bytes) -> None:
    context = make([(b"x-request-id", bad)])

    rid = context.request_id

    assert rid != bad.decode("latin-1")
    assert len(rid) == 32
    assert context.baggage["inbound_request_id"] == bad.decode("latin-1")


def test_an_inbound_id_of_exactly_128_characters_is_accepted() -> None:
    context = make([(b"x-request-id", b"a" * 128)])

    assert context.request_id == "a" * 128


def test_an_oversized_rejected_id_is_truncated_in_baggage() -> None:
    context = make([(b"x-request-id", b"a b" * 500)])

    context.request_id

    assert len(context.baggage["inbound_request_id"]) == 256


def test_trust_off_ignores_the_inbound_id_but_keeps_it() -> None:
    context = make([(b"x-request-id", b"client-id")], runtime=runtime(trust_inbound_request_id=False))

    assert context.request_id != "client-id"
    assert context.baggage["inbound_request_id"] == "client-id"


def test_the_header_name_is_configurable_and_case_insensitive() -> None:
    context = make([(b"X-Correlation-ID", b"corr-1")], runtime=runtime(request_id_header="X-Correlation-Id"))

    assert context.request_id == "corr-1"


def test_a_child_shares_its_parents_id() -> None:
    parent = make([(b"x-request-id", b"parent-id")])

    child = parent.child("background")

    assert child.request_id == "parent-id"
    assert child.parent is parent


def test_an_explicit_request_id_wins() -> None:
    assert RequestContext("job", request_id="job-9").request_id == "job-9"


# ---------------------------------------------------------------------------
# Trace
# ---------------------------------------------------------------------------


def test_the_trace_is_parsed_lazily_from_the_header() -> None:
    context = make([(b"traceparent", TRACEPARENT.encode()), (b"tracestate", b"a=1"), (b"tracestate", b"b=2")])

    trace = context.trace

    assert trace == TraceContext.parse(TRACEPARENT, "a=1,b=2")
    assert context.trace is trace  # parsed once


def test_no_or_invalid_traceparent_is_none() -> None:
    assert make([(b"host", b"x")]).trace is None
    assert make([(b"traceparent", b"nonsense")]).trace is None
    assert make(None).trace is None


def test_a_child_continues_the_trace_with_a_new_span() -> None:
    parent = make([(b"traceparent", TRACEPARENT.encode())])

    child = parent.child("background")

    assert child.trace is not None and parent.trace is not None
    assert child.trace.trace_id == parent.trace.trace_id
    assert child.trace.parent_id != parent.trace.parent_id


def test_a_child_of_an_untraced_context_has_no_trace() -> None:
    assert make().child("background").trace is None


def test_an_explicit_traceparent_is_parsed_at_construction() -> None:
    context = RequestContext("job", traceparent=TRACEPARENT, tracestate="v=1")

    assert context.trace == TraceContext.parse(TRACEPARENT, "v=1")


def test_headers_can_come_from_a_lauren_headers_object() -> None:
    from lauren.types import Headers

    headers = Headers([("X-Request-Id", "from-headers"), ("tracestate", "a=1"), ("tracestate", "b=2")])

    assert header_value(headers, "x-request-id") == "from-headers"
    assert header_values(headers, "tracestate") == ["a=1", "b=2"]
    assert make(headers).request_id == "from-headers"


def test_raw_header_lookup_handles_upper_case_names_and_misses() -> None:
    raw = [(b"X-Thing", b"v"), (b"other", b"o")]

    assert header_value(raw, "x-thing") == "v"
    assert header_value(raw, "missing") is None
    assert header_values(raw, "x-thing") == ["v"]


# ---------------------------------------------------------------------------
# Fields, labels, baggage, child
# ---------------------------------------------------------------------------


def test_baggage_is_created_on_first_use() -> None:
    context = make()
    assert context._baggage is None

    context.baggage["tenant"] = "acme"

    assert context.baggage == {"tenant": "acme"}


def test_a_child_gets_a_copy_of_the_baggage() -> None:
    parent = make(baggage={"tenant": "acme"})

    child = parent.child("background", baggage={"event": "x"})
    child.baggage["tenant"] = "other"

    assert child.baggage == {"tenant": "other", "event": "x"}
    assert parent.baggage == {"tenant": "acme"}


def test_a_child_without_baggage_stays_lazy() -> None:
    assert make().child("background")._baggage is None


def test_labels_can_be_set_explicitly_and_are_inherited() -> None:
    context = RequestContext("job", handler="Reports.nightly", controller="Reports", module="JobsModule")

    assert (context.handler, context.controller, context.module) == (
        "Reports.nightly",
        "Reports",
        "JobsModule",
    )
    child = context.child("background")
    assert (child.handler, child.controller, child.module) == ("Reports.nightly", "Reports", "JobsModule")
    assert context.child("background", handler="other").handler == "other"


def test_labels_setters_update_one_label_at_a_time() -> None:
    context = RequestContext("job")
    assert (context.handler, context.controller, context.module) == (None, None, None)

    context.handler = "A.b"
    context.controller = "A"
    context.module = "M"

    assert (context.handler, context.controller, context.module) == ("A.b", "A", "M")


def test_child_overrides_and_unknown_overrides() -> None:
    parent = make()
    parent.route = "/users/{id}"

    child = parent.child("websocket", method=None, path="/chat", route="/chat/{room}", request_id="own")

    assert (child.kind, child.method, child.path, child.route, child.request_id) == (
        "websocket",
        None,
        "/chat",
        "/chat/{room}",
        "own",
    )
    assert parent.child().kind == "http"
    assert parent.child("background").route == "/users/{id}"
    with pytest.raises(TypeError, match="unexpected overrides: nope"):
        parent.child("background", nope=1)


def test_a_child_has_its_own_start_time_and_no_deadline_or_scope() -> None:
    parent = make()
    parent.deadline = object()  # type: ignore[assignment]
    parent._lease = ScopeRef({}, {})

    child = parent.child("background")

    assert child.deadline is None
    assert child._lease is None
    assert child.started_at >= parent.started_at


def test_an_unknown_kind_is_rejected() -> None:
    with pytest.raises(ValueError, match="kind must be one of"):
        RequestContext("batch")


def test_the_repr_does_not_mint_an_id() -> None:
    context = make()

    assert "/users/7" in repr(context)
    assert context._request_id is None
    context.route = "/users/{id}"
    context.request_id
    assert "/users/{id}" in repr(context) and "id=" in repr(context)


def test_a_context_is_hashable_and_compares_by_identity() -> None:
    first, second = make(), make()

    assert first != second
    assert len({first, second}) == 2


# ---------------------------------------------------------------------------
# The slot
# ---------------------------------------------------------------------------


def test_there_is_no_context_outside_a_scope() -> None:
    assert current_context() is None
    with pytest.raises(RuntimeError, match="no request context is active"):
        require_context()


def test_context_scope_sets_and_resets_the_slot() -> None:
    with ContextScope("job", name="nightly", request_id="job-1", baggage={"tenant": "acme"}) as context:
        assert current_context() is context
        assert require_context() is context
        assert context.kind == "job" and context.request_id == "job-1"
        assert context.baggage == {"tenant": "acme"}
        assert context.path == "nightly"

    assert current_context() is None


def test_context_scope_resets_on_error() -> None:
    with pytest.raises(ZeroDivisionError):
        with ContextScope("command"):
            raise ZeroDivisionError

    assert current_context() is None


async def test_context_scope_works_as_an_async_context_manager() -> None:
    scope = ContextScope("job", traceparent=TRACEPARENT)
    async with scope as context:
        assert current_context() is context is scope.context
        assert context.trace is not None

    assert current_context() is None


def test_nested_scopes_derive_from_the_enclosing_context() -> None:
    with ContextScope("job", request_id="outer", baggage={"a": 1}) as outer:
        outer.route = "/jobs/{name}"
        with ContextScope("command", handler="Cmd.run", baggage={"b": 2}) as inner:
            assert inner.parent is outer
            assert inner.request_id == "outer"
            assert inner.kind == "command"
            assert inner.route == "/jobs/{name}"
            assert inner.baggage == {"a": 1, "b": 2}
        assert current_context() is outer


def test_a_nested_scope_with_its_own_id_is_a_fresh_context() -> None:
    with ContextScope("job", request_id="outer"):
        with ContextScope("job", request_id="inner") as inner:
            assert inner.parent is None
            assert inner.request_id == "inner"


def test_leaving_a_scope_twice_is_harmless() -> None:
    scope = ContextScope("job")
    scope.__enter__()
    scope.__exit__()
    scope.__exit__()

    assert current_context() is None


async def test_the_slot_is_isolated_between_concurrent_tasks() -> None:
    seen: dict[str, str] = {}
    gate = asyncio.Event()

    async def work(name: str) -> None:
        with ContextScope("job", request_id=name):
            await gate.wait()
            context = current_context()
            assert context is not None
            seen[name] = context.request_id

    tasks = [asyncio.create_task(work(name)) for name in ("a", "b", "c")]
    await asyncio.sleep(0)
    gate.set()
    await asyncio.gather(*tasks)

    assert seen == {"a": "a", "b": "b", "c": "c"}
    assert current_context() is None


async def test_the_context_flows_into_a_worker_thread() -> None:
    import anyio.to_thread

    with ContextScope("job", request_id="threaded"):
        rid = await anyio.to_thread.run_sync(lambda: require_context().request_id)

    assert rid == "threaded"


# ---------------------------------------------------------------------------
# ObservabilityConfig
# ---------------------------------------------------------------------------


def test_the_defaults_are_valid_and_change_nothing() -> None:
    config = check_observability_config(None)

    assert config == ObservabilityConfig()
    obs = ObservabilityRuntime(config, None)
    assert not obs.echo and not obs.timings and not obs.stamps and not obs.server_timing
    assert obs.header == "x-request-id" and obs.trust and obs.unmatched == "<unmatched>"
    assert DEFAULT_RUNTIME.signals is None


@pytest.mark.parametrize(
    ("kwargs", "field"),
    [
        ({"request_id_header": ""}, "request_id_header"),
        ({"request_id_header": "bad header"}, "request_id_header"),
        ({"request_id_header": 5}, "request_id_header"),
        ({"trust_inbound_request_id": "yes"}, "trust_inbound_request_id"),
        ({"echo_request_id": 1}, "echo_request_id"),
        ({"phase_timings": None}, "phase_timings"),
        ({"request_id_factory": "uuid"}, "request_id_factory"),
        ({"unmatched_route_label": ""}, "unmatched_route_label"),
        ({"unmatched_route_label": 3}, "unmatched_route_label"),
        ({"server_timing": "sometimes"}, "server_timing"),
    ],
)
def test_an_invalid_config_is_a_startup_error_naming_the_field(kwargs: dict[str, Any], field: str) -> None:
    with pytest.raises(StartupError) as excinfo:
        check_observability_config(ObservabilityConfig(**kwargs))

    assert excinfo.value.detail["reason"] == "observability_config"
    assert excinfo.value.detail["field"] == field


def test_a_non_config_is_a_startup_error() -> None:
    with pytest.raises(StartupError) as excinfo:
        check_observability_config({"echo_request_id": True})

    assert excinfo.value.detail["field"] == "observability"


@pytest.mark.parametrize(
    ("mode", "debug", "server_timing", "timings"),
    [
        ("off", True, False, False),
        ("debug", False, False, False),
        ("debug", True, True, True),
        ("always", False, True, True),
    ],
)
def test_server_timing_modes_decide_what_is_recorded(
    mode: str, debug: bool, server_timing: bool, timings: bool
) -> None:
    obs = ObservabilityRuntime(ObservabilityConfig(server_timing=mode), None, debug=debug)  # type: ignore[arg-type]

    assert obs.server_timing is server_timing
    assert obs.timings is timings
    assert obs.stamps is server_timing


def test_phase_timings_alone_record_without_stamping() -> None:
    obs = ObservabilityRuntime(ObservabilityConfig(phase_timings=True), None)

    assert obs.timings and not obs.stamps


def test_the_http_context_allocates_a_timings_dict_only_when_asked() -> None:
    off = RequestContext._http(runtime(), "GET", "/", None)
    on = RequestContext._http(runtime(phase_timings=True), "GET", "/", None)

    assert off.timings is None
    assert on.timings == {}


# ---------------------------------------------------------------------------
# SignalBus.wants
# ---------------------------------------------------------------------------


def test_wants_follows_registration_removal_and_clear() -> None:
    bus = SignalBus()

    def listener(event: Any) -> None:  # pragma: no cover - never invoked
        pass

    assert bus.wants(RequestFinished) is False  # cached
    bus.on(RequestFinished)(listener)
    assert bus.wants(RequestFinished) is True
    assert bus.wants(RequestComplete) is False
    assert bus.off(RequestFinished, listener) is True
    assert bus.wants(RequestFinished) is False
    bus.on(RequestComplete)(listener)
    assert bus.wants(RequestComplete) is True
    bus.clear()
    assert bus.wants(RequestComplete) is False


def test_a_base_class_listener_makes_every_subclass_wanted() -> None:
    bus = SignalBus()
    assert bus.wants(RequestReceived) is False

    bus.on(LifecycleEvent)(lambda event: None)

    assert bus.wants(RequestReceived) is True
    assert bus.wants(RequestFinished) is True


def test_registering_the_same_listener_twice_keeps_the_cache_correct() -> None:
    bus = SignalBus()

    def listener(event: Any) -> None:  # pragma: no cover - never invoked
        pass

    bus.on(RequestReceived)(listener)
    bus.on(RequestReceived)(listener)
    assert bus.wants(RequestReceived) is True
    assert bus.off(RequestReceived, listener) is True
    assert bus.wants(RequestReceived) is False
    assert bus.off(RequestReceived, listener) is False

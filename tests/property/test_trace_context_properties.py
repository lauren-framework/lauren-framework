"""Property tests for W3C Trace Context parsing and the request-id rule (F18)."""

from __future__ import annotations

import re

import pytest

pytest.importorskip("hypothesis")

from hypothesis import given, settings
from hypothesis import strategies as st

from lauren import RequestContext, TraceContext
from lauren._context import ObservabilityConfig, ObservabilityRuntime

fast = settings(max_examples=100, deadline=None)

HEX = "0123456789abcdef"

trace_ids = st.text(HEX, min_size=32, max_size=32).filter(lambda value: value != "0" * 32)
parent_ids = st.text(HEX, min_size=16, max_size=16).filter(lambda value: value != "0" * 16)
flags = st.integers(min_value=0, max_value=255).map(lambda value: f"{value:02x}")
versions = st.integers(min_value=0, max_value=254).map(lambda value: f"{value:02x}")


@st.composite
def valid_traceparents(draw: st.DrawFn) -> str:
    version = draw(versions)
    header = f"{version}-{draw(trace_ids)}-{draw(parent_ids)}-{draw(flags)}"
    if version != "00" and draw(st.booleans()):
        header += "-" + draw(st.text(HEX + "-", max_size=20))
    return header


@fast
@given(st.text(max_size=120))
def test_parse_never_raises_on_arbitrary_text(header: str) -> None:
    result = TraceContext.parse(header)

    assert result is None or isinstance(result, TraceContext)


@fast
@given(st.text(max_size=80), st.text(max_size=700))
def test_parse_never_raises_with_a_tracestate(header: str, state: str) -> None:
    TraceContext.parse(header, state)


@fast
@given(st.binary(max_size=80))
def test_parse_never_raises_on_decoded_bytes(raw: bytes) -> None:
    TraceContext.parse(raw.decode("latin-1"))


@fast
@given(valid_traceparents(), st.one_of(st.none(), st.text("abcxyz=,;-_ 0123456789", max_size=600)))
def test_valid_headers_parse_and_reserialise_to_an_equal_value(header: str, state: str | None) -> None:
    parsed = TraceContext.parse(header, state)

    assert parsed is not None
    headers = parsed.to_headers()
    assert re.fullmatch(r"00-[0-9a-f]{32}-[0-9a-f]{16}-[0-9a-f]{2}", headers["traceparent"])
    assert TraceContext.parse(headers["traceparent"], headers.get("tracestate")) == parsed


@fast
@given(st.text(max_size=120), st.one_of(st.none(), st.text(max_size=100)))
def test_whatever_parses_reserialises_to_an_equal_value(header: str, state: str | None) -> None:
    parsed = TraceContext.parse(header, state)
    if parsed is None:
        return

    headers = parsed.to_headers()

    assert TraceContext.parse(headers["traceparent"], headers.get("tracestate")) == parsed


@fast
@given(valid_traceparents())
def test_a_child_keeps_the_trace_and_always_gets_a_valid_new_span(header: str) -> None:
    parsed = TraceContext.parse(header)
    assert parsed is not None

    child = parsed.child()

    assert child.trace_id == parsed.trace_id and child.flags == parsed.flags
    assert re.fullmatch(r"[0-9a-f]{16}", child.parent_id) and child.parent_id != "0" * 16
    assert TraceContext.parse(child.to_headers()["traceparent"]) == child


@fast
@given(st.text(max_size=300))
def test_an_accepted_inbound_request_id_is_always_safe_to_log(raw: str) -> None:
    context = RequestContext("http", "GET", "/", runtime=ObservabilityRuntime(ObservabilityConfig(), None))
    context._hdr = [(b"x-request-id", raw.encode("latin-1", errors="replace"))]

    rid = context.request_id

    assert re.fullmatch(r"[A-Za-z0-9._:\-]{1,128}", rid) or re.fullmatch(r"[0-9a-f]{32}", rid)
    assert "\n" not in rid and "\r" not in rid

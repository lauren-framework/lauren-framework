"""W3C Trace Context parsing and propagation (``lauren.TraceContext``)."""

from __future__ import annotations

import pytest

from lauren import TraceContext

TRACE_ID = "4bf92f3577b34da6a3ce929d0e0e4736"
PARENT_ID = "00f067aa0ba902b7"
VALID = f"00-{TRACE_ID}-{PARENT_ID}-01"


def test_parses_a_valid_traceparent() -> None:
    trace = TraceContext.parse(VALID)

    assert trace == TraceContext(TRACE_ID, PARENT_ID, 1, None)
    assert trace is not None and trace.sampled


def test_unsampled_flags_are_kept() -> None:
    trace = TraceContext.parse(f"00-{TRACE_ID}-{PARENT_ID}-00")

    assert trace is not None
    assert trace.flags == 0
    assert not trace.sampled


def test_every_flag_bit_is_preserved() -> None:
    trace = TraceContext.parse(f"00-{TRACE_ID}-{PARENT_ID}-ff")

    assert trace is not None and trace.flags == 0xFF


@pytest.mark.parametrize(
    "header",
    [
        None,
        "",
        "garbage",
        f"00-{'0' * 32}-{PARENT_ID}-01",  # all-zero trace id
        f"00-{TRACE_ID}-{'0' * 16}-01",  # all-zero parent id
        f"00-{TRACE_ID.upper()}-{PARENT_ID}-01",  # uppercase hex
        f"00-{TRACE_ID}-{PARENT_ID.upper()}-01",
        f"00-{TRACE_ID}-{PARENT_ID}-0A",
        f"00-{TRACE_ID[:-1]}-{PARENT_ID}-01",  # short trace id
        f"00-{TRACE_ID}0-{PARENT_ID}-01",  # long trace id
        f"00-{TRACE_ID}-{PARENT_ID[:-1]}-01",  # short parent id
        f"00-{TRACE_ID}-{PARENT_ID}-1",  # short flags
        f"ff-{TRACE_ID}-{PARENT_ID}-01",  # version ff is invalid
        f"0g-{TRACE_ID}-{PARENT_ID}-01",  # non-hex version
        f"00_{TRACE_ID}-{PARENT_ID}-01",  # wrong separator
        f"00-{TRACE_ID}_{PARENT_ID}-01",
        f"00-{TRACE_ID}-{PARENT_ID}_01",
        f"00-{TRACE_ID}-{PARENT_ID}-01-extra",  # version 00 is exactly four fields
        f"00-{TRACE_ID}-{PARENT_ID}-0z",  # non-hex flags
    ],
)
def test_invalid_headers_are_none_never_an_error(header: str | None) -> None:
    assert TraceContext.parse(header) is None


def test_non_string_headers_are_none() -> None:
    assert TraceContext.parse(b"00-...") is None  # type: ignore[arg-type]
    assert TraceContext.parse(42) is None  # type: ignore[arg-type]


def test_surrounding_whitespace_is_ignored() -> None:
    assert TraceContext.parse(f"  {VALID}\t") == TraceContext.parse(VALID)


def test_a_future_version_is_read_by_its_first_four_fields() -> None:
    trace = TraceContext.parse(f"01-{TRACE_ID}-{PARENT_ID}-01-whatever-comes-later")

    assert trace == TraceContext(TRACE_ID, PARENT_ID, 1, None)


def test_a_future_version_with_a_non_dash_after_the_flags_is_invalid() -> None:
    assert TraceContext.parse(f"01-{TRACE_ID}-{PARENT_ID}-01x") is None


def test_a_future_version_without_extra_fields_parses() -> None:
    assert TraceContext.parse(f"0a-{TRACE_ID}-{PARENT_ID}-01") == TraceContext(TRACE_ID, PARENT_ID, 1, None)


def test_child_keeps_the_trace_and_mints_a_new_parent_id() -> None:
    trace = TraceContext.parse(VALID, "vendor=a")
    assert trace is not None

    child = trace.child()

    assert child.trace_id == trace.trace_id
    assert child.flags == trace.flags
    assert child.tracestate == "vendor=a"
    assert child.parent_id != trace.parent_id
    assert len(child.parent_id) == 16 and child.parent_id != "0" * 16
    assert TraceContext.parse(child.to_headers()["traceparent"]) is not None


def test_to_headers_round_trips() -> None:
    trace = TraceContext.parse(VALID, "a=1,b=2")
    assert trace is not None

    headers = trace.to_headers()

    assert headers == {"traceparent": VALID, "tracestate": "a=1,b=2"}
    assert TraceContext.parse(headers["traceparent"], headers["tracestate"]) == trace


def test_to_headers_omits_an_absent_tracestate() -> None:
    trace = TraceContext.parse(VALID)
    assert trace is not None

    assert trace.to_headers() == {"traceparent": VALID}


def test_to_headers_always_writes_version_00() -> None:
    trace = TraceContext.parse(f"03-{TRACE_ID}-{PARENT_ID}-01-more")
    assert trace is not None

    assert trace.to_headers()["traceparent"] == VALID


@pytest.mark.parametrize("state", ["", "   ", "a" * 513, "bad\x00state", "naïve=1", "tab\tseparated"])
def test_an_invalid_tracestate_is_dropped_but_the_trace_is_kept(state: str) -> None:
    trace = TraceContext.parse(VALID, state)

    assert trace == TraceContext(TRACE_ID, PARENT_ID, 1, None)


def test_a_valid_tracestate_is_trimmed_and_kept() -> None:
    trace = TraceContext.parse(VALID, "  congo=t61rcWkgMzE ")

    assert trace is not None and trace.tracestate == "congo=t61rcWkgMzE"


def test_a_tracestate_of_exactly_512_characters_is_kept() -> None:
    state = "k=" + "v" * 510

    trace = TraceContext.parse(VALID, state)

    assert trace is not None and trace.tracestate == state


def test_the_context_is_immutable() -> None:
    trace = TraceContext.parse(VALID)
    assert trace is not None

    with pytest.raises(AttributeError):
        trace.flags = 0  # type: ignore[misc]

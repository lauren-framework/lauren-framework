"""Property tests: byte ranges, entity-tag comparison, preconditions and RFC 8187 filenames."""

from __future__ import annotations

import asyncio
import os
import re
import tempfile
from datetime import datetime, timezone
from urllib.parse import unquote

import pytest

hypothesis = pytest.importorskip("hypothesis")
from hypothesis import given, settings  # noqa: E402
from hypothesis import strategies as st  # noqa: E402

from lauren._http._disposition import content_disposition  # noqa: E402
from lauren._http._file import FileResponse  # noqa: E402
from lauren._http._ranges import ByteRange, parse_byte_ranges  # noqa: E402
from lauren._http._validators import (  # noqa: E402
    EntityTag,
    evaluate_conditions,
    format_http_date,
    parse_http_date,
    strong_match,
    weak_match,
)
from lauren.types import Headers  # noqa: E402
from tests.byteranges import parse_byteranges  # noqa: E402

# ---------------------------------------------------------------------------
# Strategies
# ---------------------------------------------------------------------------

_etagc = st.sampled_from([chr(c) for c in (0x21, *range(0x23, 0x7F))])
_opaque = st.text(_etagc, min_size=0, max_size=8)
_tags = st.builds(EntityTag, _opaque, st.booleans())
_names = st.text(st.characters(blacklist_categories=("Cs", "Cc")), min_size=1, max_size=40)


@st.composite
def _file_and_range(draw: st.DrawFn) -> tuple[bytes, int, int]:
    content = draw(st.binary(min_size=1, max_size=600))
    start = draw(st.integers(0, len(content) - 1))
    end = draw(st.integers(start, len(content) + 50))
    return content, start, end


# ---------------------------------------------------------------------------
# Ranges
# ---------------------------------------------------------------------------


@given(_file_and_range())
def test_a_satisfiable_range_selects_exactly_those_bytes(case: tuple[bytes, int, int]) -> None:
    content, start, end = case
    [selected] = parse_byte_ranges(f"bytes={start}-{end}", len(content)) or [None]  # type: ignore[misc]
    assert selected == ByteRange(start, min(end, len(content) - 1))
    assert len(content[selected.start : selected.end + 1]) == selected.length


@given(st.integers(1, 700), st.integers(1, 800))
def test_a_suffix_range_selects_the_last_bytes(size: int, wanted: int) -> None:
    [selected] = parse_byte_ranges(f"bytes=-{wanted}", size) or [None]  # type: ignore[misc]
    assert selected.end == size - 1
    assert selected.length == min(wanted, size)


@given(
    st.integers(0, 600), st.lists(st.tuples(st.integers(0, 700), st.integers(0, 700)), min_size=1, max_size=4)
)
def test_merged_ranges_never_overlap_and_stay_inside_the_file(
    size: int, pairs: list[tuple[int, int]]
) -> None:
    spec = ",".join(f"{a}-{max(a, b)}" for a, b in pairs)
    ranges = parse_byte_ranges(f"bytes={spec}", size)
    assert ranges is not None
    previous_end = -2
    for chosen in sorted(ranges):
        assert 0 <= chosen.start <= chosen.end < size
        assert chosen.start > previous_end + 1  # not even adjacent
        previous_end = chosen.end
    wanted = {n for a, b in pairs for n in range(a, max(a, b) + 1) if n < size}
    assert {n for chosen in ranges for n in range(chosen.start, chosen.end + 1)} == wanted
    # Each stands where its first member did.
    starts = [min(i for i, (a, _) in enumerate(pairs) if r.start <= a <= r.end) for r in ranges]
    assert starts == sorted(starts)


@settings(max_examples=30, deadline=None)
@given(_file_and_range())
def test_the_206_response_body_and_headers_agree(case: tuple[bytes, int, int]) -> None:
    content, start, end = case
    with tempfile.TemporaryDirectory() as folder:
        path = os.path.join(folder, "blob.bin")
        with open(path, "wb") as handle:
            handle.write(content)
        base = FileResponse.from_stat(
            path, os.stat(path), media_type="application/octet-stream", chunk_size=64
        )
        narrowed = base.negotiate_range(Headers([("range", f"bytes={start}-{end}")]))

        async def read() -> bytes:
            assert narrowed.stream_body is not None
            return b"".join([chunk async for chunk in narrowed.stream_body])

        body = asyncio.run(read())
    last = min(end, len(content) - 1)
    assert narrowed.status == 206
    assert body == content[start : last + 1]
    assert narrowed.headers.get("content-range") == f"bytes {start}-{last}/{len(content)}"
    assert narrowed.headers.get("content-length") == str(len(body))


@settings(max_examples=60, deadline=None)
@given(
    st.binary(min_size=1, max_size=3000),
    st.lists(st.tuples(st.integers(0, 3100), st.integers(0, 400)), min_size=1, max_size=8),
    st.integers(1, 200),
)
def test_every_requested_byte_arrives_whatever_the_ranges(
    content: bytes, wanted: list[tuple[int, int]], chunk_size: int
) -> None:
    with tempfile.TemporaryDirectory() as folder:
        path = os.path.join(folder, "blob.bin")
        with open(path, "wb") as handle:
            handle.write(content)
        base = FileResponse.from_stat(path, os.stat(path), media_type="text/x-blob", chunk_size=chunk_size)
        spec = ",".join(f"{start}-{start + extra}" for start, extra in wanted)
        response = base.negotiate_range(Headers([("range", f"bytes={spec}")]))

        async def read() -> bytes:
            stream = response.stream_body
            return b"" if stream is None else b"".join([chunk async for chunk in stream])

        body = asyncio.run(read())
    requested = {n for start, extra in wanted for n in range(start, start + extra + 1) if n < len(content)}
    if response.status == 416:
        assert not requested
        return
    assert response.headers.get("content-length") == str(len(body))
    assert len(body) <= len(content)
    if response.status == 200:
        assert body == content
        return
    assert response.status == 206
    received: dict[int, int] = {}
    if "content-range" in response.headers:
        received.update(enumerate(body, _start(response.headers["content-range"])))
    else:
        parts = parse_byteranges(response.headers["content-type"], body)
        assert len(parts) > 1
        for headers, data in parts:
            assert headers["content-type"] == "text/x-blob"
            start = _start(headers["content-range"])
            assert headers["content-range"] == f"bytes {start}-{start + len(data) - 1}/{len(content)}"
            assert received.keys().isdisjoint(range(start, start + len(data)))
            received.update(enumerate(data, start))
    assert received == {n: content[n] for n in requested}


def _start(content_range: str) -> int:
    return int(content_range.removeprefix("bytes ").partition("-")[0])


# ---------------------------------------------------------------------------
# Entity-tags and preconditions
# ---------------------------------------------------------------------------


@given(_tags, _tags)
def test_weak_comparison_is_symmetric(a: EntityTag, b: EntityTag) -> None:
    assert weak_match(str(a), str(b)) == weak_match(str(b), str(a))


@given(_tags, _tags)
def test_strong_comparison_is_symmetric_and_implies_weak(a: EntityTag, b: EntityTag) -> None:
    assert strong_match(str(a), str(b)) == strong_match(str(b), str(a))
    if strong_match(str(a), str(b)):
        assert weak_match(str(a), str(b))


@given(_tags)
def test_star_matches_every_tag(tag: EntityTag) -> None:
    assert weak_match("*", str(tag)) and weak_match(str(tag), "*")
    assert strong_match("*", str(tag)) and strong_match(str(tag), "*")


@given(_tags)
def test_a_tag_weakly_matches_itself_but_only_a_strong_tag_strongly(tag: EntityTag) -> None:
    assert weak_match(str(tag), str(tag))
    assert strong_match(str(tag), str(tag)) is (not tag.weak)


@given(_tags, st.lists(_tags, min_size=1, max_size=4))
def test_if_none_match_is_a_304_exactly_when_a_tag_weakly_matches(
    current: EntityTag, listed: list[EntityTag]
) -> None:
    header = ", ".join(str(tag) for tag in listed)
    decided = evaluate_conditions(
        "GET", Headers([("if-none-match", header)]), etag=str(current), last_modified=None
    )
    expected = any(weak_match(str(tag), str(current)) for tag in listed)
    assert (decided == (304, "If-None-Match")) is expected
    assert decided is None or decided[0] == 304  # a GET can never turn into a 412 from If-None-Match alone


@given(_tags, st.lists(_tags, min_size=1, max_size=4))
def test_if_match_succeeds_exactly_when_a_tag_strongly_matches(
    current: EntityTag, listed: list[EntityTag]
) -> None:
    header = ", ".join(str(tag) for tag in listed)
    decided = evaluate_conditions(
        "PUT", Headers([("if-match", header)]), etag=str(current), last_modified=None
    )
    expected = any(strong_match(str(tag), str(current)) for tag in listed)
    assert (decided is None) is expected


@given(st.datetimes(min_value=datetime(1990, 1, 1), max_value=datetime(2100, 1, 1)))
def test_http_dates_round_trip(moment: datetime) -> None:
    aware = moment.replace(tzinfo=timezone.utc, microsecond=0)
    assert parse_http_date(format_http_date(aware)) == aware


# ---------------------------------------------------------------------------
# Content-Disposition
# ---------------------------------------------------------------------------


@given(_names, st.booleans())
def test_the_disposition_is_latin1_safe_and_the_extended_filename_round_trips(
    name: str, inline: bool
) -> None:
    value = content_disposition(name, inline=inline)
    value.encode("latin-1")
    assert "\r" not in value and "\n" not in value
    extended = re.search(r"filename\*=UTF-8''([^;]*)", value)
    if extended is None:
        assert f'filename="{name}"' in value  # only plain printable ASCII goes without the extended form
    else:
        assert unquote(extended.group(1), encoding="utf-8", errors="strict") == name

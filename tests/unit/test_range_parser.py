"""Byte-range parsing and ``If-Range`` evaluation (RFC 9110 §14)."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from lauren._http._ranges import MAX_RANGES, ByteRange, if_range_allows, parse_byte_ranges
from lauren._http._validators import format_http_date

SIZE = 100


@pytest.mark.parametrize(
    "header,expected",
    [
        ("bytes=0-4", [ByteRange(0, 4)]),
        ("bytes=5-", [ByteRange(5, 99)]),
        ("bytes=-5", [ByteRange(95, 99)]),
        ("bytes=-500", [ByteRange(0, 99)]),  # suffix longer than the file: the whole file
        ("bytes=0-0", [ByteRange(0, 0)]),
        ("bytes=99-99", [ByteRange(99, 99)]),
        ("bytes=90-500", [ByteRange(90, 99)]),  # last byte clipped to the end
        ("bytes=0-99", [ByteRange(0, 99)]),
        ("BYTES=0-4", [ByteRange(0, 4)]),  # the unit is case-insensitive
        (" bytes = 0-4 ", [ByteRange(0, 4)]),
        # overlapping and adjacent ranges are merged
        ("bytes=0-4,3-8", [ByteRange(0, 8)]),
        ("bytes=0-4,5-8", [ByteRange(0, 8)]),
        # the order of the header is kept; a merged range takes the place of its first member
        ("bytes=10-20,0-4", [ByteRange(10, 20), ByteRange(0, 4)]),
        ("bytes=50-59,0-4,60-69,3-8", [ByteRange(50, 69), ByteRange(0, 8)]),
        ("bytes=0-4,-5", [ByteRange(0, 4), ByteRange(95, 99)]),
        # an unsatisfiable member is dropped when another one is satisfiable
        ("bytes=0-4,500-600", [ByteRange(0, 4)]),
        ("bytes=0-4,, 6-8", [ByteRange(0, 4), ByteRange(6, 8)]),  # empty list elements are legal
    ],
)
def test_satisfiable_ranges(header, expected):
    assert parse_byte_ranges(header, SIZE) == expected


@pytest.mark.parametrize(
    "header",
    ["bytes=100-", "bytes=100-200", "bytes=500-", "bytes=-0", "bytes=200-300,400-500"],
)
def test_unsatisfiable_ranges_are_an_empty_list(header):
    assert parse_byte_ranges(header, SIZE) == []


def test_a_header_with_too_many_ranges_is_ignored():
    specs = [f"{n * 10}-{n * 10}" for n in range(MAX_RANGES + 1)]
    assert len(parse_byte_ranges("bytes=" + ",".join(specs[:-1]), 1000) or []) == MAX_RANGES
    assert parse_byte_ranges("bytes=" + ",".join(specs), 1000) is None
    assert parse_byte_ranges("bytes=" + ",".join(["0-"] * (MAX_RANGES + 1)), 1000) is None


def test_every_range_of_an_empty_file_is_unsatisfiable():
    assert parse_byte_ranges("bytes=0-0", 0) == []
    assert parse_byte_ranges("bytes=-5", 0) == []
    assert parse_byte_ranges("bytes=0-", 0) == []


@pytest.mark.parametrize(
    "header",
    [
        "",
        "bytes",
        "bytes=",
        "bytes=,",
        "items=0-4",  # another range unit
        "bytes=a-b",
        "bytes=-",
        "bytes=5-2",  # last before first is invalid, so the header is ignored
        "bytes=0-4,garbage",
        "bytes=0-4;5-6",
        "bytes=1-2-3",
        "bytes=0-" + "9" * 40,  # absurdly long number
        "bytes=- 5",
    ],
)
def test_garbage_is_ignored(header):
    assert parse_byte_ranges(header, SIZE) is None


def test_byte_range_length():
    assert ByteRange(0, 0).length == 1
    assert ByteRange(5, 9).length == 5


# ---------------------------------------------------------------------------
# If-Range
# ---------------------------------------------------------------------------

STAMP = datetime(2026, 11, 1, 12, 0, 0, tzinfo=timezone.utc)


def test_if_range_with_the_current_strong_tag_allows_the_range():
    assert if_range_allows('"v1"', '"v1"', STAMP) is True


@pytest.mark.parametrize(
    "condition,etag",
    [
        ('"v2"', '"v1"'),  # stale tag
        ('W/"v1"', '"v1"'),  # a weak validator in If-Range never matches
        ('"v1"', 'W/"v1"'),  # nor does a weak current tag
        ('"v1"', None),  # the response has no tag at all
    ],
)
def test_if_range_with_a_stale_or_weak_tag_disallows_the_range(condition, etag):
    assert if_range_allows(condition, etag, STAMP) is False


def test_if_range_with_a_date_must_equal_last_modified_exactly():
    assert if_range_allows(format_http_date(STAMP), None, STAMP) is True
    assert if_range_allows(format_http_date(STAMP.replace(second=1)), None, STAMP) is False
    assert if_range_allows(format_http_date(STAMP), None, None) is False
    assert if_range_allows("not a date", '"v1"', STAMP) is False

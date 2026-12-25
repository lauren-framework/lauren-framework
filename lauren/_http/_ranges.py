"""Byte ranges (RFC 9110 §14): ``Range`` parsing and ``If-Range`` evaluation."""

from __future__ import annotations

import re
from datetime import datetime
from typing import NamedTuple

from ._validators import parse_entity_tag, parse_http_date

#: One ``byte-range-spec`` (``first-last``, ``first-``) or ``suffix-byte-range-spec`` (``-n``).
_SPEC = re.compile(r"(\d{1,18})-(\d{0,18})|-(\d{1,18})")

#: A ``Range`` with more ranges than this is ignored, which bounds the work and the parts of one request.
MAX_RANGES = 50


class ByteRange(NamedTuple):
    """A satisfiable, inclusive byte range of a representation."""

    start: int
    end: int

    @property
    def length(self) -> int:
        return self.end - self.start + 1


def parse_byte_ranges(header: str, size: int) -> list[ByteRange] | None:
    """Resolve a ``Range`` field against a representation of ``size`` bytes.

    Returns ``None`` when the header must be ignored (another range unit,
    invalid syntax, or more than :data:`MAX_RANGES` ranges — RFC 9110 §14.2 says
    serve the full representation), the satisfiable ranges clipped to ``size``
    and merged when they overlap or touch, or ``[]`` when none is satisfiable
    (the caller answers ``416``). They keep the order of the header; a merged
    range takes the place of its first member (§15.3.7.2).
    """
    unit, sep, spec_list = header.strip().partition("=")
    if not sep or unit.strip().lower() != "bytes":
        return None
    if "," in spec_list and spec_list.count(",") >= MAX_RANGES:
        return None
    ranges: list[ByteRange] = []
    seen = False
    for raw in spec_list.split(","):
        spec = raw.strip()
        if not spec:
            continue
        match = _SPEC.fullmatch(spec)
        if match is None:
            return None
        seen = True
        first, last, suffix = match.groups()
        if suffix is not None:
            length = int(suffix)
            if length == 0 or size == 0:
                continue
            ranges.append(ByteRange(max(size - length, 0), size - 1))
            continue
        start = int(first)
        end = int(last) if last else size - 1
        if last and end < start:
            return None
        if start >= size:
            continue
        ranges.append(ByteRange(start, min(end, size - 1)))
    if not seen:
        return None
    return _coalesce(ranges) if len(ranges) > 1 else ranges


def _coalesce(ranges: list[ByteRange]) -> list[ByteRange]:
    """Merge ranges that overlap or touch, ordered by the first member of each."""
    merged: list[tuple[int, ByteRange]] = []
    for current, position in sorted((current, position) for position, current in enumerate(ranges)):
        if merged and current.start <= merged[-1][1].end + 1:
            first, last = merged[-1]
            merged[-1] = min(first, position), ByteRange(last.start, max(last.end, current.end))
        else:
            merged.append((position, current))
    return [selected for _, selected in sorted(merged)]


def if_range_allows(value: str, etag: str | None, last_modified: datetime | None) -> bool:
    """Whether an ``If-Range`` validator still names the current representation.

    The validator is an entity-tag (strong comparison — a weak tag never
    matches) or an HTTP-date that must equal ``Last-Modified``. When it does
    not, the ``Range`` is ignored and the full representation is sent.
    """
    value = value.strip()
    tag = parse_entity_tag(value)
    if tag is not None:
        current = parse_entity_tag(etag) if etag else None
        return current is not None and not tag.weak and not current.weak and tag.opaque == current.opaque
    since = parse_http_date(value)
    return since is not None and last_modified is not None and last_modified.replace(microsecond=0) == since

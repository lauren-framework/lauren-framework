"""HTTP validators: entity-tags, HTTP dates and the RFC 9110 precondition matrix.

Pure functions over strings and ``datetime`` values — no request, response or
framework types — so the §13.2.2 evaluation order is testable in isolation.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from email.utils import format_datetime, parsedate_to_datetime
from typing import Any, NamedTuple

from ..exceptions import PreconditionFailedError

# ---------------------------------------------------------------------------
# Entity-tags (RFC 9110 §8.8.3)
# ---------------------------------------------------------------------------

#: ``etagc`` characters: ``!`` / ``%x23-7E`` / ``obs-text`` — no ``"`` and no whitespace.
_OPAQUE_OK = re.compile(r"[\x21\x23-\x7e\x80-\xff]*")
#: One entity-tag inside a header list (``W/"x"`` or ``"x"``).
_TAG = re.compile(r'(W/)?"([^"]*)"')


class EntityTag(NamedTuple):
    """A parsed entity-tag: the opaque string between the quotes and its weakness."""

    opaque: str
    weak: bool = False

    def __str__(self) -> str:
        return f'W/"{self.opaque}"' if self.weak else f'"{self.opaque}"'


def parse_entity_tag(text: str) -> EntityTag | None:
    """Parse one ``"x"`` / ``W/"x"`` entity-tag; ``None`` when ``text`` is not one."""
    match = _TAG.fullmatch(text.strip())
    if match is None:
        return None
    return EntityTag(match.group(2), match.group(1) is not None)


def format_etag(tag: str | EntityTag, *, weak: bool = False) -> str:
    """Serialize ``tag`` as an ``ETag`` field value.

    A bare value (``v42``) is quoted; an already-quoted tag (``"v42"`` or
    ``W/"v42"``) is kept, and made weak when ``weak=True``. A tag with a
    ``"``, whitespace or a control character is rejected (``ValueError``).
    """
    parsed: EntityTag
    if isinstance(tag, EntityTag):
        parsed = tag
    elif tag.startswith(('"', "W/")):
        found = parse_entity_tag(tag)
        if found is None:
            raise ValueError(f"not a valid entity-tag: {tag!r}")
        parsed = found
    else:
        parsed = EntityTag(tag, False)
    if _OPAQUE_OK.fullmatch(parsed.opaque) is None:
        raise ValueError(
            f"an entity-tag must not contain '\"', whitespace, control or non-Latin-1 characters: {tag!r}"
        )
    return str(EntityTag(parsed.opaque, parsed.weak or weak))


def parse_entity_tags(value: str) -> tuple[bool, tuple[EntityTag, ...]]:
    """Parse an ``If-Match`` / ``If-None-Match`` list into ``(is_star, tags)``.

    ``*`` (the whole value) matches any current representation. Malformed
    members are skipped rather than failing the request.
    """
    if value.strip() == "*":
        return True, ()
    return False, tuple(EntityTag(m.group(2), m.group(1) is not None) for m in _TAG.finditer(value))


def strong_match(a: str, b: str) -> bool:
    """RFC 9110 §8.8.3.2 strong comparison of two entity-tags (``*`` matches any tag)."""
    if a.strip() == "*" or b.strip() == "*":
        return True
    ta, tb = parse_entity_tag(a), parse_entity_tag(b)
    return ta is not None and tb is not None and not ta.weak and not tb.weak and ta.opaque == tb.opaque


def weak_match(a: str, b: str) -> bool:
    """RFC 9110 §8.8.3.2 weak comparison of two entity-tags (``*`` matches any tag)."""
    if a.strip() == "*" or b.strip() == "*":
        return True
    ta, tb = parse_entity_tag(a), parse_entity_tag(b)
    return ta is not None and tb is not None and ta.opaque == tb.opaque


# ---------------------------------------------------------------------------
# HTTP dates (RFC 9110 §5.6.7)
# ---------------------------------------------------------------------------


def _as_utc(value: datetime) -> datetime:
    """An aware UTC datetime; a naive one is taken to be UTC already."""
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def to_utc_seconds(value: datetime | int | float) -> datetime:
    """``value`` as an aware UTC ``datetime`` truncated to whole seconds.

    A naive ``datetime`` is taken to be UTC; a number is a POSIX timestamp.
    """
    when = datetime.fromtimestamp(value, timezone.utc) if isinstance(value, (int, float)) else _as_utc(value)
    return when.replace(microsecond=0)


def format_http_date(value: datetime | int | float) -> str:
    """Format ``value`` as an IMF-fixdate (``Sun, 06 Nov 1994 08:49:37 GMT``).

    A naive ``datetime`` is taken to be UTC; a number is a POSIX timestamp.
    """
    return format_datetime(to_utc_seconds(value), usegmt=True)


def parse_http_date(value: str) -> datetime | None:
    """Parse an HTTP-date (IMF-fixdate, RFC 850 or asctime) to aware UTC, whole seconds.

    Returns ``None`` for anything else — RFC 9110 §13.1.3 says a recipient
    ignores a malformed date.
    """
    try:
        parsed = parsedate_to_datetime(value.strip())
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    return _as_utc(parsed).replace(microsecond=0)


# ---------------------------------------------------------------------------
# Preconditions (RFC 9110 §13.1 and §13.2.2)
# ---------------------------------------------------------------------------

#: The request headers that make a request conditional (``Range`` / ``If-Range`` excluded).
CONDITIONAL_HEADERS: tuple[str, ...] = (
    "if-match",
    "if-unmodified-since",
    "if-none-match",
    "if-modified-since",
)


def field_value(headers: Any, name: str) -> str | None:
    """The combined field value of ``name`` (repeated lines joined with ``", "``), or ``None``."""
    getall = getattr(headers, "getall", None)
    if getall is not None:
        values = getall(name)
        if not values:
            return None
        return values[0] if len(values) == 1 else ", ".join(values)
    value = headers.get(name)
    return None if value is None else str(value)


def _compare_seconds(a: datetime, b: datetime) -> int:
    """``-1`` / ``0`` / ``1`` comparing two datetimes at whole-second precision."""
    a, b = a.replace(microsecond=0), b.replace(microsecond=0)
    return (a > b) - (a < b)


def evaluate_conditions(
    method: str,
    headers: Any,
    *,
    etag: str | None,
    last_modified: datetime | None,
    exists: bool = True,
) -> tuple[int, str] | None:
    """Evaluate the request preconditions against a current representation.

    Implements the RFC 9110 §13.2.2 order and returns ``None`` (carry on) or
    ``(status, header)``: ``304`` (not modified) or ``412`` (precondition
    failed) and the request header that decided it. ``etag`` is the
    representation's current ``ETag`` field value and ``last_modified`` its
    modification time; either may be ``None`` when unknown. ``exists`` says
    whether the target has a current representation at all: ``*`` matches
    exactly when it does (``If-None-Match: *`` on a missing resource lets a
    ``PUT`` create it; ``If-Match: *`` on a missing one fails).

    1. ``If-Match`` — strong comparison; no match is a ``412``.
    2. otherwise ``If-Unmodified-Since`` — modified since is a ``412``.
    3. ``If-None-Match`` — weak comparison; a match is ``304`` for ``GET`` /
       ``HEAD`` and ``412`` for any other method.
    4. otherwise ``If-Modified-Since`` (``GET`` / ``HEAD`` only) — not
       modified since is a ``304``.

    Malformed dates are ignored (§13.1.3). ``Range`` / ``If-Range`` (step 5)
    are left to the file layer.
    """
    current = parse_entity_tag(etag) if etag else None
    if_match = field_value(headers, "if-match")
    if if_match is not None:
        star, tags = parse_entity_tags(if_match)
        if not (
            exists
            if star
            else (
                current is not None
                and not current.weak
                and any(not tag.weak and tag.opaque == current.opaque for tag in tags)
            )
        ):
            return 412, "If-Match"
    else:
        raw = field_value(headers, "if-unmodified-since")
        since = parse_http_date(raw) if raw is not None else None
        if since is not None and last_modified is not None and _compare_seconds(last_modified, since) > 0:
            return 412, "If-Unmodified-Since"
    safe = method in ("GET", "HEAD")
    if_none_match = field_value(headers, "if-none-match")
    if if_none_match is not None:
        star, tags = parse_entity_tags(if_none_match)
        if (exists and star) or (current is not None and any(tag.opaque == current.opaque for tag in tags)):
            return (304 if safe else 412), "If-None-Match"
        return None
    if safe:
        raw = field_value(headers, "if-modified-since")
        since = parse_http_date(raw) if raw is not None else None
        if since is not None and last_modified is not None and _compare_seconds(last_modified, since) <= 0:
            return 304, "If-Modified-Since"
    return None


def precondition_failed(header: str) -> PreconditionFailedError:
    """The ``412`` raised when ``header`` (``If-Match`` / ``If-Unmodified-Since`` / ``If-None-Match``) fails."""
    return PreconditionFailedError(
        f"the {header} precondition of the request was not met",
        detail={"precondition": header.lower()},
    )

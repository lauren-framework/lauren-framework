"""RFC 9110 §13.2.2 precondition evaluation and the entity-tag / HTTP-date helpers."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from lauren import PreconditionFailedError, Response
from lauren._http._validators import (
    evaluate_conditions,
    format_etag,
    format_http_date,
    parse_entity_tag,
    parse_entity_tags,
    parse_http_date,
    strong_match,
    to_utc_seconds,
    weak_match,
)
from lauren.http_caching import Preconditions, evaluate_preconditions
from lauren.types import Headers

MODIFIED = datetime(2026, 11, 1, 12, 0, 0, tzinfo=timezone.utc)
BEFORE = format_http_date(MODIFIED - timedelta(days=1))
SAME = format_http_date(MODIFIED)
AFTER = format_http_date(MODIFIED + timedelta(days=1))

STRONG = '"v1"'
WEAK = 'W/"v1"'


def _status(method: str, request: dict[str, str], etag: str | None = STRONG, last_modified=MODIFIED):
    decided = evaluate_conditions(
        method, Headers(list(request.items())), etag=etag, last_modified=last_modified
    )
    return None if decided is None else decided[0]


# ---------------------------------------------------------------------------
# The §13.2.2 matrix
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "method,request_headers,etag,expected",
    [
        # no conditional header: carry on
        ("GET", {}, STRONG, None),
        # --- If-Match (strong comparison, 412 on mismatch) ---
        ("PUT", {"if-match": '"v1"'}, STRONG, None),
        ("PUT", {"if-match": '"v2"'}, STRONG, 412),
        ("PUT", {"if-match": '"v2", "v1"'}, STRONG, None),
        ("PUT", {"if-match": "*"}, STRONG, None),
        ("PUT", {"if-match": "*"}, None, None),  # exists=True: * matches even without a tag
        ("PUT", {"if-match": 'W/"v1"'}, STRONG, 412),  # a weak tag never matches strongly
        ("PUT", {"if-match": '"v1"'}, WEAK, 412),  # nor does a weak current tag
        ("PUT", {"if-match": '"v1"'}, None, 412),
        ("GET", {"if-match": '"v2"'}, STRONG, 412),
        ("HEAD", {"if-match": '"v2"'}, STRONG, 412),
        # --- If-Unmodified-Since (only without If-Match) ---
        ("PUT", {"if-unmodified-since": AFTER}, STRONG, None),
        ("PUT", {"if-unmodified-since": SAME}, STRONG, None),
        ("PUT", {"if-unmodified-since": BEFORE}, STRONG, 412),
        ("GET", {"if-unmodified-since": BEFORE}, STRONG, 412),
        ("PUT", {"if-unmodified-since": "not a date"}, STRONG, None),
        ("PUT", {"if-match": '"v1"', "if-unmodified-since": BEFORE}, STRONG, None),  # If-Match wins
        ("PUT", {"if-match": '"v2"', "if-unmodified-since": AFTER}, STRONG, 412),
        # --- If-None-Match (weak comparison): 304 for GET/HEAD, 412 otherwise ---
        ("GET", {"if-none-match": '"v1"'}, STRONG, 304),
        ("HEAD", {"if-none-match": '"v1"'}, STRONG, 304),
        ("GET", {"if-none-match": 'W/"v1"'}, STRONG, 304),  # weak vs strong still matches
        ("GET", {"if-none-match": '"v1"'}, WEAK, 304),
        ("GET", {"if-none-match": '"v2", W/"v1"'}, STRONG, 304),
        ("GET", {"if-none-match": '"v2"'}, STRONG, None),
        ("GET", {"if-none-match": "*"}, STRONG, 304),
        ("GET", {"if-none-match": '"v1"'}, None, None),
        ("PUT", {"if-none-match": '"v1"'}, STRONG, 412),
        ("PUT", {"if-none-match": "*"}, STRONG, 412),
        ("PUT", {"if-none-match": '"other"'}, STRONG, None),
        ("DELETE", {"if-none-match": '"v1"'}, STRONG, 412),
        # --- If-Modified-Since (GET/HEAD, only without If-None-Match) ---
        ("GET", {"if-modified-since": AFTER}, STRONG, 304),
        ("GET", {"if-modified-since": SAME}, STRONG, 304),
        ("HEAD", {"if-modified-since": SAME}, STRONG, 304),
        ("GET", {"if-modified-since": BEFORE}, STRONG, None),
        ("GET", {"if-modified-since": "garbage"}, STRONG, None),
        ("PUT", {"if-modified-since": AFTER}, STRONG, None),  # not defined for PUT
        (
            "GET",
            {"if-none-match": '"v2"', "if-modified-since": AFTER},
            STRONG,
            None,
        ),  # INM present: IMS ignored
        ("GET", {"if-none-match": '"v1"', "if-modified-since": BEFORE}, STRONG, 304),
        # --- combinations ---
        ("GET", {"if-match": '"v1"', "if-none-match": '"v1"'}, STRONG, 304),
        ("GET", {"if-match": '"v2"', "if-none-match": '"v1"'}, STRONG, 412),  # If-Match is first
    ],
)
def test_precondition_matrix(
    method: str, request_headers: dict[str, str], etag: str | None, expected: int | None
):
    assert _status(method, request_headers, etag) == expected


def test_unknown_modification_time_cannot_fail_a_date_precondition():
    assert _status("PUT", {"if-unmodified-since": BEFORE}, STRONG, last_modified=None) is None
    assert _status("GET", {"if-modified-since": AFTER}, STRONG, last_modified=None) is None


def test_subsecond_precision_is_ignored_for_dates():
    precise = MODIFIED + timedelta(milliseconds=900)
    assert _status("GET", {"if-modified-since": SAME}, STRONG, last_modified=precise) == 304
    assert _status("PUT", {"if-unmodified-since": SAME}, STRONG, last_modified=precise) is None


def test_decided_header_is_reported():
    headers = Headers([("if-unmodified-since", BEFORE)])
    assert evaluate_conditions("PUT", headers, etag=STRONG, last_modified=MODIFIED) == (
        412,
        "If-Unmodified-Since",
    )
    headers = Headers([("if-none-match", "*")])
    assert evaluate_conditions("GET", headers, etag=STRONG, last_modified=MODIFIED) == (304, "If-None-Match")


@pytest.mark.parametrize(
    "request_headers,exists,expected",
    [
        ({"if-none-match": "*"}, False, None),  # create-only PUT on a missing resource may proceed
        ({"if-none-match": "*"}, True, 412),
        ({"if-match": "*"}, False, 412),  # update of a missing resource must not
        ({"if-match": "*"}, True, None),
    ],
)
def test_star_depends_on_whether_the_resource_exists(request_headers, exists, expected):
    headers = Headers(list(request_headers.items()))
    decided = evaluate_conditions("PUT", headers, etag=None, last_modified=None, exists=exists)
    assert (None if decided is None else decided[0]) == expected


def test_repeated_header_lines_are_combined():
    headers = Headers([("if-none-match", '"a"'), ("if-none-match", '"v1"')])
    assert evaluate_conditions("GET", headers, etag=STRONG, last_modified=None) == (304, "If-None-Match")


def test_a_plain_mapping_works_as_request_headers():
    assert evaluate_conditions("GET", {"if-none-match": '"v1"'}, etag=STRONG, last_modified=None) is not None


# ---------------------------------------------------------------------------
# Entity-tags
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value,star,tags",
    [
        ("*", True, ()),
        ("  *  ", True, ()),
        ('"a"', False, ('"a"',)),
        ('"a", W/"b"', False, ('"a"', 'W/"b"')),
        ('"a","b"', False, ('"a"', '"b"')),
        ('"a,b", "c"', False, ('"a,b"', '"c"')),
        ('"a", garbage, "b"', False, ('"a"', '"b"')),
        ("", False, ()),
        ("nothing quoted", False, ()),
    ],
)
def test_parse_entity_tags(value, star, tags):
    parsed_star, parsed = parse_entity_tags(value)
    assert parsed_star is star
    assert tuple(str(tag) for tag in parsed) == tags


@pytest.mark.parametrize(
    "tag,weak,expected",
    [
        ("v1", False, '"v1"'),
        ("v1", True, 'W/"v1"'),
        ('"v1"', False, '"v1"'),
        ('"v1"', True, 'W/"v1"'),
        ('W/"v1"', False, 'W/"v1"'),
        ("", False, '""'),
        ("é", False, '"é"'),
    ],
)
def test_format_etag(tag, weak, expected):
    assert format_etag(tag, weak=weak) == expected


@pytest.mark.parametrize("tag", ['a"b', "a b", "a\nb", "日本", '"unterminated', "W/unquoted", "a\x7fb"])
def test_format_etag_rejects_invalid_tags(tag):
    with pytest.raises(ValueError):
        format_etag(tag)


def test_format_etag_accepts_a_parsed_tag():
    assert format_etag(parse_entity_tag('W/"x"')) == 'W/"x"'  # type: ignore[arg-type]


def test_parse_entity_tag_rejects_non_tags():
    assert parse_entity_tag("x") is None
    assert parse_entity_tag('"a" "b"') is None


@pytest.mark.parametrize(
    "a,b,strong,weak",
    [
        ('"a"', '"a"', True, True),
        ('"a"', '"b"', False, False),
        ('W/"a"', '"a"', False, True),
        ('W/"a"', 'W/"a"', False, True),
        ("*", '"a"', True, True),
        ('"a"', "*", True, True),
        ("garbage", '"a"', False, False),
    ],
)
def test_strong_and_weak_match(a, b, strong, weak):
    assert strong_match(a, b) is strong
    assert weak_match(a, b) is weak


# ---------------------------------------------------------------------------
# HTTP dates
# ---------------------------------------------------------------------------


def test_http_date_round_trip_in_all_three_formats():
    expected = datetime(1994, 11, 6, 8, 49, 37, tzinfo=timezone.utc)
    assert parse_http_date("Sun, 06 Nov 1994 08:49:37 GMT") == expected  # IMF-fixdate
    assert parse_http_date("Sunday, 06-Nov-94 08:49:37 GMT") == expected  # RFC 850
    assert parse_http_date("Sun Nov  6 08:49:37 1994") == expected  # asctime
    assert format_http_date(expected) == "Sun, 06 Nov 1994 08:49:37 GMT"


@pytest.mark.parametrize("value", ["", "yesterday", "32 Nov 1994", "Sun, 06 Nov 1994 25:00:00 GMT"])
def test_malformed_dates_parse_to_none(value):
    assert parse_http_date(value) is None


def test_format_http_date_accepts_naive_aware_and_numbers():
    naive = datetime(2026, 1, 2, 3, 4, 5)
    aware = datetime(2026, 1, 2, 4, 4, 5, tzinfo=timezone(timedelta(hours=1)))
    assert format_http_date(naive) == format_http_date(aware) == "Fri, 02 Jan 2026 03:04:05 GMT"
    assert format_http_date(0) == "Thu, 01 Jan 1970 00:00:00 GMT"
    assert to_utc_seconds(1.9).microsecond == 0


# ---------------------------------------------------------------------------
# evaluate_preconditions / request.preconditions
# ---------------------------------------------------------------------------


def test_evaluate_preconditions_returns_a_304_with_the_validators():
    request = Headers([("if-none-match", '"v1"')])
    response = evaluate_preconditions("GET", request, Headers([("etag", '"v1"'), ("last-modified", SAME)]))
    assert response is not None
    assert response.status == 304
    assert response.headers.get("etag") == '"v1"'
    assert response.headers.get("last-modified") == SAME
    assert response.body == b""


def test_evaluate_preconditions_returns_none_when_nothing_matches():
    assert (
        evaluate_preconditions("GET", Headers([("if-none-match", '"x"')]), Headers([("etag", '"v1"')]))
        is None
    )
    assert evaluate_preconditions("GET", Headers([]), Headers([("etag", '"v1"')])) is None


def test_evaluate_preconditions_raises_412():
    with pytest.raises(PreconditionFailedError) as caught:
        evaluate_preconditions("PUT", Headers([("if-match", '"x"')]), Headers([("etag", '"v1"')]))
    assert caught.value.detail == {"precondition": "if-match"}


def test_preconditions_view_exposes_the_parsed_headers():
    view = Preconditions(
        "GET",
        Headers(
            [
                ("if-match", '"a"'),
                ("if-none-match", "*"),
                ("if-modified-since", SAME),
                ("if-unmodified-since", "bad"),
            ]
        ),
    )
    assert view.conditional is True
    assert view.if_match == '"a"'
    assert view.if_none_match == "*"
    assert view.if_modified_since == MODIFIED
    assert view.if_unmodified_since is None  # malformed
    assert Preconditions("GET", Headers([])).conditional is False
    assert Preconditions("GET", Headers([])).if_modified_since is None


def test_check_returns_a_ready_304():
    view = Preconditions("GET", Headers([("if-none-match", 'W/"v7"')]))
    response = view.check(etag="v7", last_modified=MODIFIED)
    assert isinstance(response, Response)
    assert response.status == 304
    assert response.headers.get("etag") == '"v7"'
    assert response.headers.get("last-modified") == SAME


def test_check_returns_none_for_a_changed_resource_and_for_unconditional_requests():
    assert Preconditions("GET", Headers([("if-none-match", '"old"')])).check(etag="new") is None
    assert Preconditions("GET", Headers([])).check(etag="new") is None


def test_check_raises_on_a_stale_if_match():
    with pytest.raises(PreconditionFailedError):
        Preconditions("PUT", Headers([("if-match", '"old"')])).check(etag="new")


def test_check_lets_a_create_only_put_through_when_the_resource_is_missing():
    view = Preconditions("PUT", Headers([("if-none-match", "*")]))
    assert view.check(exists=False) is None
    with pytest.raises(PreconditionFailedError):
        view.check(etag="v1")


def test_check_accepts_a_weak_flag_and_a_timestamp():
    view = Preconditions("GET", Headers([("if-modified-since", SAME)]))
    response = view.check(etag="v1", weak=True, last_modified=MODIFIED.timestamp())
    assert response is not None and response.headers.get("etag") == 'W/"v1"'

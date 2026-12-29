"""What a request looks up for every parameter: the query string, a header, the declared length, a scalar plan."""

from __future__ import annotations

import random
from typing import Any
from urllib.parse import parse_qsl

import pytest

from lauren import Cookie, Header, LaurenFactory, Path, Query, controller, get, module
from lauren.exceptions import ExtractorError, RequestBodyTooLarge
from lauren.types import Headers, Request


def _request(**changes: Any) -> Request:
    return Request(**{"method": "POST", "path": "/", **changes})


def test_a_query_string_is_read_like_parse_qsl_reads_it() -> None:
    choose = random.Random(459)
    pieces = [
        b"a", b"b", b"=", b"=", b"&", b"&", b"+", b"%20", b"%", b"%zz", b"%C3%A9", b"%ff", b"%26", b"%3D",
        b"\xc3\xa9", b"\xff", b";", b" ", b"#", b"1",
    ]  # fmt: skip
    for _ in range(5000):
        raw = b"".join(choose.choices(pieces, k=choose.randrange(12)))
        expected: dict[str, list[str]] = {}
        for key, value in parse_qsl(raw.decode("latin-1"), keep_blank_values=True):
            expected.setdefault(key, []).append(value)
        found = _request(raw_query_string=raw).query_params
        assert found == expected, raw
        assert list(found) == list(expected), raw


def test_two_requests_without_a_query_do_not_share_their_mapping() -> None:
    first, second = _request(), _request()
    first.query_params["a"] = ["1"]
    assert second.query_params == {}


def test_a_header_is_found_whatever_its_case() -> None:
    headers = Headers([("X-Token", "1"), ("x-token", "2"), ("empty", "")])
    assert headers.get("X-TOKEN") == headers["x-token"] == "1"
    assert headers.get("empty", "default") == ""
    assert headers.get("absent") is None
    assert headers.get("absent", "default") == "default"


@pytest.mark.parametrize(
    ("declared", "refused"),
    [
        ("10", False), ("11", True), (" 11 ", True), ("0000000000000000000000010", False), ("00000000000011", True),
        ("999999999999999", True), ("9999999999999999", True), ("9" * 5000, True), ("", False), ("-5", False),
        ("+99", False), ("1_1", False), ("\u00b2\u00b2\u00b2", False), ("eleven", False),
    ],
)  # fmt: skip
def test_only_a_declared_length_above_the_limit_is_refused(declared: str, refused: bool) -> None:
    request = _request(headers=Headers([("content-length", declared)]), max_body_size=10)
    if refused:
        with pytest.raises(RequestBodyTooLarge):
            request._reject_declared_oversize()
    else:
        request._reject_declared_oversize()


@controller("")
class _Things:
    @get("/{id}")
    async def one(
        self, id: Path[int], page: Query[int], x_level: Header[float], sid: Cookie[bool], q: Query[str]
    ) -> None: ...


@module(controllers=[_Things])
class _App: ...


@pytest.mark.parametrize("strategy", ["native", "enforce", "legacy", "warn"])
def test_the_short_way_of_a_scalar_comes_to_the_result_of_run(strategy: str) -> None:
    """``ScalarPlan.read`` validates by itself where ``ParamPlan.run`` would only add calls."""

    def outcome(call: Any) -> Any:
        try:
            return call()
        except ExtractorError as exc:
            return type(exc), str(exc), exc.detail, exc.issues, exc.__cause__, exc.__context__

    app = LaurenFactory.create(_App)
    (compiled,) = (handler for handler in app._handlers.values() if handler.controller_cls is _Things)
    refused = 0
    for ext in compiled.extractions:
        plan = ext.compiled
        plan.strategy = strategy
        for value in ("7", "-1", "1.5", "x", "", "true", "nan", " 5 ", "9" * 5000):
            request = _request(
                raw_query_string=f"{ext.name}={value}".encode(),
                path_params={ext.name: value},
                headers=Headers([("x-level", value), ("cookie", f"{ext.name}={value}")]),
            )
            raw = value.strip() if ext.source == "cookie" else value
            found = outcome(lambda: plan.read(request, ext))
            expected = outcome(lambda: plan.run(raw, lambda v: plan._legacy(v, ext)))
            assert repr(found) == repr(expected), (ext.name, value)
            refused += isinstance(found, tuple)
    assert refused > 5

"""Negotiation results of repeated headers are kept, without a way to fill or change them."""

from __future__ import annotations

import tracemalloc
from collections.abc import Sequence

import pytest
from hypothesis import given, strategies as st

from lauren._codecs._accept import negotiate, negotiate_repeated
from lauren._http import _repeated
from lauren._http._encoding import accepted_codings, choose_coding, negotiate_coding
from lauren._http._repeated import RepeatedChoice

BROWSER = "gzip, deflate, br, zstd"


@pytest.fixture
def calls() -> list[str]:
    return []


@pytest.fixture
def choice(calls: list[str]) -> RepeatedChoice:
    def choose(header: str, offers: Sequence[str]) -> str | None:
        calls.append(header)
        return offers[0] if header else None

    return RepeatedChoice(choose)


def test_a_header_is_parsed_until_it_repeats(choice: RepeatedChoice, calls: list[str]) -> None:
    for _ in range(5):
        assert choice(BROWSER, ("br",)) == "br"
        assert choice("", ("br",)) is None  # ``None`` is a result too
    assert calls == [BROWSER, "", BROWSER, ""]


def test_headers_that_take_turns_are_all_kept(choice: RepeatedChoice, calls: list[str]) -> None:
    headers = [f"header-{number}" for number in range(100)]  # enough for hashes with equal last digits
    for _ in range(5):
        for header in headers:
            choice(header, ("br",))
    assert calls == headers * 2


def test_offers_are_kept_apart(choice: RepeatedChoice) -> None:
    for _ in range(3):
        assert (choice(BROWSER, ("br", "gzip")), choice(BROWSER, ("gzip", "br"))) == ("br", "gzip")


def test_values_that_come_once_are_not_kept(choice: RepeatedChoice, calls: list[str]) -> None:
    for _ in range(2):
        choice(BROWSER, ("br",))
    for number in range(20_000):
        choice(f"made-up-{number}", ("br",))
    assert len(choice._results) == 1
    calls.clear()
    choice(BROWSER, ("br",))
    assert calls == []


def test_long_values_are_never_kept(choice: RepeatedChoice) -> None:
    for _ in range(5):
        choice("x" * (_repeated._MAX_LENGTH + 1), ("br",))
    assert not choice._results


def test_memory_is_bounded(choice: RepeatedChoice, calls: list[str]) -> None:
    tracemalloc.start()
    try:
        for number in range(3000):
            value = f"{number:0{_repeated._MAX_LENGTH}}"
            for _ in range(2):
                choice(value, ("br",))
            calls.clear()
            assert len(choice._results) <= _repeated._MAX_RESULTS
        assert tracemalloc.get_traced_memory()[0] < 200_000
    finally:
        tracemalloc.stop()


_CODINGS = st.sampled_from(["gzip", "x-gzip", "br", "zstd", "identity", "*", "GZIP", "", "q"])
_WEIGHTS = st.sampled_from(["", ";q=0", ";q=0.5", "; q=1.0", ";q=x", ";v=1"])


@given(
    st.lists(st.tuples(_CODINGS, _WEIGHTS), max_size=5), st.sampled_from([("zstd", "br", "gzip"), ("gzip",)])
)
def test_codings_are_those_of_the_parser(parts: list[tuple[str, str]], offers: tuple[str, ...]) -> None:
    header = ", ".join(name + weight for name, weight in parts)
    for _ in range(3):
        assert negotiate_coding(header, offers) == choose_coding(accepted_codings([header]), offers)


@given(
    st.lists(st.sampled_from(["text/html", "*/*;q=0.1", "text/*", "application/json;q=0", "bad", "a/b;q=2"]))
)
def test_media_types_are_those_of_the_parser(parts: list[str]) -> None:
    offers = ("application/json", "text/html")
    for _ in range(3):
        assert negotiate_repeated(",".join(parts), offers) == negotiate(",".join(parts), offers)

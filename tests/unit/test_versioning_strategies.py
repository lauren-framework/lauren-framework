"""``Versioning`` strategies: option validation and what each one reads from a request."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from lauren import Deprecation, Versioning
from lauren._versioning._runtime import _overlap, _shape
from lauren.exceptions import StartupError
from lauren.types import Headers


def _request(headers: dict[str, str] | None = None, query: dict[str, list[str]] | None = None) -> Any:
    return SimpleNamespace(headers=Headers(list((headers or {}).items())), query_params=query or {})


def _read(versioning: Versioning, **kwargs: Any) -> tuple[str, ...]:
    return versioning.strategies[0].candidates(_request(**kwargs))


def test_header_and_query_values() -> None:
    assert _read(Versioning.header("X-V"), headers={"x-v": " 2 "}) == ("2",)
    assert _read(Versioning.header("X-V"), headers={"x-v": " "}) == ()
    assert _read(Versioning.query("v"), query={"v": ["3", "4"]}) == ("3",)
    assert _read(Versioning.query("v")) == ()


@pytest.mark.parametrize(
    ("accept", "expected"),
    [
        ("application/json; version=2", ("2",)),
        ("application/json;q=0.5;version=2", ("2",)),
        ('application/json; version="2.1"', ("2.1",)),
        ("application/json; VERSION=2", ("2",)),
        ("application/json; version=1;q=0.2, text/html, */*;version=3", ("3", "1")),
        ("application/json; version=2;q=0", ()),
        ("application/json; version=2;q=abc", ()),
        ('application/json; note="a,b;version=9"; version=2', ("2",)),
        ("application/json; version=2, text/json; version=2", ("2",)),
        ("garbage;;;,/;version=2, ;=", ()),
        ("*/*", ()),
        ("", ()),
    ],
)
def test_media_type_parameters(accept: str, expected: tuple[str, ...]) -> None:
    assert _read(Versioning.media_type(), headers={"accept": accept}) == expected


def test_vendor_media_types() -> None:
    vendor = Versioning.vendor_media_type("application/vnd.acme.v{version}+json")
    accept = "application/vnd.acme.v3+json;q=0.5, application/vnd.ACME.v4+json, application/vnd.other.v1+json"
    assert _read(vendor, headers={"accept": accept}) == ("4", "3")
    strategy: Any = vendor.strategies[0]
    assert strategy.plain_accept("text/html, application/vnd.acme.v3+json;q=0.5") == (
        "text/html, application/json;q=0.5"
    )


def test_a_long_accept_header_yields_a_bounded_number_of_candidates() -> None:
    accept = ",".join(f"application/json;version={i}" for i in range(500))
    assert len(_read(Versioning.media_type(), headers={"accept": accept})) == 8


def test_a_custom_extractor_must_return_text() -> None:
    assert Versioning.custom(lambda r: "7").strategies[0].candidates(_request()) == ("7",)
    assert Versioning.custom(lambda r: None).strategies[0].candidates(_request()) == ()
    with pytest.raises(TypeError, match="must return a str"):
        Versioning.custom(lambda r: 7).strategies[0].candidates(_request())  # type: ignore[arg-type,return-value]


async def _async_extract(request: Any) -> str:
    return "1"


@pytest.mark.parametrize(
    "build",
    [
        lambda: Versioning(()),
        lambda: Versioning.uri("a/b"),
        lambda: Versioning.uri(default="a b"),
        lambda: Versioning.header("bad name"),
        lambda: Versioning.header(supported="12"),
        lambda: Versioning.header(supported=[]),
        lambda: Versioning.header(supported=["1", "1"]),
        lambda: Versioning.header(supported=["1", 2]),  # type: ignore[list-item]
        lambda: Versioning.header(default="3", supported=["1"]),
        lambda: Versioning.header(report="yes"),  # type: ignore[arg-type]
        lambda: Versioning.header(deprecations={"1": "old"}),  # type: ignore[dict-item]
        lambda: Versioning.header(on_unsupported=500),
        lambda: Versioning.header(clock=1),  # type: ignore[arg-type]
        lambda: Versioning.query("a&b"),
        lambda: Versioning.media_type("q"),
        lambda: Versioning.vendor_media_type("application/vnd.acme+json"),
        lambda: Versioning.vendor_media_type("application/v{version}.{version}+json"),
        lambda: Versioning.vendor_media_type("app{version}/json"),
        lambda: Versioning.vendor_media_type("v{version}"),
        lambda: Versioning.custom("header"),  # type: ignore[arg-type]
        lambda: Versioning.custom(_async_extract),  # type: ignore[arg-type]
        lambda: Versioning.custom(lambda r: None, vary="Accept"),
        lambda: Versioning.any_of(Versioning.header()),
        lambda: Versioning.any_of(Versioning.header(), Versioning.uri()),
        lambda: Versioning.any_of(Versioning.header(), Versioning.query(default="1")),
        lambda: Versioning.any_of(Versioning.header(), "query"),  # type: ignore[arg-type]
    ],
)
def test_an_invalid_option_fails_when_the_value_is_built(build: Any) -> None:
    with pytest.raises(StartupError) as info:
        build()
    assert info.value.detail["reason"] == "invalid_versioning"


def test_shared_options_are_normalised() -> None:
    config = Versioning.any_of(
        Versioning.header("X-V"),
        Versioning.query("v"),
        default="1",
        supported=["1", "2"],
        deprecations={"1": Deprecation()},
    )
    assert config.supported == ("1", "2")
    assert [s.describe() for s in config.strategies] == ["header (X-V)", "query (v)"]
    assert not config.is_uri and Versioning.uri().is_uri


@pytest.mark.parametrize(
    ("a", "b", "expected"),
    [
        ("/users/{id}", "/users/{user_id:int}", True),
        ("/users/{id}", "/users/me", True),
        ("/users", "/posts", False),
        ("/users", "/users/{id}", False),
        ("/{*rest}", "/users/1/x", True),
        ("/files/{*rest}", "/files", True),
        ("/files/{*rest}", "/users", False),
        ("/", "/", True),
    ],
)
def test_template_overlap(a: str, b: str, expected: bool) -> None:
    assert _overlap(_shape(a), _shape(b)) is expected
    assert _overlap(_shape(b), _shape(a)) is expected

"""Input that ends up in a cookie cannot add attributes to it or turn it into another cookie."""

from __future__ import annotations

from typing import Any

import pytest

from lauren import Response, SessionConfig
from lauren._sessions._config import resolve_session_config
from lauren.sessions import SessionConfigError


def _cookie(*args: Any, **kwargs: Any) -> str | None:
    return Response(b"").with_cookie(*args, **kwargs).headers.get("set-cookie")


@pytest.mark.parametrize(
    ("part", "arguments"),
    [
        ("name", {"key": "a; Domain=evil.example"}),
        ("value", {"value": "1; Domain=evil.example"}),
        ("value", {"value": ";"}),
        ("path", {"path": "/; HttpOnly"}),
        ("domain", {"domain": "example.com; SameSite=None"}),
        ("same_site", {"same_site": "lax; Domain=evil.example"}),
        ("max_age", {"max_age": "1; Domain=evil.example"}),
    ],
)
def test_no_part_can_add_an_attribute(part: str, arguments: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match=f"cookie {part} ") as info:
        _cookie(**{"key": "sid", "value": "1", **arguments})
    assert "evil" not in str(info.value)  # it may be a secret


@pytest.mark.parametrize("name", ["", "a=b", "a b", " a", "a\t", "a\xa0"])
def test_a_name_that_browsers_would_read_differently_is_refused(name: str) -> None:
    # "=__Host-sid=1" and "a=b=1" set other cookies than the ones asked for.
    with pytest.raises(ValueError, match="cookie name "):
        _cookie(name, "1")
    with pytest.raises(ValueError, match="cookie name "):
        Response(b"").delete_cookie(name)


@pytest.mark.parametrize("value", ["", "a=b==", "a b", '{"a": 1, "b": "x"}', "a,b", "caf\xe9", "a%3Bb"])
def test_other_values_are_sent_as_written(value: str) -> None:
    assert _cookie("sid", value) == f"sid={value}; Path=/"


@pytest.mark.parametrize("name", ["sid", "__Host-sid", "a[b]", "user:1", "a.b"])
def test_usual_names_are_accepted(name: str) -> None:
    assert _cookie(name, 1) == f"{name}=1; Path=/"


@pytest.mark.parametrize("option", [{"cookie_name": "a=b"}, {"path": "/;x"}, {"domain": "a.example; Secure"}])
def test_a_session_cookie_is_checked_at_startup(option: dict[str, str]) -> None:
    with pytest.raises(SessionConfigError, match="cookie"):
        resolve_session_config(SessionConfig(secret="x" * 32, **option))  # type: ignore[arg-type]

"""Deprecation lifecycle: header syntax, precedence, ``after_sunset`` and successors."""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any

import pytest

from lauren import (
    Deprecation,
    LaurenFactory,
    Versioning,
    controller,
    deprecated,
    get,
    module,
    version,
)
from lauren.exceptions import NotFoundError, StartupError
from lauren.testing import TestClient
from lauren.types import Response

ON, SUNSET = date(2026, 1, 1), date(2027, 1, 1)


def _client(*controllers: type, versioning: Any = None, module_options: Any = None) -> TestClient:
    root = module(controllers=list(controllers), **(module_options or {}))(type("Root", (), {}))
    return TestClient(LaurenFactory.create(root, versioning=versioning))


def test_the_headers_follow_their_rfcs() -> None:
    value = Deprecation(on=ON, sunset=datetime(2027, 1, 1, 2, tzinfo=timezone(timedelta(hours=2))))
    headers = dict(value.headers())
    assert headers["deprecation"] == "@1767225600"
    assert headers["sunset"] == "Fri, 01 Jan 2027 00:00:00 GMT"
    assert parsedate_to_datetime(headers["sunset"]) == datetime(2027, 1, 1, tzinfo=timezone.utc)


def test_a_deprecated_route_needs_no_versioning_and_covers_errors() -> None:
    @controller("/old")
    class Old:
        @deprecated(on=ON, sunset=SUNSET, link="https://example.com/migrate", successor="new.show")
        @get("/{id}")
        async def show(self, id: int) -> dict:
            if id == 0:
                raise NotFoundError("no")
            return {"id": id}

        @get("/plain")
        async def plain(self) -> dict:
            return {}

    @controller("/new", name="new")
    class New:
        @get("/{id:int}", name="show")
        async def show(self, id: int) -> dict:
            return {"id": id}

    with _client(Old, New) as client:
        for path, status in (("/old/7", 200), ("/old/0", 404)):
            response = client.get(path)
            assert response.status_code == status
            assert response.headers["deprecation"] == "@1767225600"
            assert "sunset" in response.headers
            assert '<https://example.com/migrate>; rel="deprecation"' in response.headers["link"]
            assert f'<{path.replace("old", "new")}>; rel="successor-version"' in response.headers["link"]
        # A value the successor's stricter template refuses: no link instead of a broken one.
        refused = client.get("/old/x")
        assert refused.status_code == 422
        assert "successor-version" not in refused.headers["link"]
        assert "deprecation" not in client.get("/old/plain").headers


def test_the_closest_declaration_wins_as_a_whole() -> None:
    @version("1")
    @deprecated(on=ON)
    @controller("/a")
    class A:
        @deprecated(sunset=SUNSET)
        @get("/route")
        async def route(self) -> dict:
            return {}

        @get("/ctrl")
        async def ctrl(self) -> dict:
            return {}

    @version("1")
    @controller("/b")
    class B:
        @get("/")
        async def b(self) -> dict:
            return {}

    versioning = Versioning.uri(deprecations={"1": Deprecation(link="/docs/v1")})
    with _client(A, B, versioning=versioning) as client:
        route = client.get("/v1/a/route").headers
        assert "sunset" in route and "deprecation" not in route
        assert "deprecation" in client.get("/v1/a/ctrl").headers
        assert client.get("/v1/b").headers["link"].startswith("</docs/v1>")


def test_a_header_set_by_the_handler_is_kept() -> None:
    shared = Response.text("ok").with_header("sunset", "custom").with_header("vary", "Origin")

    @version("1")
    @controller("/a")
    class A:
        @deprecated(sunset=SUNSET)
        @get("/")
        async def a(self) -> Response:
            return shared

    with _client(A, versioning=Versioning.header(default="1")) as client:
        for _ in range(2):
            response = client.get("/a")
            assert response.headers["sunset"] == "custom"
            assert response.headers["vary"] == "Origin, X-API-Version"
    assert shared.headers.get("vary") == "Origin"


def test_after_sunset_policies(caplog: pytest.LogCaptureFixture) -> None:
    now = [datetime(2026, 6, 1, tzinfo=timezone.utc)]

    @version("1")
    @controller("/a")
    class A:
        @deprecated(sunset=SUNSET, after_sunset="gone")
        @get("/gone")
        async def gone(self) -> dict:
            return {}

        @deprecated(sunset=SUNSET, after_sunset="warn")
        @get("/warn")
        async def warn(self) -> dict:
            return {}

    with _client(A, versioning=Versioning.uri(clock=lambda: now[0])) as client:
        assert client.get("/v1/a/gone").status_code == 200
        assert client.get("/v1/a/warn").status_code == 200
        now[0] = datetime(2027, 1, 1, tzinfo=timezone.utc)
        response = client.get("/v1/a/gone")
        assert response.status_code == 410
        assert response.json()["error"]["detail"]["reason"] == "sunset"
        assert "sunset" in response.headers
        with caplog.at_level(logging.WARNING, logger="lauren"):
            assert [client.get("/v1/a/warn").status_code for _ in range(3)] == [200, 200, 200]
        assert len([r for r in caplog.records if "after its sunset date" in r.message]) == 1


def test_a_past_sunset_that_is_still_served_is_logged_at_startup(caplog: pytest.LogCaptureFixture) -> None:
    @controller("/a")
    class A:
        @deprecated(sunset=date(2020, 1, 1))
        @get("/")
        async def a(self) -> dict:
            return {}

    with caplog.at_level(logging.WARNING, logger="lauren"):
        _client(A)
    assert any("past their sunset date" in r.message for r in caplog.records)


def _failing(successor: Any, path: str = "/", **kwargs: Any) -> StartupError:
    @controller("/a", name="a")
    class A:
        @deprecated(successor=successor)
        @get(path, name="old")
        async def old(self) -> dict:
            return {}

        @get("/by/{key}", name="keyed")
        async def keyed(self, key: str) -> dict:
            return {}

    with pytest.raises(StartupError) as info:
        _client(A)
    return info.value


def test_successor_mistakes_fail_startup() -> None:
    assert _failing("nope").detail["reason"] == "unknown_successor"
    assert _failing("a.old").detail["reason"] == "unknown_successor"
    assert _failing(lambda: None).detail["reason"] == "unknown_successor"
    assert _failing("a.keyed").detail["reason"] == "invalid_deprecation"


def test_the_successor_is_the_next_version_still_current() -> None:
    def build(*versions: str, **options: Any) -> type:
        @version(*versions)
        @controller("/u")
        class U:
            @get("/{id}", name="u.show")
            async def show(self, id: str) -> dict:
                return {}

        return deprecated(**options)(U) if options else U

    old = build("1", successor="u.show", on=ON)
    middle = build("2", on=ON)
    with _client(old, middle, build("3", "10"), versioning=Versioning.uri()) as client:
        assert client.get("/v1/u/a%2Fb").status_code in (200, 404)
        assert '</v3/u/7>; rel="successor-version"' in client.get("/v1/u/7").headers["link"]
    last = build("9", successor="u.show")
    with pytest.raises(StartupError) as info:
        _client(build("1"), build("2"), last, versioning=Versioning.uri())
    assert info.value.detail["reason"] == "unknown_successor"


def test_deprecating_an_unknown_version_fails_startup() -> None:
    @version("1")
    @controller("/a")
    class A:
        @get("/")
        async def a(self) -> dict:
            return {}

    with pytest.raises(StartupError) as info:
        _client(A, versioning=Versioning.uri(deprecations={"7": Deprecation()}))
    assert info.value.detail == {"reason": "invalid_deprecation", "versions": ["7"]}

"""Emptying a session is saved with the cookie store too: the browser drops its cookie."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from lauren import (
    InMemoryRevocationStore,
    InMemorySessionStore,
    LaurenFactory,
    Session,
    SessionConfig,
    SignedCookieSessionStore,
    controller,
    get,
    module,
    post,
)
from lauren.testing import TestClient

EMPTY: dict[str, Callable[[Session], Any]] = {
    "clear": lambda s: s.clear(),
    "del": lambda s: s.__delitem__("user_id"),
    "pop": lambda s: s.pop("user_id"),
    "popitem": lambda s: s.popitem(),
    "clear after a new id": lambda s: (s.regenerate_id(), s.clear()),
}
CONFIGS: dict[str, dict[str, Any]] = {
    "plain": {},
    "no limit": {"max_age": None},
    "idle timeout": {"idle_timeout": 60},
    "rolling": {"rolling": True},
}


def client(action: Callable[[Session], Any] = Session.clear, **config: Any) -> TestClient:
    @controller("/s")
    class Api:
        @post("/login")
        async def login(self, session: Session) -> dict[str, Any]:
            session["user_id"] = "u-42"
            return {}

        @post("/act")
        async def act(self, session: Session) -> dict[str, Any]:
            action(session)
            return {}

        @get("/")
        async def show(self, session: Session) -> dict[str, Any]:
            return {"data": session.as_dict(), "new": session.is_new}

    @module(controllers=[Api])
    class AppModule: ...

    config.setdefault("store", SignedCookieSessionStore())
    app = LaurenFactory.create(AppModule, sessions=SessionConfig(secret="s" * 32, **config))
    return TestClient(app, base_url="https://testserver")


def cookie(c: TestClient) -> str:
    return c.post("/s/login").headers["set-cookie"].split(";")[0]


@pytest.mark.parametrize("revocation", [False, True], ids=["", "revocation"])
@pytest.mark.parametrize("config", CONFIGS.values(), ids=CONFIGS)
@pytest.mark.parametrize("action", EMPTY.values(), ids=EMPTY)
def test_an_emptied_session_is_gone(
    action: Callable[[Session], Any], config: dict[str, Any], revocation: bool
) -> None:
    if revocation:
        if config.get("max_age", 1) is None:
            pytest.skip("revocation needs a limit")
        config = {**config, "revocation_store": InMemoryRevocationStore()}
    with client(action, **config) as c:
        old = cookie(c)
        assert c.get("/s/").json()["data"] == {"user_id": "u-42"}
        response = c.post("/s/act")
        assert response.headers["set-cookie"].startswith("lauren_session=;")
        assert "Max-Age=0" in response.headers["set-cookie"]
        assert c.get("/s/").json() == {"data": {}, "new": True}
        # A copy of the old cookie: only a revocation store can refuse it.
        copied = c.new_session().get("/s/", headers={"cookie": old}).json()["data"]
        assert copied == ({} if revocation else {"user_id": "u-42"})
        # The visitor can log in again.
        c.post("/s/login")
        assert c.get("/s/").json()["data"] == {"user_id": "u-42"}


@pytest.mark.parametrize("revocation", [False, True], ids=["", "revocation"])
@pytest.mark.parametrize("rolling", [False, True], ids=["", "rolling"])
def test_a_visitor_without_a_valid_session_gets_no_cookie(rolling: bool, revocation: bool) -> None:
    def act(session: Session) -> None:
        session["a"] = 1
        session.regenerate_id()
        session.clear()

    store = InMemoryRevocationStore() if revocation else None
    with client(act, rolling=rolling, max_age=60, revocation_store=store) as c:
        valid = cookie(c)
        name, value = valid.split("=", 1)
        for sent in ("", f"{name}={value[:-2]}xx", f"{name}=x{value}", f"{name}={_expired(c)}", f"{name}="):
            response = c.new_session().post("/s/act", headers={"cookie": sent} if sent else {})
            assert response.status_code == 200
            assert "set-cookie" not in response.headers, sent


def flash_client(revocation: Any, slow_login: Callable[[], Any] | None = None) -> TestClient:
    @controller("/s")
    class Api:
        @post("/flash")
        async def flash(self, session: Session) -> dict[str, Any]:
            session["flash"] = "hi"
            return {}

        @post("/show")
        async def show_flash(self, session: Session) -> dict[str, Any]:
            session.pop("flash")
            return {}

        @post("/clear")
        async def clear(self, session: Session) -> dict[str, Any]:
            session.clear()
            return {}

        @post("/login")
        async def login(self, session: Session) -> dict[str, Any]:
            if slow_login is not None:
                await slow_login()
            session["user_id"] = "u-42"
            return {}

        @get("/")
        async def data(self, session: Session) -> dict[str, Any]:
            return session.as_dict()

    @module(controllers=[Api])
    class AppModule: ...

    config = SessionConfig(secret="s" * 32, store=SignedCookieSessionStore(), revocation_store=revocation)
    return TestClient(LaurenFactory.create(AppModule, sessions=config), base_url="https://testserver")


def test_a_login_during_a_request_that_shows_a_flash_message() -> None:
    """Both requests carry the same anonymous session: showing the message must not end the login."""

    async def show_flash() -> None:
        response = await c.new_session().arequest("POST", "/s/show", headers={"cookie": sent[0]})
        assert "Max-Age=0" in response.header("set-cookie")

    sent: list[str] = []
    c = flash_client(InMemoryRevocationStore(), show_flash)
    sent.append(c.new_session().post("/s/flash").headers["set-cookie"].split(";")[0])
    response = c.new_session().post("/s/login", headers={"cookie": sent[0]})
    new = response.headers["set-cookie"].split(";")[0]
    assert c.new_session().get("/s/", headers={"cookie": new}).json()["user_id"] == "u-42"


def test_clear_revokes_an_anonymous_session_too() -> None:
    """The user can be stored under another key than ``user_id_key``."""
    c = flash_client(InMemoryRevocationStore())
    old = c.new_session().post("/s/flash").headers["set-cookie"].split(";")[0]
    c.new_session().post("/s/clear", headers={"cookie": old})
    assert c.new_session().get("/s/", headers={"cookie": old}).json() == {}


def _expired(c: TestClient) -> str:
    """A cookie with a correct signature whose time is over."""
    from lauren._sessions._engine import _SessionEngine

    engine = c.app.container.singletons()[_SessionEngine]
    return engine._encode_and_sign(
        {"d": {"user_id": "u-42"}, "x": 1.0, "t": 0.0, "j": "j"}, enforce_size=True
    )


def test_a_session_that_still_has_data_is_saved_as_before() -> None:
    def act(session: Session) -> None:
        session["theme"] = "dark"
        del session["user_id"]

    with client(act) as c:
        cookie(c)
        assert "Max-Age=0" not in c.post("/s/act").headers["set-cookie"]
        assert c.get("/s/").json() == {"data": {"theme": "dark"}, "new": False}


@pytest.mark.parametrize("revocation", [False, True], ids=["", "revocation"])
def test_a_server_side_store_empties_the_stored_session(revocation: bool) -> None:
    store = InMemoryRevocationStore() if revocation else None
    with client(store=InMemorySessionStore(), revocation_store=store) as c:
        old = cookie(c)
        c.post("/s/act")
        assert c.new_session().get("/s/", headers={"cookie": old}).json()["data"] == {}

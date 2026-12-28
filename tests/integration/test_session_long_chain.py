"""A logout with an old cookie ends all that followed it, however often the id changed, and does so once."""

from __future__ import annotations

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
from lauren._sessions import _engine
from lauren.stores import MemoryStore
from lauren.testing import TestClient

CHANGES = 30
HOUR = 3600.0


class Clock:
    now = 1_000.0

    def __call__(self) -> float:
        return self.now


def counted(cls: type, *names: str) -> Any:
    """``cls``, counting the calls of its methods; from the call number ``fail_from`` on, they raise."""

    def make(name: str) -> Any:
        async def call(self: Any, *args: Any, **kwargs: Any) -> Any:
            self.calls += 1
            if self.fail_from is not None and self.calls >= self.fail_from:
                raise ConnectionError("down")
            return await getattr(cls, name)(self, *args, **kwargs)

        return call

    return type(cls.__name__, (cls,), {"calls": 0, "fail_from": None, **{n: make(n) for n in names}})


Sessions = counted(InMemorySessionStore, "load", "save", "delete", "_end", "_has_ended", "_forget_successor")
Revocations = counted(InMemoryRevocationStore, "_end_token", "is_token_revoked", "_forget_successor")
Shared = counted(MemoryStore, "get", "set", "set_if_absent", "delete", "exists")

KINDS: dict[str, Any] = {
    "sessions in memory": lambda clock: (s := Sessions(clock=clock), {"store": s}),
    "sessions in a Store": lambda clock: (s := Shared(max_entries=1_000, clock=clock), {"store": s}),
    "cookies, revoked in memory": lambda clock: (
        s := Revocations(clock=clock),
        {"store": SignedCookieSessionStore(), "revocation_store": s},
    ),
    "cookies, revoked in a Store": lambda clock: (
        s := Shared(max_entries=1_000, clock=clock),
        {"store": SignedCookieSessionStore(), "revocation_store": s},
    ),
}


class Browser:
    """Keeps every cookie it got."""

    def __init__(self, kind: str) -> None:
        self.clock = Clock()
        self.store, config = KINDS[kind](self.clock)

        @controller("/")
        class Api:
            @get("/")
            async def user(self, session: Session) -> dict[str, Any]:
                return {"user": session.get("user_id")}

            @post("/login")
            async def login(self, session: Session) -> dict[str, Any]:
                session.regenerate_id()
                session["user_id"] = "u1"
                return {}

            @post("/logout")
            async def logout(self, session: Session) -> dict[str, Any]:
                session.invalidate()
                return {}

        @module(controllers=[Api])
        class App: ...

        sessions = SessionConfig(secret="s" * 32, max_age=int(HOUR), **config)
        self.app = LaurenFactory.create(App, sessions=sessions)
        self.name = sessions.cookie_name
        self.cookies: list[str] = []

    def send(self, method: str, path: str, cookie: str | None) -> Any:
        # A client of its own: it must not remember the cookies.
        client = TestClient(self.app)
        response = client.request(
            method, path, headers={} if cookie is None else {"cookie": f"{self.name}={cookie}"}
        )
        set_cookie = response.headers.get("set-cookie")
        if path == "/login":
            assert set_cookie is not None
            self.cookies.append(set_cookie.split(";")[0].partition("=")[2])
        return response

    def log_in(self, changes: int) -> None:
        for _ in range(changes + 1):
            self.send("POST", "/login", self.cookies[-1] if self.cookies else None)
        assert self.user(self.cookies[-1]) == "u1"

    def user(self, cookie: str) -> Any:
        return self.send("GET", "/", cookie).json()["user"]

    def log_out(self, cookie: str) -> tuple[int, int]:
        """The status, and the number of store calls."""
        before = self.store.calls
        status = self.send("POST", "/logout", cookie).status_code
        return status, self.store.calls - before


@pytest.fixture(params=KINDS)
def browser(request: pytest.FixtureRequest) -> Browser:
    made = Browser(request.param)
    made.log_in(CHANGES)
    return made


def test_a_repeated_logout_does_not_walk_again(browser: Browser) -> None:
    assert browser.log_out(browser.cookies[0])[0] == 200
    assert browser.user(browser.cookies[-1]) is None
    # With any cookie of the chain, not only with the one that came first.
    for cookie in browser.cookies:
        status, calls = browser.log_out(cookie)
        assert status == 200
        assert calls < 10
    assert [browser.user(cookie) for cookie in browser.cookies] == [None] * (CHANGES + 1)


def test_a_logout_that_fails_on_its_way_can_be_repeated(browser: Browser) -> None:
    """The way to the current session is kept until that has ended."""
    browser.store.fail_from = browser.store.calls + CHANGES
    assert browser.log_out(browser.cookies[0])[0] == 503
    browser.store.fail_from = None
    assert browser.user(browser.cookies[-1]) == "u1"
    assert browser.log_out(browser.cookies[0])[0] == 200
    assert browser.user(browser.cookies[-1]) is None


@pytest.mark.parametrize("kind", KINDS)
def test_a_logout_has_worked_once_every_session_has_ended(kind: str) -> None:
    """Whichever call fails: 200 means that nobody is logged in, and a 503 can be repeated."""
    statuses = []
    at = 1
    while True:
        browser = Browser(kind)
        browser.log_in(3)
        browser.store.fail_from = browser.store.calls + at
        status, calls = browser.log_out(browser.cookies[0])
        browser.store.fail_from = None
        statuses.append(status)
        if status == 200:
            assert [browser.user(cookie) for cookie in browser.cookies] == [None] * 4
        assert browser.log_out(browser.cookies[0])[0] == 200
        assert [browser.user(cookie) for cookie in browser.cookies] == [None] * 4
        if calls < at:
            break
        at += 1
    # Shortening the way comes last, and is no reason for a logout to fail.
    first = statuses.index(200)
    assert 503 not in statuses[first:]
    assert len(statuses) - first > 2


def test_the_notes_stay_as_long_as_the_cookies(browser: Browser) -> None:
    browser.clock.now += HOUR / 2
    assert browser.log_out(browser.cookies[0])[0] == 200
    browser.clock.now += HOUR / 2 - 5
    assert [browser.user(cookie) for cookie in browser.cookies] == [None] * (CHANGES + 1)


@pytest.mark.parametrize("kind", [kind for kind in KINDS if kind.startswith("cookies")])
def test_a_revoked_cookie_does_not_come_back_in_its_last_second(
    kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    browser = Browser(kind)
    monkeypatch.setattr(_engine, "_now", browser.clock)
    browser.log_in(1)
    browser.clock.now += 0.5
    assert browser.log_out(browser.cookies[0])[0] == 200
    browser.clock.now += HOUR - 0.6
    assert [browser.user(cookie) for cookie in browser.cookies] == [None, None]


async def test_shortening_does_not_push_out_the_notes_of_others() -> None:
    """A full store drops the oldest notes first, and a long chain must not become the newest."""
    sessions, tokens = InMemorySessionStore(max_entries=2), InMemoryRevocationStore(max_entries=2)
    for name in ("old", "other"):
        await sessions._end(name, "next", 60)
        await tokens._end_token(name, "next", ttl=60)
    await sessions._forget_successor("old", 60)
    await tokens._forget_successor("old", 60)
    await sessions._end("newest", "", 60)
    await tokens._end_token("newest", "", ttl=60)
    assert await sessions._has_ended("other")
    assert await tokens.is_token_revoked("other")

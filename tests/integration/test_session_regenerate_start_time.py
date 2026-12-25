"""What ``regenerate_id()`` does for "log out everywhere".

With ``InMemoryRevocationStore`` it can spare this device. With every other revocation store,
``revoke_user()`` ends the session of the calling request too.

The clock stands still unless a test moves it: a login and a revocation within one tick
would otherwise make the tests depend on the resolution of the system clock.
"""

from __future__ import annotations

import asyncio
import base64
import json
import time
from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from lauren import (
    InMemoryRevocationStore,
    InMemorySessionStore,
    LaurenFactory,
    RevocationStore,
    Session,
    SessionConfig,
    SignedCookieSessionStore,
    controller,
    get,
    module,
    post,
)
from lauren.stores import MemoryStore, StoreRevocationStore
from lauren.testing import TestClient


class Clock:
    def __init__(self) -> None:
        self.now = time.time()

    def __call__(self) -> float:
        return self.now


@pytest.fixture(autouse=True)
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    clock = Clock()
    monkeypatch.setattr(time, "time", clock)
    return clock


class App:
    """The app of the guide; ``steps`` is what ``/s/steps`` does with its session."""

    def __init__(self, clock: Clock, session_store: Any, revocation: Any, user_id: Any = "u1", **config: Any):
        self.clock = clock
        self.revocation = revocation
        self.spares = isinstance(revocation, InMemoryRevocationStore)
        self.reached: list[str] = []
        self.steps: Callable[[Session, Any], Awaitable[None]] | None = None
        app = self

        @controller("/s")
        class Api:
            @post("/anonymous")
            async def anonymous(self, session: Session) -> dict[str, Any]:
                session["seen"] = True
                return {}

            @post("/login")
            async def login(self, session: Session) -> dict[str, Any]:
                session.regenerate_id()
                session["user_id"] = user_id
                return {}

            # Copied from docs/guides/sessions.md.
            @post("/logout-everywhere")
            async def logout_everywhere(self, session: Session, revocation: RevocationStore) -> dict:
                await revocation.revoke_user(session["user_id"])  # revokes all OTHER sessions
                session.regenerate_id()  # keep THIS device logged in
                return {"ok": True}

            @post("/steps")
            async def run_steps(self, session: Session, revocation: RevocationStore) -> dict[str, Any]:
                app.reached.append("steps")
                assert app.steps is not None
                await app.steps(session, revocation)
                return {}

            @get("/")
            async def show(self, session: Session) -> dict[str, Any]:
                return {"user_id": session.get("user_id")}

        @module(controllers=[Api])
        class AppModule: ...

        sessions = SessionConfig(secret="s" * 32, store=session_store, revocation_store=revocation, **config)
        self.client = TestClient(LaurenFactory.create(AppModule, sessions=sessions))

    def send(self, path: str, cookie: str | None = None) -> str:
        """Post, and return the client's cookie afterwards."""
        response = self.client.new_session().post(path, headers={"cookie": cookie} if cookie else {})
        assert response.status_code == 200, response.text
        return _cookie_of(response) or cookie or ""

    async def asend(self, path: str, cookie: str) -> str:
        response = await self.client.new_session().arequest("POST", path, headers={"cookie": cookie})
        assert response.status_code == 200, response.text
        return _cookie_of(response) or cookie

    def user(self, cookie: str) -> Any:
        return self.client.new_session().get("/s/", headers={"cookie": cookie}).json()["user_id"]


def _cookie_of(response: Any) -> str | None:
    header = response.header("set-cookie")
    return header.split(";")[0] if header else None


def _envelope(cookie: str) -> dict[str, Any]:
    payload = cookie.split("=", 1)[1].strip('"').rsplit(".", 1)[0]
    return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))


@pytest.fixture(params=[InMemorySessionStore, SignedCookieSessionStore])
def session_store(request: pytest.FixtureRequest) -> Any:
    return request.param()


@pytest.fixture(params=["memory", "store"])
def revocation(request: pytest.FixtureRequest) -> Any:
    if request.param == "memory":
        return InMemoryRevocationStore()
    return StoreRevocationStore(MemoryStore(max_entries=100))


@pytest.fixture
def app(clock: Clock, session_store: Any, revocation: Any) -> App:
    return App(clock, session_store, revocation)


@pytest.mark.parametrize("user_id", ["u1", "42", 42, 0])
def test_the_example_of_the_guide(clock: Clock, session_store: Any, revocation: Any, user_id: Any) -> None:
    app = App(clock, session_store, revocation, user_id)
    phone, laptop = app.send("/s/login"), app.send("/s/login")
    clock.now += 10
    new = app.send("/s/logout-everywhere", phone)
    assert app.user(new) == (user_id if app.spares else None)
    assert app.user(laptop) is None
    assert app.user(phone) is None, "the old cookie of this device"
    new = app.send("/s/login", new)
    assert app.user(new) == user_id, "a new login in the same browser"
    clock.now += 10
    again = app.send("/s/logout-everywhere", new)
    assert app.user(again) == (user_id if app.spares else None)


def test_the_example_of_the_guide_for_a_shared_store(app: App, clock: Clock) -> None:
    async def steps(session: Session, revocation: Any) -> None:
        await revocation.revoke_user(session["user_id"])
        session.invalidate()

    app.steps = steps
    phone, laptop = app.send("/s/login"), app.send("/s/login")
    clock.now += 10
    new = app.send("/s/steps", phone)
    assert [app.user(cookie) for cookie in (new, phone, laptop)] == [None] * 3
    assert app.user(app.send("/s/login", new)) == "u1", "at the same moment, in the same browser"


def test_a_login_in_a_browser_with_an_older_anonymous_session(app: App, clock: Clock) -> None:
    anonymous, phone = app.send("/s/anonymous"), app.send("/s/login")
    clock.now += 10
    app.send("/s/logout-everywhere", phone)
    clock.now += 10
    assert app.user(app.send("/s/login", anonymous)) == "u1"


@pytest.mark.parametrize("pause", [0, 1])
def test_a_change_of_id_before_the_revocation(app: App, clock: Clock, pause: int) -> None:
    async def steps(session: Session, revocation: Any) -> None:
        session.regenerate_id()
        clock.now += pause
        await revocation.revoke_user("u1")
        clock.now += 1  # the time of saving does not count

    app.steps = steps
    phone, laptop = app.send("/s/login"), app.send("/s/login")
    clock.now += 10
    new = app.send("/s/steps", phone)
    assert app.user(laptop) is None
    assert app.user(new) == ("u1" if app.spares and not pause else None)


def test_another_request_revokes_after_the_change_of_id(app: App, clock: Clock) -> None:
    phone, thief = app.send("/s/login"), app.send("/s/login")

    async def steps(session: Session, revocation: Any) -> None:
        session.regenerate_id()
        clock.now += 1
        await app.asend("/s/logout-everywhere", phone)
        clock.now += 1

    app.steps = steps
    clock.now += 10
    assert app.user(app.send("/s/steps", thief)) is None


def test_another_request_revokes_before_the_change_of_id(app: App, clock: Clock) -> None:
    """A stolen session cannot wait in a slow request and start anew after the revocation."""
    phone, thief = app.send("/s/login"), app.send("/s/login")
    kept: list[str] = []

    async def steps(session: Session, revocation: Any) -> None:
        kept.append(await app.asend("/s/logout-everywhere", phone))
        clock.now += 1
        session.regenerate_id()

    app.steps = steps
    clock.now += 10
    assert app.user(app.send("/s/steps", thief)) is None
    assert app.user(kept[0]) == ("u1" if app.spares else None)


@pytest.mark.parametrize("own_first", [False, True])
def test_a_revocation_of_its_own_does_not_hide_that_of_another_request(
    app: App, clock: Clock, own_first: bool
) -> None:
    phone, thief = app.send("/s/login"), app.send("/s/login")

    async def steps(session: Session, revocation: Any) -> None:
        if own_first:
            await revocation.revoke_user("u1", cutoff=clock.now - 10)  # spares both
        clock.now += 1
        await app.asend("/s/logout-everywhere", phone)
        clock.now += 1
        if not own_first:
            await revocation.revoke_user("u1")
        session.regenerate_id()

    app.steps = steps
    clock.now += 10
    assert app.user(app.send("/s/steps", thief)) is None


def test_a_revoked_session_does_not_reach_the_handler(app: App, clock: Clock) -> None:
    phone, thief = app.send("/s/login"), app.send("/s/login")
    clock.now += 10
    app.send("/s/logout-everywhere", phone)
    seen: list[Any] = []

    async def steps(session: Session, revocation: Any) -> None:
        seen.append((session.is_new, dict(session)))
        session.regenerate_id()

    app.steps = steps
    assert app.user(app.send("/s/steps", thief)) is None
    assert seen == [(True, {})]


def test_the_revocation_and_the_change_of_id_in_one_tick(app: App, clock: Clock) -> None:
    phone, laptop = app.send("/s/login"), app.send("/s/login")
    clock.now += 0.001
    new = app.send("/s/logout-everywhere", phone)  # the clock stands still in there
    assert app.user(new) == ("u1" if app.spares else None)
    assert app.user(laptop) is None


def test_the_session_does_not_last_longer(clock: Clock, session_store: Any, revocation: Any) -> None:
    async def steps(session: Session, revocation: Any) -> None:
        if app.spares:
            await revocation.revoke_user("u1")
        session.regenerate_id()

    app = App(clock, session_store, revocation, max_age=100)
    app.steps = steps
    phone = app.send("/s/login")
    clock.now += 60
    new = app.send("/s/steps", phone)
    assert _envelope(new)["x"] == _envelope(phone)["x"]
    clock.now += 39
    assert app.user(new) == "u1"
    clock.now += 2
    assert app.user(new) is None


def test_the_last_change_of_id_counts(app: App, clock: Clock) -> None:
    async def steps(session: Session, revocation: Any) -> None:
        session.regenerate_id()
        clock.now += 1
        await revocation.revoke_user("u1")
        session.regenerate_id()

    app.steps = steps
    phone = app.send("/s/login")
    clock.now += 1
    assert app.user(app.send("/s/steps", phone)) == ("u1" if app.spares else None)


def test_a_login_as_somebody_else_in_an_older_session(app: App, clock: Clock) -> None:
    async def steps(session: Session, revocation: Any) -> None:
        session.regenerate_id()
        session["user_id"] = "u2"

    app.steps = steps
    phone = app.send("/s/login")
    clock.now += 10
    asyncio.run(app.revocation.revoke_user("u2"))
    clock.now += 10
    assert app.user(app.send("/s/steps", phone)) == "u2"


def test_another_request_revokes_between_two_revocations_of_its_own(app: App, clock: Clock) -> None:
    phone, thief = app.send("/s/login"), app.send("/s/login")

    async def steps(session: Session, revocation: Any) -> None:
        await revocation.revoke_user("u1", cutoff=clock.now - 10)  # spares both
        clock.now += 1
        await app.asend("/s/logout-everywhere", phone)
        clock.now += 1
        await revocation.revoke_user("u1")
        session.regenerate_id()

    app.steps = steps
    clock.now += 10
    assert app.user(app.send("/s/steps", thief)) is None


def test_two_revocations_of_its_own(app: App, clock: Clock) -> None:
    async def steps(session: Session, revocation: Any) -> None:
        await revocation.revoke_user("u1")
        clock.now += 1
        await revocation.revoke_user("u1")
        session.regenerate_id()

    app.steps = steps
    phone = app.send("/s/login")
    clock.now += 1
    assert app.user(app.send("/s/steps", phone)) == ("u1" if app.spares else None)


class CustomRevocationStore:
    """A store that is not lauren's: nothing says which request set a cutoff."""

    requires_secret = False

    def __init__(self) -> None:
        self.users: dict[str, float] = {}
        self.tokens: set[str] = set()

    async def revoke_token(self, token_id: str, *, ttl: int | None = None) -> None:
        self.tokens.add(token_id)

    async def is_token_revoked(self, token_id: str) -> bool:
        return token_id in self.tokens

    async def revoke_user(self, user_id: Any, *, cutoff: float | None = None, ttl: int | None = None) -> None:
        self.users[str(user_id)] = time.time() if cutoff is None else cutoff

    async def user_cutoff(self, user_id: str) -> float | None:
        return self.users.get(str(user_id))


def test_a_store_of_your_own_ends_this_device_too(clock: Clock, session_store: Any) -> None:
    app = App(clock, session_store, CustomRevocationStore())
    anonymous, phone, laptop = app.send("/s/anonymous"), app.send("/s/login"), app.send("/s/login")
    clock.now += 10
    new = app.send("/s/logout-everywhere", phone)
    assert app.user(laptop) is None
    assert app.user(new) is None
    clock.now += 10
    assert app.user(app.send("/s/login", anonymous)) == "u1"


def test_without_a_revocation_store_the_cookie_holds_no_time(clock: Clock) -> None:
    @controller("/s")
    class Api:
        @post("/login")
        async def login(self, session: Session) -> dict[str, Any]:
            session["user_id"] = "u1"
            session.regenerate_id()
            return {}

    @module(controllers=[Api])
    class AppModule: ...

    sessions = SessionConfig(secret="s" * 32, store=SignedCookieSessionStore())
    client = TestClient(LaurenFactory.create(AppModule, sessions=sessions))
    cookie = _cookie_of(client.post("/s/login"))
    assert cookie is not None
    assert set(_envelope(cookie)) == {"d", "x"}

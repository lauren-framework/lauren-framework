"""A revoked session cookie stays revoked until it has expired."""

from __future__ import annotations

from typing import Any

import pytest

from lauren import (
    InMemoryRevocationStore,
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

HOUR = 3600


class Clock:
    now = 1_000.0

    def __call__(self) -> float:
        return self.now


@pytest.mark.parametrize("path", ["/logout", "/login"])
@pytest.mark.parametrize(
    "store", [InMemoryRevocationStore, lambda clock: MemoryStore(max_entries=10, clock=clock)]
)
def test_a_revoked_cookie_does_not_come_back(store: Any, path: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """After a logout, and after the change of id at a login."""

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

    clock = Clock()
    monkeypatch.setattr(_engine, "_now", clock)
    revocation = store(clock=clock)
    sessions = SessionConfig(
        secret="s" * 32, max_age=HOUR, store=SignedCookieSessionStore(), revocation_store=revocation
    )
    app = LaurenFactory.create(App, sessions=sessions)

    def send(method: str, path: str, headers: dict[str, str]) -> Any:
        return TestClient(app).request(method, path, headers=headers)  # it remembers no cookies

    cookie = {"cookie": send("POST", "/login", {}).headers["set-cookie"].split(";")[0]}
    assert send("GET", "/", cookie).json() == {"user": "u1"}
    clock.now += 0.5
    assert send("POST", path, cookie).status_code == 200
    for passed in (0.0, HOUR - 0.6, 0.05):
        clock.now += passed
        assert send("GET", "/", cookie).json() == {"user": None}

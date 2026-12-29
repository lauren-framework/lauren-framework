"""A store that fails at any single step of a request, also while another request changes the session.

Whatever fails: a session that ended stays ended, a logout is only reported when it is done, and
what one request could not find out does not log anybody in.
"""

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
from lauren.stores import MemoryStore


class Failures:
    """Fails the ``at``-th store call, before or after the store carried it out; ``lasting``: and all later ones."""

    def __init__(self) -> None:
        self.at = 0  # nothing fails
        self.after = self.lasting = False
        self.count = 0
        self.happened = False

    def due(self) -> bool:
        if not self.at:
            return False
        self.count += 1
        due = self.count >= self.at if self.lasting else self.count == self.at
        self.happened |= due
        return due


class Down(Exception):
    pass


def failing(target: Any, failures: Failures, names: tuple[str, ...]) -> Any:
    """``target`` whose methods ``names`` count as store calls."""

    def wrap(name: str) -> Any:
        method = getattr(target, name)

        async def call(*args: Any, **kwargs: Any) -> Any:
            due = failures.due()
            if due and not failures.after:
                raise Down(name)
            result = await method(*args, **kwargs)
            if due:
                raise Down(name)
            return result

        return call

    for name in names:
        setattr(target, name, wrap(name))
    return target


STORE = ("get", "set", "delete", "exists", "set_if_absent")
SESSIONS = ("load", "save", "delete", "_end", "_has_ended")
TOKENS = ("_end_token", "is_token_revoked", "user_cutoff")


class SharedStore(MemoryStore):
    """Without ``__slots__``, so that its methods can be replaced."""


def shared(failures: Failures) -> Any:
    return failing(SharedStore(max_entries=1000), failures, STORE)


class OwnSessions:
    """The public methods only."""

    requires_secret = True
    client_side = False

    def __init__(self) -> None:
        inner = InMemorySessionStore()
        self.new_id, self.load, self.save, self.delete = inner.new_id, inner.load, inner.save, inner.delete


class OwnRevocations:
    def __init__(self) -> None:
        inner = InMemoryRevocationStore()
        self.revoke_token, self.is_token_revoked = inner.revoke_token, inner.is_token_revoked
        self.revoke_user, self.user_cutoff = inner.revoke_user, inner.user_cutoff


KINDS: dict[str, Callable[[Failures], dict[str, Any]]] = {
    "memory": lambda f: {"store": failing(InMemorySessionStore(), f, SESSIONS)},
    "strict": lambda f: {"store": failing(InMemorySessionStore(strict=True), f, SESSIONS)},
    "store": lambda f: {"store": shared(f)},
    "store-revocable": lambda f: {"store": shared(f), "revocation_store": shared(f)},
    "cookie-memory": lambda f: {
        "store": SignedCookieSessionStore(),
        "revocation_store": failing(InMemoryRevocationStore(), f, TOKENS),
    },
    "cookie-store": lambda f: {"store": SignedCookieSessionStore(), "revocation_store": shared(f)},
}
#: Without the notes of lauren's stores, only what happens in one request can be promised.
OWN: dict[str, Callable[[Failures], dict[str, Any]]] = {
    "own-sessions": lambda f: {"store": failing(OwnSessions(), f, ("load", "save", "delete"))},
    "own-tokens": lambda f: {
        "store": SignedCookieSessionStore(),
        "revocation_store": failing(OwnRevocations(), f, ("revoke_token", "is_token_revoked", "user_cutoff")),
    },
}


def _clear_and_flash(session: Session) -> None:
    session.clear()
    session["flash"] = "bye"


LOGOUTS: dict[str, Callable[[Session], Any]] = {
    "invalidate": lambda session: session.invalidate(),
    "clear": lambda session: session.clear(),
    "flash": _clear_and_flash,
}


class App:
    cookie: str | None = None

    def __init__(self, make: Callable[[Failures], dict[str, Any]], **options: Any) -> None:
        self.failures = Failures()
        self.meanwhile: str | None = None
        self.other: tuple[int, str | None] | None = None
        app = self

        @controller("/s")
        class Api:
            @post("/{action}")
            async def act(self, session: Session, action: str) -> dict[str, Any]:
                if app.meanwhile is not None:
                    await app.run_other(app.meanwhile)
                if action == "login":
                    session.regenerate_id()
                    session["user_id"] = "u1"
                elif action in LOGOUTS:
                    LOGOUTS[action](session)
                elif action == "regenerate":
                    session.regenerate_id()
                elif action == "write":
                    session["n"] = 1
                return {}

            @get("/")
            async def show(self, session: Session) -> dict[str, Any]:
                return {"user_id": session.get("user_id")}

        @module(controllers=[Api])
        class AppModule: ...

        config = SessionConfig(secret="s" * 32, cookie_name="sid", **make(self.failures), **options)
        self.asgi = LaurenFactory.create(AppModule, sessions=config)

    async def run_other(self, action: str) -> None:
        """Another request with the same cookie, while the store works."""
        at, self.failures.at, self.meanwhile = self.failures.at, 0, None
        self.other = await self.call("POST", action, self.cookie)
        assert self.other[0] == 200
        self.failures.at = at

    async def call(self, method: str, action: str, cookie: str | None) -> tuple[int, str | None]:
        """The status and the new cookie: ``None`` when it stays, ``""`` when it is deleted."""
        status, headers, _ = await self._send(method, f"/s/{action}", cookie)
        cookies = [value for name, value in headers if name == b"set-cookie"]
        assert len(cookies) < 2
        return status, cookies[0].decode().split(";")[0].partition("=")[2] if cookies else None

    async def user(self, cookie: str | None) -> str | None:
        status, _, body = await self._send("GET", "/s/", cookie)
        assert status == 200
        return "u1" if b"u1" in body else None

    async def _send(self, method: str, path: str, cookie: str | None) -> tuple[int, Any, bytes]:
        sent: list[Any] = []

        async def receive() -> dict[str, Any]:
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message: Any) -> None:
            sent.append(message)

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method,
            "scheme": "https",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "root_path": "",
            "headers": [(b"cookie", f"sid={cookie}".encode())] if cookie else [],
            "client": ("127.0.0.1", 1),
            "server": ("testserver", 443),
        }
        await self.asgi(scope, receive, send)
        body = b"".join(message.get("body", b"") for message in sent[1:])
        return sent[0]["status"], sent[0]["headers"], body


async def every_step(
    make: Any,
    action: str,
    meanwhile: str | None,
    after: bool,
    lasting: bool,
    check: Any,
    **options: Any,
) -> None:
    """Run ``action`` once for each of its store calls, with that call failing, and ``check`` the end."""
    for at in range(1, 40):
        app = App(make, **options)
        _, cookie = await app.call("POST", "login", None)
        assert cookie
        app.cookie = cookie
        app.meanwhile = meanwhile
        failures = app.failures
        failures.at, failures.after, failures.lasting = at, after, lasting
        status, new = await app.call("POST", action, cookie)
        failures.at = 0
        app.meanwhile = None
        assert status in (200, 503)
        if status == 503:
            assert new is None, f"step {at}: a failed request must not touch the cookie"
        await check(app, at, status, new)
        if not failures.happened:
            assert at > 1
            return
    raise AssertionError("no end")


failure = pytest.mark.parametrize("lasting", [False, True], ids=["once", "lasting"])
effect = pytest.mark.parametrize("after", [False, True], ids=["before", "after"])


@failure
@effect
@pytest.mark.parametrize("action", LOGOUTS)
@pytest.mark.parametrize(
    ("kind", "meanwhile"),
    [
        *((kind, meanwhile) for kind in KINDS for meanwhile in (None, "write", "regenerate", "invalidate")),
        *((kind, None) for kind in OWN),
    ],
)
async def test_a_logout_is_done_or_a_503(
    kind: str, meanwhile: str | None, action: str, after: bool, lasting: bool
) -> None:
    async def check(app: App, at: int, status: int, new: str | None) -> None:
        if status == 503:
            status, new = await app.call("POST", action, app.cookie)
            assert status == 200, f"step {at}: the retry"
        others = [app.other[1]] if app.other else []
        for cookie in (app.cookie, new, *others):
            assert await app.user(cookie) is None, f"step {at}"

    await every_step((KINDS | OWN)[kind], action, meanwhile, after, lasting, check)


@failure
@effect
@pytest.mark.parametrize("options", [{}, {"rolling": True}], ids=["fixed", "rolling"])
@pytest.mark.parametrize("action", ["write", "regenerate", "read"])
@pytest.mark.parametrize("logout", LOGOUTS)
@pytest.mark.parametrize("kind", KINDS)
async def test_a_session_that_ended_meanwhile_stays_ended(
    kind: str, logout: str, action: str, options: Any, after: bool, lasting: bool
) -> None:
    async def check(app: App, at: int, status: int, new: str | None) -> None:
        if app.other is None:  # the session could not be loaded, so the handler did not run
            assert status == 503
            return
        for cookie in (app.cookie, new, app.other[1]):
            assert await app.user(cookie) is None, f"step {at}"

    await every_step(KINDS[kind], action, logout, after, lasting, check, **options)


@failure
@effect
@pytest.mark.parametrize("options", [{}, {"rolling": True}], ids=["fixed", "rolling"])
@pytest.mark.parametrize("action", ["write", "regenerate", "login", "read"])
@pytest.mark.parametrize("kind", [*KINDS, *OWN])
async def test_a_failure_logs_nobody_out(
    kind: str, action: str, options: Any, after: bool, lasting: bool
) -> None:
    async def check(app: App, at: int, status: int, new: str | None) -> None:
        old = await app.user(app.cookie)
        if status == 200:
            assert await app.user(new or app.cookie) == "u1", f"step {at}"
            if action in ("regenerate", "login"):
                assert new and old is None, f"step {at}: the old id has to be dead"
        elif not after or action in ("write", "read"):
            assert old == "u1", f"step {at}"
        # Otherwise the old session may have ended although the store reported an error.

    await every_step((KINDS | OWN)[kind], action, None, after, lasting, check, **options)


@pytest.mark.parametrize("max_age", [60, None])
async def test_the_note_outlives_what_a_running_request_can_save(max_age: int | None) -> None:
    now = [0.0]
    store = InMemorySessionStore(clock=lambda: now[0])
    app = App(lambda _: {"store": store}, max_age=max_age)
    _, cookie = await app.call("POST", "login", None)
    app.cookie = cookie
    sid = next(iter(store._entries._data))
    await app.call("POST", "invalidate", cookie)
    now[0] = 86_400.0 - 1
    await store.save(sid, {"user_id": "u1"}, max_age=max_age)  # and then its worker died
    now[0] += 59
    assert await store.load(sid) is not None
    assert await app.user(cookie) is None

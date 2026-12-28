"""Two overlapping requests of one user, in every order of their store operations.

A stolen session must be over once the owner has pressed "log out everywhere", also if the thief's
request is running at that moment and does the same.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, AsyncIterator
from contextvars import ContextVar
from functools import partial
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
from lauren.stores import MemoryStore, Store, StoreRevocationStore, StoreSessionStore

who: ContextVar[str | None] = ContextVar("who", default=None)
locked: ContextVar[bool] = ContextVar("locked", default=False)
OPERATIONS = {"get", "set", "exists", "delete", "set_if_absent"}


LOGOUTS: dict[str, Callable[[Session], Any]] = {
    "invalidate": lambda session: session.invalidate(),
    "clear": lambda session: session.clear(),
    "goodbye": lambda session: (session.clear(), session.update(flash="bye")),
    "pop": lambda session: session.pop("user_id"),
}


class Schedule:
    """Lets one request at a time go on to its next step, in a given order."""

    def __init__(self, order: list[str]) -> None:
        self.order = order  # beyond its end, the first request that waits goes on
        self.taken: list[tuple[str, list[str]]] = []
        self.waiting: dict[str, asyncio.Event] = {}
        self.lock: asyncio.Event | None = None  # held until it is set
        self.blocked: set[str] = set()

    async def step(self) -> None:
        name = who.get()
        if name is not None:
            self.waiting[name] = event = asyncio.Event()
            await event.wait()

    async def run(self, requests: dict[str, Callable[[], Awaitable[str]]]) -> dict[str, str]:
        async def start(name: str) -> str:
            who.set(name)
            await self.step()
            return await requests[name]()

        tasks = {name: asyncio.ensure_future(start(name)) for name in requests}
        while True:
            while any(
                name not in self.waiting and name not in self.blocked and not task.done()
                for name, task in tasks.items()
            ):
                await asyncio.sleep(0)
            if not self.waiting:
                return {name: task.result() for name, task in tasks.items()}
            ready = sorted(self.waiting)
            position = len(self.taken)
            name = (
                self.order[position]
                if self.order[position : position + 1] in [[r] for r in ready]
                else ready[0]
            )
            self.taken.append((name, ready))
            self.waiting.pop(name).set()


class Gated:
    """A store whose operations are atomic, with a pause before each."""

    def __init__(self, inner: Store, app: App) -> None:
        self.inner, self.app = inner, app

    def namespace(self, name: str) -> Gated:
        return Gated(self.inner.namespace(name), self.app)

    def __getattr__(self, name: str) -> Any:
        method = getattr(self.inner, name)
        if name not in OPERATIONS:
            return method

        async def operation(*args: Any, **kwargs: Any) -> Any:
            if name == "set" or not locked.get():  # nobody else writes what is read under the lock
                await self.app.schedule.step()
            return await method(*args, **kwargs)

        return operation


class GatedLock:
    """Stands in for ``lauren.stores.Lock``, which polls: who has to wait here takes no step."""

    def __init__(self, store: Gated, name: str, **options: Any) -> None:
        self.app, self.locked = store.app, False

    async def acquire(self) -> bool:
        await self.app.schedule.step()
        schedule, name = self.app.schedule, who.get() or ""
        while schedule.lock is not None:
            schedule.blocked.add(name)
            await schedule.lock.wait()
        schedule.lock, self.locked = asyncio.Event(), True
        locked.set(True)
        return True

    async def release(self) -> None:
        schedule = self.app.schedule
        assert schedule.lock is not None
        schedule.lock.set()
        schedule.lock, self.locked = None, False
        schedule.blocked.clear()
        locked.set(False)


class GatedMemory(InMemoryRevocationStore):
    """lauren's own class, with a pause before each operation."""

    app: App

    async def revoke_token(self, *args: Any, **kwargs: Any) -> None:
        await self.app.schedule.step()
        await super().revoke_token(*args, **kwargs)

    async def is_token_revoked(self, *args: Any) -> bool:
        await self.app.schedule.step()
        return await super().is_token_revoked(*args)

    async def revoke_user(self, *args: Any, **kwargs: Any) -> None:
        await self.app.schedule.step()
        await super().revoke_user(*args, **kwargs)

    async def user_cutoff(self, *args: Any) -> float | None:
        await self.app.schedule.step()
        return await super().user_cutoff(*args)


class GatedSessions(InMemorySessionStore):
    """lauren's own class, with a pause before each operation."""

    app: App

    async def load(self, *args: Any) -> dict[str, Any] | None:
        await self.app.schedule.step()
        return await super().load(*args)

    async def save(self, *args: Any, **kwargs: Any) -> None:
        await self.app.schedule.step()
        await super().save(*args, **kwargs)

    async def delete(self, *args: Any) -> None:
        await self.app.schedule.step()
        await super().delete(*args)

    async def _end(self, *args: Any) -> str | None:
        await self.app.schedule.step()
        return await super()._end(*args)

    async def _has_ended(self, *args: Any) -> bool:
        await self.app.schedule.step()
        return await super()._has_ended(*args)


class App:
    def __init__(self, session_store: Any, revocation: str | None, **config: Any) -> None:
        self.schedule = Schedule([])
        if isinstance(session_store, GatedSessions):
            session_store.app = self
        elif session_store == "store":
            session_store = StoreSessionStore(Gated(MemoryStore(max_entries=100), self))
        self.revoked: set[str | None] = set()
        store: Any
        if revocation == "memory":
            store = GatedMemory()
            store.app = self
        elif revocation is None:
            store = None
        else:
            store = StoreRevocationStore(Gated(MemoryStore(max_entries=100), self))
        app = self

        @controller("/s")
        class Api:
            @post("/login")
            async def login(self, session: Session) -> dict[str, Any]:
                session.regenerate_id()
                session["user_id"] = "u1"
                return {}

            @post("/{actions}")
            async def act(self, session: Session, actions: str) -> dict[str, Any]:
                if actions == "anonymous":
                    session["flash"] = "hello"
                elif actions == "login-again":  # without regenerate_id()
                    session["user_id"] = "u1"
                if "user_id" not in session:
                    return {}
                for action in actions.split("-"):
                    if action == "revoke":
                        await store.revoke_user("u1")
                        app.revoked.add(who.get())
                    elif action in LOGOUTS:
                        app.revoked.add(who.get())
                        LOGOUTS[action](session)
                    elif action == "write":
                        session["count"] = session.get("count", 0) + 1
                    elif action == "regenerate":
                        await app.schedule.step()
                        session.regenerate_id()
                return {}

            @get("/")
            async def show(self, session: Session) -> dict[str, Any]:
                return {"user_id": session.get("user_id")}

        @module(controllers=[Api])
        class AppModule: ...

        sessions = SessionConfig(secret="s" * 32, store=session_store, revocation_store=store, **config)
        self.asgi = LaurenFactory.create(AppModule, sessions=sessions)

    async def call(self, method: str, path: str, cookie: str) -> tuple[str, bytes]:
        """One request on this event loop, unlike with ``TestClient``: the schedule has to see it."""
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
            "headers": [(b"cookie", cookie.encode())] if cookie else [],
            "client": ("127.0.0.1", 1),
            "server": ("testserver", 443),
        }
        await self.asgi(scope, receive, send)
        assert sent[0]["status"] == 200
        headers = {name.lower(): value.decode() for name, value in sent[0]["headers"]}
        new = headers.get(b"set-cookie", cookie).split(";")[0]
        return new, b"".join(message.get("body", b"") for message in sent[1:])

    async def send(self, path: str, cookie: str = "") -> str:
        return (await self.call("POST", path, cookie))[0]

    async def logged_in(self, cookie: str) -> bool:
        return b"u1" in (await self.call("GET", "/s/", cookie))[1]


@pytest.fixture(autouse=True)
def clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every reading is later than the one before."""
    now = [time.time()]

    def tick() -> float:
        now[0] += 0.001
        return now[0]

    monkeypatch.setattr(time, "time", tick)
    monkeypatch.setattr("lauren._sessions._adapters.Lock", GatedLock)


def next_order(taken: list[tuple[str, list[str]]]) -> list[str] | None:
    """The order after this one, or ``None`` after the last."""
    for position in range(len(taken) - 1, -1, -1):
        name, ready = taken[position]
        later = [other for other in ready if other > name]
        if later:
            return [step for step, _ in taken[:position]] + [later[0]]
    return None


async def all_orders(app: App, thief: str, owner: str) -> AsyncIterator[tuple[list[str], set[str]]]:
    order: list[str] | None = []
    while order is not None:
        app.schedule, app.revoked = Schedule(order), set()
        stolen, own = await app.send("/s/login"), await app.send("/s/login")
        cookies = await app.schedule.run(
            {
                "owner": partial(app.send, f"/s/{owner}", own),
                "thief": partial(app.send, f"/s/{thief}", stolen),
            }
        )
        alive = {name for name, cookie in cookies.items() if await app.logged_in(cookie)}
        assert not await app.logged_in(stolen) or "owner" not in app.revoked
        yield [name for name, _ in app.schedule.taken], alive
        order = next_order(app.schedule.taken)


@pytest.mark.parametrize("revocation", ["memory", "store"])
@pytest.mark.parametrize("session_store", [InMemorySessionStore, SignedCookieSessionStore])
@pytest.mark.parametrize(
    ("thief", "owner"),
    [
        ("regenerate", "revoke-regenerate"),
        ("regenerate", "revoke"),
        ("revoke-regenerate", "revoke-regenerate"),
        ("revoke-regenerate", "revoke"),
        ("regenerate-revoke", "revoke"),
        ("revoke-regenerate-revoke-regenerate", "revoke"),
    ],
)
async def test_a_stolen_session_ends(thief: str, owner: str, session_store: Any, revocation: str) -> None:
    app = App(session_store(), revocation)
    orders = 0
    async for order, alive in all_orders(app, thief, owner):
        orders += 1
        if "owner" in app.revoked:
            assert "thief" not in alive, order
        if revocation == "store" and app.revoked:
            assert not alive, order
    assert orders >= 20


STORES: dict[str, Callable[[], App]] = {
    "memory": lambda: App(GatedSessions(), None),
    "memory-rolling": lambda: App(GatedSessions(), None, rolling=True),
    "memory-revocation": lambda: App(GatedSessions(), "memory"),
    "store": lambda: App("store", None),
    "cookie-memory": lambda: App(SignedCookieSessionStore(), "memory"),
    "cookie-store-rolling": lambda: App(SignedCookieSessionStore(), "store", rolling=True),
}


async def share(app: App, thief: str, owner: str) -> AsyncIterator[tuple[list[str], dict[str, str]]]:
    """Two requests with the same cookie, in every order."""
    order: list[str] | None = []
    while order is not None:
        app.schedule, app.revoked = Schedule(order), set()
        start = await app.send("/s/login" if "login" not in owner else "/s/anonymous")
        requests = {
            "owner": partial(app.send, f"/s/{owner}", start),
            "thief": partial(app.send, f"/s/{thief}", start),
        }
        cookies = await app.schedule.run(requests)
        yield [name for name, _ in app.schedule.taken], {**cookies, "start": start}
        order = next_order(app.schedule.taken)


@pytest.mark.parametrize("store", STORES)
@pytest.mark.parametrize("owner", LOGOUTS)
@pytest.mark.parametrize("thief", ["read", "write", "regenerate"])
async def test_a_request_at_the_same_time_does_not_undo_a_logout(thief: str, owner: str, store: str) -> None:
    app = STORES[store]()
    logouts = 0
    async for order, cookies in share(app, thief, owner):
        if "owner" in app.revoked:  # else the thief's ``regenerate_id()`` had ended this session before
            logouts += 1
            assert [name for name in cookies if await app.logged_in(cookies[name])] == [], order
    assert logouts >= 3


@pytest.mark.parametrize("store", STORES)
@pytest.mark.parametrize("owner", ["login", "login-again"])
@pytest.mark.parametrize("other", ["read", "anonymous"])
async def test_a_request_at_the_same_time_does_not_undo_a_login(other: str, owner: str, store: str) -> None:
    app = STORES[store]()
    async for order, cookies in share(app, other, owner):
        if owner == "login":
            assert await app.logged_in(cookies["owner"]), order


@pytest.mark.parametrize("store", ["memory", "memory-rolling", "memory-revocation", "store"])
async def test_a_login_works_although_its_anonymous_session_ends_meanwhile(store: str) -> None:
    """Another login calls ``regenerate_id()``, this one does not: it gets a new session all the same."""
    app, last = STORES[store](), 0
    async for order, cookies in share(app, "login", "login-again"):
        assert await app.logged_in(cookies["thief"]), order
        if order[-1] == "owner":  # else its session was complete, and was replaced as any other
            last += 1
            assert await app.logged_in(cookies["owner"]), order
    assert last


@pytest.mark.parametrize("logout", LOGOUTS)
@pytest.mark.parametrize("slow", ["read", "write", "regenerate"])
async def test_a_store_of_the_application_keeps_the_logout_too(slow: str, logout: str) -> None:
    class Own:
        """Only what the protocol asks for."""

        requires_secret, client_side = True, False

        def __init__(self) -> None:
            self.rows: dict[str, Any] = {}

        def new_id(self) -> str:
            return f"id{time.time()}"

        async def load(self, session_id: str) -> Any:
            await app.schedule.step()
            return self.rows.get(session_id)

        async def save(self, session_id: str, data: Any, *, max_age: int | None) -> None:
            await app.schedule.step()
            self.rows[session_id] = data

        async def delete(self, session_id: str) -> None:
            await app.schedule.step()
            self.rows.pop(session_id, None)

    app = App(Own(), None, rolling=True)
    start = await app.send("/s/login")
    app.schedule = Schedule(
        ["thief"] * 2 + ["owner"] * 20
    )  # the logout as a whole, once the other has loaded
    cookies = await app.schedule.run(
        {"owner": partial(app.send, f"/s/{logout}", start), "thief": partial(app.send, f"/s/{slow}", start)}
    )
    assert "owner" in app.revoked
    for cookie in (start, *cookies.values()):
        assert not await app.logged_in(cookie)


async def test_a_delayed_cutoff_does_not_replace_a_newer_one() -> None:
    app = App(SignedCookieSessionStore(), "store")
    order: list[str] | None = []
    while order is not None:
        store = StoreRevocationStore(Gated(MemoryStore(max_entries=100), app))
        app.schedule = Schedule(order)

        async def revoke(cutoff: float | None) -> str:
            await store.revoke_user("u1", cutoff=cutoff)
            return ""

        await app.schedule.run({"new": partial(revoke, 200.0), "old": partial(revoke, 100.0)})
        assert await store.user_cutoff("u1") == 200.0, app.schedule.taken
        order = next_order(app.schedule.taken)

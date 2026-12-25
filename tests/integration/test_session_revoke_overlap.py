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
    RevocationStore,
    Session,
    SessionConfig,
    SignedCookieSessionStore,
    controller,
    get,
    module,
    post,
)
from lauren.stores import MemoryStore, Store, StoreRevocationStore

who: ContextVar[str | None] = ContextVar("who", default=None)
OPERATIONS = {"get", "set", "exists", "delete"}


class Schedule:
    """Lets one request at a time go on to its next step, in a given order."""

    def __init__(self, order: list[str]) -> None:
        self.order = order  # beyond its end, the first request that waits goes on
        self.taken: list[tuple[str, list[str]]] = []
        self.waiting: dict[str, asyncio.Event] = {}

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
            for name, task in tasks.items():
                while name not in self.waiting and not task.done():
                    await asyncio.sleep(0)
            if not self.waiting:
                return {name: task.result() for name, task in tasks.items()}
            ready = sorted(self.waiting)
            position = len(self.taken)
            name = self.order[position] if position < len(self.order) else ready[0]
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
            await self.app.schedule.step()
            return await method(*args, **kwargs)

        return operation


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


class App:
    def __init__(self, session_store: Any, revocation: str) -> None:
        self.schedule = Schedule([])
        self.revoked: set[str | None] = set()
        store: Any
        if revocation == "memory":
            store = GatedMemory()
            store.app = self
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
            async def act(
                self, session: Session, revocation: RevocationStore, actions: str
            ) -> dict[str, Any]:
                if "user_id" not in session:
                    return {}
                for action in actions.split("-"):
                    if action == "revoke":
                        await revocation.revoke_user("u1")
                        app.revoked.add(who.get())
                    else:
                        await app.schedule.step()
                        session.regenerate_id()
                return {}

            @get("/")
            async def show(self, session: Session) -> dict[str, Any]:
                return {"user_id": session.get("user_id")}

        @module(controllers=[Api])
        class AppModule: ...

        sessions = SessionConfig(secret="s" * 32, store=session_store, revocation_store=store)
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

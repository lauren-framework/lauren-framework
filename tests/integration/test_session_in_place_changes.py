"""``session["cart"].append(x)`` is not saved, whatever the store, and the log says so."""

from __future__ import annotations

import copy
from collections.abc import Callable
from typing import Any

import pytest

from lauren import (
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
from lauren.testing import TestClient

STORES: dict[str, Callable[[], Any]] = {
    "memory": InMemorySessionStore,
    "store": lambda: MemoryStore(max_entries=100),
    "cookie": SignedCookieSessionStore,
}
START = {"cart": ["apple"], "user": {"tags": []}, "name": "Ada", "n": 1}


def client(store: Any, action: Callable[[Session], Any], **config: Any) -> TestClient:
    @controller("/s")
    class Api:
        @post("/start")
        async def start(self, session: Session) -> dict[str, Any]:
            session.update(copy.deepcopy(START))
            return {}

        @post("/act")
        async def act(self, session: Session) -> dict[str, Any]:
            action(session)
            return {}

        @get("/")
        async def show(self, session: Session) -> dict[str, Any]:
            return {"cart": session["cart"], "user": session["user"]}

    @module(controllers=[Api])
    class AppModule: ...

    app = LaurenFactory.create(AppModule, sessions=SessionConfig(secret="s" * 32, store=store, **config))
    return TestClient(app, base_url="https://testserver", raise_server_exceptions=False)


def warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if "changed in place" in r.getMessage()]


def fail(session: Session) -> None:
    session["cart"].append("secret-item")
    raise RuntimeError("no")


@pytest.mark.parametrize("make", STORES.values(), ids=STORES)
@pytest.mark.parametrize(
    "action",
    [
        lambda s: s["cart"].append("secret-item"),
        lambda s: s.get("cart").append("secret-item"),
        lambda s: s.setdefault("cart", []).append("secret-item"),
        lambda s: s.as_dict()["cart"].append("secret-item"),
        lambda s: [v.append("secret-item") for v in s.values() if isinstance(v, list)],
        fail,
    ],
    ids=["item", "get", "setdefault", "as_dict", "values", "failed request"],
)
def test_a_change_in_place_is_not_saved_and_logged_once(
    make: Callable[[], Any], action: Callable[[Session], Any], caplog: pytest.LogCaptureFixture
) -> None:
    with client(make(), action) as c:
        c.post("/s/start")
        c.post("/s/act")
        c.post("/s/act")
        assert c.get("/s/").json()["cart"] == ["apple"]
    (message,) = warnings(caplog)
    assert "'cart'" in message and "session.mark_modified()" in message
    assert "secret-item" not in message


@pytest.mark.parametrize("make", STORES.values(), ids=STORES)
def test_mark_modified_saves_a_change_in_place(
    make: Callable[[], Any], caplog: pytest.LogCaptureFixture
) -> None:
    def act(session: Session) -> None:
        session["cart"].append("pear")
        session.mark_modified()
        assert session.is_modified
        session["user"]["tags"].append("later")

    with client(make(), act) as c:
        c.post("/s/start")
        c.post("/s/act")
        assert c.get("/s/").json()["cart"] == ["apple", "pear"]
        assert c.get("/s/").json()["user"] == {"tags": ["later"]}
    assert warnings(caplog) == []


class Recording(InMemorySessionStore):
    def __init__(self) -> None:
        super().__init__()
        self.saved: list[dict[str, Any]] = []

    async def save(self, session_id: str, data: dict[str, Any], *, max_age: int | None) -> None:
        self.saved.append(data)
        await super().save(session_id, data, max_age=max_age)


def test_mark_modified_saves_a_change_inside_an_object_of_your_own() -> None:
    class Basket:
        def __init__(self) -> None:
            self.items: list[str] = []

    def act(session: Session) -> None:
        if "basket" not in session:
            session["basket"] = Basket()
        else:
            session["basket"].items.append("pear")
            session.mark_modified()

    store = Recording()
    with client(store, act) as c:
        c.post("/s/act")
        c.post("/s/act")
    assert len(store.saved) == 2
    assert store.saved[1]["basket"].items == ["pear"]


@pytest.mark.parametrize("order", [1, -1])
def test_mark_modified_does_not_bring_back_a_destroyed_session(order: int) -> None:
    def act(session: Session) -> None:
        for step in (Session.invalidate, Session.mark_modified)[::order]:
            step(session)

    store = Recording()
    with client(store, act) as c:
        c.post("/s/start")
        response = c.post("/s/act")
        assert "Max-Age=0" in response.headers["set-cookie"]
        assert c.get("/s/").status_code == 500  # no "cart" any more
    assert len(store.saved) == 1


def test_mark_modified_starts_an_empty_session_in_a_server_side_store() -> None:
    store = Recording()
    with client(store, Session.mark_modified) as c:
        assert "set-cookie" in c.post("/s/act").headers
    assert store.saved == [{}]


def test_mark_modified_sends_no_cookie_for_a_new_empty_session_in_the_cookie_store() -> None:
    with client(SignedCookieSessionStore(), Session.mark_modified) as c:
        assert "set-cookie" not in c.post("/s/act").headers


def test_every_changed_key_is_named(caplog: pytest.LogCaptureFixture) -> None:
    def act(session: Session) -> None:
        session["cart"].clear()
        session["user"]["tags"].append("new")

    with client(InMemorySessionStore(), act) as c:
        c.post("/s/start")
        c.post("/s/act")
    assert ["'cart'" in w for w in warnings(caplog)] == [True, False]
    assert "'user'" in warnings(caplog)[1]


@pytest.mark.parametrize("make", STORES.values(), ids=STORES)
@pytest.mark.parametrize("rolling", [False, True])
def test_a_change_that_is_saved_is_not_logged(
    make: Callable[[], Any], rolling: bool, caplog: pytest.LogCaptureFixture
) -> None:
    def act(session: Session) -> None:
        session["cart"].append("pear")
        if not rolling:
            session["cart"] = session["cart"]

    with client(make(), act, rolling=rolling) as c:
        c.post("/s/start")
        c.post("/s/act")
        assert c.get("/s/").json()["cart"] == ["apple", "pear"]
    assert warnings(caplog) == []


@pytest.mark.parametrize(
    "action",
    [
        lambda s: list(s["cart"]),
        lambda s: s.get("missing", []).append(1),
        lambda s: (s["cart"].append(1), s["cart"].pop()),
        lambda s: (s["cart"].append(1), s.invalidate()),
    ],
    ids=["read", "default", "undone", "logout"],
)
def test_nothing_is_logged_when_nothing_is_lost(
    action: Callable[[Session], Any], caplog: pytest.LogCaptureFixture
) -> None:
    with client(InMemorySessionStore(), action) as c:
        c.post("/s/start")
        assert c.post("/s/act").status_code == 200
    assert warnings(caplog) == []


class Incomparable:
    """Like an array, whose ``==`` has no single truth value."""

    def __eq__(self, other: object) -> Any:
        raise ValueError("ambiguous")

    __hash__ = None  # type: ignore[assignment]


def endless() -> list[Any]:
    items: list[Any] = []
    items.append(items)
    return items


@pytest.mark.parametrize("value", [[Incomparable()], endless()], ids=["incomparable", "endless"])
def test_values_that_cannot_be_compared_do_not_break_a_request(
    value: list[Any], caplog: pytest.LogCaptureFixture
) -> None:
    def act(session: Session) -> None:
        if "odd" in session:
            session["odd"][0] = Incomparable()
        else:
            session["odd"] = value

    with client(InMemorySessionStore(), act) as c:
        assert [c.post("/s/act").status_code for _ in range(3)] == [200] * 3
    assert warnings(caplog) == []


def test_a_key_that_is_not_a_string(caplog: pytest.LogCaptureFixture) -> None:
    def act(session: Any) -> None:
        if 1 in session:
            session[1].append(1)
        else:
            session[1] = []

    with client(InMemorySessionStore(), act) as c:
        assert [c.post("/s/act").status_code for _ in range(2)] == [200, 200]
    assert "value 1 was" in warnings(caplog)[0]


def test_names_from_a_client_cannot_fill_the_log(caplog: pytest.LogCaptureFixture) -> None:
    names = [f"{i}\n" + "x" * 1000 for i in range(150)]

    def act(session: Session) -> None:
        if names[0] not in session:
            session.update({name: [] for name in names})
        else:
            for name in names:
                session[name].append(1)

    with client(InMemorySessionStore(), act) as c:
        c.post("/s/act")
        c.post("/s/act")
    assert len(warnings(caplog)) == 100
    assert all("\n" not in w and len(w) < 600 for w in warnings(caplog))

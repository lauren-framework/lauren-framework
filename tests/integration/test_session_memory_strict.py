"""``InMemorySessionStore(strict=True)`` treats session data as the shared stores do."""

from __future__ import annotations

import asyncio
import datetime
import json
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
from lauren.sessions import JSONSessionSerializer
from lauren.stores import MemoryStore, StoreSessionStore
from lauren.testing import TestClient
from lauren.testing.sessions_contract import SESSION_STORE_CONTRACT_CHECKS, run_session_store_contract

DAY = datetime.date(2026, 1, 2)


def _client(store: Any, value: Any, serializer: Any = None) -> tuple[TestClient, list[Any]]:
    seen: list[Any] = []

    @controller("/s")
    class Api:
        @post("/")
        async def write(self, session: Session) -> dict[str, Any]:
            session["v"] = value
            return {}

        @get("/")
        async def read(self, session: Session) -> dict[str, Any]:
            seen.append(session["v"])
            return {}

    @module(controllers=[Api])
    class AppModule: ...

    config = SessionConfig(secret="s" * 32, store=store, serializer=serializer)
    return TestClient(LaurenFactory.create(AppModule, sessions=config)), seen


def _outcome(store: Any, value: Any) -> Any:
    """What a second request finds, or the status of the request that saves."""
    client, seen = _client(store, value)
    with client:
        status = client.post("/s/").status_code
        if status != 200:
            return status
        assert client.get("/s/").status_code == 200
    return repr(seen[0])  # tells types and the order of keys apart


VALUES = {
    "date": DAY,
    "nested date": {"a": [1, {"b": DAY}]},
    "set": {1, 2},
    "bytes": b"x",
    "mixed keys": {1: "a", "b": 2},
    "tuple": (1, (2, 3)),
    "int keys": {1: "a", 2: "b"},
    "key order": {"b": 1, "a": 2},
    "tuple key": {(1, 2): "a"},
    "plain": {"a": [1, 2.5, None, True, "ü"]},
    "nan": [float("inf")],
}


@pytest.mark.parametrize("value", VALUES.values(), ids=VALUES)
def test_the_strict_store_does_what_the_shared_stores_do(value: Any) -> None:
    strict = _outcome(InMemorySessionStore(strict=True), value)
    assert strict == _outcome(StoreSessionStore(MemoryStore(max_entries=10)), value)
    assert strict == _outcome(SignedCookieSessionStore(), value)


def test_the_default_still_keeps_objects() -> None:
    for name in ("date", "tuple", "int keys", "key order", "mixed keys"):
        assert _outcome(InMemorySessionStore(), VALUES[name]) == repr(VALUES[name])


def test_the_strict_store_uses_the_serializer_of_the_app() -> None:
    class Dates:
        def dumps(self, data: dict[str, Any]) -> bytes:
            return json.dumps(data, default=lambda day: {"day": day.isoformat()}).encode()

        def loads(self, raw: bytes) -> dict[str, Any]:
            def revive(found: dict[str, Any]) -> Any:
                return datetime.date.fromisoformat(found["day"]) if "day" in found else found

            return json.loads(raw, object_hook=revive)

    client, seen = _client(InMemorySessionStore(strict=True), DAY, Dates())
    with client:
        assert client.post("/s/").status_code == 200
        client.get("/s/")
    assert seen == [DAY]


async def test_the_strict_store_passes_the_contract_suite() -> None:
    now = [0.0]

    async def advance(seconds: float) -> None:
        now[0] += seconds

    store = InMemorySessionStore(strict=True, clock=lambda: now[0])
    ran = await run_session_store_contract(lambda: store, advance=advance)
    assert ran == list(SESSION_STORE_CONTRACT_CHECKS)


async def test_a_change_in_place_does_not_reach_the_stored_session() -> None:
    store = InMemorySessionStore(strict=True)
    data = {"cart": [1]}
    await store.save("a", data, max_age=60)
    data["cart"].append(2)
    loaded = await store.load("a")
    assert loaded == {"cart": [1]}
    loaded["cart"].append(3)
    assert await store.load("a") == {"cart": [1]}


async def test_data_that_does_not_fit_leaves_the_stored_session() -> None:
    store = InMemorySessionStore(strict=True)
    await store.save("a", {"n": 1}, max_age=60)
    with pytest.raises(TypeError):
        await store.save("a", {"n": DAY}, max_age=60)
    assert await store.load("a") == {"n": 1}


# -- the error names the value ---------------------------------------------


@pytest.mark.parametrize(
    ("data", "message"),
    [
        ({"born": DAY}, r"session\['born'\] is a date, which JSON cannot store"),
        ({"cart": [1, 2], "owner": {"id": 7}, "tags": {3}}, r"session\['tags'\] is a set"),
        ({"user": {"tags": [1, {2}]}}, r"session\['user'\]\['tags'\]\[1\] is a set"),
        ({"n": ("a", b"x")}, r"session\['n'\]\[1\] is a bytes"),
        ({"n": {1: 1, "a": 2}}, r"session\['n'\] has keys of different types \(int, str\)"),
        ({"n": {None: 1, 2: 2}}, r"session\['n'\] has keys of different types \(NoneType, int\)"),
        ({"n": {(1, 2): 1}}, r"session\['n'\] has a key that is a tuple"),
        ({1: "a", "b": 2}, r"session has keys of different types"),
    ],
)
def test_the_json_serializer_says_where_the_value_is(data: Any, message: str) -> None:
    with pytest.raises(TypeError, match=message):
        JSONSessionSerializer().dumps(data)


def test_the_error_does_not_show_the_value() -> None:
    class Card:
        def __repr__(self) -> str:
            return "4111-1111"

    with pytest.raises(TypeError) as caught:
        JSONSessionSerializer().dumps({"card": Card()})
    assert "4111" not in str(caught.value)


def test_numbers_of_different_types_are_fine_as_keys() -> None:
    assert JSONSessionSerializer().dumps({"n": {1: "a", 2.5: "b"}})  # type: ignore[dict-item]


def test_data_that_contains_itself_is_still_an_error() -> None:
    loop: list[Any] = []
    loop.append(loop)
    with pytest.raises((ValueError, RecursionError)):
        JSONSessionSerializer().dumps({"a": loop})
    with pytest.raises(TypeError, match=r"session\['b'\] is a date"):
        JSONSessionSerializer().dumps({"b": DAY, "c": loop})


# -- together with the notes about ended sessions --------------------------


def test_a_logout_ends_a_strict_session_although_its_row_stays() -> None:
    store = InMemorySessionStore(strict=True)
    client, _ = _client(store, 1)
    with client:
        cookie = {"cookie": client.post("/s/").header("set-cookie").split(";")[0]}
        sid = next(iter(store._entries._data))
        assert asyncio.run(store._end(sid, "", None)) is None
        client.cookies.clear()
        assert client.post("/s/", headers=cookie).header("set-cookie") is not None  # a new session
        assert asyncio.run(store.load(sid)) is None


async def test_a_strict_session_that_cannot_be_decoded_is_none() -> None:
    class Broken(JSONSessionSerializer):
        def loads(self, raw: bytes) -> dict[str, Any]:
            raise ValueError("x")

    store = InMemorySessionStore(strict=True)
    await store.save("a", {"n": 1}, max_age=60)
    store._serializer = Broken()
    assert await store.load("a") is None

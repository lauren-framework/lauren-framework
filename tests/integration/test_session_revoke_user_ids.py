"""``revoke_user()`` ends a user's sessions whatever the type of the id."""

from __future__ import annotations

import enum
import time
import uuid
from collections.abc import Callable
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

UUID = uuid.UUID("12345678-1234-5678-1234-567812345678")
REVOCATION_STORES: dict[str, Callable[[], Any]] = {
    "memory": InMemoryRevocationStore,
    "store": lambda: StoreRevocationStore(MemoryStore(max_entries=100)),
}


class Name(str, enum.Enum):
    BOB = "7"


class Number(enum.IntEnum):
    BOB = 7


class Plain(enum.Enum):
    BOB = "7"
    UUID = UUID


stores = pytest.mark.parametrize("make", REVOCATION_STORES.values(), ids=REVOCATION_STORES)


@stores
@pytest.mark.parametrize("session_store", [InMemorySessionStore, SignedCookieSessionStore])
@pytest.mark.parametrize("user_id", ["u-42", "42", 42, 0, -1, True])
def test_log_out_everywhere_as_in_the_guide(
    user_id: Any, session_store: Any, make: Callable[[], Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [time.time()]
    monkeypatch.setattr(time, "time", lambda: now[0])

    @controller("/s")
    class Api:
        @post("/login")
        async def login(self, session: Session) -> dict[str, Any]:
            session["user_id"] = user_id
            return {}

        @post("/everywhere")
        async def everywhere(self, session: Session, revocation: RevocationStore) -> dict[str, Any]:
            await revocation.revoke_user(session["user_id"])
            return {}

        @get("/")
        async def show(self, session: Session) -> dict[str, Any]:
            return {"user_id": session.get("user_id")}

    @module(controllers=[Api])
    class AppModule: ...

    config = SessionConfig(secret="s" * 32, store=session_store(), revocation_store=make())
    with TestClient(LaurenFactory.create(AppModule, sessions=config)) as phone:
        laptop = phone.new_session()
        phone.post("/s/login")
        laptop.post("/s/login")
        assert laptop.get("/s/").json() == {"user_id": user_id}
        now[0] += 1  # a coarse system clock may not tell the login from the revocation
        phone.post("/s/everywhere")
        assert laptop.get("/s/").json() == {"user_id": None}


@stores
@pytest.mark.parametrize("user_id", [42, 0, UUID, b"raw", True, "42", 7.0], ids=repr)
async def test_an_id_and_its_text_are_the_same_user(user_id: Any, make: Callable[[], Any]) -> None:
    store = make()
    await store.revoke_user(user_id, cutoff=5.0, ttl=60)
    assert await store.user_cutoff(str(user_id)) == 5.0
    assert await store.user_cutoff(user_id) == 5.0
    await store.revoke_user(str(user_id), cutoff=6.0, ttl=60)
    assert await store.user_cutoff(user_id) == 6.0


@stores
@pytest.mark.parametrize("session_store", [InMemorySessionStore, SignedCookieSessionStore])
@pytest.mark.parametrize("revoked", [*Name, *Number, Plain.BOB, "7", 7], ids=repr)
@pytest.mark.parametrize("stored", [*Name, *Number, "7", 7], ids=repr)
def test_a_member_of_an_enum_is_its_value(
    stored: Any, revoked: Any, session_store: Any, make: Callable[[], Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The in-memory session store keeps the member, a cookie its value."""
    now = [time.time()]
    monkeypatch.setattr(time, "time", lambda: now[0])

    @controller("/s")
    class Api:
        @post("/login")
        async def login(self, session: Session) -> dict[str, Any]:
            session["user_id"] = stored
            return {}

        @post("/revoke")
        async def revoke(self, revocation: RevocationStore) -> dict[str, Any]:
            await revocation.revoke_user(revoked)
            return {}

        @get("/")
        async def show(self, session: Session) -> dict[str, Any]:
            return {"logged_in": "user_id" in session}

    @module(controllers=[Api])
    class AppModule: ...

    config = SessionConfig(secret="s" * 32, store=session_store(), revocation_store=make())
    with TestClient(LaurenFactory.create(AppModule, sessions=config)) as phone:
        phone.post("/s/login")
        assert phone.get("/s/").json() == {"logged_in": True}
        now[0] += 1
        phone.new_session().post("/s/revoke")
        assert phone.get("/s/").json() == {"logged_in": False}


async def test_an_enum_of_uuids_is_stored_as_the_text_of_the_uuid() -> None:
    store = InMemoryRevocationStore()
    await store.revoke_user(Plain.UUID, cutoff=5.0)
    assert await store.user_cutoff(str(UUID)) == 5.0


@pytest.mark.parametrize("user_id", ["u-42", "42", "\u00e9", 42, 0])
async def test_entries_of_an_older_worker_still_count(user_id: Any) -> None:
    backend = MemoryStore(max_entries=10)
    store = StoreRevocationStore(backend)
    await store.store.set(f"user:{user_id}", b"5.0")  # as 1.16.1 wrote it
    assert await store.user_cutoff(user_id) == 5.0
    await store.revoke_user(user_id, cutoff=6.0)
    assert await store.store.get(f"user:{user_id}") == b"6.0"


@stores
async def test_nobody_cannot_be_logged_out(make: Callable[[], Any]) -> None:
    store = make()
    with pytest.raises(TypeError, match="user id"):
        await store.revoke_user(None, ttl=60)
    with pytest.raises(TypeError, match="user id"):
        await store.user_cutoff(None)
    assert await store.user_cutoff("None") is None

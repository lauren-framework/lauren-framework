"""lauren's session stores pass the contract suites, and every rule is seen to fail."""

from __future__ import annotations

import asyncio
import copy
import secrets
import time
import uuid
from collections.abc import Callable
from typing import Any

import pytest

from lauren import InMemoryRevocationStore, InMemorySessionStore, SignedCookieSessionStore
from lauren.stores import MemoryStore, StoreRevocationStore, StoreSessionStore
from lauren.testing.sessions_contract import (
    REVOCATION_STORE_CONTRACT_CHECKS,
    SESSION_STORE_CONTRACT_CHECKS,
    run_revocation_store_contract,
    run_session_store_contract,
)


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0
        self.advanced = 0.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds
        self.advanced += seconds


SESSION_STORES: dict[str, Callable[[Clock], Any]] = {
    "memory": lambda clock: InMemorySessionStore(clock=clock),
    "store": lambda clock: StoreSessionStore(MemoryStore(max_entries=10_000, clock=clock)),
}
REVOCATION_STORES: dict[str, Callable[[Clock], Any]] = {
    "memory": lambda clock: InMemoryRevocationStore(clock=clock),
    "store": lambda clock: StoreRevocationStore(MemoryStore(max_entries=10_000, clock=clock)),
}


@pytest.mark.parametrize("check", SESSION_STORE_CONTRACT_CHECKS)
@pytest.mark.parametrize("make", SESSION_STORES.values(), ids=SESSION_STORES)
async def test_the_session_stores_of_lauren(make: Callable[[Clock], Any], check: str) -> None:
    clock = Clock()
    store = make(clock)
    assert await run_session_store_contract(lambda: store, advance=clock.advance, checks=[check]) == [check]
    left = store._entries if isinstance(store, InMemorySessionStore) else store._lauren_backend._map
    assert len(left) == 0  # the suite cleans up


@pytest.mark.parametrize("check", REVOCATION_STORE_CONTRACT_CHECKS)
@pytest.mark.parametrize("make", REVOCATION_STORES.values(), ids=REVOCATION_STORES)
async def test_the_revocation_stores_of_lauren(make: Callable[[Clock], Any], check: str) -> None:
    clock = Clock()
    store = make(clock)
    ran = await run_revocation_store_contract(lambda: store, advance=clock.advance, checks=[check])
    assert ran == [check]


async def test_a_store_that_keeps_the_data_in_the_cookie_gets_the_checks_that_apply() -> None:
    clock = Clock()
    ran = await run_session_store_contract(SignedCookieSessionStore, advance=clock.advance)
    assert ran == ["protocol", "new_id"]


async def test_expiry_needs_advance_and_no_more_than_three_seconds() -> None:
    ran = await run_session_store_contract(InMemorySessionStore, concurrency=10)
    assert ran == [name for name in SESSION_STORE_CONTRACT_CHECKS if name != "expiry"]
    ran = await run_revocation_store_contract(InMemoryRevocationStore, concurrency=10)
    assert ran == [name for name in REVOCATION_STORE_CONTRACT_CHECKS if name != "expiry"]
    clock = Clock()

    async def advance(seconds: float) -> None:
        clock.advance(seconds)

    await run_session_store_contract(lambda: InMemorySessionStore(clock=clock), advance=advance)
    assert 0 < clock.advanced <= 3


@pytest.mark.parametrize("run", [run_session_store_contract, run_revocation_store_contract])
async def test_an_unknown_check_is_refused(run: Any) -> None:
    with pytest.raises(ValueError, match="nope"):
        await run(InMemorySessionStore, checks=["nope"])


async def test_ids_with_as_many_random_bits_as_a_uuid4_are_enough() -> None:
    class Store(InMemorySessionStore):
        def new_id(self) -> str:
            return uuid.uuid4().hex

    await run_session_store_contract(Store, checks=["new_id"])


# -- broken session stores -------------------------------------------------


class Plain:
    """A correct store. Each broken store changes one thing."""

    requires_secret = True
    client_side = False

    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self.rows: dict[str, tuple[Any, float | None]] = {}

    def new_id(self) -> str:
        return secrets.token_urlsafe(32)

    def ends(self, max_age: int | None) -> float | None:
        return self.clock() + max_age if max_age else None

    async def load(self, session_id: str) -> Any:
        data, ends = self.rows.get(session_id, (None, None))
        return None if ends is not None and self.clock() >= ends else copy.deepcopy(data)

    async def save(self, session_id: str, data: Any, *, max_age: int | None) -> None:
        self.rows[session_id] = (copy.deepcopy(data), self.ends(max_age))

    async def delete(self, session_id: str) -> None:
        self.rows.pop(session_id, None)


class NoFlag(Plain):
    requires_secret = None  # type: ignore[assignment]


class NoDelete(Plain):
    delete = None  # type: ignore[assignment]


class IntegerId(Plain):
    def new_id(self) -> Any:
        return secrets.randbits(128)


class RepeatedId(Plain):
    def new_id(self) -> str:
        return secrets.choice("abc") * 40


class CountedId(Plain):
    count = 0

    def new_id(self) -> str:
        type(self).count += 1
        return f"session-{self.count:040}"


class ShortId(Plain):
    def new_id(self) -> str:
        return secrets.token_hex(8)


class MissingIsEmpty(Plain):
    async def load(self, session_id: str) -> Any:
        return await super().load(session_id) or {}


class EmptyIsMissing(Plain):
    async def load(self, session_id: str) -> Any:
        return await super().load(session_id) or None


class SavesNothing(Plain):
    async def save(self, session_id: str, data: Any, *, max_age: int | None) -> None: ...


class ReadsOnce(Plain):
    async def load(self, session_id: str) -> Any:
        data = await super().load(session_id)
        self.rows.pop(session_id, None)
        return data


class Merges(Plain):
    async def save(self, session_id: str, data: Any, *, max_age: int | None) -> None:
        old = self.rows.get(session_id, ({}, None))[0]
        await super().save(session_id, {**old, **data}, max_age=max_age)


def converting(convert: Callable[[Any], Any]) -> type[Plain]:
    """A store that changes some values, as an encoder may."""

    def walk(value: Any) -> Any:
        if isinstance(value, dict):
            return {key: walk(item) for key, item in value.items()}
        if isinstance(value, list):
            return [walk(item) for item in value]
        return convert(value)

    class Converting(Plain):
        async def save(self, session_id: str, data: Any, *, max_age: int | None) -> None:
            await super().save(session_id, walk(data), max_age=max_age)

    return Converting


class DottedKeys(Plain):
    async def save(self, session_id: str, data: Any, *, max_age: int | None) -> None:
        await super().save(session_id, {k.replace(".", "_"): v for k, v in data.items()}, max_age=max_age)


class KeepsTheDict(Plain):
    async def save(self, session_id: str, data: Any, *, max_age: int | None) -> None:
        self.rows[session_id] = (dict(data), self.ends(max_age))


class LoadsTheDict(Plain):
    async def load(self, session_id: str) -> Any:
        data = await super().load(session_id)
        return None if data is None else dict(self.rows[session_id][0])


class LoadsFromACache(Plain):
    """Forgets the cached dict on save, but gives the same one to two readers."""

    async def load(self, session_id: str) -> Any:
        cached = self.__dict__.setdefault("cache", {})
        reads = self.__dict__["reads"] = self.__dict__.get("reads", 0) + 1
        if reads in (2, 3):
            return cached.setdefault(session_id, await super().load(session_id))
        return await super().load(session_id)


class LendsItsRow(Plain):
    """Gives the first reader after the check of ``save()`` the stored object itself."""

    async def load(self, session_id: str) -> Any:
        reads = self.__dict__["reads"] = self.__dict__.get("reads", 0) + 1
        return self.rows[session_id][0] if reads == 2 else await super().load(session_id)


class NeverDeletes(Plain):
    async def delete(self, session_id: str) -> None: ...


class DeletesAll(Plain):
    async def delete(self, session_id: str) -> None:
        self.rows.clear()


class DeleteRaises(Plain):
    async def delete(self, session_id: str) -> None:
        del self.rows[session_id]


class DeleteNeedsARow(Plain):
    """Fine for a session that was deleted, not for one that was never there."""

    async def delete(self, session_id: str) -> None:
        if session_id not in self.rows:
            raise LookupError(session_id)
        self.rows[session_id] = (None, None)


class Tombstones(Plain):
    async def delete(self, session_id: str) -> None:
        self.__dict__.setdefault("dead", set()).add(session_id)

    async def load(self, session_id: str) -> Any:
        return None if session_id in self.__dict__.get("dead", ()) else await super().load(session_id)


class OneRow(Plain):
    async def load(self, session_id: str) -> Any:
        return await super().load("row")

    async def save(self, session_id: str, data: Any, *, max_age: int | None) -> None:
        await super().save("row", data, max_age=max_age)


class UpdatesAll(Plain):
    """``UPDATE sessions SET data = ...`` without ``WHERE``."""

    async def save(self, session_id: str, data: Any, *, max_age: int | None) -> None:
        for key in [k for k in self.rows if session_id in self.rows] + [session_id]:
            await super().save(key, data, max_age=max_age)


class ZeroExpiresAtOnce(Plain):
    def ends(self, max_age: int | None) -> float | None:
        return None if max_age is None else self.clock() + max_age


class NoneExpiresAtOnce(Plain):
    def ends(self, max_age: int | None) -> float | None:
        return self.clock() + (max_age or 0) if max_age != 0 else None


class NeverExpires(Plain):
    def ends(self, max_age: int | None) -> float | None:
        return None


class KeepsTheFirstLimit(Plain):
    async def save(self, session_id: str, data: Any, *, max_age: int | None) -> None:
        old = self.rows.get(session_id)
        await super().save(session_id, data, max_age=max_age)
        if old is not None:
            self.rows[session_id] = (self.rows[session_id][0], old[1])


class OnlyExtends(Plain):
    async def save(self, session_id: str, data: Any, *, max_age: int | None) -> None:
        old = self.rows.get(session_id, (None, 0))[1]
        await super().save(session_id, data, max_age=max_age)
        data, ends = self.rows[session_id]
        self.rows[session_id] = (data, None if ends is None or old is None else max(old, ends))


class OnlyShortens(Plain):
    async def save(self, session_id: str, data: Any, *, max_age: int | None) -> None:
        old = self.rows.get(session_id, (None, None))[1]
        await super().save(session_id, data, max_age=max_age)
        data, ends = self.rows[session_id]
        self.rows[session_id] = (data, min((e for e in (old, ends) if e is not None), default=None))


class KeepsTheLimitWithout(Plain):
    """``if max_age: EXPIRE`` after an update that keeps the old limit."""

    keeps: tuple[int | None, ...] = (None, 0)

    async def save(self, session_id: str, data: Any, *, max_age: int | None) -> None:
        old = self.rows.get(session_id)
        await super().save(session_id, data, max_age=max_age)
        if old is not None and max_age in self.keeps:
            self.rows[session_id] = (self.rows[session_id][0], old[1])


class KeepsTheLimitForZero(KeepsTheLimitWithout):
    keeps = (0,)


class ExpiredForGood(Plain):
    async def save(self, session_id: str, data: Any, *, max_age: int | None) -> None:
        ends = self.rows.get(session_id, (None, None))[1]
        if ends is None or self.clock() < ends:
            await super().save(session_id, data, max_age=max_age)


class LoadExtends(Plain):
    async def load(self, session_id: str) -> Any:
        data = await super().load(session_id)
        if data is not None and self.rows[session_id][1] is not None:
            self.rows[session_id] = (data, self.clock() + 2)
        return data


class SharedCursor(Plain):
    async def load(self, session_id: str) -> Any:
        self.asked = session_id
        await asyncio.sleep(0)
        return await super().load(self.asked)


class WritesInSteps(Plain):
    async def save(self, session_id: str, data: Any, *, max_age: int | None) -> None:
        self.rows[session_id] = ({}, self.ends(max_age))
        for key, value in data.items():
            await asyncio.sleep(0)
            self.rows[session_id][0][key] = copy.deepcopy(value)


def to_float(value: Any) -> Any:
    return float(value) if type(value) is int else value


BROKEN_SESSION_STORES: list[tuple[str, Any, str]] = [
    ("protocol", NoFlag, "requires_secret is True or False"),
    ("protocol", NoDelete, r"the store has load\(\), save\(\), delete\(\)"),
    ("new_id", IntegerId, "a string that is not empty"),
    ("new_id", RepeatedId, "a different id every time"),
    ("new_id", CountedId, "cannot be guessed"),
    ("new_id", ShortId, "cannot be guessed"),
    ("round_trip", MissingIsEmpty, "never saved returns None"),
    ("round_trip", SavesNothing, r"load\(\) returns what save\(\) stored"),
    ("round_trip", ReadsOnce, "does not remove the session"),
    ("round_trip", Merges, "does not merge"),
    ("round_trip", EmptyIsMissing, "an empty session is stored"),
    ("types", converting(lambda v: "" if v is None else v), "None come back unchanged"),
    ("types", converting(lambda v: int(v) if type(v) is bool else v), "booleans come back unchanged"),
    ("types", converting(to_float), "integers come back unchanged"),
    ("types", converting(lambda v: float(f"{v:g}") if type(v) is float else v), "floats come back unchanged"),
    ("types", converting(lambda v: v.strip() if type(v) is str else v), "strings come back unchanged"),
    ("types", DottedKeys, "any string can be a key"),
    ("copies", KeepsTheDict, r"changing the dict after save\(\)"),
    ("copies", LoadsFromACache, r"every load\(\) returns its own dict"),
    ("copies", LoadsTheDict, r"every load\(\) returns its own dict"),
    ("copies", LendsItsRow, "changing a loaded dict"),
    ("deletion", NeverDeletes, "a deleted session returns None"),
    ("deletion", DeletesAll, "removes only the session it names"),
    ("deletion", DeleteRaises, r"delete\(\) of a deleted session does nothing"),
    ("deletion", DeleteNeedsARow, r"delete\(\) of an id that was never saved does nothing"),
    ("deletion", Tombstones, r"saved again after delete\(\)"),
    ("independent", OneRow, "every id has a session of its own"),
    ("independent", UpdatesAll, "leaves the others alone"),
    ("max_age", ZeroExpiresAtOnce, r"save\(max_age=0\) stores the session"),
    ("max_age", NoneExpiresAtOnce, r"save\(max_age=None\) stores the session"),
    ("expiry", NeverExpires, "gone after max_age seconds"),
    ("expiry", OnlyExtends, "shorter max_age shortens"),
    ("expiry", KeepsTheFirstLimit, "shorter max_age shortens"),
    ("expiry", OnlyShortens, "longer max_age starts the time again"),
    ("expiry", KeepsTheLimitWithout, "max_age=None removes the limit"),
    ("expiry", KeepsTheLimitForZero, "max_age=0 removes the limit"),
    ("expiry", ExpiredForGood, "saved again after it expired"),
    ("expiry", LoadExtends, "does not extend the time"),
    ("concurrency", SharedCursor, "do not mix"),
    ("concurrency", WritesInSteps, "one of them is stored whole"),
]


def _ids(rows: list[tuple[str, Any, str]]) -> list[str]:
    return [f"{check}-{store.__name__}" for check, store, _ in rows]


@pytest.mark.parametrize("check", SESSION_STORE_CONTRACT_CHECKS)
async def test_the_store_the_broken_ones_start_from_is_correct(check: str) -> None:
    clock = Clock()
    store = Plain(clock)
    await run_session_store_contract(lambda: store, advance=clock.advance, checks=[check], concurrency=20)


@pytest.mark.parametrize(("check", "broken", "rule"), BROKEN_SESSION_STORES, ids=_ids(BROKEN_SESSION_STORES))
async def test_a_broken_session_store_is_told_the_rule(check: str, broken: Any, rule: str) -> None:
    clock = Clock()
    store = broken(clock)
    with pytest.raises(AssertionError, match=f"^SessionStore contract violated: .*{rule}"):
        await run_session_store_contract(lambda: store, advance=clock.advance, checks=[check], concurrency=20)


def test_every_session_check_has_a_broken_store() -> None:
    assert {check for check, _, _ in BROKEN_SESSION_STORES} == set(SESSION_STORE_CONTRACT_CHECKS)


# -- broken revocation stores ----------------------------------------------


class Revocations:
    """A correct store. Each broken store changes one thing."""

    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self.rows: dict[tuple[str, str], tuple[Any, float | None]] = {}

    def key(self, kind: str, name: str) -> tuple[str, str]:
        return kind, name

    def put(self, kind: str, name: str, value: Any, ttl: int | None) -> None:
        self.rows[self.key(kind, name)] = (value, self.clock() + ttl if ttl else None)

    def find(self, kind: str, name: str) -> Any:
        value, ends = self.rows.get(self.key(kind, name), (None, None))
        return None if ends is not None and self.clock() >= ends else value

    async def revoke_token(self, token_id: str, *, ttl: int | None = None) -> None:
        self.put("token", token_id, True, ttl)

    async def is_token_revoked(self, token_id: str) -> bool:
        return self.find("token", token_id) is not None

    async def revoke_user(self, user_id: str, *, cutoff: float | None = None, ttl: int | None = None) -> None:
        self.put("user", user_id, time.time() if cutoff is None else cutoff, ttl)

    async def user_cutoff(self, user_id: str) -> Any:
        return self.find("user", user_id)


class NoUsers(Revocations):
    user_cutoff = None  # type: ignore[assignment]


class AllRevoked(Revocations):
    async def is_token_revoked(self, token_id: str) -> bool:
        return True


class NoneRevoked(Revocations):
    async def is_token_revoked(self, token_id: str) -> bool:
        return False


class OneFlag(Revocations):
    def key(self, kind: str, name: str) -> tuple[str, str]:
        return kind, ""


class Toggles(Revocations):
    async def revoke_token(self, token_id: str, *, ttl: int | None = None) -> None:
        if self.rows.pop(("token", token_id), None) is None:
            await super().revoke_token(token_id, ttl=ttl)


class ZeroTtlIsNow(Revocations):
    def put(self, kind: str, name: str, value: Any, ttl: int | None) -> None:
        self.rows[kind, name] = (value, None if ttl is None else self.clock() + ttl)


class CutoffFromTheStart(Revocations):
    async def user_cutoff(self, user_id: str) -> Any:
        return self.find("user", user_id) or 0.0


class WholeSeconds(Revocations):
    async def user_cutoff(self, user_id: str) -> Any:
        found = self.find("user", user_id)
        return None if found is None else int(found)


class FirstCutoff(Revocations):
    def put(self, kind: str, name: str, value: Any, ttl: int | None) -> None:
        super().put(kind, name, self.find(kind, name) or value, ttl)


class NoDefaultCutoff(Revocations):
    async def revoke_user(self, user_id: str, *, cutoff: float | None = None, ttl: int | None = None) -> None:
        self.put("user", user_id, cutoff or 0.0, ttl)


class OneNamespace(Revocations):
    def key(self, kind: str, name: str) -> tuple[str, str]:
        return "", name


class UsersAreTokens(Revocations):
    async def is_token_revoked(self, token_id: str) -> bool:
        return any(name == token_id for _, name in self.rows)


class NeverForgets(Revocations):
    def put(self, kind: str, name: str, value: Any, ttl: int | None) -> None:
        super().put(kind, name, value, None)


class KeepsTheFirstTtl(Revocations):
    def put(self, kind: str, name: str, value: Any, ttl: int | None) -> None:
        old = self.rows.get((kind, name))
        super().put(kind, name, value, ttl)
        if old is not None:
            self.rows[kind, name] = (value, old[1])


class KeepsTheTtlWithout(KeepsTheFirstTtl):
    def put(self, kind: str, name: str, value: Any, ttl: int | None) -> None:
        super().put(kind, name, value, ttl) if not ttl else Revocations.put(self, kind, name, value, ttl)


class OneAtATime(Revocations):
    async def revoke_token(self, token_id: str, *, ttl: int | None = None) -> None:
        rows = dict(self.rows)
        await asyncio.sleep(0)
        self.rows = rows
        await super().revoke_token(token_id, ttl=ttl)


BROKEN_REVOCATION_STORES: list[tuple[str, Any, str]] = [
    ("protocol", NoUsers, r"the store has revoke_token\(\)"),
    ("tokens", AllRevoked, "not revoked at first"),
    ("tokens", NoneRevoked, "revokes the token"),
    ("tokens", OneFlag, "leaves other tokens alone"),
    ("tokens", Toggles, "revoked twice"),
    ("tokens", ZeroTtlIsNow, "without a limit"),
    ("users", CutoffFromTheStart, r"user_cutoff\(\) is None at first"),
    ("users", WholeSeconds, "with its fraction of a second"),
    ("users", OneFlag, "leaves other users alone"),
    ("users", FirstCutoff, "a later cutoff replaces"),
    ("users", NoDefaultCutoff, "takes the current time"),
    ("users", ZeroTtlIsNow, "without a limit"),
    ("kinds_apart", OneNamespace, "does not revoke a user of the same name"),
    ("kinds_apart", UsersAreTokens, "does not revoke a token of the same name"),
    ("expiry", NeverForgets, "a revoked token is forgotten"),
    ("expiry", KeepsTheFirstTtl, "longer ttl starts the time again"),
    ("expiry", KeepsTheTtlWithout, "removes the limit"),
    ("concurrency", OneAtATime, "are all revoked"),
]


@pytest.mark.parametrize("check", REVOCATION_STORE_CONTRACT_CHECKS)
async def test_the_revocation_store_the_broken_ones_start_from_is_correct(check: str) -> None:
    clock = Clock()
    store = Revocations(clock)
    await run_revocation_store_contract(lambda: store, advance=clock.advance, checks=[check], concurrency=20)


@pytest.mark.parametrize(
    ("check", "broken", "rule"), BROKEN_REVOCATION_STORES, ids=_ids(BROKEN_REVOCATION_STORES)
)
async def test_a_broken_revocation_store_is_told_the_rule(check: str, broken: Any, rule: str) -> None:
    clock = Clock()
    store = broken(clock)
    with pytest.raises(AssertionError, match=f"^RevocationStore contract violated: .*{rule}"):
        await run_revocation_store_contract(
            lambda: store, advance=clock.advance, checks=[check], concurrency=20
        )


def test_every_revocation_check_has_a_broken_store() -> None:
    assert {check for check, _, _ in BROKEN_REVOCATION_STORES} == set(REVOCATION_STORE_CONTRACT_CHECKS)

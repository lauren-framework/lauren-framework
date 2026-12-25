"""The shared contract suites for session backends.

:func:`run_session_store_contract` checks a :class:`~lauren.sessions.SessionStore`,
:func:`run_revocation_store_contract` a :class:`~lauren.sessions.RevocationStore`.
lauren's own stores pass the same checks::

    import asyncio

    import pytest
    from lauren.testing.sessions_contract import SESSION_STORE_CONTRACT_CHECKS, run_session_store_contract


    @pytest.mark.parametrize("check", SESSION_STORE_CONTRACT_CHECKS)
    async def test_my_session_store(check: str) -> None:
        store = MySessionStore("redis://localhost:6379/0")
        await store.connect()
        try:
            await run_session_store_contract(lambda: store, advance=asyncio.sleep, checks=[check])
        finally:
            await store.close()

``advance(seconds)`` moves the store's clock forward: pass ``asyncio.sleep`` for
a store with a real clock, or the method of a fake clock (it may be async). The
suites never ask for more than 3 seconds in all. Without ``advance`` the
``expiry`` check is skipped.

``make_store`` may return the same store every time, and the store need not be
empty: ids are random. Sessions are deleted afterwards; revocations are given a
TTL of one second. A store that needs a connection must be connected already.

**What a session may hold.** A store has to return dicts with string keys, lists,
strings, booleans, ``None``, finite floats and integers of up to 64 bits exactly as
they were saved. Tuples, sets, other objects, larger integers and NUL characters are
not part of the contract: some stores keep them, others change or refuse them.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import math
import secrets
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from typing import Any

from ..sessions import RevocationStore, SessionStore

Advance = Callable[[float], Any]
_SessionCheck = Callable[[SessionStore, "Advance | None", int], Awaitable[None]]
_RevocationCheck = Callable[[RevocationStore, "Advance | None", int], Awaitable[None]]

#: What ``new_id()`` must offer at least. A UUID4 has 122 random bits.
_MIN_ID_BITS = 120
_LONG = 600


async def _advance(advance: Advance, seconds: float) -> None:
    result = advance(seconds)
    if inspect.isawaitable(result):
        await result


# ---------------------------------------------------------------------------
# SessionStore
# ---------------------------------------------------------------------------


def _expect(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(f"SessionStore contract violated: {message}")


@contextlib.asynccontextmanager
async def _new_ids(store: SessionStore, count: int) -> AsyncIterator[list[str]]:
    """New ids, whose sessions are deleted afterwards."""
    ids = [store.new_id() for _ in range(count)]
    try:
        yield ids
    finally:
        with contextlib.suppress(Exception):  # the check has already said what is wrong
            for session_id in ids:
                await store.delete(session_id)


def _same(left: Any, right: Any) -> bool:
    """Like ``==``, but ``1``, ``1.0`` and ``True`` differ."""
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(_same(left[key], right[key]) for key in left)
    if isinstance(left, list):
        return len(left) == len(right) and all(map(_same, left, right))
    return bool(left == right)


async def _protocol(store: SessionStore, advance: Advance | None, n: int) -> None:
    for name in ("requires_secret", "client_side"):
        _expect(isinstance(getattr(store, name, None), bool), f"{name} is True or False")
    _expect(isinstance(store, SessionStore), "the store has load(), save(), delete() and new_id()")


async def _new_id(store: SessionStore, advance: Advance | None, n: int) -> None:
    ids = [store.new_id() for _ in range(2000)]
    _expect(all(isinstance(i, str) and i for i in ids), "new_id() returns a string that is not empty")
    _expect(len(set(ids)) == len(ids), "new_id() returns a different id every time")
    # An upper bound: positions that vary little cannot hold much randomness.
    bits = sum(math.log2(len(set(characters))) for characters in zip(*ids))
    _expect(
        bits >= _MIN_ID_BITS,
        f"new_id() cannot be guessed: at least {_MIN_ID_BITS} random bits, such as "
        f"secrets.token_urlsafe(32) (found at most {bits:.0f})",
    )


async def _round_trip(store: SessionStore, advance: Advance | None, n: int) -> None:
    async with _new_ids(store, 2) as (one, two):
        _expect(await store.load(one) is None, "load() of an id that was never saved returns None")
        await store.save(one, {"a": 1, "b": 2}, max_age=_LONG)
        _expect(await store.load(one) == {"a": 1, "b": 2}, "load() returns what save() stored")
        _expect(await store.load(one) == {"a": 1, "b": 2}, "load() does not remove the session")
        await store.save(one, {"b": 3}, max_age=_LONG)
        _expect(await store.load(one) == {"b": 3}, "save() replaces the whole session, it does not merge")
        await store.save(two, {}, max_age=_LONG)
        _expect(await store.load(two) == {}, "an empty session is stored: load() returns {}, not None")


async def _types(store: SessionStore, advance: Advance | None, n: int) -> None:
    values: dict[str, Any] = {
        "None": None,
        "booleans": [True, False],
        "integers": [0, 1, -1, 2**53 + 1, 2**63 - 1, -(2**63)],
        "floats": [0.5, 1.0, -2.0, 1e-9, 1.7976931348623157e308, 0.1 + 0.2],
        "strings": ["", " a ", "Zoë 日本 🎉", "e\u0301", "a'b\"c\\d\n\t%s", "1", "null", "x" * 10_000],
        "empty containers": [[], {}, [[]], {"a": {}}],
        "nested values": {"list": [1, [2, {"deep": [None, {"er": "x"}]}]]},
    }
    async with _new_ids(store, 1) as (session_id,):
        for what, value in values.items():
            await store.save(session_id, {"value": value}, max_age=_LONG)
            loaded = await store.load(session_id)
            _expect(
                _same(loaded, {"value": value}),
                f"{what} come back unchanged, with the same types (got {loaded!r:.200})",
            )
        keys = {
            name: name for name in ("id", "_id", "data", "max_age", "expires", "a.b", "$set", "é", "A", "a")
        }
        await store.save(session_id, keys, max_age=_LONG)
        _expect(
            _same(await store.load(session_id), keys), "any string can be a key, also 'id', 'a.b' and '$set'"
        )


async def _copies(store: SessionStore, advance: Advance | None, n: int) -> None:
    def data() -> dict[str, Any]:
        return {"n": 1, "cart": [{"n": 1}]}

    def change(session: dict[str, Any]) -> None:
        session["n"] = 2
        session["cart"][0]["n"] = 2
        session["cart"].append("new")

    async with _new_ids(store, 1) as (session_id,):
        saved = data()
        await store.save(session_id, saved, max_age=_LONG)
        change(saved)
        _expect(
            await store.load(session_id) == data(),
            "changing the dict after save(), nested values too, does not change the stored session",
        )
        first, second = await store.load(session_id), await store.load(session_id)
        assert first is not None
        change(first)
        _expect(second == data(), "every load() returns its own dict, nested values too")
        _expect(
            await store.load(session_id) == data(),
            "changing a loaded dict, nested values too, does not change the stored session",
        )


async def _deletion(store: SessionStore, advance: Advance | None, n: int) -> None:
    async with _new_ids(store, 3) as (one, two, never):
        await store.save(one, {"n": 1}, max_age=_LONG)
        await store.save(two, {"n": 2}, max_age=_LONG)
        await store.delete(one)
        _expect(await store.load(one) is None, "load() of a deleted session returns None")
        _expect(await store.load(two) == {"n": 2}, "delete() removes only the session it names")
        for session_id, what in ((one, "a deleted session"), (never, "an id that was never saved")):
            try:
                await store.delete(session_id)
            except Exception as exc:
                raise AssertionError(
                    f"SessionStore contract violated: delete() of {what} does nothing (raised {exc!r})"
                ) from exc
        await store.save(one, {"n": 3}, max_age=_LONG)
        _expect(await store.load(one) == {"n": 3}, "an id can be saved again after delete()")


async def _independent(store: SessionStore, advance: Advance | None, n: int) -> None:
    async with _new_ids(store, 3) as ids:
        for number, session_id in enumerate(ids):
            await store.save(session_id, {"n": number}, max_age=_LONG)
        _expect(
            [await store.load(i) for i in ids] == [{"n": 0}, {"n": 1}, {"n": 2}],
            "every id has a session of its own",
        )
        await store.save(ids[0], {"n": "new"}, max_age=_LONG)
        _expect(
            [await store.load(i) for i in ids[1:]] == [{"n": 1}, {"n": 2}],
            "saving one session leaves the others alone",
        )


async def _max_age(store: SessionStore, advance: Advance | None, n: int) -> None:
    async with _new_ids(store, 2) as ids:
        for session_id, first in zip(ids, (None, 0)):
            for max_age in (first, _LONG, None, 0, _LONG):
                await store.save(session_id, {"max_age": max_age}, max_age=max_age)
                _expect(
                    await store.load(session_id) == {"max_age": max_age},
                    f"save(max_age={max_age}) stores the session (0 and None: without a limit)",
                )


async def _expiry(store: SessionStore, advance: Advance | None, n: int) -> None:
    assert advance is not None
    async with _new_ids(store, 6) as (short, longer, shorter, none, zero, read):
        await store.save(longer, {}, max_age=1)
        await store.save(longer, {}, max_age=_LONG)
        await store.save(none, {}, max_age=1)
        await store.save(none, {}, max_age=None)
        await store.save(zero, {}, max_age=1)
        await store.save(zero, {}, max_age=0)
        await store.save(shorter, {}, max_age=_LONG)
        await store.save(shorter, {}, max_age=1)
        await store.save(short, {}, max_age=1)
        await store.save(read, {}, max_age=2)
        await _advance(advance, 1.5)
        await store.load(read)
        _expect(await store.load(short) is None, "a session is gone after max_age seconds")
        _expect(await store.load(shorter) is None, "saving again with a shorter max_age shortens the time")
        _expect(await store.load(longer) == {}, "saving again with a longer max_age starts the time again")
        _expect(await store.load(none) == {}, "saving again with max_age=None removes the limit")
        _expect(await store.load(zero) == {}, "saving again with max_age=0 removes the limit")
        await store.save(short, {"n": 1}, max_age=_LONG)
        _expect(await store.load(short) == {"n": 1}, "an id can be saved again after it expired")
        await _advance(advance, 1.0)
        _expect(await store.load(read) is None, "load() does not extend the time: only save() does")


async def _concurrency(store: SessionStore, advance: Advance | None, n: int) -> None:
    async with _new_ids(store, n + 1) as (shared, *ids):

        async def visit(number: int, session_id: str) -> dict[str, Any] | None:
            await store.save(session_id, {"n": number}, max_age=_LONG)
            return await store.load(session_id)

        during = await asyncio.gather(*(visit(number, i) for number, i in enumerate(ids)))
        after = await asyncio.gather(*(store.load(i) for i in ids))
        _expect(
            during == after == [{"n": number} for number in range(n)],
            f"{n} sessions saved and loaded at the same time do not mix",
        )
        versions = [{"writer": number, f"key-{number}": [number] * 20} for number in range(n)]
        await asyncio.gather(*(store.save(shared, version, max_age=_LONG) for version in versions))
        _expect(
            await store.load(shared) in versions,
            f"after {n} save() calls for one session at the same time, one of them is stored whole",
        )


_SESSION_CHECKS: dict[str, _SessionCheck] = {
    "protocol": _protocol,
    "new_id": _new_id,
    "round_trip": _round_trip,
    "types": _types,
    "copies": _copies,
    "deletion": _deletion,
    "independent": _independent,
    "max_age": _max_age,
    "expiry": _expiry,
    "concurrency": _concurrency,
}
#: What applies when the data is in the cookie: lauren does not call the other methods.
_CLIENT_SIDE_CHECKS = ("protocol", "new_id")


# ---------------------------------------------------------------------------
# RevocationStore
# ---------------------------------------------------------------------------


def _expect_revocation(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(f"RevocationStore contract violated: {message}")


@contextlib.asynccontextmanager
async def _names(store: RevocationStore, count: int) -> AsyncIterator[list[str]]:
    """New names for tokens and users, whose entries expire soon afterwards."""
    names = [secrets.token_urlsafe(16) for _ in range(count)]
    try:
        yield names
    finally:
        with contextlib.suppress(Exception):  # the check has already said what is wrong
            for name in names:
                await store.revoke_token(name, ttl=1)
                await store.revoke_user(name, ttl=1)


def _is_cutoff(found: float | None, expected: float, tolerance: float = 0.001) -> bool:
    return found is not None and abs(found - expected) <= tolerance


async def _revocation_protocol(store: RevocationStore, advance: Advance | None, n: int) -> None:
    _expect_revocation(
        isinstance(store, RevocationStore),
        "the store has revoke_token(), is_token_revoked(), revoke_user() and user_cutoff()",
    )


async def _tokens(store: RevocationStore, advance: Advance | None, n: int) -> None:
    async with _names(store, 4) as (one, other, none, zero):
        _expect_revocation(await store.is_token_revoked(one) is False, "a token is not revoked at first")
        await store.revoke_token(one, ttl=_LONG)
        _expect_revocation(await store.is_token_revoked(one) is True, "revoke_token() revokes the token")
        _expect_revocation(
            await store.is_token_revoked(other) is False, "revoke_token() leaves other tokens alone"
        )
        await store.revoke_token(one, ttl=_LONG)
        _expect_revocation(await store.is_token_revoked(one) is True, "a token can be revoked twice")
        await store.revoke_token(none, ttl=None)
        await store.revoke_token(zero, ttl=0)
        _expect_revocation(
            await store.is_token_revoked(none) and await store.is_token_revoked(zero),
            "revoke_token() with ttl=None or ttl=0 revokes without a limit",
        )


async def _users(store: RevocationStore, advance: Advance | None, n: int) -> None:
    now = time.time()
    async with _names(store, 4) as (one, other, none, zero):
        _expect_revocation(await store.user_cutoff(one) is None, "user_cutoff() is None at first")
        await store.revoke_user(one, cutoff=now - 100.25, ttl=_LONG)
        _expect_revocation(
            _is_cutoff(await store.user_cutoff(one), now - 100.25),
            "user_cutoff() returns the cutoff, with its fraction of a second",
        )
        _expect_revocation(await store.user_cutoff(other) is None, "revoke_user() leaves other users alone")
        await store.revoke_user(one, cutoff=now - 50, ttl=_LONG)
        _expect_revocation(
            _is_cutoff(await store.user_cutoff(one), now - 50), "a later cutoff replaces the earlier one"
        )
        await store.revoke_user(one, ttl=_LONG)
        _expect_revocation(
            _is_cutoff(await store.user_cutoff(one), time.time(), 10),
            "revoke_user() without cutoff takes the current time",
        )
        await store.revoke_user(none, cutoff=now, ttl=None)
        await store.revoke_user(zero, cutoff=now, ttl=0)
        _expect_revocation(
            _is_cutoff(await store.user_cutoff(none), now) and _is_cutoff(await store.user_cutoff(zero), now),
            "revoke_user() with ttl=None or ttl=0 revokes without a limit",
        )


async def _kinds_apart(store: RevocationStore, advance: Advance | None, n: int) -> None:
    async with _names(store, 2) as (token, user):
        await store.revoke_token(token, ttl=_LONG)
        _expect_revocation(
            await store.user_cutoff(token) is None, "revoking a token does not revoke a user of the same name"
        )
        await store.revoke_user(user, ttl=_LONG)
        _expect_revocation(
            not await store.is_token_revoked(user),
            "revoking a user does not revoke a token of the same name",
        )


async def _revocation_expiry(store: RevocationStore, advance: Advance | None, n: int) -> None:
    assert advance is not None
    async with _names(store, 4) as names:
        short, longer, none, zero = names
        for ttl_by_name in (dict.fromkeys(names, 1), {longer: _LONG, none: None, zero: 0}):
            for name, ttl in ttl_by_name.items():
                await store.revoke_token(name, ttl=ttl)
                await store.revoke_user(name, ttl=ttl)
        await _advance(advance, 1.5)
        for what, revoked in (
            ("token", [await store.is_token_revoked(name) for name in names]),
            ("user", [await store.user_cutoff(name) is not None for name in names]),
        ):
            _expect_revocation(not revoked[0], f"a revoked {what} is forgotten after ttl seconds")
            _expect_revocation(revoked[1], f"revoking a {what} again with a longer ttl starts the time again")
            _expect_revocation(
                revoked[2] and revoked[3],
                f"revoking a {what} again with ttl=None or ttl=0 removes the limit",
            )


async def _revocation_concurrency(store: RevocationStore, advance: Advance | None, n: int) -> None:
    async with _names(store, n) as names:
        now = time.time()

        await asyncio.gather(
            *(store.revoke_token(name, ttl=_LONG) for name in names),
            *(store.revoke_user(name, cutoff=now - number, ttl=_LONG) for number, name in enumerate(names)),
        )
        tokens = await asyncio.gather(*(store.is_token_revoked(name) for name in names))
        cutoffs = await asyncio.gather(*(store.user_cutoff(name) for name in names))
        _expect_revocation(
            all(tokens) and all(_is_cutoff(found, now - number) for number, found in enumerate(cutoffs)),
            f"{n} tokens and users revoked at the same time are all revoked",
        )


_REVOCATION_CHECKS: dict[str, _RevocationCheck] = {
    "protocol": _revocation_protocol,
    "tokens": _tokens,
    "users": _users,
    "kinds_apart": _kinds_apart,
    "expiry": _revocation_expiry,
    "concurrency": _revocation_concurrency,
}


# ---------------------------------------------------------------------------
# Runners
# ---------------------------------------------------------------------------

#: Names of the checks a ``SessionStore`` must pass, for ``pytest.mark.parametrize``.
SESSION_STORE_CONTRACT_CHECKS: tuple[str, ...] = tuple(_SESSION_CHECKS)
#: Names of the checks a ``RevocationStore`` must pass.
REVOCATION_STORE_CONTRACT_CHECKS: tuple[str, ...] = tuple(_REVOCATION_CHECKS)


def _select(checks: Iterable[str] | None, known: tuple[str, ...], advance: Advance | None) -> list[str]:
    names = list(known if checks is None else checks)
    unknown = [name for name in names if name not in known]
    if unknown:
        raise ValueError(f"unknown contract checks: {unknown}; known: {list(known)}")
    return [name for name in names if name != "expiry" or advance is not None]


async def run_session_store_contract(
    make_store: Callable[[], SessionStore],
    *,
    advance: Advance | None = None,
    checks: Iterable[str] | None = None,
    concurrency: int = 1000,
) -> list[str]:
    """Run the contract checks against stores from ``make_store``; return the names run.

    Raises :class:`AssertionError` with the first rule that is broken. ``checks``
    selects a subset of :data:`SESSION_STORE_CONTRACT_CHECKS`; ``concurrency`` is how
    many sessions the ``concurrency`` check uses at the same time. ``expiry`` is
    skipped without ``advance``, and a store with ``client_side = True`` only gets the
    checks ``protocol`` and ``new_id``.
    """
    ran = []
    for name in _select(checks, SESSION_STORE_CONTRACT_CHECKS, advance):
        store = make_store()
        if getattr(store, "client_side", False) and name not in _CLIENT_SIDE_CHECKS:
            continue
        await _SESSION_CHECKS[name](store, advance, concurrency)
        ran.append(name)
    return ran


async def run_revocation_store_contract(
    make_store: Callable[[], RevocationStore],
    *,
    advance: Advance | None = None,
    checks: Iterable[str] | None = None,
    concurrency: int = 1000,
) -> list[str]:
    """Run the contract checks against stores from ``make_store``; return the names run.

    Raises :class:`AssertionError` with the first rule that is broken. ``checks``
    selects a subset of :data:`REVOCATION_STORE_CONTRACT_CHECKS`; ``concurrency`` is how
    many tokens and users the ``concurrency`` check revokes at the same time. ``expiry``
    is skipped without ``advance``.
    """
    names = _select(checks, REVOCATION_STORE_CONTRACT_CHECKS, advance)
    for name in names:
        await _REVOCATION_CHECKS[name](make_store(), advance, concurrency)
    return names


__all__ = [
    "REVOCATION_STORE_CONTRACT_CHECKS",
    "SESSION_STORE_CONTRACT_CHECKS",
    "run_revocation_store_contract",
    "run_session_store_contract",
]

"""The shared :class:`~lauren.stores.Store` contract suite.

Every backend — core's ``MemoryStore`` and namespaced views, and any
extension store (Redis, a database, …) — proves compliance by running the
same checks::

    import pytest
    from lauren.stores import MemoryStore
    from lauren.testing.store_contract import STORE_CONTRACT_CHECKS, run_store_contract


    class ManualClock:
        def __init__(self) -> None:
            self.now = 0.0

        def __call__(self) -> float:
            return self.now

        def advance(self, seconds: float) -> None:
            self.now += seconds


    @pytest.mark.parametrize("check", STORE_CONTRACT_CHECKS)
    async def test_memory_store_contract(check: str) -> None:
        clock = ManualClock()
        await run_store_contract(
            lambda: MemoryStore(max_entries=10_000, clock=clock),
            advance=clock.advance,
            checks=[check],
        )

``advance(seconds)`` moves the store's clock forward (it may be async — a
networked backend can pass ``asyncio.sleep`` together with short TTLs).
Without it the expiry checks are skipped. ``make_store`` must return a
fresh, empty store (or a view of one) on every call.
"""

from __future__ import annotations

import asyncio
import inspect
import sys
from collections.abc import Awaitable, Callable, Iterable
from typing import Any

from .._stores._protocol import expire_if_equal
from ..stores import Lock, Store

MakeStore = Callable[[], Store]
Advance = Callable[[float], Any]
_Check = Callable[[MakeStore, "Advance | None", int], Awaitable[None]]


# A coarse clock (Windows) makes ``(now + ttl) - now`` exceed ``ttl`` by float noise.
_CLOCK_EPSILON = 1e-6


def _expect(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(f"Store contract violated: {message}")


async def _raises(exc_type: type[BaseException], call: Callable[[], Awaitable[Any]], what: str) -> None:
    try:
        await call()
    except exc_type:
        return
    except Exception as exc:
        raise AssertionError(
            f"Store contract violated: {what} must raise {exc_type.__name__}, not {type(exc).__name__}: {exc}"
        ) from exc
    raise AssertionError(f"Store contract violated: {what} must raise {exc_type.__name__}")


async def _accepts(call: Awaitable[Any], what: str) -> Any:
    try:
        return await call
    except Exception as exc:
        raise AssertionError(
            f"Store contract violated: {what}, but it raised {type(exc).__name__}: {exc}"
        ) from exc


async def _advance(advance: Advance, seconds: float) -> None:
    result = advance(seconds)
    if inspect.isawaitable(result):
        await result


async def _round_trip(make: MakeStore, advance: Advance | None, n: int) -> None:
    store = make()
    _expect(await store.get("missing") is None, "get() of an absent key returns None")
    await store.set("k", b"v1")
    _expect(await store.get("k") == b"v1", "get() returns what set() stored")
    await store.set("k", b"v2")
    _expect(await store.get("k") == b"v2", "set() replaces the previous value")
    await store.set("empty", b"")
    _expect(await store.get("empty") == b"", "an empty value is stored, not treated as absent")


async def _delete_and_exists(make: MakeStore, advance: Advance | None, n: int) -> None:
    store = make()
    await store.set("a", b"1")
    await store.set("b", b"2")
    _expect(await store.exists("a"), "exists() is True for a stored key")
    _expect(not await store.exists("zzz"), "exists() is False for an absent key")
    _expect(await store.delete("a", "b", "zzz") == 2, "delete() returns how many keys existed")
    _expect(await store.get("a") is None and not await store.exists("b"), "delete() removes the keys")
    _expect(await store.delete("a") == 0, "delete() of an absent key returns 0")


async def _ttl_validation(make: MakeStore, advance: Advance | None, n: int) -> None:
    store = make()
    for bad in (0, -1):
        await _raises(ValueError, lambda: store.set("k", b"v", ttl=bad), f"set(ttl={bad})")
        await _raises(
            ValueError, lambda: store.set_if_absent("k", b"v", ttl=bad), f"set_if_absent(ttl={bad})"
        )
        await _raises(ValueError, lambda: store.incr("n", ttl=bad), f"incr(ttl={bad})")
    await store.set("k", b"v")
    await _raises(ValueError, lambda: store.expire("k", 0), "expire(ttl=0)")


async def _ttl_semantics(make: MakeStore, advance: Advance | None, n: int) -> None:
    store = make()
    _expect(await store.ttl("missing") is None, "ttl() of an absent key is None")
    await store.set("forever", b"v")
    _expect(await store.ttl("forever") is None, "ttl() of a key without expiry is None")
    await store.set("short", b"v", ttl=30)
    remaining = await store.ttl("short")
    _expect(
        remaining is not None and 0 < remaining <= 30 + _CLOCK_EPSILON,
        f"ttl() returns the remaining seconds (got {remaining!r})",
    )
    await store.set("short", b"v2")
    _expect(await store.ttl("short") is None, "set() without ttl clears a previous expiry")
    _expect(not await store.expire("missing", 10), "expire() of an absent key returns False")
    _expect(await store.expire("forever", 10), "expire() of a present key returns True")
    remaining = await store.ttl("forever")
    _expect(remaining is not None and 0 < remaining <= 10 + _CLOCK_EPSILON, "expire() sets the TTL")


async def _incr(make: MakeStore, advance: Advance | None, n: int) -> None:
    store = make()
    _expect(await store.incr("n") == 1, "incr() creates the key at 0 before adding")
    _expect(await store.incr("n", 5) == 6, "incr() adds the amount")
    _expect(await store.incr("n", -2) == 4, "incr() accepts negative amounts")
    _expect(await store.get("n") == b"4", "incr() stores the decimal ASCII value")
    await store.incr("fresh", ttl=30)
    remaining = await store.ttl("fresh")
    _expect(
        remaining is not None and 0 < remaining <= 30 + _CLOCK_EPSILON,
        "incr(ttl=...) applies the TTL when it creates the key",
    )
    await store.incr("plain")
    await store.incr("plain", ttl=30)
    _expect(await store.ttl("plain") is None, "incr(ttl=...) does not change the TTL of an existing key")
    await store.set("text", b"not-a-number")
    await _raises(ValueError, lambda: store.incr("text"), "incr() of a non-integer value")


async def _incr_atomic(make: MakeStore, advance: Advance | None, n: int) -> None:
    store = make()
    results = await asyncio.gather(*(store.incr("hits") for _ in range(n)))
    _expect(
        sorted(results) == list(range(1, n + 1)), f"{n} concurrent incr() calls each see a distinct value"
    )
    _expect(await store.get("hits") == str(n).encode("ascii"), f"{n} concurrent incr() calls add up")


async def _counter_range(make: MakeStore, advance: Advance | None, n: int) -> None:
    rule = "(counters are signed 64-bit integers)"
    store = make()
    top, bottom = 2**63 - 1, -(2**63)
    for start, amount in ((2**53, 1), (top - 1, 1), (bottom + 1, -1)):
        await store.set("n", str(start).encode("ascii"))
        result = await _accepts(store.incr("n", amount), f"incr() must add {amount} to {start} {rule}")
        _expect(
            result == start + amount,
            f"incr() returns the exact sum {start + amount}, not {result}; a number that went through a "
            "float, as in Lua, is only exact up to 2**53",
        )
        _expect(
            await store.get("n") == str(start + amount).encode("ascii"),
            f"incr() stores the exact sum {start + amount}",
        )
    for start, amount in ((top, 1), (bottom, -1), (-5, top + 1), (top + 1, -1)):
        value = str(start).encode("ascii")
        await store.set("n", value)
        await _raises(ValueError, lambda: store.incr("n", amount), f"incr() of {start} by {amount} {rule}")
        _expect(await store.get("n") == value, "an incr() out of range leaves the value unchanged")


async def _counter_format(make: MakeStore, advance: Advance | None, n: int) -> None:
    store = make()
    for value, result in ((b"0", 1), (b"-5", -4)):
        await store.set("n", value)
        _expect(await store.incr("n") == result, f"incr() reads {value!r} as an integer")
    for value in (b"007", b"-0", b"+1", b" 1", b"1\n", b"1_0", b"1.0", b"-", b""):
        await store.set("n", value)
        await _raises(
            ValueError,
            lambda: store.incr("n"),
            f"incr() of {value!r} (a counter is written as incr() writes it: no leading zero, plus sign or space)",
        )
        _expect(await store.get("n") == value, "a refused incr() leaves the value unchanged")


async def _long_ttl(make: MakeStore, advance: Advance | None, n: int) -> None:
    century = 100 * 365 * 86_400.0
    store = make()
    for ttl in (century, 1e18, sys.float_info.max):
        rule = f"must accept ttl={ttl:g}; a store that cannot count so far uses its own maximum of 100 years or more"
        await _accepts(store.set("set", b"v", ttl=ttl), f"set() {rule}")
        await store.set("expire", b"v", ttl=30)
        await _accepts(store.expire("expire", ttl), f"expire() {rule}")
        await store.delete("absent", "incr")
        await _accepts(store.set_if_absent("absent", b"v", ttl=ttl), f"set_if_absent() {rule}")
        await _accepts(store.incr("incr", ttl=ttl), f"incr() {rule}")
        for key in ("set", "expire", "absent", "incr"):
            left = await store.ttl(key)
            _expect(
                left is not None and left > century - 3600,
                f"{key.replace('absent', 'set_if_absent')}() {rule}; ttl() says {left!r}",
            )
    for bad in (float("inf"), float("nan")):
        await _raises(
            ValueError, lambda: store.set("k", b"v", ttl=bad), f"set(ttl={bad}); None means no expiry"
        )


async def _value_types(make: MakeStore, advance: Advance | None, n: int) -> None:
    store = make()
    for name, value in (("bytearray", bytearray(b"\x00v")), ("memoryview", memoryview(b"\x00v"))):
        await _accepts(store.set("k", value), f"set() must accept a {name}")  # type: ignore[arg-type]
        _expect(await store.get("k") == b"\x00v", f"set() stores a {name} as bytes")
        _expect(isinstance(await store.get("k"), bytes), "get() returns bytes")
    await store.set("k", b"5")
    calls: dict[str, Callable[[Any], Awaitable[Any]]] = {
        "set": lambda value: store.set("k", value),
        "set_if_absent": lambda value: store.set_if_absent("new", value),
        "delete_if_equal": lambda value: store.delete_if_equal("k", value),
    }
    renew = getattr(store, "expire_if_equal", None)  # optional
    if renew is not None:
        calls["expire_if_equal"] = lambda value: renew("k", value, 30)
    for bad in ("5", 5, 5.0, None):
        for method, call in calls.items():
            await _raises(
                TypeError,
                lambda: call(bad),
                f"{method}() with a {type(bad).__name__} (values are bytes; a client that converts them "
                "hides that get() returns something else)",
            )
    _expect(
        await store.get("k") == b"5" and await store.get("new") is None, "a refused value changes nothing"
    )


async def _set_if_absent(make: MakeStore, advance: Advance | None, n: int) -> None:
    store = make()
    _expect(await store.set_if_absent("k", b"first"), "set_if_absent() stores into an absent key")
    _expect(not await store.set_if_absent("k", b"second"), "set_if_absent() refuses a present key")
    _expect(await store.get("k") == b"first", "a refused set_if_absent() leaves the value unchanged")
    results = await asyncio.gather(*(store.set_if_absent("race", str(i).encode()) for i in range(n)))
    _expect(results.count(True) == 1, f"exactly one of {n} concurrent set_if_absent() calls wins")


async def _delete_if_equal(make: MakeStore, advance: Advance | None, n: int) -> None:
    store = make()
    await store.set("lock", b"token-a")
    _expect(not await store.delete_if_equal("lock", b"token-b"), "delete_if_equal() refuses another value")
    _expect(await store.get("lock") == b"token-a", "a refused delete_if_equal() keeps the key")
    _expect(await store.delete_if_equal("lock", b"token-a"), "delete_if_equal() deletes a matching value")
    _expect(await store.get("lock") is None, "delete_if_equal() removes the key")
    _expect(
        not await store.delete_if_equal("lock", b"token-a"), "delete_if_equal() of an absent key is False"
    )


async def _expire_if_equal(make: MakeStore, advance: Advance | None, n: int) -> None:
    # ``expire_if_equal`` is optional; without it this checks ``get`` then ``expire``.
    for store in (make(), make().namespace("view")):
        await store.set("lock", b"token-a", ttl=30)
        _expect(
            not await expire_if_equal(store, "lock", b"token-b", 90),
            "expire_if_equal() refuses another value",
        )
        remaining = await store.ttl("lock")
        _expect(
            remaining is not None and remaining <= 30 + _CLOCK_EPSILON,
            "a refused expire_if_equal() keeps the TTL",
        )
        _expect(await expire_if_equal(store, "lock", b"token-a", 90), "expire_if_equal() accepts the value")
        remaining = await store.ttl("lock")
        _expect(
            remaining is not None and 30 < remaining <= 90 + _CLOCK_EPSILON, "expire_if_equal() sets the TTL"
        )
        _expect(await store.get("lock") == b"token-a", "expire_if_equal() keeps the value")
        _expect(
            not await expire_if_equal(store, "gone", b"token-a", 90),
            "expire_if_equal() of an absent key is False",
        )
        _expect(await store.get("gone") is None, "expire_if_equal() does not create a key")


async def _lock_renewal(make: MakeStore, advance: Advance | None, n: int) -> None:
    if advance is None:
        return
    store = make()
    holder, other = Lock(store, "job", ttl=2), Lock(store, "job", ttl=2)
    _expect(await holder.acquire(), "a free Lock can be acquired")
    await _advance(advance, 1)
    await holder._renew_lease()
    await _advance(advance, 1.5)
    _expect(not await other.acquire(), "a renewed Lock outlives its first TTL")
    await holder._stop_renewal()
    await _advance(advance, 2.5)
    _expect(await other.acquire(), "a Lock that is renewed no more is free after its TTL")
    _expect(not await holder.release(), "release() of an expired Lock leaves the new holder's lock alone")
    _expect(await other.release(), "release() frees the holder's own Lock")


async def _namespaces(make: MakeStore, advance: Advance | None, n: int) -> None:
    store = make()
    users = store.namespace("users")
    await users.set("1", b"alice")
    _expect(await store.get("users:1") == b"alice", 'namespace("users") prefixes keys with "users:"')
    _expect(await store.get("1") is None, "a namespaced write does not touch the bare key")
    nested = users.namespace("admins")
    await nested.set("1", b"root")
    _expect(await store.get("users:admins:1") == b"root", "namespaces nest")
    other = store.namespace("orders")
    _expect(await other.get("1") is None, "sibling namespaces are isolated")
    _expect(await users.incr("count") == 1 and await store.get("users:count") == b"1", "incr() is namespaced")
    _expect(await users.set_if_absent("x", b"1"), "set_if_absent() works through a namespace")
    _expect(await users.delete_if_equal("x", b"1"), "delete_if_equal() works through a namespace")
    _expect(await users.delete("1", "missing") == 1, "delete() through a namespace counts its own keys")
    _expect(await store.get("users:admins:1") == b"root", "deleting in a namespace leaves nested keys alone")


async def _expiry(make: MakeStore, advance: Advance | None, n: int) -> None:
    if advance is None:
        return
    store = make()
    await store.set("k", b"v", ttl=1)
    await store.set("keep", b"v", ttl=1)
    await store.expire("keep", 100)
    await store.incr("n", ttl=1)
    await store.set_if_absent("lock", b"a", ttl=1)
    await _advance(advance, 1.5)
    _expect(await store.get("k") is None, "a key is gone once its TTL elapsed")
    _expect(not await store.exists("k") and await store.ttl("k") is None, "an expired key is absent")
    _expect(await store.get("keep") == b"v", "expire() extended the TTL")
    _expect(await store.incr("n", ttl=1) == 1, "incr() of an expired key starts again at 0")
    _expect(await store.set_if_absent("lock", b"b"), "set_if_absent() succeeds once the holder's TTL elapsed")
    _expect(not await store.delete_if_equal("k", b"v"), "delete_if_equal() of an expired key is False")


_CHECKS: dict[str, _Check] = {
    "round_trip": _round_trip,
    "delete_and_exists": _delete_and_exists,
    "ttl_validation": _ttl_validation,
    "ttl_semantics": _ttl_semantics,
    "incr": _incr,
    "incr_atomic": _incr_atomic,
    "counter_range": _counter_range,
    "counter_format": _counter_format,
    "long_ttl": _long_ttl,
    "value_types": _value_types,
    "set_if_absent": _set_if_absent,
    "delete_if_equal": _delete_if_equal,
    "expire_if_equal": _expire_if_equal,
    "namespaces": _namespaces,
    "expiry": _expiry,
    "lock_renewal": _lock_renewal,
}

#: Names of every contract check, for ``pytest.mark.parametrize``.
STORE_CONTRACT_CHECKS: tuple[str, ...] = tuple(_CHECKS)


async def run_store_contract(
    make_store: MakeStore,
    *,
    advance: Advance | None = None,
    checks: Iterable[str] | None = None,
    concurrency: int = 1000,
) -> list[str]:
    """Run the contract checks against stores from ``make_store``; return the names run.

    Raises :class:`AssertionError` describing the first violation.
    ``concurrency`` is the number of concurrent tasks the atomicity checks
    start; ``checks`` selects a subset of :data:`STORE_CONTRACT_CHECKS`.
    """
    names = list(STORE_CONTRACT_CHECKS if checks is None else checks)
    unknown = [name for name in names if name not in _CHECKS]
    if unknown:
        raise ValueError(f"unknown store contract checks: {unknown}; known: {list(STORE_CONTRACT_CHECKS)}")
    for name in names:
        await _CHECKS[name](make_store, advance, concurrency)
    return names


__all__ = ["STORE_CONTRACT_CHECKS", "run_store_contract"]

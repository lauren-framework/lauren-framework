"""Sessions and revocation on any :class:`~lauren.stores.Store`.

``SessionConfig(store=..., revocation_store=...)`` adapts a value that
implements the ``Store`` protocol (but not ``SessionStore`` /
``RevocationStore``) automatically, so one backend instance — a
``MemoryStore`` or a Redis store — can serve sessions, revocation, the cache
and idempotency keys side by side under different namespaces.
"""

from __future__ import annotations

import secrets
import time
from typing import Any, ClassVar

from .._failure_log import FailureLog
from .._stores._lock import Lock
from .._stores._protocol import Store
from ._outage import decode_stored
from ._revocation import user_key
from ._serializer import JSONSessionSerializer, SessionSerializer
from ._store import InMemorySessionStore


def _namespaced(store: Store, namespace: str | None) -> Store:
    return store.namespace(namespace) if namespace else store


def _entry_ttl(ttl: int | float | None) -> tuple[bool, float | None]:
    """Map a session-protocol TTL onto a store TTL: ``(write?, ttl)``.

    ``None`` / ``0`` mean "no expiry" (the in-memory stores' semantics); a
    negative TTL describes an entry that is already expired, so nothing is
    written.
    """
    if not ttl:
        return True, None
    if ttl < 0:
        return False, None
    return True, float(ttl)


async def _end_once(store: Store, key: str, successor: str, ttl: float | None) -> str | None:
    """Write ``1<successor>`` unless there is something; ``None``, or the successor written before."""
    if await store.set_if_absent(key, b"1" + successor.encode("utf-8"), ttl=ttl):
        return None
    raw = await store.get(key)
    return "" if raw is None else raw[1:].decode("utf-8")


class StoreSessionStore:
    """:class:`~lauren.sessions.SessionStore` over any :class:`~lauren.stores.Store`.

    Session payloads are serialised with ``serializer`` (compact JSON by
    default) and saved with ``ttl=max_age``. Keys live under
    ``"<namespace>:"`` (``"session"`` by default; ``None`` disables the
    prefix).
    """

    requires_secret: ClassVar[bool] = True
    client_side: ClassVar[bool] = False

    def __init__(
        self,
        store: Store,
        *,
        namespace: str | None = "session",
        serializer: SessionSerializer | None = None,
    ) -> None:
        self._store = _namespaced(store, namespace)
        self._serializer: SessionSerializer = (
            serializer if serializer is not None else JSONSessionSerializer()
        )
        self._failures = FailureLog()
        # The object whose lifecycle (startup / aclose) this adapter depends on.
        self._lauren_backend = store

    @property
    def store(self) -> Store:
        """The (namespaced) store session payloads are written to."""
        return self._store

    def new_id(self) -> str:
        return secrets.token_urlsafe(32)

    async def load(self, session_id: str) -> dict[str, Any] | None:
        raw = await self._store.get(session_id)
        return None if raw is None else decode_stored(self._serializer, raw, self._failures)

    async def save(self, session_id: str, data: dict[str, Any], *, max_age: int | None) -> None:
        write, ttl = _entry_ttl(max_age)
        if write:
            await self._store.set(session_id, self._serializer.dumps(data), ttl=ttl)

    async def delete(self, session_id: str) -> None:
        await self._store.delete(session_id)

    async def _end(self, session_id: str, successor: str, ttl: float | None) -> str | None:
        """See ``InMemorySessionStore._end``."""
        return await _end_once(self._store, f"ended:{session_id}", successor, ttl)

    async def _forget_successor(self, session_id: str, ttl: float | None) -> None:
        """See ``InMemorySessionStore._forget_successor``."""
        await self._store.set(f"ended:{session_id}", b"1", ttl=ttl)

    async def _has_ended(self, session_id: str) -> bool:
        return await self._store.exists(f"ended:{session_id}")

    def __repr__(self) -> str:
        return f"StoreSessionStore({self._store!r})"


class StoreRevocationStore:
    """:class:`~lauren.sessions.RevocationStore` over any :class:`~lauren.stores.Store`.

    A revoked token is the key ``token:<id>``; a user cutoff is the key
    ``user:<id>`` holding the cutoff epoch. Both expire with their TTL, so
    the index stays bounded by the backend. Keys live under
    ``"<namespace>:"`` (``"revocation"`` by default).

    ``revoke_user()`` ends the session of the calling request as well, also
    after ``session.regenerate_id()``: a ``Store`` cannot tell reliably whether
    another request has revoked the user at the same time.
    """

    requires_secret: ClassVar[bool] = False

    def __init__(self, store: Store, *, namespace: str | None = "revocation") -> None:
        self._store = _namespaced(store, namespace)
        self._lauren_backend = store

    @property
    def store(self) -> Store:
        """The (namespaced) store the index is written to."""
        return self._store

    async def revoke_token(self, token_id: str, *, ttl: int | None = None) -> None:
        write, seconds = _entry_ttl(ttl)
        if write:
            await self._store.set(f"token:{token_id}", b"1", ttl=seconds)

    async def _end_token(self, token_id: str, successor: str, *, ttl: int | None) -> str | None:
        """Like ``revoke_token``; the result is that of ``InMemorySessionStore._end``."""
        write, seconds = _entry_ttl(ttl)
        return await _end_once(self._store, f"token:{token_id}", successor, seconds) if write else None

    async def _forget_successor(self, token_id: str, ttl: int | None) -> None:
        """See ``InMemorySessionStore._forget_successor``."""
        await self.revoke_token(token_id, ttl=ttl)

    async def is_token_revoked(self, token_id: str) -> bool:
        return await self._store.exists(f"token:{token_id}")

    async def revoke_user(self, user_id: str, *, cutoff: float | None = None, ttl: int | None = None) -> None:
        write, seconds = _entry_ttl(ttl)
        if not write:
            return
        key = f"user:{user_key(user_id)}"
        # A delayed write of an older cutoff must not replace a newer one: a session that began in
        # between would live on. The lock lasts far longer than the steps below. If it cannot be had,
        # the user is logged out without it.
        lock = Lock(self._store, key, ttl=30.0, wait=5.0)
        await lock.acquire()
        try:
            at = float(cutoff if cutoff is not None else time.time())
            before = await self._store.get(key)
            if before is not None:  # a cutoff never gets lower, nor does it end sooner
                at = max(at, float(before))
                if seconds is not None:
                    left = await self._store.ttl(key)
                    seconds = None if left is None else max(seconds, left)
            await self._store.set(key, repr(at).encode("ascii"), ttl=seconds)
        finally:
            if lock.locked:
                await lock.release()

    async def user_cutoff(self, user_id: str) -> float | None:
        raw = await self._store.get(f"user:{user_key(user_id)}")
        return None if raw is None else float(raw)

    def __repr__(self) -> str:
        return f"StoreRevocationStore({self._store!r})"


def _is_store(obj: Any) -> bool:
    return obj is not None and not isinstance(obj, type) and isinstance(obj, Store)


def adapt_session_store(store: Any, serializer: SessionSerializer | None) -> Any:
    """Wrap a bare :class:`Store` in :class:`StoreSessionStore`; pass anything else through."""
    if _is_store(store) and not (hasattr(store, "load") and hasattr(store, "save")):
        return StoreSessionStore(store, serializer=serializer)
    if isinstance(store, InMemorySessionStore) and store._serializer is not None and serializer is not None:
        store._serializer = serializer  # ``strict=True``: as the other stores would do it
    return store


def adapt_revocation_store(store: Any) -> Any:
    """Wrap a bare :class:`Store` in :class:`StoreRevocationStore`; pass anything else through."""
    if _is_store(store) and not hasattr(store, "revoke_token"):
        return StoreRevocationStore(store)
    return store


__all__ = [
    "StoreRevocationStore",
    "StoreSessionStore",
    "adapt_revocation_store",
    "adapt_session_store",
]

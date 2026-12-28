"""Session backends.

A :class:`SessionStore` is the pluggable persistence behind the session
engine. Two backends ship in core:

* :class:`InMemorySessionStore` — process-local; dev / single-worker.
* :class:`SignedCookieSessionStore` — stateless; the whole payload rides
  in the (signed) cookie, so there is no server-side row at all.

Production multi-worker deployments pass any :class:`~lauren.stores.Store`
(adapted by :class:`~lauren.stores.StoreSessionStore`) or implement the
same Protocol over Redis / a database. Stores must be safe under
concurrent access.
"""

from __future__ import annotations

import secrets
import threading
from typing import Any, Callable, ClassVar, Protocol, runtime_checkable

from .._failure_log import FailureLog
from .._stores._memory import DEFAULT_MAX_ENTRIES, TTLMap
from ._outage import decode_stored
from ._serializer import JSONSessionSerializer, SessionSerializer
from ._session import copy_data


@runtime_checkable
class SessionStore(Protocol):
    """Pluggable, async, concurrency-safe session backend.

    ``load`` returns the stored data for a session id (or ``None`` when
    absent/expired); ``save`` persists it with an optional TTL; ``delete``
    removes it; ``new_id`` mints an unguessable id. ``client_side`` marks
    stateless cookie stores so the engine keeps the payload in the cookie
    instead of calling ``load``/``save`` for data.

    :func:`lauren.testing.sessions_contract.run_session_store_contract` checks
    an implementation.
    """

    #: When ``True`` the factory rejects an empty signing secret.
    requires_secret: ClassVar[bool]
    #: When ``True`` the engine treats the store as stateless — the data
    #: lives in the cookie and ``load``/``save`` are not used for it.
    client_side: ClassVar[bool]

    async def load(self, session_id: str) -> dict[str, Any] | None: ...

    async def save(self, session_id: str, data: dict[str, Any], *, max_age: int | None) -> None: ...

    async def delete(self, session_id: str) -> None: ...

    def new_id(self) -> str: ...


#: How long a request may run after it loaded a session and still save it. A store remembers that a
#: session has ended for this long plus the lifetime of what such a request saves.
ENDED_TTL = 86_400


def _new_id() -> str:
    """Return an unguessable, URL-safe, cookie-safe session id."""
    return secrets.token_urlsafe(32)


class InMemorySessionStore:
    """Bounded, process-local session store.

    Fine for development and single-worker deployments. Sessions expire
    after ``max_age`` (checked on load and swept proactively, so a session
    that is written once and never revisited does not linger), and at most
    ``max_entries`` sessions are kept — the least recently used are dropped
    first. ``clock`` (seconds, ``time.monotonic`` by default) exists for
    tests. Values are kept as Python objects, so they need not be
    JSON-serialisable. Plain dicts, lists, tuples and sets are copied on save
    and load, nested ones too, so changing one in place does not change the
    stored session; other objects are shared.

    A shared store or a cookie holds serialized data instead: a ``date`` is an
    error there, a tuple comes back as a list. With ``strict=True`` this store
    does the same, with the ``serializer`` of the ``SessionConfig``, so that
    development and tests show it before production does.

    Multi-worker production swaps in a shared backend: pass any
    :class:`~lauren.stores.Store` (e.g. a Redis store) as
    ``SessionConfig(store=...)`` and it is adapted automatically.
    """

    requires_secret: ClassVar[bool] = True
    client_side: ClassVar[bool] = False

    def __init__(
        self,
        *,
        max_entries: int = DEFAULT_MAX_ENTRIES,
        sweep_interval: float = 60.0,
        clock: Callable[[], float] | None = None,
        strict: bool = False,
    ) -> None:
        #: Objects, or with ``strict`` what the serializer makes of them.
        self._entries: TTLMap[dict[str, Any] | bytes] = TTLMap(
            max_entries=max_entries, sweep_interval=sweep_interval, clock=clock
        )
        #: Ended session -> the session its data moved to, or ``""``.
        self._ended: TTLMap[str] = TTLMap(max_entries=max_entries, sweep_interval=sweep_interval, clock=clock)
        #: ``None``: not strict.
        self._serializer: SessionSerializer | None = JSONSessionSerializer() if strict else None
        self._failures = FailureLog()
        self._lock = threading.Lock()

    def new_id(self) -> str:
        return _new_id()

    async def _end(self, session_id: str, successor: str, ttl: float | None) -> str | None:
        """Note for ``ttl`` seconds that the session has ended; see ``_SessionEngine``.

        ``None``: noted now. Otherwise somebody else was first, and this is the successor they noted.
        """
        with self._lock:
            now = self._ended.clock()
            self._ended.maybe_sweep(now)
            entry = self._ended.get(session_id, now)
            if entry is not None:
                return entry[0]
            self._ended.put(session_id, successor, None if ttl is None else now + ttl, now)
            return None

    async def _forget_successor(self, session_id: str, ttl: float | None) -> None:
        """Keep the note that the session has ended, without its successor: that has ended too."""
        with self._lock:
            if self._ended.get(session_id, self._ended.clock()) is not None:
                self._ended.set_value(session_id, "")

    async def _has_ended(self, session_id: str) -> bool:
        with self._lock:
            return self._ended.get(session_id, self._ended.clock()) is not None

    async def load(self, session_id: str) -> dict[str, Any] | None:
        with self._lock:
            entry = self._entries.get(session_id, self._entries.clock())
            if entry is None:
                return None
            self._entries.touch(session_id)
            stored = entry[0]
        if isinstance(stored, dict):
            return copy_data(stored)
        assert self._serializer is not None
        return decode_stored(self._serializer, stored, self._failures)

    async def save(self, session_id: str, data: dict[str, Any], *, max_age: int | None) -> None:
        stored = copy_data(data) if self._serializer is None else self._serializer.dumps(data)
        with self._lock:
            now = self._entries.clock()
            self._entries.maybe_sweep(now)
            self._entries.put(session_id, stored, (now + max_age) if max_age else None, now)

    async def delete(self, session_id: str) -> None:
        with self._lock:
            if self._entries.get(session_id, self._entries.clock()) is not None:
                self._entries.remove(session_id)

    # -- test/introspection helpers (not part of the Protocol) ---------

    def _count(self) -> int:
        """Sessions currently held, including expired ones not yet swept."""
        return len(self._entries)


class SignedCookieSessionStore:
    """Stateless store — the session payload lives in the signed cookie.

    There is **no server-side row**: ``save``/``load``/``delete`` are
    no-ops because the engine serialises the data straight into the
    cookie envelope. The cookie is signed (tamper-proof) but **not
    encrypted** — the client can read it — so never put confidential data
    here. ``max_bytes`` caps the encoded cookie size; an over-size
    payload raises ``ValueError`` at request time.
    """

    requires_secret: ClassVar[bool] = True
    client_side: ClassVar[bool] = True

    def __init__(self, *, max_bytes: int = 4096) -> None:
        self.max_bytes = max_bytes

    def new_id(self) -> str:
        # The id is not used for storage in the cookie store; the engine
        # keeps the data in the cookie. A token is still handy for code
        # that reads ``session.id`` (e.g. CSRF binding).
        return _new_id()

    async def load(self, session_id: str) -> dict[str, Any] | None:
        return None

    async def save(self, session_id: str, data: dict[str, Any], *, max_age: int | None) -> None:
        return None

    async def delete(self, session_id: str) -> None:
        return None

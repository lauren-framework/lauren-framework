"""Session revocation — making stateless cookie sessions revocable.

A `SignedCookieSessionStore` keeps no per-session server state, so by
construction a logged-out (or stolen) cookie can be replayed until it
expires. The fix is the standard token-blocklist pattern: consult a
*small* server-side store that holds only the things that were revoked,
each entry self-pruning at the cookie's natural expiry.

Two complementary mechanisms live here:

* **Per-session deny-list** — `invalidate()` records the cookie's unique
  token id; a replayed cookie carrying that id is rejected on load. This
  is the cookie store's equivalent of deleting a server-side row.
* **Per-user cutoff (epoch)** — `revoke_user(user_id)` stamps a cutoff
  time; any session minted before it is rejected. This is "log out all my
  devices" / force-logout-on-password-change, and works for both the
  cookie store and server-side stores.

Both are bounded: the store only ever holds *revoked* tokens / users, and
TTLs prune them once the underlying cookie could no longer be presented.
Enable revocation by passing a `RevocationStore` to
`SessionConfig(revocation_store=...)`; it stays off (and the cookie store
stays truly stateless) unless you ask for it.
"""

from __future__ import annotations

import json
import logging
import math
import threading
import time
from contextvars import ContextVar
from enum import Enum
from typing import Callable, ClassVar, Protocol, runtime_checkable

from .._stores._memory import DEFAULT_MAX_ENTRIES, TTLMap


def user_key(user_id: object) -> str:
    """The text under which a user is stored, for ``revoke_user()`` and for the engine.

    A session holds the id as JSON gives it back: a member of a ``str`` enum is its plain value
    there. ``revoke_user()`` may get the member itself, so both sides go through JSON first.
    """
    if user_id is None:
        raise TypeError("a user id is required to log a user out everywhere; got None")
    if type(user_id) in (str, int):
        return str(user_id)
    try:
        return str(json.loads(json.dumps(user_id, sort_keys=True)))
    except (TypeError, ValueError):  # not a JSON value, such as a UUID
        return user_key(user_id.value) if isinstance(user_id, Enum) else str(user_id)


#: The cutoffs the current request has set: user -> (the cutoff before that, its own). Two requests
#: can overlap, and only its own ``revoke_user()`` may spare a session (see ``_SessionEngine``).
#: Only ``InMemoryRevocationStore`` fills this: it reads and writes a cutoff under one lock. With a
#: read and a write that are apart, another request's cutoff can go unnoticed in between.
own_cutoffs: ContextVar[dict[str, tuple[float | None, float]] | None] = ContextVar(
    "lauren_own_cutoffs", default=None
)


def note_own_cutoff(key: str, previous: float | None, cutoff: float) -> None:
    own = own_cutoffs.get()
    if own is None:
        return
    if key in own and previous == own[key][1]:  # nobody else in between
        previous = own[key][0]
    own[key] = (previous, cutoff)


@runtime_checkable
class RevocationStore(Protocol):
    """Server-side index of revoked session tokens and per-user cutoffs.

    Implementations must be safe under concurrent access and should prune
    expired entries so the index stays bounded. The default
    :class:`InMemoryRevocationStore` does both; production multi-worker
    deployments implement the same surface over Redis or a database, and check
    it with :func:`lauren.testing.sessions_contract.run_revocation_store_contract`.

    lauren calls ``user_cutoff`` with the id as text, ``str(session["user_id"])``.
    An application may pass the id as it is, for example an ``int``, to
    ``revoke_user``: convert it with ``str`` in both methods, or the two do not
    meet and the user stays logged in. For a member of an enum, that text is
    the one of its ``value``.

    ``revoke_user`` ends the session of the calling request too, also after
    ``session.regenerate_id()``. Only ``InMemoryRevocationStore`` can spare it.
    """

    async def revoke_token(self, token_id: str, *, ttl: int | None = None) -> None: ...

    async def is_token_revoked(self, token_id: str) -> bool: ...

    async def revoke_user(
        self, user_id: str, *, cutoff: float | None = None, ttl: int | None = None
    ) -> None: ...

    async def user_cutoff(self, user_id: str) -> float | None: ...


class InMemoryRevocationStore:
    """Bounded, process-local revocation index.

    Holds a deny-list of revoked token ids and a per-user cutoff map. Entries
    expire with their TTL (checked on lookup and swept proactively) and each
    map keeps at most ``max_entries`` entries. An entry evicted to make room
    is no longer enforced, so size ``max_entries`` above the revocations you
    expect within one session lifetime (a warning is logged the first time a
    live entry is evicted). Fine for development and single-worker
    deployments; multi-worker production wants a shared backend — pass any
    :class:`~lauren.stores.Store` as ``SessionConfig(revocation_store=...)``.
    """

    requires_secret: ClassVar[bool] = False

    def __init__(
        self,
        *,
        max_entries: int = DEFAULT_MAX_ENTRIES,
        sweep_interval: float = 60.0,
        clock: Callable[[], float] | None = None,
    ) -> None:
        # token_id -> the token that followed it, or "" (presence is the deny-list entry)
        self._tokens: TTLMap[str] = TTLMap(
            max_entries=max_entries, sweep_interval=sweep_interval, clock=clock
        )
        # user_id -> cutoff epoch (wall-clock seconds)
        self._users: TTLMap[float] = TTLMap(
            max_entries=max_entries, sweep_interval=sweep_interval, clock=clock
        )
        self._lock = threading.Lock()
        self._warned = False

    def _put(self, entries: TTLMap[str] | TTLMap[float], key: str, value: object, ttl: int | None) -> None:
        now = entries.clock()
        entries.maybe_sweep(now)
        evicted = entries.put(key, value, (now + ttl) if ttl else None, now)  # type: ignore[arg-type]
        if evicted and not self._warned:
            self._warned = True
            logging.getLogger("lauren").warning(
                "InMemoryRevocationStore is full (max_entries=%d): the least recently used "
                "revocations were dropped and are no longer enforced; raise max_entries or use "
                "a shared store",
                entries.max_entries,
            )

    async def revoke_token(self, token_id: str, *, ttl: int | None = None) -> None:
        with self._lock:
            self._put(self._tokens, token_id, "", ttl)

    async def _end_token(self, token_id: str, successor: str, *, ttl: int | None) -> str | None:
        """Like ``revoke_token``; the result is that of ``InMemorySessionStore._end``."""
        with self._lock:
            entry = self._tokens.get(token_id, self._tokens.clock())
            if entry is not None:
                return entry[0]
            self._put(self._tokens, token_id, successor, ttl)
            return None

    async def _forget_successor(self, token_id: str, ttl: int | None) -> None:
        """See ``InMemorySessionStore._forget_successor``."""
        with self._lock:
            if self._tokens.get(token_id, self._tokens.clock()) is not None:
                self._tokens.set_value(token_id, "")

    async def is_token_revoked(self, token_id: str) -> bool:
        with self._lock:
            return self._tokens.get(token_id, self._tokens.clock()) is not None

    async def revoke_user(self, user_id: str, *, cutoff: float | None = None, ttl: int | None = None) -> None:
        key = user_key(user_id)
        with self._lock:
            at = cutoff if cutoff is not None else time.time()
            now = self._users.clock()
            entry = self._users.get(key, now)
            if entry is not None:  # a cutoff never gets lower, nor does it end sooner
                at = max(at, entry[0])
                if entry[1] is None:
                    ttl = None
                elif ttl:
                    ttl = max(ttl, math.ceil(entry[1] - now))
            note_own_cutoff(key, None if entry is None else entry[0], at)
            self._put(self._users, key, at, ttl)

    async def user_cutoff(self, user_id: str) -> float | None:
        key = user_key(user_id)
        with self._lock:
            entry = self._users.get(key, self._users.clock())
            return None if entry is None else entry[0]

    # -- test/introspection helpers (not part of the Protocol) ---------

    def _token_count(self) -> int:
        """Deny-list entries currently held, including expired ones not yet swept."""
        return len(self._tokens)

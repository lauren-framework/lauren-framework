"""The handler-facing :class:`Session` object.

A ``Session`` is a mutable, per-request, dict-like handle. It is what a
handler receives via ``session: Session`` injection (or reads off
``request.state.session``) and what it mutates. The session **engine**
(``_engine.py``) builds one per request from the inbound cookie and
persists it on the way out — but only when it is *dirty* (modified, new
with content, regenerated, or invalidated), so a pure read costs nothing
on the response path.

This is the request-scoped mutable mapping, not an authentication record:
verifying who the user is belongs in a guard.
"""

from __future__ import annotations

import time
from typing import Any, Callable, Iterator, MutableMapping

_SENTINEL: Any = object()


#: The types ``_copy`` copies: values of these can change without the session noticing.
_CONTAINERS = frozenset({dict, list, tuple, set})


def _copy(value: Any) -> Any:
    """Copy plain containers, however deep, and keep every other object as it is."""
    kind = type(value)
    if kind is dict:
        return {key: _copy(item) if type(item) in _CONTAINERS else item for key, item in value.items()}
    if kind is list or kind is tuple:
        return kind([_copy(item) if type(item) in _CONTAINERS else item for item in value])
    return set(value) if kind is set else value


def copy_data(data: dict[str, Any]) -> dict[str, Any]:
    """Copy session data so that a change in place does not reach the original."""
    try:
        return {key: _copy(value) for key, value in data.items()}
    except RecursionError:  # a value that contains itself
        return dict(data)


class Session(MutableMapping[str, Any]):
    """A mutable, dirty-tracked, per-request session mapping.

    Mutating the mapping (``session[k] = v``, ``del``, ``pop``,
    ``setdefault``, ``update``, ``clear``) flags the session modified so
    the engine knows to persist it; ``mark_modified()`` does so for a value
    changed in place. ``regenerate_id()`` issues a fresh id
    (session-fixation defence at login); ``invalidate()`` drops the
    server row and expires the cookie (logout).
    """

    __slots__ = (
        "_data",
        "_id",
        "_origin",
        "_user_key",
        "_had_user",
        "_is_new",
        "_modified",
        "_invalidated",
        "_regenerated",
        "_cleared",
        "_clear_called",
        "_started_at",
        "_new_id_factory",
        "_handed_out",
    )

    def __init__(
        self,
        *,
        data: dict[str, Any] | None = None,
        id: str = "",
        is_new: bool = True,
        new_id_factory: Callable[[], str] | None = None,
    ) -> None:
        self._data: dict[str, Any] = dict(data or {})
        self._id = id
        #: What the session was recognised by when it was loaded: ``""`` for a new one, ``None`` if that is
        #: not known. It does not change during the request. ``@idempotent`` compares it.
        self._origin: str | None = "" if is_new else id or None
        #: Set by the engine: the key of the user id, and whether the loaded session had a user.
        self._user_key = ""
        self._had_user = False
        self._is_new = is_new
        self._modified = False
        self._invalidated = False
        #: Set by ``regenerate_id()`` so the engine can revoke the prior
        #: cookie token (deny-list) when revocation is enabled.
        self._regenerated = False
        #: Set by ``clear()``: it can be a logout, so a copy of the cookie is revoked.
        self._cleared = False
        #: The same, also for an empty session: a logout before may have failed half-way.
        self._clear_called = False
        #: When ``regenerate_id()`` was called: a user cutoff before it does not count.
        self._started_at = 0.0
        self._new_id_factory = new_id_factory or (lambda: "")
        #: Copies of the containers the handler has seen, to notice changes in place.
        #: ``None``: not needed (the engine sets it when such a change would be lost).
        self._handed_out: dict[str, Any] | None = None

    # -- identity ------------------------------------------------------

    @property
    def id(self) -> str:
        """Opaque session id (server-side stores) or ``""`` for the
        cookie store before the first save."""
        return self._id

    @property
    def is_new(self) -> bool:
        """``True`` when no valid inbound session cookie was presented."""
        return self._is_new

    @property
    def is_modified(self) -> bool:
        """``True`` when any mutation, regeneration, or invalidation
        occurred this request."""
        return self._modified

    @property
    def is_invalidated(self) -> bool:
        return self._invalidated

    # -- mapping surface (writes are dirty-tracked) --------------------

    def __getitem__(self, key: str) -> Any:
        value = self._data[key]
        if self._handed_out is not None and type(value) in _CONTAINERS:
            self._remember(key, value)
        return value

    def _remember(self, key: str, value: Any) -> None:
        seen = self._handed_out
        if seen is None or self._modified or key in seen:
            return
        try:
            seen[key] = _copy(value)
        except RecursionError:  # a value that contains itself
            pass

    def _lost_changes(self) -> list[str]:
        """The keys whose value changed in place and will not be saved."""
        if self._modified or not self._handed_out:
            return []
        lost = []
        for key, before in self._handed_out.items():
            try:
                if not before == self._data[key]:
                    lost.append(key)
            except Exception:  # values that cannot be compared, such as arrays
                continue
        return lost

    def __setitem__(self, key: str, value: Any) -> None:
        self._data[key] = value
        self._modified = True

    def __delitem__(self, key: str) -> None:
        del self._data[key]
        self._modified = True

    def __iter__(self) -> Iterator[str]:
        return iter(self._data)

    def __len__(self) -> int:
        return len(self._data)

    def __contains__(self, key: object) -> bool:
        return key in self._data

    def __repr__(self) -> str:  # pragma: no cover - cosmetic
        flags = []
        if self._is_new:
            flags.append("new")
        if self._modified:
            flags.append("modified")
        if self._invalidated:
            flags.append("invalidated")
        return f"Session(id={self._id!r}, keys={list(self._data)}, {' '.join(flags) or 'clean'})"

    def get(self, key: str, default: Any = None) -> Any:
        return self[key] if key in self._data else default

    def setdefault(self, key: str, default: Any = None) -> Any:
        if key not in self._data:
            self._data[key] = default
            self._modified = True
        return self[key]

    def pop(self, key: str, default: Any = _SENTINEL) -> Any:
        if key in self._data:
            self._modified = True
            return self._data.pop(key)
        if default is _SENTINEL:
            raise KeyError(key)
        return default

    def update(self, *args: Any, **kwargs: Any) -> None:  # type: ignore[override]
        before = len(self._data)
        self._data.update(*args, **kwargs)
        # Conservatively mark modified whenever update was given anything.
        if args or kwargs or len(self._data) != before:
            self._modified = True

    def clear(self) -> None:
        self._clear_called = True
        if self._data:
            self._modified = True
            self._cleared = True
        self._data.clear()

    def _logged_out(self) -> bool:
        """Whether this request ended the session, rather than starting anew in it after ``clear()``."""
        if self._invalidated or not self._cleared:
            return self._invalidated
        if self._data.get(self._user_key) not in (None, ""):
            return False
        return self._had_user or not self._data

    # -- lifecycle -----------------------------------------------------

    def mark_modified(self) -> None:
        """Save the session at the end of the request, whether or not it noticed a change.

        Call this after changing a value in place, such as
        ``session["cart"].append(x)`` or an object of your own. It does
        nothing for a session that ``invalidate()`` destroyed. A new, empty
        session is stored with a server-side store, so the visitor gets a
        cookie; a cookie store sends none until there is data.
        """
        self._modified = True

    def regenerate_id(self) -> None:
        """Issue a fresh session id while preserving the data.

        The canonical session-fixation defence: call this whenever the
        trust level of the session changes (e.g. right after a successful
        login). The engine deletes the old server-side row and re-sends
        the cookie with the new id. The session does not last longer than
        before. With ``InMemoryRevocationStore``, a ``revoke_user()`` of this
        request before the call spares the session; with any other
        revocation store it ends this session too.
        """
        self._id = self._new_id_factory()
        self._is_new = False
        self._modified = True
        self._regenerated = True
        self._started_at = time.time()

    def invalidate(self) -> None:
        """Drop the session: clears the data, deletes the server-side row
        on save, and expires the cookie on the response (logout)."""
        self._data.clear()
        self._invalidated = True
        self._modified = True

    # -- introspection -------------------------------------------------

    def as_dict(self) -> dict[str, Any]:
        """Return a shallow copy of the session data."""
        if self._handed_out is not None:
            for key, value in self._data.items():
                if type(value) in _CONTAINERS:
                    self._remember(key, value)
        return dict(self._data)

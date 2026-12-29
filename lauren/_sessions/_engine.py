"""The session engine — load on the way in, persist on the way out.

The engine is installed by ``LaurenFactory.create`` as the **outermost**
global middleware when ``sessions=`` is set. It is the only component
that touches both the request (read the cookie, build a ``Session``,
attach it to ``request.state.session``) and the response (persist the
session and set/refresh/expire the ``Set-Cookie`` header). It is wired
directly by the factory — never registered by users — so its ordering is
deterministic.

Persistence is dirty-tracked: a session is written back and the cookie
re-emitted only when it is new-with-content, modified, regenerated,
invalidated, or (under ``rolling``) refreshed. A pure read touches
neither the store nor the response.

When a :class:`RevocationStore` is configured, every cookie additionally
carries a unique token id (``j``) and an issued-at stamp (``t``):
``invalidate()`` / ``regenerate_id()`` deny-list the prior token, and a
per-user cutoff (``revoke_user``) rejects any session minted before it.
Without a revocation store the cookie format and behaviour are unchanged
(the cookie store stays truly stateless).

When a store fails, the engine does not guess: a session it could not check
is an :class:`UnavailableSession`, and a change it could not save is a 503
without a ``Set-Cookie``.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import math
import secrets
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from .._failure_log import FailureLog
from .._metadata import StateKey, provides_state
from ..exceptions import SessionUnavailableError
from ..types import Request, Response
from ._adapters import StoreSessionStore
from ._config import ResolvedSessionConfig
from ._outage import UnavailableSession, is_outage, unavailable
from ._revocation import own_cutoffs, user_key
from ._session import Session
from ._store import ENDED_TTL, InMemorySessionStore

#: The state slot the engine fills (``request.state.session``). Declared with
#: ``@provides_state`` so a ``StateKey("session", require_provider=True)``
#: parameter passes the factory's provenance check when sessions are on.
SESSION_STATE: StateKey[Session] = StateKey("session")


#: The warning about changes in place names at most this many keys: clients may choose the names.
_MAX_NAMED = 100

_LOAD_FAILED = "could not load a session; requests that use it get a 503"
_LOAD_TOO_SLOW = "could not load a session within load_timeout; requests that use it get a 503"
_SAVE_FAILED = "could not save a session"
_DELETE_FAILED = "could not delete a session"
_END_FAILED = "could not end a session"
_CHECK_FAILED = "could not check whether a session has ended"
_FORGET_FAILED = "could not shorten the way from an old session to the current one"


def _now() -> float:
    return time.time()


def _token() -> str:
    return secrets.token_urlsafe(16)


def _b64encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64decode(value: str) -> bytes:
    padding = "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(value + padding)


@dataclass(slots=True)
class _Inbound:
    """Per-request load metadata threaded from load to persist."""

    original_id: str | None = None  # server-side row id (server store)
    original_jti: str | None = None  # cookie token id (revocation)
    original_iat: float | None = None  # issued-at stamp (revocation)
    loaded_expiry: float | None = None  # the inbound cookie's expiry
    user: str | None = None  # the user the session belonged to
    own_cutoffs: dict[str, tuple[float | None, float]] | None = None  # set by this request
    valid: bool = False  # the request came with a session that still counts
    presented: str | None = None  # the row or token id of the cookie, also when it no longer counts
    presented_expiry: float | None = None


@provides_state(SESSION_STATE)
class _SessionEngine:
    """Middleware-shaped session lifecycle engine (see module docstring)."""

    __slots__ = (
        "store",
        "signer",
        "serializer",
        "cookie_name",
        "max_age",
        "idle_timeout",
        "rolling",
        "path",
        "domain",
        "secure",
        "http_only",
        "same_site",
        "client_side",
        "max_cookie_bytes",
        "revocation",
        "user_id_key",
        "load_timeout",
        "_named",
        "_failures",
    )

    def __init__(self, resolved: ResolvedSessionConfig, *, logger: Any = None) -> None:
        self.store = resolved.store
        self.signer = resolved.signer
        self.serializer = resolved.serializer
        self.cookie_name = resolved.cookie_name
        self.max_age = resolved.max_age
        self.idle_timeout = resolved.idle_timeout
        self.rolling = resolved.rolling
        self.path = resolved.path
        self.domain = resolved.domain
        self.secure = resolved.secure
        self.http_only = resolved.http_only
        self.same_site = resolved.same_site
        self.client_side = resolved.client_side
        self.max_cookie_bytes = resolved.max_cookie_bytes
        self.revocation = resolved.revocation
        self.user_id_key = resolved.user_id_key
        self.load_timeout = resolved.load_timeout
        self._named: set[str] = set()
        self._failures = FailureLog(logger)
        if isinstance(self.store, (StoreSessionStore, InMemorySessionStore)):
            self.store._failures = self._failures

    # -- middleware entry point ---------------------------------------

    async def dispatch(
        self,
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        loaded = limit = None
        try:
            if self.load_timeout is None:
                loaded = await self._load(request)
            else:
                # Loading only reads (and deletes rows of ended sessions), so it can stop anywhere.
                # A save cannot: nobody would know whether it has happened.
                async with asyncio.timeout(self.load_timeout) as limit:
                    loaded = await self._load(request)
        except Exception as exc:
            too_slow = limit is not None and limit.expired()
            self._failures.error(_LOAD_TOO_SLOW if too_slow else _LOAD_FAILED, exc)
        if loaded is None:
            # Not "no session": that would log the user out, or skip a revocation check. Outside of
            # ``except``: else the store's error would be the context of every error of the request.
            request.state.session = UnavailableSession.create()
            return await call_next(request)
        session, inbound = loaded
        request.state.session = session
        if not self.rolling and not session.is_new:
            session._handed_out = {}
        if self.revocation is None:
            response = await call_next(request)
        else:
            context = own_cutoffs.set({})
            try:
                response = await call_next(request)
                inbound.own_cutoffs = own_cutoffs.get()
            finally:
                own_cutoffs.reset(context)
        if session._handed_out:
            self._warn_of_lost_changes(session)
        return await self._persist(response, session, inbound)

    def _warn_of_lost_changes(self, session: Session) -> None:
        for key in session._lost_changes():
            if key in self._named or len(self._named) >= _MAX_NAMED:
                continue
            self._named.add(key)
            logging.getLogger("lauren").warning(
                "session value %s was changed in place, which does not save it: the change is lost. "
                "Call session.mark_modified() after the change. (Logged once per name.)",
                repr(key)[:100],
            )

    # -- load ----------------------------------------------------------

    async def _load(self, request: Request) -> tuple[Session, _Inbound]:
        inbound = _Inbound()
        data: dict[str, Any] = {}
        is_new = True

        cookie_val = request.cookies.get(self.cookie_name)
        if cookie_val:
            unsigned = self.signer.unsign(cookie_val)
            if unsigned is not None:
                if self.revocation is None:
                    data, is_new = await self._load_plain(unsigned, inbound)
                else:
                    data, is_new = await self._load_revocable(unsigned, inbound)

        inbound.valid = not is_new
        session = Session(
            data=data,
            id=inbound.original_id or "",
            is_new=is_new,
            new_id_factory=self.store.new_id,
        )
        if not is_new:
            session._origin = inbound.original_id or inbound.original_jti or cookie_val
            session._user_key = self.user_id_key
            session._had_user = self._user(data) is not None
        return session, inbound

    async def _load_plain(self, unsigned: str, inbound: _Inbound) -> tuple[dict[str, Any], bool]:
        if self.client_side:
            env = self._decode_envelope(unsigned)
            if env is not None:
                expiry = env.get("x")
                if expiry is None or _now() < expiry:
                    payload = env.get("d")
                    if isinstance(payload, dict):
                        inbound.loaded_expiry = expiry
                        return payload, False
        else:
            inbound.presented = unsigned
            loaded = await self._load_row(unsigned)
            if loaded is not None:
                inbound.original_id = unsigned
                inbound.user = self._user(loaded)
                return loaded, False
        return {}, True

    async def _load_revocable(self, unsigned: str, inbound: _Inbound) -> tuple[dict[str, Any], bool]:
        assert self.revocation is not None
        env = self._decode_envelope(unsigned)
        if env is None:
            return {}, True
        expiry = env.get("x")
        if expiry is not None and _now() >= expiry:
            return {}, True

        jti = env.get("j")
        iat = env.get("t")
        candidate: dict[str, Any] | None = None

        presented = jti if self.client_side else env.get("i")
        inbound.presented = presented if isinstance(presented, str) else None
        inbound.presented_expiry = expiry

        if self.client_side:
            # Per-session deny-list — the cookie store's row-deletion analogue.
            if jti and await self.revocation.is_token_revoked(jti):
                return {}, True
            payload = env.get("d")
            candidate = payload if isinstance(payload, dict) else None
        else:
            sid = env.get("i")
            candidate = await self._load_row(sid) if sid else None
            if candidate is not None:
                inbound.original_id = sid

        if candidate is None:
            return {}, True

        # Per-user cutoff — "log out everywhere" / force-logout-on-change.
        inbound.user = self._user(candidate)  # 0 is an id too
        if inbound.user is not None and iat is not None:
            cutoff = await self.revocation.user_cutoff(inbound.user)
            if cutoff is not None and iat < cutoff:
                return {}, True

        inbound.loaded_expiry = expiry
        inbound.original_jti = jti if isinstance(jti, str) else None
        inbound.original_iat = float(iat) if isinstance(iat, (int, float)) else None
        return candidate, False

    async def _load_row(self, sid: str) -> dict[str, Any] | None:
        """Load a server-side session. One that has ended does not count, even if its row is there."""
        data: dict[str, Any] | None = await self.store.load(sid)
        has_ended = getattr(self.store, "_has_ended", None)
        if data is None or has_ended is None or not await has_ended(sid):
            return data
        await self._discard(sid)
        return None

    # -- store calls ---------------------------------------------------

    async def _reach(self, call: Awaitable[Any], message: str) -> Any:
        """The result of one store call; when the store fails, a log line and the 503."""
        try:
            return await call
        except Exception as exc:
            if (
                message is _SAVE_FAILED
                and isinstance(exc, (TypeError, ValueError, RecursionError))
                and not is_outage(exc)
            ):
                raise  # data that cannot be serialized: the application's error
            self._failures.error(message, exc)
        raise unavailable()

    async def _discard(self, sid: str) -> None:
        """Delete a row that nobody can use any more. Should that fail, it expires by itself."""
        try:
            await self.store.delete(sid)
        except Exception as exc:
            self._failures.error(_DELETE_FAILED, exc)

    # -- persist -------------------------------------------------------

    async def _persist(self, response: Response, session: Session, inbound: _Inbound) -> Response:
        await self._finish_logout(session, inbound)
        if self.revocation is None:
            return await self._persist_plain(response, session, inbound)
        return await self._persist_revocable(response, session, inbound)

    async def _persist_plain(self, response: Response, session: Session, inbound: _Inbound) -> Response:
        if self.client_side:
            if session.is_invalidated:
                return self._expire_cookie(response)
            if session.is_modified and not session:
                return self._drop_emptied(response, inbound)
            return self._persist_cookie_store(response, session, inbound.loaded_expiry)
        emit, sid = await self._persist_row(session, inbound)
        if not emit:
            return response
        return (
            self._expire_cookie(response)
            if sid is None
            else self._set_cookie(response, self.signer.sign(sid))
        )

    # -- a session can end while another request still works with it ----
    #
    # Whoever ends a session (a logout, ``regenerate_id()``) notes that before deleting its row, and
    # whoever saves one looks for the note after saving. In every order of the two, either the row is
    # deleted after it was saved, or the note is seen. ``regenerate_id()`` also notes the new id, so
    # a logout that comes at the same time ends the new session too.
    #
    # The note decides, not the row: ``_load_row`` looks for it as well. So once it is written, the
    # session has ended, whatever fails afterwards; until then, it has not, and the client gets a 503.
    # The note outlives every row that a request running at the time could still write.

    def _user(self, data: Any) -> str | None:
        uid = data.get(self.user_id_key) if self.user_id_key else None
        return None if uid is None or uid == "" else user_key(uid)

    def _left(self, session: Session, inbound: _Inbound) -> bool:
        """Whether this request logged the user out, although the session may go on without them."""
        return session._cleared or (inbound.user is not None and self._user(session) != inbound.user)

    def _signed_in(self, session: Session, inbound: _Inbound) -> bool:
        """Whether this request logged a user in who was not in the session before."""
        user = self._user(session)
        return user is not None and user != inbound.user

    async def _end_row(self, sid: str) -> None:
        """Delete a session, and the one that a request at the same time moved its data to."""
        end = getattr(self.store, "_end", None)
        if end is None:
            await self._reach(self.store.delete(sid), _DELETE_FAILED)
            return
        passed: list[str] = []
        while following := await self._reach(end(sid, "", self._note_ttl()), _END_FAILED):
            await self._discard(sid)
            passed.append(sid)
            sid = following
        await self._discard(sid)
        await self._shorten(self.store, passed, self._note_ttl())

    async def _shorten(self, store: Any, passed: list[str], ttl: float | None) -> None:
        """Let the next logout with one of these cookies stop there: all that followed has ended.

        Otherwise each one would go all the way again, and with an old cookie that can be long. Only
        after the last session has ended: until then a repeated logout needs the way to it. The
        logout is complete without this, so a failure is no error of the request.
        """
        forget = getattr(store, "_forget_successor", None)
        if forget is None:
            return
        try:
            for ended in passed:
                await forget(ended, ttl)
        except Exception as exc:
            self._failures.error(_FORGET_FAILED, exc)

    def _note_ttl(self) -> float | None:
        window = self.idle_timeout or self.max_age
        return ENDED_TTL + window if window else None

    async def _finish_logout(self, session: Session, inbound: _Inbound) -> None:
        """End what follows the session of a cookie that no longer counts.

        The logout before may have ended that session, but failed at the one its data moved to.
        """
        if inbound.valid or not inbound.presented or not (session.is_invalidated or session._clear_called):
            return
        if not self.client_side:
            if hasattr(self.store, "_end"):
                await self._end_row(inbound.presented)
        elif hasattr(self.revocation, "_end_token"):
            await self._end_lineage(inbound.presented, _Inbound(loaded_expiry=inbound.presented_expiry))

    async def _persist_row(self, session: Session, inbound: _Inbound) -> tuple[bool, str | None]:
        """Write a server-side session: whether to send a cookie, and its id (``None``: expire it)."""
        try:
            return await self._write_row(session, inbound)
        except SessionUnavailableError:
            if session.is_modified:
                raise
            return False, None  # only its lifetime was to be renewed, so the cookie's is not either

    async def _write_row(self, session: Session, inbound: _Inbound) -> tuple[bool, str | None]:
        original = inbound.original_id
        left = original is not None and self._left(session, inbound)
        if session.is_invalidated or (left and not session):
            if original:
                await self._end_row(original)
            return True, None
        if not (session.is_modified or (self.rolling and not session.is_new and bool(session))):
            sid = session.id
            return self.rolling and not session.is_new and bool(sid), sid

        if not session.id or (left and session.id == original):
            session._id = self.store.new_id()
        if original is not None and not await self._replace_row(original, session, inbound, left):
            return False, None  # it has ended meanwhile: neither save it nor touch the cookie
        if original is None:
            await self._save_row(session)
        sid = session.id
        return session.is_new or original != sid or self.rolling, sid

    async def _save_row(self, session: Session) -> None:
        await self._reach(
            self.store.save(session.id, session.as_dict(), max_age=(self.idle_timeout or self.max_age)),
            _SAVE_FAILED,
        )

    async def _replace_row(self, original: str, session: Session, inbound: _Inbound, left: bool) -> bool:
        """Save a session that was loaded as ``original``; ``False`` when that has ended meanwhile."""
        # The data of a new login, or of a session without its user, is not that of the ended session.
        separate = left or self._signed_in(session, inbound)
        end = getattr(self.store, "_end", None)
        if end is None:
            # A store of the application: only ``load`` can tell, and only before saving.
            if await self._reach(self.store.load(original), _CHECK_FAILED) is None:
                if not separate:
                    return False
                if session.id == original:
                    session._id = self.store.new_id()
            await self._save_row(session)
            if session.id != original:
                try:
                    await self._reach(self.store.delete(original), _DELETE_FAILED)
                except BaseException:
                    # The old session would stay valid next to the new one, which is what
                    # ``regenerate_id()`` has to prevent. So the change of id does not happen.
                    await self._discard(session.id)
                    raise
            return True

        sid = session.id
        if sid == original:
            await self._save_row(session)
            if not await self._reach(self.store._has_ended(original), _CHECK_FAILED):  # type: ignore[attr-defined]
                return True
            await self._discard(sid)
            if not separate:
                return False
            session._id = self.store.new_id()
            await self._save_row(session)
            return True

        try:
            await self._save_row(session)
            following = await self._reach(
                end(original, "" if separate else sid, self._note_ttl()), _END_FAILED
            )
            await self._discard(original)
            if following is None:
                return True
            if left and following:
                await self._end_row(following)
            if separate:
                return True
        except BaseException:
            await self._discard(sid)  # no cookie names it
            raise
        await self._discard(sid)
        return False

    async def _end_token(self, token: str, successor: str, inbound: _Inbound) -> str | None:
        """Revoke a cookie's token; see ``InMemorySessionStore._end`` for the result."""
        assert self.revocation is not None
        ttl = self._revoke_ttl(inbound.loaded_expiry)
        end = getattr(self.revocation, "_end_token", None)
        if end is not None:
            return await self._reach(end(token, successor, ttl=ttl), _END_FAILED)  # type: ignore[no-any-return]
        before = await self._reach(self.revocation.is_token_revoked(token), _CHECK_FAILED)
        await self._reach(self.revocation.revoke_token(token, ttl=ttl), _END_FAILED)
        return "" if before else None

    async def _end_lineage(self, token: str | None, inbound: _Inbound) -> None:
        passed: list[str] = []
        while token and (following := await self._end_token(token, "", inbound)):
            passed.append(token)
            token = following
        await self._shorten(self.revocation, passed, self._revoke_ttl(inbound.loaded_expiry))

    def _persist_cookie_store(
        self, response: Response, session: Session, loaded_expiry: float | None
    ) -> Response:
        should_emit = session.is_modified or (self.rolling and not session.is_new)
        if not (should_emit and (bool(session) or self.rolling)):
            return response
        envelope: dict[str, Any] = {"d": session.as_dict()}
        expiry = self._compute_expiry(loaded_expiry)
        if expiry is not None:
            envelope["x"] = expiry
        return self._set_cookie(response, self._encode_and_sign(envelope, enforce_size=True))

    async def _persist_revocable(self, response: Response, session: Session, inbound: _Inbound) -> Response:
        if not self.client_side:
            # Data in the store, metadata (id/iat) in the cookie.
            # First, so that a cutoff that cannot be read changes nothing.
            iat = 0.0 if session.is_invalidated else await self._start_time(session, inbound)
            emit, sid = await self._persist_row(session, inbound)
            if not emit:
                return response
            if sid is None:
                return self._expire_cookie(response)
            return self._set_cookie(response, self._revocable_cookie({"i": sid, "t": iat}, inbound))

        original = inbound.original_jti
        if session.is_invalidated:
            await self._end_lineage(original, inbound)
            return self._expire_cookie(response)

        # On id rotation, deny-list the prior cookie lineage so a replayed
        # pre-login cookie cannot be reused (cookie-store fixation defence).
        # So does a logout that empties the session or takes the user out of it, but not an anonymous
        # session that loses its last key (a flash message that was shown): a login running at the
        # same time goes on with that lineage.
        emptied = session.is_modified and not session
        left = inbound.valid and self._left(session, inbound)
        rotate = session._regenerated or left
        jti = _token() if rotate or original is None else original
        cookie: str | None = None
        if not emptied and (session.is_modified or (self.rolling and not session.is_new)):
            # Before the token ends: data that does not fit must not cost the old session.
            iat = await self._start_time(session, inbound)
            cookie = self._revocable_cookie({"d": session.as_dict(), "t": iat, "j": jti}, inbound)
        if rotate:
            if original is not None:
                separate = left or self._signed_in(session, inbound)
                following = await self._end_token(original, "" if separate else jti, inbound)
                if left:
                    await self._end_lineage(following, inbound)
                if following is not None and not separate:
                    return response  # it has ended meanwhile, and must not start anew
        if emptied:
            return self._drop_emptied(response, inbound)

        return response if cookie is None else self._set_cookie(response, cookie)

    def _revocable_cookie(self, envelope: dict[str, Any], inbound: _Inbound) -> str:
        expiry = self._compute_expiry(inbound.loaded_expiry)
        if expiry is not None:
            envelope["x"] = expiry
        return self._encode_and_sign(envelope, enforce_size=self.client_side)

    def _drop_emptied(self, response: Response, inbound: _Inbound) -> Response:
        """The data was in the cookie: without a new header the browser would keep sending it."""
        return self._expire_cookie(response) if inbound.valid else response

    async def _start_time(self, session: Session, inbound: _Inbound) -> float:
        """The time a user cutoff is compared with: that of the login or of the last ``regenerate_id()``."""
        original = inbound.original_iat
        if not session._regenerated:
            return _now() if original is None else original
        if original is not None and inbound.user is not None:
            # Another request may have revoked the user while this one was running, or be about to
            # write its cutoff. Then the session is over: a stolen one must not start anew.
            assert self.revocation is not None
            noted = (inbound.own_cutoffs or {}).get(inbound.user)
            uid = session.get(self.user_id_key)
            if noted is None and uid is not None and user_key(uid) == inbound.user:
                return original
            cutoff = await self._reach(self.revocation.user_cutoff(inbound.user), _CHECK_FAILED)
            before, own = noted or (None, original)
            if (before is not None and before > original) or (cutoff is not None and cutoff > own):
                return original
        return session._started_at

    # -- helpers -------------------------------------------------------

    def _compute_expiry(self, loaded_expiry: float | None) -> float | None:
        if self.rolling or self.idle_timeout:
            window = self.idle_timeout or self.max_age
            return (_now() + window) if window else None
        if loaded_expiry is not None:
            return loaded_expiry
        return (_now() + self.max_age) if self.max_age else None

    def _revoke_ttl(self, loaded_expiry: float | None) -> int | None:
        # Config guarantees a finite window when revocation is enabled. Another request may have
        # renewed the cookie, so its own expiry is not the last one if cookies are renewed.
        if loaded_expiry is None or self.rolling or self.idle_timeout:
            return self.idle_timeout or self.max_age
        return max(1, math.ceil(loaded_expiry - _now()))  # not sooner than the cookie

    def _encode_and_sign(self, envelope: dict[str, Any], *, enforce_size: bool) -> str:
        signed = self.signer.sign(_b64encode(self.serializer.dumps(envelope)))
        if enforce_size and len(signed) > self.max_cookie_bytes:
            raise ValueError(
                f"session cookie payload is {len(signed)} bytes, exceeding the "
                f"{self.max_cookie_bytes}-byte limit; store less in the session "
                "or use a server-side store"
            )
        return signed

    def _set_cookie(self, response: Response, value: str) -> Response:
        return response.with_cookie(
            self.cookie_name,
            value,
            max_age=self.max_age,
            path=self.path,
            domain=self.domain,
            secure=self.secure,
            http_only=self.http_only,
            same_site=self.same_site,
        )

    def _expire_cookie(self, response: Response) -> Response:
        return response.with_cookie(
            self.cookie_name,
            "",
            max_age=0,
            path=self.path,
            domain=self.domain,
            secure=self.secure,
            http_only=self.http_only,
            same_site=self.same_site,
        )

    def _decode_envelope(self, encoded: str) -> dict[str, Any] | None:
        try:
            env = self.serializer.loads(_b64decode(encoded))
        except Exception as exc:
            if is_outage(exc):  # a serializer that fetches its key, for example
                raise
            return None
        return env if isinstance(env, dict) else None

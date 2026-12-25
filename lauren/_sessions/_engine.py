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
"""

from __future__ import annotations

import base64
import logging
import secrets
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from .._failure_log import FailureLog
from .._metadata import StateKey, provides_state
from ..types import Request, Response
from ._adapters import StoreSessionStore
from ._config import ResolvedSessionConfig
from ._outage import UnavailableSession, is_outage, unavailable
from ._session import Session

#: The state slot the engine fills (``request.state.session``). Declared with
#: ``@provides_state`` so a ``StateKey("session", require_provider=True)``
#: parameter passes the factory's provenance check when sessions are on.
SESSION_STATE: StateKey[Session] = StateKey("session")


#: The warning about changes in place names at most this many keys: clients may choose the names.
_MAX_NAMED = 100

_LOAD_FAILED = "could not load a session or check that it is not revoked; requests that use it get a 503"
_SAVE_FAILED = "could not save a session"
_DELETE_FAILED = "could not delete a session"
_REVOKE_FAILED = "could not revoke a session"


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
        "autoload",
        "client_side",
        "max_cookie_bytes",
        "revocation",
        "user_id_key",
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
        self.autoload = resolved.autoload
        self.client_side = resolved.client_side
        self.max_cookie_bytes = resolved.max_cookie_bytes
        self.revocation = resolved.revocation
        self.user_id_key = resolved.user_id_key
        self._named: set[str] = set()
        self._failures = FailureLog(logger)
        if isinstance(self.store, StoreSessionStore):
            self.store._failures = self._failures

    # -- middleware entry point ---------------------------------------

    async def dispatch(
        self,
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        try:
            session, inbound = await self._load(request)
        except Exception as exc:
            # Not "no session": that would log the user out, or skip a revocation check.
            self._failures.error(_LOAD_FAILED, exc)
            request.state.session = UnavailableSession()
            return await call_next(request)
        request.state.session = session
        if not self.rolling and not session.is_new:
            session._handed_out = {}
        response = await call_next(request)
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

        session = Session(
            data=data,
            id=inbound.original_id or "",
            is_new=is_new,
            new_id_factory=self.store.new_id,
        )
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
            loaded = await self.store.load(unsigned)
            if loaded is not None:
                inbound.original_id = unsigned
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

        if self.client_side:
            # Per-session deny-list — the cookie store's row-deletion analogue.
            if jti and await self.revocation.is_token_revoked(jti):
                return {}, True
            payload = env.get("d")
            candidate = payload if isinstance(payload, dict) else None
        else:
            sid = env.get("i")
            candidate = await self.store.load(sid) if sid else None
            if candidate is not None:
                inbound.original_id = sid

        if candidate is None:
            return {}, True

        # Per-user cutoff — "log out everywhere" / force-logout-on-change.
        uid = candidate.get(self.user_id_key)
        if uid and iat is not None:
            cutoff = await self.revocation.user_cutoff(str(uid))
            if cutoff is not None and iat < cutoff:
                return {}, True

        inbound.loaded_expiry = expiry
        inbound.original_jti = jti if isinstance(jti, str) else None
        inbound.original_iat = float(iat) if isinstance(iat, (int, float)) else None
        return candidate, False

    # -- persist -------------------------------------------------------

    async def _persist(self, response: Response, session: Session, inbound: _Inbound) -> Response:
        if session.is_invalidated:
            return await self._persist_logout(response, inbound)
        if not self.client_side:
            return await self._persist_server_store(response, session, inbound)
        if self.revocation is None:
            return self._persist_cookie_store(response, session, inbound.loaded_expiry)
        return await self._persist_revocable_cookie(response, session, inbound)

    async def _persist_logout(self, response: Response, inbound: _Inbound) -> Response:
        # Both are tried even when the first fails: one of them may be enough to end the session.
        done = True
        if not self.client_side and inbound.original_id:
            done = await self._reached(self.store.delete(inbound.original_id), _DELETE_FAILED)
        if self.revocation is not None and inbound.original_jti:
            ttl = self._revoke_ttl(inbound.loaded_expiry)
            done &= await self._reached(
                self.revocation.revoke_token(inbound.original_jti, ttl=ttl), _REVOKE_FAILED
            )
        if not done:
            # The cookie stays, so that the client can try to log out again.
            raise unavailable()
        return self._expire_cookie(response)

    async def _persist_server_store(
        self, response: Response, session: Session, inbound: _Inbound
    ) -> Response:
        """Data in the store; the cookie has the id, with revocation also its times."""
        original_id = inbound.original_id
        has_content = bool(session) or session.is_modified
        should_save = (session.is_modified or (self.rolling and not session.is_new)) and has_content

        emit_cookie = False
        sid = session.id or ""
        if should_save:
            if not sid:
                sid = self.store.new_id()
                session._id = sid
            saved = await self._reached(
                self.store.save(sid, session.as_dict(), max_age=(self.idle_timeout or self.max_age)),
                _SAVE_FAILED,
            )
            if not saved:
                if session.is_modified:
                    raise unavailable()
                # Only the lifetime was to be renewed. The cookie must not outlive the stored session.
                return response
            if original_id and original_id != sid:
                # After the save: until then, the old session is all the user has.
                if not await self._reached(self.store.delete(original_id), _DELETE_FAILED):
                    # The old id would stay valid next to the new one, which is what
                    # ``regenerate_id()`` has to prevent. So the change of id does not happen.
                    await self._reached(self.store.delete(sid), _DELETE_FAILED)
                    raise unavailable()
            if session.is_new or original_id != sid:
                emit_cookie = True
        if self.rolling and not session.is_new and sid and not emit_cookie:
            emit_cookie = True

        if not (emit_cookie and sid):
            return response
        if self.revocation is None:
            return self._set_cookie(response, self.signer.sign(sid))
        iat = inbound.original_iat if inbound.original_iat is not None else _now()
        envelope: dict[str, Any] = {"i": sid, "t": iat}
        expiry = self._compute_expiry(inbound.loaded_expiry)
        if expiry is not None:
            envelope["x"] = expiry
        return self._set_cookie(response, self._encode_and_sign(envelope, enforce_size=False))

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

    async def _persist_revocable_cookie(
        self, response: Response, session: Session, inbound: _Inbound
    ) -> Response:
        assert self.revocation is not None
        should_emit = session.is_modified or (self.rolling and not session.is_new)
        cookie: str | None = None
        if should_emit and (bool(session) or self.rolling):
            iat = inbound.original_iat if inbound.original_iat is not None else _now()
            jti = inbound.original_jti
            if jti is None or session._regenerated:
                jti = _token()
            envelope: dict[str, Any] = {"d": session.as_dict(), "t": iat, "j": jti}
            expiry = self._compute_expiry(inbound.loaded_expiry)
            if expiry is not None:
                envelope["x"] = expiry
            cookie = self._encode_and_sign(envelope, enforce_size=True)

        # On id rotation, deny-list the prior cookie lineage so a replayed
        # pre-login cookie cannot be reused (cookie-store fixation defence).
        # After encoding: data that does not fit must not cost the old session.
        if session._regenerated and inbound.original_jti:
            ttl = self._revoke_ttl(inbound.loaded_expiry)
            if not await self._reached(
                self.revocation.revoke_token(inbound.original_jti, ttl=ttl), _REVOKE_FAILED
            ):
                raise unavailable()
        return response if cookie is None else self._set_cookie(response, cookie)

    async def _reached(self, call: Awaitable[Any], message: str) -> bool:
        """Run one store call: ``False``, and a log line, when the store failed."""
        try:
            await call
        except Exception as exc:
            if (
                message is _SAVE_FAILED
                and isinstance(exc, (TypeError, ValueError, RecursionError))
                and not is_outage(exc)
            ):
                raise  # data that cannot be serialized: the application's error
            self._failures.error(message, exc)
            return False
        return True

    # -- helpers -------------------------------------------------------

    def _compute_expiry(self, loaded_expiry: float | None) -> float | None:
        if self.rolling or self.idle_timeout:
            window = self.idle_timeout or self.max_age
            return (_now() + window) if window else None
        if loaded_expiry is not None:
            return loaded_expiry
        return (_now() + self.max_age) if self.max_age else None

    def _revoke_ttl(self, loaded_expiry: float | None) -> int | None:
        if loaded_expiry is not None:
            return max(1, int(loaded_expiry - _now()))
        # Config guarantees a finite window when revocation is enabled.
        return self.idle_timeout or self.max_age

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

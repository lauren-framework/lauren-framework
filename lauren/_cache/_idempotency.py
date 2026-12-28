"""Idempotency keys — the runtime behind ``@idempotent``.

Per request carrying ``Idempotency-Key: K`` (store namespace ``idem:`` inside
the cache's store; ``D = sha256(scope, K)``):

1. ``rec:D`` holds a completed response → replay it when the payload
   fingerprint matches, else ``422``.
2. Otherwise take the lease ``lock:D`` with ``set_if_absent``; when another
   request holds it → ``409`` with ``Retry-After``.
3. Re-check ``rec:D`` (the holder may have finished in between), run the
   handler, store the response when its status is below 500 and it is not
   streamed, release the lease with ``delete_if_equal``.

A handler that raises stores nothing, so a retry runs again.

A record holds no ``Set-Cookie``. When the handler ended the session (a logout), it says so with a
digest of that session, and a replay ends it for the retry too: its first response may be lost.

Without ``scope=``, or when it returns ``None`` or ``""``, the scope is the :class:`Caller` the request's credentials show.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import secrets
from collections.abc import Iterable, Mapping
from typing import Any, Callable, NamedTuple

from .._sessions._session import Session
from ..exceptions import BadRequestError, ConflictError, HTTPError
from .._stores._protocol import Store
from ..types import CallHandler, ExecutionContext, Request, Response
from ._policy import IdempotencyPolicy
from ._response import decode_response, encode_response
from ._service import Cache

#: Longest accepted key (the IETF draft and Stripe use 255 characters).
MAX_KEY_LENGTH = 255
#: Header added to a replayed response.
REPLAYED_HEADER = "idempotent-replayed"
#: Request headers whose value tells callers apart.
CREDENTIAL_HEADERS = ("authorization", "x-api-key", "api-key", "x-auth-token", "x-access-token")

_log = logging.getLogger(__name__)


def request_fingerprint(request: Request, route_template: str, body: bytes) -> str:
    """SHA-256 over the method, route, path, query (order-insensitive), API version and body."""
    query = sorted(
        ((k, v) for k, values in request.query_params.items() for v in values), key=lambda kv: kv[0]
    )
    material: list[object] = [request.method, route_template, request.path, query]
    version = getattr(request, "api_version", None)
    if version is not None:
        material.append(version)
    head = json.dumps(material, separators=(",", ":"))
    return hashlib.sha256(head.encode("utf-8") + b"\0" + body).hexdigest()


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


class Caller(NamedTuple):
    """Who sent a request to a route without ``scope=``, as far as the request shows it."""

    #: Digest of the credential headers and the session id; ``""`` when there are none.
    identity: str
    #: Digest of the ``Cookie`` header; ``""`` when there is none or ``identity`` is one caller's
    #: own (a bearer token or a session). Cookies may be a login or an analytics counter, so they
    #: are not part of the key: a retry with other cookies is refused, neither replayed nor run.
    cookies: str
    #: Host and root path. They may name a tenant or be a second name of one service, so a retry at
    #: another host is refused as well. Not the port: workers can be reached at ports of their own.
    host: str


def caller_of(request: Request) -> Caller:
    headers = request.headers
    material: list[object] = [[name, headers.getall(name)] for name in CREDENTIAL_HEADERS if name in headers]
    personal = (headers.get("authorization") or "")[:7].lower() == "bearer "
    session = _session_of(request)
    if session is not None and not session.is_new and session.id:
        material.append(["session", session.id])
        personal = True
    cookies = "" if personal else "; ".join(headers.getall("cookie"))
    return Caller(
        _sha256(json.dumps(material)) if material else "",
        _sha256(cookies) if cookies else "",
        request.host.lower() + request.root_path.rstrip("/"),
    )


def _session_of(request: Request) -> Session | None:
    session = request.state.get("session")
    return session if isinstance(session, Session) else None


def _ended_session(request: Request) -> str | None:
    """Digest of the session this request logged out of, else ``None``.

    ``""``: it came without one. ``"?"``: with one nobody can recognise, so that no other matches it.
    """
    session = _session_of(request)
    if session is None or not session._logged_out():
        return None
    if session._origin is None:
        return "?"
    return _sha256(session._origin) if session._origin else ""


class _Lease:
    """The claim on a key: renewed while the handler runs, gone ``ttl`` after the process died."""

    __slots__ = ("_key", "_loop", "_renewal", "_store", "_timer", "_token", "_ttl")

    def __init__(self, store: Store, key: str, token: bytes, ttl: float) -> None:
        self._store = store
        self._key = key
        self._token = token
        self._ttl = ttl
        self._loop = asyncio.get_running_loop()
        self._renewal: asyncio.Task[None] | None = None
        self._schedule()

    def _schedule(self) -> None:
        # A third: one renewal may fail before the lease runs out.
        self._timer = self._loop.call_later(self._ttl / 3, self._start_renewal)

    def _start_renewal(self) -> None:
        self._renewal = self._loop.create_task(self._renew())

    async def _renew(self) -> None:
        try:
            if await self._store.get(self._key) != self._token:
                _log.warning("the key of a running @idempotent request expired; a retry may run it again")
                return
            await self._store.expire(self._key, self._ttl)
        except Exception:
            _log.exception("could not renew the key of a running @idempotent request")
        self._schedule()

    async def stop(self) -> None:
        self._timer.cancel()
        if self._renewal is not None and not self._renewal.done():
            self._renewal.cancel()
            await asyncio.wait((self._renewal,))
            self._timer.cancel()

    async def release(self) -> None:
        try:
            await self._store.delete_if_equal(self._key, self._token)
        except Exception:
            _log.exception("could not release the key of an @idempotent request; it expires by itself")


class IdempotencyInterceptor:
    """Serves ``@idempotent`` routes; the factory makes it the route's innermost interceptor."""

    def __init__(
        self,
        cache: Cache,
        policies: Mapping[Callable[..., Any], IdempotencyPolicy],
        guarded: Iterable[Callable[..., Any]] = (),
    ) -> None:
        self._store = cache.store.namespace("idem")
        self._policies = dict(policies)
        #: Handlers with guards, until the warning about unknown callers was logged for them.
        self._guarded = set(guarded)
        self._settling: set[asyncio.Future[None]] = set()

    async def intercept(self, context: ExecutionContext, call_handler: CallHandler) -> Response:
        policy = self._policies.get(context.handler_func)  # type: ignore[arg-type]
        if policy is None:  # pragma: no cover - only attached to routes with a policy
            return await call_handler.handle()
        request = context.request
        raw_key = request.headers.get(policy.header)
        if not raw_key:
            if policy.required:
                raise BadRequestError(
                    f"the {policy.header} header is required for this request",
                    code="idempotency_key_missing",
                    detail={"header": policy.header},
                )
            return await call_handler.handle()
        if len(raw_key) > MAX_KEY_LENGTH:
            raise BadRequestError(
                f"the {policy.header} header must be at most {MAX_KEY_LENGTH} characters",
                code="idempotency_key_invalid",
                detail={"header": policy.header, "max_length": MAX_KEY_LENGTH},
            )
        scope = policy.scope(context) if policy.scope is not None else None
        if scope == "":
            scope = None  # ``headers.get("x-user", "")``: a missing id names nobody
        caller: Caller | None = None
        if scope is not None:
            digest = _sha256(f"{scope}\0{raw_key}")
        else:
            caller = caller_of(request)
            # A header value has no NUL, so this is never the digest lauren 1.16 makes of a key. A
            # worker with that version would replay the record to anybody.
            digest = _sha256(f"\0caller\0{caller.identity}\0{raw_key}")
            if not (caller.identity or caller.cookies) and context.handler_func in self._guarded:
                self._warn_unknown_caller(context)
        record_key, lock_key = f"rec:{digest}", f"lock:{digest}"
        fingerprint = request_fingerprint(
            request, context.route_template or request.path, await request.body()
        )

        replay = await self._replay(request, record_key, fingerprint, policy, caller)
        if replay is not None:
            return replay
        if caller is not None:
            await self._refuse_unknown_owner(raw_key, fingerprint, policy)
        token = secrets.token_hex(16).encode("ascii")
        if not await self._store.set_if_absent(lock_key, token, ttl=policy.lock_ttl):
            raise ConflictError(
                f"a request with this {policy.header} is still being processed; retry later",
                code="idempotency_key_in_use",
                detail={"header": policy.header},
                headers={"retry-after": "1"},
            )
        lease = _Lease(self._store, lock_key, token, policy.lock_ttl)
        response: Response | None = None
        extra: dict[str, Any] = {"f": fingerprint}
        if caller is not None:
            extra["c"] = caller.cookies
            extra["o"] = caller.host
        try:
            replay = await self._replay(request, record_key, fingerprint, policy, caller)
            if replay is not None:
                return replay
            response = await call_handler.handle()
            ended = _ended_session(request)
            if ended is not None:
                extra["e"] = ended
            return response
        finally:
            # A task of its own: a time budget that runs out now must neither lose the
            # response of a handler that has finished nor leave the key locked.
            settling = asyncio.ensure_future(self._settle(lease, record_key, response, extra, policy))
            self._settling.add(settling)
            settling.add_done_callback(self._settling.discard)
            await asyncio.shield(settling)

    async def _settle(
        self,
        lease: _Lease,
        record_key: str,
        response: Response | None,
        extra: dict[str, Any],
        policy: IdempotencyPolicy,
    ) -> None:
        """Store the outcome and release the key; a failing store is logged, never raised."""
        await lease.stop()
        if response is not None and response.status < 500:
            stored = response.stream_body is None and await self._record(
                record_key, encode_response(response, extra=extra), policy
            )
            if not stored:
                # Retries have to learn that the handler ran, although its response is gone. The
                # status is for workers with an older lauren, which would replay this record.
                marker = encode_response(Response(b"", status=409), extra={**extra, "n": 1})
                if not await self._record(record_key, marker, policy):
                    return  # keep the lease: until it expires, no retry runs the handler again
        await lease.release()

    async def _record(self, record_key: str, payload: bytes, policy: IdempotencyPolicy) -> bool:
        try:
            await self._store.set(record_key, payload, ttl=policy.ttl)
        except Exception:
            _log.exception("could not store the outcome of an @idempotent request (%d bytes)", len(payload))
            return False
        return True

    def _warn_unknown_caller(self, context: ExecutionContext) -> None:
        handler: Any = context.handler_func
        self._guarded.discard(handler)
        logging.getLogger("lauren").warning(
            "@idempotent on %s: the route has guards, but a request shows no credentials lauren knows "
            "(%s, a session or cookies). Callers who send the same key and payload share one stored "
            "response; pass scope=lambda ctx: ... with the id of the user",
            handler.__qualname__,
            ", ".join(CREDENTIAL_HEADERS),
        )

    async def _refuse_unknown_owner(self, raw_key: str, fingerprint: str, policy: IdempotencyPolicy) -> None:
        """Refuse a retry whose response lauren 1.16 or older stored: under one key for all callers.

        It may be this caller's, so the handler must not run again, or another's, so it
        must not be replayed. Not needed any more once those records have expired.
        """
        raw = await self._store.get("rec:" + _sha256(f"\0{raw_key}"))
        if raw is not None and decode_response(raw)[1].get("f") == fingerprint:
            raise _caller_mismatch(policy)

    async def _replay(
        self,
        request: Request,
        record_key: str,
        fingerprint: str,
        policy: IdempotencyPolicy,
        caller: Caller | None,
    ) -> Response | None:
        raw = await self._store.get(record_key)
        if raw is None:
            return None
        response, header = decode_response(raw)
        if header.get("f") != fingerprint:
            raise HTTPError(
                f"this {policy.header} was already used with a different request payload",
                status_code=422,
                code="idempotency_key_mismatch",
                detail={"header": policy.header},
            )
        if caller is not None:
            if header["c"] and header["c"] != caller.cookies:
                raise _caller_mismatch(policy)
            # lauren 1.16.1 did not store the host. The response may be another tenant's.
            if header.get("o") != caller.host:
                raise _caller_mismatch(policy)
        ended = header.get("e")
        session = _session_of(request)
        if ended is not None and session is not None:
            # "You are logged out" must not reach somebody whose own session goes on. (It still does if
            # the handler called ``clear()`` on a session without data: that is not noted as a logout.)
            if session._origin is None or (session._origin and _sha256(session._origin) != ended):
                raise _caller_mismatch(policy)
            session.invalidate()
        if header.get("n"):
            raise ConflictError(
                f"a request with this {policy.header} was already processed, and its response cannot be "
                "sent again",
                code="idempotency_response_not_stored",
                detail={"header": policy.header},
            )
        response.headers.set(REPLAYED_HEADER, "true")
        return response


def _caller_mismatch(policy: IdempotencyPolicy) -> HTTPError:
    return HTTPError(
        f"this {policy.header} was already used, and this request does not show that it comes from the "
        "same caller",
        status_code=422,
        code="idempotency_caller_mismatch",
        detail={"header": policy.header},
    )


__all__ = ["IdempotencyInterceptor", "MAX_KEY_LENGTH", "REPLAYED_HEADER", "request_fingerprint"]

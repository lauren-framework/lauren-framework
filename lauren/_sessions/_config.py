"""``SessionConfig`` and its startup validation.

The public, frozen :class:`SessionConfig` is the single declaration point
for sessions — passed as ``LaurenFactory.create(..., sessions=...)``.
:func:`resolve_session_config` validates it (raising
:class:`SessionConfigError` on any unsafe combination) and lowers it to
an internal :class:`ResolvedSessionConfig` the engine consumes.

All validation runs inside ``LaurenFactory.create`` so a misconfigured
session policy fails at startup, never at runtime.
"""

from __future__ import annotations

import sys
import warnings
from dataclasses import dataclass, field
from typing import Any, Sequence

from .._config._secret import Secret
from .._stores._protocol import Store
from ..exceptions import SessionConfigError
from ..types import Response
from ._adapters import adapt_revocation_store, adapt_session_store
from ._revocation import RevocationStore
from ._serializer import JSONSessionSerializer, SessionSerializer
from ._signing import Signer, normalize_secrets
from ._store import InMemorySessionStore, SessionStore

#: More seconds than a float can hold are as endless as ``math.inf``.
_LONGEST = sys.float_info.max
_SAME_SITE_CANONICAL = {"lax": "Lax", "strict": "Strict", "none": "None"}
#: One signing secret: plain, or wrapped in :class:`lauren.config.Secret`.
_SecretValue = str | bytes | Secret[str] | Secret[bytes]


class _LeftOut(int):
    """``True`` for a field that nobody has set; ``dataclasses.replace()`` and copies hand it on."""

    __slots__ = ()

    def __repr__(self) -> str:
        return "True"


_AUTOLOAD: Any = _LeftOut(1)


@dataclass(frozen=True, slots=True)
class SessionConfig:
    """Declarative session policy passed to ``LaurenFactory.create``.

    Secure by default: ``http_only`` and ``secure`` are on, the cookie is
    HMAC-signed (``secret`` is required), and ``same_site`` is ``"lax"``.
    Override per deployment, but the framework rejects unsafe combinations
    (e.g. ``same_site="none"`` without ``secure``) at startup.
    """

    #: str / bytes, a :class:`lauren.config.Secret` of either, or a sequence of
    #: those (the first signs, all verify — key rotation).
    secret: _SecretValue | Sequence[_SecretValue] | None = None
    #: A :class:`SessionStore`, or any :class:`~lauren.stores.Store` (adapted
    #: with :class:`~lauren.stores.StoreSessionStore`). Its ``@post_construct``
    #: / ``@pre_destruct`` (or ``startup()`` / ``aclose()``) hooks run with the
    #: app. ``None`` uses a bounded :class:`InMemorySessionStore`.
    store: SessionStore | Store | None = None
    cookie_name: str = "lauren_session"
    max_age: int | None = 1_209_600  # 14 days
    idle_timeout: int | None = None
    rolling: bool = False
    path: str = "/"
    domain: str | None = None
    secure: bool = True
    http_only: bool = True
    same_site: str = "lax"
    serializer: SessionSerializer | None = None
    #: Deprecated: it never had an effect. The session is loaded for every request
    #: with a cookie. Leave it out.
    autoload: bool = _AUTOLOAD
    #: Opt-in revocation index. When set, every cookie carries a token id
    #: and an issued-at stamp; ``invalidate()`` deny-lists the token and
    #: ``RevocationStore.revoke_user(...)`` enables "log out everywhere".
    #: Leaving this ``None`` keeps the cookie store truly stateless. Any
    #: :class:`~lauren.stores.Store` is adapted with
    #: :class:`~lauren.stores.StoreRevocationStore`; lifecycle hooks run as for
    #: ``store``.
    revocation_store: RevocationStore | Store | None = None
    #: Session key holding the authenticated user id, consulted for the
    #: per-user revocation cutoff. Only used when ``revocation_store`` is set.
    user_id_key: str = "user_id"
    #: The most seconds a request waits for its session to be loaded, all calls of
    #: ``store`` and ``revocation_store`` for it together. After that the request goes
    #: on as if the store were down: only what uses the session gets a 503. Use 1
    #: second or more. ``None`` sets no limit. Saving has none either.
    load_timeout: float | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.autoload, _LeftOut):
            warnings.warn(
                "SessionConfig(autoload=) has no effect and will be removed in 2.0: leave it out",
                DeprecationWarning,
                stacklevel=3,
            )


@dataclass(slots=True)
class ResolvedSessionConfig:
    """Validated, lowered config the engine actually runs on."""

    store: SessionStore
    signer: Signer
    serializer: SessionSerializer
    cookie_name: str
    max_age: int | None
    idle_timeout: int | None
    rolling: bool
    path: str
    domain: str | None
    secure: bool
    http_only: bool
    same_site: str  # canonical: "Lax" | "Strict" | "None"
    client_side: bool
    max_cookie_bytes: int
    revocation: RevocationStore | None
    user_id_key: str
    load_timeout: float | None
    raw: SessionConfig = field(repr=False, default=None)  # type: ignore[assignment]


def _fail(message: str, **detail: Any) -> SessionConfigError:
    return SessionConfigError(message, detail={"reason": "session_config", **detail})


def resolve_session_config(config: SessionConfig) -> ResolvedSessionConfig:
    """Validate ``config`` and lower it to a :class:`ResolvedSessionConfig`.

    Raises :class:`SessionConfigError` on any unsafe or contradictory
    setting. This is the sessions feature's startup choke point.
    """
    if not isinstance(config, SessionConfig):
        raise _fail(
            f"sessions= must be a SessionConfig instance; got {type(config).__name__}",
            got=type(config).__name__,
        )

    # --- same_site ---------------------------------------------------
    same_site_key = str(config.same_site).lower()
    if same_site_key not in _SAME_SITE_CANONICAL:
        raise _fail(
            f"same_site must be one of 'lax', 'strict', 'none'; got {config.same_site!r}",
            same_site=config.same_site,
        )
    same_site = _SAME_SITE_CANONICAL[same_site_key]

    if same_site == "None" and not config.secure:
        raise _fail(
            "same_site='none' requires secure=True (browsers reject "
            "SameSite=None cookies without the Secure attribute)",
            same_site=config.same_site,
            secure=config.secure,
        )

    # --- cookie-name prefixes ---------------------------------------
    name = config.cookie_name
    if not name:
        raise _fail("cookie_name must be a non-empty string")
    if name.startswith("__Host-"):
        if not config.secure or config.path != "/" or config.domain is not None:
            raise _fail(
                "a '__Host-' cookie requires secure=True, path='/', and domain=None",
                cookie_name=name,
                secure=config.secure,
                path=config.path,
                domain=config.domain,
            )
    elif name.startswith("__Secure-") and not config.secure:
        raise _fail(
            "a '__Secure-' cookie requires secure=True",
            cookie_name=name,
            secure=config.secure,
        )

    try:
        Response(b"").with_cookie(name, "", path=config.path, domain=config.domain)
    except ValueError as exc:
        raise _fail(
            f"invalid session cookie: {exc}", cookie_name=name, path=config.path, domain=config.domain
        ) from exc

    # --- lifetimes ---------------------------------------------------
    for label, value in (("max_age", config.max_age), ("idle_timeout", config.idle_timeout)):
        if value is not None and (not isinstance(value, int) or isinstance(value, bool) or value <= 0):
            raise _fail(f"{label} must be a positive integer or None; got {value!r}", **{label: value})

    limit: Any = config.load_timeout
    if limit is not None and (
        not isinstance(limit, (int, float)) or isinstance(limit, bool) or not 0 < limit <= _LONGEST
    ):
        raise _fail(
            f"load_timeout must be a positive number of seconds or None; got {limit!r}", load_timeout=limit
        )

    # --- store + secret ---------------------------------------------
    store = adapt_session_store(
        config.store if config.store is not None else InMemorySessionStore(), config.serializer
    )
    secrets = normalize_secrets(config.secret)
    requires_secret = bool(getattr(store, "requires_secret", True))
    if requires_secret and not secrets:
        raise _fail(
            f"store {type(store).__name__} requires a signing secret; pass "
            "SessionConfig(secret=...). Use a long random value and keep it "
            "out of source control.",
            store=type(store).__name__,
        )
    # Signing is always on, so a secret is always needed in practice.
    if not secrets:
        raise _fail("SessionConfig.secret is required (the cookie is always signed)")
    signer = Signer(secrets)

    serializer = config.serializer if config.serializer is not None else JSONSessionSerializer()
    client_side = bool(getattr(store, "client_side", False))
    max_cookie_bytes = int(getattr(store, "max_bytes", 4096))

    # --- revocation --------------------------------------------------
    if config.revocation_store is not None:
        if config.max_age is None and config.idle_timeout is None:
            raise _fail(
                "revocation requires a finite lifetime so deny-list entries can "
                "self-prune; set max_age or idle_timeout on SessionConfig",
            )
        if not config.user_id_key:
            raise _fail("user_id_key must be a non-empty string when revocation is enabled")

    return ResolvedSessionConfig(
        store=store,
        signer=signer,
        serializer=serializer,
        cookie_name=name,
        max_age=config.max_age,
        idle_timeout=config.idle_timeout,
        rolling=config.rolling,
        path=config.path,
        domain=config.domain,
        secure=config.secure,
        http_only=config.http_only,
        same_site=same_site,
        client_side=client_side,
        max_cookie_bytes=max_cookie_bytes,
        revocation=adapt_revocation_store(config.revocation_store),
        user_id_key=config.user_id_key,
        load_timeout=None if limit is None else float(limit),
        raw=config,
    )

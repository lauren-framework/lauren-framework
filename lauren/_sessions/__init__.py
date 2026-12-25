"""Private session-management runtime.

Public symbols are re-exported through ``lauren.sessions`` (and the
top-level ``lauren`` namespace). This package holds the implementation:
the :class:`Session` object, the pluggable stores, HMAC signing, the
serialiser, the :class:`SessionConfig` + validation, and the
``_SessionEngine`` the factory installs.

The only import the framework runtime needs is :class:`Session` (for
native ``session: Session`` handler injection) and
:func:`configure_sessions` (the factory wiring helper). Nothing here
imports ``lauren._asgi``, so the engine can be referenced from the ASGI
layer without a cycle.
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

from ._session import Session

if TYPE_CHECKING:
    from ._adapters import StoreRevocationStore, StoreSessionStore
    from ._config import ResolvedSessionConfig, SessionConfig, resolve_session_config
    from ._revocation import InMemoryRevocationStore, RevocationStore
    from ._serializer import JSONSessionSerializer, SessionSerializer
    from ._store import InMemorySessionStore, SessionStore, SignedCookieSessionStore

__all__ = [
    "Session",
    "SessionConfig",
    "SessionStore",
    "InMemorySessionStore",
    "SignedCookieSessionStore",
    "SessionSerializer",
    "JSONSessionSerializer",
    "RevocationStore",
    "InMemoryRevocationStore",
    "StoreSessionStore",
    "StoreRevocationStore",
    # internal wiring (not part of the public lauren surface)
    "configure_sessions",
    "resolve_session_config",
    "ResolvedSessionConfig",
]


def configure_sessions(config: SessionConfig, container: Any, *, logger: Any = None) -> type:
    """Validate ``config``, build the engine, register DI providers.

    Returns the ``_SessionEngine`` class token. The caller
    (``LaurenFactory.create``) prepends it to the global-middleware list
    so the engine runs outermost (before routing), and the DI container
    resolves the token to the single engine instance registered here.

    Also binds the resolved store under the :class:`SessionStore` token
    so application services may inject ``store: SessionStore`` directly
    (e.g. an admin endpoint that revokes sessions).

    The store and the revocation store are registered as lifecycle-managed
    singletons, not bare values: their ``@post_construct`` /
    ``@pre_destruct`` (or ``startup()`` / ``aclose()``) hooks run at
    ``app.startup()`` / ``app.shutdown()`` — and so do the hooks of the
    backend a store adapter wraps. Each object's hooks run once even when
    the same backend also serves as a ``StoresModule`` store.
    """
    from .._di.custom import use_value
    from .._stores._lifecycle import adopt_store_lifecycle
    from ._config import resolve_session_config
    from ._engine import _SessionEngine
    from ._revocation import RevocationStore
    from ._store import SessionStore

    resolved = resolve_session_config(config)
    engine = _SessionEngine(resolved, logger=logger)

    existing = {p.cls for p in container.all_providers()}
    container.register_custom(use_value(provide=_SessionEngine, value=engine), owning_module=None)
    if SessionStore not in existing:
        container.register_instance(SessionStore, resolved.store)
    adopt_store_lifecycle(container, resolved.store)
    # Expose the revocation store for injection so an app can offer a
    # "log out everywhere" endpoint (revoke_user) or inspect the deny-list.
    if resolved.revocation is not None:
        if RevocationStore not in existing:
            container.register_instance(RevocationStore, resolved.revocation)
        adopt_store_lifecycle(container, resolved.revocation)
    return _SessionEngine


#: Public name -> submodule that defines it. The ASGI layer needs :class:`Session` for every
#: app; the engine, the stores and the signer are for apps that enable sessions.
_LAZY: dict[str, str] = {
    "InMemoryRevocationStore": "_revocation",
    "InMemorySessionStore": "_store",
    "JSONSessionSerializer": "_serializer",
    "ResolvedSessionConfig": "_config",
    "RevocationStore": "_revocation",
    "SessionConfig": "_config",
    "SessionSerializer": "_serializer",
    "SessionStore": "_store",
    "SignedCookieSessionStore": "_store",
    "StoreRevocationStore": "_adapters",
    "StoreSessionStore": "_adapters",
    "resolve_session_config": "_config",
}


def __getattr__(name: str) -> Any:
    submodule = _LAZY.get(name)
    if submodule is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(importlib.import_module(f"{__name__}.{submodule}"), name)
    globals()[name] = value
    return value

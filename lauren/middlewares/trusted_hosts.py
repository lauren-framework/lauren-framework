"""Trusted-hosts middleware.

Rejects requests whose host is not in an allow-list. That stops Host header attacks:
cache poisoning, poisoned password-reset links, requests for another virtual host.

The allow-list accepts:

* exact hosts: ``"example.com"`` (any port);
* subdomains at any depth: ``"*.example.com"``, which does **not** match
  ``"example.com"`` itself;
* ``"*"``: every host. This turns the check off, and warns.

Matching ignores case, the port and a trailing dot. When a proxy trusted through
``ProxyConfig`` forwards a host, that one is checked, because it is what
``request.host`` and generated URLs use.

Lauren runs middlewares for HTTP only: WebSocket handshakes are not checked.
"""

from __future__ import annotations

import warnings
from collections.abc import Iterable
from typing import Any

from ..decorators import middleware
from ..types import CallNext, Request, Response

from ._support import (
    MiddlewareOptionError,
    as_tuple,
    client_authority,
    error_response,
    path_and_query,
)

_WILDCARD_WARNING = (
    "trusted_hosts(allowed_hosts=['*']) disables Host header validation entirely: every "
    "hostname is accepted. Specify explicit hosts for production deployments."
)


def _matches(host: str, pattern: str) -> bool:
    if pattern == "*":
        return True
    if pattern.startswith("*."):
        return host.endswith(pattern[1:]) and len(host) > len(pattern) - 1
    return host == pattern


def _build(allowed: tuple[str, ...], www_redirect: bool, **namespace: Any) -> type[Any]:
    patterns = tuple(p.lower().rstrip(".") for p in allowed)

    def is_allowed(host: str) -> bool:
        return any(_matches(host, pattern) for pattern in patterns)

    async def dispatch(self: Any, request: Request, call_next: CallNext) -> Response:
        if not request.headers.get("host"):
            return error_response(400, "missing_host_header", "Host header is required")
        authority = client_authority(request)
        if authority is None:
            return error_response(400, "untrusted_host", "Host header is not valid")
        host, port = authority

        if www_redirect and host.startswith("www."):
            bare = host[4:]
            if is_allowed(bare):
                netloc = bare if port is None else f"{bare}:{port}"
                return Response.redirect(f"//{netloc}{path_and_query(request)}", status=301)

        if not is_allowed(host):
            return error_response(400, "untrusted_host", "Host is not in the allow-list", {"host": host})
        return await call_next(request)

    cls = type(
        "ConfiguredTrustedHostsMiddleware",
        (),
        {
            "dispatch": dispatch,
            "__doc__": "Trusted-hosts middleware configured by lauren.middlewares.trusted_hosts().",
            "_trusted_hosts_config": {
                "allowed_hosts": allowed,
                "www_redirect": www_redirect,
            },
            **namespace,
        },
    )
    return middleware()(cls)


def trusted_hosts(
    *,
    allowed_hosts: str | Iterable[str],
    www_redirect: bool = False,
) -> type[Any]:
    """Build a configured trusted-hosts middleware class.

    Parameters
    ----------
    allowed_hosts:
        Host patterns; see the module documentation. They must not contain a scheme,
        port or path. ``"*"`` accepts everything and emits a :class:`UserWarning`.
    www_redirect:
        Redirect ``www.<host>`` to ``<host>`` (301) when the latter is allowed.
    """
    allowed = as_tuple(allowed_hosts)
    if not allowed:
        raise MiddlewareOptionError("trusted_hosts requires at least one allowed host pattern")
    for pattern in allowed:
        name = pattern.removeprefix("*.")
        port = ":" in name and not (name.startswith("[") and name.endswith("]"))
        if not name or port or "/" in name or ("*" in name and pattern != "*"):
            raise MiddlewareOptionError(
                f"trusted_hosts.allowed_hosts: {pattern!r} can never match. Use a host "
                "('example.com', '[::1]') or a subdomain wildcard ('*.example.com'), without "
                "a scheme, port or path."
            )
    if "*" in allowed:
        warnings.warn(_WILDCARD_WARNING, UserWarning, stacklevel=2)
    return _build(allowed, bool(www_redirect))


def _warn_on_use(self: Any) -> None:
    warnings.warn(_WILDCARD_WARNING, UserWarning, stacklevel=2)


# Default-configured class. It has no hosts to check, so it accepts everything. Defining
# it must not warn everyone who imports the package, so it warns when it is instantiated.
TrustedHostsMiddleware = _build(("*",), www_redirect=False, __init__=_warn_on_use)
TrustedHostsMiddleware.__name__ = "TrustedHostsMiddleware"
TrustedHostsMiddleware.__qualname__ = "TrustedHostsMiddleware"
TrustedHostsMiddleware.__doc__ = (
    "Trusted-hosts middleware with allowed_hosts=['*']. WARNING: it accepts any hostname "
    "and provides NO protection. Use trusted_hosts(allowed_hosts=['example.com']) in production."
)

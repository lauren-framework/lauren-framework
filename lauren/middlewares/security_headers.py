"""Security-headers middleware.

Adds the standard OWASP-recommended response headers that protect
browsers against a range of attacks (clickjacking, MIME sniffing,
mixed content, info leakage via the ``Referer`` header, untrusted
resources via CSP, etc.).

Each header can be customised or disabled (set to ``None``) — but the
defaults are deliberately strict so the middleware delivers value out
of the box on a fresh app without any tuning.

Defaults
--------

* ``Strict-Transport-Security: max-age=31536000; includeSubDomains``
* ``X-Content-Type-Options: nosniff``
* ``X-Frame-Options: DENY``
* ``Referrer-Policy: strict-origin-when-cross-origin``
* ``Permissions-Policy: camera=(), microphone=(), geolocation=()``
* ``Cross-Origin-Opener-Policy: same-origin``
* ``Cross-Origin-Resource-Policy: same-origin``
* (CSP is **not** set by default — apps tend to need a custom policy.)

Pass ``hsts=None`` (etc.) to disable any individual header. Pass a
custom string to override.
"""

from __future__ import annotations

import re
from typing import Any

from ..decorators import middleware
from ..exceptions import MiddlewareOptionError
from ..types import CallNext, Request, Response

_HEADER_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")


_DEFAULTS = {
    "strict-transport-security": "max-age=31536000; includeSubDomains",
    "x-content-type-options": "nosniff",
    "x-frame-options": "DENY",
    "referrer-policy": "strict-origin-when-cross-origin",
    "permissions-policy": "camera=(), microphone=(), geolocation=()",
    "cross-origin-opener-policy": "same-origin",
    "cross-origin-resource-policy": "same-origin",
}


def security_headers(
    *,
    hsts: str | None = _DEFAULTS["strict-transport-security"],
    content_type_options: str | None = _DEFAULTS["x-content-type-options"],
    frame_options: str | None = _DEFAULTS["x-frame-options"],
    referrer_policy: str | None = _DEFAULTS["referrer-policy"],
    permissions_policy: str | None = _DEFAULTS["permissions-policy"],
    coop: str | None = _DEFAULTS["cross-origin-opener-policy"],
    corp: str | None = _DEFAULTS["cross-origin-resource-policy"],
    csp: str | None = None,
    extra: dict[str, str] | None = None,
) -> type[Any]:
    """Build a configured security-headers middleware class.

    Examples
    --------

    Default (sensible-strict)::

        use_middlewares(security_headers())

    Strict CSP for a SPA backend::

        use_middlewares(
            security_headers(
                csp="default-src 'self'; script-src 'self'; object-src 'none'; "
                "frame-ancestors 'none'; base-uri 'self'",
            )
        )

    Disable HSTS for an internal-only HTTP service::

        use_middlewares(security_headers(hsts=None))
    """

    headers: dict[str, str] = {}
    if hsts is not None:
        headers["strict-transport-security"] = hsts
    if content_type_options is not None:
        headers["x-content-type-options"] = content_type_options
    if frame_options is not None:
        headers["x-frame-options"] = frame_options
    if referrer_policy is not None:
        headers["referrer-policy"] = referrer_policy
    if permissions_policy is not None:
        headers["permissions-policy"] = permissions_policy
    if coop is not None:
        headers["cross-origin-opener-policy"] = coop
    if corp is not None:
        headers["cross-origin-resource-policy"] = corp
    if csp is not None:
        headers["content-security-policy"] = csp
    if extra:
        # Lower-case the keys to match the rest of the dict.
        for k, v in extra.items():
            headers[k.lower()] = v
    for name, value in headers.items():
        # Caught here, or every response would fail to be sent.
        if not _HEADER_NAME.fullmatch(name):
            raise MiddlewareOptionError(f"security_headers: invalid header name {name!r}")
        if not (value.isascii() and value.isprintable()):
            raise MiddlewareOptionError(
                f"security_headers: the {name} value must be printable ASCII on one line"
            )

    async def dispatch(self: Any, request: Request, call_next: CallNext) -> Response:
        response = await call_next(request)
        # A handler that set one of these itself had a reason to.
        missing = {n: v for n, v in headers.items() if not response.headers.get(n)}
        return response.with_headers(missing) if missing else response

    cls = type(
        "ConfiguredSecurityHeadersMiddleware",
        (),
        {
            "dispatch": dispatch,
            "__doc__": "Security-headers middleware built by lauren.middlewares.security_headers().",
            "_security_config": dict(headers),
        },
    )
    return middleware()(cls)


# Default-configured class.
SecurityHeadersMiddleware = security_headers()
SecurityHeadersMiddleware.__name__ = "SecurityHeadersMiddleware"
SecurityHeadersMiddleware.__qualname__ = "SecurityHeadersMiddleware"

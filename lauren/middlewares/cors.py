"""Cross-Origin Resource Sharing (CORS) middleware.

Preflights (``OPTIONS`` with ``Origin`` and ``Access-Control-Request-Method``) from an
allowed origin are answered directly with a ``204``. Every other request continues down
the chain, and the response gets the CORS headers when the origin is allowed.

An origin that is not allowed gets no CORS headers, so the browser hides the response.
CORS is not access control: the request itself still runs.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

from ..decorators import middleware
from ..exceptions import MiddlewareOptionError
from ..types import CallNext, Request, Response
from ._support import as_tuple, with_vary

_ALL = "*"

_DEFAULT_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD")


def _normalize_origin(origin: str) -> str:
    """Browsers send ``scheme://host[:port]`` in lower case, without a trailing slash."""
    return origin.strip().rstrip("/").lower()


def cors(
    *,
    allow_origins: str | Iterable[str] | None = None,
    allow_origin_regex: str | None = None,
    allow_methods: str | Iterable[str] = _DEFAULT_METHODS,
    allow_headers: str | Iterable[str] = (_ALL,),
    allow_credentials: bool = False,
    expose_headers: str | Iterable[str] = (),
    max_age: int = 600,
) -> type[Any]:
    r"""Build a configured CORS middleware class.

    Parameters
    ----------
    allow_origins:
        Exact origins (``"https://example.com"``), or ``"*"`` for every origin. Left
        out, it means ``"*"``, unless ``allow_origin_regex`` is given: then only the
        pattern decides.
    allow_origin_regex:
        Pattern the whole origin must match, in addition to ``allow_origins``.
    allow_methods:
        Methods a preflight may ask for; ``"*"`` allows any method.
    allow_headers:
        Request headers a preflight may ask for; ``"*"`` allows any header except
        ``Authorization``, which browsers only accept by name.
    allow_credentials:
        Allow cookies and ``Authorization``. It cannot be combined with
        ``allow_origins="*"``. Wildcard methods and headers are answered with the
        values the browser asked for, because ``*`` is not a wildcard with credentials.
    expose_headers:
        Response headers scripts may read.
    max_age:
        How long, in seconds, a browser may cache a preflight answer.

    Examples
    --------
    Subdomains, through a pattern::

        cors(allow_origin_regex=r"https://[a-z0-9-]+\.example\.com")

    Authenticated cross-origin requests::

        cors(
            allow_origins=["https://app.example.com"],
            allow_credentials=True,
            allow_headers=["authorization", "content-type"],
            expose_headers=["x-request-id"],
        )
    """
    if allow_origins is None:
        allow_origins = () if allow_origin_regex else (_ALL,)
    origins = tuple(_normalize_origin(o) for o in as_tuple(allow_origins))
    pattern = re.compile(allow_origin_regex) if allow_origin_regex else None
    methods = tuple(m.upper() for m in as_tuple(allow_methods))
    headers = as_tuple(allow_headers)
    credentials = bool(allow_credentials)
    exposed = as_tuple(expose_headers)
    age = int(max_age)

    any_origin = _ALL in origins
    if credentials and any_origin:
        raise MiddlewareOptionError(
            "CORS configuration error: allow_credentials=True is incompatible with "
            "allow_origins=['*']. Specify explicit origins or use allow_origin_regex."
        )
    any_method = _ALL in methods
    any_header = _ALL in headers

    def origin_allowed(origin: str) -> bool:
        return (
            any_origin or origin in origins or (pattern is not None and pattern.fullmatch(origin) is not None)
        )

    def preflight(request: Request, origin: str) -> Response:
        requested_method = request.headers.get("access-control-request-method", "")
        response = with_vary(
            Response.empty(204),
            "Origin",
            "Access-Control-Request-Method",
            "Access-Control-Request-Headers",
        )
        if not any_method and requested_method.upper() not in methods:
            # Fail closed: without CORS headers the browser rejects the request.
            return response

        answer = {
            "access-control-allow-origin": _ALL if any_origin else origin,
            "access-control-allow-methods": requested_method if any_method else ", ".join(methods),
            "access-control-max-age": str(age),
        }
        if credentials:
            answer["access-control-allow-credentials"] = "true"
        if not any_header:
            allowed = ", ".join(headers)
        elif credentials:
            allowed = request.headers.get("access-control-request-headers", "")
        else:
            allowed = _ALL
        if allowed:
            answer["access-control-allow-headers"] = allowed
        return response.with_headers(answer)

    async def dispatch(self: Any, request: Request, call_next: CallNext) -> Response:
        origin = request.headers.get("origin")
        if not origin or not origin_allowed(origin):
            response = await call_next(request)
            # The headers depend on the origin even when there is nothing to add for this
            # one: a cache must not serve this copy to an origin that is allowed.
            return response if any_origin else with_vary(response, "Origin")

        if request.method == "OPTIONS" and "access-control-request-method" in request.headers:
            return preflight(request, origin)

        response = with_vary(await call_next(request), "Origin")
        answer = {"access-control-allow-origin": _ALL if any_origin else origin}
        if credentials:
            answer["access-control-allow-credentials"] = "true"
        if exposed:
            answer["access-control-expose-headers"] = ", ".join(exposed)
        return response.with_headers(answer)

    cls = type(
        "ConfiguredCorsMiddleware",
        (),
        {
            "dispatch": dispatch,
            "__doc__": "CORS middleware configured by lauren.middlewares.cors().",
            # Snapshot the config on the class for introspection / debugging.
            "_cors_config": {
                "allow_origins": origins,
                "allow_origin_regex": pattern,
                "allow_methods": methods,
                "allow_headers": headers,
                "allow_credentials": credentials,
                "expose_headers": exposed,
                "max_age": age,
            },
        },
    )
    return middleware()(cls)


# A ready-to-use default-config class for users who don't need to tune anything.
CorsMiddleware = cors()
CorsMiddleware.__name__ = "CorsMiddleware"
CorsMiddleware.__qualname__ = "CorsMiddleware"

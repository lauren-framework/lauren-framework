"""Helpers shared by the middleware modules (private)."""

from __future__ import annotations

import inspect
from collections.abc import Iterable
from typing import Any
from urllib.parse import urlsplit

from .._context import RequestContext, current_context
from .._urls._url import DEFAULT_PORTS, encode_non_ascii, parse_authority
from ..exceptions import HTTPError, MiddlewareOptionError
from ..types import Request, Response


def as_tuple(value: str | Iterable[str]) -> tuple[str, ...]:
    """Return the strings as a tuple; a bare string is one entry, not its characters."""
    return (value,) if isinstance(value, str) else tuple(value)


def reject_async(option: str, hook: Any) -> None:
    """Fail at configuration time when a hook that is never awaited is a coroutine function."""
    if inspect.iscoroutinefunction(hook) or inspect.iscoroutinefunction(type(hook).__call__):
        raise MiddlewareOptionError(f"{option} must be a regular function, not an async one")


def error_response(status: int, code: str, message: str, detail: dict[str, Any] | None = None) -> Response:
    """Build the error a middleware answers with, in the app's ``error_format``.

    It is returned, not raised: an exception that leaves a middleware is rendered outside
    all of them, so the response would miss the headers of the outer ones (CORS, request
    id). Exception handlers therefore do not see it.
    """
    error = HTTPError(message, detail=detail, status_code=status, code=code)
    context = current_context()
    render = context._obs.render_error if context is not None else None
    if render is None:  # ``dispatch`` called outside an application
        return Response.json(error.to_payload(), status=status)
    response: Response = render(error, context.path if context is not None else "")
    return response


def serving_context() -> RequestContext | None:
    """The context of the HTTP request Lauren is serving, which it will finish exactly once.

    ``None`` when ``dispatch`` runs outside ``LaurenApp.__call__``. A context the
    application derived from the request's is followed back to it.
    """
    context = current_context()
    while context is not None and (context._token is None or context._finished):
        context = context.parent
    return context


def with_vary(response: Response, *names: str) -> Response:
    """Add names to ``Vary``, keeping every existing value (also from repeated headers)."""
    current = [
        part.strip() for value in response.headers.getall("vary") for part in value.split(",") if part.strip()
    ]
    seen = {part.lower() for part in current}
    missing = [name for name in names if name.lower() not in seen]
    if "*" in seen or not missing:
        return response
    return response.with_header("vary", ", ".join([*current, *missing]))


def client_authority(request: Request) -> tuple[str, int | None] | None:
    """The ``(host, port)`` the client addressed, or ``None`` when it is malformed.

    A proxy trusted through ``ProxyConfig`` may have supplied it; otherwise it is the
    ``Host`` header. ``request.host`` is not enough here: it falls back to the server's own
    address when the header is invalid, which says nothing about the client. The port is
    ``None`` when it is the scheme's default.
    """
    value = request._authority_value or request.headers.get("host") or ""
    parsed = parse_authority(value.strip())
    if parsed is None:
        return None
    host, port = parsed
    return host.lower().rstrip("."), None if port == DEFAULT_PORTS.get(request.scheme) else port


def path_and_query(request: Request) -> str:
    """The public, percent-encoded path (with ``root_path``) and query of the request."""
    parts = urlsplit(request.full_url)
    path = parts.path if parts.path.startswith("/") else "/"
    # The query holds the bytes of the request as latin-1.
    return f"{path}?{encode_non_ascii(parts.query, 'latin-1')}" if parts.query else path

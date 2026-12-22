"""Request body-size limit middleware.

Two checks enforce the limit:

* a declared ``Content-Length`` above it is answered with ``413`` before a single body
  byte is read;
* the bytes that actually arrive are counted while the application reads them, so a
  chunked, HTTP/2 or otherwise undeclared body cannot get around the limit. Nothing is
  buffered: a streaming handler still streams, and a request whose body is never read
  costs nothing.

Lauren's own ``max_body_size`` (1 MiB unless configured) still applies: the smaller of the
two limits wins.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable
from typing import Any

from ..decorators import middleware
from ..types import CallNext, Request, Response
from ..exceptions import RequestBodyTooLarge

from ._support import MiddlewareOptionError, as_tuple, error_response


class _LimitExceeded(RequestBodyTooLarge):
    """Raised by the counting ``receive``; a route renders it as Lauren's own 413."""


def _counting_receive(
    receive: Callable[[], Awaitable[dict[str, Any]]], limit: int
) -> Callable[[], Awaitable[dict[str, Any]]]:
    """Wrap an ASGI ``receive`` so that reading more than ``limit`` body bytes raises."""
    total = 0

    async def counted() -> dict[str, Any]:
        nonlocal total
        message = await receive()
        if message["type"] == "http.request":
            total += len(message.get("body") or b"")
            if total > limit:
                raise _LimitExceeded(
                    f"request body exceeds maximum of {limit} bytes", detail={"limit": limit}
                )
        return message

    return counted


def body_size_limit(
    *,
    max_bytes: int,
    methods_with_body: str | Iterable[str] = ("POST", "PUT", "PATCH"),
) -> type[Any]:
    """Build a configured body-size-limit middleware class.

    Parameters
    ----------
    max_bytes:
        Maximum permitted body size, in bytes.
    methods_with_body:
        Methods whose bodies are limited. Every other method passes through
        (Lauren's ``max_body_size`` still bounds it).
    """
    if max_bytes < 1:
        raise MiddlewareOptionError("body_size_limit.max_bytes must be ≥ 1")
    limit = int(max_bytes)
    methods = tuple(m.upper() for m in as_tuple(methods_with_body))

    def too_large(declared: int | None = None) -> Response:
        detail = {"limit": limit}
        if declared is not None:
            detail["declared"] = declared
        return error_response(
            413,
            "request_body_too_large",
            f"request body exceeds maximum of {limit} bytes",
            detail,
        )

    async def dispatch(self: Any, request: Request, call_next: CallNext) -> Response:
        if request.method.upper() not in methods:
            return await call_next(request)

        header = request.headers.get("content-length")
        if header is not None:
            header = header.strip()
            # int() alone would also accept "-1", "+5", "1_000" and non-ASCII digits.
            if not (header.isascii() and header.isdigit()):
                return error_response(
                    400,
                    "invalid_content_length",
                    "Content-Length header is not a valid integer",
                )
            digits = header.lstrip("0") or "0"
            # Python refuses to convert very long digit strings; they are too large anyway.
            if len(digits) > 18:
                return too_large()
            if int(digits) > limit:
                return too_large(int(digits))

        # body(), stream() and ByteStream all read through ``_receive``. Lowering the
        # request's own ``max_body_size`` would not do: the route's replaces it later.
        try:
            if request._body is not None:  # a middleware further out read it already
                if len(request._body) > limit:
                    return too_large()
            else:
                request._receive = _counting_receive(request._receive, limit)
            return await call_next(request)
        except _LimitExceeded:
            # Raised by a middleware further in that read the body. (Inside a route,
            # Lauren has already turned the error into a 413 response.)
            return too_large()

    cls = type(
        "ConfiguredBodySizeLimitMiddleware",
        (),
        {
            "dispatch": dispatch,
            "__doc__": "Body-size-limit middleware built by lauren.middlewares.body_size_limit().",
            "_body_size_config": {"max_bytes": limit, "methods": methods},
        },
    )
    return middleware()(cls)


# Default-configured class: 1 MiB cap.
BodySizeLimitMiddleware = body_size_limit(max_bytes=1024 * 1024)
BodySizeLimitMiddleware.__name__ = "BodySizeLimitMiddleware"
BodySizeLimitMiddleware.__qualname__ = "BodySizeLimitMiddleware"

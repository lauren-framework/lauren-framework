"""GZip response compression middleware.

A buffered response is compressed when its media type is compressible, it has at least
``minimum_size`` bytes and the client accepts ``gzip``.

These responses are never touched:

* streams (``Response.stream``, SSE, ``Response.file``): compressing them here would
  buffer the whole body. Let a proxy or CDN do it;
* responses that already have a ``Content-Encoding``;
* partial content (``206``) and anything else without a full body;
* responses marked ``Cache-Control: no-transform`` or carrying a body digest.

A compressed response is a different representation, so a strong ``ETag`` becomes a weak
one and ``Accept-Ranges`` is removed. ``If-None-Match`` keeps working. ``If-Match`` needs
a strong tag: send ``Cache-Control: no-transform`` on resources that rely on it.

Compressing a secret together with attacker-chosen input in one response can leak the
secret through its length (BREACH). Do not echo request data next to one.
"""

from __future__ import annotations

import asyncio
import gzip as _gzip
from collections.abc import Iterable
from typing import Any

from ..decorators import middleware
from ..exceptions import MiddlewareOptionError
from ..types import CallNext, Request, Response
from ._support import as_tuple, with_vary

_DEFAULT_COMPRESSIBLE = (
    "text/",
    "application/json",
    "application/javascript",
    "application/xml",
    "application/x-ndjson",
    "image/svg+xml",
)

#: Digests of the bytes as sent; they would no longer match after compression.
_DIGEST_HEADERS = ("content-digest", "repr-digest", "digest", "content-md5")

#: From this many bytes on, compression takes milliseconds, so it leaves the event loop.
_OFFLOAD_BYTES = 128 * 1024


def _accepts_gzip(request: Request) -> bool:
    """Whether ``Accept-Encoding`` allows gzip and does not prefer the identity coding."""
    weights: dict[str, float] = {}
    for item in ",".join(request.headers.getall("accept-encoding")).split(","):
        coding, *params = (part.strip().lower() for part in item.split(";"))
        weight = 1.0
        for param in params:
            name, _, value = param.partition("=")
            if name.strip() == "q":
                try:
                    weight = float(value)
                except ValueError:
                    weight = 0.0
        weights[coding] = weight
    accepted = weights.get("gzip", weights.get("x-gzip", weights.get("*", 0.0)))
    return accepted > 0 and accepted >= weights.get("identity", 0.0)


def _weaken_etag(response: Response) -> Response:
    tag = response.headers.get("etag")
    if tag and not tag.startswith("W/"):
        return response.with_header("etag", f"W/{tag}")
    return response


def gzip(
    *,
    minimum_size: int = 500,
    compresslevel: int = 6,
    compressible_types: str | Iterable[str] = _DEFAULT_COMPRESSIBLE,
) -> type[Any]:
    """Build a configured GZip compression middleware class.

    Parameters
    ----------
    minimum_size:
        Leave bodies smaller than this many bytes alone; compression usually makes
        very small bodies larger.
    compresslevel:
        ``zlib`` compression level, 1 (fast) to 9 (small).
    compressible_types:
        Prefixes of the media types to compress.
    """
    if minimum_size < 0:
        raise MiddlewareOptionError("gzip.minimum_size must be ≥ 0")
    if not 1 <= compresslevel <= 9:
        raise MiddlewareOptionError("gzip.compresslevel must be in 1..9")

    threshold = int(minimum_size)
    level = int(compresslevel)
    types = tuple(t.lower() for t in as_tuple(compressible_types))

    def is_candidate(response: Response) -> bool:
        """Whether some client would get this response compressed."""
        headers = response.headers
        return (
            response.stream_body is None
            and len(response.body) >= max(threshold, 1)
            and response.status not in (204, 206, 304)
            and not headers.get("content-encoding")
            and not headers.get("content-range")
            and headers.get("content-type", "").lower().startswith(types)
            and "no-transform" not in ",".join(headers.getall("cache-control")).lower()
            and not any(name in headers for name in _DIGEST_HEADERS)
        )

    def compress(body: bytes) -> bytes:
        # A fixed mtime keeps the output identical for identical bodies.
        return _gzip.compress(body, compresslevel=level, mtime=0)

    async def dispatch(self: Any, request: Request, call_next: CallNext) -> Response:
        response = await call_next(request)
        if not is_candidate(response):
            return response

        # The uncompressed copy varies too: caches must keep the two apart.
        response = with_vary(response, "Accept-Encoding")
        if not _accepts_gzip(request):
            return response

        body = response.body
        if len(body) >= _OFFLOAD_BYTES:
            compressed = await asyncio.to_thread(compress, body)
        else:
            compressed = compress(body)
        return (
            _weaken_etag(response)
            .with_body(compressed)
            .with_header("content-encoding", "gzip")
            .with_header("content-length", str(len(compressed)))
            .without_header("accept-ranges")
        )

    cls = type(
        "ConfiguredGZipMiddleware",
        (),
        {
            "dispatch": dispatch,
            "__doc__": "GZip middleware configured by lauren.middlewares.gzip().",
            "_gzip_config": {
                "minimum_size": threshold,
                "compresslevel": level,
                "compressible_types": types,
            },
        },
    )
    return middleware()(cls)


# Default-configured class for users who want zero ceremony.
GZipMiddleware = gzip()
GZipMiddleware.__name__ = "GZipMiddleware"
GZipMiddleware.__qualname__ = "GZipMiddleware"

"""GZip response compression middleware.

A buffered response is compressed when its media type is compressible, it has at least
``minimum_size`` bytes and the client accepts ``gzip``.

These responses are never touched:

* streams (``Response.stream``, SSE, ``Response.file``): compressing them here would
  buffer the whole body. Use ``compression``, which can compress streams;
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
from collections.abc import Iterable
from typing import Any

from .._http._encoding import accepted_codings, choose_coding
from ..decorators import middleware
from ..exceptions import MiddlewareOptionError
from ..types import CallNext, Request, Response
from ._encoding import (
    DEFAULT_COMPRESSIBLE,
    OFFLOAD_BYTES,
    as_encoded,
    gzip_bytes,
    may_compress,
)
from ._support import as_tuple, with_vary


def gzip(
    *,
    minimum_size: int = 500,
    compresslevel: int = 6,
    compressible_types: str | Iterable[str] = DEFAULT_COMPRESSIBLE,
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
        return (
            response.stream_body is None
            and len(response.body) >= max(threshold, 1)
            and may_compress(response, types)
        )

    async def dispatch(self: Any, request: Request, call_next: CallNext) -> Response:
        response = await call_next(request)
        if not is_candidate(response):
            return response

        # The uncompressed copy varies too: caches must keep the two apart.
        response = with_vary(response, "Accept-Encoding")
        if choose_coding(accepted_codings(request.headers.getall("accept-encoding")), ("gzip",)) is None:
            return response

        body = response.body
        if len(body) >= OFFLOAD_BYTES:
            compressed = await asyncio.to_thread(gzip_bytes, body, level)
        else:
            compressed = gzip_bytes(body, level)
        return (
            as_encoded(response, "gzip")
            .with_body(compressed)
            .with_header("content-length", str(len(compressed)))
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

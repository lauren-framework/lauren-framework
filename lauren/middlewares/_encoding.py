"""Content-coding helpers shared by ``gzip`` and ``compression`` (private)."""

from __future__ import annotations

import gzip as _gzip

from ..types import Response

DEFAULT_COMPRESSIBLE = (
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
OFFLOAD_BYTES = 128 * 1024


def may_compress(response: Response, types: tuple[str, ...]) -> bool:
    """Whether the headers and status of a response allow a content coding (its size aside)."""
    headers = response.headers
    return (
        response.status not in (204, 206, 304)
        and not headers.get("content-encoding")
        and not headers.get("content-range")
        and headers.get("content-type", "").lower().startswith(types)
        and not no_transform(response)
        and not any(name in headers for name in _DIGEST_HEADERS)
    )


def no_transform(response: Response) -> bool:
    """Whether ``Cache-Control: no-transform`` forbids changing the response."""
    return "no-transform" in ",".join(response.headers.getall("cache-control")).lower()


def weaken_etag(response: Response) -> Response:
    """Make a strong ``ETag`` weak: the compressed bytes are not the ones it was made for."""
    tag = response.headers.get("etag")
    if tag and not tag.startswith("W/"):
        return response.with_header("etag", f"W/{tag}")
    return response


def as_encoded(response: Response, coding: str) -> Response:
    """The headers of the representation in ``coding``; the caller sets the body and its length."""
    return weaken_etag(response).with_header("content-encoding", coding).without_header("accept-ranges")


def gzip_bytes(body: bytes, level: int) -> bytes:
    """Compress a whole body; a fixed mtime keeps the output identical for identical bodies."""
    return _gzip.compress(body, compresslevel=level, mtime=0)

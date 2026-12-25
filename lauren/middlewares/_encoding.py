"""Content-coding helpers shared by ``gzip``, ``compression`` and ``decompression`` (private)."""

from __future__ import annotations

import gzip as _gzip
import importlib
import sys
from collections.abc import Callable, Iterable, Mapping
from typing import Any, TypeVar

from ..exceptions import MiddlewareOptionError
from ..types import Headers, MutableHeaders, Response
from ._support import as_tuple

_T = TypeVar("_T")

DEFAULT_COMPRESSIBLE = (
    "text/",
    "application/json",
    "application/javascript",
    "application/xml",
    "application/x-ndjson",
    "image/svg+xml",
)

#: Digests of the bytes as sent; they would no longer match after compression.
_DIGEST_HEADERS = frozenset(("content-digest", "repr-digest", "digest", "content-md5"))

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
        and _DIGEST_HEADERS.isdisjoint([name for name, _ in headers.raw()])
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


def encoded_headers(headers: Headers, coding: str, length: int | None) -> MutableHeaders:
    """The headers of the representation in ``coding``, with ``length`` bytes (``None``: not known), in one pass."""
    items: list[tuple[str, str]] = []
    vary: list[str] = []
    for name, value in headers.raw():
        if name == "vary":
            vary += [part.strip() for part in value.split(",") if part.strip()]
        elif name == "etag":
            items.append((name, f"W/{value}" if value and not value.startswith("W/") else value))
        elif name not in ("accept-ranges", "content-encoding", "content-length"):
            items.append((name, value))
    if "*" not in vary and "accept-encoding" not in [part.lower() for part in vary]:
        vary.append("Accept-Encoding")
    items += [("vary", ", ".join(vary)), ("content-encoding", coding)]
    if length is not None:
        items.append(("content-length", str(length)))
    return MutableHeaders._of(items)


def as_encoded(response: Response, coding: str) -> Response:
    """The headers of the representation in ``coding``; the caller sets the body and its length."""
    return weaken_etag(response).with_header("content-encoding", coding).without_header("accept-ranges")


def gzip_bytes(body: bytes, level: int) -> bytes:
    """Compress a whole body; a fixed mtime keeps the output identical for identical bodies."""
    return _gzip.compress(body, compresslevel=level, mtime=0)


def import_zstd() -> Any:
    """The standard library's Zstandard module (Python 3.14) or its backport, with the same API."""
    try:
        return importlib.import_module("compression.zstd")
    except ImportError:
        return importlib.import_module("backports.zstd")


def _missing_library(coding: str) -> str:
    if coding == "br":
        return "the 'brotli' package: install lauren with its [brotli] extra, or add brotli>=1.2"
    if sys.version_info >= (3, 14):
        return "the standard library's compression.zstd, which this Python was built without"
    return (
        "the 'backports.zstd' package on Python 3.13 and older: install lauren with its [zstd] extra, "
        "or add backports.zstd>=1.0"
    )


def load_algorithms(
    option: str, algorithms: str | Iterable[str] | None, loaders: Mapping[str, Callable[[], _T]]
) -> dict[str, _T]:
    """Load the named algorithms in order; ``None`` takes those whose library is installed."""
    names = tuple(loaders) if algorithms is None else as_tuple(algorithms)
    if not names:
        raise MiddlewareOptionError(f"{option} must name at least one algorithm")
    loaded: dict[str, _T] = {}
    for name in names:
        if name not in loaders:
            raise MiddlewareOptionError(
                f"{option}: unknown algorithm {name!r}; use {', '.join(map(repr, loaders))}"
            )
        if name in loaded:
            raise MiddlewareOptionError(f"{option} names {name!r} twice")
        try:
            loaded[name] = loaders[name]()
        except ImportError as exc:
            if algorithms is not None:
                raise MiddlewareOptionError(f"{option}: {name!r} needs {_missing_library(name)}") from exc
    return loaded

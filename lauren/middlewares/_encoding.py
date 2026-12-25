"""Content-coding helpers shared by ``gzip`` and ``compression`` (private)."""

from __future__ import annotations

import gzip as _gzip
from collections.abc import Mapping, Sequence

from ..types import Request, Response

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


def accepted_codings(request: Request) -> dict[str, float]:
    """The ``Accept-Encoding`` weights by lower-cased coding; a malformed weight counts as ``0``."""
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
    if "x-gzip" in weights:  # RFC 9110 §8.4.1.3: the same coding under its old name
        weights.setdefault("gzip", weights["x-gzip"])
    return weights


def choose_coding(weights: Mapping[str, float], offers: Sequence[str]) -> str | None:
    """The offered coding with the highest weight, or ``None`` to send the body as it is.

    ``*`` stands for every coding the client does not name. Equal weights go to the
    earlier offer. ``None`` means that nothing offered is acceptable, or that the client
    names ``identity`` with a higher weight.
    """
    best: str | None = None
    best_weight = 0.0
    for coding in offers:
        weight = weights.get(coding, weights.get("*", 0.0))
        if weight > best_weight:
            best, best_weight = coding, weight
    return best if best_weight >= weights.get("identity", 0.0) else None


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

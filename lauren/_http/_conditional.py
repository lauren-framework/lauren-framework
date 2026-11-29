"""Conditional requests: the pure ``304`` builder and ``evaluate_preconditions``."""

from __future__ import annotations

from typing import Any

from ..types import Headers, Response
from ._validators import evaluate_conditions, parse_http_date, precondition_failed

#: Content headers a ``304`` must not carry (RFC 9110 §15.4.5); every other header stays.
_BODY_HEADERS: frozenset[str] = frozenset(
    {
        "content-type",
        "content-length",
        "content-encoding",
        "content-language",
        "content-range",
        "content-disposition",
        "content-md5",
        "content-digest",
        "transfer-encoding",
        "accept-ranges",
    }
)


def not_modified_response(response: Response | None = None) -> Response:
    """A body-less ``304`` that keeps ``response``'s validators, caching headers and the rest.

    ``ETag``, ``Last-Modified``, ``Cache-Control``, ``Expires``, ``Vary``,
    ``Content-Location`` and ``Date`` survive (RFC 9110 §15.4.5), as does any
    other header the handler or a middleware set; only the headers that
    describe the omitted body are dropped.
    """
    if response is None:
        return Response(b"", status=304)
    kept = [(k, v) for k, v in response.headers.raw() if k not in _BODY_HEADERS]
    return Response(b"", status=304, headers=Headers(kept))


def evaluate_preconditions(method: str, request_headers: Any, response_headers: Any) -> Response | None:
    """Evaluate request preconditions against a response's ``ETag`` / ``Last-Modified``.

    The pure form of the dispatcher's step (RFC 9110 §13.2.2 order): returns
    a ready ``304`` response, raises
    :class:`~lauren.exceptions.PreconditionFailedError` for a ``412``, and
    returns ``None`` when the response should be sent as it is.
    """
    etag = response_headers.get("etag")
    stamp = response_headers.get("last-modified")
    decided = evaluate_conditions(
        method,
        request_headers,
        etag=etag,
        last_modified=parse_http_date(stamp) if stamp else None,
    )
    if decided is None:
        return None
    if decided[0] == 412:
        raise precondition_failed(decided[1])
    response = Response(b"", status=304)
    if etag:
        response = response.with_header("etag", etag)
    if stamp:
        response = response.with_header("last-modified", stamp)
    return response

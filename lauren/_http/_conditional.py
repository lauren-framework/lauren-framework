"""Conditional requests: ``request.preconditions`` and the post-handler 304 / 412 step."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from ..exceptions import PreconditionFailedError
from ..types import Headers, Response
from ._validators import (
    CONDITIONAL_HEADERS,
    format_etag,
    format_http_date,
    parse_http_date,
    evaluate_conditions,
    to_utc_seconds,
)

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


def precondition_failed(header: str) -> PreconditionFailedError:
    """The ``412`` raised when ``header`` (``If-Match`` / ``If-Unmodified-Since`` / ``If-None-Match``) fails."""
    return PreconditionFailedError(
        f"the {header} precondition of the request was not met",
        detail={"precondition": header.lower()},
    )


class Preconditions:
    """The request's conditional headers, read lazily (``request.preconditions``).

    ::

        if not_modified := request.preconditions.check(etag=tag):
            return not_modified            # a ready 304, before the expensive work

    :meth:`check` is the explicit form of what the dispatcher does by itself
    for a ``GET`` / ``HEAD`` response that carries ``ETag`` / ``Last-Modified``.
    It also serves unsafe methods: a failed ``If-Match`` /
    ``If-Unmodified-Since`` (and ``If-None-Match`` on a ``PUT`` that must not
    overwrite) raises :class:`~lauren.exceptions.PreconditionFailedError`.
    """

    __slots__ = ("_headers", "_method")

    def __init__(self, method: str, headers: Any) -> None:
        self._method = method
        self._headers = headers

    @property
    def conditional(self) -> bool:
        """Whether the request carries any of the four conditional headers."""
        return any(name in self._headers for name in CONDITIONAL_HEADERS)

    @property
    def if_match(self) -> str | None:
        """The raw ``If-Match`` value, or ``None``."""
        return self._headers.get("if-match")

    @property
    def if_none_match(self) -> str | None:
        """The raw ``If-None-Match`` value, or ``None``."""
        return self._headers.get("if-none-match")

    @property
    def if_modified_since(self) -> datetime | None:
        """``If-Modified-Since`` as an aware UTC datetime; ``None`` when absent or malformed."""
        raw = self._headers.get("if-modified-since")
        return None if raw is None else parse_http_date(raw)

    @property
    def if_unmodified_since(self) -> datetime | None:
        """``If-Unmodified-Since`` as an aware UTC datetime; ``None`` when absent or malformed."""
        raw = self._headers.get("if-unmodified-since")
        return None if raw is None else parse_http_date(raw)

    def check(
        self,
        *,
        etag: str | None = None,
        last_modified: datetime | int | float | None = None,
        weak: bool = False,
        exists: bool = True,
    ) -> Response | None:
        """Evaluate the preconditions against the current representation.

        ``etag`` (a bare ``v42``, or a quoted / ``W/`` tag) and
        ``last_modified`` describe what the resource looks like now;
        ``exists=False`` says there is none yet. Returns a ready ``304``
        (validators attached) when a ``GET`` / ``HEAD`` is not modified,
        ``None`` when the request should go on, and raises
        :class:`~lauren.exceptions.PreconditionFailedError` (``412``) when
        ``If-Match`` / ``If-Unmodified-Since`` fail or an unsafe method hits
        ``If-None-Match``.
        """
        tag = None if etag is None else format_etag(etag, weak=weak)
        stamp = None if last_modified is None else to_utc_seconds(last_modified)
        decided = evaluate_conditions(
            self._method, self._headers, etag=tag, last_modified=stamp, exists=exists
        )
        if decided is None:
            return None
        if decided[0] == 412:
            raise precondition_failed(decided[1])
        response = Response(b"", status=304)
        if tag is not None:
            response = response.with_header("etag", tag)
        if stamp is not None:
            response = response.with_header("last-modified", format_http_date(stamp))
        return response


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

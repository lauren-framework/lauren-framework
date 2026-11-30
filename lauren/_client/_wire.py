"""Wire values shared by every transport: :class:`RawRequest`, :class:`RawResponse`, :class:`ApiError`."""

from __future__ import annotations

import json as jsonlib
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable
from urllib.parse import urlencode

__all__ = ["ApiError", "RawRequest", "RawResponse", "SyncTransport", "Transport"]


@dataclass(frozen=True, slots=True)
class RawRequest:
    """One encoded HTTP request, ready for any transport."""

    method: str
    path: str
    """The percent-encoded path, relative to the transport's base URL (``/users/42``)."""

    query: tuple[tuple[str, str], ...] = ()
    """Query pairs in order; a list parameter repeats its key."""

    headers: tuple[tuple[str, str], ...] = ()
    body: bytes = b""
    timeout: float | None = None
    stream: bool = False
    """The response is read incrementally (``StreamingResponse`` / ``EventStream`` routes)."""

    @property
    def target(self) -> str:
        """``path`` plus the query string."""
        return f"{self.path}?{urlencode(self.query)}" if self.query else self.path

    def header(self, name: str) -> str | None:
        """The first header called ``name`` (case-insensitive)."""
        lowered = name.lower()
        return next((value for key, value in self.headers if key.lower() == lowered), None)


class RawResponse:
    """One HTTP response as a transport read it.

    Buffered responses carry ``content``; a streamed one (``RawRequest.stream``)
    yields it through :meth:`aiter_bytes` / :meth:`iter_bytes` and must be closed
    (:meth:`aclose` / :meth:`close`). ``headers`` names are lower-cased.
    """

    __slots__ = ("status", "headers", "_content", "_aiter", "_iter", "_aclose", "_close")

    def __init__(
        self,
        status: int,
        headers: Any = (),
        content: bytes = b"",
        *,
        aiter: AsyncIterator[bytes] | None = None,
        iter: Iterator[bytes] | None = None,
        aclose: Callable[[], Awaitable[Any]] | None = None,
        close: Callable[[], Any] | None = None,
    ) -> None:
        self.status = int(status)
        self.headers: tuple[tuple[str, str], ...] = tuple((str(k).lower(), str(v)) for k, v in headers)
        self._content: bytes | None = None if (aiter is not None or iter is not None) else bytes(content)
        self._aiter = aiter
        self._iter = iter
        self._aclose = aclose
        self._close = close

    # -- headers ---------------------------------------------------------------

    def header(self, name: str, default: str | None = None) -> str | None:
        """The first header called ``name`` (case-insensitive)."""
        lowered = name.lower()
        return next((value for key, value in self.headers if key == lowered), default)

    def headers_all(self, name: str) -> list[str]:
        """Every header called ``name``, in order."""
        lowered = name.lower()
        return [value for key, value in self.headers if key == lowered]

    @property
    def media_type(self) -> str:
        """The ``Content-Type`` without parameters, lower-cased (``""`` when absent)."""
        return (self.header("content-type") or "").split(";", 1)[0].strip().lower()

    # -- body ------------------------------------------------------------------

    @property
    def streamed(self) -> bool:
        """The body has not been read: iterate it, or call :meth:`aread` / :meth:`read`."""
        return self._content is None

    @property
    def content(self) -> bytes:
        """The whole body (``RuntimeError`` for a streamed response that was not read yet)."""
        if self._content is None:
            raise RuntimeError(
                "the response body is streamed: iterate it, or await aread() / call read() first"
            )
        return self._content

    def text(self) -> str:
        """The body decoded as UTF-8 (undecodable bytes are replaced)."""
        return self.content.decode("utf-8", errors="replace")

    def json(self) -> Any:
        """The body parsed as JSON."""
        return jsonlib.loads(self.content)

    async def aread(self) -> bytes:
        """Read a streamed body to the end (a buffered one is returned as is) and close the stream."""
        if self._content is None:
            assert self._aiter is not None
            chunks = [chunk async for chunk in self._aiter]
            self._content = b"".join(chunks)
            await self.aclose()
        return self._content

    def read(self) -> bytes:
        """Synchronous :meth:`aread` for responses from a synchronous transport."""
        if self._content is None:
            assert self._iter is not None
            self._content = b"".join(self._iter)
            self.close()
        return self._content

    def aiter_bytes(self) -> AsyncIterator[bytes]:
        """The body chunks of a streamed response."""
        if self._aiter is None:
            raise RuntimeError("this response was not opened by an asynchronous transport as a stream")
        return self._aiter

    def iter_bytes(self) -> Iterator[bytes]:
        """The body chunks of a streamed response from a synchronous transport."""
        if self._iter is None:
            raise RuntimeError("this response was not opened by a synchronous transport as a stream")
        return self._iter

    async def aclose(self) -> None:
        """Release a streamed response (idempotent)."""
        close, self._aclose = self._aclose, None
        if close is not None:
            await close()

    def close(self) -> None:
        """Release a streamed response of a synchronous transport (idempotent)."""
        close, self._close = self._close, None
        if close is not None:
            close()

    def __repr__(self) -> str:
        return f"RawResponse(status={self.status}, media_type={self.media_type!r})"


@runtime_checkable
class Transport(Protocol):
    """Delivers a :class:`RawRequest` and returns the :class:`RawResponse`.

    Implement it to add retries, signing, another service's ASGI app or a fake;
    ``lauren.client`` ships :class:`~lauren.client.InProcessTransport` and
    :class:`~lauren.client.HttpxTransport`. When ``request.stream`` is true the
    response must expose its body through ``aiter_bytes`` instead of buffering it.
    """

    async def send(self, request: RawRequest) -> RawResponse: ...


@runtime_checkable
class SyncTransport(Protocol):
    """The blocking twin of :class:`Transport`, used by :class:`~lauren.client.SyncApiClient`."""

    def send(self, request: RawRequest) -> RawResponse: ...


class ApiError(Exception):
    """The remote answered with an error this client cannot map to a server error class.

    Deliberately **not** a :class:`~lauren.exceptions.LaurenError`: it says "the
    remote returned something we cannot reconstruct", not a framework condition.
    ``status``, ``code``, ``message`` and ``detail`` mirror
    :meth:`~lauren.exceptions.LaurenError.to_payload`, so handling code reads the
    same either way. The client raises it with ``code="undeclared_status"`` for a
    success status the route does not declare, ``"response_decode_error"`` when the
    body does not fit the declared type (``detail["issues"]`` lists why) and
    ``"http_error"`` for an error response with no recognisable envelope.
    """

    def __init__(
        self,
        status: int,
        code: str,
        message: str = "",
        detail: Mapping[str, Any] | None = None,
        *,
        headers: tuple[tuple[str, str], ...] = (),
    ) -> None:
        super().__init__(f"{status} {code}: {message}" if message else f"{status} {code}")
        self.status = status
        self.code = code
        self.message = message
        self.detail: dict[str, Any] = dict(detail or {})
        self.headers = headers

    def to_payload(self) -> dict[str, Any]:
        """The default ``{"error": {...}}`` envelope this error stands for."""
        return {"error": {"code": self.code, "message": self.message, "detail": self.detail}}

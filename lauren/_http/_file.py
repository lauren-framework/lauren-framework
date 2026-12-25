"""``FileResponse`` — a file on disk delivered with validators, length and byte ranges."""

from __future__ import annotations

import mimetypes
import os
import secrets
from typing import Any, AsyncIterator, Callable, Literal, Sequence

from ..types import Headers, MutableHeaders, Response
from ._cache_control import build_cache_control
from ._ranges import ByteRange, if_range_allows, parse_byte_ranges
from ._validators import format_etag, format_http_date, parse_http_date

EtagSource = bool | Literal["weak"] | Callable[[str, os.stat_result], str]


async def _iter_file(path: str, start: int, length: int, chunk_size: int) -> AsyncIterator[bytes]:
    """Yield ``length`` bytes of ``path`` from ``start`` in ``chunk_size`` pieces (anyio file I/O)."""
    import anyio

    async with await anyio.open_file(path, "rb") as handle:
        if start:
            await handle.seek(start)
        remaining = length
        while remaining > 0:
            chunk = await handle.read(min(chunk_size, remaining))
            if not chunk:
                break
            remaining -= len(chunk)
            yield chunk


class _FileBody:
    """A re-iterable async body that opens the file only when it is iterated.

    ``HEAD``, ``304`` and ``412`` responses never iterate it, so the file is
    never opened; ``aiter`` yields ``length`` bytes from ``start``.
    """

    __slots__ = ("path", "start", "length", "chunk_size")

    def __init__(self, path: str, start: int, length: int, chunk_size: int) -> None:
        self.path = path
        self.start = start
        self.length = length
        self.chunk_size = chunk_size

    def __aiter__(self) -> AsyncIterator[bytes]:
        return _iter_file(self.path, self.start, self.length, self.chunk_size)


class _MultipartBody:
    """The ``multipart/byteranges`` body of several ranges of one file (RFC 9110 §14.6).

    ``length`` is known without reading the file, which is opened once, when
    the body is iterated.
    """

    __slots__ = ("path", "parts", "closing", "length", "chunk_size")

    def __init__(
        self,
        path: str,
        ranges: Sequence[ByteRange],
        *,
        size: int,
        media_type: str | None,
        boundary: str,
        chunk_size: int,
    ) -> None:
        self.path = path
        self.chunk_size = chunk_size
        kind = f"Content-Type: {media_type}\r\n" if media_type else ""
        self.parts: list[tuple[bytes, ByteRange]] = []
        before = ""  # the line break in front of a boundary belongs to the boundary
        for selected in ranges:
            head = (
                f"{before}--{boundary}\r\n{kind}"
                f"Content-Range: bytes {selected.start}-{selected.end}/{size}\r\n\r\n"
            )
            self.parts.append((head.encode("latin-1"), selected))
            before = "\r\n"
        self.closing = f"\r\n--{boundary}--\r\n".encode("latin-1")
        self.length = sum(len(head) + selected.length for head, selected in self.parts) + len(self.closing)

    async def __aiter__(self) -> AsyncIterator[bytes]:
        import anyio

        async with await anyio.open_file(self.path, "rb") as handle:
            for head, selected in self.parts:
                yield head
                await handle.seek(selected.start)
                remaining = selected.length
                while remaining > 0:
                    chunk = await handle.read(min(self.chunk_size, remaining))
                    if not chunk:
                        return  # the file shrank: end short, so that the client sees a broken response
                    remaining -= len(chunk)
                    yield chunk
        yield self.closing


def stat_etag(stat: os.stat_result, *, weak: bool = False) -> str:
    """The stat-based entity-tag of a file: ``"<mtime_ns hex>-<size hex>"``."""
    return format_etag(f"{stat.st_mtime_ns:x}-{stat.st_size:x}", weak=weak)


class FileResponse(Response):
    """A file streamed from disk, built by :meth:`Response.file`.

    It carries ``Content-Length``, a stat-based ``ETag`` and ``Last-Modified``
    and ``Accept-Ranges: bytes``. The body is opened only when the response is
    sent, so a ``304``, a ``412`` or a ``HEAD`` never touches the file. For a
    ``GET`` the dispatcher narrows it to ``206`` / ``416`` according to the
    request's ``Range`` and ``If-Range``; several ranges are sent as
    ``multipart/byteranges``.
    """

    def __init__(
        self,
        path: str | os.PathLike[str],
        *,
        size: int,
        media_type: str | None = None,
        headers: Headers | MutableHeaders | None = None,
        chunk_size: int = 65536,
        accept_ranges: bool = True,
    ) -> None:
        super().__init__(b"", status=200, headers=headers, media_type=media_type)
        self._path = os.path.abspath(os.fspath(path))
        self._size = size
        self._chunk_size = chunk_size
        self._accept_ranges = accept_ranges
        self._stream = _FileBody(self._path, 0, size, chunk_size)
        self._headers.set("content-length", str(size))
        if accept_ranges:
            self._headers.set("accept-ranges", "bytes")

    # -- Construction -------------------------------------------------------

    @classmethod
    def from_stat(
        cls,
        path: str | os.PathLike[str],
        stat: os.stat_result,
        *,
        media_type: str | None = None,
        headers: Headers | MutableHeaders | None = None,
        chunk_size: int = 65536,
        etag: EtagSource = True,
        last_modified: bool = True,
        accept_ranges: bool = True,
        max_age: int | None = None,
    ) -> FileResponse:
        """Build the response for ``path`` from an already-taken ``stat`` (no I/O).

        ``etag`` is ``True`` (strong, from ``st_mtime_ns`` and ``st_size``),
        ``"weak"``, ``False``, or a callable ``(path, stat) -> tag`` for a
        content hash. ``media_type`` is guessed from the extension when
        ``None`` (``application/octet-stream`` when unknown).
        """
        name = os.fspath(path)
        if media_type is None:
            media_type = mimetypes.guess_type(name)[0] or "application/octet-stream"
        response = cls(
            name,
            size=stat.st_size,
            media_type=media_type,
            headers=headers,
            chunk_size=chunk_size,
            accept_ranges=accept_ranges,
        )
        if callable(etag):
            response._headers.set("etag", format_etag(etag(name, stat)))
        elif etag:
            response._headers.set("etag", stat_etag(stat, weak=etag == "weak"))
        if last_modified:
            response._headers.set("last-modified", format_http_date(stat.st_mtime))
        if max_age is not None:
            response._headers.set("cache-control", build_cache_control({"max_age": max_age}))
        return response

    # -- Introspection ------------------------------------------------------

    @property
    def path(self) -> str:
        """The absolute path of the file being served."""
        return self._path

    @property
    def size(self) -> int:
        """The size of the whole file in bytes (the ``206`` slice is narrower)."""
        return self._size

    def pathsend_path(self) -> str | None:
        """The path to hand to ASGI ``http.response.pathsend``, or ``None``.

        Only an unmodified, unranged ``200`` qualifies: a middleware that
        replaced the body or a ``206`` slice must be streamed through Python.
        """
        body = self._stream
        if (
            isinstance(body, _FileBody)
            and self._status == 200
            and body.start == 0
            and body.length == self._size
        ):
            return self._path
        return None

    # -- Builders -----------------------------------------------------------

    def _clone(self, **changes: Any) -> FileResponse:
        new = super()._clone(**changes)
        assert isinstance(new, FileResponse)
        new._path = self._path
        new._size = self._size
        new._chunk_size = self._chunk_size
        new._accept_ranges = self._accept_ranges
        return new

    def negotiate_range(self, request_headers: Any) -> Response:
        """Answer the request's ``Range`` for a ``GET``: ``206``, ``416`` or this response.

        ``If-Range`` (a strong entity-tag or the exact ``Last-Modified``)
        that no longer names this file, an unknown range unit and malformed
        syntax fall back to the full ``200``. So do several ranges that
        :meth:`_multipart` does not serve.
        """
        if not self._accept_ranges:
            return self
        raw = request_headers.get("range")
        if raw is None:
            return self
        condition = request_headers.get("if-range")
        if condition is not None:
            stamp = self._headers.get("last-modified")
            modified = parse_http_date(stamp) if stamp else None
            if not if_range_allows(condition, self._headers.get("etag"), modified):
                return self
        ranges = parse_byte_ranges(raw, self._size)
        if ranges is None:
            return self
        if not ranges:
            unsatisfiable = Response(
                b"", status=416, headers=Headers([("content-range", f"bytes */{self._size}")])
            )
            vary = self._headers.get("vary")
            return unsatisfiable.with_header("vary", vary) if vary else unsatisfiable
        if len(ranges) > 1:
            return self._multipart(ranges)
        chosen = ranges[0]
        headers = MutableHeaders(self._headers.raw())
        headers.set("content-range", f"bytes {chosen.start}-{chosen.end}/{self._size}")
        headers.set("content-length", str(chosen.length))
        return self._clone(
            status=206,
            headers=headers,
            stream=_FileBody(self._path, chosen.start, chosen.length, self._chunk_size),
        )

    def _multipart(self, ranges: Sequence[ByteRange]) -> Response:
        """Several ranges as one ``206``, or this response when that is the better answer.

        That is when the multipart body would not be smaller than the file, and
        for a file with a ``Content-Encoding``: the header would describe the
        multipart body too, and clients would try to decode it as a whole.
        """
        media_type = self._headers.get("content-type")
        if self._headers.get("content-encoding") or (media_type and not media_type.isprintable()):
            return self
        boundary = secrets.token_hex(16)  # random, so that no file can contain it on purpose
        body = _MultipartBody(
            self._path,
            ranges,
            size=self._size,
            media_type=media_type,
            boundary=boundary,
            chunk_size=self._chunk_size,
        )
        if body.length >= self._size:
            return self
        headers = MutableHeaders(self._headers.raw())
        headers.set("content-type", f"multipart/byteranges; boundary={boundary}")
        headers.set("content-length", str(body.length))
        return self._clone(status=206, headers=headers, stream=body)

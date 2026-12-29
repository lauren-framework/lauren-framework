"""``FileResponse`` — a file on disk delivered with validators, length and byte ranges."""

from __future__ import annotations

import mimetypes
import os
import secrets
from typing import Any, Callable, Literal, Sequence

from ..types import Headers, MutableHeaders, Response
from ._cache_control import build_cache_control
from ._file_body import CHUNK_SIZE, FileBody, Piece
from ._ranges import ByteRange, if_range_allows, parse_byte_ranges
from ._validators import format_etag, format_http_date, parse_http_date

#: Headers that describe the file; a ``404`` in its place has none of them.
_FILE_HEADERS = (
    "accept-ranges",
    "cache-control",
    "content-disposition",
    "content-encoding",
    "content-length",
    "content-range",
    "content-type",
    "etag",
    "last-modified",
)

#: What a compressed file is when it is asked for by its own name. The keys are the codings of ``mimetypes``.
_COMPRESSED_TYPES: dict[str, str] = {
    "br": "application/x-brotli",
    "bzip2": "application/x-bzip2",
    "compress": "application/x-compress",
    "gzip": "application/gzip",
    "xz": "application/x-xz",
}

EtagSource = bool | Literal["weak"] | Callable[[str, os.stat_result], str]


def _multipart_pieces(
    ranges: Sequence[ByteRange], *, size: int, media_type: str | None, boundary: str
) -> tuple[list[Piece], int]:
    """The ``multipart/byteranges`` body of several ranges (RFC 9110 §14.6), and its length."""
    kind = f"Content-Type: {media_type}\r\n" if media_type else ""
    pieces: list[Piece] = []
    length = 0
    before = ""  # the line break in front of a boundary belongs to the boundary
    for selected in ranges:
        head = (
            f"{before}--{boundary}\r\n{kind}"
            f"Content-Range: bytes {selected.start}-{selected.end}/{size}\r\n\r\n"
        ).encode("latin-1")
        pieces += head, (selected.start, selected.length)
        length += len(head) + selected.length
        before = "\r\n"
    closing = f"\r\n--{boundary}--\r\n".encode("latin-1")
    pieces.append(closing)
    return pieces, length + len(closing)


def is_svgz(path: str) -> bool:
    return path.lower().endswith(".svgz")


def guess_media_type(path: str) -> str:
    """The media type for the extension of ``path``, which for ``app.js.gz`` is that of a gzip file, not of a script.

    Whoever asks for such a file by name wants it as it is, so it gets no
    ``Content-Encoding`` that a browser would undo. ``.svgz`` is an image format.
    """
    guessed, coding = mimetypes.guess_type(path)
    if is_svgz(path):
        guessed = "image/svg+xml"
    elif coding is not None:
        guessed = _COMPRESSED_TYPES.get(coding)
    return guessed or "application/octet-stream"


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
        chunk_size: int = CHUNK_SIZE,
        accept_ranges: bool = True,
    ) -> None:
        super().__init__(b"", status=200, headers=headers, media_type=media_type)
        self._path = os.path.abspath(os.fspath(path))
        self._size = size
        self._chunk_size = chunk_size
        self._accept_ranges = accept_ranges
        self._mtime_ns: int | None = None
        #: The content, when it is in memory already.
        self._content: bytes | None = None
        #: Where compressed forms of the content are kept (``StoredFile``), when it comes from a cache.
        self._stored: Any = None
        self._stream = self._body_of([(0, size)])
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
        chunk_size: int = CHUNK_SIZE,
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
            media_type = guess_media_type(name)
        response = cls(
            name,
            size=stat.st_size,
            media_type=media_type,
            headers=headers,
            chunk_size=chunk_size,
            accept_ranges=accept_ranges,
        )
        response._mtime_ns = stat.st_mtime_ns
        response._stream = response._body_of([(0, stat.st_size)])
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
        if isinstance(body, FileBody) and self._status == 200 and body.is_whole_file and body.content is None:
            return self._path
        return None

    # -- Sending ------------------------------------------------------------

    def _body_of(self, pieces: Sequence[Piece], *, media_type: str | None = None) -> FileBody:
        return FileBody(
            self._path,
            pieces,
            size=self._size,
            mtime_ns=self._mtime_ns,
            chunk_size=self._chunk_size,
            media_type=media_type,
            content=self._content,
        )

    def _hold(self, content: bytes, stored: Any = None) -> None:
        """Send ``content``, which is that of the file the headers describe, instead of reading the file."""
        self._content = content
        self._stored = stored
        self._stream = self._body_of([(0, self._size)])

    async def _open(self) -> Response:
        """The response to send, with the file open; the caller closes its ``stream_body``.

        The headers were made from an earlier ``stat``. If the file has changed
        since, the current one is sent whole with its own length and
        validators: ignoring ``Range`` is always allowed, while a slice could
        mix two versions. If it is gone, the answer is a ``404``. Any other error
        in opening it or reading its first chunk is raised.
        """
        body = self._stream
        if not isinstance(body, FileBody):  # a middleware replaced it
            return self
        content = body.from_memory()
        if content is not None:
            return self._sent(self._status, self._headers, None, content)
        try:
            opened = await body.open()
        except (FileNotFoundError, NotADirectoryError, IsADirectoryError):  # as ``Response.file`` sees it
            return self._sent(404, self._other_headers(), None)
        if opened.changed is None:
            return self._sent(self._status, self._headers, opened)
        stat = opened.changed
        headers = self._headers_without("content-range", "content-length", "etag", "last-modified")
        headers.set("content-length", str(stat.st_size))
        if body.media_type is not None:
            headers.set("content-type", body.media_type)
        old = f"{body.mtime_ns or 0:x}-{body.size:x}"
        tag = self._headers.get("etag")
        if tag in (format_etag(old), format_etag(old, weak=True)):  # any other tag names the old content
            headers.set("etag", stat_etag(stat, weak=tag.startswith("W/")))
        if "last-modified" in self._headers:
            headers.set("last-modified", format_http_date(stat.st_mtime))
        return self._sent(200 if self._status == 206 else self._status, headers, opened)

    def _other_headers(self) -> MutableHeaders:
        """The headers that do not describe the file."""
        return self._headers_without(*_FILE_HEADERS)

    def _headers_without(self, *names: str) -> MutableHeaders:
        return MutableHeaders._of([(k, v) for k, v in self._headers.raw() if k not in names])

    @staticmethod
    def _sent(status: int, headers: MutableHeaders, stream: Any, content: bytes = b"") -> Response:
        response = Response(content, status=status, stream=stream)
        response._headers = headers
        return response

    # -- Builders -----------------------------------------------------------

    def _clone(self, **changes: Any) -> FileResponse:
        new = super()._clone(**changes)
        assert isinstance(new, FileResponse)
        new._path = self._path
        new._size = self._size
        new._mtime_ns = self._mtime_ns
        new._content = self._content
        new._stored = self._stored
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
        headers = MutableHeaders._of(self._headers.raw())
        headers.set("content-range", f"bytes {chosen.start}-{chosen.end}/{self._size}")
        headers.set("content-length", str(chosen.length))
        return self._clone(
            status=206,
            headers=headers,
            stream=self._body_of([(chosen.start, chosen.length)]),
        )

    def _multipart(self, ranges: Sequence[ByteRange]) -> Response:
        """Several ranges as one ``206``, or this response when that is the better answer.

        That is when the multipart body would not be smaller than the file, and
        for a file with a ``Content-Encoding``: the header would describe the
        multipart body too, and clients would try to decode it as a whole.
        """
        if self._headers.get("content-encoding"):
            return self
        boundary = secrets.token_hex(16)  # random, so that no file can contain it on purpose
        media_type = self._headers.get("content-type")
        pieces, length = _multipart_pieces(ranges, size=self._size, media_type=media_type, boundary=boundary)
        if length >= self._size:
            return self
        headers = MutableHeaders._of(self._headers.raw())
        headers.set("content-type", f"multipart/byteranges; boundary={boundary}")
        headers.set("content-length", str(length))
        return self._clone(status=206, headers=headers, stream=self._body_of(pieces, media_type=media_type))

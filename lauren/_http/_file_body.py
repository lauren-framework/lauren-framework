"""Reading a file for a response: few trips to a worker thread, one open file, always closed."""

from __future__ import annotations

import os
import threading
from typing import Any, AsyncIterator, Callable, Sequence

#: Bytes read per trip to a worker thread, and so held in memory per response.
#: Larger chunks hardly save CPU time any more.
CHUNK_SIZE = 256 * 1024

#: What a body consists of: bytes to send as they are, and ``(start, length)`` slices of the file.
Piece = bytes | tuple[int, int]


class FileChangedError(RuntimeError):
    """The file is not the one the headers of the response describe."""


class FileBody:
    """A re-iterable async body that opens the file only when it is iterated.

    ``HEAD``, ``304`` and ``412`` responses never iterate it, so the file is
    never opened. ``size`` and ``mtime_ns`` (``None``: unknown) are what the
    headers of the response were made from.
    """

    __slots__ = ("path", "pieces", "size", "mtime_ns", "chunk_size", "media_type", "content")

    def __init__(
        self,
        path: str,
        pieces: Sequence[Piece],
        *,
        size: int,
        mtime_ns: int | None,
        chunk_size: int,
        media_type: str | None = None,
        content: bytes | None = None,
    ) -> None:
        self.path = path
        self.pieces = tuple(pieces)
        self.size = size
        self.mtime_ns = mtime_ns
        self.chunk_size = chunk_size
        #: ``Content-Type`` of the whole file, where the response has another one.
        self.media_type = media_type
        #: The content of the whole file, when it is in memory; the file is then never opened.
        self.content = content

    @property
    def is_whole_file(self) -> bool:
        return self.pieces == ((0, self.size),)

    def from_memory(self) -> bytes | None:
        """The whole body, when the content of the file is in memory."""
        content = self.content
        if content is None or self.is_whole_file:
            return content
        return b"".join(p if isinstance(p, bytes) else content[p[0] : p[0] + p[1]] for p in self.pieces)

    async def open(self) -> OpenFile:
        """Open the file, compare it with ``size`` and ``mtime_ns``, and read the first chunk."""
        opened = OpenFile(self)
        await opened.start()
        return opened

    async def __aiter__(self) -> AsyncIterator[bytes]:
        content = self.from_memory()
        if content is not None:
            if content:
                yield content
            return
        opened = await self.open()
        try:
            if opened.changed is not None:
                # Only the dispatcher can still replace the headers.
                raise FileChangedError(f"{self.path} changed after the headers of the response were made")
            async for chunk in opened:
                yield chunk
        finally:
            opened.close()


class OpenFile:
    """The open file of one response: an async iterator over the chunks of its body.

    It is closed by the trip that reads the last byte, so a small file takes one
    trip. :meth:`close` may be called at any time, also while a cancelled
    request's read still runs in its thread; that thread then closes the file.
    """

    __slots__ = ("changed", "_body", "_todo", "_file", "_position", "_ready", "_lock", "_closed")

    def __init__(self, body: FileBody) -> None:
        #: The current ``stat`` when the file is not the one that was described. The
        #: iterator then yields all of the current file.
        self.changed: os.stat_result | None = None
        self._body = body
        self._todo: list[Piece] = list(reversed(body.pieces))
        self._file: Any = None
        self._position = 0
        self._ready: bytes | None = None
        self._lock = threading.Lock()
        self._closed = False

    async def start(self) -> None:
        self._ready = await self._in_thread(self._open)

    def __aiter__(self) -> OpenFile:
        return self

    async def __anext__(self) -> bytes:
        chunk, self._ready = self._ready, None
        if chunk is None and self._todo and not self._closed:
            chunk = await self._in_thread(self._read)
        if not chunk:
            raise StopAsyncIteration
        return chunk

    async def aclose(self) -> None:
        self.close()

    def close(self) -> None:
        self._closed = True
        # Never close a file that a thread reads: its descriptor could be reused under it.
        if self._lock.acquire(blocking=False):
            try:
                if self._file is not None:
                    self._file.close()
            finally:
                self._lock.release()

    # -- In a worker thread ---------------------------------------------------

    async def _in_thread(self, step: Callable[[], bytes]) -> bytes:
        import anyio.to_thread

        try:
            return await anyio.to_thread.run_sync(self._run, step)
        except BaseException:
            self.close()
            raise

    def _run(self, step: Callable[[], bytes]) -> bytes:
        try:
            with self._lock:
                return b"" if self._closed else step()
        finally:
            if self._closed:  # close() came while the lock was held
                self.close()

    def _open(self) -> bytes:
        body = self._body
        self._file = open(body.path, "rb", buffering=0)
        stat = os.fstat(self._file.fileno())
        if stat.st_size != body.size or body.mtime_ns not in (None, stat.st_mtime_ns):
            self.changed = stat
            self._todo = [(0, stat.st_size)]
        return self._read()

    def _read(self) -> bytes:
        """The next chunk, over as many pieces as fit; ``b""`` or a short one when the file has shrunk."""
        room = self._body.chunk_size
        found: list[bytes] = []
        todo = self._todo
        while todo and room > 0:
            piece = todo.pop()
            if isinstance(piece, bytes):
                data = piece[:room]
                if len(data) < len(piece):
                    todo.append(piece[room:])
            else:
                start, length = piece
                if length == 0:
                    continue
                if start != self._position:
                    self._file.seek(start)
                data = self._file.read(min(room, length))
                if not data:
                    todo.clear()  # end short: the client sees that the response is incomplete
                    break
                self._position = start + len(data)
                if len(data) < length:
                    todo.append((start + len(data), length - len(data)))
            found.append(data)
            room -= len(data)
        if not todo:
            self._file.close()
        return found[0] if len(found) == 1 else b"".join(found)

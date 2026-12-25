"""``StaticFileCache``: small static files kept in memory."""

from __future__ import annotations

import os
import threading
import time
from collections import OrderedDict
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Callable, Hashable

from ._http._file import FileResponse

#: Counted for each entry besides its content: the response object, its headers and the key.
_ENTRY_OVERHEAD = 2048

#: File systems round timestamps, some to two seconds. A file that changed this recently could
#: change again without a visible difference, so it is not kept yet.
_SETTLE_SECONDS = 3.0

#: A compressed form is only used if it has at most this share of the size: the uncompressed
#: file keeps its strong ``ETag`` and byte ranges.
_WORTHWHILE = 0.95

#: On average, a file is compressed at most once in this many requests after the cache was filled
#: once. That bounds the CPU time when the cache is too small to keep what was compressed.
_REQUESTS_PER_COMPRESSION = 64

#: The work of handing a file to a worker thread, as bytes to compress.
_COMPRESS_OVERHEAD = 4096

#: Entries of one file: spellings of its path that only the file system knows to be the same
#: (symlinks, upper and lower case) and sets of accepted codings.
_MAX_NAMES = 16

#: Remembered paths without a file, and the longest one: at most about 1 MB.
_MAX_MISSING = 1024
_MAX_MISSING_LENGTH = 256

#: A path and :func:`identity`.
Identity = tuple[str | int, ...]


@dataclass(frozen=True, slots=True)
class StaticFileCache:
    """Limits of the memory cache of one :class:`~lauren.static_files.StaticFilesModule` tree.

    A cached file is sent without touching the disk for up to ``check_interval``
    seconds after it was last looked at. The next request looks again, and reads
    the file only if it changed. So a change, a replacement or a deletion shows
    after ``check_interval`` seconds at most; ``0`` looks on every request.
    """

    #: Memory for file contents, their compressed forms and bookkeeping, per process and tree. What was used
    #: least recently goes first. Paths without a file are remembered on top of this, in about 1 MB at most.
    max_bytes: int = 16 * 1024 * 1024
    #: Larger files are not cached.
    max_file_size: int = 256 * 1024
    #: Longest time in seconds that a change can go unnoticed.
    check_interval: float = 1.0

    def __post_init__(self) -> None:
        for name in ("max_bytes", "max_file_size"):
            value = getattr(self, name)
            if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
                raise ValueError(f"StaticFileCache({name}=...) must be a positive int, got {value!r}")
        interval = self.check_interval
        if (
            not isinstance(interval, (int, float))
            or isinstance(interval, bool)
            or not 0 <= interval < float("inf")
        ):
            raise ValueError(
                f"StaticFileCache(check_interval=...) must be 0 or more seconds, got {interval!r}"
            )


def identity(stat: os.stat_result) -> tuple[int, ...]:
    """What differs when a path leads to another file or to other content."""
    return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)


def read_small_file(path: str, stat: os.stat_result, limit: int) -> tuple[bytes, bool] | None:
    """``(content, may be kept)`` of the file that ``stat`` describes, or ``None`` if it cannot be read as such."""
    if stat.st_size > limit:
        return None
    try:
        with open(path, "rb", buffering=0) as file:
            before = os.fstat(file.fileno())
            if (before.st_size, before.st_mtime_ns) != (stat.st_size, stat.st_mtime_ns):
                return None
            content = bytearray()
            while chunk := file.read(stat.st_size + 1 - len(content)):
                content += chunk
                if len(content) > stat.st_size:
                    return None
            if len(content) != stat.st_size or identity(os.fstat(file.fileno())) != identity(before):
                return None
    except OSError:
        return None  # sending the file reports it
    return bytes(content), time.time() - max(before.st_mtime, before.st_ctime) > _SETTLE_SECONDS


@dataclass(slots=True)
class _Entry:
    """One spelling of a file's path; ``cost`` leaves out the content, which spellings share."""

    response: FileResponse
    identity: Identity
    cost: int
    checked_at: float


@dataclass(slots=True)
class _Compressed:
    #: Empty when compressing the content is not worth it.
    data: bytes
    cost: int


@dataclass(slots=True)
class _Content:
    data: bytes
    #: The entries that send it, oldest first.
    keys: dict[Hashable, None]


class StoredFile:
    """The compressed forms of one cached file. Only ``lauren.middlewares.compression`` asks for them."""

    __slots__ = ("_store", "_identity", "_content")

    def __init__(self, store: FileStore, current: Identity, content: bytes) -> None:
        self._store = store
        self._identity = current
        self._content = content

    def compressed(self, coding: str, level: int) -> bytes | None:
        """The content in ``coding``, ``b""`` to send it as it is, or ``None`` if :meth:`compress` should make it."""
        return self._store.compressed((self._identity, coding, level), len(self._content))

    def compress(self, coding: str, level: int, encode: Callable[[bytes], bytes]) -> bytes:
        """Make and keep what :meth:`compressed` returns. Runs in a worker thread, once for concurrent requests."""
        key = (self._identity, coding, level)
        size = len(self._content)
        with self._store.making(key):
            data = self._store.compressed(key, size)
            if data is None:
                data = encode(self._content)
                if len(data) > size * _WORTHWHILE:
                    data = b""
                self._store.put_compressed(key, data, size)
            return data


class FileStore:
    """The least-recently-used store behind one :class:`StaticFileCache`; safe to use from several threads."""

    def __init__(self, options: StaticFileCache) -> None:
        self.options = options
        self.used = 0
        self._entries: OrderedDict[Hashable, _Entry | _Compressed] = OrderedDict()
        self._contents: dict[Identity, _Content] = {}
        self._missing: OrderedDict[str, float] = OrderedDict()
        self._lock = threading.Lock()
        self._making: dict[Hashable, threading.Lock] = {}
        #: Bytes that may be compressed now: enough to fill the cache once with files and their forms in
        #: three codings, then a share of what is sent.
        self._allowance = self._most_allowed = 2.0 * options.max_bytes

    # -- Files ------------------------------------------------------------------

    def fresh(self, key: Hashable) -> FileResponse | None:
        """The response for ``key`` if its file was looked at within ``check_interval``."""
        with self._lock:
            entry = self._entries.get(key)
            if not isinstance(entry, _Entry) or not self._is_fresh(entry.checked_at):
                return None
            self._entries.move_to_end(key)
            return entry.response

    def confirm(self, key: Hashable, current: Identity | None, looked_at: float) -> FileResponse | None:
        """The response for ``key`` if its file still is ``current``; anything else is dropped.

        ``looked_at`` is when the look at the file began.
        """
        with self._lock:
            entry = self._entries.get(key)
            if not isinstance(entry, _Entry):
                return None
            if entry.identity != current:
                self._drop(key)
                for other in [k for k in self._entries if isinstance(k, tuple) and k[0] == entry.identity]:
                    self._drop(other)  # its compressed forms
                    self._allow(entry.response.size + _COMPRESS_OVERHEAD)
                return None
            entry.checked_at = max(entry.checked_at, looked_at)
            self._entries.move_to_end(key)
            return entry.response

    def content(self, current: Identity) -> bytes | None:
        """The content of the file that is ``current``, if it is held under any path."""
        with self._lock:
            held = self._contents.get(current)
            return None if held is None else held.data

    def put(
        self,
        key: Hashable,
        response: FileResponse,
        content: bytes,
        current: Identity,
        looked_at: float,
        key_size: int,
    ) -> None:
        """Keep ``response``, which nobody else uses yet, and let it send the ``content`` other entries do."""
        cost = key_size + _ENTRY_OVERHEAD
        with self._lock:
            self._drop(key)
            held = self._contents.get(current)
            if cost + len(content) > self.options.max_bytes:
                return
            if held is None:
                held = self._contents[current] = _Content(content, {})
                self.used += len(content)
            elif len(held.keys) >= _MAX_NAMES:
                self._drop(next(iter(held.keys)))
            held.keys[key] = None
            response._hold(held.data, StoredFile(self, current, held.data))
            self._add(key, _Entry(response, current, cost, looked_at))

    # -- Compressed forms ---------------------------------------------------------

    def compressed(self, key: Hashable, size: int) -> bytes | None:
        """See :meth:`StoredFile.compressed`; ``size`` is that of the file.

        A form that does not stay in the cache would be made again and again. So each request
        allows only a share of the work of compressing its file.
        """
        with self._lock:
            self._allow((size + _COMPRESS_OVERHEAD) / _REQUESTS_PER_COMPRESSION)
            entry = self._entries.get(key)
            if isinstance(entry, _Compressed):
                self._entries.move_to_end(key)
                return entry.data
            fits = 2 * (size + _ENTRY_OVERHEAD) <= self.options.max_bytes  # next to the file itself
            return None if fits and self._allowance >= size + _COMPRESS_OVERHEAD else b""

    def put_compressed(self, key: Hashable, data: bytes, size: int) -> None:
        with self._lock:
            self._allowance -= size + _COMPRESS_OVERHEAD
            self._drop(key)
            self._add(key, _Compressed(data, len(data) + _ENTRY_OVERHEAD))

    @contextmanager
    def making(self, key: Hashable) -> Iterator[None]:
        """Let one thread at a time work on ``key``."""
        with self._lock:
            lock = self._making.setdefault(key, threading.Lock())
        try:
            with lock:
                yield
        finally:
            with self._lock:
                self._making.pop(key, None)

    # -- Paths without a file -------------------------------------------------------

    def is_missing(self, relative: str) -> bool:
        """Whether ``relative``, or a directory it goes through, did not exist within ``check_interval``."""
        # ``missing/../file`` is a file; the few such paths are looked up.
        if not self._missing or ".." in relative or "\\" in relative:
            return False
        with self._lock:
            end = relative.find("/")
            while 0 <= end <= _MAX_MISSING_LENGTH:
                looked_at = self._missing.get(relative[:end])
                if looked_at is not None and self._is_fresh(looked_at):
                    return True
                end = relative.find("/", end + 1)
            if len(relative) > _MAX_MISSING_LENGTH:
                return False
            looked_at = self._missing.get(relative)
            return looked_at is not None and self._is_fresh(looked_at)

    def put_missing(self, relative: str, looked_at: float) -> None:
        """Remember that nothing exists at ``relative``. These have room of their own, so they push out no file."""
        if len(relative) > _MAX_MISSING_LENGTH:
            return
        with self._lock:
            self._missing[relative] = looked_at
            self._missing.move_to_end(relative)
            if len(self._missing) > _MAX_MISSING:
                self._missing.popitem(last=False)

    # -- With the lock held -----------------------------------------------------------

    def _is_fresh(self, looked_at: float) -> bool:
        return time.monotonic() - looked_at < self.options.check_interval

    def _allow(self, size: float) -> None:
        self._allowance = min(self._allowance + size, self._most_allowed)

    def _add(self, key: Hashable, entry: _Entry | _Compressed) -> None:
        self._entries[key] = entry
        self.used += entry.cost
        while self.used > self.options.max_bytes:
            self._drop(next(iter(self._entries)))

    def _drop(self, key: Hashable) -> None:
        entry = self._entries.pop(key, None)
        if entry is None:
            return
        self.used -= entry.cost
        if isinstance(entry, _Entry):
            held = self._contents[entry.identity]
            del held.keys[key]
            if not held.keys:
                del self._contents[entry.identity]
                self.used -= len(held.data)

"""``StaticFileCache``: small static files kept in memory."""

from __future__ import annotations

import os
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Hashable

from ._http._file import FileResponse

#: Counted for each entry besides its content: the response object, its headers and the key.
_ENTRY_OVERHEAD = 2048

#: File systems round timestamps, some to two seconds. A file that changed this recently could
#: change again without a visible difference, so it is not kept yet.
_SETTLE_SECONDS = 3.0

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

    #: Memory for file contents and bookkeeping, per process and tree. The files used least recently go first.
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
    response: FileResponse
    identity: Identity
    cost: int
    checked_at: float


class FileStore:
    """The least-recently-used store behind one :class:`StaticFileCache`; safe to use from several threads."""

    def __init__(self, options: StaticFileCache) -> None:
        self.options = options
        self.used = 0
        self._entries: OrderedDict[Hashable, _Entry] = OrderedDict()
        self._lock = threading.Lock()

    def fresh(self, key: Hashable) -> FileResponse | None:
        """The response for ``key`` if its file was looked at within ``check_interval``."""
        with self._lock:
            entry = self._entries.get(key)
            if entry is None or time.monotonic() - entry.checked_at >= self.options.check_interval:
                return None
            self._entries.move_to_end(key)
            return entry.response

    def confirm(self, key: Hashable, current: Identity | None, looked_at: float) -> FileResponse | None:
        """The response for ``key`` if its file still is ``current``; anything else is dropped.

        ``looked_at`` is when the look at the file began.
        """
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            if entry.identity != current:
                self._drop(key)
                return None
            entry.checked_at = max(entry.checked_at, looked_at)
            self._entries.move_to_end(key)
            return entry.response

    def put(
        self, key: Hashable, response: FileResponse, current: Identity, looked_at: float, key_size: int
    ) -> None:
        cost = response.size + key_size + _ENTRY_OVERHEAD
        with self._lock:
            self._drop(key)
            if cost > self.options.max_bytes:
                return
            self._entries[key] = _Entry(response, current, cost, looked_at)
            self.used += cost
            while self.used > self.options.max_bytes:
                self._drop(next(iter(self._entries)))

    def _drop(self, key: Hashable) -> None:
        entry = self._entries.pop(key, None)
        if entry is not None:
            self.used -= entry.cost

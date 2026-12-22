"""File-based backends.

``FileBackend`` writes each record as a JSON line to a configured
file path. ``RotatingFileBackend`` adds size-based rotation with a
configurable number of retained generations — the bare-minimum tier
of "I want logs on disk" most operators reach for before plugging in
a proper aggregator.

Both backends serialise writes through an internal lock so concurrent
emits from multiple threads don't interleave bytes inside a single
line. The lock is per-instance: give each :class:`RotatingFileBackend`
its own path, also across worker processes, because two of them would
rename the file under each other.

``emit`` writes and flushes before it returns, which blocks the event
loop for as long as the disk takes. Wrap the backend in a
:class:`~lauren.logging.QueueBackend` to move that to a thread.
"""

from __future__ import annotations

import os
import threading
from pathlib import Path
from typing import TextIO

from .._render import Warner, dumps, record_payload, safe_str
from . import LogEvent


def _open(path: Path, encoding: str) -> TextIO:
    # ``newline="\n"`` keeps the byte count exact on Windows, and
    # ``backslashreplace`` writes a lone surrogate instead of raising.
    return open(path, "a", encoding=encoding, errors="backslashreplace", newline="\n")


class FileBackend:
    """Append one JSON record per line to a file.

    Args:
        path: Filesystem path. Parent directories are created if
            missing. The file is opened in append mode.
        encoding: Text encoding. Defaults to UTF-8.
        ensure_ascii: When ``True`` (default ``False``), non-ASCII
            characters in the JSON output are escaped — disable for
            human-readable Japanese / emoji output.
    """

    __slots__ = ("_encoding", "_ensure_ascii", "_fp", "_lock", "_path")

    def __init__(
        self,
        path: str | os.PathLike[str],
        *,
        encoding: str = "utf-8",
        ensure_ascii: bool = False,
    ) -> None:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        self._path = p
        self._encoding = encoding
        self._ensure_ascii = bool(ensure_ascii)
        self._lock = threading.Lock()
        # Open eagerly so a misconfigured path fails loudly at boot
        # rather than on the first emit.
        self._fp = _open(p, encoding)

    def emit(self, record: LogEvent) -> None:
        line = dumps(record_payload(record), ensure_ascii=self._ensure_ascii)
        with self._lock:
            if self._fp.closed:
                return  # logged during teardown, after close()
            self._fp.write(line + "\n")
            self._fp.flush()

    def close(self) -> None:
        """Flush and close the file handle. Idempotent."""
        with self._lock:
            if not self._fp.closed:
                self._fp.flush()
                self._fp.close()

    @property
    def path(self) -> Path:
        return self._path


class RotatingFileBackend:
    """Append one JSON record per line, rotating on size threshold.

    On each emit, if writing the new record would push the file past
    ``max_bytes``, the file is rolled: ``log`` becomes ``log.1``,
    ``log.1`` becomes ``log.2``, …, the oldest beyond ``backups`` is
    deleted, and a fresh file is opened.

    Args:
        path: Active log file path.
        max_bytes: Size threshold for rotation. Default 10 MiB.
        backups: Number of historic files to retain. Default 5.
        encoding: Text encoding. Defaults to UTF-8.
    """

    __slots__ = (
        "_backups",
        "_closed",
        "_encoding",
        "_fp",
        "_lock",
        "_max_bytes",
        "_path",
        "_size",
        "_warner",
    )

    def __init__(
        self,
        path: str | os.PathLike[str],
        *,
        max_bytes: int = 10 * 1024 * 1024,
        backups: int = 5,
        encoding: str = "utf-8",
    ) -> None:
        if max_bytes < 1:
            raise ValueError("RotatingFileBackend.max_bytes must be >= 1")
        if backups < 0:
            raise ValueError("RotatingFileBackend.backups must be >= 0")
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        self._path = p
        self._max_bytes = int(max_bytes)
        self._backups = int(backups)
        self._encoding = encoding
        self._lock = threading.Lock()
        self._closed = False
        self._warner = Warner()
        self._open_locked()

    def _open_locked(self) -> None:
        self._fp = _open(self._path, self._encoding)
        # Tracked in memory so that emit() does not stat the file every time;
        # an existing file counts towards the threshold.
        self._size = os.fstat(self._fp.fileno()).st_size

    def emit(self, record: LogEvent) -> None:
        line = dumps(record_payload(record)) + "\n"
        size = len(line.encode(self._encoding, "backslashreplace"))
        with self._lock:
            if self._closed:
                return  # logged during teardown, after close()
            if self._fp.closed:
                # An earlier rotation could not reopen the file: try again.
                self._open_locked()
            if self._size + size > self._max_bytes and self._size > 0:
                self._rotate_locked()
            self._fp.write(line)
            self._fp.flush()
            self._size += size

    def close(self) -> None:
        """Flush and close. Idempotent."""
        with self._lock:
            self._closed = True
            if not self._fp.closed:
                self._fp.flush()
                self._fp.close()

    # ------------------------------------------------------------------

    def _rotate_locked(self) -> None:
        # Called under ``self._lock``.
        self._fp.close()
        failed = False
        try:
            self._shift_generations()
        except OSError as exc:
            # Permissions, or a reader holding the file on Windows. Keep logging to
            # the current file rather than losing records.
            failed = True
            self._warner.warn(
                "rotate",
                f"RotatingFileBackend could not rotate {self._path}: {safe_str(exc)}",
            )
        self._open_locked()
        if failed:
            # Retry after another ``max_bytes``, not on every record: each attempt
            # may shift the older generations and discard one.
            self._size = 0

    def _shift_generations(self) -> None:
        if self._backups == 0:
            self._path.unlink(missing_ok=True)
            return
        # log.4 -> log.5, ..., log.1 -> log.2, log -> log.1. ``os.replace``
        # overwrites, which is what discards the oldest one.
        for i in range(self._backups - 1, 0, -1):
            src = self._generation(i)
            if src.exists():
                os.replace(src, self._generation(i + 1))
        if self._path.exists():
            os.replace(self._path, self._generation(1))

    def _generation(self, index: int) -> Path:
        return self._path.with_name(f"{self._path.name}.{index}")


__all__ = ["FileBackend", "RotatingFileBackend"]

"""Backend that writes through Python's :mod:`logging` module.

Zero extra dependencies, and it integrates with every log handler the operator
configured (rotating files, syslog, journald, ...).

The backend configures as little as possible. When the named logger, or a parent of
it other than the root, already has a handler, records go there and nothing is
changed. Otherwise the backend attaches a handler of its own, so records are not
silently swallowed in a script. Passing ``stream=`` always attaches one.

An attached handler writes the records of its own backend plus whatever other code
logs to the same stdlib logger. It never writes another ``StdlibBackend``'s records,
so two backends (a fan-out to two streams, two apps in one process) do not duplicate
each other's lines, and it is removed when its backend is closed or collected.
"""

from __future__ import annotations

import logging
import sys
import threading
import weakref
from typing import Any, TextIO

from .._render import dumps, format_pair, indented_block, merge_fields, one_line
from .. import LogLevel
from . import ExceptionInfo, LogEvent

# Map our enum onto stdlib's. Both share the numeric encoding so we
# can in principle hand the int directly, but going through the dict
# keeps the boundary explicit and survives any future drift.
_STDLIB_LEVEL_MAP = {
    LogLevel.DEBUG: logging.DEBUG,
    LogLevel.VERBOSE: logging.DEBUG,  # stdlib has no VERBOSE; demote.
    LogLevel.INFO: logging.INFO,
    LogLevel.WARN: logging.WARNING,
    LogLevel.ERROR: logging.ERROR,
    LogLevel.CRITICAL: logging.CRITICAL,
}


class StdlibBackend:
    """Push records into a stdlib :class:`logging.Logger`.

    Args:
        format: ``"text"`` (default) emits a one-line human-readable
            record; ``"json"`` emits a single JSON object per line.
            Both formats include the ``extra`` payload so structured
            tags survive into the logs.
        stream: File-like to write to. Defaults to ``sys.stderr`` to
            match stdlib's default and stay out of the way of
            application stdout.
        attach_default_handler: If ``True`` (default), and the named
            stdlib logger has no operator-installed handler, attach a
            :class:`~logging.StreamHandler` to ``stream`` with the chosen
            formatter. Set to ``False`` when the operator owns all
            handler configuration; ``stream`` and ``format`` then only
            matter for handlers without a formatter of their own.
    """

    def __init__(
        self,
        *,
        format: str = "text",
        stream: TextIO | None = None,
        attach_default_handler: bool = True,
    ) -> None:
        if format not in ("text", "json"):
            raise ValueError(f"StdlibBackend.format must be 'text' or 'json', got {format!r}")
        self._format = format
        self._stream = stream or sys.stderr
        # Remember whether the caller pinned a specific destination. When
        # they did, an explicit ``stream=`` is a direct instruction to
        # write there, so we always attach our handler — even if the named
        # logger already has handlers (e.g. pytest's capture handlers).
        # When the stream is left at the default (stderr), we defer to any
        # operator-installed handlers on the logger instead.
        self._explicit_stream = stream is not None
        self._attach_default_handler = attach_default_handler
        self._loggers: dict[str, logging.Logger] = {}
        self._lock = threading.Lock()
        self._finalizers: list[weakref.finalize[..., Any]] = []

    # ------------------------------------------------------------------

    def _get_logger(self, name: str) -> logging.Logger:
        cached = self._loggers.get(name)
        if cached is not None:
            return cached
        with self._lock:
            if name in self._loggers:
                return self._loggers[name]
            logger = logging.getLogger(name)
            if self._attach_default_handler and (self._explicit_stream or not _has_operator_handler(logger)):
                self._attach(logger)
            self._loggers[name] = logger
            return logger

    def _attach(self, logger: logging.Logger) -> None:
        handler = _BackendHandler(self._stream, id(self))
        handler.setFormatter(self._build_formatter())
        logger.addHandler(handler)
        # Our handler is the destination: do not also print through the handlers of
        # the root logger.
        logger.propagate = False
        if logger.level == logging.NOTSET:
            # Filtering is the service's job; keep a level the operator set.
            logger.setLevel(logging.DEBUG)
        self._finalizers.append(weakref.finalize(self, logger.removeHandler, handler))

    def flush(self) -> None:
        """Flush the handlers this backend attached."""
        for logger in list(self._loggers.values()):
            for handler in logger.handlers:
                if isinstance(handler, _BackendHandler) and handler.owner == id(self):
                    handler.flush()

    def close(self) -> None:
        """Detach the handlers this backend attached. The stream stays open."""
        with self._lock:
            finalizers, self._finalizers = self._finalizers, []
            self._loggers.clear()
        for finalizer in finalizers:
            finalizer()

    def _build_formatter(self) -> logging.Formatter:
        if self._format == "json":
            return _JsonFormatter()
        return _TextFormatter()

    # ------------------------------------------------------------------

    def emit(self, record: LogEvent) -> None:
        std_level = _STDLIB_LEVEL_MAP.get(record.level, logging.INFO)
        logger = self._get_logger(record.logger_name)
        if not logger.isEnabledFor(std_level):
            return
        text = self._format == "text"
        # Extras go under private names, because stdlib rejects an ``extra`` key that
        # matches one of its own record attributes (``name``, ``message``, ...).
        exc = record.exc_info
        std_record = logger.makeRecord(
            logger.name,
            std_level,
            "(unknown file)",
            0,
            one_line(record.message) if text else record.message,
            (),
            (type(exc), exc, exc.__traceback__) if exc is not None else None,
            extra={
                "_extras": _format_extras_text(record.extra) if text else "",
                "_payload": dict(record.extra),
                "_lauren_ts": record.timestamp,
                "_lauren_owner": id(self),
                "_lauren_trace": (record.trace_id, record.span_id),
            },
        )
        exception = record.exception
        if exception is None and exc is not None:
            exception = ExceptionInfo.from_exception(exc)
        if exception is not None:
            # Every stdlib formatter prints ``exc_text`` when it is set, so operator
            # handlers show the redacted traceback too.
            trace = exception.traceback
            std_record.exc_text = indented_block(trace) if text else trace
        logger.handle(std_record)


def _has_operator_handler(logger: logging.Logger) -> bool:
    """Whether a handler that is not ours will see the logger's records.

    The root logger does not count: frameworks and test runners install handlers
    there that are not meant as this application's log output.
    """
    current: logging.Logger | None = logger
    while current is not None and current is not current.root:
        if any(not isinstance(h, _BackendHandler) for h in current.handlers):
            return True
        if not current.propagate:
            return False
        current = current.parent
    return False


class _BackendHandler(logging.StreamHandler):
    """The handler of one backend; ignores the records of the other backends."""

    def __init__(self, stream: TextIO, owner: int) -> None:
        super().__init__(stream)
        self.owner = owner
        self.addFilter(self._is_mine)

    def _is_mine(self, record: logging.LogRecord) -> bool:
        owner = getattr(record, "_lauren_owner", None)
        return owner is None or owner == self.owner


def _format_extras_text(extras: dict[str, Any]) -> str:
    """Render extras as ``  key=value key2=value2``; empty for no extras."""
    if not extras:
        return ""
    return "  " + " ".join(format_pair(k, v) for k, v in extras.items())


class _TextFormatter(logging.Formatter):
    """``time [logger] LEVEL: message  key=value``."""

    def __init__(self) -> None:
        # The default covers records that other code logs to the same logger.
        super().__init__(
            "%(asctime)s [%(name)s] %(levelname)s: %(message)s%(_extras)s",
            defaults={"_extras": ""},
        )


class _JsonFormatter(logging.Formatter):
    """Compact one-JSON-object-per-line formatter for the stdlib backend."""

    def format(self, record: logging.LogRecord) -> str:
        ts = getattr(record, "_lauren_ts", None)
        payload: dict[str, Any] = {
            "ts": ts.isoformat() if ts is not None else self.formatTime(record),
            "level": record.levelname.lower(),
            "logger": record.name,
            "message": record.getMessage(),
        }
        if record.exc_text:
            payload["exc_info"] = record.exc_text
        elif record.exc_info:
            payload["exc_info"] = self.formatException(record.exc_info)
        merge_fields(payload, getattr(record, "_payload", None) or {})
        trace_id, span_id = getattr(record, "_lauren_trace", (None, None))
        if trace_id is not None:
            payload.setdefault("trace_id", trace_id)
        if span_id is not None:
            payload.setdefault("span_id", span_id)
        return dumps(payload, ensure_ascii=True)


__all__ = ["StdlibBackend"]

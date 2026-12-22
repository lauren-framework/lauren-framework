"""The :class:`LoggingService` — what application code injects.

End users only ever interact with this class. It hides the backend
behind a stable, ergonomic surface (``info`` / ``warn`` / ``error``
/ ``debug`` / ``bind``) and is the single object lauren resolves
through DI when a constructor or handler asks for ``LoggingService``.

The service:

* applies the configured minimum level (records below it never reach
  the backend);
* merges the config's ``global_tags``, the service's own bound tags
  (built up through :meth:`bind`), and the per-call extras;
* runs every configured :class:`Processor` in order — each may
  transform the record or drop it entirely;
* shields the request path from failures inside logging — a broken
  processor or backend prints one warning per kind of failure to
  stderr and otherwise stays silent;
* flushes the backend when the application shuts down.
"""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Callable, Sequence
from typing import Any

from ..decorators import injectable, pre_destruct
from ..types import Scope
from . import LogLevel
from ._render import Warner, safe_str
from .backends import (
    Backend,
    ExceptionInfo,
    LogEvent,
    close_backend,
    flush_backend,
)
from .config import LoggingConfig
from .processors import Processor


@injectable(scope=Scope.SINGLETON)
class LoggingService:
    """Singleton injectable that fans out log events to the configured backend.

    The class is created exactly once per application by lauren's DI
    container; constructor parameters resolve through DI just like
    any other singleton. The service must therefore depend only on
    other singletons — typically just :class:`LoggingConfig`.

    .. note::
        Per-request context (a request id, the authenticated user)
        should ride on top of this singleton via :meth:`bind` (returns
        a new :class:`BoundLogger`) **or** via the contextvars-based
        :func:`lauren.logging.bind_context` paired with the
        :class:`ContextvarsProcessor`. The first is explicit and
        local; the second is transparent and global to the async
        task. Both ride on top of the same singleton without racing.
    """

    def __init__(self, config: LoggingConfig) -> None:
        self._config = config
        self._backend: Backend = config.backend
        self._level = config.level
        self._global_tags: dict[str, Any] = dict(config.global_tags)
        self._processors: tuple[Processor, ...] = tuple(config.processors)
        self._name = config.name
        self._fail_silently = config.propagate_uncaught
        self._warner = Warner()

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def flush(self) -> None:
        """Push buffered records to their destination.

        Called for you when the application shuts down. May block (a
        :class:`~lauren.logging.QueueBackend` waits up to five seconds for its
        queue to drain), so do not call it from a coroutine.
        """
        self._guard("flush", lambda: flush_backend(self._backend))

    def close(self) -> None:
        """Flush and release the backend (file handles, the queue's thread).

        Not called automatically: a backend may be shared by several apps in
        one process. Records logged afterwards are discarded.
        """
        self._guard("close", lambda: close_backend(self._backend))

    @pre_destruct
    async def _flush_on_shutdown(self) -> None:
        await asyncio.to_thread(self.flush)

    def _guard(self, action: str, call: Callable[[], None]) -> None:
        try:
            call()
        except Exception as exc:
            if not self._fail_silently:
                raise
            self._warner.warn(
                (action, type(exc)),
                f"backend {type(self._backend).__name__} failed to {action}: "
                f"{type(exc).__name__}: {safe_str(exc)}",
            )

    # ------------------------------------------------------------------
    # Public surface
    # ------------------------------------------------------------------

    def is_enabled(self, level: LogLevel) -> bool:
        """``True`` iff a record at ``level`` would actually be emitted.

        Useful for callers that want to skip expensive payload-building
        when the log line would be dropped by the level filter anyway::

            if log.is_enabled(LogLevel.DEBUG):
                log.debug("graph", payload=expensive_dump())
        """
        return int(level) >= int(self._level)

    # Convenience aliases mirroring stdlib ``logging``.
    @property
    def is_debug_enabled(self) -> bool:
        return self.is_enabled(LogLevel.DEBUG)

    @property
    def is_info_enabled(self) -> bool:
        return self.is_enabled(LogLevel.INFO)

    def bind(self, **tags: Any) -> BoundLogger:
        """Return a child logger that adds ``tags`` to every record.

        The returned object exposes the same surface as the service.
        Bindings stack: ``log.bind(req=1).bind(user=2)`` produces a
        logger that emits both ``req=1`` and ``user=2``.
        """
        return BoundLogger(_owner=self, _tags=dict(tags), _name=self._name)

    def getChild(self, suffix: str) -> BoundLogger:
        """Return a child logger with a derived ``logger_name``.

        Mirrors :meth:`logging.Logger.getChild`. Records emitted
        through the child carry ``"<parent>.<suffix>"`` as their
        ``logger_name``. Useful for per-component tagging without
        rebinding the logger every call::

            self.log = log.getChild("billing")
            self.log.info("charged")          # logger=lauren.billing

        The child is itself a :class:`BoundLogger` so all of
        :meth:`bind` / :meth:`info` / :meth:`exception` work on it.
        """
        if not isinstance(suffix, str) or not suffix:
            raise ValueError("LoggingService.getChild(suffix) requires a non-empty string")
        return BoundLogger(_owner=self, _tags={}, _name=f"{self._name}.{suffix}")

    def debug(self, message: str, **extra: Any) -> None:
        self._emit(LogLevel.DEBUG, message, extra, exc=None)

    def verbose(self, message: str, **extra: Any) -> None:
        self._emit(LogLevel.VERBOSE, message, extra, exc=None)

    def info(self, message: str, **extra: Any) -> None:
        self._emit(LogLevel.INFO, message, extra, exc=None)

    log = info  # NestJS-style alias.

    def warn(self, message: str, **extra: Any) -> None:
        self._emit(LogLevel.WARN, message, extra, exc=None)

    warning = warn

    def error(
        self,
        message: str,
        *,
        exc: BaseException | None = None,
        **extra: Any,
    ) -> None:
        self._emit(LogLevel.ERROR, message, extra, exc=exc)

    def critical(
        self,
        message: str,
        *,
        exc: BaseException | None = None,
        **extra: Any,
    ) -> None:
        self._emit(LogLevel.CRITICAL, message, extra, exc=exc)

    def exception(self, message: str, **extra: Any) -> None:
        """Log at ``ERROR`` and auto-attach the *current* exception.

        Equivalent to :func:`logging.Logger.exception`. Call from
        inside an ``except:`` block; ``sys.exc_info()`` is grabbed
        automatically::

            try:
                charge()
            except StripeError:
                log.exception("charge failed", customer=42)

        If called outside an ``except:`` (i.e. there is no live
        exception), the call degrades to a regular ``error`` with no
        ``exc`` attached.
        """
        exc_type, exc_value, _ = sys.exc_info()
        self._emit(
            LogLevel.ERROR,
            message,
            extra,
            exc=exc_value if exc_type is not None else None,
        )

    # ------------------------------------------------------------------
    # Internal: invoked from BoundLogger so the merged tag dict is
    # built once per record.
    # ------------------------------------------------------------------

    def _emit(
        self,
        level: LogLevel,
        message: str,
        extra: dict[str, Any],
        *,
        exc: BaseException | None,
        bound_tags: dict[str, Any] | None = None,
        logger_name: str | None = None,
    ) -> None:
        if int(level) < int(self._level):
            return
        # Order: global → bound → per-call. Later wins, so a per-call
        # ``user_id=42`` overrides a bound ``user_id=anonymous``. This is
        # the convention every structured logger in the wild uses.
        merged: dict[str, Any] = {}
        if self._global_tags:
            merged.update(self._global_tags)
        if bound_tags:
            merged.update(bound_tags)
        if extra:
            merged.update(extra)
        record = LogEvent(
            level=level,
            message=safe_str(message),
            logger_name=logger_name or self._name,
            extra=merged,
            exc_info=exc,
            exception=ExceptionInfo.from_exception(exc) if exc is not None else None,
        )
        # Run processors. Any of them may drop the record by returning
        # ``None``; we short-circuit and never call the backend.
        for processor in self._processors:
            try:
                record_or_none = processor(record)
            except Exception as proc_exc:
                # A misbehaving processor must not bring down the
                # request path. Most are skipped; one that protects data
                # (``fail_closed``) takes the record's content with it, because
                # the rest of the pipeline would write what it failed to clean.
                if not self._fail_silently:
                    raise
                closed = bool(getattr(processor, "fail_closed", False))
                name = type(processor).__name__
                outcome = "record withheld" if closed else "processor skipped"
                detail = "" if closed else f": {safe_str(proc_exc)}"
                self._warner.warn(
                    (id(processor), type(proc_exc)),
                    f"processor {name} failed ({outcome}): "
                    f"{type(proc_exc).__name__}{detail}. "
                    "Further failures of this kind are silent.",
                )
                if closed:
                    record = LogEvent(
                        level=record.level,
                        message=f"[record withheld: {name} failed]",
                        logger_name=record.logger_name,
                        timestamp=record.timestamp,
                    )
                continue
            if record_or_none is None:
                return
            record = record_or_none
        try:
            self._backend.emit(record)
        except Exception as backend_exc:
            if not self._fail_silently:
                raise
            # Straight to stderr, so a broken backend cannot recurse into itself.
            self._warner.warn(
                ("emit", type(backend_exc)),
                f"backend {type(self._backend).__name__} failed: "
                f"{type(backend_exc).__name__}: {safe_str(backend_exc)}. "
                "Further failures of this kind are silent.",
            )

    # ------------------------------------------------------------------
    # Introspection (test-friendly)
    # ------------------------------------------------------------------

    @property
    def config(self) -> LoggingConfig:
        return self._config

    @property
    def backend(self) -> Backend:
        return self._backend

    @property
    def processors(self) -> Sequence[Processor]:
        return self._processors


class BoundLogger:
    """Service view that adds a fixed set of tags to every record.

    Returned by :meth:`LoggingService.bind` and
    :meth:`LoggingService.getChild`. Has no DI presence — it's a
    plain object that delegates back to its owning service. Stacking
    ``.bind`` calls produces nested objects whose ``_tags`` are merged
    on each emission, so accumulated bindings are O(depth) per call;
    typical depth is 1 or 2.
    """

    __slots__ = ("_name", "_owner", "_tags")

    def __init__(
        self,
        *,
        _owner: LoggingService,
        _tags: dict[str, Any],
        _name: str,
    ) -> None:
        self._owner = _owner
        self._tags = _tags
        self._name = _name

    # Mirror the service's surface so callers don't notice the swap.

    def is_enabled(self, level: LogLevel) -> bool:
        return self._owner.is_enabled(level)

    def bind(self, **tags: Any) -> BoundLogger:
        # Stack: copy the parent's tags, then layer the new ones on top.
        merged = dict(self._tags)
        merged.update(tags)
        return BoundLogger(_owner=self._owner, _tags=merged, _name=self._name)

    def getChild(self, suffix: str) -> BoundLogger:
        if not isinstance(suffix, str) or not suffix:
            raise ValueError("BoundLogger.getChild(suffix) requires a non-empty string")
        return BoundLogger(
            _owner=self._owner,
            _tags=dict(self._tags),
            _name=f"{self._name}.{suffix}",
        )

    def debug(self, message: str, **extra: Any) -> None:
        self._owner._emit(
            LogLevel.DEBUG,
            message,
            extra,
            exc=None,
            bound_tags=self._tags,
            logger_name=self._name,
        )

    def verbose(self, message: str, **extra: Any) -> None:
        self._owner._emit(
            LogLevel.VERBOSE,
            message,
            extra,
            exc=None,
            bound_tags=self._tags,
            logger_name=self._name,
        )

    def info(self, message: str, **extra: Any) -> None:
        self._owner._emit(
            LogLevel.INFO,
            message,
            extra,
            exc=None,
            bound_tags=self._tags,
            logger_name=self._name,
        )

    log = info

    def warn(self, message: str, **extra: Any) -> None:
        self._owner._emit(
            LogLevel.WARN,
            message,
            extra,
            exc=None,
            bound_tags=self._tags,
            logger_name=self._name,
        )

    warning = warn

    def error(
        self,
        message: str,
        *,
        exc: BaseException | None = None,
        **extra: Any,
    ) -> None:
        self._owner._emit(
            LogLevel.ERROR,
            message,
            extra,
            exc=exc,
            bound_tags=self._tags,
            logger_name=self._name,
        )

    def critical(
        self,
        message: str,
        *,
        exc: BaseException | None = None,
        **extra: Any,
    ) -> None:
        self._owner._emit(
            LogLevel.CRITICAL,
            message,
            extra,
            exc=exc,
            bound_tags=self._tags,
            logger_name=self._name,
        )

    def exception(self, message: str, **extra: Any) -> None:
        exc_type, exc_value, _ = sys.exc_info()
        self._owner._emit(
            LogLevel.ERROR,
            message,
            extra,
            exc=exc_value if exc_type is not None else None,
            bound_tags=self._tags,
            logger_name=self._name,
        )


__all__ = ["BoundLogger", "LoggingService"]

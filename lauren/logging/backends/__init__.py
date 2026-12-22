"""Pluggable logging backends.

A :class:`Backend` is a thin sink: it accepts already-built
:class:`LogEvent` objects and is responsible for routing them to a
concrete logging system (Python stdlib, structlog, an in-memory list
for tests, ...). The :class:`LoggingService` does *not* know which
backend it talks to — it only knows it received one through DI.

Backends MUST be safe to call from any thread: lauren runs sync handlers
in a thread pool. ``emit`` is also called from the event loop, so a
backend that does slow I/O belongs behind a
:class:`~lauren.logging.QueueBackend`.

Each concrete backend is in its own module so the heavier imports
(``structlog`` in particular) only fire when actually used.
"""

from __future__ import annotations

import traceback
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any, Protocol, runtime_checkable

from .._render import safe_str
from .. import LogLevel


@dataclass(frozen=True, slots=True)
class ExceptionInfo:
    """Structured representation of an exception for log aggregators.

    Backends that emit JSON benefit from a stable shape they can index
    on (``error.type``, ``error.message``, ``error.traceback``)
    independent of the original exception object's identity. This
    record carries the three fields virtually every aggregator wants
    plus the live exception (``cause``) for backends that prefer the
    raw object.
    """

    type: str
    message: str
    traceback: str
    cause: BaseException | None = None

    @classmethod
    def from_exception(cls, exc: BaseException) -> ExceptionInfo:
        """Build a serialisable record from a live exception.

        ``traceback.format_exception`` walks the chained ``__cause__``
        and ``__context__`` for us, so the resulting string is the
        same the Python interpreter would print on an unhandled error.
        Never raises: an exception whose own ``__str__`` is broken still
        produces a record.
        """
        try:
            tb_str = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
        except Exception:
            tb_str = f"{type(exc).__qualname__}: {safe_str(exc)}"
        return cls(
            type=type(exc).__qualname__,
            message=safe_str(exc),
            traceback=tb_str.rstrip(),
            cause=exc,
        )

    def to_dict(self) -> dict[str, Any]:
        """Render as a JSON-friendly dict (no live exception object)."""
        return {
            "type": self.type,
            "message": self.message,
            "traceback": self.traceback,
        }


@dataclass(frozen=True, slots=True)
class LogEvent:
    """One log event passed from :class:`LoggingService` to a backend.

    Backends may freely ignore fields they don't care about; the
    structure is the *superset* of useful information. ``extra`` is the
    user's free-form payload (already merged with the config's
    ``global_tags`` and any contextual tags from ``service.bind(...)``).

    The record is *immutable* — processors return a new record via
    :meth:`evolve` rather than mutating in place. This keeps the
    pipeline reasoning simple: at any point you can inspect a record
    and know nothing else can change underneath you.
    """

    level: LogLevel
    message: str
    logger_name: str
    timestamp: datetime = field(default_factory=lambda: datetime.now(UTC))
    extra: dict[str, Any] = field(default_factory=dict)
    exc_info: BaseException | None = None
    # ``exception`` is the structured form populated by the service when
    # a caller passes ``exc=`` to ``error()``/``critical()`` or by the
    # auto-extraction logic in ``exception()``. Backends that emit JSON
    # should prefer this field over ``exc_info`` because it's already
    # serialisable.
    exception: ExceptionInfo | None = None
    # Optional trace-correlation fields. Populated by the OpenTelemetry
    # processor (or any user processor) when present. Backends should
    # render them when set so log lines and distributed traces can be
    # joined in the aggregator.
    trace_id: str | None = None
    span_id: str | None = None

    def evolve(self, **changes: Any) -> LogEvent:
        """Return a copy with ``changes`` applied.

        Tiny convenience wrapper around :func:`dataclasses.replace`
        that processors and middleware use to patch records in flight.
        Keeping the method here means callers don't have to import
        ``dataclasses`` themselves and get the right type hint back.
        """
        return replace(self, **changes)


@runtime_checkable
class Backend(Protocol):
    """Structural protocol every backend must satisfy.

    Implementations only need to expose :meth:`emit`. The service is
    in charge of level filtering and tag merging, so backends stay
    minimal: take the record, write it.

    Two methods are optional and called when present: ``flush()`` (when the
    application shuts down) and ``close()`` (when a wrapping backend or
    :meth:`LoggingService.close <lauren.logging.LoggingService.close>` closes).
    """

    def emit(self, record: LogEvent, /) -> None: ...


def flush_backend(backend: Backend) -> None:
    """Call ``backend.flush()`` when it has one."""
    flush = getattr(backend, "flush", None)
    if callable(flush):
        flush()


def close_backend(backend: Backend) -> None:
    """Call ``backend.close()`` when it has one."""
    close = getattr(backend, "close", None)
    if callable(close):
        close()


__all__ = ["Backend", "ExceptionInfo", "LogEvent"]

"""Compose multiple backends into one logical sink.

In production it's common to want every record going to several
places at once: stdout (for `kubectl logs`), a rotating file (for
keep-alive between pod restarts), and a remote aggregator (Datadog,
Loki, …). The :class:`FanOutBackend` makes that a one-line
configuration:

.. code-block:: python

    backend = FanOutBackend([
        ConsoleBackend(),
        RotatingFileBackend("/var/log/app.log"),
        DatadogBackend(api_key=...),
    ])

A failure in any single child backend is *not* allowed to silence
the others — exceptions are caught, the operator is warned via
stderr (once per failing backend instance), and the surviving
backends still get the record.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable

from .._render import Warner, safe_str
from . import Backend, LogEvent, close_backend, flush_backend


class FanOutBackend:
    """Emit each record to every wrapped backend.

    Args:
        backends: Iterable of :class:`Backend` instances. At least
            one is required — calling ``FanOutBackend([])`` raises
            :class:`ValueError` because a sink with no children is
            usually a configuration mistake (the user almost
            certainly meant :class:`NullBackend`).
        fail_silently: When ``True`` (default), exceptions from a
            child backend are caught and reported to ``stderr`` so
            the rest of the fan-out continues. ``False`` re-raises
            the first failure — useful in tests that want to assert
            on the underlying error.
    """

    __slots__ = ("_backends", "_fail_silently", "_warner")

    def __init__(
        self,
        backends: Iterable[Backend],
        *,
        fail_silently: bool = True,
    ) -> None:
        materialised = tuple(backends)
        if not materialised:
            raise ValueError(
                "FanOutBackend requires at least one child backend; "
                "use NullBackend() if you really want to discard records."
            )
        self._backends = materialised
        self._fail_silently = bool(fail_silently)
        # One line per failing child, not one per record.
        self._warner = Warner()

    def emit(self, record: LogEvent) -> None:
        self._each("emit", lambda backend: backend.emit(record))

    def flush(self) -> None:
        """Flush every child that has a ``flush()``."""
        self._each("flush", flush_backend)

    def close(self) -> None:
        """Close every child that has a ``close()``."""
        self._each("close", close_backend)

    def _each(self, action: str, call: Callable[[Backend], None]) -> None:
        for backend in self._backends:
            try:
                call(backend)
            except Exception as exc:
                if not self._fail_silently:
                    raise
                self._warner.warn(
                    (action, id(backend)),
                    f"FanOutBackend child {type(backend).__name__} failed: "
                    f"{type(exc).__name__}: {safe_str(exc)}. "
                    "Subsequent failures from this child are silent.",
                )

    @property
    def backends(self) -> tuple[Backend, ...]:
        """Read-only view of the wrapped backends (test introspection)."""
        return self._backends


__all__ = ["FanOutBackend"]

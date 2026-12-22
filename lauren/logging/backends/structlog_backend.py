"""Backend that forwards records to ``structlog``.

``structlog`` is an optional dependency. The import is deferred to
:meth:`StructlogBackend.__init__` so applications that don't install
the extra never pay the cost — importing ``lauren.logging.backends``
must stay free of structlog.

The backend translates our :class:`LogEvent` into a structlog
``BoundLogger`` call. Users keep full control of structlog's
processor pipeline; we just invoke whichever ``info`` /
``warn`` / ``error`` / ``debug`` method matches the level, and
hand the extras as keyword arguments — which is precisely the
shape structlog wants.
"""

from __future__ import annotations

from typing import Any

from .. import LogLevel
from . import LogEvent


class StructlogBackend:
    """Push records into a ``structlog`` logger.

    Args:
        configure: When ``True`` (the default), call
            :func:`structlog.configure` once with a sensible default
            processor chain so the backend works out of the box. Set
            to ``False`` to defer all configuration to the caller —
            useful when the application already wires structlog at
            boot time and just wants this backend to call into it.
            An application that has already configured structlog is left
            alone either way, unless ``processors`` or ``wrapper_class``
            is given.
        processors: Custom processor list passed to
            :func:`structlog.configure` when ``configure=True``.
            Ignored when ``configure=False``.
        wrapper_class: Optional override for the bound-logger class.
    """

    def __init__(
        self,
        *,
        configure: bool = True,
        processors: list[Any] | None = None,
        wrapper_class: Any = None,
    ) -> None:
        try:
            import structlog  # noqa: F401
        except ImportError as exc:  # pragma: no cover
            raise ImportError(
                "StructlogBackend needs the 'structlog' package: install lauren with its "
                "[structlog] extra, or add structlog>=24 to your dependencies"
            ) from exc
        self._configure = configure
        self._processors = processors
        self._wrapper_class = wrapper_class
        self._configured = False

    def _ensure_configured(self) -> None:
        if self._configured or not self._configure:
            self._configured = True
            return
        import structlog

        explicit = self._processors is not None or self._wrapper_class is not None
        if structlog.is_configured() and not explicit:
            self._configured = True
            return
        procs = self._processors or [
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso"),
            structlog.processors.StackInfoRenderer(),
            structlog.processors.format_exc_info,
            structlog.processors.JSONRenderer(),
        ]
        kwargs: dict[str, Any] = {"processors": procs}
        if self._wrapper_class is not None:
            kwargs["wrapper_class"] = self._wrapper_class
        structlog.configure(**kwargs)
        self._configured = True

    # ------------------------------------------------------------------

    def emit(self, record: LogEvent) -> None:
        self._ensure_configured()
        import structlog

        bound = structlog.get_logger(record.logger_name)
        # structlog's bound-logger methods accept keyword extras and
        # render them through the processor chain. Map our enum to the
        # name structlog dispatches on (``info``, ``warn``, …).
        method_name = {
            LogLevel.DEBUG: "debug",
            LogLevel.VERBOSE: "debug",  # structlog has no verbose tier.
            LogLevel.INFO: "info",
            LogLevel.WARN: "warning",
            LogLevel.ERROR: "error",
            LogLevel.CRITICAL: "critical",
        }.get(record.level, "info")
        method = getattr(bound, method_name)
        # ``event`` is the name of structlog's own message parameter.
        kwargs = {
            ("extra_event" if key == "event" else str(key)): value for key, value in record.extra.items()
        }
        kwargs.setdefault("logger", record.logger_name)
        if record.trace_id is not None:
            kwargs.setdefault("trace_id", record.trace_id)
        if record.span_id is not None:
            kwargs.setdefault("span_id", record.span_id)
        if record.exc_info is not None:
            kwargs["exc_info"] = record.exc_info
        elif record.exception is not None:
            # Redacted: the live exception was removed, the clean text was kept.
            kwargs["exception"] = record.exception.traceback
        method(record.message, **kwargs)


__all__ = ["StructlogBackend"]

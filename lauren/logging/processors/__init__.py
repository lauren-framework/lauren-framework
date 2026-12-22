"""Log-record processor pipeline.

A :class:`Processor` is a callable taking a :class:`~lauren.logging.LogEvent` and
returning either:

* the same event (no-op),
* a new event with modifications (via ``event.evolve(...)``), or
* ``None`` to drop it entirely.

Processors run in the order they are listed on the
:class:`~lauren.logging.LoggingConfig`, between the service-level filter and the
backend. They can:

* attach the bound context and the request's id and route (:mod:`.context`);
* redact secrets (:mod:`.redact`);
* sample or rate-limit noisy records (:mod:`.sample`);
* attach OpenTelemetry trace and span ids (:mod:`.otel`);
* write the timestamp to a field (:mod:`.timestamp`).

Your own are regular Python functions or classes.
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from ..backends import LogEvent


@runtime_checkable
class Processor(Protocol):
    """Callable transformation between service and backend.

    Returning ``None`` drops the event (the backend never sees it).
    Returning a new :class:`~lauren.logging.LogEvent` (typically via
    ``evolve``) replaces it for downstream processors and the backend.
    """

    def __call__(self, record: LogEvent, /) -> LogEvent | None: ...


# Re-exported so ``from lauren.logging.processors import RedactSecrets`` works
# without remembering submodule paths.
from .context import ContextvarsProcessor  # noqa: E402
from .otel import OpenTelemetryProcessor  # noqa: E402
from .redact import RedactSecrets  # noqa: E402
from .sample import RateLimit, Sampler  # noqa: E402
from .timestamp import TimestampProcessor  # noqa: E402

__all__ = [
    "ContextvarsProcessor",
    "OpenTelemetryProcessor",
    "Processor",
    "RateLimit",
    "RedactSecrets",
    "Sampler",
    "TimestampProcessor",
]

"""Silent and in-memory backends for tests and low-volume scenarios.

:class:`NullBackend` is a true no-op — useful when the logging
service is mandatory in the DI graph but the application wants the
output completely suppressed (CLI sub-commands that pipe their own
data, for example).

:class:`InMemoryBackend` keeps every emitted record in a list so unit
tests can assert on log output without redirecting stdout/stderr.
"""

from __future__ import annotations

from collections.abc import Iterator

from .. import LogLevel
from . import LogEvent


class NullBackend:
    """Discards every record. ``emit`` returns immediately."""

    def emit(self, record: LogEvent) -> None:
        return None


class InMemoryBackend:
    """Captures records in memory. Use in tests.

    Nothing is ever discarded, so memory grows with every record: do not use it
    as the backend of a long-running service.

    Records are appended in emission order. Helpers are provided for
    the most common assertions (count by level, last message, find by
    substring) so tests don't reinvent them in every fixture.
    """

    def __init__(self) -> None:
        self.records: list[LogEvent] = []

    def emit(self, record: LogEvent) -> None:
        self.records.append(record)

    # ------------------------------------------------------------------
    # Convenience helpers used by tests.
    # ------------------------------------------------------------------

    def messages(self, *, level: LogLevel | None = None) -> list[str]:
        return [r.message for r in self.records if level is None or r.level == level]

    def find(self, substring: str) -> list[LogEvent]:
        return [r for r in self.records if substring in r.message]

    def levels(self) -> list[LogLevel]:
        return [r.level for r in self.records]

    def clear(self) -> None:
        self.records.clear()

    def __iter__(self) -> Iterator[LogEvent]:
        return iter(self.records)

    def __len__(self) -> int:
        return len(self.records)


__all__ = ["InMemoryBackend", "NullBackend"]

"""Log lines for a failure that can come with every request."""

from __future__ import annotations

import logging
import time
from typing import Any

_log = logging.getLogger("lauren")

#: Seconds between two log lines about the same failure.
INTERVAL = 60.0


class FailureLog:
    """Logs a failure with its cause, at most once per :data:`INTERVAL` and kind of failure."""

    __slots__ = ("_app_logger", "_next", "_skipped")

    def __init__(self, app_logger: Any = None) -> None:
        #: The app's own logger (``logger=`` of the factory), which gets the message as well.
        self._app_logger = app_logger
        self._next: dict[str, float] = {}
        self._skipped: dict[str, int] = {}

    def error(self, message: str, exc: BaseException) -> None:
        """Log ``message``, which must be a fixed text: it is remembered."""
        now = time.monotonic()
        if now < self._next.get(message, now):
            self._skipped[message] = self._skipped.get(message, 0) + 1
            return
        self._next[message] = now + INTERVAL
        skipped = self._skipped.pop(message, 0)
        more = f" ({skipped} more since the last message)" if skipped else ""
        _log.error("%s%s", message, more, exc_info=exc)
        if self._app_logger is not None:
            text = f"{message}{more}: {type(exc).__name__}: {exc}"
            self._app_logger.error(text, context="Store", error=type(exc).__name__)

"""Small helpers for tests that assert on captured lifecycle events."""

from __future__ import annotations

from typing import Any


def of(events: list[Any], *event_types: type) -> list[Any]:
    """The captured events that are instances of any of ``event_types``."""
    return [event for event in events if isinstance(event, event_types)]


def names(events: list[Any]) -> list[str]:
    """The class names of the captured events, in order."""
    return [type(event).__name__ for event in events]

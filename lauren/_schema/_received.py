"""Tuples that a request body was converted to. (private)

A handler that returns ``(body, status)`` sets the status of its response. A ``Json[tuple[Item, int]]`` handed back looks
the same, but is data. :data:`TUPLES` collects the tuples made while a body is converted, and
:func:`as_value` turns one of them into a list, which is the same JSON and never a status. A tuple the handler makes
itself keeps its meaning.
"""

from __future__ import annotations

import dataclasses
from contextvars import ContextVar
from typing import Any

#: By ``id``. The tuples are kept with it, so that no other object can get the same one.
Received = dict[int, tuple[Any, ...]]

TUPLES: ContextVar[Received | None] = ContextVar("lauren_received_tuples", default=None)


def note(value: tuple[Any, ...]) -> tuple[Any, ...]:
    """Remember ``value`` if it could be read as ``(body, status)`` or ``(body, status, headers)``."""
    if 2 <= len(value) <= 3:
        received = TUPLES.get()
        if received is not None:
            received[id(value)] = value
    return value


def as_value(result: Any, received: Received) -> Any:
    """The ``result`` of a handler, with a received tuple in the place of the body as a list."""
    from ..responses import RESULT_TYPES

    if id(result) in received:
        return list(result)
    if type(result) is tuple and len(result) in (2, 3) and id(result[0]) in received:
        return (list(result[0]), *result[1:])
    if isinstance(result, RESULT_TYPES) and id(getattr(result, "value", None)) in received:
        return dataclasses.replace(result, value=list(result.value))  # type: ignore[attr-defined,type-var]
    return result


__all__ = ["TUPLES", "Received", "as_value", "note"]

"""Tasks that begin to run at once (private module)."""

from __future__ import annotations

import asyncio
import contextvars
import sys
from collections.abc import Coroutine
from typing import Any, TypeVar

T = TypeVar("T")


def start_task(
    coro: Coroutine[Any, Any, T], *, context: contextvars.Context | None = None
) -> asyncio.Task[T]:
    """Like ``create_task``, but on Python 3.12+ ``coro`` runs up to its first suspension right here.

    Work that never waits is over when this returns (``task.done()``) and costs no
    turn of the event loop. Python 3.11 has no eager tasks, and a loop with a task
    factory of its own decides itself: there, the task may only be scheduled.
    """
    loop = asyncio.get_running_loop()
    if sys.version_info >= (3, 12) and loop.get_task_factory() is None:
        return asyncio.Task(coro, loop=loop, context=context, eager_start=True)
    return loop.create_task(coro, context=context)

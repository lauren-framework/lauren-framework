"""The injectable request deadline.

``timeout=`` on a route, a controller or the app gives a request a time budget;
a handler that declares a ``deadline: Deadline`` parameter reads what is left of
it (to pass to a downstream call), splits it with :meth:`Deadline.child`, or
shields a critical section from it. A route without a budget still receives a
``Deadline`` whose :meth:`~Deadline.remaining` is ``math.inf``.
"""

from __future__ import annotations

import math
import time
from typing import Any, Callable

import anyio

from ._disconnect import Shield
from .exceptions import RequestTimeoutError

#: Header :meth:`Deadline.as_header` writes and ``trust_deadline_header=True`` reads.
DEADLINE_HEADER = "x-request-deadline-ms"


class _Unset:
    """Marks a ``timeout=`` that was not passed (``None`` is the explicit "no time budget")."""

    __slots__ = ()

    def __repr__(self) -> str:
        return "<unset>"

    def __bool__(self) -> bool:
        return False


#: Default of the ``timeout=`` route / controller option: inherit from the next level.
UNSET_TIMEOUT: Any = _Unset()


def is_valid_timeout(value: Any) -> bool:
    """``True`` for a positive, finite ``int`` / ``float`` (``bool`` is not a number here)."""
    return not isinstance(value, bool) and isinstance(value, (int, float)) and 0 < value < math.inf


class Deadline:
    """The time budget of the current request.

    ``expires_at`` is on the :func:`time.monotonic` clock (``math.inf`` when
    there is no budget). A deadline is a value: reading it never cancels
    anything; the dispatcher cancels the request's work when the budget runs
    out and answers 504 (``RequestTimeoutError``).

    ``clock`` exists for tests: pass a fake clock to make :meth:`remaining`
    deterministic. The cancellation itself always follows the event loop's
    real time.
    """

    __slots__ = ("_expires_at", "_clock", "_scope")

    def __init__(
        self,
        expires_at: float = math.inf,
        *,
        clock: Callable[[], float] = time.monotonic,
        scope: "anyio.CancelScope | None" = None,
    ) -> None:
        self._expires_at = float(expires_at)
        self._clock = clock
        self._scope = scope

    @classmethod
    def after(cls, seconds: float, *, clock: Callable[[], float] = time.monotonic) -> "Deadline":
        """A deadline ``seconds`` from now on ``clock``."""
        return cls(clock() + _check_seconds(seconds), clock=clock)

    @classmethod
    def unbounded(cls) -> "Deadline":
        """A deadline that never expires (``remaining() == math.inf``)."""
        return cls(math.inf)

    @property
    def expires_at(self) -> float:
        """The instant the budget runs out, on the :func:`time.monotonic` clock (``inf``: never)."""
        return self._expires_at

    @property
    def expired(self) -> bool:
        """``True`` once the budget is used up."""
        return self._expires_at - self._clock() <= 0

    @property
    def cancel_scope(self) -> "anyio.CancelScope | None":
        """The ``anyio.CancelScope`` that enforces this deadline (``None`` when nothing enforces it).

        An escape hatch for code that needs to cancel or inspect the scope
        itself; prefer :meth:`child` and :meth:`shield`.
        """
        return self._scope

    def remaining(self) -> float:
        """Seconds left, never negative; ``math.inf`` when the request has no budget."""
        left = self._expires_at - self._clock()
        return left if left > 0 else 0.0

    def child(self, seconds: float) -> "_ChildBudget":
        """A nested, tighter budget for one block: ``async with deadline.child(0.5) as budget:``.

        The block gets ``min(seconds, remaining())``. When the child budget
        alone runs out, the block is cancelled and ``RequestTimeoutError`` (504)
        is raised from the ``async with`` — catch it to degrade gracefully. When
        the request's own deadline runs out first, the whole request answers 504.
        """
        return _ChildBudget(self, _check_seconds(seconds))

    def shield(self) -> Shield:
        """A block the deadline (and a client disconnect) cannot interrupt."""
        return Shield()

    def as_header(self) -> dict[str, str]:
        """``{"x-request-deadline-ms": "<remaining>"}`` for an outgoing call; ``{}`` without a budget."""
        left = self.remaining()
        if math.isinf(left):
            return {}
        return {DEADLINE_HEADER: str(math.ceil(left * 1000))}

    def __repr__(self) -> str:
        left = self.remaining()
        return f"Deadline(remaining={'inf' if math.isinf(left) else format(left, '.3f')})"


class _ChildBudget:
    """``async with deadline.child(seconds)`` — see :meth:`Deadline.child`."""

    __slots__ = ("_parent", "_seconds", "_scope")

    def __init__(self, parent: Deadline, seconds: float) -> None:
        self._parent = parent
        self._seconds = seconds
        self._scope: anyio.CancelScope | None = None

    async def __aenter__(self) -> Deadline:
        parent = self._parent
        now = parent._clock()
        limit = min(parent._expires_at, now + self._seconds)
        scope = self._scope = anyio.CancelScope(deadline=anyio.current_time() + (limit - now))
        scope.__enter__()
        return Deadline(limit, clock=parent._clock, scope=scope)

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        scope = self._scope
        assert scope is not None
        swallowed = scope.__exit__(exc_type, exc, tb)
        if scope.cancelled_caught:
            raise RequestTimeoutError(
                f"a child deadline of {self._seconds:g}s was exceeded",
                detail={"timeout": self._seconds, "scope": "child"},
            )
        return swallowed


def _check_seconds(seconds: Any) -> float:
    if not is_valid_timeout(seconds):
        raise ValueError(f"a deadline needs a positive, finite number of seconds, got {seconds!r}")
    return float(seconds)

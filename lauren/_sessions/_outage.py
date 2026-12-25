"""What a request gets while the session or revocation store cannot be reached.

The session is then neither valid nor missing: nobody knows. It is handed out as
an :class:`UnavailableSession`, and every use of it ends the request with a 503.
Requests that never look at their session are answered as usual.
"""

from __future__ import annotations

from typing import Any, NoReturn

from ..exceptions import SessionUnavailableError
from ._session import Session

#: Parts of the class names with which client libraries report that a service was not reached.
#: Few of them derive their errors from ``OSError``.
_OUTAGE_NAMES = ("connect", "timeout", "network", "unavailable")


def is_outage(exc: BaseException) -> bool:
    """Whether ``exc``, or an error it wraps, says that something could not be reached."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, OSError):
            return True
        for cls in type(current).__mro__:
            name = cls.__name__.lower()
            if any(part in name for part in _OUTAGE_NAMES):
                return True
        current = current.__cause__ or current.__context__
    return False


def unavailable() -> SessionUnavailableError:
    """The error for the client: no cause and no store details, those are in the log."""
    return SessionUnavailableError("the session is not available right now")


def _refuse(*_: Any) -> NoReturn:
    raise unavailable()


class UnavailableSession(Session):
    """A session that could not be loaded. Everything but ``repr`` raises."""

    __slots__ = ()

    def __init__(self) -> None:
        self._handed_out = None

    # All methods of ``Session`` go through one of these.
    _data = property(_refuse, _refuse)  # type: ignore[assignment]
    _id = property(_refuse, _refuse)  # type: ignore[assignment]
    _is_new = property(_refuse, _refuse)  # type: ignore[assignment]
    _modified = property(_refuse, _refuse)  # type: ignore[assignment]
    _invalidated = property(_refuse, _refuse)  # type: ignore[assignment]
    _regenerated = property(_refuse, _refuse)  # type: ignore[assignment]
    _new_id_factory = property(_refuse, _refuse)  # type: ignore[assignment]

    def __eq__(self, other: object) -> bool:
        return True if self is other else _refuse()

    __hash__ = None  # type: ignore[assignment]

    def __repr__(self) -> str:
        return "Session(unavailable)"


def require_session(session: Any) -> Any:
    """The session for a handler that declares one, or the 503 before it runs."""
    if isinstance(session, UnavailableSession):
        raise unavailable()
    return session

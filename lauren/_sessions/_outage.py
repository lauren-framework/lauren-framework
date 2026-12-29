"""What a request gets while the session or revocation store cannot be reached.

The session is then neither valid nor missing: nobody knows. It is handed out as
an :class:`UnavailableSession`, and every use of it ends the request with a 503.
Requests that never look at their session are answered as usual.
"""

from __future__ import annotations

from gzip import BadGzipFile
from typing import Any, NoReturn

from .._failure_log import FailureLog
from ..exceptions import SessionUnavailableError
from ._session import Session

#: Parts of the class names with which client libraries report that a service was not reached.
#: Few of them derive their errors from ``OSError``.
_OUTAGE_NAMES = ("connect", "timeout", "network", "transport", "unavailable")


def _is_bad_data(exc: OSError) -> bool:
    """``gzip`` and ``bz2`` raise an ``OSError`` for data that is not theirs, such as an old session."""
    return isinstance(exc, BadGzipFile) or exc.args == ("Invalid data stream",)


def is_outage(exc: BaseException) -> bool:
    """Whether ``exc``, or an error it wraps, says that something could not be reached."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, OSError) and not _is_bad_data(current):
            return True
        for cls in type(current).__mro__:
            name = cls.__name__.lower()
            if any(part in name for part in _OUTAGE_NAMES):
                return True
        current = current.__cause__ or current.__context__
    return False


def decode_stored(serializer: Any, raw: bytes, failures: FailureLog) -> dict[str, Any] | None:
    """The data of a stored session; ``None`` when it cannot be decoded, as with an invalid cookie."""
    try:
        data = serializer.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("session payload did not decode to a dict")
    except Exception as exc:
        if is_outage(exc):  # a serializer that fetches its key, for example
            raise
        failures.error("a stored session cannot be decoded; its user has to log in again", exc)
        return None
    return data


def unavailable() -> SessionUnavailableError:
    """The error for the client: no cause and no store details, those are in the log."""
    return SessionUnavailableError("the session is not available right now")


def _refuse(*_: Any) -> NoReturn:
    raise unavailable()


class UnavailableSession(Session):
    """A session that could not be loaded. Everything but ``repr`` raises."""

    __slots__ = ()

    @classmethod
    def create(cls) -> UnavailableSession:
        """Without ``Session.__init__``, which would set what nobody may read or write here."""
        session = cls.__new__(cls)
        session._handed_out = None
        return session

    # All methods of ``Session`` go through one of these.
    _data = property(_refuse, _refuse)  # type: ignore[assignment]
    _id = property(_refuse, _refuse)  # type: ignore[assignment]
    _is_new = property(_refuse, _refuse)  # type: ignore[assignment]
    _modified = property(_refuse, _refuse)  # type: ignore[assignment]
    _invalidated = property(_refuse, _refuse)  # type: ignore[assignment]
    _regenerated = property(_refuse, _refuse)  # type: ignore[assignment]
    _cleared = property(_refuse, _refuse)  # type: ignore[assignment]
    _clear_called = property(_refuse, _refuse)  # type: ignore[assignment]
    _started_at = property(_refuse, _refuse)  # type: ignore[assignment]
    _new_id_factory = property(_refuse, _refuse)  # type: ignore[assignment]
    _origin = property(_refuse, _refuse)  # type: ignore[assignment]
    _user_key = property(_refuse, _refuse)  # type: ignore[assignment]
    _had_user = property(_refuse, _refuse)  # type: ignore[assignment]

    def _logged_out(self) -> bool:
        return False  # ``invalidate()`` and ``clear()`` raise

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

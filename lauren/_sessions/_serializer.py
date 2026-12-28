"""Session payload serialisation.

The serialiser turns a session ``dict`` into ``bytes`` for storage (the
server-side stores) or for the cookie envelope (the stateless cookie
store). The default is compact JSON; users who need a denser format
(msgpack, cbor, …) implement :class:`SessionSerializer` and pass an
instance via :class:`~lauren.SessionConfig`.
"""

from __future__ import annotations

import json as _json
from typing import Any, Protocol, runtime_checkable


@runtime_checkable
class SessionSerializer(Protocol):
    """Encode/decode a session ``dict`` to/from ``bytes``.

    Implementations must round-trip: ``loads(dumps(d)) == d`` for any
    JSON-compatible ``d``. A failed ``loads`` should raise (the engine
    treats a raising ``loads`` as a tampered/garbage cookie and starts a
    fresh session). An ``OSError``, or an error whose class name says that
    something was not reached (``ConnectionError``, ``ReadTimeout``), is no
    garbage, also when it is the cause of the error: the request gets a 503.
    """

    def dumps(self, data: dict[str, Any]) -> bytes: ...

    def loads(self, raw: bytes) -> dict[str, Any]: ...


def _problem(value: Any, path: str, seen: set[int]) -> str | None:
    """Say where in the session the value is that JSON cannot store: its name and type, never the value."""
    if value is None or isinstance(value, (str, int, float)) or id(value) in seen:
        return None
    seen.add(id(value))
    items: Any
    if isinstance(value, dict):
        for key in value:
            if key is not None and not isinstance(key, (str, int, float)):
                return f"{path} has a key that is a {type(key).__name__}; use strings"
        try:
            sorted(value)
        except TypeError:
            kinds = ", ".join(sorted({type(key).__name__ for key in value}))
            return f"{path} has keys of different types ({kinds}); use only strings"
        items = value.items()
    elif isinstance(value, (list, tuple)):
        items = enumerate(value)
    else:
        return f"{path} is a {type(value).__name__}, which JSON cannot store; convert it first"
    for key, item in items:
        found = _problem(item, f"{path}[{key!r}]", seen)
        if found is not None:
            return found
    return None


class JSONSessionSerializer:
    """Compact-JSON serialiser — the default backend.

    Uses ``(",", ":")`` separators so the cookie envelope stays as small
    as possible, and ``sort_keys`` so equal payloads encode identically.
    """

    def dumps(self, data: dict[str, Any]) -> bytes:
        try:
            text = _json.dumps(data, separators=(",", ":"), sort_keys=True)
        except TypeError as exc:
            problem = _problem(data, "session", set())
            if problem is None:
                raise
            raise TypeError(problem) from exc
        return text.encode("utf-8")

    def loads(self, raw: bytes) -> dict[str, Any]:
        out = _json.loads(raw.decode("utf-8"))
        if not isinstance(out, dict):
            raise ValueError("session payload did not decode to a dict")
        return out

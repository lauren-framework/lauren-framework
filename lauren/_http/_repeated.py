"""Remember what was negotiated for header values that repeat: most clients send one of a few."""

from __future__ import annotations

from collections.abc import Callable, Sequence

#: Results kept at most, and the longest header value kept: about 100 KB per instance.
_MAX_RESULTS = 256
_MAX_LENGTH = 256

_ABSENT: str = "\0absent"


class RepeatedChoice:
    """``choose(header, offers)`` with the results of repeated headers kept.

    A result is a string or ``None``, so no caller can change it for the next one. A value is
    kept when it comes a second time: values that never repeat do not take the place of
    those that do. When full, it starts again.
    """

    __slots__ = ("_choose", "_results", "_seen")

    def __init__(self, choose: Callable[[str, Sequence[str]], str | None]) -> None:
        self._choose = choose
        self._results: dict[tuple[str, tuple[str, ...]], str | None] = {}
        #: Hashes of values seen once. Starts again when full, too.
        self._seen: set[int] = set()

    def __call__(self, header: str, offers: tuple[str, ...]) -> str | None:
        key = (header, offers)
        result = self._results.get(key, _ABSENT)
        if result is not _ABSENT:
            return result
        result = self._choose(header, offers)
        if len(header) <= _MAX_LENGTH:
            seen = hash(key)
            if seen in self._seen:
                if len(self._results) >= _MAX_RESULTS:
                    self._results.clear()
                self._results[key] = result
            else:
                if len(self._seen) >= _MAX_RESULTS:
                    self._seen.clear()
                self._seen.add(seen)
        return result

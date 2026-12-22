"""Sensitive-data redaction.

:class:`RedactSecrets` scrubs a record before it reaches the backend, in two ways:

* **By key.** The value of any ``extra`` key that names a credential is replaced,
  at every nesting level (dicts, lists, tuples, sets).
* **By shape.** The message, every string value, and the exception text and
  traceback are searched for things that look like credentials: bearer and basic
  tokens, JWTs, ``token=...`` in a query string, passwords in a URL, card numbers.

It is a safety net, not a guarantee: it cannot recognise a secret that has neither a
telling name nor a telling shape. Do not log credentials on purpose.

Place it after every processor that adds fields (``ContextvarsProcessor``), because
it only sees what is on the record when it runs.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping
from re import Pattern
from typing import Any

from .._render import CIRCULAR, MAX_DEPTH, TOO_DEEP
from ..backends import ExceptionInfo, LogEvent

# Key names, matched case-insensitively against the whole key. The leading ``.*``
# accepts prefixes ("db_password", "X-Api-Key", "userPassword"); nothing is accepted
# after the word, so "password_hint" and "token_count" are left alone.
_DEFAULT_KEY_PATTERNS = (
    r"(?i).*(?:password|passwd|passphrase)",
    r"(?i)(?:.*[_\-.\s])?pwd",
    r"(?i).*secret",
    r"(?i).*secret[_-]?(?:access[_-]?)?key",
    r"(?i).*api[_-]?key",
    r"(?i)(?:.*[_\-.\s])?token",
    r"(?i).*(?:access|refresh|auth|id|bearer|csrf|xsrf|session|api)[_-]?token",
    r"(?i).*authorization",
    r"(?i).*session[_-]?id",
    r"(?i).*cookies?",
    r"(?i).*(?:private|signing|encryption)[_-]?key",
    r"(?i).*credentials?",
    r"(?i).*credit[_-]?card",
    r"(?i).*card[_-]?number",
    r"(?i)cv[vc]2?",
    r"(?i)ssn",
)

# Text patterns, run on attacker-controlled input: every repetition that could restart
# is bounded or anchored, so matching stays linear. When a pattern has a
# group named ``keep``, that part survives and the rest of the match is replaced;
# otherwise the whole match is.
_DEFAULT_TEXT_PATTERNS = (
    # Authorization: Bearer <token>
    r"(?i)(?:Bearer\s+)([A-Za-z0-9._~+/\-]{20,}=*)",
    # Authorization: Basic <base64>
    r"(?i)(?P<keep>\bauthorization['\"]?\s*[:=]\s*['\"]?basic\s+)[A-Za-z0-9+/_\-]+=*",
    # JWT-shaped triple (eyJ.eyJ.signature)
    r"(?<![A-Za-z0-9_\-])(eyJ[A-Za-z0-9_\-]+\.eyJ[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+)",
    # key=value in a query string, a form body or a DSN
    r"(?i)(?P<keep>\b(?:[a-z0-9]{1,40}[_-]){0,6}(?:password|passwd|pwd|secret|token|api[_-]?key"
    r"|signature|sig)=)[^&\s\"',;)]+",
    # scheme://user:password@host
    r"(?P<keep>\b[A-Za-z][A-Za-z0-9+.\-]{0,30}://[^\s/:@]{0,256}:)[^\s/@]+(?=@)",
)

# Long digit runs. In the message every one is masked; elsewhere only those that pass
# the Luhn check are, so timestamps and numeric ids in ``extra`` stay readable.
_CARD = re.compile(r"\b\d{13,19}\b")


def _luhn(digits: str) -> bool:
    total = 0
    for position, char in enumerate(reversed(digits)):
        value = int(char)
        if position % 2:
            value = value * 2 - 9 if value > 4 else value * 2
        total += value
    return total % 10 == 0


class RedactSecrets:
    """Processor that scrubs sensitive values from records.

    Args:
        marker: String the redacted values are replaced with.
            Default: ``"[REDACTED]"``.
        key_patterns: Iterable of regex patterns matched (``fullmatch``)
            against keys in ``record.extra``. Matching keys' *values* are
            replaced with ``marker``. Replaces the defaults; pass ``[]`` to
            disable key-based redaction.
        message_patterns: Iterable of regex patterns applied to
            ``record.message`` and to other text (see ``scrub_values``). Each
            match is replaced with ``marker``, except for a group named
            ``keep``. Replaces the defaults; pass ``[]`` to disable text
            redaction.
        recurse: When ``True`` (default) nested dicts, lists, tuples and
            sets in ``extra`` are searched too.
        scrub_values: When ``True`` (default) the text patterns are also
            applied to the values in ``extra`` and to the exception message
            and traceback, not only to the message.

    If this processor fails, the service withholds the record's content instead of
    writing it unredacted.
    """

    __slots__ = (
        "_default_text",
        "_key_cache",
        "_key_res",
        "_marker",
        "_message_res",
        "_recurse",
        "_scrub_values",
    )

    #: Read by :class:`~lauren.logging.LoggingService`: never skip this processor.
    fail_closed = True

    def __init__(
        self,
        *,
        marker: str = "[REDACTED]",
        key_patterns: Iterable[str] | None = None,
        message_patterns: Iterable[str] | None = None,
        recurse: bool = True,
        scrub_values: bool = True,
    ) -> None:
        keys = _DEFAULT_KEY_PATTERNS if key_patterns is None else tuple(key_patterns)
        # Compiled one by one: Python rejects the inline ``(?i)`` flag in the
        # middle of a pattern, so they cannot be joined with ``|``.
        self._key_res: tuple[Pattern[str], ...] = tuple(re.compile(p) for p in keys)
        self._default_text = message_patterns is None
        texts = _DEFAULT_TEXT_PATTERNS if message_patterns is None else message_patterns
        self._message_res: tuple[Pattern[str], ...] = tuple(re.compile(p) for p in texts)
        self._marker = marker
        self._recurse = bool(recurse)
        self._scrub_values = bool(scrub_values)
        # Keys repeat on every record, so remember the verdicts (bounded).
        self._key_cache: dict[str, bool] = {}

    def __call__(self, record: LogEvent) -> LogEvent:
        changes: dict[str, Any] = {}
        extra = self._scrub_mapping(record.extra, 0, frozenset())
        if extra is not record.extra:
            changes["extra"] = extra
        message = self._scrub_text(record.message, every_digit_run=True)
        if message != record.message:
            changes["message"] = message
        if self._scrub_values and (record.exception is not None or record.exc_info is not None):
            self._scrub_exception(record, changes)
        # Hot path: nothing matched, so return the record itself.
        return record.evolve(**changes) if changes else record

    # ---- internals -----------------------------------------------------

    def _scrub_exception(self, record: LogEvent, changes: dict[str, Any]) -> None:
        info = record.exception
        if info is None and record.exc_info is not None:
            info = ExceptionInfo.from_exception(record.exc_info)
        if info is None:
            return
        message = self._scrub_text(info.message)
        trace = self._scrub_text(info.traceback)
        if message == info.message and trace == info.traceback:
            return
        # The live exception still holds the secret, and a backend would format it.
        changes["exc_info"] = None
        changes["exception"] = ExceptionInfo(type=info.type, message=message, traceback=trace, cause=None)

    def _scrub_mapping(self, payload: Mapping[Any, Any], depth: int, seen: frozenset[int]) -> Any:
        seen = seen | {id(payload)}
        out: dict[Any, Any] = {}
        changed = False
        for key, value in list(payload.items()):
            if self._key_matches(key):
                new: Any = self._marker
            else:
                new = self._scrub_value(value, depth + 1, seen)
            changed = changed or new is not value
            out[key] = new
        return out if changed else payload

    def _scrub_value(self, value: Any, depth: int, seen: frozenset[int]) -> Any:
        if value is None or isinstance(value, (bool, int, float)):
            return value
        if isinstance(value, str):
            if not self._scrub_values:
                return value
            text = self._scrub_text(value)
            return value if text == value else text
        if isinstance(value, (Mapping, list, tuple, set, frozenset)):
            return self._scrub_container(value, depth, seen) if self._recurse else value
        if not self._scrub_values:
            return value
        # Any other object is written as ``str(value)``: check what that shows.
        try:
            shown = (
                bytes(value).decode("utf-8", "replace")
                if isinstance(value, (bytes, bytearray))
                else str(value)
            )
        except Exception:
            return value  # the backend writes a placeholder for it
        text = self._scrub_text(shown)
        return value if text == shown else text

    def _scrub_container(self, value: Any, depth: int, seen: frozenset[int]) -> Any:
        if id(value) in seen:
            return CIRCULAR
        if depth >= MAX_DEPTH:
            return TOO_DEEP
        if isinstance(value, Mapping):
            return self._scrub_mapping(value, depth, seen)
        seen = seen | {id(value)}
        items = list(value)
        if len(items) == 2 and self._key_matches(items[0]) and isinstance(value, tuple):
            # A header pair: ("authorization", "...") or (b"cookie", b"...").
            return (items[0], self._marker)
        scrubbed = [self._scrub_value(item, depth + 1, seen) for item in items]
        if all(new is old for new, old in zip(scrubbed, items, strict=True)):
            return value
        return tuple(scrubbed) if isinstance(value, tuple) else scrubbed

    def _key_matches(self, key: object) -> bool:
        if isinstance(key, (bytes, bytearray)):
            key = bytes(key).decode("latin-1")
        if not isinstance(key, str):
            return False
        verdict = self._key_cache.get(key)
        if verdict is None:
            verdict = any(rx.fullmatch(key) for rx in self._key_res)
            if len(self._key_cache) < 4096:
                self._key_cache[key] = verdict
        return verdict

    def _scrub_text(self, text: str, *, every_digit_run: bool = False) -> str:
        for rx in self._message_res:
            text = rx.sub(self._replace, text)
        if self._default_text:
            text = _CARD.sub(self._card_replacer(every_digit_run), text)
        return text

    def _replace(self, match: re.Match[str]) -> str:
        kept = match.groupdict().get("keep") or ""
        return kept + self._marker

    def _card_replacer(self, every_run: bool) -> Callable[[re.Match[str]], str]:
        def replace(match: re.Match[str]) -> str:
            digits = match.group()
            return self._marker if every_run or _luhn(digits) else digits

        return replace


__all__ = ["RedactSecrets"]

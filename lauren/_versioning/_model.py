"""Version values, the neutral sentinel and the ``Deprecation`` policy (private)."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date, datetime, time, timezone
from email.utils import format_datetime
from typing import Any, Final, Literal, final

from ..exceptions import StartupError

#: Marker attributes ``@version`` / ``@deprecated`` set on their target.
VERSION_META = "__lauren_version__"
DEPRECATION_META = "__lauren_deprecation__"

#: What a version may look like: it travels in URLs, header lists and media-type parameters.
_VERSION = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._~-]*[A-Za-z0-9])?")
_DIGITS = re.compile(r"(\d+)")

AfterSunset = Literal["serve", "warn", "gone"]
AFTER_SUNSET: tuple[str, ...] = ("serve", "warn", "gone")


@final
class VersionNeutral:
    """The type of ``VERSION_NEUTRAL``: a route served for every version and without one."""

    _instance: VersionNeutral | None = None

    def __new__(cls) -> VersionNeutral:
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __repr__(self) -> str:
        return "VERSION_NEUTRAL"

    def __reduce__(self) -> str:
        return "VERSION_NEUTRAL"


#: Declares a route that answers for every version and for requests without one.
VERSION_NEUTRAL: Final = VersionNeutral()


def is_version(value: Any) -> bool:
    """Whether ``value`` is a usable version string (letters, digits, ``.``, ``_``, ``~``, ``-``)."""
    return isinstance(value, str) and _VERSION.fullmatch(value) is not None


def version_problem(values: Iterable[Any]) -> str | None:
    """Why ``values`` cannot be declared as versions, or ``None``."""
    for value in values:
        if value is VERSION_NEUTRAL or is_version(value):
            continue
        if not isinstance(value, str):
            return f"versions are strings such as '2' (or VERSION_NEUTRAL), got {value!r}"
        return (
            f"{value!r} is not a valid version: use letters, digits, '.', '_', '~' and '-' "
            "('2', '2.1', '2026-11-28')"
        )
    return None


def natural_key(version: str) -> tuple[tuple[tuple[int, int, str], ...], str]:
    """Sort key ordering ``"2"`` before ``"10"`` and dates chronologically.

    The version itself breaks ties (``"1.0"`` and ``"1.00"``), so the order never depends on
    declaration order.
    """
    parts = tuple(
        (0, int(part), "") if part.isdigit() else (1, 0, part) for part in _DIGITS.split(version) if part
    )
    return parts, version


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _instant(value: date | datetime) -> datetime:
    """``value`` as an aware UTC datetime (a plain date is its midnight UTC)."""
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc)
    return datetime.combine(value, time.min, tzinfo=timezone.utc)


def _invalid(message: str, **detail: Any) -> StartupError:
    return StartupError(f"invalid deprecation: {message}", detail={"reason": "invalid_deprecation", **detail})


def _check_instant(name: str, value: Any) -> None:
    if value is None:
        return
    if not isinstance(value, date):
        raise _invalid(f"{name} must be a date or an aware datetime, got {value!r}", field=name)
    if isinstance(value, datetime) and value.tzinfo is None:
        raise _invalid(f"{name}={value!r} has no timezone; pass an aware datetime or a date", field=name)


def _check_link(value: Any) -> None:
    ok = (
        isinstance(value, str)
        and value.isascii()
        and not any(ch.isspace() or ord(ch) < 33 or ord(ch) == 127 or ch in '<>"\\' for ch in value)
        and (value.startswith(("https://", "http://")) or (value.startswith("/") and value[1:2] != "/"))
        and value.partition("://")[2 if "://" in value else 0] != ""
    )
    if not ok:
        raise _invalid(
            f"link must be an http(s) URL or an absolute path (percent-encoded), got {value!r}", field="link"
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class Deprecation:
    """When and how a route (or a whole version) is retired.

    ``on`` is when it is — or will be — deprecated (the ``Deprecation`` header, RFC 9745) and
    ``sunset`` when it stops being served (``Sunset``, RFC 8594); a plain ``date`` means midnight
    UTC. ``link`` points to migration documentation (``Link: <...>; rel="deprecation"``) and
    ``successor`` names the replacing route — a route name or a handler reference — for a
    ``rel="successor-version"`` link (RFC 5829). ``after_sunset`` decides what happens once
    ``sunset`` has passed: ``"serve"`` (keep answering), ``"warn"`` (answer, and log one warning
    per route) or ``"gone"`` (410). Without dates only the OpenAPI document changes.

    An inconsistent value raises :class:`~lauren.exceptions.StartupError`
    (``reason="invalid_deprecation"``).
    """

    on: date | datetime | None = None
    sunset: date | datetime | None = None
    link: str | None = None
    successor: str | Callable[..., Any] | None = None
    after_sunset: AfterSunset = "serve"

    def __post_init__(self) -> None:
        _check_instant("on", self.on)
        _check_instant("sunset", self.sunset)
        if self.on is not None and self.sunset is not None and _instant(self.sunset) < _instant(self.on):
            raise _invalid(f"sunset ({self.sunset}) is earlier than on ({self.on})", field="sunset")
        if self.link is not None:
            _check_link(self.link)
        if self.successor is not None and not callable(self.successor):
            if not isinstance(self.successor, str) or not self.successor:
                raise _invalid(
                    f"successor must be a route name or a handler reference, got {self.successor!r}",
                    field="successor",
                )
        if self.after_sunset not in AFTER_SUNSET:
            raise _invalid(
                f"after_sunset must be one of {', '.join(map(repr, AFTER_SUNSET))}, got {self.after_sunset!r}",
                field="after_sunset",
            )
        if self.after_sunset != "serve" and self.sunset is None:
            raise _invalid(f"after_sunset={self.after_sunset!r} needs a sunset date", field="after_sunset")

    @property
    def sunset_at(self) -> datetime | None:
        """``sunset`` as an aware UTC datetime."""
        return None if self.sunset is None else _instant(self.sunset)

    def headers(self) -> tuple[tuple[str, str], ...]:
        """The fixed ``Deprecation`` / ``Sunset`` headers (the links are separate)."""
        out: list[tuple[str, str]] = []
        if self.on is not None:
            # An RFC 9651 structured-field Date.
            out.append(("deprecation", f"@{int(_instant(self.on).timestamp())}"))
        if self.sunset is not None:
            out.append(("sunset", format_datetime(_instant(self.sunset), usegmt=True)))
        return tuple(out)

    def link_header(self) -> str | None:
        """The ``Link`` value of the migration documentation."""
        return None if self.link is None else f'<{self.link}>; rel="deprecation"; type="text/html"'


__all__ = [
    "AFTER_SUNSET",
    "AfterSunset",
    "DEPRECATION_META",
    "Deprecation",
    "VERSION_META",
    "VERSION_NEUTRAL",
    "VersionNeutral",
    "is_version",
    "natural_key",
    "version_problem",
]

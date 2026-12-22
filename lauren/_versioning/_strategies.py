"""Where a request carries its API version, and the ``versioning=`` option (private).

Each strategy turns a request into the *candidate* versions it asks for, best first: one for a
header, a query parameter or a custom extractor, possibly several for ``Accept``. Extraction never
raises on client input — a value nobody declared is simply an unsupported version.
"""

from __future__ import annotations

import inspect
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, NamedTuple

from .._codecs._accept import _QVALUE, _split_quoted, _valid_range
from ..exceptions import (
    BadRequestError,
    HTTPError,
    NotAcceptableError,
    RouteNotFoundError,
    StartupError,
)
from ._model import Deprecation, is_version

#: The error class of each status ``on_unsupported=`` accepts.
UNSUPPORTED_ERRORS: dict[int, type[HTTPError]] = {
    400: BadRequestError,
    404: RouteNotFoundError,
    406: NotAcceptableError,
}
#: Media ranges with a version considered per ``Accept`` header (each may cost one route lookup).
_MAX_CANDIDATES = 8
_TOKEN = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
_QUERY_NAME = re.compile(r"[A-Za-z0-9._~-]+")


class WireVersion(NamedTuple):
    """How a client sends a version: ``("header" | "query" | "accept", name, value)``."""

    location: str
    name: str
    value: str


def invalid_versioning(message: str, **detail: Any) -> StartupError:
    return StartupError(f"invalid versioning: {message}", detail={"reason": "invalid_versioning", **detail})


@dataclass(frozen=True, slots=True)
class Strategy:
    """One way to read the version of a request."""

    kind: str = "custom"
    #: Request headers the choice depends on (``Vary``).
    vary: tuple[str, ...] = ()
    #: Status of the unsupported-version error.
    status: int = 400

    def candidates(self, request: Any) -> tuple[str, ...]:
        raise NotImplementedError  # pragma: no cover - abstract

    def wire(self, version: str) -> WireVersion | None:
        """What a client sends to ask for ``version`` (``None``: only the application knows)."""
        return None

    def describe(self) -> str:
        return self.kind


@dataclass(frozen=True, slots=True)
class UriStrategy(Strategy):
    prefix: str = "v"

    def segment(self, version: str) -> str:
        return f"/{self.prefix}{version}"

    def describe(self) -> str:
        return f"uri ({self.segment('{version}')})"


@dataclass(frozen=True, slots=True)
class HeaderStrategy(Strategy):
    name: str = ""

    def candidates(self, request: Any) -> tuple[str, ...]:
        value = (request.headers.get(self.name) or "").strip()
        return (value,) if value else ()

    def wire(self, version: str) -> WireVersion:
        return WireVersion("header", self.name, version)

    def describe(self) -> str:
        return f"header ({self.name})"


@dataclass(frozen=True, slots=True)
class QueryStrategy(Strategy):
    name: str = ""

    def candidates(self, request: Any) -> tuple[str, ...]:
        values = request.query_params.get(self.name)
        value = values[0].strip() if values else ""
        return (value,) if value else ()

    def wire(self, version: str) -> WireVersion:
        return WireVersion("query", self.name, version)

    def describe(self) -> str:
        return f"query ({self.name})"


def _unquote(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] == '"':
        return re.sub(r"\\(.)", r"\1", value[1:-1])
    return value


def accept_versions(
    header: str | None, read: Callable[[str, Mapping[str, str]], str | None]
) -> tuple[str, ...]:
    """The versions named by an ``Accept`` header, highest ``q`` first (header order breaks ties).

    ``read(media_type, parameters)`` returns the version of one range. Parameters may come in any
    order around ``q``; malformed members and ``q=0`` ranges are skipped, nothing raises.
    """
    if not header:
        return ()
    found: list[tuple[float, int, str]] = []
    for index, member in enumerate(_split_quoted(header, ",")):
        parts = _split_quoted(member, ";")
        media = parts[0].strip()
        type_, sep, subtype = media.lower().partition("/")
        if not sep or not _valid_range(type_, subtype):
            continue
        params: dict[str, str] = {}
        for part in parts[1:]:
            name, eq, value = part.partition("=")
            if eq:
                params.setdefault(name.strip().lower(), _unquote(value))
        q = params.pop("q", "1")
        if not _QVALUE.match(q) or float(q) <= 0:
            continue
        version = read(media, params)
        if version:
            found.append((-float(q), index, version))
    found.sort(key=lambda item: item[:2])
    return tuple(dict.fromkeys(version for _, _, version in found))[:_MAX_CANDIDATES]


@dataclass(frozen=True, slots=True)
class MediaTypeStrategy(Strategy):
    param: str = "version"

    def candidates(self, request: Any) -> tuple[str, ...]:
        name = self.param
        return accept_versions(request.headers.get("accept"), lambda _, params: params.get(name))

    def wire(self, version: str) -> WireVersion:
        return WireVersion("accept", "Accept", f"application/json; {self.param}={version}")

    def describe(self) -> str:
        return f"media type (Accept; {self.param}=)"


@dataclass(frozen=True, slots=True)
class VendorStrategy(Strategy):
    template: str = ""
    pattern: re.Pattern[str] = field(default=re.compile(""), compare=False)
    #: The registered media type a vendor type stands for (its structured-syntax suffix).
    plain: str = "application/json"

    def candidates(self, request: Any) -> tuple[str, ...]:
        def read(media: str, _: Mapping[str, str]) -> str | None:
            match = self.pattern.fullmatch(media)
            return match.group(1) if match is not None else None

        return accept_versions(request.headers.get("accept"), read)

    def wire(self, version: str) -> WireVersion:
        return WireVersion("accept", "Accept", self.template.replace("{version}", version))

    def plain_accept(self, header: str) -> str:
        """``header`` with vendor types spelled as the media type they stand for (for ``produces=``)."""
        return self.pattern.sub(self.plain, header)

    def describe(self) -> str:
        return f"vendor media type ({self.template})"


@dataclass(frozen=True, slots=True)
class CustomStrategy(Strategy):
    extract: Callable[[Any], str | None] = field(kw_only=True)

    def candidates(self, request: Any) -> tuple[str, ...]:
        value = self.extract(request)
        if value is not None and not isinstance(value, str):
            raise TypeError(
                f"the Versioning.custom extractor must return a str or None, got {type(value).__name__}"
            )
        return (value,) if value else ()


def _check_token(name: Any, option: str) -> str:
    if not isinstance(name, str) or not _TOKEN.fullmatch(name):
        raise invalid_versioning(f"{option} must be an HTTP token such as 'X-API-Version', got {name!r}")
    return name


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True, slots=True)
class Versioning:
    """The ``versioning=`` option: how requests carry the API version and which versions exist.

    Build it with a strategy constructor, never directly:

    * :meth:`uri` — a path segment (``/v2/users``);
    * :meth:`header`, :meth:`query` — a request header or query parameter;
    * :meth:`media_type`, :meth:`vendor_media_type` — the ``Accept`` header;
    * :meth:`custom` — a function of the request; :meth:`any_of` — several, in order.

    Options shared by all of them: ``default`` (the version of routes that declare none, and of
    requests that carry none), ``supported`` (an allow-list every declaration is checked against, in
    release order), ``report=True`` (``api-supported-versions`` / ``api-deprecated-versions``
    response headers), ``deprecations`` (version → :class:`~lauren.versioning.Deprecation`) and
    ``clock`` (returns the current aware ``datetime``; for tests of ``after_sunset``). Every
    strategy but ``uri`` also takes ``on_unsupported`` (400, 404 or 406).
    """

    strategies: tuple[Strategy, ...]
    default: str | None = None
    supported: tuple[str, ...] | None = None
    report: bool = False
    deprecations: Mapping[str, Deprecation] = field(default_factory=dict)
    clock: Callable[[], datetime] = _utcnow
    on_unsupported: int | None = None

    def __post_init__(self) -> None:
        if not self.strategies or not all(isinstance(s, Strategy) for s in self.strategies):
            raise invalid_versioning("use a constructor such as Versioning.uri() or Versioning.header(...)")
        if self.default is not None and not is_version(self.default):
            raise invalid_versioning(f"default must be a version string such as '1', got {self.default!r}")
        if self.supported is not None:
            if isinstance(self.supported, (str, bytes)) or not isinstance(self.supported, Iterable):
                raise invalid_versioning(f"supported must be a list of versions, got {self.supported!r}")
            supported = tuple(self.supported)
            if not supported or not all(is_version(v) for v in supported):
                raise invalid_versioning(f"supported must be a list of version strings, got {supported!r}")
            if len(set(supported)) != len(supported):
                raise invalid_versioning(f"supported lists a version twice: {supported!r}")
            object.__setattr__(self, "supported", supported)
            if self.default is not None and self.default not in supported:
                raise invalid_versioning(f"default {self.default!r} is not in supported {supported!r}")
        if not isinstance(self.report, bool):
            raise invalid_versioning(f"report must be a bool, got {self.report!r}")
        if not isinstance(self.deprecations, Mapping) or any(
            not is_version(k) or not isinstance(v, Deprecation) for k, v in self.deprecations.items()
        ):
            raise invalid_versioning("deprecations must map version strings to Deprecation(...) values")
        object.__setattr__(self, "deprecations", dict(self.deprecations))
        if not callable(self.clock):
            raise invalid_versioning("clock must be a function returning an aware datetime")
        if self.on_unsupported is not None and self.on_unsupported not in UNSUPPORTED_ERRORS:
            raise invalid_versioning(f"on_unsupported must be 400, 404 or 406, got {self.on_unsupported!r}")

    @property
    def is_uri(self) -> bool:
        """Whether the version is a path segment (each version is then a distinct route)."""
        return isinstance(self.strategies[0], UriStrategy)

    @classmethod
    def uri(
        cls,
        prefix: str = "v",
        *,
        default: str | None = None,
        supported: Iterable[str] | None = None,
        report: bool = False,
        deprecations: Mapping[str, Deprecation] | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> Versioning:
        """Version by path segment, after the global prefix: ``/api/v2/users``.

        A version nobody serves is an ordinary 404. ``default`` only names the version of routes
        that declare none — a path without the segment reaches ``VERSION_NEUTRAL`` routes only.
        """
        if not isinstance(prefix, str) or (prefix and not _QUERY_NAME.fullmatch(prefix)):
            raise invalid_versioning(f"prefix must be a plain path piece such as 'v', got {prefix!r}")
        return cls._build(
            (UriStrategy("uri", (), 404, prefix),), default, supported, report, deprecations, clock
        )

    @classmethod
    def header(
        cls,
        name: str = "X-API-Version",
        *,
        default: str | None = None,
        supported: Iterable[str] | None = None,
        report: bool = False,
        deprecations: Mapping[str, Deprecation] | None = None,
        clock: Callable[[], datetime] | None = None,
        on_unsupported: int | None = None,
    ) -> Versioning:
        """Version by request header; responses get ``Vary: <name>``. Unsupported: 400."""
        _check_token(name, "the header name")
        strategy = HeaderStrategy("header", (name,), 400, name)
        return cls._build((strategy,), default, supported, report, deprecations, clock, on_unsupported)

    @classmethod
    def query(
        cls,
        name: str = "api-version",
        *,
        default: str | None = None,
        supported: Iterable[str] | None = None,
        report: bool = False,
        deprecations: Mapping[str, Deprecation] | None = None,
        clock: Callable[[], datetime] | None = None,
        on_unsupported: int | None = None,
    ) -> Versioning:
        """Version by query parameter (the first value counts). Unsupported: 400."""
        if not isinstance(name, str) or not _QUERY_NAME.fullmatch(name):
            raise invalid_versioning(f"the query parameter name is not URL-safe: {name!r}")
        strategy = QueryStrategy("query", (), 400, name)
        return cls._build((strategy,), default, supported, report, deprecations, clock, on_unsupported)

    @classmethod
    def media_type(
        cls,
        param: str = "version",
        *,
        default: str | None = None,
        supported: Iterable[str] | None = None,
        report: bool = False,
        deprecations: Mapping[str, Deprecation] | None = None,
        clock: Callable[[], datetime] | None = None,
        on_unsupported: int | None = None,
    ) -> Versioning:
        """Version by ``Accept`` parameter: ``application/json; version=2``. Unsupported: 406."""
        name = _check_token(param, "param").lower()
        if name == "q":
            raise invalid_versioning("param='q' is the Accept quality value; pick another name")
        strategy = MediaTypeStrategy("media_type", ("Accept",), 406, name)
        return cls._build((strategy,), default, supported, report, deprecations, clock, on_unsupported)

    @classmethod
    def vendor_media_type(
        cls,
        template: str,
        *,
        default: str | None = None,
        supported: Iterable[str] | None = None,
        report: bool = False,
        deprecations: Mapping[str, Deprecation] | None = None,
        clock: Callable[[], datetime] | None = None,
        on_unsupported: int | None = None,
    ) -> Versioning:
        """Version by vendor type: ``"application/vnd.acme.v{version}+json"``. Unsupported: 406."""
        before, slot, after = template.partition("{version}") if isinstance(template, str) else ("", "", "")
        type_, sep, subtype = f"{before}0{after}".partition("/")
        if not slot or not sep or not _TOKEN.fullmatch(type_) or not _TOKEN.fullmatch(subtype):
            raise invalid_versioning(
                "the vendor media type needs exactly one {version} in its subtype, such as "
                f"'application/vnd.acme.v{{version}}+json'; got {template!r}"
            )
        if "/" not in before:
            raise invalid_versioning(f"{{version}} belongs in the subtype of {template!r}")
        pattern = re.compile(
            re.escape(before) + r"([A-Za-z0-9](?:[A-Za-z0-9._~-]*[A-Za-z0-9])?)" + re.escape(after),
            re.IGNORECASE,
        )
        suffix = after.rpartition("+")[2] if "+" in after else "json"
        strategy = VendorStrategy(
            "vendor_media_type", ("Accept",), 406, template, pattern, f"application/{suffix.lower()}"
        )
        return cls._build((strategy,), default, supported, report, deprecations, clock, on_unsupported)

    @classmethod
    def custom(
        cls,
        extract: Callable[[Any], str | None],
        *,
        vary: Iterable[str] = (),
        default: str | None = None,
        supported: Iterable[str] | None = None,
        report: bool = False,
        deprecations: Mapping[str, Deprecation] | None = None,
        clock: Callable[[], datetime] | None = None,
        on_unsupported: int | None = None,
    ) -> Versioning:
        """Version by ``extract(request) -> str | None``: sync, pure and cheap — it runs per request.

        List the request headers it reads in ``vary`` so shared caches keep the versions apart.
        """
        if not callable(extract):
            raise invalid_versioning(f"custom(extract) needs a function of the request, got {extract!r}")
        if inspect.iscoroutinefunction(extract) or inspect.iscoroutinefunction(
            getattr(extract, "__call__", None)
        ):
            raise invalid_versioning("custom(extract) must be a sync function: it runs during routing")
        if isinstance(vary, (str, bytes)):
            raise invalid_versioning(f"vary must be a list of header names, got {vary!r}")
        names = tuple(_check_token(name, "vary") for name in vary)
        strategy = CustomStrategy("custom", names, 400, extract=extract)
        return cls._build((strategy,), default, supported, report, deprecations, clock, on_unsupported)

    @classmethod
    def any_of(
        cls,
        *strategies: Versioning,
        default: str | None = None,
        supported: Iterable[str] | None = None,
        report: bool = False,
        deprecations: Mapping[str, Deprecation] | None = None,
        clock: Callable[[], datetime] | None = None,
        on_unsupported: int | None = None,
    ) -> Versioning:
        """Try several strategies in order; the first that yields a version decides.

        ``uri`` cannot be combined, and the shared options go on ``any_of`` itself.
        """
        flat: list[Strategy] = []
        for item in strategies:
            if not isinstance(item, Versioning):
                raise invalid_versioning(f"any_of takes Versioning.<strategy>(...) values, got {item!r}")
            if item.is_uri:
                raise invalid_versioning("Versioning.uri cannot be combined in any_of")
            if item != Versioning(item.strategies):
                raise invalid_versioning("pass default=, supported=, report=, ... to any_of itself")
            flat.extend(item.strategies)
        if len(flat) < 2:
            raise invalid_versioning("any_of needs at least two strategies")
        return cls._build(tuple(flat), default, supported, report, deprecations, clock, on_unsupported)

    @classmethod
    def _build(
        cls,
        strategies: tuple[Strategy, ...],
        default: str | None,
        supported: Iterable[str] | None,
        report: bool,
        deprecations: Mapping[str, Deprecation] | None,
        clock: Callable[[], datetime] | None,
        on_unsupported: int | None = None,
    ) -> Versioning:
        return cls(
            strategies,
            default,
            supported,  # type: ignore[arg-type]  # normalised to a tuple in __post_init__
            report,
            deprecations if deprecations is not None else {},
            clock if clock is not None else _utcnow,
            on_unsupported,
        )


__all__ = [
    "Strategy",
    "UNSUPPORTED_ERRORS",
    "UriStrategy",
    "VendorStrategy",
    "Versioning",
    "WireVersion",
    "accept_versions",
    "invalid_versioning",
]

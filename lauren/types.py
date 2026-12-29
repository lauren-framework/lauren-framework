"""Public type definitions — Scope, State, Request, Response, ExecutionContext."""

from __future__ import annotations

import enum
import functools
import json as jsonlib
import threading
from dataclasses import dataclass, field
from datetime import datetime
from types import MappingProxyType
from typing import (
    Annotated,
    Any,
    AsyncIterable,
    AsyncIterator,
    Awaitable,
    Callable,
    Iterable,
    Iterator,
    Literal,
    Mapping,
    Protocol,
    Self,
    Sequence,
    TypeVar,
    Union,
    get_args,
    get_origin,
    overload,
    runtime_checkable,
)
from urllib.parse import quote, unquote_plus

from ._disconnect import TRUNCATED_BODY_MESSAGE, Shield, ensure_watcher, peek_disconnect
from ._config._secret import REDACTED, is_secret
from ._forms._config import MultipartConfig
from ._forms._upload import _UploadStorage
from ._http._disposition import clean_filename, content_disposition
from ._http._fields import COMMON_MEDIA_TYPES, COMMON_NAMES, check_cookie, check_field
from ._http._early_hints import Link, check_links
from ._http._validators import (
    CONDITIONAL_HEADERS,
    evaluate_conditions,
    format_etag,
    format_http_date,
    parse_http_date,
    precondition_failed,
    to_utc_seconds,
)
from ._metadata import _UNSET, MetadataKey, MetadataSetKey, StateKey, read_metadata
from ._sse_wire import event_line, id_line, json_line, value_lines
from ._urls._url import (
    DEFAULT_PORTS,
    PATH_SAFE,
    URL,
    UrlAccess,
    compose_origin,
    encode_non_ascii,
    join_root,
    parse_authority,
    query_text,
)
from .exceptions import (
    BadRequestError,
    ExtractorError,
    HTTPError,
    MissingStateError,
    RequestBodyTooLarge,
    StateTypeError,
)

T = TypeVar("T")


class Scope(enum.IntEnum):
    """DI scope values, ordered from narrowest to widest.

    Scopes form a total order on *lifetime width*:

    * ``TRANSIENT`` (0) — a fresh instance on every resolution. Narrowest.
    * ``REQUEST``   (1) — one instance per in-flight request.
    * ``SINGLETON`` (2) — one instance per application. Widest.

    The numeric ordering is what the DI compiler uses to detect *scope
    narrowing violations* without any bespoke lookup table. A dependent
    whose scope value is **greater than** its dependency's scope value
    would outlive that dependency and therefore constitutes a violation:

    >>> Scope.SINGLETON > Scope.REQUEST    # singleton -> request
    True
    >>> Scope.REQUEST > Scope.TRANSIENT    # request -> transient
    True
    >>> Scope.TRANSIENT > Scope.SINGLETON  # transient -> singleton (ok)
    False

    Prefer :attr:`label` over ``str(scope)`` when producing human-readable
    output — it yields the stable lowercase name (``"singleton"``,
    ``"request"``, ``"transient"``) that tests and logs rely on, and
    does not depend on the ``IntEnum`` ``__str__`` formatting which
    varies between Python 3.11 and 3.12.
    """

    TRANSIENT = 0
    REQUEST = 1
    SINGLETON = 2

    @property
    def label(self) -> str:
        """Return the lowercase name (``"singleton"``, ``"request"``,
        ``"transient"``).

        Used in error messages and structured error details so they
        remain stable regardless of ``IntEnum``'s ``__str__`` output
        across Python versions.
        """
        return self.name.lower()

    def __str__(self) -> str:  # pragma: no cover - trivial
        # Keep repr/str stable and human-friendly (``"Scope.SINGLETON"``
        # via ``repr`` is fine, but printing the bare label is more
        # useful in logs and aligns with the legacy str-enum behaviour
        # that downstream code may format-interpolate).
        return self.label


# ---------------------------------------------------------------------------
# Headers
# ---------------------------------------------------------------------------


class Headers(Mapping[str, str]):
    """Case-insensitive, ordered, multi-value header container.

    The primary lookup returns the first value for simplicity; use
    :meth:`getall` to retrieve every value for a header name.
    """

    __slots__ = ("_items",)

    def __init__(self, items: list[tuple[str, str]] | None = None) -> None:
        self._items: list[tuple[str, str]] = [(k.lower(), v) for k, v in (items or [])]

    @classmethod
    def _from_asgi(cls, raw: Iterable[tuple[bytes, bytes]]) -> "Headers":
        """Decode an ASGI scope's header pairs in one pass."""
        self = cls.__new__(cls)
        self._items = [(k.decode("latin-1").lower(), v.decode("latin-1")) for k, v in raw]
        return self

    def __getitem__(self, key: str) -> str:
        key = key.lower()
        for k, v in self._items:
            if k == key:
                return v
        raise KeyError(key)

    def __iter__(self):  # pragma: no cover - trivial
        seen = set()
        for k, _ in self._items:
            if k not in seen:
                seen.add(k)
                yield k

    def __len__(self) -> int:
        return len({k for k, _ in self._items})

    def __contains__(self, key: object) -> bool:
        if not isinstance(key, str):
            return False
        key = key.lower()
        return any(k == key for k, _ in self._items)

    def get(self, key: str, default: Any = None) -> Any:
        # Not through ``self[key]``: most lookups miss, and raising costs more than looking.
        key = key.lower()
        for k, v in self._items:
            if k == key:
                return v
        return default

    def getall(self, key: str) -> list[str]:
        key = key.lower()
        return [v for k, v in self._items if k == key]

    def raw(self) -> list[tuple[str, str]]:
        return list(self._items)

    def mutable_copy(self) -> "MutableHeaders":
        return MutableHeaders._of(list(self._items))


class MutableHeaders(Headers):
    """Mutable variant used when building responses.

    A :class:`Response` keeps its headers in one, so this is where they are
    checked: a name that is not a token, and a value with a control character
    (such as CR, LF or NUL) or a character outside latin-1, raise :class:`ValueError`.
    """

    def __init__(self, items: list[tuple[str, str]] | None = None) -> None:
        super().__init__(items)
        for name, value in self._items:
            # The usual case inline: no call for a header that is plainly valid.
            if (
                name not in COMMON_NAMES
                or value.__class__ is not str
                or not value.isascii()
                or not value.isprintable()
            ):
                check_field(name, value)

    @classmethod
    def _of(cls, items: list[tuple[str, str]]) -> Self:
        """Wrap ``items`` as they are: lower-cased and checked already. The list is not copied."""
        self = cls.__new__(cls)
        self._items = items
        return self

    def set(self, key: str, value: str) -> None:
        key_l = key.lower()
        check_field(key_l, value)
        self._items = [(k, v) for k, v in self._items if k != key_l]
        self._items.append((key_l, value))

    def append(self, key: str, value: str) -> None:
        key_l = key.lower()
        check_field(key_l, value)
        self._items.append((key_l, value))

    def delete(self, key: str) -> None:
        key_l = key.lower()
        self._items = [(k, v) for k, v in self._items if k != key_l]


# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------


class State:
    """Request-scoped state bag with typed accessors.

    Attributes can be set either via attribute-style (``state.user = u``) or
    with :meth:`set`. Typed retrieval helps middleware/handlers avoid silent
    type errors. A :class:`~lauren.StateKey` gives a slot a name *and* a type:
    ``state[CurrentUser] = user`` stores under the key's name and
    ``state[CurrentUser]`` reads it back (raising the key's ``on_missing`` —
    :class:`MissingStateError` by default — when absent). Item access, ``in``,
    :meth:`get`, :meth:`set` and :meth:`has` accept a key or a plain string.
    """

    def __init__(self, initial: Mapping[str, Any] | None = None) -> None:
        object.__setattr__(self, "_data", dict(initial or {}))

    def __getattr__(self, item: str) -> Any:
        data: dict[str, Any] = object.__getattribute__(self, "_data")
        if item in data:
            return data[item]
        raise AttributeError(item)

    def __setattr__(self, key: str, value: Any) -> None:
        object.__getattribute__(self, "_data")[key] = value

    @overload
    def __getitem__(self, key: StateKey[T]) -> T: ...
    @overload
    def __getitem__(self, key: str) -> Any: ...
    def __getitem__(self, key: Any) -> Any:
        data: dict[str, Any] = self._data  # type: ignore[attr-defined]
        if isinstance(key, StateKey):
            try:
                return data[key.name]
            except KeyError:
                raise key.missing_error() from None
        try:
            return data[key]
        except KeyError:
            raise MissingStateError(f"required state key {key!r} is missing", detail={"key": key}) from None

    @overload
    def __setitem__(self, key: StateKey[T], value: T) -> None: ...
    @overload
    def __setitem__(self, key: str, value: Any) -> None: ...
    def __setitem__(self, key: StateKey[Any] | str, value: Any) -> None:
        self._data[key.name if isinstance(key, StateKey) else key] = value  # type: ignore[attr-defined]

    def __contains__(self, key: object) -> bool:
        return (key.name if isinstance(key, StateKey) else key) in self._data  # type: ignore[attr-defined]

    @overload
    def set(self, key: StateKey[T], value: T) -> None: ...
    @overload
    def set(self, key: str, value: Any) -> None: ...
    def set(self, key: StateKey[Any] | str, value: Any) -> None:
        self._data[key.name if isinstance(key, StateKey) else key] = value  # type: ignore[attr-defined]

    @overload
    def get(self, key: StateKey[T]) -> T | None: ...
    @overload
    def get(self, key: StateKey[T], default: T) -> T: ...
    @overload
    def get(self, key: str, default: Any = None) -> Any: ...
    def get(self, key: Any, default: Any = None) -> Any:
        return self._data.get(key.name if isinstance(key, StateKey) else key, default)  # type: ignore[attr-defined]

    def has(self, key: StateKey[Any] | str) -> bool:
        return (key.name if isinstance(key, StateKey) else key) in self._data  # type: ignore[attr-defined]

    def get_typed(self, key: str, expected: type[T]) -> T | None:
        val = self._data.get(key)  # type: ignore[attr-defined]
        if val is None:
            return None
        if not isinstance(val, expected):
            raise StateTypeError(
                f"state[{key!r}] is {type(val).__name__}, expected {expected.__name__}",
                detail={"key": key, "expected": expected.__name__},
            )
        return val

    def require(self, key: str, expected: type[T]) -> T:
        if key not in self._data:  # type: ignore[attr-defined]
            raise MissingStateError(f"required state key {key!r} is missing", detail={"key": key})
        val = self.get_typed(key, expected)
        assert val is not None  # require key exists but value may legitimately be falsy
        return val

    def asdict(self) -> dict[str, Any]:
        return dict(self._data)  # type: ignore[attr-defined]


class AppState(State):
    """Read-only application-level state.

    Writes raise :class:`RuntimeError` after the app has been sealed (once
    startup completed). ``StateKey`` item access works as on :class:`State`.
    """

    def __init__(self, initial: Mapping[str, Any] | None = None) -> None:
        super().__init__(initial)
        object.__setattr__(self, "_sealed", False)

    def seal(self) -> None:
        object.__setattr__(self, "_sealed", True)

    def __setattr__(self, key: str, value: Any) -> None:
        if getattr(self, "_sealed", False):
            raise RuntimeError("AppState is sealed and read-only after startup")
        super().__setattr__(key, value)

    @overload
    def __setitem__(self, key: StateKey[T], value: T) -> None: ...
    @overload
    def __setitem__(self, key: str, value: Any) -> None: ...
    def __setitem__(self, key: StateKey[Any] | str, value: Any) -> None:
        if getattr(self, "_sealed", False):
            raise RuntimeError("AppState is sealed and read-only after startup")
        super().__setitem__(key, value)

    @overload
    def set(self, key: StateKey[T], value: T) -> None: ...
    @overload
    def set(self, key: str, value: Any) -> None: ...
    def set(self, key: StateKey[Any] | str, value: Any) -> None:
        if getattr(self, "_sealed", False):
            raise RuntimeError("AppState is sealed and read-only after startup")
        super().set(key, value)


# ---------------------------------------------------------------------------
# Request
# ---------------------------------------------------------------------------


@dataclass
class ClientInfo:
    host: str | None
    port: int | None


@dataclass
class ServerInfo:
    host: str | None
    port: int | None


@dataclass(frozen=True, slots=True)
class ContentConfig:
    """Application-wide request-body content policy.

    Pass it to ``LaurenFactory.create(..., content=ContentConfig(...))`` (or
    ``Lauren(content=...)``). ``strict_content_type`` decides what a JSON body
    parameter — ``Json[T]``, an implicit model body, ``Discriminated[...]`` —
    does with the request's ``Content-Type`` before any body byte is read:

    * ``True`` — only ``application/json`` and ``application/*+json`` (charset
      absent or UTF-8) are accepted; anything else, including a body announced
      by ``Content-Length`` > 0 or ``Transfer-Encoding`` without a
      ``Content-Type``, is rejected with 415
      :class:`~lauren.exceptions.UnsupportedMediaTypeError`. This stops
      cross-site "simple" requests (HTML forms, ``fetch`` in ``no-cors``
      mode) from reaching cookie-authenticated JSON routes.
    * ``"warn"`` — the same check, but mismatches are accepted and logged
      once per route and media type (a bounded number per route), so the
      impact can be measured before switching to ``True``.
    * ``False`` — no check.
    * ``None`` (default) — ``"warn"`` when ``sessions=`` is configured,
      otherwise ``False``. Setting any explicit value also silences the
      startup warning session-enabled apps get.

    The same policy applies to ``Form[...]`` bodies. Routes that declare
    ``consumes=[...]`` and ``UploadFile`` parameters (``multipart/form-data``)
    are always checked.

    * ``malformed_body_status`` — the status of a body that cannot be decoded
      (malformed JSON): ``422`` (default; ``detail.reason`` is
      ``"malformed_body"``) or ``400`` (:class:`~lauren.exceptions.BadRequestError`
      with ``line`` / ``col`` when known).
    * ``codecs`` — extra :class:`~lauren.codecs.Codec` instances, e.g.
      ``[MsgpackCodec()]``. The JSON codec is always present; pass a
      ``JsonCodec(backend="stdlib")`` to configure it.
    * ``default_produces`` — the response media types of routes without
      ``produces=``, in preference order (``("application/json",)``).
    * ``strict_accept`` — answer 406 :class:`~lauren.exceptions.NotAcceptableError`
      when ``Accept`` excludes every ``produces`` entry, instead of serving
      the first one.
    """

    strict_content_type: bool | Literal["warn"] | None = None
    malformed_body_status: int = 422
    codecs: Sequence[Any] = ()
    default_produces: Sequence[str] = ("application/json",)
    strict_accept: bool = False
    multipart: MultipartConfig | None = None

    def __post_init__(self) -> None:
        # Lists are accepted for convenience; retain an immutable snapshot.
        for name in ("codecs", "default_produces"):
            value = getattr(self, name)
            if isinstance(value, list):
                object.__setattr__(self, name, tuple(value))


@dataclass(frozen=True, slots=True)
class DebugConfig:
    """Development error pages, enabled with ``LaurenFactory.create(..., debug=...)``.

    ``debug=True`` is shorthand for ``debug=DebugConfig()``. When an exception
    reaches the framework unhandled (a 500), an allowed client gets a
    read-only report — exception chain, traceback with source context, the
    matched route and its middleware / guard / interceptor chain, the
    extraction plan and a redacted request summary. Clients whose ``Accept``
    prefers ``text/html`` get a self-contained HTML page; others get the
    normal error envelope plus a top-level ``debug`` member.

    * ``include_4xx`` — also attach ``debug.raised_at`` (where the error was
      raised, plus a short traceback) to rendered :class:`~lauren.HTTPError`
      responses of any status.
    * ``allow_remote`` — serve debug output to every client. By default only
      loopback clients (``127.0.0.0/8``, ``::1``) get it; behind a reverse
      proxy on the same host every request looks like loopback, so this is
      **not** a security boundary.
    * ``redact_headers`` / ``redact_query_keys`` — header names and query
      keys whose values are replaced with ``[redacted]``; a name matches when
      it contains one of the entries (case-insensitive).
    * ``source_context`` — source lines shown around each frame's line.
    * ``max_frames`` — innermost frames kept per traceback.
    * ``include_locals`` — show each frame's local variables (``repr``,
      truncated; names matching ``redact_query_keys`` are redacted). Off by
      default because locals routinely hold secrets.

    Never enable debug pages in production: ``create()`` logs a warning
    whenever they are on.
    """

    include_4xx: bool = False
    allow_remote: bool = False
    redact_headers: tuple[str, ...] = (
        "authorization",
        "cookie",
        "set-cookie",
        "proxy-authorization",
        "x-api-key",
    )
    redact_query_keys: tuple[str, ...] = ("token", "password", "secret", "api_key")
    source_context: int = 5
    max_frames: int = 40
    include_locals: bool = False


class Preconditions:
    """The request's conditional headers, read lazily (``request.preconditions``).

    ::

        if not_modified := request.preconditions.check(etag=tag):
            return not_modified            # a ready 304, before the expensive work

    :meth:`check` is the explicit form of what the dispatcher does by itself
    for a ``GET`` / ``HEAD`` response that carries ``ETag`` / ``Last-Modified``.
    It also serves unsafe methods: a failed ``If-Match`` /
    ``If-Unmodified-Since`` (and ``If-None-Match`` on a ``PUT`` that must not
    overwrite) raises :class:`~lauren.exceptions.PreconditionFailedError`.
    """

    __slots__ = ("_headers", "_method")

    def __init__(self, method: str, headers: Any) -> None:
        self._method = method
        self._headers = headers

    @property
    def conditional(self) -> bool:
        """Whether the request carries any of the four conditional headers."""
        return any(name in self._headers for name in CONDITIONAL_HEADERS)

    @property
    def if_match(self) -> str | None:
        """The raw ``If-Match`` value, or ``None``."""
        return self._headers.get("if-match")

    @property
    def if_none_match(self) -> str | None:
        """The raw ``If-None-Match`` value, or ``None``."""
        return self._headers.get("if-none-match")

    @property
    def if_modified_since(self) -> datetime | None:
        """``If-Modified-Since`` as an aware UTC datetime; ``None`` when absent or malformed."""
        raw = self._headers.get("if-modified-since")
        return None if raw is None else parse_http_date(raw)

    @property
    def if_unmodified_since(self) -> datetime | None:
        """``If-Unmodified-Since`` as an aware UTC datetime; ``None`` when absent or malformed."""
        raw = self._headers.get("if-unmodified-since")
        return None if raw is None else parse_http_date(raw)

    def check(
        self,
        *,
        etag: str | None = None,
        last_modified: datetime | int | float | None = None,
        weak: bool = False,
        exists: bool = True,
    ) -> "Response | None":
        """Evaluate the preconditions against the current representation.

        ``etag`` (a bare ``v42``, or a quoted / ``W/`` tag) and
        ``last_modified`` describe what the resource looks like now;
        ``exists=False`` says there is none yet. Returns a ready ``304``
        (validators attached) when a ``GET`` / ``HEAD`` is not modified,
        ``None`` when the request should go on, and raises
        :class:`~lauren.exceptions.PreconditionFailedError` (``412``) when
        ``If-Match`` / ``If-Unmodified-Since`` fail or an unsafe method hits
        ``If-None-Match``.
        """
        tag = None if etag is None else format_etag(etag, weak=weak)
        stamp = None if last_modified is None else to_utc_seconds(last_modified)
        decided = evaluate_conditions(
            self._method, self._headers, etag=tag, last_modified=stamp, exists=exists
        )
        if decided is None:
            return None
        if decided[0] == 412:
            raise precondition_failed(decided[1])
        response = Response(b"", status=304)
        if tag is not None:
            response = response.with_header("etag", tag)
        if stamp is not None:
            response = response.with_header("last-modified", format_http_date(stamp))
        return response


_EMPTY_HOST_PARAMS: Mapping[str, str] = MappingProxyType({})


def _parse_query(raw: bytes) -> dict[str, list[str]]:
    """The values of each key, in order: what ``parse_qsl(..., keep_blank_values=True)`` finds."""
    parsed: dict[str, list[str]] = {}
    if not raw:
        return parsed
    text = raw.decode("latin-1")
    quoted = "%" in text or "+" in text
    for pair in text.split("&"):
        if not pair:
            continue
        key, _, value = pair.partition("=")
        if quoted:
            key, value = unquote_plus(key), unquote_plus(value)
        if key in parsed:
            parsed[key].append(value)
        else:
            parsed[key] = [value]
    return parsed


class Request(UrlAccess):
    """Incoming HTTP request.

    The request owns its ASGI scope and the ``receive`` callable required to
    consume the body. State, route metadata, and app state are attached by the
    runtime before the handler executes.

    The URL model — ``scheme``, ``host``, ``port``, ``root_path``,
    ``base_url``, ``full_url`` and ``client`` — comes from the ASGI scope and
    the ``Host`` header, or from a trusted proxy when the app is built with
    ``proxy=ProxyConfig(...)``. ``url_for`` / ``url_path_for`` /
    ``ws_url_for`` build URLs to the app's named routes.

    Instances are **pooled and reused** by :class:`lauren._arena.RequestArena`:
    ``reset()`` clears the instance's entire ``__dict__`` between requests, so
    an attribute set here (e.g. ``request.tenant_id = ...``) is visible only for
    the lifetime of the current request and must never be relied upon to
    persist. Copy anything you need to keep.
    """

    # Class-level defaults: ``reset()`` clears the instance ``__dict__``, so an attribute
    # that nobody set reads as its default, and neither ``__init__`` nor ``reset`` pays a
    # store for it.

    #: ``{name}`` labels of a host-routed request (``HostParam``), set by the router.
    _host_params: Mapping[str, str] = _EMPTY_HOST_PARAMS
    #: Parsed on first use, like the cookies.
    _query_params: dict[str, list[str]] | None = None
    _cookies: dict[str, str] | None = None
    _body: bytes | None = None
    _body_consumed: bool = False
    #: Made on first use (see ``state``).
    _state: State | None = None
    # Route metadata injected by the dispatcher.
    _matched_route: Any | None = None
    _handler_class: type | None = None
    _handler_func: Callable[..., Any] | None = None
    _route_template: str | None = None
    #: A trusted proxy's ``host[:port]`` (``None``: the ``Host`` header).
    _authority_value: str | None = None

    # Client-disconnect state (F32).
    _disconnected: bool = False
    #: The version chosen from a header, query parameter, ... (set by version routing).
    _api_version: str | None = None
    _body_complete: bool = False
    _body_truncated: bool = False
    _body_waiter: Any = None
    _life: Any = None
    #: Sends early hints; set by the dispatcher when the server supports them.
    _early_hints: Any = None
    #: The tuples that came with the request (:class:`lauren._schema._received.Received`), if there can be any.
    _received: Any = None

    def __init__(
        self,
        *,
        method: str,
        path: str,
        raw_query_string: bytes = b"",
        headers: Headers | None = None,
        path_params: dict[str, str] | None = None,
        client: ClientInfo | None = None,
        server: ServerInfo | None = None,
        receive: Callable[[], Awaitable[dict[str, Any]]] | None = None,
        app_state: AppState | None = None,
        max_body_size: int = 1_048_576,
        extensions: dict[str, Any] | None = None,
        scheme: str = "http",
        root_path: str = "",
        authority: str | None = None,
        urls: Any = None,
    ) -> None:
        self._method = method.upper()
        self._path = path
        self._raw_query_string = raw_query_string
        self._headers = headers or Headers()
        self._path_params: dict[str, str] = dict(path_params or {})
        self._client = client or ClientInfo(None, None)
        self._server = server or ServerInfo(None, None)
        self._receive = receive or _empty_receive
        self._app_state = app_state or AppState()
        self._max_body_size = max_body_size
        # URL model: ASGI scheme, public root path and the app's UrlBuilder.
        self._scheme = scheme
        self._root_path = root_path
        self._urls = urls
        if authority is not None:
            self._authority_value = authority
        # ASGI ``scope["extensions"]``: stored only when the server sent some,
        # so the common case adds no attribute (see the ``extensions`` property).
        if extensions:
            self._extensions = extensions

    # -- Arena support ----------------------------------------------------

    def reset(
        self,
        *,
        method: str,
        path: str,
        raw_query_string: bytes,
        headers: Headers,
        client: ClientInfo,
        server: ServerInfo,
        receive: Callable[[], Awaitable[dict[str, Any]]],
        app_state: AppState,
        max_body_size: int,
        extensions: dict[str, Any] | None = None,
        scheme: str = "http",
        root_path: str = "",
        authority: str | None = None,
        urls: Any = None,
    ) -> None:
        """Re-initialise this :class:`Request` in place for reuse.

        The :class:`lauren._arena.RequestArena` pools ``Request``
        instances along with its container dicts. ``reset()`` lets the
        dispatcher hand the same object to a new request without
        re-running ``__init__`` — the saving is small per-call but
        compounds measurably under load.

        Every attribute set by ``__init__`` is re-set here. Per-request
        caches (``_query_params``, ``_cookies``, ``_body``), ``_state`` and
        the route metadata (``_matched_route`` etc.) go back to their
        class-level defaults, so the previous request's data cannot leak
        across the pool.

        ``Request`` is deliberately **not** slotted, so *all* state —
        the canonical fields below and anything user code, middleware,
        or an extension attached — lives in ``self.__dict__``. ``reset``
        therefore clears the whole ``__dict__`` before re-populating the
        canonical fields, which guarantees no attribute from the previous
        request survives onto this one. This is a correctness invariant,
        not hygiene: a leaked attribute would be observable on an
        unrelated request served by the same pooled instance.
        """
        # Clear *every* attribute before re-populating — canonical fields
        # and anything user code, middleware, or an extension attached
        # (e.g. ``request.tenant_id``, or the multipart parse cache the
        # UploadFile extractor stashes) alike. Because the class is not
        # slotted this is a single O(n) clear on a tiny dict, and it
        # removes the need to keep a hand-maintained deny-list of
        # "attributes that must not leak" in sync with every contributor
        # that stashes state on the request.
        self.__dict__.clear()

        self._method = method.upper()
        self._path = path
        self._raw_query_string = raw_query_string
        self._headers = headers
        # ``path_params`` is (re-)populated by the router. Assign a
        # *fresh* dict rather than clearing the existing one: the previous
        # request's code may still hold a reference to the very dict
        # ``path_params`` returned, and clearing it in place would mutate
        # what that code sees. (``state`` makes a fresh ``State`` for the
        # same reason.)
        self._path_params = {}
        self._client = client
        self._server = server
        self._receive = receive
        self._app_state = app_state
        self._max_body_size = max_body_size
        self._scheme = scheme
        self._root_path = root_path
        self._urls = urls
        if authority is not None:
            self._authority_value = authority
        if extensions:
            self._extensions = extensions

    # -- Core properties ---------------------------------------------------

    @property
    def method(self) -> str:
        return self._method

    @property
    def path(self) -> str:
        return self._path

    @property
    def url(self) -> str:
        """The app-relative path and query (``/users/7?x=1``); see ``full_url`` for the absolute URL.

        Bytes outside ASCII in the query are percent-encoded; the path is decoded, like ``path``.
        """
        qs = query_text(self._raw_query_string)
        if qs:
            return f"{self._path}?{qs}"
        return self._path

    @property
    def path_with_query(self) -> str:
        """``path?query`` — the same value as ``url``, which lauren 2.0 makes absolute."""
        return self.url

    # -- URL model ----------------------------------------------------------

    @property
    def scheme(self) -> str:
        """``"http"`` or ``"https"`` — from the ASGI scope or a trusted proxy."""
        return self._scheme

    @property
    def root_path(self) -> str:
        """The public path prefix in front of ``path`` (``/backend``): mounts, ``root_path=``, a trusted proxy."""
        return self._root_path

    def _host_port(self) -> tuple[str, int | None]:
        value = self._authority_value
        if value is None:
            value = self._headers.get("host") or self._headers.get(":authority")
        if value:
            parsed = parse_authority(value.strip())
            if parsed is not None:
                return parsed
        host = self._server.host
        if not host:
            return "", None
        return (f"[{host}]" if ":" in host else host), self._server.port

    @property
    def host(self) -> str:
        """The host the client addressed: a trusted proxy's, the ``Host`` header's, or the server's.

        IPv6 literals keep their brackets. An invalid ``Host`` header is
        ignored. Without a trusted proxy the ``Host`` header is client-chosen —
        build links that leave the request (emails, webhooks) with
        :class:`~lauren.urls.UrlBuilder` and ``public_base_url=`` instead.
        """
        return self._host_port()[0]

    @property
    def port(self) -> int:
        """The port the client addressed (the scheme's default when the host names none)."""
        port = self._host_port()[1]
        return port if port is not None else DEFAULT_PORTS.get(self._scheme, 80)

    def _url_parts(self) -> tuple[str, str, int, str, Any]:
        host, port = self._host_port()
        if port is None:
            port = DEFAULT_PORTS.get(self._scheme, 80)
        return self._scheme, host, port, self._root_path, self._urls

    @property
    def full_url(self) -> URL:
        """The absolute request URL: ``scheme://host[:port]{root_path}{path}[?query]``."""
        scheme, host, port, root, _ = self._url_parts()
        url = compose_origin(scheme, host, port) + join_root(root, quote(self._path, safe=PATH_SAFE))
        qs = query_text(self._raw_query_string)
        return URL(f"{url}?{qs}" if qs else url)

    @property
    def path_params(self) -> dict[str, str]:
        return self._path_params

    @property
    def host_params(self) -> Mapping[str, str]:
        """``{name}`` labels of the matched ``host=`` pattern (lower-cased; empty otherwise)."""
        return self._host_params

    @property
    def query_params(self) -> dict[str, list[str]]:
        if self._query_params is None:
            self._query_params = _parse_query(self._raw_query_string)
        return self._query_params

    @property
    def headers(self) -> Headers:
        return self._headers

    @property
    def preconditions(self) -> "Preconditions":
        """The request's conditional headers (``If-Match``, ``If-None-Match``, ...), read lazily.

        ``request.preconditions.check(etag=tag)`` returns a ready ``304``
        when the client's copy is current, so a handler can skip expensive
        work; see :class:`lauren.http_caching.Preconditions`.
        """
        return Preconditions(self._method, self._headers)

    @property
    def cookies(self) -> dict[str, str]:
        if self._cookies is None:
            cookie_header = self._headers.get("cookie", "")
            out: dict[str, str] = {}
            if cookie_header:
                for pair in cookie_header.split(";"):
                    if "=" in pair:
                        k, _, v = pair.partition("=")
                        out[k.strip()] = v.strip()
            self._cookies = out
        return self._cookies

    @property
    def client(self) -> ClientInfo:
        return self._client

    @property
    def server(self) -> ServerInfo:
        return self._server

    @property
    def state(self) -> State:
        state = self._state
        if state is None:
            # ``setdefault`` because sync code in two threads may ask at the same time.
            state = self.__dict__.setdefault("_state", State())
        return state

    @property
    def app_state(self) -> AppState:
        return self._app_state

    @property
    def extensions(self) -> Mapping[str, Any]:
        """The ASGI ``scope["extensions"]`` of this request, read-only.

        Servers advertise optional protocol features here (``"tls"``,
        ``"http.response.trailers"``, …); in-process drivers such as
        :class:`lauren.testing.TestClient` use it to correlate a request with
        the test that sent it. Empty when the server sent no extensions.
        """
        # ``reset()`` cleared ``__dict__``, so an absent attribute reliably
        # means "this request carried no extensions".
        ext = self.__dict__.get("_extensions")
        if not ext:
            return _EMPTY_EXTENSIONS
        return MappingProxyType(ext)

    async def send_early_hints(self, *links: Link) -> None:
        """Send a ``103 Early Hints`` response with these ``Link`` headers, before the final response.

        The browser can then load the resources while the response is still being
        prepared. May be called several times. Nothing happens when the server does not
        support it, once the response has started, or when the client is gone::

            await request.send_early_hints(Link.preload("/static/app.css", as_="style"))
        """
        check_links(links)
        sender = self._early_hints
        if sender is not None and links:
            await sender.hint(self, links)

    # -- Body consumption --------------------------------------------------

    def _set_body_limit(self, limit: int) -> None:
        """Apply a route's ``max_body_size`` (called by the dispatcher right after routing).

        Raises :class:`~lauren.exceptions.RequestBodyTooLarge` when the body was
        already buffered (by a global middleware) and exceeds ``limit``.
        """
        self._max_body_size = limit
        consumed = self.__dict__.get("__lauren_body_bytes_read__", 0)
        if (self._body is not None and len(self._body) > limit) or consumed > limit:
            raise RequestBodyTooLarge(f"body exceeds {limit} bytes", detail={"max_body_size": limit})

    def _reject_declared_oversize(self) -> None:
        """Raise ``RequestBodyTooLarge`` when ``Content-Length`` already exceeds the limit.

        Runs before the first ``receive()``; an absent or invalid header leaves
        the decision to the streaming byte count.
        """
        declared = self._headers.get("content-length")
        if declared is None:
            return
        declared = declared.strip()
        if not (declared.isascii() and declared.isdigit()):
            return
        # Compare decimal strings instead of int(declared): Python limits the
        # number of digits it will convert, and an attacker can supply a much
        # longer but syntactically valid Content-Length. Still answer 413 before
        # awaiting receive, without a ValueError turning into a 500.
        if len(declared) < 16 and int(declared) <= self._max_body_size:
            return  # the usual case
        digits = declared.lstrip("0") or "0"
        maximum = str(self._max_body_size)
        if len(digits) > len(maximum) or (len(digits) == len(maximum) and digits > maximum):
            raise RequestBodyTooLarge(
                f"body exceeds {self._max_body_size} bytes",
                detail={"max_body_size": self._max_body_size},
            )

    # -- Client disconnect ---------------------------------------------------

    @property
    def disconnected(self) -> bool:
        """``True`` once the client is known to be gone — a plain flag, safe to read from sync handlers.

        It is set by the disconnect watcher (``on_disconnect="cancel"``, a
        streaming response, :meth:`wait_disconnected`), by :meth:`is_disconnected`
        and by a request body that ends in ``http.disconnect``. It never
        becomes ``True`` on its own: something has to be listening.
        """
        return self._disconnected

    async def is_disconnected(self) -> bool:
        """Has the client gone away? Never blocks and never consumes body bytes.

        While the request body is incomplete this returns the current flag
        without touching ``receive()`` — peeking then could swallow a body
        chunk. Once the body is complete it asks the server (and starts no task).
        """
        if self._disconnected:
            return True
        life = self._life
        if life is not None and life.watcher is not None:
            return False  # the watcher is the one reader of receive(); its flag is the answer
        if not self._body_is_complete():
            return False
        return await peek_disconnect(self)

    async def wait_disconnected(self) -> None:
        """Wait until the client goes away.

        Starts the request's disconnect watcher on first use; the watcher
        begins reading only after the request body is complete. A handler that
        declares a body it never reads is therefore not watched.
        """
        if self._disconnected:
            return
        await ensure_watcher(self).wait()

    def shield(self) -> Shield:
        """A block that a client disconnect or an expired deadline cannot cancel.

        Works as ``with`` and ``async with``; the cancellation takes effect at
        the first ``await`` after the block.
        """
        return Shield()

    def _body_is_complete(self, trust_headers: bool = True) -> bool:
        """``True`` when no body byte can still arrive on ``receive()``.

        A body counts as complete once ``body()`` / ``stream()`` / ``ByteStream``
        read its final chunk, or when the headers prove there is none: no
        ``Transfer-Encoding`` and ``Content-Length: 0`` — or no length at all on a
        method that carries no body (``GET``, ``HEAD``, ``OPTIONS``, ``DELETE``,
        ``TRACE``). A ``POST`` without a length is not provable (HTTP/2 omits it).
        """
        if self._body_complete or self._body is not None:
            return True
        if not trust_headers:
            return False
        headers = self._headers
        if headers.get("transfer-encoding") is not None:
            return False
        length = headers.get("content-length")
        if length is None:
            return self._method in _METHODS_WITHOUT_BODY
        length = length.strip()
        return bool(length) and not length.strip("0")

    def _mark_body_complete(self) -> None:
        """Record that the final body chunk was read; wake a watcher waiting for it."""
        self._body_complete = True
        waiter = self._body_waiter
        if waiter is not None and not waiter.done():
            waiter.set_result(None)

    def _note_disconnect(self) -> None:
        """Record ``http.disconnect``: set the flag and let a running watcher act on it."""
        life = self._life
        if life is not None and life.watcher is not None:
            life.watcher.fire()
        else:
            self._disconnected = True
            from ._context import note_disconnect  # noqa: PLC0415 - cold path; keeps module import acyclic

            note_disconnect()

    def _truncated_body(self) -> ConnectionResetError:
        """The error for a body that ended in ``http.disconnect`` (the client is gone)."""
        self._body_truncated = True
        self._note_disconnect()
        return ConnectionResetError(TRUNCATED_BODY_MESSAGE)

    async def body(self) -> bytes:
        if self._body is not None:
            return self._body
        if self._body_truncated:
            raise ConnectionResetError(TRUNCATED_BODY_MESSAGE)
        if self._body_consumed:
            raise RuntimeError("request body has already been consumed as a stream")
        self._reject_declared_oversize()
        self._body_consumed = True
        chunks: list[bytes] = []
        total = 0
        while True:
            msg = await self._receive()
            if msg["type"] == "http.request":
                chunk = msg.get("body", b"") or b""
                total += len(chunk)
                if total > self._max_body_size:
                    raise RequestBodyTooLarge(
                        f"body exceeds {self._max_body_size} bytes",
                        detail={"max_body_size": self._max_body_size},
                    )
                chunks.append(chunk)
                if not msg.get("more_body", False):
                    break
            elif msg["type"] == "http.disconnect":
                raise self._truncated_body()
        self._body = b"".join(chunks)
        self._body_consumed = True
        self._mark_body_complete()
        return self._body

    async def text(self, encoding: str = "utf-8") -> str:
        """The body as text. Bytes that are not ``encoding`` raise the error :meth:`json` describes."""
        data = await self.body()
        try:
            return data.decode(encoding)
        except UnicodeDecodeError as exc:
            raise _malformed_body(self, exc, "body_invalid", f"the body is not valid {encoding}") from exc

    async def json(self) -> Any:
        """The body decoded from JSON, ``None`` when it is empty.

        A body that is not JSON raises the error the extractors raise: a 422
        :class:`~lauren.exceptions.ExtractorError`, or a :class:`~lauren.exceptions.BadRequestError`
        with ``ContentConfig(malformed_body_status=400)``. It is also the error of the
        decoder (``json.JSONDecodeError``, ``UnicodeDecodeError``), so either can be caught.
        """
        data = await self.body()
        if not data:
            return None
        try:
            return jsonlib.loads(data)
        except (ValueError, RecursionError) as exc:  # RecursionError: absurdly deep nesting
            raise _malformed_body(self, exc, "json_invalid", f"invalid JSON: {exc}") from exc

    async def form(self) -> dict[str, list[str]]:
        """The fields of a URL-encoded body. One that is not UTF-8 raises the error :meth:`json` describes.

        More than ``MultipartConfig.max_fields`` raise ``RequestBodyTooLarge`` (413).
        """
        from ._forms._runtime import parse_urlencoded

        data = await self.body()
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise _malformed_body(self, exc, "body_invalid", "the form body is not UTF-8") from exc
        parsed: dict[str, list[str]] = {}
        for k, v in parse_urlencoded(self, text):
            parsed.setdefault(k, []).append(v)
        return parsed

    async def multipart(self) -> FormData:
        """Parse a multipart body once into text/file values with bounded storage.

        Share the form extraction cache. Uploaded files stay open through the
        response and its background tasks, then the request closes them.
        """
        from ._forms._runtime import read_multipart

        return await read_multipart(self)

    async def stream(self) -> AsyncIterator[bytes]:
        if self._body is not None:
            yield self._body
            return
        if self._body_truncated:
            raise ConnectionResetError(TRUNCATED_BODY_MESSAGE)
        if self._body_consumed:
            raise RuntimeError("request body has already been consumed as a stream")
        self._reject_declared_oversize()
        self._body_consumed = True
        total = 0
        while True:
            msg = await self._receive()
            if msg["type"] == "http.request":
                chunk = msg.get("body", b"") or b""
                total += len(chunk)
                if total > self._max_body_size:
                    raise RequestBodyTooLarge(
                        f"body exceeds {self._max_body_size} bytes",
                        detail={"max_body_size": self._max_body_size},
                    )
                self.__dict__["__lauren_body_bytes_read__"] = total
                if not msg.get("more_body", False):
                    # Final chunk: complete *before* yielding it, so a consumer that
                    # stops at the last chunk still leaves a complete body behind.
                    self._mark_body_complete()
                    if chunk:
                        yield chunk
                    break
                if chunk:
                    yield chunk
            elif msg["type"] == "http.disconnect":
                raise self._truncated_body()

    # -- Route introspection ----------------------------------------------

    def get_handler_class(self) -> type | None:
        return self._handler_class

    def get_route_handler_func(self) -> Callable[..., Any] | None:
        return self._handler_func

    def get_route_template(self) -> str | None:
        return self._route_template

    def get_matched_route(self) -> Any | None:
        return self._matched_route

    @property
    def api_version(self) -> str | None:
        """The API version serving this request, known once it is routed.

        ``None`` before routing, without ``versioning=``, and on a version-neutral route
        reached by a request that names no known version.
        """
        if self._api_version is not None:
            return self._api_version
        return getattr(self._matched_route, "version", None)


_EMPTY_EXTENSIONS: Mapping[str, Any] = MappingProxyType({})
#: Methods whose request carries no body unless a length header says otherwise.
_METHODS_WITHOUT_BODY = frozenset({"GET", "HEAD", "OPTIONS", "DELETE", "TRACE"})


@functools.cache
def _also(base: type[HTTPError], cause: type[Exception]) -> type[HTTPError]:
    """``base``, caught by ``except cause`` as well. Named like ``base``; the error catalog leaves it out."""
    members = {
        "__module__": base.__module__,
        "__doc__": base.__doc__,
        "__lauren_combined_error__": True,
        "__reduce__": lambda self: (_combine, (base, cause, self.args, self.__dict__)),
    }
    return type(base.__name__, (base, cause), members)


def _combine(
    base: type[HTTPError], cause: type[Exception], args: tuple[Any, ...], state: dict[str, Any]
) -> HTTPError:
    """An error of the class :func:`_also` makes. ``copy`` and ``pickle`` call it as well."""
    both = _also(base, cause)  # type: ignore[arg-type]
    error = both.__new__(both, *args)
    if isinstance(error, UnicodeDecodeError):
        UnicodeDecodeError.__init__(error, *args)  # keeps them outside of ``__dict__``
    error.__dict__.update(state)
    return error


def _malformed_body(
    request: Any, cause: Exception, issue: str, message: str, loc: tuple[str | int, ...] = ("body",)
) -> HTTPError:
    """The 4xx for a body that cannot be decoded; it is an error of the type of ``cause`` too.

    The ``Request`` methods and ``StreamReader`` used to raise ``cause`` itself, so handlers catch that type and
    read its attributes.
    """
    error: HTTPError = ExtractorError.from_issues(
        [{"loc": loc, "type": issue, "msg": message, "ctx": {"error": str(cause)}}],
        field="body",
        message=message,
        detail={"reason": "malformed_body"},
    )
    content = getattr(request, "__dict__", {}).get("__lauren_content__")
    if content is not None and content.malformed_status == 400:
        if isinstance(cause, jsonlib.JSONDecodeError):
            error.detail.update(line=cause.lineno, col=cause.colno)
        error = BadRequestError(message, detail=error.detail)
    kind = next(
        t
        for t in (jsonlib.JSONDecodeError, UnicodeDecodeError, ValueError, RecursionError)
        if isinstance(cause, t)
    )
    return _combine(type(error), kind, cause.args, {**cause.__dict__, **error.__dict__})  # type: ignore[arg-type]


async def _empty_receive() -> dict[str, Any]:
    return {"type": "http.request", "body": b"", "more_body": False}


# ---------------------------------------------------------------------------
# UploadFile — multipart form file value
# ---------------------------------------------------------------------------


class UploadFile(_UploadStorage):
    """A seekable uploaded file, automatically closed after response/background work.

    Parsed uploads use ``SpooledTemporaryFile``: small files remain in memory;
    larger files spill to disk and their asynchronous operations are offloaded.
    ``filename`` and ``content_type`` are untrusted client metadata. Prefer a
    generated storage name; ``safe_filename`` provides a sanitized basename.

    ``read(size=-1)`` follows the cursor; ``seek(0)`` permits another read.
    ``read_sync()`` retains its legacy full-content, cursor-preserving behavior.
    ``stream()`` yields bounded chunks; ``save(path, overwrite=False)`` copies
    the entire file without moving its cursor. The ``data=`` constructor is
    retained for fixtures and already-buffered values.
    """

    __slots__ = ()


class FormData(Mapping[str, str | UploadFile]):
    """Immutable ordered form multi-mapping with text and file values.

    ``get`` / item lookup / ``items`` return the first value for each name.
    ``getall`` returns a fresh list, and ``multi_items`` preserves every pair
    in wire order. The container is immutable; its uploaded files remain
    seekable resources owned by the request.
    """

    __slots__ = ("_items", "_values")

    def __init__(self, items: Iterable[tuple[str, str | UploadFile]] = ()) -> None:
        pairs = tuple(items)
        grouped: dict[str, list[str | UploadFile]] = {}
        for key, value in pairs:
            if not isinstance(key, str) or not isinstance(value, (str, UploadFile)):
                raise TypeError("FormData requires string names and string or UploadFile values")
            grouped.setdefault(key, []).append(value)
        self._items = pairs
        self._values = MappingProxyType({key: tuple(values) for key, values in grouped.items()})

    def __getitem__(self, key: str) -> str | UploadFile:
        return self._values[key][0]

    def __iter__(self) -> Iterator[str]:
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)

    def getall(self, key: str) -> list[str | UploadFile]:
        """Return all values of ``key`` as an independent list."""
        return list(self._values.get(key, ()))

    def multi_items(self) -> Iterator[tuple[str, str | UploadFile]]:
        """Iterate every pair, including duplicates, in its original order."""
        return iter(self._items)


# ---------------------------------------------------------------------------
# ByteStream — zero-copy body extraction
# ---------------------------------------------------------------------------


class ByteStream:
    """Zero-copy async iterator over an ASGI request body.

    Yields each ``http.request`` chunk as a ``bytes`` object straight
    from the ASGI ``receive`` callable, without the intermediate
    ``list[bytes]`` + ``b"".join(...)`` that :meth:`Request.body` uses.

    Consumption is single-shot — iterating the same instance twice
    raises :class:`~lauren.exceptions.ExtractorError`. This mirrors
    the underlying ASGI ``receive`` contract and prevents the subtle
    "silent second iteration yields nothing" bug that would
    otherwise occur.

    The effective ``max_body_size`` (the route's, else the app's) is
    enforced across the stream: a ``Content-Length`` above it is rejected
    before anything is read, and if the cumulative chunk total exceeds the
    limit, iteration raises
    :class:`~lauren.exceptions.RequestBodyTooLarge` with the same
    semantics as :meth:`Request.body`. This means a misbehaving
    client cannot defeat the body-size cap by switching from
    ``Bytes`` to ``ByteStream``.

    If the client disconnects before the final chunk, iteration raises
    :class:`ConnectionResetError` (and sets ``request.disconnected``) after
    the chunks that did arrive: a truncated upload must never look complete.

    If :meth:`Request.body` has already buffered the body (e.g. a
    middleware peeked at it), iteration yields that single buffered
    chunk and completes — the handler still sees the full payload,
    just without the zero-copy property for that specific request.
    This fallback keeps the behaviour robust to middleware ordering.
    A body that was read to its end with :meth:`Request.stream` is gone:
    iteration raises :class:`RuntimeError`, as :meth:`Request.body` does.
    """

    __slots__ = ("_request", "_consumed", "_total")

    def __init__(self, request: "Request") -> None:
        # Hold a private reference to the Request so we can read its
        # ``_receive`` callable, ``_max_body_size``, and any pre-buffered
        # body. The attributes are deliberately name-mangled (leading
        # underscore) to discourage user code from reaching in; every
        # piece of state this iterator needs lives on the request.
        self._request = request
        self._consumed = False
        self._total = 0

    # -- Async-iterator protocol ------------------------------------------

    def __aiter__(self) -> "ByteStream":
        # Returning self means a user can write ``async for chunk in
        # stream:`` and also ``stream.__aiter__()`` for explicit
        # driving. Re-entrancy is blocked by ``_consumed`` below.
        return self

    async def __anext__(self) -> bytes:
        # Every call enters through the same guard so double-iteration
        # is rejected symmetrically whether the user drives the
        # iterator through ``async for`` or manually.
        if self._consumed:
            raise StopAsyncIteration
        req = self._request
        # If the body was already buffered by ``Request.body()`` or a
        # prior middleware, yield it once and stop. This is strictly
        # a correctness fallback — the zero-copy property is lost
        # for the request, but the handler still gets its data.
        if req._body is not None:
            self._consumed = True
            if req._body:
                return req._body
            raise StopAsyncIteration
        if req._body_truncated:
            self._consumed = True
            raise ConnectionResetError(TRUNCATED_BODY_MESSAGE)
        if req._body_complete:  # nothing would arrive until the client leaves
            self._consumed = True
            raise RuntimeError("request body has already been consumed as a stream")
        if self._total == 0:
            try:
                req._reject_declared_oversize()
            except RequestBodyTooLarge:
                self._consumed = True
                raise
        while True:
            msg = await req._receive()
            mtype = msg.get("type")
            if mtype == "http.request":
                chunk: bytes = msg.get("body", b"") or b""
                self._total += len(chunk)
                if self._total > req._max_body_size:
                    # Mark as consumed so the error is not masked by a
                    # follow-up StopAsyncIteration from the same iterator.
                    self._consumed = True
                    raise RequestBodyTooLarge(
                        f"body exceeds {req._max_body_size} bytes",
                        detail={"max_body_size": req._max_body_size},
                    )
                if not msg.get("more_body", False):
                    # Final chunk: flip the consumed flag before
                    # returning so the next ``__anext__`` call
                    # cleanly reports StopAsyncIteration.
                    self._consumed = True
                    req._mark_body_complete()
                # Empty trailing chunks are skipped — consistent with
                # ``Request.stream`` — so consumers don't see a
                # ``b''`` as a significant event.
                if chunk:
                    return chunk
                if self._consumed:
                    raise StopAsyncIteration
                # Empty intermediate chunk: loop to the next message.
                continue
            if mtype == "http.disconnect":
                # The client left before the final chunk: a short body must not
                # look like a complete one.
                self._consumed = True
                raise req._truncated_body()

    # -- Convenience helpers ----------------------------------------------

    @property
    def consumed(self) -> bool:
        """True once the stream has been fully drained (or aborted)."""
        return self._consumed

    async def read_all(self) -> bytes:
        """Consume the stream and return the concatenated body.

        Provided for symmetry with :meth:`Request.body`. Defeats the
        zero-copy property but is occasionally useful in tests or in
        code paths that need a one-shot fallback.
        """
        buf: list[bytes] = []
        async for chunk in self:
            buf.append(chunk)
        return b"".join(buf)


# ---------------------------------------------------------------------------
# Response
# ---------------------------------------------------------------------------


class Response:
    """Immutable HTTP response value object.

    Mutating methods (``with_*``) return a new instance. Bodies may be a
    ``bytes`` blob or an async iterable for streaming responses.
    """

    #: ``on_shutdown=`` of a streaming response; ``None``: its media type decides.
    _on_shutdown: str | None = None
    #: A stream known never to end by itself (``channels.stream()``).
    _endless: bool = False

    def __init__(
        self,
        body: bytes | str | None = b"",
        *,
        status: int = 200,
        headers: Headers | MutableHeaders | None = None,
        media_type: str | None = None,
        stream: AsyncIterable[bytes] | None = None,
    ) -> None:
        if isinstance(body, str):
            body = body.encode("utf-8")
        elif body is None:
            body = b""
        self._body: bytes = body
        self._stream: AsyncIterable[bytes] | None = stream
        self._status = status
        if headers:
            hdr = MutableHeaders(headers.raw())
            if media_type and "content-type" not in hdr:
                hdr.set("content-type", media_type)
        elif not media_type:
            hdr = MutableHeaders()
        elif media_type in COMMON_MEDIA_TYPES:
            hdr = MutableHeaders._of([("content-type", media_type)])
        else:
            hdr = MutableHeaders([("content-type", media_type)])
        self._headers = hdr
        self._media_type = media_type

    # -- Getters -----------------------------------------------------------

    @property
    def status(self) -> int:
        return self._status

    @property
    def status_code(self) -> int:  # alias
        return self._status

    @property
    def headers(self) -> MutableHeaders:
        return self._headers

    @property
    def body(self) -> bytes:
        return self._body

    @property
    def stream_body(self) -> AsyncIterable[bytes] | None:
        return self._stream

    @property
    def media_type(self) -> str | None:
        return self._media_type

    # -- Factories ---------------------------------------------------------

    @classmethod
    def json(
        cls,
        data: Any,
        *,
        status: int = 200,
        headers: Headers | None = None,
        encoder: Any = None,
    ) -> "Response":
        """Build a JSON response.

        When ``encoder`` is provided it must implement the
        :class:`lauren.serialization.JSONEncoder` protocol — the
        dispatcher passes in the app's active encoder so every
        response uses the configured backend. When omitted (e.g.
        tests that build responses directly, or pre-app call sites),
        falls back to the process-wide default which starts as the
        stdlib encoder and can be swapped via
        :func:`lauren.serialization.set_active_encoder`.
        """
        if encoder is None:
            from .serialization import get_active_encoder

            encoder = get_active_encoder()
        body = encoder.encode_compact(data)
        # A negotiated response codec (``produces=``) labels its own bytes.
        media_type = getattr(encoder, "lauren_media_type", None) or "application/json"
        return cls(body, status=status, headers=headers, media_type=media_type)

    @classmethod
    def text(cls, data: str, *, status: int = 200, headers: Headers | None = None) -> "Response":
        return cls(
            data,
            status=status,
            headers=headers,
            media_type="text/plain; charset=utf-8",
        )

    @classmethod
    def html(cls, data: str, *, status: int = 200, headers: Headers | None = None) -> "Response":
        return cls(
            data,
            status=status,
            headers=headers,
            media_type="text/html; charset=utf-8",
        )

    @classmethod
    def bytes(
        cls,
        data: bytes,
        *,
        status: int = 200,
        media_type: str = "application/octet-stream",
        headers: Headers | None = None,
    ) -> "Response":
        return cls(data, status=status, headers=headers, media_type=media_type)

    @classmethod
    def empty(cls, status: int = 204) -> "Response":
        return cls(b"", status=status)

    @classmethod
    def no_content(cls) -> "Response":
        return cls(b"", status=204)

    @classmethod
    def created(cls, data: Any | None = None, *, location: str | None = None) -> "Response":
        resp = cls.json(data, status=201) if data is not None else cls.empty(201)
        if location:
            resp = resp.with_header("location", location)
        return resp

    @classmethod
    def accepted(cls, data: Any | None = None) -> "Response":
        return cls.json(data, status=202) if data is not None else cls.empty(202)

    @classmethod
    def redirect(cls, location: str, *, status: int = 307) -> "Response":
        """Redirect to ``location``. Characters outside ASCII are percent-encoded as UTF-8, all others
        are sent as written; a control character raises :class:`ValueError`.
        """
        return cls(b"", status=status, headers=Headers([("location", encode_non_ascii(location))]))

    @classmethod
    def stream(
        cls,
        iterable: AsyncIterable[bytes],  # type: ignore[valid-type]
        *,
        status: int = 200,
        media_type: str = "application/octet-stream",
        headers: Headers | None = None,
        on_shutdown: str | None = None,
    ) -> "Response":
        """Stream the chunks of ``iterable``.

        ``on_shutdown`` says what happens when the app shuts down meanwhile:
        ``"finish"`` lets the stream run on (at most ``drain_timeout`` seconds),
        ``"end"`` closes the iterable and completes the body, for a stream that
        never ends by itself. Default: what ``StreamShutdown(event_streams=)`` says
        for ``text/event-stream``, else ``"finish"``. A body with a
        ``Content-Length`` always finishes.
        """
        response = cls(
            b"",
            status=status,
            headers=headers,
            media_type=media_type,
            stream=iterable,
        )
        response._set_on_shutdown(on_shutdown)
        return response

    def _set_on_shutdown(self, value: str | None) -> None:
        if value not in (None, "end", "finish"):
            raise ValueError(f"on_shutdown must be 'end' or 'finish', got {value!r}")
        self._on_shutdown = value

    @classmethod
    async def file(
        cls,
        path: str,
        *,
        media_type: str | None = None,
        filename: str | None = None,
        inline: bool = False,
        chunk_size: int = 262144,
        headers: "Headers | None" = None,
        etag: Any = True,
        last_modified: bool = True,
        accept_ranges: bool = True,
        max_age: int | None = None,
    ) -> "Response":
        """Stream a file from the filesystem asynchronously.

        Reads in worker threads and takes one non-blocking
        ``stat`` so the event loop is never blocked, even for large files.
        MIME type is auto-detected from the file extension when
        ``media_type`` is omitted. The response carries ``Content-Length``, a
        stat-based ``ETag``, ``Last-Modified`` and ``Accept-Ranges: bytes``;
        a conditional ``GET`` is answered ``304`` and a ``Range`` request
        ``206`` / ``416`` without the handler doing anything (RFC 9110).

        :param path: Filesystem path to the file (``str`` or ``Path``).
        :param media_type: Content-Type override.  Detected automatically
            from the extension when ``None`` (falls back to
            ``application/octet-stream`` for unknown extensions).
        :param filename: Name sent in the ``Content-Disposition`` header.
            Defaults to the basename of ``path``. Any Unicode name works: a
            non-ASCII name gets an ASCII fallback plus an RFC 8187
            ``filename*`` parameter. A control character (such as a line
            break) and a lone surrogate become ``_``.
        :param inline: When ``True`` the browser displays the file inline
            (``Content-Disposition: inline``).  When ``False`` (the default)
            the browser opens a Save-As dialog
            (``Content-Disposition: attachment``).
        :param chunk_size: Bytes read at a time, and so held in memory per response.  Default is 256 KB.
        :param headers: Extra response headers merged before the
            Content-Type and Content-Disposition headers are applied.
        :param etag: ``True`` (default) for a strong stat-based ``ETag``
            (``"<mtime_ns>-<size>"``), ``"weak"`` for a weak one, ``False``
            for none, or a callable ``(path, stat_result) -> str`` (a content
            hash, say).
        :param last_modified: Send ``Last-Modified`` from the file's mtime.
        :param accept_ranges: Honour ``Range`` requests (``Accept-Ranges: bytes``).
        :param max_age: Convenience for ``Cache-Control: max-age=<seconds>``.
        :raises FileNotFoundError: When ``path`` does not point to an
            existing file.
        :return: A :class:`~lauren.http_caching.FileResponse` ready to be
            returned from a handler.

        Example — serve a generated PDF::

            @get("/report")
            async def report(self) -> Response:
                return await Response.file(
                    "/tmp/report.pdf",
                    filename="quarterly-report.pdf",
                )

        Example — serve an image inline::

            @get("/logo")
            async def logo(self) -> Response:
                return await Response.file(
                    "static/logo.png",
                    inline=True,
                )
        """
        import os
        import stat as stat_module

        import anyio

        from ._http._file import FileResponse

        file_path = os.fspath(path)
        try:
            info = await anyio.Path(file_path).stat()
        except (FileNotFoundError, NotADirectoryError, ValueError):
            raise FileNotFoundError(f"Response.file: no such file: {file_path!s}") from None
        if not stat_module.S_ISREG(info.st_mode):
            raise FileNotFoundError(f"Response.file: no such file: {file_path!s}")

        hdr = MutableHeaders(list((headers or Headers()).raw()))
        name = clean_filename(filename or os.path.basename(file_path))
        hdr.set("content-disposition", content_disposition(name, inline=inline))
        return FileResponse.from_stat(
            file_path,
            info,
            media_type=media_type,
            headers=hdr,
            chunk_size=chunk_size,
            etag=etag,
            last_modified=last_modified,
            accept_ranges=accept_ranges,
            max_age=max_age,
        )

    @classmethod
    def xml(
        cls,
        data: str,
        *,
        status: int = 200,
        headers: "Headers | None" = None,
    ) -> "Response":
        """Build an XML response with ``Content-Type: application/xml``.

        :param data: Raw XML content as a string (encoded to UTF-8) or bytes.
        :param status: HTTP status code (default 200).
        :param headers: Optional extra headers.

        Example::

            @get("/feed")
            async def atom_feed(self) -> Response:
                xml = "<feed>...</feed>"
                return Response.xml(xml)
        """
        if isinstance(data, str):
            data = data.encode("utf-8")  # type: ignore[assignment]
        return cls(data, status=status, headers=headers, media_type="application/xml")

    @classmethod
    def sse(
        cls,
        iterable: AsyncIterable[str | dict[str, Any]],
        *,
        status: int = 200,
        encoder: Any = None,
    ) -> "Response":
        async def _wrap() -> AsyncIterator[bytes]:
            from .serialization import get_active_encoder  # noqa: PLC0415

            _enc = encoder or get_active_encoder()
            async for event in iterable:
                parts: list[str] = []
                payload: Any = event
                if not isinstance(event, str):
                    if "event" in event:
                        parts.append(event_line(event["event"]))
                    if "id" in event:
                        parts.append(id_line(event["id"]))
                    payload = event.get("data", "")
                    if not isinstance(payload, str):
                        payload = json_line(_enc.encode_compact(payload)).decode("utf-8")
                parts.extend(value_lines("data", payload))
                yield ("\n".join(parts) + "\n\n").encode("utf-8")

        return cls.stream(
            _wrap(),
            status=status,
            media_type="text/event-stream",
            headers=Headers([("cache-control", "no-cache")]),
        )

    # -- Builder -----------------------------------------------------------

    def _clone(
        self,
        *,
        status: int | None = None,
        headers: MutableHeaders | None = None,
        body: bytes | None = None,  # type: ignore[valid-type]
        stream: AsyncIterable[bytes] | None = ...,  # type: ignore[assignment, valid-type]
    ) -> "Response":
        new = type(self).__new__(type(self))
        new._status = self._status if status is None else status
        new._headers = MutableHeaders._of(self._headers.raw()) if headers is None else headers
        new._body = self._body if body is None else body
        new._stream = self._stream if stream is ... else stream
        new._media_type = self._media_type
        if self._on_shutdown is not None:
            new._on_shutdown = self._on_shutdown
        if self._endless:
            new._endless = True
        return new

    def with_status(self, status: int) -> "Response":
        return self._clone(status=status)

    def with_header(self, key: str, value: str) -> "Response":
        h = MutableHeaders._of(self._headers.raw())
        h.set(key, value)
        return self._clone(headers=h)

    def with_headers(self, mapping: Mapping[str, str]) -> "Response":
        h = MutableHeaders._of(self._headers.raw())
        for k, v in mapping.items():
            h.set(k, v)
        return self._clone(headers=h)

    def without_header(self, key: str) -> "Response":
        h = MutableHeaders._of(self._headers.raw())
        h.delete(key)
        return self._clone(headers=h)

    def with_media_type(self, media_type: str) -> "Response":
        new = self.with_header("content-type", media_type)
        new._media_type = media_type
        return new

    def with_body(self, body: bytes | str) -> "Response":  # type: ignore[valid-type]
        if isinstance(body, str):
            body = body.encode("utf-8")  # type: ignore[union-attr]
        return self._clone(body=body, stream=None)

    def with_etag(self, tag: str, *, weak: bool = False) -> "Response":
        """Set the ``ETag`` validator: ``with_etag("v42")`` sends ``"v42"``, ``weak=True`` sends ``W/"v42"``.

        An already-quoted tag (``'"v42"'``, ``'W/"v42"'``) is kept as given. A
        GET / HEAD carrying it is answered ``304`` when the client's
        ``If-None-Match`` still matches.
        """
        from ._http._validators import format_etag

        return self.with_header("etag", format_etag(tag, weak=weak))

    def with_last_modified(self, when: "datetime | int | float") -> "Response":
        """Set ``Last-Modified`` from a ``datetime`` (naive means UTC) or POSIX timestamp."""
        from ._http._validators import format_http_date

        return self.with_header("last-modified", format_http_date(when))

    def with_cache_control(self, **directives: Any) -> "Response":
        """Set ``Cache-Control`` from directive keywords, replacing any earlier value.

        ``max_age`` / ``s_maxage`` / ``stale_while_revalidate`` /
        ``stale_if_error`` take seconds (or a ``timedelta``); ``public``,
        ``private``, ``no_cache``, ``no_store``, ``must_revalidate``,
        ``proxy_revalidate``, ``immutable`` and ``no_transform`` take
        ``True``. Contradictions (``public`` with ``private``, ``no_store``
        with ``max_age``) raise :class:`ValueError`.
        """
        from ._http._cache_control import build_cache_control

        return self.with_header("cache-control", build_cache_control(directives))

    def with_vary(self, *names: str) -> "Response":
        """Add header names to ``Vary``: merged with the existing value, case-insensitively, without repeats."""
        from ._http._cache_control import merge_vary

        merged = merge_vary(self._headers.getall("vary"), names)
        return self.with_header("vary", merged) if merged else self

    def with_cookie(
        self,
        key: str,
        value: str,
        *,
        max_age: int | None = None,
        path: str = "/",
        domain: str | None = None,
        secure: bool = False,
        http_only: bool = False,
        same_site: str | None = None,
    ) -> "Response":
        """Return a copy that also sets the cookie ``key``.

        ``value`` is sent as written. Raises ``ValueError`` for input that would
        change the cookie's meaning: a ``;`` in the value, path or domain, a
        ``=``, ``;`` or whitespace in the name, an empty name, a ``max_age`` that
        is not a whole number, or an unknown ``same_site``. Percent-encode a
        value that can contain ``;``.
        """
        check_cookie(key, value, max_age=max_age, path=path, domain=domain, same_site=same_site)
        parts = [f"{key}={value}"]
        if max_age is not None:
            parts.append(f"Max-Age={max_age}")
        if path:
            parts.append(f"Path={path}")
        if domain:
            parts.append(f"Domain={domain}")
        if secure:
            parts.append("Secure")
        if http_only:
            parts.append("HttpOnly")
        if same_site:
            parts.append(f"SameSite={same_site}")
        h = MutableHeaders._of(self._headers.raw())
        h.append("set-cookie", "; ".join(parts))
        return self._clone(headers=h)

    def delete_cookie(self, key: str, *, path: str = "/") -> "Response":
        return self.with_cookie(key, "", max_age=0, path=path)


def _json_default(obj: Any, fallback: Any = None) -> Any:
    """Fallback JSON encoder covering common rich types.

    Lauren's default response builder invokes this via :func:`json.dumps`
    whenever it encounters a value that is not natively JSON-serializable.
    It knows how to handle Pydantic v2 models, standard-library datetimes,
    :class:`enum.Enum`, :class:`uuid.UUID`, :class:`pathlib.PurePath`,
    :class:`decimal.Decimal`, :class:`set` / :class:`frozenset`, and
    dataclass instances. Secrets (:class:`lauren.config.Secret`, pydantic
    ``SecretStr`` / ``SecretBytes``) encode as ``"**********"``.

    Any other object with a ``__dict__`` goes through the ``json_fallback``
    policy: ``fallback`` (an encoder's pinned policy) or else the policy of the
    app handling the current request; outside an app its public attributes
    are dumped (the historical behaviour).
    """
    # Pydantic v2 models
    if hasattr(obj, "model_dump") and callable(getattr(obj, "model_dump")):
        return obj.model_dump(mode="json")
    # msgspec.Struct — detected without importing msgspec. Converted to a plain dict so
    # orjson / stdlib encoders can handle the value. Asked first: a body can hold hundreds.
    cls = type(obj)
    if hasattr(cls, "__struct_config__") and hasattr(cls, "__struct_fields__"):
        return {field: getattr(obj, field) for field in cls.__struct_fields__}
    import datetime
    import decimal
    import pathlib
    import uuid

    if isinstance(obj, enum.Enum):
        return obj.value
    if isinstance(obj, (datetime.datetime, datetime.date, datetime.time)):
        return obj.isoformat()
    if isinstance(obj, datetime.timedelta):
        return obj.total_seconds()
    if isinstance(obj, uuid.UUID):
        return str(obj)
    if isinstance(obj, pathlib.PurePath):
        return str(obj)
    if isinstance(obj, decimal.Decimal):
        # str preserves precision; callers wanting numeric should cast before.
        return str(obj)
    if isinstance(obj, (set, frozenset)):
        return list(obj)
    if isinstance(obj, bytes):
        return obj.decode("utf-8", errors="replace")
    # Secrets (lauren.config.Secret, pydantic SecretStr / SecretBytes) never
    # leak; checked after the common rich types so they pay nothing for it.
    if is_secret(obj):
        return REDACTED
    if hasattr(cls, "__dataclass_fields__"):
        from .serialization import dataclass_dict

        return dataclass_dict(obj)
    # Any other object that describes itself like a msgspec.Struct.
    if hasattr(obj, "__struct_fields__"):
        return {field: getattr(obj, field) for field in obj.__struct_fields__}
    if hasattr(obj, "__dict__"):
        # Last resort: the instance's public data attributes — subject to the
        # json_fallback policy ("dict" / "warn" / "error").
        from .serialization import _object_fallback

        return _object_fallback(obj, fallback)
    raise TypeError(f"Object of type {type(obj).__name__} is not JSON serializable")


# ---------------------------------------------------------------------------
# Middleware / Guard protocols
# ---------------------------------------------------------------------------


CallNext = Callable[[Request], Awaitable[Response]]


@runtime_checkable
class MiddlewareProtocol(Protocol):
    async def dispatch(self, request: Request, call_next: CallNext) -> Response: ...


@dataclass
class ExecutionContext:
    """Contextual info passed to guards, interceptors and extractors.

    ``metadata`` is the route's merged ``@set_metadata`` / typed-key mapping,
    compiled once at startup and shared read-only by every request.
    """

    request: Request
    handler_class: type | None = None
    handler_func: Callable[..., Any] | None = None
    route_template: str | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)
    #: The request's :class:`~lauren.RequestContext` (request id, route, trace, baggage),
    #: so a guard or interceptor needs no ``current_context()`` lookup.
    request_context: Any = None

    @property
    def api_version(self) -> str | None:
        """The API version serving this request (``request.api_version``), ``None`` when there is none."""
        return getattr(self.request, "api_version", None)

    @overload
    def get_metadata(self, key: MetadataSetKey[T]) -> tuple[T, ...]: ...
    @overload
    def get_metadata(self, key: MetadataKey[T]) -> T: ...
    @overload
    def get_metadata(self, key: str, default: Any = None) -> Any: ...
    def get_metadata(self, key: Any, default: Any = _UNSET) -> Any:
        """Read route metadata: a typed key returns its typed value (or its default); a string reads raw."""
        return read_metadata(self.metadata, key, default)


@runtime_checkable
class GuardProtocol(Protocol):
    async def can_activate(self, context: ExecutionContext) -> bool: ...


class CallHandler:
    """Represents the rest of the interceptor / handler pipeline.

    Passed to every :class:`InterceptorProtocol` as the second argument.
    Call :meth:`handle` to advance to the next interceptor (or, for the
    innermost interceptor, to the actual route handler itself).

    The return value of :meth:`handle` is **always a** :class:`Response`
    object — the raw handler result (dict, Pydantic model, tuple, etc.)
    has already been coerced by the time interceptors see it.  This means
    an interceptor can always safely read ``result.status_code``,
    ``result.body``, ``result.headers``, etc. without type-guarding::

        @interceptor()
        class TimingInterceptor:
            async def intercept(
                self, ctx: ExecutionContext, call_handler: CallHandler
            ) -> Response:
                start = time.perf_counter()
                result = await call_handler.handle()   # always Response
                elapsed = time.perf_counter() - start
                # Augment and return the coerced response directly.
                return result.with_header("x-duration-ms", f"{elapsed * 1000:.1f}")
    """

    def __init__(self, fn: "Callable[[], Awaitable[Any]]") -> None:
        self._fn = fn

    async def handle(self) -> "Response":
        """Invoke the next stage in the pipeline and return a coerced :class:`Response`."""
        return await self._fn()


@runtime_checkable
class InterceptorProtocol(Protocol):
    """Protocol that every interceptor class must satisfy.

    Interceptors run **after** guards and **before** (and after) the
    handler.  Unlike middleware they receive a full
    :class:`ExecutionContext` (matched route, handler class, metadata)
    rather than a bare :class:`Request`.

    The *call_handler* argument lets the interceptor control when (or
    whether) the rest of the pipeline executes::

        @interceptor()
        class LoggingInterceptor:
            async def intercept(
                self, ctx: ExecutionContext, call_handler: CallHandler
            ) -> Any:
                print(f"→ {ctx.route_template}")
                result = await call_handler.handle()
                print(f"← {ctx.route_template}")
                return result
    """

    async def intercept(self, context: ExecutionContext, call_handler: CallHandler) -> "Any": ...


# ---------------------------------------------------------------------------
# Discriminated — pydantic-free discriminated union type
# ---------------------------------------------------------------------------


class _DiscriminatedMeta(type):
    """Metaclass enabling the ``Discriminated[Union[A, B], 'key']`` syntax."""

    def __getitem__(cls, params: tuple) -> Any:  # type: ignore[override]
        if not isinstance(params, tuple) or len(params) != 2:
            raise TypeError("Discriminated requires exactly two arguments: Discriminated[Union[A, B], 'key']")
        union_type, key = params
        if not isinstance(key, str):
            raise TypeError(f"Discriminated key must be a string, got {type(key).__name__}")
        return _build_discriminated_annotation(union_type, key)


#: ``active`` while this thread looks up the tag of a class.
_tag_lookup = threading.local()


def _build_discriminated_annotation(union_type: Any, key: str) -> Any:
    """Construct Annotated[union_type, _DiscriminatorMarker(key, mapping)]."""
    from ._discriminated import _DiscriminatorMarker  # noqa: PLC0415

    if getattr(_tag_lookup, "active", False):
        # Python 3.14 evaluates all annotations of a class to read one, even as text. If a field spells out the
        # union of its own class, that would never end. The lookup does not use what this returns.
        raise TypeError("A Discriminated union cannot be built while the tag of a class is looked up.")

    variants: list[type] = []
    origin = get_origin(union_type)
    if origin is Union:
        variants = [a for a in get_args(union_type) if a is not type(None)]
    elif isinstance(union_type, type):
        variants = [union_type]
    else:
        try:
            import types as _types  # noqa: PLC0415

            if isinstance(union_type, _types.UnionType):
                variants = list(union_type.__args__)
        except AttributeError:
            pass

    if not variants:
        raise TypeError(
            f"Discriminated[..., '{key}']: could not extract variants from {union_type!r}. "
            "Use Union[A, B] or A | B syntax."
        )

    mapping: dict[str, type] = {}
    for variant in variants:
        if not isinstance(variant, type) and get_origin(variant) is None:
            # Such as the placeholder of Python 3.14 for a class that is not defined yet.
            raise TypeError(f"Discriminated[..., '{key}']: variant {variant!r} is not a class.")
        tag = _extract_discriminator_tag(variant, key)
        if tag is None:
            raise TypeError(
                f"Discriminated[..., '{key}']: variant {variant.__name__!r} has no "
                f"Literal annotation or default value for field '{key}'. "
                f"Add `{key}: Literal['<value>'] = '<value>'` to {variant.__name__}."
            )
        mapping[str(tag)] = variant

    marker = _DiscriminatorMarker(key=key, mapping=mapping)
    return Annotated[union_type, marker]


def _extract_discriminator_tag(variant: type, key: str) -> str | None:
    """Extract the discriminator tag value from a variant type.

    Tries, in order:
      1. msgspec.Struct tag_field/tag class config
      2. Literal annotation: ``kind: Literal["cat"] = "cat"``
      3. dataclass field default
      4. Class attribute default
    """
    import typing as _typing  # noqa: PLC0415
    import dataclasses as _dc  # noqa: PLC0415

    # msgspec Struct with tag_field= / tag= class config
    struct_config = getattr(variant, "__struct_config__", None)
    if struct_config is not None:
        tag_field = getattr(struct_config, "tag_field", None)
        tag = getattr(struct_config, "tag", None)
        if tag_field == key and tag is not None:
            return str(tag)

    from ._typing import resolve_class_annotation  # noqa: PLC0415

    _tag_lookup.active = True
    try:
        # Only this annotation: in a recursive union the others name the union, which does not exist yet.
        ann = resolve_class_annotation(variant, key)
    except Exception:
        ann = None
    finally:
        _tag_lookup.active = False
    if ann is not None and get_origin(ann) is _typing.Literal:
        args = get_args(ann)
        if args:
            return str(args[0])

    if _dc.is_dataclass(variant):
        for f in _dc.fields(variant):  # type: ignore[arg-type]
            if f.name == key and f.default is not _dc.MISSING:
                return str(f.default)

    val = getattr(variant, key, None)
    if val is not None and not callable(val):
        return str(val)

    return None


class Discriminated(metaclass=_DiscriminatedMeta):
    """Pydantic-free discriminated union type for use in route handler signatures.

    Usage::

        from lauren import Discriminated
        from dataclasses import dataclass
        from typing import Literal

        @dataclass
        class Cat:
            kind: Literal["cat"] = "cat"
            name: str = ""

        @dataclass
        class Dog:
            kind: Literal["dog"] = "dog"
            name: str = ""

        @post("/animals")
        async def create(body: Json[Discriminated[Cat | Dog, "kind"]]) -> dict:
            match body:
                case Cat(name=n): return {"animal": "cat", "name": n}
                case Dog(name=n): return {"animal": "dog", "name": n}

    Works equally well with ``msgspec.Struct``, ``TypedDict``, and
    ``pydantic.BaseModel`` variants.
    """


__all__ = [
    "Scope",
    "Headers",
    "MutableHeaders",
    "State",
    "AppState",
    "StateKey",
    "Request",
    "Response",
    "ClientInfo",
    "ServerInfo",
    "CallNext",
    "MiddlewareProtocol",
    "GuardProtocol",
    "ExecutionContext",
    "CallHandler",
    "InterceptorProtocol",
    "Discriminated",
]

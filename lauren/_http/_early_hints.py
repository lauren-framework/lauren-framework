"""``103 Early Hints`` (RFC 8297): ``Link`` values and the ASGI ``http.response.early_hint`` extension."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Literal, TypeVar
from urllib.parse import quote, urlsplit

from .._metadata import _store, reject_bare_usage
from ..exceptions import DecoratorUsageError

if TYPE_CHECKING:
    from ..types import Request

EXTENSION = "http.response.early_hint"
EARLY_HINTS_META = "__lauren_early_hints__"

#: What ``as`` may be: request destinations of the Fetch standard, and ``fetch``.
_DESTINATIONS = frozenset(
    "audio audioworklet document embed fetch font image json manifest object paintworklet script "
    "serviceworker sharedworker style text track video worker".split()
)
_PRIORITIES = ("high", "low", "auto")
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_REL = re.compile(r"[a-z][a-z0-9.-]*")
_TOKEN = r"[A-Za-z0-9!#$&^_.+-]+"
#: A media type, with unquoted parameters at most: it goes into a quoted string.
_MEDIA_TYPE = re.compile(rf"{_TOKEN}/{_TOKEN}(?: *; *{_TOKEN}={_TOKEN})*")
#: Kept as written. Everything else, such as ``<``, ``>``, ``"`` and spaces, is percent-encoded.
_URL_SAFE = "%/:?#[]@!$&'()*+,;=~"

Crossorigin = bool | Literal["anonymous", "use-credentials"] | None
_T = TypeVar("_T")
_Send = Callable[[dict[str, Any]], Awaitable[None]]


class Link:
    """One value of a ``Link`` header: a resource the browser should fetch or connect to early.

    Use :meth:`preload` and :meth:`preconnect`; the constructor takes any other relation,
    such as ``Link("/app.js", rel="modulepreload")``. ``str(link)`` is the header value.
    Invalid arguments raise :class:`ValueError`, so no input can add a header or a second link.

    Parameters
    ----------
    url:
        A path or an absolute URL, also the result of ``request.url_for(...)``. Characters
        that a URL may not contain are percent-encoded; control characters are an error.
        It is not changed otherwise: a relative URL is resolved by the client.
    rel:
        The link relation.
    as_:
        What the resource is used as, such as ``"style"``, ``"script"``, ``"font"``,
        ``"image"`` or ``"fetch"``.
    crossorigin:
        ``True`` or ``"anonymous"`` fetches without credentials, ``"use-credentials"`` with
        them. It must match how the page loads the resource, or the browser loads it twice.
        Browsers always load fonts without credentials, so this is the default for
        ``as_="font"``.
    type:
        The media type. A browser that does not support it ignores the link.
    fetchpriority:
        ``"high"``, ``"low"`` or ``"auto"``.
    """

    __slots__ = ("_value",)

    def __init__(
        self,
        url: object,
        *,
        rel: str,
        as_: str | None = None,
        crossorigin: Crossorigin = None,
        type: str | None = None,
        fetchpriority: Literal["high", "low", "auto"] | None = None,
    ) -> None:
        parts = [f"<{_target(str(url))}>", f"rel={_matching('rel', rel, _REL)}"]
        if as_ is not None:
            parts.append(f"as={_one_of('as_', as_, sorted(_DESTINATIONS))}")
        elif rel == "preload":
            raise ValueError("a preload link needs as_, for example as_='style'")
        if crossorigin is None:
            crossorigin = as_ == "font"
        if crossorigin is True or crossorigin == "anonymous":
            parts.append("crossorigin")
        elif crossorigin == "use-credentials":
            parts.append("crossorigin=use-credentials")
        elif crossorigin is not False:
            raise ValueError(
                f"crossorigin must be a bool, 'anonymous' or 'use-credentials', got {crossorigin!r}"
            )
        if type is not None:
            parts.append(f'type="{_matching("type", type, _MEDIA_TYPE)}"')
        if fetchpriority is not None:
            parts.append(f"fetchpriority={_one_of('fetchpriority', fetchpriority, _PRIORITIES)}")
        self._value = "; ".join(parts)

    @classmethod
    def preload(
        cls,
        url: object,
        *,
        as_: str,
        crossorigin: Crossorigin = None,
        type: str | None = None,
        fetchpriority: Literal["high", "low", "auto"] | None = None,
    ) -> Link:
        """Fetch a resource the page will need."""
        return cls(
            url, rel="preload", as_=as_, crossorigin=crossorigin, type=type, fetchpriority=fetchpriority
        )

    @classmethod
    def preconnect(cls, origin: object, *, crossorigin: Crossorigin = None) -> Link:
        """Open a connection to another origin, such as ``https://cdn.example.com``."""
        if not urlsplit(str(origin)).netloc:
            raise ValueError(f"preconnect needs an origin such as 'https://cdn.example.com', got {origin!r}")
        return cls(origin, rel="preconnect", crossorigin=crossorigin)

    def __str__(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return f"Link({self._value!r})"

    def __eq__(self, other: object) -> bool:
        return self._value == other._value if isinstance(other, Link) else NotImplemented

    def __hash__(self) -> int:
        return hash(self._value)


def _target(url: str) -> str:
    if not url.strip() or _CONTROL.search(url):
        raise ValueError(f"a link URL must not be empty or contain control characters, got {url!r}")
    encoded = quote(url, safe=_URL_SAFE)
    if encoded != url and not urlsplit(url).netloc.isascii():
        raise ValueError(f"write the host of a link URL in its ASCII form (xn--...), got {url!r}")
    return encoded


def _matching(name: str, value: str, pattern: re.Pattern[str]) -> str:
    if not isinstance(value, str) or pattern.fullmatch(value) is None:
        raise ValueError(f"invalid {name} for a link: {value!r}")
    return value


def _one_of(name: str, value: str, allowed: Any) -> str:
    if value not in allowed:
        raise ValueError(f"{name} of a link must be one of {', '.join(allowed)}; got {value!r}")
    return value


def check_links(links: tuple[Any, ...]) -> None:
    """Refuse anything but :class:`Link`: a string would not have been checked."""
    for link in links:
        if not isinstance(link, Link):
            raise TypeError(f"early hints must be Link objects, got {type(link).__name__}")


def early_hints(*links: Link) -> Callable[[_T], _T]:
    """Send these links as early hints for a route, or for every route of a controller or module.

    They are sent when the guards have allowed the request, before the body is read and the
    handler runs. A route sends the links of the closest module that has any, of its
    controller, then its own. Subclasses of a controller do not inherit them.
    """
    if links:
        reject_bare_usage("early_hints", links[0])
    try:
        if not links:
            raise TypeError("it needs at least one Link")
        check_links(links)
    except TypeError as exc:
        raise DecoratorUsageError(
            f"@early_hints(...): {exc}.",
            detail={"decorator": "early_hints", "reason": "invalid_early_hints"},
        ) from None

    def decorator(target: _T) -> _T:
        # A class reads its own declaration only: subclasses do not inherit it.
        own: Any = getattr(target, "__dict__", {}).get(EARLY_HINTS_META) or ()
        # The upper decorator is applied last, but its links come first.
        _store(target, EARLY_HINTS_META, (*links, *own))
        return target

    return decorator


class HintSender:
    """The ``send`` of a request whose server supports early hints; it notices when the response starts."""

    __slots__ = ("_send", "_open")

    def __init__(self, send: _Send) -> None:
        self._send = send
        self._open = True

    async def __call__(self, message: dict[str, Any]) -> None:
        if message["type"] == "http.response.start":
            self._open = False
        await self._send(message)

    async def hint(self, request: Request, links: tuple[Link, ...]) -> None:
        if not self._open or request.disconnected:
            return
        try:
            await self._send({"type": EXTENSION, "links": [str(link).encode("ascii") for link in links]})
        except OSError:  # how ASGI 2.4 servers report that the client is gone
            request._note_disconnect()


def track_hints(request: Request, scope: dict[str, Any], send: _Send) -> _Send:
    """Let ``request`` send early hints through ``send``; returns the ``send`` to use from now on."""
    if scope.get("http_version") == "1.0":  # RFC 9110 §15.2: such a client must not get a 1xx
        return send
    request._early_hints = sender = HintSender(send)
    return sender

"""Validation of response header fields (RFC 9110 §5).

Servers differ in what they do with an invalid header: they drop the connection,
answer ``500``, or could send it as is, which lets a value that contains a line
break add headers of its own. So it is refused where it is set.
"""

from __future__ import annotations

import re

_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
_INVALID_IN_VALUE = re.compile(r"[^\t\x20-\x7e\x80-\xff]")
_INVALID_IN_COOKIE_NAME = re.compile(r"[=;\s]")
_WHOLE_NUMBER = re.compile(r"-?[0-9]+")
_SAME_SITE = frozenset(("lax", "strict", "none"))

#: Names that need no check; only a shortcut, any other valid name works as well.
COMMON_NAMES = frozenset(
    "accept-ranges age allow cache-control content-disposition content-encoding content-language "
    "content-length content-location content-range content-type date etag expires last-modified link "
    "location retry-after server set-cookie vary www-authenticate x-request-id".split()
)

#: Media types of most responses, which need no check either.
COMMON_MEDIA_TYPES = frozenset(
    (
        "application/json",
        "application/octet-stream",
        "application/problem+json",
        "text/event-stream",
        "text/html; charset=utf-8",
        "text/plain; charset=utf-8",
    )
)


def check_field(name: object, value: object) -> None:
    """Raise unless ``name`` is a token and ``value`` has only characters a header can carry.

    The value is left out of the message: it may be a cookie or another secret.
    """
    if not isinstance(name, str) or not isinstance(value, str):
        raise TypeError(
            f"header names and values must be str, got {type(name).__name__} and {type(value).__name__}"
        )
    if name not in COMMON_NAMES and _NAME.fullmatch(name) is None:
        raise ValueError(f"invalid header name {name!r}")
    if value.isascii() and value.isprintable():  # much cheaper than the search
        return
    found = _INVALID_IN_VALUE.search(value)
    if found is None:
        return
    char = found[0]
    if char > "\xff":
        raise ValueError(
            f"the value of header {name!r} is not latin-1 encodable: it contains {ascii(char)}; "
            "percent-encode it or use an encoding such as RFC 8187"
        )
    raise ValueError(f"the value of header {name!r} contains the control character {char!r}")


def check_cookie(
    name: object, value: object, *, max_age: object, path: object, domain: object, same_site: object
) -> None:
    """Raise if a part of a ``Set-Cookie`` value could add an attribute or name another cookie.

    What no header can carry is left to :func:`check_field`. Browsers accept more
    than the grammar of RFC 6265 in names and values, so only what changes the
    meaning is refused. Messages leave the parts out: they may be secret.
    """
    found = _INVALID_IN_COOKIE_NAME.search(str(name))
    if found is not None:
        raise ValueError(f"the cookie name contains {found[0]!r}")
    if not name:
        raise ValueError("the cookie name is empty")
    for part, text in (("value", value), ("path", path), ("domain", domain)):
        if text and ";" in str(text):
            raise ValueError(f"the cookie {part} contains ';', which starts an attribute; percent-encode it")
    if max_age is not None and _WHOLE_NUMBER.fullmatch(str(max_age)) is None:
        raise ValueError("the cookie max_age is not a whole number of seconds")
    if same_site and str(same_site).lower() not in _SAME_SITE:
        raise ValueError("the cookie same_site is not 'lax', 'strict' or 'none'")

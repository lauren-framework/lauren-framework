"""Validation of response header fields (RFC 9110 §5).

Servers differ in what they do with an invalid header: they drop the connection,
answer ``500``, or could send it as is, which lets a value that contains a line
break add headers of its own. So it is refused where it is set.
"""

from __future__ import annotations

import re

_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
_INVALID_IN_VALUE = re.compile(r"[^\t\x20-\x7e\x80-\xff]")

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

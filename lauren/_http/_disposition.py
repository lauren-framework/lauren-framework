"""``Content-Disposition`` (RFC 6266) with RFC 8187 ``filename*`` for non-ASCII names."""

from __future__ import annotations

import re
import unicodedata
from urllib.parse import quote

#: Characters that make a name need ``filename*``: anything but printable ASCII, a quote, a backslash, ``%``.
_PLAIN = re.compile(r"[\x20-\x21\x23-\x24\x26-\x5b\x5d-\x7e]*")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_NOT_IN_A_NAME = re.compile(r"[\x00-\x1f\x7f\ud800-\udfff]")
#: ``attr-char`` of RFC 8187 §3.2.1 beyond the unreserved set ``quote`` already keeps.
_ATTR_CHAR_SAFE = "!#$&+^`|"


def _ascii_fallback(name: str) -> str:
    """A printable-ASCII rendering of ``name`` for clients without ``filename*`` support.

    Accents are dropped (``résumé`` → ``resume``), every other non-ASCII
    character becomes ``_``, and a quote or backslash is escaped.
    """
    folded = "".join(ch for ch in unicodedata.normalize("NFKD", name) if not unicodedata.combining(ch))
    out: list[str] = []
    for ch in folded:
        if ch in '"\\':
            out.append("\\" + ch)
        elif " " <= ch <= "~":
            out.append(ch)
        else:
            out.append("_")
    return "".join(out)


def clean_filename(name: str) -> str:
    """``name`` with ``_`` for what :func:`content_disposition` cannot send: control characters, lone surrogates."""
    return _NOT_IN_A_NAME.sub("_", name)


def content_disposition(filename: str | None, *, inline: bool = False) -> str:
    """Build a ``Content-Disposition`` field value for ``filename``.

    The result is always Latin-1 encodable, so it can never crash the
    response. A plain printable-ASCII name is sent as ``filename="..."``; any
    other name (quotes, backslashes, ``%``, accents, CJK, emoji) also gets an
    exact ``filename*=UTF-8''...`` (RFC 8187) next to an ASCII fallback.
    ``filename=None`` yields just ``inline`` / ``attachment``. A control
    character (CR, LF, NUL, ...) in the name raises :class:`ValueError`.
    """
    kind = "inline" if inline else "attachment"
    if filename is None:
        return kind
    if _CONTROL.search(filename):
        raise ValueError(f"a filename must not contain control characters: {filename!r}")
    if _PLAIN.fullmatch(filename):
        return f'{kind}; filename="{filename}"'
    encoded = quote(filename, safe=_ATTR_CHAR_SAFE, encoding="utf-8", errors="strict")
    return f"{kind}; filename=\"{_ascii_fallback(filename)}\"; filename*=UTF-8''{encoded}"

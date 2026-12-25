"""The lines of a server-sent event (private module; no imports, so any module can use it).

CR, LF and CRLF all end a line of an event stream, and an empty line ends the event. A value that
contains one must therefore never be written as it is: the rest of it would be read as further
fields, or as an event of its own.
"""

from __future__ import annotations


def value_lines(field: str, value: str) -> list[str]:
    """``value`` as one ``field: ...`` line for each of its lines; the client joins them with LF.

    Not ``str.splitlines()``: it also splits at characters that end no line here, such as U+2028.
    """
    if "\r" in value:
        value = value.replace("\r\n", "\n").replace("\r", "\n")
    return [f"{field}: {line}" for line in value.split("\n")]


def event_line(name: object) -> str:
    """The ``event:`` line; a name has no lines, so their ends become spaces."""
    return "event: " + str(name).replace("\n", " ").replace("\r", " ")


def id_line(ident: object) -> str:
    """The ``id:`` line, without line ends."""
    return "id: " + str(ident).replace("\n", "").replace("\r", "")


def json_line(body: bytes) -> bytes:
    """Encoded JSON without U+2028, U+2029 and U+0085, which many readers take for line ends.

    They end no line of an event stream or of JSON Lines, but ``str.splitlines()`` and the line
    readers built on it, such as those of httpx, split there. JSON has them only inside strings.
    """
    if b"\xe2\x80\xa8" in body or b"\xe2\x80\xa9" in body or b"\xc2\x85" in body:
        body = body.replace(b"\xe2\x80\xa8", b"\\u2028").replace(b"\xe2\x80\xa9", b"\\u2029")
        body = body.replace(b"\xc2\x85", b"\\u0085")
    return body


def data_lines(body: bytes) -> bytes:
    """The ``data:`` lines of encoded JSON. Few encoders write line breaks between the values."""
    body = json_line(body)
    if b"\n" in body or b"\r" in body:
        return "\n".join(value_lines("data", body.decode("utf-8"))).encode("utf-8")
    return b"data: " + body

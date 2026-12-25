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


def data_lines(body: bytes) -> bytes:
    """The ``data:`` lines of encoded JSON. Few encoders write line breaks between the values."""
    if b"\n" in body or b"\r" in body:
        return "\n".join(value_lines("data", body.decode("utf-8"))).encode("utf-8")
    return b"data: " + body

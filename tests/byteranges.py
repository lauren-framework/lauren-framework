"""A strict ``multipart/byteranges`` reader for tests; it shares no code with the writer."""

from __future__ import annotations

import re


def parse_byteranges(content_type: str, body: bytes) -> list[tuple[dict[str, str], bytes]]:
    """The parts as ``(headers, data)``; asserts that the framing is exactly RFC 2046's."""
    match = re.fullmatch(r"multipart/byteranges; boundary=([0-9a-zA-Z]{16,70})", content_type)
    assert match is not None, content_type
    delimiter = b"--" + match[1].encode()
    assert body.startswith(delimiter + b"\r\n")
    first, *middle, last = (b"\r\n" + body).split(b"\r\n" + delimiter)
    assert first == b"" and last == b"--\r\n"
    parts = []
    for raw in middle:
        assert raw.startswith(b"\r\n")
        head, separator, data = raw[2:].partition(b"\r\n\r\n")
        assert separator
        lines = [line.split(": ", 1) for line in head.decode("latin-1").split("\r\n")]
        parts.append(({name.lower(): value for name, value in lines}, data))
    return parts

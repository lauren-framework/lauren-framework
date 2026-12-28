"""Blank lines and SSE comments between the records of a ``Stream[T]`` body are skipped."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from lauren.exceptions import ExtractorError
from lauren.streaming import StreamReader

#: Format, two records with their ends, and what may stand between records.
CASES = [
    ("jsonlines", b"1\n", b"2\n", b"\n"),
    ("ndjson", b"1\n", b"2\n", b" \t\n"),
    ("sse", b"data: 1\n\n", b"data: 2\n\n", b": ping\n\n"),
    ("sse", b"data: 1\n\n", b"data: 2\n\n", b"\n\n"),
]


async def read(name: str, chunks: list[bytes]) -> list[Any]:
    """The items when each chunk is waited for, as on a real connection."""
    waiting = iter(chunks)

    class Double:
        async def _receive(self) -> Any:
            await asyncio.sleep(0)
            chunk = next(waiting, None)
            return {"type": "http.request", "body": chunk or b"", "more_body": chunk is not None}

    reader: StreamReader[Any] = StreamReader(request=Double(), inner_type=int, format=name, field_name="x")
    return [item async for item in reader]


@pytest.mark.parametrize("count", [1, 3, 5_000])
@pytest.mark.parametrize("name, first, second, blank", CASES)
async def test_what_stands_between_records_is_skipped(
    name: str, first: bytes, second: bytes, blank: bytes, count: int
) -> None:
    body = blank * count + first + blank * count + second + blank * count
    assert await read(name, [body]) == [1, 2]
    assert await read(name, [blank * count, first, blank * count, second, blank * count]) == [1, 2]
    if count < 5_000:
        assert await read(name, [body[at : at + 1] for at in range(len(body))]) == [1, 2]
    assert await read(name, [blank * count]) == []


async def test_a_broken_record_after_a_blank_line_is_still_refused() -> None:
    with pytest.raises(ExtractorError):
        await read("ndjson", [b"\n", b"\nx\n"])

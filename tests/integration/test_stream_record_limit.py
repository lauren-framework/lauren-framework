"""One record of a ``Stream[T]`` body may be as large as a body, ``max_body_size``; the stream may be longer."""

from __future__ import annotations

from typing import Any

import pytest

from lauren import LaurenFactory, Stream, controller, module, post, streaming
from lauren.exceptions import RequestBodyTooLarge
from lauren.streaming import StreamReader

LIMIT = 100
#: Content type, what a record has in front of its JSON, and its end.
FRAMINGS = {
    "jsonlines": ("application/json+stream", "", b"\n"),
    "ndjson": ("application/x-ndjson", "", b"\n"),
    "sse": ("text/event-stream", "data: ", b"\n\n"),
    "sse-crlf": ("text/event-stream", "data: ", b"\r\n\r\n"),
}


def record(name: str, size: int) -> bytes:
    """A record of ``size`` bytes, without its end."""
    text = FRAMINGS[name][1] + '{"s": "%s"}'
    return (text % ("x" * (size - len(text) + 2))).encode()


async def upload(name: str, chunks: list[bytes], *, route_limit: int | None = None) -> tuple[int, int, Any]:
    """The number of records the handler got, the status, and how many bytes the app read."""
    count = 0
    error: Any = None

    @controller("/")
    class Routes:
        @post("/", max_body_size=route_limit)
        async def read(self, items: Stream[dict]) -> dict[str, Any]:  # type: ignore[type-arg]
            nonlocal count, error
            try:
                async for _ in items:
                    count += 1
            except RequestBodyTooLarge as exc:
                error = exc
                assert [item async for item in items] == []  # it is over
                raise
            return {}

    @module(controllers=[Routes])
    class App: ...

    status = read = 0
    waiting = iter(chunks)

    async def receive() -> Any:
        nonlocal read
        chunk = next(waiting, None)
        read += len(chunk or b"")
        return {"type": "http.request", "body": chunk or b"", "more_body": chunk is not None}

    async def send(message: Any) -> None:
        nonlocal status
        status = message.get("status", status)

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/",
        "query_string": b"",
        "headers": [(b"content-type", FRAMINGS[name][0].encode())],
    }
    app = LaurenFactory.create(App, max_body_size=LIMIT if route_limit is None else 1, lazy_startup=True)
    await app(scope, receive, send)
    if error is not None:
        assert error.detail == {"max_body_size": LIMIT}
    return count, status, read


def split(body: bytes, size: int) -> list[bytes]:
    return [body[at : at + size] for at in range(0, len(body), size)]


@pytest.mark.parametrize("size", [1, 7, 10_000])
@pytest.mark.parametrize("name", FRAMINGS)
async def test_a_record_may_be_as_large_as_a_body(name: str, size: int) -> None:
    """Many of them may be larger together: a feed has no end."""
    end = FRAMINGS[name][2]
    assert (await upload(name, split((record(name, LIMIT) + end) * 5, size)))[:2] == (5, 200)
    larger = record(name, LIMIT) + end + record(name, LIMIT + 1) + end
    assert (await upload(name, split(larger, size)))[:2] == (1, 413)


@pytest.mark.parametrize("name", FRAMINGS)
async def test_a_record_without_an_end_is_not_collected(name: str) -> None:
    count, status, read = await upload(name, [record(name, 40)] + [b"x" * 10] * 1_000)
    assert (count, status) == (0, 413)
    assert read <= LIMIT + 10


async def test_the_limit_of_the_route_counts() -> None:
    body = record("ndjson", LIMIT) + b"\n" + record("ndjson", LIMIT + 1) + b"\n"
    assert (await upload("ndjson", [body], route_limit=LIMIT))[:2] == (1, 413)


@pytest.mark.parametrize("size", [1, 10_000])
async def test_an_event_counts_with_all_of_its_lines(size: int) -> None:
    """Its field names, other fields and comments too, so that they cannot be endless either."""
    fits = b': comment\nid: 7\ndata: {"a":\ndata: 1}'
    fits += b"\n:" + b"c" * (LIMIT - len(fits) - 2)
    assert (await upload("sse", split(fits + b"\n\n", size)))[:2] == (1, 200)
    assert (await upload("sse", split(fits + b"c\n\n", size)))[:2] == (0, 413)


# -- work ------------------------------------------------------------------------------------


class Counted(bytearray):
    """Counts the bytes that are searched, copied out and appended."""

    work = 0

    def find(self, sub: Any, start: int = 0, *end: int) -> int:  # type: ignore[override]
        at = super().find(sub, start, *end)
        Counted.work += (len(self) if at < 0 else at + len(sub)) - start
        return at

    def __getitem__(self, key: Any) -> Any:
        part = super().__getitem__(key)
        if not isinstance(key, slice):
            return part
        Counted.work += len(part)
        return Counted(part)

    def __iadd__(self, other: Any) -> Any:
        Counted.work += len(other)
        return super().__iadd__(other)


class CountedSearch:
    """Counts what a pattern searches in the same way."""

    def __init__(self, pattern: Any) -> None:
        self.pattern = pattern

    def search(self, buffer: Any, start: int) -> Any:
        found = self.pattern.search(buffer, start)
        Counted.work += (found.end() if found is not None else len(buffer)) - start
        return found


async def work(name: str, chunks: list[bytes]) -> int:
    class Double:
        async def _receive(self) -> Any:
            return {"type": "http.request", "body": chunks.pop(0), "more_body": bool(chunks)}

    reader: StreamReader[Any] = StreamReader(
        request=Double(), inner_type=Any, format=name[:3] if name[:3] == "sse" else name, field_name="x"
    )
    reader._buffer = Counted()  # type: ignore[assignment]
    Counted.work = 0
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(streaming, "_SSE_BLANK_LINE", CountedSearch(streaming._SSE_BLANK_LINE))
        async for _ in reader:
            pass
    return Counted.work


@pytest.mark.parametrize("name", FRAMINGS)
async def test_a_record_in_many_chunks_takes_work_in_proportion_to_its_size(name: str) -> None:
    body = record(name, 20_000) + FRAMINGS[name][2]
    assert await work(name, split(body, 10)) < 6 * len(body)


@pytest.mark.parametrize("name", FRAMINGS)
async def test_many_records_in_one_chunk_take_work_in_proportion_to_their_size(name: str) -> None:
    body = (record(name, 20) + FRAMINGS[name][2]) * 1_000
    assert await work(name, [body]) < 6 * len(body)

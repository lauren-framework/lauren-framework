"""Property tests: the disconnect watcher never loses or reorders a request body byte (F32).

For *any* chunking of a request body, and wherever the watcher starts relative to
the body reader, the reader sees exactly the bytes the client sent — and the
watcher, which only ever reads ``receive()`` after the body is complete, still
learns about the disconnect that follows.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

hypothesis = pytest.importorskip("hypothesis")
from hypothesis import given, settings  # noqa: E402
from hypothesis import strategies as st  # noqa: E402

from lauren._disconnect import ensure_watcher  # noqa: E402
from lauren.types import AppState, ByteStream, ClientInfo, Headers, Request, ServerInfo  # noqa: E402

chunkings = st.lists(st.binary(max_size=24), min_size=1, max_size=10)


class Wire:
    """``receive()`` of a client that sends ``chunks`` and then waits to disconnect."""

    def __init__(self, chunks: list[bytes]) -> None:
        self.messages = [
            {"type": "http.request", "body": chunk, "more_body": index < len(chunks) - 1}
            for index, chunk in enumerate(chunks)
        ]
        self.gone = asyncio.Event()

    async def __call__(self) -> dict[str, Any]:
        if self.messages:
            return self.messages.pop(0)
        await self.gone.wait()
        return {"type": "http.disconnect"}


def request_for(wire: Wire, size: int) -> Request:
    return Request(
        method="POST",
        path="/up",
        headers=Headers([("content-length", str(size))]),
        client=ClientInfo(None, None),
        server=ServerInfo(None, None),
        receive=wire,
        app_state=AppState(),
        max_body_size=1_000_000,
    )


async def exercise(chunks: list[bytes], reader: str, start_watcher_first: bool, yields: int) -> None:
    expected = b"".join(chunks)
    wire = Wire(chunks)
    request = request_for(wire, len(expected))
    watcher = ensure_watcher(request) if start_watcher_first else None

    async def read() -> bytes:
        if reader == "body":
            return await request.body()
        if reader == "stream":
            return b"".join([chunk async for chunk in request.stream()])
        collected: list[bytes] = []
        async for chunk in ByteStream(request):
            collected.append(chunk)
            for _ in range(yields):
                await asyncio.sleep(0)
        return b"".join(collected)

    for _ in range(yields):
        await asyncio.sleep(0)
    if watcher is None:
        got = await read()
        watcher = ensure_watcher(request)  # started after the body: must not see any of it
    else:
        got = await read()
    assert got == expected

    wire.gone.set()
    await asyncio.wait_for(watcher.wait(), 5)
    assert request.disconnected is True
    await watcher.aclose()


@settings(max_examples=60, deadline=None)
@given(
    chunks=chunkings,
    reader=st.sampled_from(["body", "stream", "bytestream"]),
    start_watcher_first=st.booleans(),
    yields=st.integers(min_value=0, max_value=3),
)
def test_no_body_byte_is_lost_whatever_the_chunking_and_watcher_timing(
    chunks: list[bytes], reader: str, start_watcher_first: bool, yields: int
) -> None:
    asyncio.run(exercise(chunks, reader, start_watcher_first, yields))

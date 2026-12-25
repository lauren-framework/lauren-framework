"""Files that change between the ``stat`` behind the headers and the read, and how files are read."""

from __future__ import annotations

import asyncio
import os
import threading
from pathlib import Path
from typing import Any

import pytest

from lauren import LaurenFactory, Request, Response, controller, get, middleware, module, use_middlewares
from lauren._http import _file_body
from lauren._http._file_body import CHUNK_SIZE, FileBody, FileChangedError
from lauren.testing import TestClient

OLD = b"old content " * 100
NEW = b"NEW! " * 1000


def _client(path: Path, change: Any, **options: Any) -> TestClient:
    """An app whose middleware runs ``change()`` once the headers of the file were made."""

    @middleware()
    class Change:
        async def dispatch(self, request: Request, call_next: Any) -> Response:
            response = await call_next(request)
            change()
            return response.with_header("x-kept", "1")

    @controller("/")
    class Files:
        @get("/")
        @use_middlewares(Change)
        async def read(self) -> Response:
            return await Response.file(path, **options)

        @get("/current")
        async def current(self) -> Response:
            return await Response.file(path, **options)

    @module(controllers=[Files])
    class App: ...

    path.write_bytes(OLD)
    return TestClient(LaurenFactory.create(App))


@pytest.mark.parametrize("asked", [None, "bytes=0-9", "bytes=0-9,50-59"])
@pytest.mark.parametrize("etag", [True, "weak"])
def test_a_changed_file_is_sent_whole_with_its_own_validators(tmp_path: Path, asked: Any, etag: Any) -> None:
    path = tmp_path / "a.txt"
    client = _client(path, lambda: path.write_bytes(NEW), etag=etag)
    response = client.get("/", headers={"range": asked} if asked else {})
    current = client.get("/current")

    assert response.status_code == 200
    assert response.body == NEW
    assert response.header("content-range") is None
    for name in ("content-length", "content-type", "etag", "last-modified", "content-disposition"):
        assert response.header(name) == current.header(name), name
    assert response.header("x-kept") == "1"


def test_a_change_that_keeps_the_size_is_noticed(tmp_path: Path) -> None:
    path = tmp_path / "a.txt"

    def change() -> None:
        path.write_bytes(OLD.upper())
        os.utime(path, (1_000_000_000, 1_000_000_000))

    client = _client(path, change)
    response = client.get("/", headers={"range": "bytes=0-9"})
    assert response.status_code == 200 and response.body == OLD.upper()
    assert response.header("last-modified") == "Sun, 09 Sep 2001 01:46:40 GMT"
    assert response.header("etag") == client.get("/current").header("etag")


def test_a_custom_etag_of_the_old_content_is_dropped(tmp_path: Path) -> None:
    path = tmp_path / "a.txt"
    client = _client(path, lambda: path.write_bytes(NEW), etag=lambda path, stat: "v1", last_modified=False)
    response = client.get("/")
    assert response.body == NEW
    assert response.header("etag") is None and response.header("last-modified") is None


def test_a_file_that_is_gone_is_a_404(tmp_path: Path) -> None:
    path = tmp_path / "a.txt"
    client = _client(path, path.unlink, max_age=3600)
    response = client.get("/")
    assert (response.status_code, response.body, response.header("content-length")) == (404, b"", "0")
    for name in ("etag", "last-modified", "cache-control", "content-disposition", "accept-ranges"):
        assert response.header(name) is None, name
    assert response.header("x-kept") == "1"


def _body(path: Path, content: bytes, *pieces: Any, chunk_size: int = CHUNK_SIZE) -> FileBody:
    path.write_bytes(content)
    stat = path.stat()
    return FileBody(
        str(path),
        pieces or [(0, len(content))],
        size=stat.st_size,
        mtime_ns=stat.st_mtime_ns,
        chunk_size=chunk_size,
    )


@pytest.fixture
def files(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Every file object the reader opened."""
    opened: list[Any] = []

    def spy(*args: Any, **kwargs: Any) -> Any:
        opened.append(open(*args, **kwargs))
        return opened[-1]

    monkeypatch.setattr(_file_body, "open", spy, raising=False)
    return opened


@pytest.fixture
def hops(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    import anyio.to_thread

    calls: list[Any] = []
    real = anyio.to_thread.run_sync

    async def counted(*args: Any, **kwargs: Any) -> Any:
        calls.append(args)
        return await real(*args, **kwargs)

    monkeypatch.setattr(anyio.to_thread, "run_sync", counted)
    return calls


@pytest.mark.parametrize(
    ("size", "expected"), [(0, 1), (1, 1), (CHUNK_SIZE, 1), (CHUNK_SIZE + 1, 2), (3 * CHUNK_SIZE, 3)]
)
async def test_how_often_a_file_goes_to_a_thread(
    tmp_path: Path, files: list[Any], hops: list[Any], size: int, expected: int
) -> None:
    content = os.urandom(size)
    chunks = [chunk async for chunk in _body(tmp_path / "a", content)]
    assert b"".join(chunks) == content
    assert all(0 < len(chunk) <= CHUNK_SIZE for chunk in chunks)
    assert len(hops) == expected
    assert [file.closed for file in files] == [True]


async def test_small_pieces_share_a_chunk_and_none_is_larger_than_asked(
    tmp_path: Path, hops: list[Any]
) -> None:
    content = os.urandom(1000)
    pieces = [b"<head>", (900, 50), b"--", (0, 30), b"x" * 25, (950, 50), (3, 0)]
    chunks = [chunk async for chunk in _body(tmp_path / "a", content, *pieces, chunk_size=64)]
    assert b"".join(chunks) == b"<head>" + content[900:950] + b"--" + content[:30] + b"x" * 25 + content[950:]
    assert [len(chunk) for chunk in chunks] == [64, 64, 35]
    assert len(hops) == 3


async def test_reading_a_changed_file_without_the_dispatcher_fails(tmp_path: Path, files: list[Any]) -> None:
    body = _body(tmp_path / "a", OLD)
    (tmp_path / "a").write_bytes(NEW)
    with pytest.raises(FileChangedError):
        async for _ in body:
            pass
    assert files[0].closed


async def test_a_file_that_shrinks_while_it_is_read_ends_short(tmp_path: Path, files: list[Any]) -> None:
    opened = await _body(tmp_path / "a", bytes(100), (0, 100), b"end", chunk_size=40).open()
    os.truncate(tmp_path / "a", 50)
    assert b"".join([chunk async for chunk in opened]) == bytes(50)
    assert files[0].closed


@pytest.mark.parametrize("path", ["/", "/?range"])
def test_a_client_that_leaves_closes_the_file(tmp_path: Path, files: list[Any], path: str) -> None:
    async def leave(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.body":
            raise OSError("gone")

    _drive(tmp_path, leave, ranged="range" in path)
    assert [file.closed for file in files] == [True]


def test_a_failure_to_send_the_headers_closes_the_file(tmp_path: Path, files: list[Any]) -> None:
    async def fail(message: dict[str, Any]) -> None:
        raise OSError("gone")

    _drive(tmp_path, fail)
    assert [file.closed for file in files] == [True]


def test_a_disconnect_while_the_server_is_slow_closes_the_file(tmp_path: Path, files: list[Any]) -> None:
    async def stall(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.body":
            await asyncio.sleep(30)

    _drive(tmp_path, stall, disconnect=True)
    assert [file.closed for file in files] == [True]


def _drive(tmp_path: Path, send: Any, *, ranged: bool = False, disconnect: bool = False) -> None:
    path = tmp_path / "big"
    client = _client(path, lambda: None)
    path.write_bytes(bytes(4 * CHUNK_SIZE))
    first = True

    async def receive() -> dict[str, Any]:
        nonlocal first
        if first:
            first = False
            return {"type": "http.request", "body": b"", "more_body": False}
        await asyncio.sleep(0.05 if disconnect else 30)
        return {"type": "http.disconnect"}

    headers = [(b"range", f"bytes=0-9,100-{3 * CHUNK_SIZE}".encode())] if ranged else []
    scope = {"type": "http", "method": "GET", "path": "/", "query_string": b"", "headers": headers}

    async def main() -> None:
        await asyncio.wait_for(client.app(scope, receive, send), 10)

    asyncio.run(main())


async def test_a_cancelled_read_leaves_the_closing_to_its_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reading, go_on = threading.Event(), threading.Event()
    closed_while_reading: list[bool] = []

    class Slow:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.file = open(*args, **kwargs)
            self.fileno, self.seek, self.close = self.file.fileno, self.file.seek, self.file.close

        def read(self, size: int) -> bytes:
            reading.set()
            go_on.wait(10)
            closed_while_reading.append(self.file.closed)
            return self.file.read(size)

    made: list[Slow] = []

    def slow_open(*args: Any, **kwargs: Any) -> Slow:
        made.append(Slow(*args, **kwargs))
        return made[-1]

    monkeypatch.setattr(_file_body, "open", slow_open, raising=False)
    task = asyncio.create_task(_body(tmp_path / "a", bytes(100)).open())
    await asyncio.to_thread(reading.wait, 10)
    task.cancel()
    await asyncio.sleep(0.05)
    go_on.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    for _ in range(200):
        if made[0].file.closed:
            break
        await asyncio.sleep(0.01)
    assert closed_while_reading == [False]
    assert made[0].file.closed

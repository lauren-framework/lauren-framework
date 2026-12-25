"""Files behind ``compression()``: cached ones are compressed once, others are sent as without it."""

from __future__ import annotations

import gzip
import os
import threading
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from lauren import LaurenFactory, Request, Response, controller, get, middleware, module
from lauren import _static_cache, _staticfiles
from lauren._http import _file_body
from lauren.middlewares import compression
from lauren.static_files import StaticFileCache, StaticFilesModule
from lauren.testing import TestClient

TEXT = b"All work and no play makes Jack a dull boy.\n" * 100
GZIP = {"accept-encoding": "gzip"}


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """The cache's clock; every file changed long ago."""
    now = SimpleNamespace(value=1000.0)
    fake = SimpleNamespace(monotonic=lambda: now.value, time=lambda: 4e9)
    monkeypatch.setattr(_static_cache, "time", fake)
    monkeypatch.setattr(_staticfiles, "time", fake)
    return now


@pytest.fixture
def work(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, int, bool]]:
    """``(coding, level, in the main thread)`` for each compression of a cached file."""
    done: list[tuple[str, int, bool]] = []
    compress = _static_cache.StoredFile.compress

    def record(self: Any, coding: str, level: int, encode: Any) -> bytes:
        def counted(content: bytes) -> bytes:
            done.append((coding, level, threading.current_thread() is threading.main_thread()))
            return encode(content)

        return compress(self, coding, level, counted)

    monkeypatch.setattr(_static_cache.StoredFile, "compress", record)
    return done


def _client(
    root: Path, *middlewares: Any, cache: StaticFileCache | None = StaticFileCache(), **options: Any
) -> TestClient:
    tree = StaticFilesModule.for_root("/", directory=root, cache=cache, **options)

    @module(imports=[tree])
    class App: ...

    return TestClient(LaurenFactory.create(App, global_middlewares=list(middlewares)))


@pytest.fixture
def root(tmp_path: Path, clock: SimpleNamespace) -> Path:
    (tmp_path / "a.txt").write_bytes(TEXT)
    return tmp_path


# -- Cached files -----------------------------------------------------------


def test_a_cached_file_is_compressed_once(root: Path, work: list[Any], clock: SimpleNamespace) -> None:
    client = _client(root, compression(algorithms="gzip"))
    plain = client.get("/a.txt")
    for _ in range(3):
        response = client.get("/a.txt", headers=GZIP)
        assert response.status_code == 200 and gzip.decompress(response.body) == TEXT
        assert response.header("content-encoding") == "gzip"
        assert response.header("content-length") == str(len(response.body))
        assert response.header("vary") == plain.header("vary") == "Accept-Encoding"
        assert response.header("etag") == f"W/{plain.header('etag')}"
        assert response.header("accept-ranges") is None
        for name in ("content-type", "last-modified", "cache-control"):
            assert response.header(name) == plain.header(name)
        clock.value += 2  # looked at again, unchanged
    assert work == [("gzip", 6, False)]
    assert plain.body == TEXT and plain.header("accept-ranges") == "bytes"


def test_head_has_the_headers_of_get(root: Path) -> None:
    client = _client(root, compression(algorithms="gzip"))
    for headers in (GZIP, {}):
        head = client.request("HEAD", "/a.txt", headers=headers)
        whole = client.get("/a.txt", headers=headers)
        assert head.body == b""
        assert sorted(head.headers.multi_items()) == sorted(whole.headers.multi_items())


def test_conditional_requests(root: Path) -> None:
    client = _client(root, compression(algorithms="gzip"))
    weak = client.get("/a.txt", headers=GZIP).header("etag")
    strong = client.get("/a.txt").header("etag")
    for tag in (weak, strong):
        response = client.get("/a.txt", headers={**GZIP, "if-none-match": tag})
        assert (response.status_code, response.body) == (304, b"")
        assert response.header("etag") == tag and response.header("vary") == "Accept-Encoding"


def test_ranges_are_of_the_uncompressed_file(root: Path, work: list[Any]) -> None:
    client = _client(root, compression(algorithms="gzip"))
    strong = client.get("/a.txt").header("etag")
    part = client.get("/a.txt", headers={**GZIP, "range": "bytes=4-7", "if-range": strong})
    assert (part.status_code, part.body) == (206, TEXT[4:8])
    assert part.header("etag") == strong and part.header("content-encoding") is None
    assert part.header("vary") == "Accept-Encoding"
    parts = client.get("/a.txt", headers={**GZIP, "range": "bytes=0-1,9-10"})
    assert parts.status_code == 206 and parts.header("vary") == "Accept-Encoding"
    assert work == []
    # The rest of a compressed copy cannot be asked for: the whole file comes instead.
    whole = client.get("/a.txt", headers={**GZIP, "range": "bytes=4-7", "if-range": f"W/{strong}"})
    assert whole.status_code == 200 and gzip.decompress(whole.body) == TEXT


@pytest.mark.parametrize("change", ["rewrite", "delete"])
def test_a_change_shows_after_the_interval(
    root: Path, work: list[Any], clock: SimpleNamespace, change: str
) -> None:
    client = _client(root, compression(algorithms="gzip"))
    client.get("/a.txt", headers=GZIP)
    (root / "a.txt").write_bytes(TEXT.upper()) if change == "rewrite" else (root / "a.txt").unlink()
    clock.value += 0.9
    assert gzip.decompress(client.get("/a.txt", headers=GZIP).body) == TEXT
    clock.value += 0.1
    response = client.get("/a.txt", headers=GZIP)
    if change == "delete":
        assert response.status_code == 404
    else:
        assert gzip.decompress(response.body) == TEXT.upper()
        assert len(work) == 2


def test_a_file_that_does_not_shrink_is_tried_once(root: Path, work: list[Any]) -> None:
    noise = os.urandom(3000)
    (root / "noise.txt").write_bytes(noise)
    client = _client(root, compression(algorithms="gzip"))
    for _ in range(3):
        response = client.get("/noise.txt", headers=GZIP)
        assert response.body == noise and response.header("content-encoding") is None
        assert response.header("accept-ranges") == "bytes" and not response.header("etag").startswith("W/")
        assert response.header("vary") == "Accept-Encoding"
    assert len(work) == 1


@pytest.mark.parametrize("why", ["small", "type", "no-transform", "precompressed"])
def test_what_is_never_compressed(root: Path, work: list[Any], why: str) -> None:
    @middleware()
    class NoTransform:
        async def dispatch(self, request: Request, call_next: Any) -> Response:
            return (await call_next(request)).with_header("cache-control", "no-transform")

    name, middlewares, options = "a.txt", [compression(algorithms="gzip")], {}
    if why == "small":
        middlewares = [compression(algorithms="gzip", minimum_size=len(TEXT) + 1)]
    elif why == "type":
        name = "a.bin"
        (root / name).write_bytes(TEXT)
    elif why == "no-transform":
        middlewares.append(NoTransform)
    else:
        (root / "a.txt.gz").write_bytes(b"made at build time")
        options = {"precompressed": ("gzip",)}
    response = _client(root, *middlewares, **options).get(f"/{name}", headers=GZIP)
    assert response.status_code == 200 and work == []
    if why == "precompressed":
        assert response.body == b"made at build time" and response.header("content-encoding") == "gzip"
    else:
        assert response.body == TEXT and response.header("content-encoding") is None


def test_a_body_replaced_by_a_middleware_is_compressed_as_usual(root: Path, work: list[Any]) -> None:
    @middleware()
    class Shout:
        async def dispatch(self, request: Request, call_next: Any) -> Response:
            return (await call_next(request)).with_body(TEXT.upper())

    client = _client(root, compression(algorithms="gzip"), Shout)
    for _ in range(2):
        assert gzip.decompress(client.get("/a.txt", headers=GZIP).body) == TEXT.upper()
    assert work == []


def test_each_coding_and_level_is_kept_and_a_higher_level_is_respected(root: Path, work: list[Any]) -> None:
    pytest.importorskip("brotli")
    client = _client(root, compression(algorithms=("br", "gzip"), br_level=10, gzip_level=1))
    for coding in ("br", "gzip", "br", "gzip"):
        response = client.get("/a.txt", headers={"accept-encoding": coding})
        assert response.header("content-encoding") == coding
    assert [(coding, level) for coding, level, _ in work] == [("br", 10), ("gzip", 6)]


def test_other_spellings_of_a_path_share_the_compressed_form(root: Path, work: list[Any]) -> None:
    (root / "sub").mkdir()
    client = _client(root, compression(algorithms="gzip"))
    for path in ("/a.txt", "/sub/../a.txt", "/./a.txt"):
        assert client.get(path, headers=GZIP).header("content-encoding") == "gzip"
    assert len(work) == 1


# -- The store --------------------------------------------------------------


def _stored(store: _static_cache.FileStore, name: str, content: bytes) -> _static_cache.StoredFile:
    return _static_cache.StoredFile(store, (name, 1), content)


def _gz(content: bytes) -> bytes:
    return zlib.compress(content)


def test_compressed_forms_count_against_max_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_static_cache, "_REQUESTS_PER_COMPRESSION", 1)  # no limit
    store = _static_cache.FileStore(StaticFileCache(max_bytes=10_000))
    files = [_stored(store, name, os.urandom(1000) + bytes(1000)) for name in "abcde"]
    for file in files:
        assert file.compress("gzip", 6, _gz)
        assert store.used == sum(entry.cost for entry in store._entries.values()) <= 10_000
    assert files[0].compressed("gzip", 6) is None and files[-1].compressed("gzip", 6)


def test_compressed_forms_go_with_the_file() -> None:
    store = _static_cache.FileStore(StaticFileCache())
    response = _staticfiles.FileResponse(__file__, size=len(TEXT))
    for name in ("old", "other"):
        store.put((name, 0), response, TEXT, (name, 1), 0.0, key_size=3)
        _stored(store, name, TEXT).compress("gzip", 6, _gz)
    assert store.confirm(("old", 0), ("old", 2), 1.0) is None
    assert _stored(store, "old", TEXT).compressed("gzip", 6) is None
    assert _stored(store, "other", TEXT).compressed("gzip", 6)
    held = sum(len(content.data) for content in store._contents.values())
    assert store.used == held + sum(entry.cost for entry in store._entries.values())


def test_concurrent_requests_compress_once() -> None:
    store = _static_cache.FileStore(StaticFileCache())
    started, go = threading.Event(), threading.Event()
    calls: list[int] = []

    def slow(content: bytes) -> bytes:
        calls.append(1)
        started.set()
        assert go.wait(10)
        return _gz(content)

    file = _stored(store, "a", TEXT)
    with ThreadPoolExecutor(4) as pool:
        first = pool.submit(file.compress, "gzip", 6, slow)
        assert started.wait(10)
        others = [pool.submit(file.compress, "gzip", 6, slow) for _ in range(3)]
        go.set()
        assert {f.result(10) for f in [first, *others]} == {_gz(TEXT)}
    assert len(calls) == 1 and store._making == {}


def test_a_failed_compression_is_not_remembered() -> None:
    store = _static_cache.FileStore(StaticFileCache())
    file = _stored(store, "a", TEXT)
    with pytest.raises(ZeroDivisionError):
        file.compress("gzip", 6, lambda content: bytes(1 // 0))
    assert file.compressed("gzip", 6) is None and store._making == {}
    assert file.compress("gzip", 6, _gz) == _gz(TEXT)


# -- Files that are not cached ----------------------------------------------


@pytest.mark.parametrize("cache", [None, StaticFileCache(max_file_size=10)])
def test_without_the_cache_a_file_is_sent_as_it_is(
    root: Path, work: list[Any], cache: StaticFileCache | None
) -> None:
    client = _client(root, compression(algorithms="gzip"), cache=cache)
    plain = _client(root, cache=None).get("/a.txt")
    response = client.get("/a.txt", headers=GZIP)
    assert response.body == TEXT and work == []
    assert sorted(response.headers.multi_items()) == sorted(plain.headers.multi_items())


@pytest.mark.parametrize("with_compression", [False, True])
@pytest.mark.parametrize("what", ["changed", "gone", "unreadable"])
def test_a_file_that_changes_before_it_is_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, what: str, with_compression: bool
) -> None:
    path = tmp_path / "a.txt"
    path.write_bytes(TEXT)

    def denied(*args: Any, **kwargs: Any) -> Any:
        raise PermissionError(13, "denied")

    @middleware()
    class Change:
        async def dispatch(self, request: Request, call_next: Any) -> Response:
            response = await call_next(request)
            if what == "changed":
                path.write_bytes(b"new")
            elif what == "gone":
                path.unlink()
            else:
                monkeypatch.setattr(_file_body, "open", denied, raising=False)
            return response

    @controller("/")
    class Files:
        @get("/")
        async def read(self) -> Response:
            return await Response.file(path)

    @module(controllers=[Files])
    class App: ...

    middlewares = [compression(algorithms="gzip")] if with_compression else []
    response = TestClient(LaurenFactory.create(App, global_middlewares=[*middlewares, Change])).get(
        "/", headers=GZIP
    )
    assert response.status_code == {"changed": 200, "gone": 404, "unreadable": 500}[what]
    if what == "changed":
        assert response.body == b"new" and response.header("content-length") == "3"

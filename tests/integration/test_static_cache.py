"""``StaticFilesModule.for_root(cache=StaticFileCache(...))``: small files served from memory."""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from lauren import LaurenFactory, module
from lauren import _static_cache, _staticfiles
from lauren.exceptions import StartupError
from lauren.middlewares import compression
from lauren.static_files import StaticFileCache, StaticFilesModule
from lauren.testing import TestClient

TEXT = b"0123456789" * 200


class Site:
    """A static tree, a clock the test moves, and counts of what touched the disk."""

    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.root = root
        self.now = 1000.0
        self.looks = self.reads = 0
        clock = SimpleNamespace(monotonic=lambda: self.now, time=lambda: 4e9)  # every file changed long ago
        lookup, read = _staticfiles._lookup, _staticfiles.read_small_file

        def look(*args: Any, **kwargs: Any) -> Any:
            self.looks += not kwargs.get("subpath") or args[1] == "shell.html"
            return lookup(*args, **kwargs)

        def read_file(*args: Any) -> Any:
            self.reads += 1
            return read(*args)

        monkeypatch.setattr(_static_cache, "time", clock)
        monkeypatch.setattr(_staticfiles, "time", clock)
        monkeypatch.setattr(_staticfiles, "_lookup", look)
        monkeypatch.setattr(_staticfiles, "read_small_file", read_file)

    def client(
        self, cache: StaticFileCache | None = StaticFileCache(), *middlewares: Any, **options: Any
    ) -> TestClient:
        tree = StaticFilesModule.for_root("/", directory=self.root, cache=cache, **options)

        @module(imports=[tree])
        class App: ...

        return TestClient(LaurenFactory.create(App, global_middlewares=list(middlewares)))

    @property
    def work(self) -> tuple[int, int]:
        return self.looks, self.reads


@pytest.fixture
def site(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Site:
    (tmp_path / "a.txt").write_bytes(TEXT)
    return Site(tmp_path, monkeypatch)


def test_the_disk_is_left_alone_within_the_interval(site: Site) -> None:
    client = site.client()
    for _ in range(3):
        assert client.get("/a.txt").body == TEXT
    assert site.work == (1, 1)
    site.now += 0.99
    client.get("/a.txt")
    assert site.work == (1, 1)
    site.now += 0.01  # a hit does not extend the interval
    client.get("/a.txt")
    assert site.work == (2, 1)  # looked at again, not read
    client.get("/a.txt")
    assert site.work == (2, 1)


def _headers(response: Any) -> list[tuple[str, str]]:
    return sorted((k, v) for k, v in response.headers.multi_items() if "boundary=" not in v)


@pytest.mark.parametrize("method", ["GET", "HEAD"])
@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"range": "bytes=5-14"},
        {"range": "bytes=0-1,100-109"},
        {"range": "bytes=9999-"},
        {"if-modified-since": "Fri, 01 Jan 2100 00:00:00 GMT"},
        {"if-none-match": "*"},
        {"accept-encoding": "gzip"},
    ],
)
@pytest.mark.parametrize("compressed", [False, True])
def test_a_cached_file_is_answered_like_any_other(
    site: Site, method: str, headers: dict[str, str], compressed: bool
) -> None:
    middlewares = [compression()] if compressed else []
    plain = site.client(None, *middlewares).request(method, "/a.txt", headers=headers)
    client = site.client(StaticFileCache(), *middlewares)
    for _ in range(2):
        response = client.request(method, "/a.txt", headers=headers)
        assert (response.status_code, _headers(response)) == (plain.status_code, _headers(plain))
        if "bytes=0-1," in headers.get("range", ""):
            assert len(response.body) == len(plain.body)
        else:
            assert response.body == plain.body


@pytest.mark.parametrize("change", ["write", "same size and time", "replace", "delete", "directory"])
def test_a_change_shows_after_the_interval(site: Site, change: str) -> None:
    path = site.root / "a.txt"
    client = site.client()
    old = client.get("/a.txt")
    if change == "write":
        path.write_bytes(b"new")
    elif change == "same size and time":
        stat = path.stat()
        other = site.root / "b.txt"
        other.write_bytes(TEXT[::-1])
        os.utime(other, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        os.replace(other, path)
    elif change == "replace":
        other = site.root / "b.txt"
        other.write_bytes(b"other")
        os.replace(other, path)
    else:
        path.unlink()
        if change == "directory":
            path.mkdir()
    site.now += 0.5
    assert client.get("/a.txt").body == old.body
    site.now += 0.5
    response = client.get("/a.txt")
    if change in ("delete", "directory"):
        assert response.status_code == 404
    else:
        assert (response.status_code, response.body) == (200, path.read_bytes())
        assert response.header("content-length") == str(len(response.body))


def test_an_interval_of_zero_looks_every_time(site: Site) -> None:
    client = site.client(StaticFileCache(check_interval=0))
    client.get("/a.txt")
    client.get("/a.txt")
    assert site.work == (2, 1)
    (site.root / "a.txt").write_bytes(b"new")
    assert client.get("/a.txt").body == b"new"


def test_a_file_that_just_changed_is_not_kept(site: Site, monkeypatch: pytest.MonkeyPatch) -> None:
    # Two writes within one tick of the file system's clock look the same afterwards.
    clock = SimpleNamespace(
        monotonic=lambda: site.now, time=lambda: (site.root / "a.txt").stat().st_mtime + 1
    )
    monkeypatch.setattr(_static_cache, "time", clock)
    client = site.client()
    assert client.get("/a.txt").body == TEXT
    assert client.get("/a.txt").body == TEXT
    assert site.work == (2, 2)


def test_a_file_that_changes_while_it_is_read_is_not_taken(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = site.root / "a.txt"
    stat = path.stat()
    path.write_bytes(TEXT + b"more")
    assert _static_cache.read_small_file(str(path), stat, 10_000) is None
    path.write_bytes(TEXT)
    stats = iter([path.stat(), os.stat_result((*path.stat()[:6], len(TEXT), 0, 0, 0))])
    monkeypatch.setattr(
        _static_cache, "os", SimpleNamespace(fstat=lambda fd: next(stats), stat_result=os.stat_result)
    )
    assert _static_cache.read_small_file(str(path), path.stat(), 10_000) is None


def test_memory_is_bounded_and_the_least_used_file_goes_first(site: Site) -> None:
    for name in "bcd":
        (site.root / f"{name}.txt").write_bytes(TEXT)
    client = site.client(StaticFileCache(max_bytes=3 * 4500))
    for name in "abcad":  # d takes the place of b
        client.get(f"/{name}.txt")
    assert site.reads == 4
    for name in "acd":
        client.get(f"/{name}.txt")
    assert site.reads == 4
    client.get("/b.txt")
    assert site.reads == 5


def test_content_in_memory_is_not_handed_to_the_server_by_path() -> None:
    response = _staticfiles.FileResponse(__file__, size=3)
    assert response.pathsend_path() is not None
    response._hold(b"abc")
    assert response.pathsend_path() is None
    assert response.with_header("x-a", "1").pathsend_path() is None  # type: ignore[attr-defined]


def test_the_store_counts_what_it_holds() -> None:
    store = _static_cache.FileStore(StaticFileCache(max_bytes=10_000))
    stat = os.stat(__file__)
    for size in (3000, 5000, 100, 9000):
        response = _staticfiles.FileResponse(__file__, size=size)
        store.put("same key", response, (1,), 0.0, key_size=8)
        store.put(size, response, (1,), 0.0, key_size=8)
        held = [entry.cost for entry in store._entries.values()]
        assert store.used == sum(held) <= 10_000
    assert _static_cache.identity(stat)


def test_larger_files_are_streamed(site: Site) -> None:
    client = site.client(StaticFileCache(max_file_size=len(TEXT) - 1))
    for _ in range(2):
        assert client.get("/a.txt").body == TEXT
    assert site.looks == 2


def test_codings_that_make_no_difference_share_an_entry(site: Site) -> None:
    (site.root / "a.txt.gz").write_bytes(b"compressed")
    client = site.client(precompressed=("gzip",))
    for coding, body in (
        ("gzip", b"compressed"),
        ("gzip, x-made-up", b"compressed"),
        ("x-other", TEXT),
        ("br", TEXT),
    ):
        response = client.get("/a.txt", headers={"accept-encoding": coding})
        assert response.header("vary") == "Accept-Encoding"
        assert (response.header("content-encoding") == "gzip") == (body != TEXT)
    assert site.reads == 2


def test_the_fallback_page_keeps_its_own_headers(site: Site) -> None:
    (site.root / "shell.html").write_bytes(b"<html>")
    client = site.client(spa_fallback="shell.html")
    for _ in range(2):
        assert client.get("/some/page", headers={"accept": "text/html"}).header("cache-control") == "no-cache"
        assert client.get("/shell.html").header("cache-control") == "public, max-age=3600"
        assert client.get("/some/page").status_code == 404
    assert site.reads == 2


def test_a_header_added_to_one_response_does_not_reach_the_next(site: Site) -> None:
    from lauren import Request, Response, middleware

    seen: list[bool] = []

    @middleware()
    class Tag:
        async def dispatch(self, request: Request, call_next: Any) -> Response:
            response = await call_next(request)
            seen.append("x-tag" in response.headers)
            response.headers.set("x-tag", "1")
            return response

    client = site.client(StaticFileCache(), Tag)
    client.get("/a.txt")
    client.get("/a.txt")
    assert seen == [False, False]


@pytest.mark.parametrize(
    "options",
    [
        {"max_bytes": 0},
        {"max_bytes": True},
        {"max_file_size": 1.5},
        {"check_interval": -1},
        {"check_interval": float("inf")},
        {"check_interval": float("nan")},
    ],
)
def test_limits_are_checked(options: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match=next(iter(options))):
        StaticFileCache(**options)


def test_the_option_wants_a_cache(tmp_path: Path) -> None:
    with pytest.raises(StartupError, match="expected a StaticFileCache, got bool"):
        StaticFilesModule.for_root("/", directory=tmp_path, cache=True)  # type: ignore[arg-type]

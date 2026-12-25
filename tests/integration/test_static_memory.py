"""``StaticFileCache``: deep links from memory, and what made-up requests and a small cache can cost."""

from __future__ import annotations

import gzip
import os
import tracemalloc
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from lauren import LaurenFactory, module
from lauren import _static_cache, _staticfiles
from lauren.middlewares import compression
from lauren.static_files import StaticFileCache, StaticFilesModule
from lauren.testing import TestClient

TEXT = b"All work and no play makes Jack a dull boy.\n" * 100
SHELL = b"<html>shell"
HTML = {"accept": "text/html"}
GZIP = {"accept-encoding": "gzip"}


class Site:
    """A tree with an SPA shell, a clock the test moves, and counts of trips to a thread and of disk reads."""

    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.root = root
        self.now = 1000.0
        self.reads: list[str] = []
        self.looks: list[str] = []
        clock = SimpleNamespace(monotonic=lambda: self.now, time=lambda: 4e9)  # every file changed long ago
        lookup, read = _staticfiles._lookup, _staticfiles.read_small_file

        def look(opts: Any, relative: str, *args: Any, **kwargs: Any) -> Any:
            self.looks.append(relative)
            return lookup(opts, relative, *args, **kwargs)

        def read_file(path: str, *args: Any) -> Any:
            self.reads.append(Path(path).name)
            return read(path, *args)

        monkeypatch.setattr(_static_cache, "time", clock)
        monkeypatch.setattr(_staticfiles, "time", clock)
        monkeypatch.setattr(_staticfiles, "_lookup", look)
        monkeypatch.setattr(_staticfiles, "read_small_file", read_file)
        (root / "index.html").write_bytes(SHELL)
        (root / "a.txt").write_bytes(TEXT)

    def client(self, *middlewares: Any, cache: Any = StaticFileCache(), **options: Any) -> TestClient:
        options.setdefault("spa_fallback", "index.html")
        tree = StaticFilesModule.for_root("/", directory=self.root, cache=cache, **options)

        @module(imports=[tree])
        class App: ...

        return TestClient(LaurenFactory.create(App, global_middlewares=list(middlewares)))


@pytest.fixture
def site(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Site:
    return Site(tmp_path, monkeypatch)


# -- Deep links ---------------------------------------------------------------


def test_a_deep_link_is_answered_from_memory(site: Site) -> None:
    client = site.client()
    first = client.get("/orders/1", headers=HTML)
    assert (first.status_code, first.body) == (200, SHELL)
    looks = len(site.looks)
    # ``orders`` does not exist, so nothing below it does.
    for path in ("/orders/1", "/orders/2", "/orders/2/edit", "/orders", "/orders/"):
        response = client.get(path, headers=HTML)
        assert (response.status_code, response.body) == (200, SHELL)
        assert sorted(response.headers.multi_items()) == sorted(first.headers.multi_items())
        assert client.request("HEAD", path, headers=HTML).header("etag") == first.header("etag")
        missing = client.get(path)
        assert (missing.status_code, missing.body) == (404, b"")
    assert len(site.looks) == looks


@pytest.mark.parametrize("name", ["orders", "orders/1", "orders/1/index.html"])
def test_a_file_created_at_a_deep_link_shows_after_the_interval(site: Site, name: str) -> None:
    client = site.client()
    url = "/orders/1/" if name.endswith("index.html") else f"/{name}"
    client.get(url, headers=HTML)
    site.now += 0.5
    client.get(url, headers=HTML)  # does not extend the interval
    (site.root / name).parent.mkdir(parents=True, exist_ok=True)
    (site.root / name).write_bytes(b"new")
    site.now += 0.4
    assert client.get(url, headers=HTML).body == SHELL
    site.now += 0.1
    assert client.get(url, headers=HTML).body == b"new"


def test_an_interval_of_zero_looks_for_every_deep_link(site: Site) -> None:
    client = site.client(cache=StaticFileCache(check_interval=0))
    client.get("/orders", headers=HTML)
    (site.root / "orders").write_bytes(b"new")
    assert client.get("/orders", headers=HTML).body == b"new"


def test_a_missing_name_does_not_hide_files_next_to_it(site: Site) -> None:
    (site.root / "docs").mkdir()
    (site.root / "docs" / "real.txt").write_bytes(b"real")
    client = site.client()
    for path in ("/docs/none", "/none/x", "/a.txt/x"):
        assert client.get(path, headers=HTML).body == SHELL
    assert client.get("/docs/real.txt", headers=HTML).body == b"real"
    assert client.get("/nonesuch.txt").status_code == 404
    assert client.get("/a.txt", headers=HTML).body == TEXT
    store = _static_cache.FileStore(StaticFileCache())
    store.put_missing("none", site.now)
    assert store.is_missing("none/x") and not store.is_missing("none/../a.txt")
    assert not store.is_missing("none\\..\\a.txt") and not store.is_missing("nonesuch")


@pytest.mark.skipif(os.name == "nt", reason="symlinks need a privilege on Windows")
def test_below_a_link_out_of_the_tree_the_answer_stays_403(
    site: Site, tmp_path_factory: pytest.TempPathFactory
) -> None:
    (site.root / "out").symlink_to(tmp_path_factory.mktemp("elsewhere"))
    (site.root / "broken").symlink_to(tmp_path_factory.mktemp("other") / "gone")
    client = site.client()
    for _ in range(2):
        assert client.get("/out/x/.hidden").status_code == 404
        assert client.get("/out/x/y").status_code == 403
        assert client.get("/broken").status_code == 403


def test_without_a_fallback_every_404_is_looked_up(site: Site) -> None:
    client = site.client(spa_fallback=None)
    for _ in range(3):
        assert client.get("/none").status_code == 404
    assert site.looks == ["none"] * 3


# -- Made-up requests ---------------------------------------------------------


def test_made_up_paths_push_out_no_file_and_take_bounded_memory(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_static_cache, "_MAX_MISSING", 20)
    client = site.client(cache=StaticFileCache(max_bytes=12_000))
    client.get("/a.txt")
    client.get("/", headers=HTML)
    reads = len(site.reads)
    for number in range(60):
        assert client.get(f"/made-up-{number}/{'x' * 300}", headers=HTML).body == SHELL
    assert client.get("/a.txt").body == TEXT
    assert len(site.reads) == reads


def test_missing_paths_take_about_a_megabyte_at_most() -> None:
    store = _static_cache.FileStore(StaticFileCache())
    tracemalloc.start()
    try:
        for number in range(5000):
            store.put_missing(f"{number:05}" + "\N{SNOWMAN}" * 251, 0.0)
            store.put_missing(f"{number:05}" + "x" * 252, 0.0)
        assert tracemalloc.get_traced_memory()[0] < 1_200_000
    finally:
        tracemalloc.stop()
    assert len(store._missing) == _static_cache._MAX_MISSING and store.used == 0


@pytest.mark.parametrize("what", ["spellings", "codings", "links"])
def test_one_file_under_many_names_pushes_out_no_other(site: Site, what: str) -> None:
    requests: list[tuple[str, dict[str, str]]] = []
    if what == "spellings":
        (site.root / "sub").mkdir()
        requests = [("/" + "sub/../" * n + "./" * m + "a.txt", {}) for n in range(5) for m in range(1, 5)]
    elif what == "codings":
        for bits in range(8):
            names = [name for i, name in enumerate(("br", "gzip", "zstd")) if bits & 1 << i]
            requests.append(("/a.txt", {"accept-encoding": ", ".join(names) or "identity"}))
    else:
        if os.name == "nt":
            pytest.skip("symlinks need a privilege on Windows")
        (site.root / "loop").symlink_to(site.root)
        requests = [("/" + "loop/" * n + "a.txt", {}) for n in range(1, 40)]
    (site.root / "other.txt").write_bytes(TEXT)
    # Room for both files and the entries that one file may have, but not for more copies of it.
    room = 2 * len(TEXT) + 3000 * (1 + _static_cache._MAX_NAMES)
    client = site.client(cache=StaticFileCache(max_bytes=room), precompressed=("br", "gzip", "zstd"))
    client.get("/other.txt")
    for path, headers in requests:
        assert client.get(path, headers=headers).body == TEXT
    client.get("/other.txt")
    assert site.reads.count("other.txt") == 1
    if what != "spellings":
        assert site.reads.count("a.txt") == 1


def test_an_unusual_spelling_leaves_the_usual_one_alone(site: Site) -> None:
    client = site.client(immutable=r"a\.txt$")
    for path in ("/./a.txt", "//a.txt", "/a.txt"):
        client.get(path)
    assert "immutable" in str(client.get("/a.txt").header("cache-control"))


# -- A cache that is too small ------------------------------------------------


@pytest.fixture
def compressed(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """The size of each file compressed for the cache."""
    done: list[int] = []
    compress = _static_cache.StoredFile.compress

    def record(self: Any, coding: str, level: int, encode: Any) -> bytes:
        def counted(content: bytes) -> bytes:
            done.append(len(content))
            return encode(content)

        return compress(self, coding, level, counted)

    monkeypatch.setattr(_static_cache.StoredFile, "compress", record)
    return done


def _text(number: int) -> bytes:
    return b"".join(b"%d %d\n" % (number, i * i) for i in range(4000))


@pytest.mark.parametrize(
    "files, room", [(8, 3), (1, 1.2)], ids=["many files", "no room for the compressed form"]
)
def test_a_small_cache_does_not_compress_on_every_request(
    site: Site, compressed: list[int], files: int, room: float
) -> None:
    for number in range(files):
        (site.root / f"{number}.txt").write_bytes(_text(number))
    client = site.client(
        compression(algorithms="gzip"), cache=StaticFileCache(max_bytes=int(len(_text(0)) * room))
    )
    total = 160
    for number in range(total):
        response = client.get(f"/{number % files}.txt", headers=GZIP)
        body = gzip.decompress(response.body) if response.header("content-encoding") else response.body
        assert body == _text(number % files) and response.header("vary") == "Accept-Encoding"
    assert len(compressed) <= 2 * room + total / _static_cache._REQUESTS_PER_COMPRESSION + 1


def test_a_file_that_becomes_popular_is_compressed_again(site: Site, compressed: list[int]) -> None:
    for number in range(8):
        (site.root / f"{number}.txt").write_bytes(_text(number))
    client = site.client(
        compression(algorithms="gzip"), cache=StaticFileCache(max_bytes=int(len(_text(0)) * 3))
    )
    for number in range(40):
        client.get(f"/{number % 8}.txt", headers=GZIP)
    for _ in range(_static_cache._REQUESTS_PER_COMPRESSION + 1):
        client.get("/7.txt", headers=GZIP)
    before = len(compressed)
    for _ in range(5):
        assert client.get("/7.txt", headers=GZIP).header("content-encoding") == "gzip"
    assert len(compressed) == before


def test_a_changed_file_may_be_compressed_at_once() -> None:
    store = _static_cache.FileStore(StaticFileCache(max_bytes=20_000))
    for version in range(20):
        content = bytes([version]) * 5000
        response = _staticfiles.FileResponse(__file__, size=len(content))
        store.confirm("a", (version, 0), 0.0)
        store.put("a", response, content, (version, 0), 0.0, key_size=4)
        assert response._stored.compressed("gzip", 6) is None
        assert response._stored.compress("gzip", 6, gzip.compress)

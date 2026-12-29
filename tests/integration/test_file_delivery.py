"""``Response.file`` end to end: length, validators, ranges, dispositions, HEAD and ``pathsend``."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import pytest

from lauren import (
    FileResponse,
    LaurenFactory,
    Response,
    controller,
    exception_handler,
    get,
    middleware,
    module,
    use_middlewares,
)
from lauren.testing import TestClient
from lauren.types import Headers, Request
from tests.byteranges import parse_byteranges

CONTENT = bytes(range(256)) * 4  # 1024 bytes, every byte value


def _client(tmp_path: Path, **file_options: Any) -> TestClient:
    path = tmp_path / "data.bin"
    path.write_bytes(CONTENT)
    text = tmp_path / "notes.txt"
    text.write_bytes(b"0123456789")

    @middleware()
    class Swap:
        async def dispatch(self, request: Request, call_next: Any) -> Response:
            response = await call_next(request)
            return response.with_body(b"swapped")

    @controller("/f")
    class Files:
        @get("/data")
        async def data(self) -> Response:
            return await Response.file(path, **file_options)

        @get("/notes")
        async def notes(self) -> Response:
            return await Response.file(text)

        @get("/name")
        async def name(self, request: Request) -> Response:
            return await Response.file(
                text, filename=request.query_params["n"][0], inline="inline" in request.query_params
            )

        @get("/swapped")
        @use_middlewares(Swap)
        async def swapped(self) -> Response:
            return await Response.file(text)

        @get("/missing")
        async def missing(self) -> Response:
            return await Response.file(tmp_path / "absent.bin")

        @get("/dir")
        async def directory(self) -> Response:
            return await Response.file(tmp_path)

    @exception_handler(FileNotFoundError)
    async def not_found(exc: FileNotFoundError, request: Request) -> Response:
        return Response(b"file not found", status=404)

    @module(controllers=[Files])
    class App:
        pass

    return TestClient(LaurenFactory.create(App, global_exception_handlers=[not_found]))


# ---------------------------------------------------------------------------
# Headers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "media_type"),
    [
        ("app.js.gz", "application/gzip"),
        ("backup.tgz", "application/gzip"),
        ("notes.txt.br", "application/x-brotli"),
        ("backup.tar.xz", "application/x-xz"),
        ("ICON.SVGZ", "image/svg+xml"),
        ("app.css", "text/css"),
        ("data.unknown-type", "application/octet-stream"),
    ],
)
async def test_the_type_of_a_compressed_file_is_not_that_of_its_content(
    tmp_path: Path, name: str, media_type: str
) -> None:
    (tmp_path / name).write_bytes(b"x")
    response = await Response.file(tmp_path / name)
    assert response.headers.get("content-type") == media_type
    assert response.headers.get("content-encoding") is None
    assert (await Response.file(tmp_path / name, media_type="a/b")).headers.get("content-type") == "a/b"


def test_a_file_response_declares_its_length_validators_and_ranges(tmp_path: Path) -> None:
    response = _client(tmp_path).get("/f/data")

    assert response.status_code == 200
    assert response.body == CONTENT
    assert response.header("content-length") == str(len(CONTENT))
    assert response.header("accept-ranges") == "bytes"
    etag = response.header("etag") or ""
    assert etag.startswith('"') and etag.endswith('"')
    assert (response.header("last-modified") or "").endswith(" GMT")
    assert response.header("content-type") == "application/octet-stream"
    assert response.header("content-disposition") == 'attachment; filename="data.bin"'


def test_the_stat_etag_follows_the_file_not_the_request(tmp_path: Path) -> None:
    client = _client(tmp_path)
    first = client.get("/f/data").header("etag")
    assert client.get("/f/data").header("etag") == first
    path = tmp_path / "data.bin"
    path.write_bytes(CONTENT + b"!")
    os.utime(path, ns=(1_700_000_000_000_000_000, 1_700_000_000_000_000_000))
    assert client.get("/f/data").header("etag") != first


def test_the_response_is_a_file_response_that_exposes_path_and_size(tmp_path: Path) -> None:
    holder: dict[str, Any] = {}

    async def build() -> None:
        holder["response"] = await Response.file(tmp_path / "x.txt")

    (tmp_path / "x.txt").write_bytes(b"abc")
    asyncio.run(build())
    response = holder["response"]
    assert isinstance(response, FileResponse)
    assert response.size == 3 and response.path == str((tmp_path / "x.txt").absolute())


@pytest.mark.parametrize(
    "options,present,absent",
    [
        ({"etag": False}, [], ["etag"]),
        ({"etag": "weak"}, ["etag"], []),
        ({"last_modified": False}, ["etag"], ["last-modified"]),
        ({"accept_ranges": False}, [], ["accept-ranges"]),
        ({"max_age": 600}, ["cache-control"], []),
    ],
)
def test_file_options(tmp_path: Path, options: dict[str, Any], present: list[str], absent: list[str]) -> None:
    response = _client(tmp_path, **options).get("/f/data")
    assert all(response.header(name) for name in present)
    assert all(response.header(name) is None for name in absent)
    if options.get("etag") == "weak":
        assert (response.header("etag") or "").startswith('W/"')
    if "max_age" in options:
        assert response.header("cache-control") == "max-age=600"


def test_etag_may_be_a_content_hash_function(tmp_path: Path) -> None:
    seen: list[tuple[str, int]] = []

    def tag(path: str, stat: os.stat_result) -> str:
        seen.append((os.path.basename(path), stat.st_size))
        return "sha-1234"

    response = _client(tmp_path, etag=tag).get("/f/data")
    assert response.header("etag") == '"sha-1234"'
    assert seen == [("data.bin", len(CONTENT))]


def test_media_type_is_guessed_and_can_be_overridden(tmp_path: Path) -> None:
    client = _client(tmp_path, media_type="application/x-custom")
    assert client.get("/f/data").header("content-type") == "application/x-custom"
    assert client.get("/f/notes").header("content-type") == "text/plain"


def test_a_missing_file_still_raises_file_not_found(tmp_path: Path) -> None:
    client = _client(tmp_path)
    assert client.get("/f/missing").status_code == 404
    assert client.get("/f/dir").status_code == 404  # a directory is not a file


# ---------------------------------------------------------------------------
# Content-Disposition (the CJK 500 regression)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name",
    ["報告書.txt", 'résumé "x".txt', "🙂 smile.txt", "файл.txt", "100%.txt", "plain.txt", "back\\slash.txt"],
)
def test_any_unicode_filename_downloads_with_a_200(tmp_path: Path, name: str) -> None:
    response = _client(tmp_path).get("/f/name", params={"n": name})

    assert response.status_code == 200, response.body
    assert response.body == b"0123456789"
    disposition = response.header("content-disposition") or ""
    disposition.encode("latin-1")  # what the server will do with it
    if disposition.count("filename*="):
        assert unquote(disposition.split("filename*=UTF-8''", 1)[1]) == name
    else:
        assert f'filename="{name}"' in disposition


def test_the_cjk_filename_regression_in_detail(tmp_path: Path) -> None:
    response = _client(tmp_path).get("/f/name", params={"n": "報告書.txt"})

    assert response.status_code == 200
    assert response.header("connection") is None  # the old failure closed the connection
    assert response.header("content-disposition") == (
        "attachment; filename=\"___.txt\"; filename*=UTF-8''%E5%A0%B1%E5%91%8A%E6%9B%B8.txt"
    )


def test_inline_disposition_uses_the_same_serializer(tmp_path: Path) -> None:
    response = _client(tmp_path).get("/f/name", params={"n": "ü.txt", "inline": "1"})
    assert (response.header("content-disposition") or "").startswith('inline; filename="u.txt"; filename*=')


def test_a_line_break_in_the_filename_adds_no_header(tmp_path: Path) -> None:
    response = _client(tmp_path).get("/f/name", params={"n": "a\r\nSet-Cookie: x=1"})
    assert response.status_code == 200
    assert response.header("content-disposition") == 'attachment; filename="a__Set-Cookie: x=1"'
    assert response.header("set-cookie") is None


# ---------------------------------------------------------------------------
# Conditional GET
# ---------------------------------------------------------------------------


def test_a_matching_if_none_match_is_a_304_and_the_file_is_not_opened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client(tmp_path)
    first = client.get("/f/data")

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("the file must not be opened for a 304")

    monkeypatch.setattr("lauren._http._file_body.open", boom, raising=False)
    for header in (
        {"if-none-match": first.header("etag") or ""},
        {"if-modified-since": first.header("last-modified") or ""},
    ):
        response = client.get("/f/data", headers=header)
        assert response.status_code == 304
        assert response.body == b""
        assert response.header("etag") == first.header("etag")
        assert response.header("content-length") is None
        assert response.header("content-disposition") is None


def test_a_stale_validator_serves_the_file(tmp_path: Path) -> None:
    response = _client(tmp_path).get("/f/data", headers={"if-none-match": '"old"'})
    assert response.status_code == 200 and response.body == CONTENT


# ---------------------------------------------------------------------------
# Ranges
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "header,start,end",
    [
        ("bytes=0-4", 0, 4),
        ("bytes=100-199", 100, 199),
        ("bytes=-5", len(CONTENT) - 5, len(CONTENT) - 1),
        ("bytes=1000-", 1000, len(CONTENT) - 1),
        ("bytes=1000-9999", 1000, len(CONTENT) - 1),
        ("bytes=0-0", 0, 0),
        ("bytes=0-4,3-8", 0, 8),  # overlapping ranges coalesce to one
    ],
)
def test_a_single_range_is_a_206(tmp_path: Path, header: str, start: int, end: int) -> None:
    response = _client(tmp_path).get("/f/data", headers={"range": header})

    assert response.status_code == 206
    assert response.body == CONTENT[start : end + 1]
    assert response.header("content-range") == f"bytes {start}-{end}/{len(CONTENT)}"
    assert response.header("content-length") == str(end - start + 1)
    assert response.header("accept-ranges") == "bytes"
    assert response.header("etag")


@pytest.mark.parametrize("header", ["bytes=1024-", "bytes=5000-6000", "bytes=-0"])
def test_an_unsatisfiable_range_is_a_416(tmp_path: Path, header: str) -> None:
    response = _client(tmp_path).get("/f/data", headers={"range": header})

    assert response.status_code == 416
    assert response.header("content-range") == f"bytes */{len(CONTENT)}"
    assert response.body == b""


@pytest.mark.parametrize(
    "header",
    ["items=0-4", "items=0-4,10-14", "bytes=0-4,a-b", "bytes=a-b", "garbage", "bytes=9-3"],
)
def test_a_range_that_cannot_be_served_falls_back_to_the_full_file(tmp_path: Path, header: str) -> None:
    response = _client(tmp_path).get("/f/data", headers={"range": header})

    assert response.status_code == 200
    assert response.body == CONTENT


def test_several_ranges_are_a_multipart_206(tmp_path: Path) -> None:
    client = _client(tmp_path)
    whole = client.get("/f/data")
    response = client.get("/f/data", headers={"range": "bytes=-3, 0-4, 100-109, 5000-"})

    assert response.status_code == 206
    assert response.header("content-range") is None
    assert response.header("content-length") == str(len(response.body))
    for name in ("etag", "last-modified", "accept-ranges"):
        assert response.header(name) == whole.header(name)
    content_type = response.header("content-type") or ""
    boundary = content_type.rpartition("=")[2].encode()
    assert response.body == (
        b"--%b\r\nContent-Type: application/octet-stream\r\nContent-Range: bytes 1021-1023/1024\r\n\r\n%b\r\n"
        b"--%b\r\nContent-Type: application/octet-stream\r\nContent-Range: bytes 0-4/1024\r\n\r\n%b\r\n"
        b"--%b\r\nContent-Type: application/octet-stream\r\nContent-Range: bytes 100-109/1024\r\n\r\n%b\r\n"
        b"--%b--\r\n" % (boundary, CONTENT[-3:], boundary, CONTENT[:5], boundary, CONTENT[100:110], boundary)
    )
    assert len(parse_byteranges(content_type, response.body)) == 3


def test_the_boundary_is_new_for_every_response(tmp_path: Path) -> None:
    client = _client(tmp_path)
    types = {
        client.get("/f/data", headers={"range": "bytes=0-4,10-14"}).header("content-type") for _ in "123"
    }
    assert len(types) == 3


@pytest.mark.parametrize(
    "header,status,content_range",
    [
        ("bytes=0-4,5-8", 206, "bytes 0-8/1024"),
        ("bytes=0-4,5000-6000", 206, "bytes 0-4/1024"),
        ("bytes=0-,0-,0-", 206, "bytes 0-1023/1024"),
        ("bytes=2000-,5000-6000", 416, "bytes */1024"),
        ("bytes=0-499,501-1023", 200, None),  # with the part headers this is more than the file
        ("bytes=" + ",".join(f"{n * 2}-{n * 2}" for n in range(12)), 200, None),
        ("bytes=" + "0-0," * 5000, 200, None),
    ],
)
def test_several_ranges_that_need_no_multipart(
    tmp_path: Path, header: str, status: int, content_range: str | None
) -> None:
    response = _client(tmp_path).get("/f/data", headers={"range": header})
    assert (response.status_code, response.header("content-range")) == (status, content_range)
    assert len(response.body) <= len(CONTENT)


def test_conditions_and_head_come_before_several_ranges(tmp_path: Path) -> None:
    client = _client(tmp_path)
    etag = client.get("/f/data").header("etag") or ""
    several = {"range": "bytes=0-4,10-14"}
    assert client.get("/f/data", headers={**several, "if-none-match": etag}).status_code == 304
    assert client.get("/f/data", headers={**several, "if-range": '"old"'}).body == CONTENT
    assert client.get("/f/data", headers={**several, "if-range": etag}).status_code == 206
    head = client.head("/f/data", headers=several)
    assert head.status_code == 200 and head.header("content-length") == str(len(CONTENT))


def test_ranges_can_be_switched_off(tmp_path: Path) -> None:
    response = _client(tmp_path, accept_ranges=False).get("/f/data", headers={"range": "bytes=0-4"})
    assert response.status_code == 200 and response.body == CONTENT


def test_if_range_with_the_current_etag_honours_the_range(tmp_path: Path) -> None:
    client = _client(tmp_path)
    first = client.get("/f/data")
    ranged = client.get("/f/data", headers={"range": "bytes=0-4", "if-range": first.header("etag") or ""})
    assert ranged.status_code == 206 and ranged.body == CONTENT[:5]


def test_if_range_with_the_current_date_honours_the_range(tmp_path: Path) -> None:
    client = _client(tmp_path)
    stamp = client.get("/f/data").header("last-modified") or ""
    assert client.get("/f/data", headers={"range": "bytes=0-4", "if-range": stamp}).status_code == 206


@pytest.mark.parametrize("condition", ['"stale"', 'W/"stale"', "Sat, 01 Jan 2000 00:00:00 GMT", "garbage"])
def test_if_range_that_no_longer_matches_sends_the_whole_file(tmp_path: Path, condition: str) -> None:
    response = _client(tmp_path).get("/f/data", headers={"range": "bytes=0-4", "if-range": condition})
    assert response.status_code == 200 and response.body == CONTENT


def test_a_weak_if_range_etag_never_matches(tmp_path: Path) -> None:
    client = _client(tmp_path, etag="weak")
    weak = client.get("/f/data").header("etag") or ""
    assert weak.startswith("W/")
    response = client.get("/f/data", headers={"range": "bytes=0-4", "if-range": weak})
    assert response.status_code == 200


def test_preconditions_are_evaluated_before_the_range(tmp_path: Path) -> None:
    client = _client(tmp_path)
    etag = client.get("/f/data").header("etag") or ""
    assert client.get("/f/data", headers={"range": "bytes=0-4", "if-none-match": etag}).status_code == 304
    assert client.get("/f/data", headers={"range": "bytes=0-4", "if-match": '"other"'}).status_code == 412


def test_an_empty_file_serves_200_and_refuses_every_range(tmp_path: Path) -> None:
    empty = tmp_path / "empty.txt"
    empty.write_bytes(b"")

    @controller("/e")
    class E:
        @get("/")
        async def read(self) -> Response:
            return await Response.file(empty)

    @module(controllers=[E])
    class App:
        pass

    client = TestClient(LaurenFactory.create(App))
    whole = client.get("/e")
    assert whole.status_code == 200 and whole.body == b"" and whole.header("content-length") == "0"
    ranged = client.get("/e", headers={"range": "bytes=0-"})
    assert ranged.status_code == 416 and ranged.header("content-range") == "bytes */0"


def test_a_big_file_streams_in_chunks_and_a_range_reads_only_its_slice(tmp_path: Path) -> None:
    big = tmp_path / "big.bin"
    payload = os.urandom(300_000)
    big.write_bytes(payload)

    @controller("/b")
    class B:
        @get("/")
        async def read(self) -> Response:
            return await Response.file(big, chunk_size=4096)

    @module(controllers=[B])
    class App:
        pass

    client = TestClient(LaurenFactory.create(App))
    assert client.get("/b").body == payload
    sliced = client.get("/b", headers={"range": "bytes=150000-150999"})
    assert sliced.status_code == 206 and sliced.body == payload[150000:151000]


# ---------------------------------------------------------------------------
# HEAD
# ---------------------------------------------------------------------------


def test_head_sends_the_headers_and_never_opens_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client(tmp_path)

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("HEAD must not open the file")

    monkeypatch.setattr("lauren._http._file_body.open", boom, raising=False)
    response = client.head("/f/data")

    assert response.status_code == 200
    assert response.body == b""
    assert response.header("content-length") == str(len(CONTENT))
    assert response.header("etag") and response.header("accept-ranges") == "bytes"


def test_head_ignores_range(tmp_path: Path) -> None:
    response = _client(tmp_path).head("/f/data", headers={"range": "bytes=0-4"})
    assert response.status_code == 200 and response.header("content-length") == str(len(CONTENT))


# ---------------------------------------------------------------------------
# ASGI http.response.pathsend
# ---------------------------------------------------------------------------


def _asgi(tmp_path: Path) -> Any:
    _client(tmp_path)  # writes the fixtures
    path = tmp_path / "data.bin"

    @controller("/z")
    class Z:
        @get("/")
        async def read(self) -> Response:
            return await Response.file(path)

        @get("/swapped")
        async def swapped(self) -> Response:
            return (await Response.file(path)).with_body(b"swapped")

    @module(controllers=[Z])
    class App:
        pass

    return LaurenFactory.create(App)


def _call(
    app: Any, method: str, path: str, *, headers: dict[str, str] | None = None, pathsend: bool = True
) -> list[dict[str, Any]]:
    sent: list[dict[str, Any]] = []
    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [(k.encode(), v.encode()) for k, v in (headers or {}).items()],
        "server": ("test", 80),
        "client": ("127.0.0.1", 5000),
        "scheme": "http",
        "root_path": "",
        "extensions": {"http.response.pathsend": {}} if pathsend else {},
    }

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    asyncio.run(app(scope, receive, send))
    return sent


def test_a_full_file_is_handed_to_the_server_by_path(tmp_path: Path) -> None:
    sent = _call(_asgi(tmp_path), "GET", "/z")

    assert [m["type"] for m in sent] == ["http.response.start", "http.response.pathsend"]
    assert sent[0]["status"] == 200
    assert (b"content-length", str(len(CONTENT)).encode()) in sent[0]["headers"]
    assert sent[1]["path"] == str((tmp_path / "data.bin").absolute())


def test_without_the_extension_the_file_is_streamed(tmp_path: Path) -> None:
    sent = _call(_asgi(tmp_path), "GET", "/z", pathsend=False)
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    assert body == CONTENT


@pytest.mark.parametrize(
    "method,headers,status",
    [
        ("GET", {"range": "bytes=0-9"}, 206),  # a slice is streamed through Python
        ("GET", {"range": "bytes=0-9,20-29"}, 206),
        ("HEAD", {}, 200),
        ("GET", {"if-none-match": "*"}, 304),
    ],
)
def test_only_an_unranged_get_uses_pathsend(
    tmp_path: Path, method: str, headers: dict[str, str], status: int
) -> None:
    sent = _call(_asgi(tmp_path), method, "/z", headers=headers)
    assert sent[0]["status"] == status
    assert "http.response.pathsend" not in [m["type"] for m in sent]


def test_a_replaced_body_is_not_sent_by_path(tmp_path: Path) -> None:
    sent = _call(_asgi(tmp_path), "GET", "/z/swapped")
    assert "http.response.pathsend" not in [m["type"] for m in sent]
    assert b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body") == b"swapped"


# ---------------------------------------------------------------------------
# The FileResponse value object
# ---------------------------------------------------------------------------


def _build_response(path: Path, **options: Any) -> FileResponse:
    holder: list[FileResponse] = []

    async def build() -> None:
        holder.append(await Response.file(path, **options))

    asyncio.run(build())
    return holder[0]


def _read(response: Response) -> bytes:
    async def read() -> bytes:
        assert response.stream_body is not None
        return b"".join([chunk async for chunk in response.stream_body])

    return asyncio.run(read())


def test_builders_keep_a_file_response_streaming_from_disk(tmp_path: Path) -> None:
    (tmp_path / "x.txt").write_bytes(b"abcdef")
    response = _build_response(tmp_path / "x.txt")

    tagged = response.with_header("x-extra", "1").with_etag("custom").with_cache_control(max_age=5)

    assert isinstance(tagged, FileResponse)
    assert tagged.headers.get("x-extra") == "1" and tagged.headers.get("etag") == '"custom"'
    assert tagged.size == 6 and tagged.path == response.path
    assert _read(tagged) == b"abcdef"
    assert _read(tagged) == b"abcdef"  # the body is re-iterable, each read opens the file again


def test_a_narrowed_response_keeps_its_slice_through_further_builders(tmp_path: Path) -> None:
    (tmp_path / "x.txt").write_bytes(b"0123456789")
    narrowed = _build_response(tmp_path / "x.txt", chunk_size=3).negotiate_range(
        Headers([("range", "bytes=2-7")])
    )

    assert narrowed.status == 206 and isinstance(narrowed, FileResponse)
    assert _read(narrowed.with_header("x-a", "1")) == b"234567"
    assert narrowed.headers.get("content-length") == "6"
    assert narrowed.pathsend_path() is None


def test_several_ranges_open_the_file_once_and_read_only_their_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    content = os.urandom(100_000)
    (tmp_path / "x.bin").write_bytes(content)
    opened: list[Any] = []

    def spy(*args: Any, **kwargs: Any) -> Any:
        opened.append(args)
        return open(*args, **kwargs)

    monkeypatch.setattr("lauren._http._file_body.open", spy, raising=False)
    response = _build_response(tmp_path / "x.bin", chunk_size=1000).negotiate_range(
        Headers([("range", "bytes=50000-59999,0-2499")])
    )
    response = response.with_header("x-a", "1")
    assert response.pathsend_path() is None and response.with_status(200).pathsend_path() is None  # type: ignore[attr-defined]
    assert opened == []

    chunks: list[bytes] = []

    async def read() -> None:
        async for chunk in response.stream_body or ():  # type: ignore[union-attr]
            chunks.append(chunk)

    asyncio.run(read())
    assert len(opened) == 1
    assert max(map(len, chunks)) == 1000
    parts = parse_byteranges(response.headers["content-type"], b"".join(chunks))
    assert [data for _, data in parts] == [content[50000:60000], content[:2500]]


def test_a_media_type_with_a_line_break_is_refused(tmp_path: Path) -> None:
    (tmp_path / "x.bin").write_bytes(bytes(5000))
    with pytest.raises(ValueError, match="content-type"):
        _build_response(tmp_path / "x.bin", media_type="text/plain\r\nx-evil: 1")


def test_an_untouched_response_exposes_its_path_for_pathsend(tmp_path: Path) -> None:
    (tmp_path / "x.txt").write_bytes(b"abc")
    response = _build_response(tmp_path / "x.txt")
    assert response.pathsend_path() == response.path
    assert response.with_status(404).pathsend_path() is None
    assert response.with_body(b"zzz").body == b"zzz"


@pytest.mark.parametrize("name", ["a\x00b.txt", "no/such/dir/x.txt"])
def test_an_unusable_path_is_a_file_not_found(tmp_path: Path, name: str) -> None:
    with pytest.raises(FileNotFoundError):
        _build_response(tmp_path / name)


def test_the_media_type_and_extra_headers_survive(tmp_path: Path) -> None:
    (tmp_path / "x.txt").write_bytes(b"abc")
    response = _build_response(
        tmp_path / "x.txt", media_type="text/x-custom", headers=Headers([("x-keep", "yes")]), etag="weak"
    )
    assert response.headers.get("content-type") == "text/x-custom"
    assert response.headers.get("x-keep") == "yes"
    assert response.headers.get("etag", "").startswith('W/"')


def test_a_non_get_request_is_never_narrowed() -> None:
    # Range is only defined for GET: a POST handler returning a file sends all of it.
    from lauren._http._policy import finalize_response

    request = Request(method="POST", path="/x", headers=Headers([("range", "bytes=0-1")]))
    sentinel = Response(b"whole")
    assert finalize_response(request, sentinel, None) is sentinel

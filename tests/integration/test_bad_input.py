"""Broken input answers 4xx, not 500, and code that catches the errors of 1.16 still does."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from lauren import (
    ContentConfig,
    Headers,
    LaurenFactory,
    Request,
    Response,
    Stream,
    controller,
    exception_handler,
    get,
    module,
    post,
    use_exception_handlers,
)
from lauren.exceptions import BadRequestError, ExtractorError
from lauren.middlewares import https_redirect, trusted_hosts
from lauren.reflect import error_catalog
from lauren.testing import TestClient


@controller("/")
class Bodies:
    @post("/json")
    async def json(self, request: Request) -> Any:
        return {"got": await request.json()}

    @post("/text")
    async def text(self, request: Request) -> Any:
        return {"got": await request.text(request.headers.get("x-charset", "utf-8"))}

    @post("/form")
    async def form(self, request: Request) -> Any:
        return {"got": await request.form()}

    @post("/caught/{how}")
    async def caught(self, how: str, request: Request) -> Any:
        try:
            await getattr(request, how)()
        except json.JSONDecodeError as exc:
            return {"text": str(exc), "at": [exc.msg, exc.doc, exc.pos, exc.lineno, exc.colno]}
        except UnicodeDecodeError as exc:
            return {"text": str(exc), "at": [exc.encoding, exc.object.hex(), exc.start, exc.end, exc.reason]}
        except RecursionError:
            return {"text": "too deep"}
        except ValueError as exc:
            return {"text": str(exc)}


def _client(*controllers: type, **options: Any) -> TestClient:
    @module(controllers=list(controllers))
    class App: ...

    return TestClient(LaurenFactory.create(App, **options))


@controller("/")
class Records:
    @post("/")
    async def read(self, records: Stream[dict[str, Any]]) -> Any:
        return [record async for record in records]

    @post("/caught")
    async def caught(self, records: Stream[dict[str, Any]]) -> Any:
        try:
            return [record async for record in records]
        except (UnicodeDecodeError, RecursionError, ValueError) as exc:
            return type(exc.__cause__).__name__


DEEP = b"[" * 200_000
BROKEN = [
    ("/json", b'{"a": '),
    ("/json", b"nope"),
    ("/json", b'"\xff"'),
    ("/json", b"1" * 5000),
    ("/json", DEEP),
    ("/text", b"\xff"),
    ("/form", b"a=\xff"),
]


@pytest.mark.parametrize(("path", "body"), BROKEN)
@pytest.mark.parametrize("status", [422, 400])
def test_a_broken_body_is_the_fault_of_the_client(path: str, body: bytes, status: int) -> None:
    client = _client(Bodies, content=ContentConfig(malformed_body_status=status))
    response = client.post(path, content=body)
    assert response.status_code == status
    error = response.json()["error"]
    assert error["code"] == ("extractor_error" if status == 422 else "bad_request")
    assert error["detail"]["reason"] == "malformed_body"
    (issue,) = error["detail"]["issues"]
    assert issue["loc"] == ["body"]
    assert issue["type"] == ("json_invalid" if path == "/json" else "body_invalid")


BROKEN_RECORDS = [
    (b"nope", "JSONDecodeError"),
    (b'{"a": "\xff"}', "UnicodeDecodeError"),
    (b'{"a": ' + b"1" * 5000 + b"}", "ValueError"),
    (DEEP, "RecursionError"),
]


@pytest.mark.parametrize(("record", "cause"), BROKEN_RECORDS)
@pytest.mark.parametrize("status", [422, 400])
def test_a_broken_record_of_a_stream_is_the_fault_of_the_client(
    record: bytes, cause: str, status: int
) -> None:
    client = _client(Records, content=ContentConfig(malformed_body_status=status))
    body = b'{"a": 1}\n' + record + b"\n"
    response = client.post("/", content=body)
    assert response.status_code == status
    error = response.json()["error"]
    assert error["code"] == ("extractor_error" if status == 422 else "bad_request")
    detail = error["detail"]
    assert (detail["reason"], detail["field"]) == ("malformed_body", "records")
    assert detail["fragment"] == record[:120].decode(errors="replace")
    (issue,) = detail["issues"]
    assert (issue["type"], issue["loc"]) == ("json_invalid", ["item", 1])
    assert client.post("/caught", content=body).text == cause


def test_the_position_is_reported_with_400_as_the_extractor_does() -> None:
    client = _client(Bodies, content=ContentConfig(malformed_body_status=400))
    detail = client.post("/json", content=b'{\n"a" 1}').json()["error"]["detail"]
    assert (detail["line"], detail["col"]) == (2, 5)


def test_good_bodies_are_read_as_before() -> None:
    client = _client(Bodies)
    assert client.post("/json", content=b'{"a": 1}').json() == {"got": {"a": 1}}
    assert client.post("/json", content=b"").json() == {"got": None}
    assert client.post("/text", content=b"\xe9", headers={"x-charset": "latin-1"}).json() == {"got": "é"}
    assert client.post("/form", content=b"a=1&a=%FF").json() == {"got": {"a": ["1", "\ufffd"]}}


def _original(read: Any) -> Exception:
    try:
        read()
    except Exception as exc:
        return exc
    raise AssertionError("no error")


def test_handlers_can_still_catch_what_was_raised_before() -> None:
    client = _client(Bodies)
    syntax = _original(lambda: json.loads(b'{"a": '))
    assert isinstance(syntax, json.JSONDecodeError)
    assert client.post("/caught/json", content=b'{"a": ').json() == {
        "text": str(syntax),
        "at": [syntax.msg, syntax.doc, syntax.pos, syntax.lineno, syntax.colno],
    }
    for how in ("json", "text", "form"):
        got = client.post(f"/caught/{how}", content=b'"\xff"').json()
        assert got["at"] == ["utf-8", b'"\xff"'.hex(), 1, 2, "invalid start byte"]
        assert got["text"] == str(_original(lambda: b'"\xff"'.decode()))
    digits = str(_original(lambda: json.loads("1" * 5000)))
    assert client.post("/caught/json", content=b"1" * 5000).json() == {"text": digits}
    assert client.post("/caught/json", content=DEEP).json() == {"text": "too deep"}


@pytest.mark.parametrize("caught", [json.JSONDecodeError, ValueError, ExtractorError])
def test_exception_handlers_for_either_type_get_it(caught: type[Exception]) -> None:
    @exception_handler(caught)
    class Handler:
        async def catch(self, exc: Exception, request: Request) -> Response:
            return Response.json({"mine": True}, status=418)

    @use_exception_handlers(Handler)
    @controller("/")
    class Page:
        @post("/")
        async def index(self, request: Request) -> Any:
            return await request.json()

    assert _client(Page).post("/", content=b"nope").status_code == 418


async def test_outside_an_app_the_error_is_an_extractor_error() -> None:
    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"nope", "more_body": False}

    request = Request(method="POST", path="/", raw_query_string=b"", receive=receive)
    with pytest.raises(ExtractorError, match="Expecting value") as info:
        await request.json()
    assert not isinstance(info.value, BadRequestError)
    assert isinstance(info.value.__cause__, json.JSONDecodeError)
    catalog = [entry.cls for entry in error_catalog()]
    assert type(info.value) not in catalog and ExtractorError in catalog


@pytest.mark.parametrize(
    ("target", "location"),
    [
        ("/über?q=中#é", "/%C3%BCber?q=%E4%B8%AD#%C3%A9"),
        ("/a%20b?x=[1]&y='&next=https://e.org/#top", "/a%20b?x=[1]&y='&next=https://e.org/#top"),
        ("https://münchen.example/ß", "https://m%C3%BCnchen.example/%C3%9F"),
        ("/\ud800", "/%3F"),
    ],
)
def test_a_redirect_encodes_what_is_not_ascii(target: str, location: str) -> None:
    assert Response.redirect(target).headers["location"] == location


def test_a_redirect_still_refuses_a_line_break() -> None:
    with pytest.raises(ValueError, match="control character"):
        Response.redirect("/é\r\nset-cookie: a=1")


async def test_redirecting_middlewares_keep_the_bytes_of_the_query() -> None:
    async def passthrough(request: Request) -> Response:
        return Response.text("ok")

    def request(host: str) -> Request:
        headers = Headers([("host", host)])
        return Request(method="GET", path="/x", raw_query_string="q=é".encode(), headers=headers)

    secure = await https_redirect()().dispatch(request("a.example"), passthrough)
    assert secure.headers["location"] == "https://a.example/x?q=%C3%A9"
    www = trusted_hosts(allowed_hosts=["a.example"], www_redirect=True)()
    bare = await www.dispatch(request("www.a.example"), passthrough)
    assert bare.headers["location"] == "//a.example/x?q=%C3%A9"


@pytest.mark.parametrize(
    ("name", "header"),
    [
        ("a\r\nSet-Cookie: x=1", 'attachment; filename="a__Set-Cookie: x=1"'),
        ("a\x00\x7f.txt", 'attachment; filename="a__.txt"'),
        ("é\n.txt", "attachment; filename=\"e_.txt\"; filename*=UTF-8''%C3%A9_.txt"),
        ("a\udcff.txt", 'attachment; filename="a_.txt"'),
    ],
)
def test_the_name_of_a_file_is_cleaned(tmp_path: Path, name: str, header: str) -> None:
    (tmp_path / "x.txt").write_bytes(b"abc")

    @controller("/")
    class Files:
        @get("/")
        async def download(self) -> Response:
            return await Response.file(str(tmp_path / "x.txt"), filename=name)

    response = _client(Files).get("/")
    assert response.status_code == 200
    assert response.header("content-disposition") == header
    assert response.header("set-cookie") is None

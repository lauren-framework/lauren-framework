"""Broken input answers 4xx, not 500, and code that catches the errors of 1.16 still does."""

from __future__ import annotations

import copy
import json
import pickle
from pathlib import Path as FilePath
from types import SimpleNamespace
from typing import Any
from urllib.parse import quote_from_bytes

import pytest

from lauren import (
    ContentConfig,
    Headers,
    LaurenFactory,
    MultipartConfig,
    Path,
    Request,
    Response,
    RoutingConfig,
    Stream,
    controller,
    exception_handler,
    get,
    module,
    post,
    use_exception_handlers,
    use_guards,
)
from lauren.exceptions import BadRequestError, ExtractorError, HTTPError
from lauren.middlewares import https_redirect, trusted_hosts
from lauren.reflect import error_catalog
from lauren.streaming import StreamReader
from lauren.testing import TestClient
from lauren.urls import UrlSigningConfig, ValidSignature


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


@pytest.mark.parametrize(
    ("media_type", "body"),
    [
        ("application/x-ndjson", b'\n\r\n{"a": 1}\n\n \n{"a": 2}\n\n'),
        ("text/event-stream", b'\n\n: hello\n\ndata: {"a": 1}\n\n\n\n: ping\n\ndata: {"a": 2}\n\n'),
    ],
)
def test_blank_lines_between_records_are_skipped(media_type: str, body: bytes) -> None:
    response = _client(Records).post("/", content=body, headers={"content-type": media_type})
    assert (response.status_code, response.json()) == (200, [{"a": 1}, {"a": 2}])


async def test_many_blank_lines_take_no_time_each() -> None:
    class Upload:
        async def _receive(self) -> Any:
            return {"type": "http.request", "body": b"\n" * 300_000 + b"{}\n", "more_body": False}

    reader: Any = StreamReader(request=Upload(), inner_type=Any, format="ndjson", field_name="records")
    assert [record async for record in reader] == [{}]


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


@pytest.mark.parametrize("copied", [copy.copy, copy.deepcopy, lambda exc: pickle.loads(pickle.dumps(exc))])
@pytest.mark.parametrize(
    "body", [b"{", b'"\xff"', b"1" * 5000, DEEP], ids=["syntax", "utf-8", "digits", "deep"]
)
@pytest.mark.parametrize("status", [422, 400])
async def test_the_error_can_be_copied_and_pickled(copied: Any, body: bytes, status: int) -> None:
    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": body, "more_body": False}

    request = Request(method="POST", path="/", raw_query_string=b"", receive=receive)
    request.__dict__["__lauren_content__"] = SimpleNamespace(malformed_status=status)
    with pytest.raises(HTTPError) as info:
        await request.json()
    error = info.value
    other = copied(error)
    assert type(other) is type(error) and other is not error
    assert (str(other), other.args, other.__dict__) == (str(error), error.args, error.__dict__)
    assert other.__dict__ is not error.__dict__
    if isinstance(error, UnicodeDecodeError):
        assert (other.encoding, other.object, other.start, other.end, other.reason) == error.args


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


async def _location(app: Any, path: str, query: bytes) -> str:
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": query,
        "root_path": "",
        "headers": [(b"host", b"a.example")],
        "client": ("127.0.0.1", 1),
        "server": ("127.0.0.1", 80),
        "state": {},
    }
    await app(scope, receive, send)
    return str(dict(sent[0]["headers"]).get(b"location", b"none"), "latin-1")


@pytest.mark.parametrize("name", ["url", "path_with_query", "full_url", "header", "slash/"])
@pytest.mark.parametrize("query", ["q=é&r=%C3%A9".encode(), b"q=\xe9&r=%C3%A9"])
async def test_a_redirect_to_the_url_of_the_request_keeps_the_bytes_of_its_query(
    name: str, query: bytes
) -> None:
    @controller("/")
    class Page:
        @get("/{name}")
        async def read(self, name: Path[str], request: Request) -> Response:
            if name == "header":
                return Response(b"", status=307, headers=Headers([("location", request.url)]))
            return Response.redirect(getattr(request, name))

    @module(controllers=[Page])
    class App: ...

    app = LaurenFactory.create(App, routing=RoutingConfig(trailing_slash="redirect"))
    location = await _location(app, f"/{name}", query)
    assert location.partition("?")[2] == quote_from_bytes(query, safe="=&%")


async def test_a_signed_url_is_refused_with_other_bytes_in_the_query() -> None:
    @controller("/")
    class Page:
        @use_guards(ValidSignature)
        @get("/", name="page")
        async def read(self, request: Request) -> Response:
            return Response(b"", headers=Headers([("location", "served")]))

    @module(controllers=[Page])
    class App: ...

    app = LaurenFactory.create(App, url_signing=UrlSigningConfig(secret="test-secret"))
    query = app.urls.signed_url_for("page", query={"q": "é"}).partition("?")[2].encode()
    assert await _location(app, "/", query) == "served"
    # The handler would read "Ã©" from these bytes, which nobody signed.
    assert await _location(app, "/", query.replace(b"%C3%A9", "é".encode())) == "none"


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
def test_the_name_of_a_file_is_cleaned(tmp_path: FilePath, name: str, header: str) -> None:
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


@pytest.mark.parametrize("config", [None, MultipartConfig(max_fields=3)], ids=["default", "own"])
def test_request_form_has_the_field_limit_of_form_parameters(config: MultipartConfig | None) -> None:
    limit = 1000 if config is None else 3
    client = _client(Bodies, content=None if config is None else ContentConfig(multipart=config))
    headers = {"content-type": "application/x-www-form-urlencoded"}

    within = client.post("/form", content=b"&".join([b"a=1"] * limit), headers=headers)
    above = client.post("/form", content=b"&".join([b"a=1"] * (limit + 1)), headers=headers)

    assert within.json() == {"got": {"a": ["1"] * limit}}
    assert above.status_code == 413
    assert above.json()["error"]["detail"] == {"reason": "too_many_fields", "max_fields": limit}

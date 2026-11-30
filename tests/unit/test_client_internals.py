"""Client internals: wire encoding, raw values, contracts and plans on hand-built inputs."""

from __future__ import annotations

import dataclasses
import datetime
import decimal
import enum
import json
import uuid
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from typing import Any

import pytest

from lauren import (
    Form,
    Json,
    LaurenFactory,
    Query,
    controller,
    get,
    module,
    post,
)
from lauren._client._decode import FrameReader, ResponseDecoder, build_error, error_registry
from lauren._client._encode import (
    Wire,
    _expect_model,
    _file_spec,
    accept_for,
    build_request,
    to_json,
    wire_text,
)
from lauren.client import (
    ApiClient,
    ApiError,
    ClientContract,
    HttpxTransport,
    InProcessTransport,
    RawRequest,
    RawResponse,
    SyncApiClient,
    SyncInProcessTransport,
    build_contract,
)
from lauren.exceptions import LaurenError, NotFoundError
from lauren.pagination import (
    CursorPage,
    CursorPagination,
    OffsetPagination,
    Page,
    PageNumberPagination,
    PaginationConfig,
)
from lauren.reflect import BodyPlan, ParamPlan, ResultPlan, RoutePlan, WireField, get_route_plan
from lauren.responses import Created
from lauren.types import Response
from lauren.validation import TypeCompiler, ValidationFailed
from tests.integration.client_app import Recorder, UserController, UserOut, build_app, reply


def _plan(**overrides: Any) -> RoutePlan:
    base: dict[str, Any] = {
        "method": "POST",
        "path_template": "/x/{id}",
        "name": None,
        "handler": None,
        "params": (ParamPlan("id", "path", "id", int, True),),
        "body": None,
        "results": (ResultPlan(200, Any),),
        "responses": (),
        "raises": (),
        "status_code": 200,
    }
    base.update(overrides)
    return RoutePlan(**base)


def _build(plan: RoutePlan, params: dict[str, Any], *, wire: Wire | None = None, **kwargs: Any) -> RawRequest:
    return build_request(
        plan,
        params,
        expand=lambda values: "/x/" + str(values.get("id", "")),
        wire=wire or Wire(),
        headers=kwargs.pop("headers", None),
        timeout=None,
        validate=kwargs.pop("validate", False),
    )


# -- to_json / wire_text --------------------------------------------------------------------


class Flavour(str, enum.Enum):
    SWEET = "sweet"


@dataclass
class Inner:
    when: datetime.date
    flavour: Flavour


def test_to_json_converts_every_common_type() -> None:
    value = {
        "enum": Flavour.SWEET,
        "dt": datetime.datetime(2020, 1, 2, 3, 4, 5),
        "d": datetime.date(2020, 1, 2),
        "t": datetime.time(1, 2, 3),
        "id": uuid.UUID(int=3),
        "dec": decimal.Decimal("1.5"),
        "set": {1},
        "tuple": (1, 2),
        "bytes": b"hi",
        "dc": Inner(datetime.date(2021, 2, 3), Flavour.SWEET),
        "none": None,
        "odd": object,
    }
    out = to_json(value)
    assert out["enum"] == "sweet" and out["dt"] == "2020-01-02T03:04:05" and out["t"] == "01:02:03"
    assert out["id"] == str(uuid.UUID(int=3)) and out["dec"] == "1.5" and out["set"] == [1]
    assert out["tuple"] == [1, 2] and out["bytes"] == "hi" and out["none"] is None
    assert out["dc"] == {"when": "2021-02-03", "flavour": "sweet"} and out["odd"].startswith("<class")


def test_to_json_reads_model_dump_and_refuses_runaway_nesting() -> None:
    class Dumpable:
        def model_dump(self, **kwargs: Any) -> dict[str, Any]:
            assert kwargs == {"mode": "json", "by_alias": True}
            return {"a": 1}

    assert to_json(Dumpable()) == {"a": 1}
    deep: Any = []
    for _ in range(40):
        deep = [deep]
    with pytest.raises(ValueError, match="nested too deeply"):
        to_json(deep)
    assert wire_text(True) == "true" and wire_text(False) == "false" and wire_text(3) == "3"


# -- Wire -------------------------------------------------------------------------------------


def test_a_wire_without_a_compiler_encodes_as_plain_json() -> None:
    wire = Wire()
    assert wire.compiled(int) is None and wire.compiled(None) is None and wire.compiled("Item") is None
    assert wire.jsonable(int, datetime.date(2020, 1, 2)) == "2020-01-02"
    assert wire.dump_json({"a": [1]}) == b'{"a":[1]}'
    wire.validate(int, "not checked")  # nothing to check against


def test_a_wire_with_a_compiler_caches_projects_and_skips_what_it_cannot_compile() -> None:
    wire = Wire(TypeCompiler())
    assert wire.compiled(int) is wire.compiled(int)
    assert wire.compiled(list[int]) is not None
    assert wire.compiled({"unhashable": 1}) is None
    assert wire.compiled(object()) is None  # unsupported type: remembered as None
    assert wire.jsonable(list[int], (1, 2)) == [1, 2]
    assert wire.jsonable(Inner, {"when": 5}) == {"when": 5}  # not projectable: sent as given
    with pytest.raises(ValidationFailed):
        wire.validate(int, "abc")
    seen: list[Any] = []
    wire.validate(int, "ignored", check=seen.append)
    assert seen == ["ignored"]


def test_expect_model_only_polices_model_classes() -> None:
    _expect_model(int, "anything", "n")
    _expect_model(Inner | None, {"when": 1}, "m")
    _expect_model(Inner | UserOut, 5, "m")  # ambiguous union: left to the server
    with pytest.raises(TypeError, match="takes Inner or a mapping"):
        _expect_model(Inner | None, 5, "m")


# -- build_request on hand-built plans ----------------------------------------------------------


def test_header_cookie_and_host_parameters() -> None:
    plan = _plan(
        method="GET",
        params=(
            ParamPlan("id", "path", "id", int, True),
            ParamPlan("tags", "header", "x-tags", list[str], False, True),
            ParamPlan("sid", "cookie", "sid", str, False),
            ParamPlan("tenant", "host", "tenant", str, True),
            ParamPlan("missing", "header", "x-none", str, False),
        ),
        host="{tenant}.example.com",
    )
    request = _build(plan, {"id": 4, "tags": ["a", "b"], "sid": "s", "tenant": "acme", "missing": None})
    assert request.path == "/x/4"
    assert request.header("x-tags") == "a,b" and request.header("cookie") == "sid=s"
    assert request.header("host") == "acme.example.com" and request.header("x-none") is None
    with pytest.raises(TypeError, match="needs the parameter 'tenant'"):
        build_request(
            _plan(params=(), host="{tenant}.example.com"),
            {},
            expand=lambda values: "/x",
            wire=Wire(),
            headers=None,
            timeout=None,
            validate=False,
        )


def test_json_bodies_use_a_registered_codec_for_non_json_media() -> None:
    class Marker:
        media_types = ("application/x-test",)

        def encode(self, value: Any) -> bytes:
            return b"T:" + json.dumps(value).encode()

        def decode(self, data: bytes) -> Any:
            return json.loads(data[2:])

    class Codecs:
        def lookup(self, media: str) -> Any:
            return Marker() if media == "application/x-test" else None

    body = BodyPlan("json", ("application/x-test",), dict, True, name="body")
    request = _build(_plan(body=body, params=()), {"body": {"a": 1}}, wire=Wire(codecs=Codecs()))
    assert request.body == b'T:{"a": 1}' and request.header("content-type") == "application/x-test"
    plain = BodyPlan("json", ("text/odd",), dict, True, name="body")
    request = _build(_plan(body=plain, params=()), {"body": {"a": 1}}, wire=Wire(codecs=Codecs()))
    assert request.header("content-type") == "text/odd" and request.body == b'{"a":1}'
    wildcard = BodyPlan("json", ("application/*+json",), dict, True, name="body")
    assert _build(_plan(body=wildcard, params=()), {"body": {}}).header("content-type") == "application/json"
    structured = BodyPlan("json", ("application/vnd.api+json",), dict, True, name="body")
    assert (
        _build(_plan(body=structured, params=()), {"body": {}}).header("content-type")
        == "application/vnd.api+json"
    )
    empty = BodyPlan("json", (), dict, False, name="body")
    assert _build(_plan(body=empty, params=()), {}).body == b""


def test_stream_and_bytes_bodies() -> None:
    stream = BodyPlan("stream", ("application/x-ndjson",), dict, True, name="items")
    request = _build(_plan(body=stream, params=()), {"items": iter([{"n": 1}, {"n": 2}])})
    assert request.body == b'{"n":1}\n{"n":2}\n' and request.header("content-type") == "application/x-ndjson"

    async def agen() -> AsyncIterator[int]:
        yield 1

    with pytest.raises(TypeError, match="list or iterable"):
        _build(_plan(body=stream, params=()), {"items": agen()})
    with pytest.raises(TypeError, match="list or iterable"):
        _build(_plan(body=stream, params=()), {"items": 5})
    blob = BodyPlan("bytes", (), bytes, True, name="data")
    assert (
        _build(_plan(body=blob, params=()), {"data": bytearray(b"ab")}).header("content-type")
        == "application/octet-stream"
    )


def test_form_bodies_of_every_shape() -> None:
    free = ParamPlan("fields", "form", "", dict, True)
    model = ParamPlan(
        "m",
        "form",
        "",
        Inner,
        False,
        fields=(
            WireField("a"),
            WireField("tags", array=True),
            WireField("doc", file=True),
            WireField("docs", file=True),
        ),
    )
    upload = ParamPlan("up", "file", "up", bytes, False)
    plan = _plan(
        body=BodyPlan("form", ("application/x-www-form-urlencoded",), None, True, params=(free, upload)),
        params=(),
    )
    request = _build(plan, {"fields": {"a": 1, "l": [1, None, 2], "n": None}})
    assert (
        request.body == b"a=1&l=1&l=2"
        and request.header("content-type") == "application/x-www-form-urlencoded"
    )
    with pytest.raises(TypeError, match="mapping of form fields"):
        _build(plan, {"fields": 3})

    multi = _plan(
        body=BodyPlan("multipart", ("multipart/form-data",), None, False, params=(model, upload)), params=()
    )
    request = _build(
        multi,
        {
            "m": {"a": "x", "tags": ["p", "q"], "doc": ("d.txt", b"D"), "docs": [b"1", b"2"]},
            "up": [("u1.bin", b"U1"), b"U2"],
        },
    )
    body = request.body
    assert body.count(b'name="tags"') == 2 and b'name="doc"; filename="d.txt"' in body
    assert body.count(b'name="docs"') == 2 and body.count(b'name="up"') == 2
    with pytest.raises(TypeError, match="takes Inner or a mapping"):
        _build(multi, {"m": 5})
    untyped = ParamPlan("m", "form", "", Any, False, fields=(WireField("a"),))
    loose = _plan(body=BodyPlan("form", (), None, False, params=(untyped,)), params=())
    with pytest.raises(TypeError, match="takes a model or a mapping, got int"):
        _build(loose, {"m": 5})

    class Upload:
        filename = None
        content_type = "text/x"

        def read_sync(self) -> bytes:
            return b"payload"

    assert _file_spec(Upload()) == ("upload", b"payload", "text/x")
    assert _file_spec(("n", b"x")) == ("n", b"x") and _file_spec(b"raw") == b"raw"


def test_scalar_form_fields_with_validation() -> None:
    field = ParamPlan("title", "form", "title", str, True)
    plan = _plan(body=BodyPlan("form", (), None, True, params=(field,)), params=())
    request = _build(plan, {"title": "a b"}, wire=Wire(TypeCompiler()), validate=True)
    assert request.body == b"title=a+b"
    with pytest.raises(ValidationFailed):
        _build(plan, {"title": 5}, wire=Wire(TypeCompiler()), validate=True)


def test_accept_headers_follow_the_route() -> None:
    assert accept_for(_plan(stream="items")) == "application/x-ndjson"
    assert accept_for(_plan(stream="sse")) == "text/event-stream"
    assert accept_for(_plan(produces=("application/xml",))) == "application/xml"
    assert accept_for(_plan(produces=("application/vnd.x+json",))) == "application/json"
    assert accept_for(_plan()) == "application/json"


def test_headers_may_be_given_as_pairs() -> None:
    request = _build(_plan(params=()), {}, headers=[("X-A", "1"), ("accept", "text/plain")])
    assert request.header("x-a") == "1" and request.header("accept") == "text/plain"
    assert [v for k, v in request.headers if k == "accept"] == ["text/plain"]


# -- raw values -----------------------------------------------------------------------------------


async def test_raw_response_reads_buffered_and_streamed_bodies() -> None:
    buffered = RawResponse(
        200, [("Content-Type", "Application/JSON; charset=utf-8"), ("X-A", "1"), ("x-a", "2")], b'{"a":1}'
    )
    assert buffered.media_type == "application/json" and buffered.header("x-a") == "1"
    assert buffered.headers_all("X-A") == ["1", "2"] and buffered.header("nope", "d") == "d"
    assert buffered.json() == {"a": 1} and buffered.text() == '{"a":1}' and not buffered.streamed
    assert await buffered.aread() == b'{"a":1}' and buffered.read() == b'{"a":1}'
    assert "status=200" in repr(buffered)

    closed: list[str] = []

    async def chunks() -> AsyncIterator[bytes]:
        yield b"ab"
        yield b"cd"

    async def aclose() -> None:
        closed.append("a")

    streamed = RawResponse(200, [], aiter=chunks(), aclose=aclose)
    assert streamed.streamed
    with pytest.raises(RuntimeError, match="streamed"):
        streamed.content
    assert await streamed.aread() == b"abcd" and closed == ["a"]
    await streamed.aclose()
    assert closed == ["a"]
    with pytest.raises(RuntimeError, match="asynchronous transport"):
        RawResponse(200, [], b"x").aiter_bytes()
    with pytest.raises(RuntimeError, match="synchronous transport"):
        RawResponse(200, [], b"x").iter_bytes()

    sync_closed: list[str] = []
    pieces: Iterator[bytes] = iter([b"x", b"y"])
    sync = RawResponse(200, [], iter=pieces, close=lambda: sync_closed.append("s"))
    assert sync.read() == b"xy" and sync_closed == ["s"]
    sync.close()
    assert sync_closed == ["s"]


def test_raw_request_helpers_and_api_error_messages() -> None:
    request = RawRequest("GET", "/a", headers=(("X-Id", "7"),))
    assert request.target == "/a" and request.header("x-id") == "7" and request.header("zz") is None
    assert str(ApiError(404, "gone")) == "404 gone"
    assert str(ApiError(404, "gone", "no")) == "404 gone: no"


# -- decoding on hand-built plans ----------------------------------------------------------------------


def test_error_registry_and_error_building() -> None:
    class Custom(NotFoundError):
        code = "custom_gone"

    registry = error_registry([Custom, int, "not a class"])  # type: ignore[list-item]
    assert registry["custom_gone"] is Custom and registry["not_found"] is NotFoundError
    assert "lauren_error" not in registry  # only HTTP errors
    odd = build_error(RawResponse(500, [("content-type", "application/json")], b"[1, 2]"), registry)
    assert isinstance(odd, ApiError) and odd.code == "http_error"
    quiet = build_error(RawResponse(503, [], b'{"unrelated": true}'), registry)
    assert isinstance(quiet, ApiError) and quiet.status == 503
    no_code = build_error(RawResponse(400, [], b'{"error": {"message": "m"}}'), registry)
    assert isinstance(no_code, ApiError) and (no_code.code, no_code.message) == ("http_error", "m")
    assert not isinstance(no_code, LaurenError)


def test_a_contract_decoder_is_lenient_for_untyped_and_opaque_routes() -> None:
    untyped = ResponseDecoder(_plan(results=(ResultPlan(200, Any),)), Wire(), {})
    assert untyped.success(reply(201, {"a": 1})) == {"a": 1}
    assert untyped.success(reply(202, content=b"plain", media="text/plain")) == "plain"
    assert untyped.success(reply(200)) is None
    with pytest.raises(ApiError, match="undeclared_status"):
        untyped.success(reply(302))
    opaque = ResponseDecoder(_plan(results=(ResultPlan(200, Response),)), Wire(), {})
    assert opaque.success(reply(302, content=b"", media=None)).status == 302
    typed = ResponseDecoder(_plan(results=(ResultPlan(200, int),)), Wire(), {})  # no compiler: JSON as is
    assert typed.success(reply(200, 5)) == 5
    created = ResponseDecoder(_plan(results=(ResultPlan(201, Any, Created),)), Wire(), {})
    assert created.success(reply(201, {"id": 1}, headers=[("location", "/x/1")])) == Created(
        {"id": 1}, location="/x/1"
    )


def test_frame_reader_handles_tails_and_odd_fields() -> None:
    decoder = ResponseDecoder(_plan(stream="items", stream_item=Any), Wire(), {})
    reader = FrameReader(decoder, "application/x-ndjson")
    assert reader.feed(b'{"n": 1}\n{"n"') == [{"n": 1}] and reader.feed(b": 2}") == []
    assert reader.finish() == [{"n": 2}] and reader.finish() == []
    sse = FrameReader(decoder, "text/event-stream")
    assert sse.feed(b"data: 1\n\nretry: soon\n\nbare\n\n") == [1]
    assert sse.finish() == []
    events = FrameReader(ResponseDecoder(_plan(stream="sse"), Wire(), {}), "text/event-stream")
    got = events.feed(b"id: 4\nretry: soon\n\n: note\n\nevent: only\n\n")
    assert [(e.id, e.event, e.retry, e.comment) for e in got] == [
        ("4", None, None, None),
        (None, None, None, "note"),
        (None, "only", None, None),
    ]
    assert events.finish() == []
    tail = FrameReader(ResponseDecoder(_plan(stream="sse"), Wire(), {}), "text/event-stream")
    assert tail.feed(b"data: last") == []
    assert [e.data for e in tail.finish()] == ["last"]


# -- contracts ---------------------------------------------------------------------------------------------


def test_a_contract_rejects_other_versions_and_exposes_its_parts() -> None:
    with pytest.raises(ValueError, match="contract_version"):
        ClientContract.from_dict({"contract_version": 99})
    with pytest.raises(ValueError, match="contract_version"):
        ClientContract.from_dict([])  # type: ignore[arg-type]
    contract = build_contract(build_app())
    assert contract.error_format == "default" and len(contract.operations) > 20
    assert contract.data["errors"] == [
        {"class": "lauren.exceptions.ConflictError", "code": "conflict", "status": 409},
        {"class": "tests.integration.client_app.UserNotFound", "code": "user_not_found", "status": 404},
    ]
    ops = {entry["operation_id"]: entry for entry in contract.operations}
    assert ops["UserController_get_user"]["name"] == "users.show"
    assert len(contract.sha256) == 64 and contract.to_json(indent=None).startswith("{")


def test_a_contract_without_a_document_still_builds(monkeypatch: pytest.MonkeyPatch) -> None:
    app = build_app()

    def broken(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("no document")

    monkeypatch.setattr(type(app), "openapi", broken)
    contract = build_contract(app)
    assert contract.data["openapi_sha256"] is None
    assert all(entry["operation_id"] is None for entry in contract.operations)


def test_hidden_routes_stay_out_of_the_contract() -> None:
    @controller("/h")
    class Hidden:
        @get("/secret", include_in_schema=False)
        async def secret(self) -> dict[str, int]:
            return {}

        @get("/open")
        async def open(self) -> dict[str, int]:
            return {}

    @module(controllers=[Hidden])
    class Root:
        pass

    paths = [entry["path"] for entry in build_contract(LaurenFactory.create(Root)).operations]
    assert paths == ["/h/open"]


async def test_contract_clients_resolve_operations_carefully() -> None:
    app = build_app()
    contract = build_contract(app)
    with pytest.raises(TypeError, match="base_url= \\(HTTP\\) or transport="):
        ApiClient.from_contract(contract)
    recorder = Recorder(reply(200, {"ok": "yes"}))
    remote = ApiClient.from_contract(contract.data, transport=recorder)  # a plain dict is accepted too
    text_client = ApiClient.from_contract(contract.to_json(), transport=recorder)
    assert remote.transport is recorder and text_client.plan("users.show").path_template == "/users/{id}"
    assert await remote.call("misc.b") == {"ok": "yes"}
    assert await remote.call("MiscController_twice_GET_2", route=("GET", "/misc/a")) == {"ok": "yes"}
    assert await remote.call("misc.b", route="misc.b") == {"ok": "yes"}
    with pytest.raises(LookupError, match="no operation"):
        await remote.call("misc.b", route=("GET", "/nope"))
    with pytest.raises(LookupError, match="no operation 'nothing'"):
        remote.plan("nothing")
    ambiguous = {
        **contract.data,
        "operations": [*contract.data["operations"], *contract.data["operations"][:1]],
    }
    first = contract.data["operations"][0]
    clone = ApiClient.from_contract(ambiguous, transport=recorder)
    with pytest.raises(LookupError, match="matches 2 operations"):
        clone.plan(first["name"] or first["operation_id"])


# -- transports and sync clients ---------------------------------------------------------------------------------


def test_transports_need_an_app_or_a_client() -> None:
    with pytest.raises(TypeError, match="app or an AsyncTestClient"):
        InProcessTransport()
    with pytest.raises(TypeError, match="app or a TestClient"):
        SyncInProcessTransport()


def test_a_sync_client_over_a_custom_transport() -> None:
    class Fake:
        def __init__(self) -> None:
            self.sent: list[RawRequest] = []

        def send(self, request: RawRequest) -> RawResponse:
            self.sent.append(request)
            if request.path == "/users/1":
                return reply(200, {"id": 1, "name": "x"})
            return reply(404, {"error": {"code": "not_found", "message": "gone", "detail": {}}})

    fake = Fake()
    app = build_app()
    with SyncApiClient(fake, app=app, timeout=3.0) as sync:  # a transport without __enter__ / close
        assert sync.call(UserController.get_user, id=1) == UserOut(1, "x")
        with pytest.raises(NotFoundError):
            sync.call(UserController.get_user, id=2)
        assert sync.transport is fake and fake.sent[0].timeout == 3.0
    sync.close()


async def test_async_clients_close_cleanly_over_a_transport_without_hooks() -> None:
    api = ApiClient(Recorder(reply(200, {"id": 1, "name": "x"})), app=build_app())
    async with api:
        assert (await api.call(UserController.get_user, id=1)).id == 1
    await api.aclose()


def test_the_transport_options_reach_httpx() -> None:
    httpx = pytest.importorskip("httpx")
    transport = HttpxTransport("http://x", timeout=3.5)
    assert isinstance(transport.client, httpx.AsyncClient) and transport.client.timeout.read == 3.5


# -- the route plan on rarer shapes -----------------------------------------------------------------------


@dataclass
class Filter:
    q: str = ""


def test_plans_of_pagination_kinds_raw_forms_and_hand_built_extractions() -> None:
    @controller("/p")
    class Pages:
        @get("/offset")
        async def offset(self, paging: OffsetPagination) -> Page[int]:
            return Page.of([], paging, total=0)

        @get("/page")
        async def page(self, paging: PageNumberPagination) -> Page[int]:
            return Page.of([], paging, total=0)

        @get("/cursor")
        async def cursor(self, paging: CursorPagination[str]) -> CursorPage[int]:
            return CursorPage.from_rows([], paging)

        @post("/raw")
        async def raw(self, fields: Form[dict]) -> dict[str, int]:
            return {}

        @get("/maybe")
        async def maybe(
            self, f: Query[Filter | None] = None, items: Query[list[str] | None] = None
        ) -> None: ...

    @module(controllers=[Pages])
    class Root:
        pass

    app = LaurenFactory.create(Root, pagination=PaginationConfig(cursor_secret="s" * 32))
    assert [p.name for p in get_route_plan(app, Pages.offset).params] == ["limit", "offset"]
    assert [p.name for p in get_route_plan(app, Pages.page).params] == ["page", "per_page"]
    cursor = get_route_plan(app, Pages.cursor)
    assert [(p.name, p.type) for p in cursor.params] == [("cursor", str), ("limit", int)]
    raw = get_route_plan(app, Pages.raw).body
    assert raw is not None and raw.kind == "form" and raw.params[0].is_model and raw.params[0].fields == ()
    maybe = {p.name: p for p in get_route_plan(app, Pages.maybe).params}
    assert maybe["items"].array and not maybe["items"].required and not maybe["f"].required


def test_a_plan_cannot_be_read_from_an_app_without_routes() -> None:
    @module()
    class Empty:
        pass

    with pytest.raises(LookupError, match="no compiled routes"):
        get_route_plan(LaurenFactory.create(Empty), UserController.get_user)


def test_the_plan_of_an_unknown_named_route_lists_close_matches() -> None:
    with pytest.raises(LookupError, match="did you mean"):
        get_route_plan(build_app(), "users.shw")


async def test_dataclass_defaults_survive_in_plans_json_body_roundtrip() -> None:
    @dataclass
    class Order:
        sku: str
        qty: int = 1

    @controller("/o")
    class Orders:
        @post("/")
        async def place(self, body: Json[Order]) -> Order:
            return body

    @module(controllers=[Orders])
    class Root:
        pass

    async with ApiClient.in_process(LaurenFactory.create(Root)) as api:
        assert await api.call(Orders.place, body=Order("a")) == Order("a", 1)
        assert dataclasses.asdict(await api.call(Orders.place, body={"sku": "b", "qty": 3})) == {
            "sku": "b",
            "qty": 3,
        }

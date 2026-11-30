"""Client edge cases: rarer transports, wrappers, codecs, failing streams and error restoration."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from lauren import ExtractorError, NotFoundError
from lauren.client import (
    ApiClient,
    ApiError,
    HttpxTransport,
    RawRequest,
    RawResponse,
    SyncApiClient,
    SyncInProcessTransport,
    build_contract,
)
from lauren.exceptions import RequestTimeoutError
from lauren.reflect import BodyPlan, ResultPlan, RoutePlan
from lauren.validation import ValidationFailed
from tests.integration.client_app import (
    Recorder,
    StreamController,
    UserController,
    UserOut,
    build_app,
    reply,
)

APP = build_app()


def _envelope(code: str, message: str = "", detail: Any = None) -> dict[str, Any]:
    return {"error": {"code": code, "message": message, "detail": detail or {}}}


# -- ApiClient / SyncApiClient ---------------------------------------------------------------


async def test_from_contract_with_a_base_url_builds_the_httpx_transport() -> None:
    pytest.importorskip("httpx")
    api = ApiClient.from_contract(build_contract(APP), base_url="http://example.invalid")
    assert isinstance(api.transport, HttpxTransport)
    await api.aclose()


async def test_an_unhashable_target_is_resolved_on_every_call_and_fails_clearly() -> None:
    api = ApiClient(Recorder(reply(200, {})), app=APP)
    with pytest.raises((LookupError, TypeError)):
        api.plan(["not", "a", "handler"])
    contract_api = ApiClient.from_contract(build_contract(APP), transport=Recorder(reply(200, {})))
    with pytest.raises((LookupError, TypeError)):
        contract_api.plan(["not", "an", "operation"])


async def test_a_streamed_response_on_a_plain_route_is_read_before_decoding() -> None:
    async def body() -> Any:
        yield b'{"id": 1, '
        yield b'"name": "x"}'

    raw = RawResponse(200, [("content-type", "application/json")], aiter=body())
    api = ApiClient(Recorder(raw), app=APP)
    assert await api.call(UserController.get_user, id=1) == UserOut(1, "x")


def test_a_sync_streamed_response_on_a_plain_route_is_read_before_decoding() -> None:
    class Fake:
        def send(self, request: RawRequest) -> RawResponse:
            return RawResponse(
                200,
                [("content-type", "application/json")],
                iter=iter([b'{"id": 2, ', b'"name": "y"}']),
            )

    with SyncApiClient(Fake(), app=APP) as sync:
        assert sync.call(UserController.get_user, id=2) == UserOut(2, "y")


# -- transports ------------------------------------------------------------------------------


def test_sync_transports_work_as_context_managers() -> None:
    pytest.importorskip("httpx")
    from lauren.client import SyncHttpxTransport

    with SyncInProcessTransport(APP) as transport:
        assert transport.client is not None
    with SyncHttpxTransport("http://example.invalid") as owned:
        assert owned.client is not None
    assert owned.client.is_closed
    borrowed_client = owned.client.__class__()
    with SyncHttpxTransport("http://example.invalid", client=borrowed_client):
        pass
    assert not borrowed_client.is_closed  # a borrowed client is never closed
    borrowed_client.close()


def test_request_kwargs_carry_the_body_and_the_timeout() -> None:
    from lauren._client._transports import _request_kwargs

    kwargs = _request_kwargs(RawRequest("POST", "/x", body=b"{}", timeout=2.5, headers=(("a", "b"),)))
    assert kwargs == {"headers": [("a", "b")], "content": b"{}", "timeout": 2.5}
    assert _request_kwargs(RawRequest("GET", "/x")) == {"headers": []}


# -- the OpenAPI extension --------------------------------------------------------------------


def test_lauren_extensions_skips_routes_the_document_does_not_list() -> None:
    from lauren.client import lauren_extensions

    context = SimpleNamespace(
        routes=[
            SimpleNamespace(path_template="/gone/{id:int}", method="GET", name="gone", controller=None),
            SimpleNamespace(path_template="/here", method="GET", name="here", controller=None),
        ]
    )
    document: dict[str, Any] = {"paths": {"/here": {"get": {}}}}
    lauren_extensions(document, context)  # type: ignore[arg-type]
    assert document["paths"]["/here"]["get"] == {"x-lauren-route-name": "here"}
    assert "/gone/{id}" not in document["paths"]


# -- decoding with codecs and unusual wrappers -------------------------------------------------


class _Codec:
    def decode(self, content: bytes) -> Any:
        return {"decoded": content.decode("utf-8")}


class _Codecs:
    def lookup(self, media: str) -> Any:
        return _Codec() if media == "application/x-custom" else None


def _decoder(*results: ResultPlan, codecs: Any = None) -> Any:
    from lauren._client._decode import ResponseDecoder
    from lauren._client._encode import Wire

    plan = RoutePlan(
        method="GET",
        path_template="/x",
        name=None,
        handler=None,
        params=(),
        body=None,
        results=results,
        responses=(),
        raises=(),
        status_code=200,
    )
    return ResponseDecoder(plan, Wire(codecs=codecs), {})


def test_a_registered_codec_decodes_a_non_json_body() -> None:
    decoder = _decoder(ResultPlan(200, dict), codecs=_Codecs())
    raw = RawResponse(200, [("content-type", "application/x-custom")], b"abc")
    assert decoder.success(raw) == {"decoded": "abc"}


def test_an_untyped_non_json_body_goes_through_a_codec_or_comes_back_as_text() -> None:
    decoder = _decoder(ResultPlan(200, Any), codecs=_Codecs())
    assert decoder.success(RawResponse(200, [("content-type", "application/x-custom")], b"abc")) == {
        "decoded": "abc"
    }
    assert decoder.success(RawResponse(200, [("content-type", "text/csv")], b"a,b")) == "a,b"


def test_an_unknown_wrapper_returns_the_plain_value() -> None:
    class Odd:
        pass

    decoder = _decoder(ResultPlan(200, Any, Odd))
    assert decoder.success(RawResponse(200, [("content-type", "application/json")], b'{"a": 1}')) == {"a": 1}


# -- failing streams ---------------------------------------------------------------------------


class _Boom(Exception):
    pass


async def test_a_transport_failure_mid_stream_closes_the_stream_and_propagates() -> None:
    closed: list[str] = []

    async def chunks() -> Any:
        yield b'{"n": 1}\n'
        raise _Boom("connection reset")

    async def aclose() -> None:
        closed.append("closed")

    raw = RawResponse(200, [("content-type", "application/x-ndjson")], aiter=chunks(), aclose=aclose)
    stream = await ApiClient(Recorder(raw), app=APP).call(StreamController.ticks)
    assert (await stream.__anext__()).n == 1
    with pytest.raises(_Boom):
        await stream.__anext__()
    assert closed == ["closed"]


async def test_a_malformed_frame_closes_the_stream() -> None:
    closed: list[str] = []

    async def chunks() -> Any:
        yield b"not json\n"

    async def aclose() -> None:
        closed.append("closed")

    raw = RawResponse(200, [("content-type", "application/x-ndjson")], aiter=chunks(), aclose=aclose)
    stream = await ApiClient(Recorder(raw), app=APP).call(StreamController.ticks)
    with pytest.raises(ApiError):
        await stream.__anext__()
    assert closed == ["closed"]


def test_the_sync_stream_closes_on_a_transport_failure_and_on_a_malformed_frame() -> None:
    def failing() -> Any:
        yield b'{"n": 1}\n'
        raise _Boom("reset")

    def malformed() -> Any:
        yield b"not json\n"

    closed: list[str] = []

    def make(chunks: Any) -> RawResponse:
        return RawResponse(
            200,
            [("content-type", "application/x-ndjson")],
            iter=chunks,
            close=lambda: closed.append("closed"),
        )

    class Fake:
        def __init__(self, raw: RawResponse) -> None:
            self.raw = raw

        def send(self, request: RawRequest) -> RawResponse:
            return self.raw

    with SyncApiClient(Fake(make(failing())), app=APP) as sync:
        stream = sync.call(StreamController.ticks)
        assert next(stream).n == 1
        with pytest.raises(_Boom):
            next(stream)
    with SyncApiClient(Fake(make(malformed())), app=APP) as sync:
        with pytest.raises(ApiError):
            next(sync.call(StreamController.ticks))
    assert closed == ["closed", "closed"]


# -- error restoration -------------------------------------------------------------------------


def test_an_extractor_error_without_issues_restores_none() -> None:
    err = ExtractorError.from_payload(_envelope("extractor_error", "bad", {"issues": "nope"}), status=422)
    assert err.issues == ()
    assert ExtractorError.from_payload(_envelope("extractor_error", "bad")).issues == ()


def test_from_issues_accepts_plain_mappings_without_a_location() -> None:
    err = ExtractorError.from_issues([{"type": "value_error", "msg": "bad"}])
    assert err.detail["issues"] == [{"type": "value_error", "msg": "bad"}] and err.detail["field"] is None
    scalar = ExtractorError.from_issues([{"loc": "id", "type": "t", "msg": "m"}])
    assert scalar.detail["issues"][0]["loc"] == ["id"] and scalar.detail["field"] == "id"
    empty = ExtractorError.from_issues([{"loc": (), "type": "t", "msg": "m"}])
    assert empty.detail["field"] is None


def test_a_request_timeout_restores_retry_after_from_its_header() -> None:
    err = RequestTimeoutError.from_payload(_envelope("request_timeout", "slow"), headers={"retry-after": "9"})
    assert err.retry_after == 9
    assert NotFoundError.from_payload(_envelope("not_found")).code == "not_found"


# -- route plans on hand-built inputs -------------------------------------------------------------


def test_plan_helpers_cope_with_hand_built_extractions_and_tables() -> None:
    from lauren.reflect._plan import _checker, _query_like, _results, _stream_kind
    from lauren.sse import EventStream

    assert _checker(SimpleNamespace()) is None and _results(None) == ()
    bare = SimpleNamespace(name="x_trace", compiled=SimpleNamespace(), has_default=True, inner_type=str)
    plain = SimpleNamespace(**vars(bare), field_descriptor=None)
    aliased = SimpleNamespace(**vars(bare), field_descriptor=SimpleNamespace(alias="X-Id"))
    assert _query_like(plain, "header").wire_name == "x-trace"
    assert _query_like(plain, "query").wire_name == "x_trace"
    assert _query_like(aliased, "header").wire_name == "X-Id" and not _query_like(plain, "query").required
    table = SimpleNamespace(members=[SimpleNamespace(body=EventStream)])
    handler = SimpleNamespace(streaming_item_type=None, return_annotation=None, response_table=table)
    assert _stream_kind(handler) == "sse"
    handler.response_table = SimpleNamespace(members=[SimpleNamespace(body=int)])
    assert _stream_kind(handler) is None


def test_a_named_route_resolves_with_an_explicit_method_and_path() -> None:
    from lauren.reflect import get_route_plan

    app = build_app()
    plan = get_route_plan(app, "users.show", route=("GET", "/users/{id}"))
    assert plan.method == "GET" and plan.name == "users.show"


def test_a_route_that_is_not_in_the_handler_table_is_reported() -> None:
    from lauren.reflect import get_route_plan
    from lauren.reflect._plan import resolve_route

    app = build_app()
    named, method, _ = resolve_route(app, UserController.get_user)
    app._handlers.pop((method, (named.host or "") + named.path_template))
    with pytest.raises(LookupError, match="is not a compiled route"):
        get_route_plan(app, UserController.get_user)


def test_a_form_route_that_consumes_only_multipart_is_a_multipart_body() -> None:
    from lauren import Form, LaurenFactory, controller, module, post
    from lauren.reflect import get_route_plan

    @controller("/f")
    class Forms:
        @post("/", consumes="multipart/form-data")
        async def submit(self, name: Form[str]) -> None: ...

    @module(controllers=[Forms])
    class Root:
        pass

    body = get_route_plan(LaurenFactory.create(Root), Forms.submit).body
    assert body is not None and body.kind == "multipart" and body.media_types == ("multipart/form-data",)


async def test_a_stream_parameter_is_sent_as_ndjson_and_an_omitted_one_sends_nothing() -> None:
    from dataclasses import dataclass

    from lauren import LaurenFactory, Stream, controller, module, post
    from lauren.reflect import get_route_plan

    @dataclass
    class Row:
        n: int

    @controller("/ingest")
    class Ingest:
        @post("/")
        async def take(self, rows: Stream[Row]) -> dict[str, int]:
            total = 0
            async for row in rows:
                total += row.n
            return {"total": total}

    @module(controllers=[Ingest])
    class Root:
        pass

    app = LaurenFactory.create(Root)
    plan = get_route_plan(app, Ingest.take)
    assert plan.body is not None and plan.body.kind == "stream"
    async with ApiClient.in_process(app) as api:
        assert await api.call(Ingest.take, rows=[Row(1), {"n": 2}]) == {"total": 3}
    assert _build(_plan(params=(), body=BodyPlan("stream", (), Row, False, name="rows")), {}).body == b""


# -- request encoding on hand-built plans -----------------------------------------------------------


def _plan(**overrides: Any) -> RoutePlan:
    base: dict[str, Any] = {
        "method": "POST",
        "path_template": "/x",
        "name": None,
        "handler": None,
        "params": (),
        "body": None,
        "results": (ResultPlan(200, Any),),
        "responses": (),
        "raises": (),
        "status_code": 200,
    }
    base.update(overrides)
    return RoutePlan(**base)


def _build(
    plan: RoutePlan, params: dict[str, Any], *, wire: Any = None, validate: bool = False
) -> RawRequest:
    from lauren._client._encode import Wire, build_request

    return build_request(
        plan,
        params,
        expand=lambda values: "/x",
        wire=wire or Wire(),
        headers=None,
        timeout=None,
        validate=validate,
    )


def test_a_model_query_parameter_must_project_to_a_mapping() -> None:
    from lauren.reflect import ParamPlan, WireField

    plan = _plan(method="GET", params=(ParamPlan("f", "query", "", int, False, fields=(WireField("a"),)),))
    with pytest.raises(TypeError, match="takes a model or a mapping"):
        _build(plan, {"f": 5})


def test_json_media_falls_back_to_the_first_listed_type_without_a_codec() -> None:
    from lauren._client._encode import _json_media

    assert _json_media(("application/xml",), None) == ("application/xml", None)
    assert _json_media(("application/xml",), _Codecs()) == ("application/xml", None)


def test_a_wire_that_projects_to_nothing_sends_no_header_or_cookie() -> None:
    from lauren._client._encode import Wire
    from lauren.reflect import ParamPlan

    class Nothing(Wire):
        def jsonable(self, tp: Any, value: Any) -> Any:
            return None

    plan = _plan(
        method="GET",
        params=(ParamPlan("h", "header", "x-h", str, False), ParamPlan("c", "cookie", "c", str, False)),
    )
    request = _build(plan, {"h": "v", "c": "v"}, wire=Nothing())
    assert request.header("x-h") is None and request.header("cookie") is None


def test_a_json_body_is_validated_on_request_and_optional_raw_bodies_may_be_omitted() -> None:
    from lauren._client._encode import Wire
    from lauren.validation import TypeCompiler

    json_body = BodyPlan("json", ("application/json",), dict[str, int], True, name="body")
    assert _build(_plan(body=json_body), {"body": {"a": 1}}, wire=Wire(TypeCompiler()), validate=True).body
    with pytest.raises(ValidationFailed):
        _build(_plan(body=json_body), {"body": {"a": "x"}}, wire=Wire(TypeCompiler()), validate=True)
    assert _build(_plan(body=BodyPlan("bytes", (), None, False, name="data")), {}).body == b""


def test_a_model_form_without_its_upload_sends_only_the_other_fields() -> None:
    from lauren.reflect import ParamPlan, WireField

    form = ParamPlan(
        "signup",
        "form",
        "",
        dict,
        False,
        fields=(WireField("avatar", file=True), WireField("name")),
    )
    body = BodyPlan("multipart", ("multipart/form-data",), None, False, params=(form,))
    request = _build(_plan(body=body), {"signup": {"name": "ada"}})
    assert b'name="name"' in request.body and b'name="avatar"' not in request.body

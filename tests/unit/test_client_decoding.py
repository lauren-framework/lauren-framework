"""Decoding responses: declared types, typed wrappers, error classes and streams (scripted transports)."""

from __future__ import annotations

import datetime
from typing import Any

import pytest

from lauren import (
    Accepted,
    ConflictError,
    Created,
    ExtractorError,
    LaurenFactory,
    MethodNotAllowedError,
    NoContent,
    NotFoundError,
    Ok,
    ServiceUnavailableError,
    TooManyRequestsError,
    UnauthorizedError,
    controller,
    get,
    module,
)
from lauren.client import ApiClient, ApiError, RawResponse
from lauren.types import Response
from tests.integration.client_app import (
    MiscController,
    QuotaExceeded,
    Recorder,
    Tick,
    UserController,
    UserNotFound,
    UserOut,
    build_app,
    reply,
)

APP = build_app()


def _api(*answers: Any, app: Any = APP) -> ApiClient:
    return ApiClient(Recorder(*answers), app=app)


# -- success ------------------------------------------------------------------------


async def test_a_200_decodes_into_the_declared_dataclass() -> None:
    api = _api(reply(200, {"id": 4, "name": "Ada", "joined": "2021-05-06"}))
    user = await api.call(UserController.get_user, id=4)
    assert user == UserOut(4, "Ada", datetime.date(2021, 5, 6))


async def test_a_typed_dict_and_plain_collections_decode() -> None:
    assert await _api(reply(200, {"id": 1, "name": "x"})).call(UserController.as_dict, id=1) == {
        "id": 1,
        "name": "x",
    }
    listed = await _api(reply(200, [{"id": 1, "name": "a"}])).call(UserController.list_users, dietary=["a"])
    assert listed == [UserOut(1, "a")]


async def test_pydantic_models_decode_into_instances() -> None:
    pydantic = pytest.importorskip("pydantic")

    class Item(pydantic.BaseModel):
        label: str
        qty: int = 1

    @controller("/it")
    class Items:
        @get("/")
        async def one(self) -> Item:
            return Item(label="x")

    @module(controllers=[Items])
    class Root:
        pass

    item = await _api(reply(200, {"label": "bolt", "qty": 3}), app=LaurenFactory.create(Root)).call(Items.one)
    assert isinstance(item, Item) and item.qty == 3


async def test_typed_results_are_rebuilt_from_status_and_headers() -> None:
    created = await _api(reply(201, {"id": 7, "name": "A"}, headers=[("location", "/users/7")])).call(
        UserController.create, body={"name": "A"}
    )
    assert created == Created(UserOut(7, "A"), location="/users/7")
    ok = await _api(reply(200, {"id": 1, "name": "A"})).call(UserController.upsert, id=1, body={"name": "A"})
    assert ok == Ok(UserOut(1, "A"))
    accepted = await _api(reply(202, {"id": 3, "name": "q"}, headers=[("location", "/jobs/3")])).call(
        UserController.enqueue, id=3
    )
    assert accepted == Accepted(UserOut(3, "q"), location="/jobs/3")
    assert await _api(reply(204)).call(UserController.remove, id=3) == NoContent()


async def test_a_no_body_route_returns_none_and_text_and_bytes_are_raw() -> None:
    assert await _api(reply(204)).call(MiscController.void) is None
    assert await _api(reply(200, content=b"hello", media="text/plain")).call(MiscController.text) == "hello"
    assert (
        await _api(reply(200, content=b"\x00\x01", media="application/octet-stream")).call(
            MiscController.blob
        )
        == b"\x00\x01"
    )


async def test_an_untyped_route_returns_json_and_a_response_route_returns_a_response() -> None:
    assert await _api(reply(200, {"loose": [1]})).call(MiscController.untyped) == {"loose": [1]}
    response = await _api(reply(202, content=b"made", media="text/plain")).call(MiscController.response)
    assert isinstance(response, Response) and response.status == 202 and response.body == b"made"


async def test_a_page_route_returns_its_envelope() -> None:
    envelope = {"items": [1, 2], "meta": {"limit": 2, "offset": 0, "total": 2, "has_next": False}}
    assert await _api(reply(200, envelope)).call(UserController.page) == envelope


async def test_an_undeclared_success_status_is_an_api_error() -> None:
    api = _api(reply(200, {"id": 1, "name": "x"}))
    with pytest.raises(ApiError) as caught:
        await api.call(UserController.create, body={"name": "A"})  # declares only 201
    assert caught.value.code == "undeclared_status" and caught.value.status == 200
    assert caught.value.detail == {"declared": [201]}
    with pytest.raises(ApiError, match="undeclared_status"):
        await _api(reply(205)).call(UserController.get_user, id=1)


async def test_a_body_that_does_not_match_the_declared_type_is_a_decode_error() -> None:
    with pytest.raises(ApiError) as caught:
        await _api(reply(200, {"id": "x"})).call(UserController.get_user, id=1)
    assert caught.value.code == "response_decode_error"
    assert [i["loc"] for i in caught.value.detail["issues"]] == [["id"], ["name"]]
    with pytest.raises(ApiError, match="not valid"):
        await _api(reply(200, content=b"{oops")).call(UserController.get_user, id=1)


async def test_an_empty_success_body_for_a_typed_route_is_a_decode_error() -> None:
    with pytest.raises(ApiError, match="response_decode_error"):
        await _api(reply(200)).call(UserController.get_user, id=1)


# -- errors -------------------------------------------------------------------------


def _envelope(code: str, message: str = "m", detail: Any = None) -> dict[str, Any]:
    return {"error": {"code": code, "message": message, "detail": detail or {}}}


async def test_an_error_envelope_is_re_raised_as_the_servers_class() -> None:
    api = _api(reply(404, _envelope("not_found", "gone", {"id": 3})))
    with pytest.raises(NotFoundError) as caught:
        await api.call(UserController.get_user, id=3)
    assert type(caught.value) is NotFoundError
    assert (caught.value.code, caught.value.message, caught.value.detail) == ("not_found", "gone", {"id": 3})
    assert caught.value.status_code == 404


async def test_a_raises_class_wins_for_its_code() -> None:
    api = _api(reply(404, _envelope("user_not_found", "no such user")))
    with pytest.raises(UserNotFound):
        await api.call(UserController.get_user, id=3)


async def test_errors_extra_classes_map_codes_the_route_did_not_declare() -> None:
    api = ApiClient(
        Recorder(reply(429, _envelope("quota_exceeded"), headers=[("retry-after", "7")])), app=APP
    )
    with pytest.raises(QuotaExceeded) as caught:  # defined at import time: found in the catalog
        await api.call(UserController.get_user, id=1)
    assert caught.value.retry_after == 7  # rebuilt without calling QuotaExceeded.__init__


async def test_class_specific_fields_are_restored() -> None:
    with pytest.raises(MethodNotAllowedError) as caught:
        await _api(
            reply(
                405,
                _envelope("method_not_allowed", "no", {"allow": ["GET", "POST"]}),
                headers=[("allow", "GET, POST")],
            )
        ).call(UserController.get_user, id=1)
    assert caught.value.allow == ["GET", "POST"]
    assert caught.value.headers == (("allow", "GET, POST"),)
    with pytest.raises(TooManyRequestsError) as busy:
        await _api(reply(429, _envelope("too_many_requests"), headers=[("retry-after", "30")])).call(
            UserController.get_user, id=1
        )
    assert busy.value.retry_after == 30
    with pytest.raises(ServiceUnavailableError) as down:
        await _api(
            reply(
                503,
                _envelope("service_unavailable"),
                headers=[("retry-after", "Wed, 21 Oct 2026 07:28:00 GMT")],
            )
        ).call(UserController.get_user, id=1)
    assert down.value.retry_after == datetime.datetime(2026, 10, 21, 7, 28, tzinfo=datetime.timezone.utc)
    with pytest.raises(UnauthorizedError) as denied:
        await _api(
            reply(401, _envelope("unauthorized"), headers=[("www-authenticate", 'Bearer realm="api"')])
        ).call(UserController.get_user, id=1)
    assert denied.value.headers == (("www-authenticate", 'Bearer realm="api"'),)


@pytest.mark.parametrize("fmt", ["rfc7807", "rfc9457"])
async def test_problem_details_bodies_map_to_the_same_classes(fmt: str) -> None:
    app = build_app(error_format=fmt)
    from lauren.testing import TestClient

    with TestClient(app) as http:
        body = http.get("/users/999")
    assert body.headers["content-type"].startswith("application/problem+json")
    api = ApiClient(Recorder(reply(404, content=body.content, media="application/problem+json")), app=app)
    with pytest.raises(UserNotFound) as caught:
        await api.call(UserController.get_user, id=999)
    assert caught.value.detail == {"id": 999}
    assert caught.value.message == "no such user"


async def test_validation_errors_expose_their_issues() -> None:
    issues = [{"loc": ["query", "limit"], "type": "greater_than_equal", "msg": "too small", "ctx": {"ge": 1}}]
    with pytest.raises(ExtractorError) as caught:
        await _api(reply(422, _envelope("extractor_field_error", "bad", {"issues": issues}))).call(
            UserController.get_user, id=1
        )
    assert caught.value.detail["issues"] == issues
    (issue,) = caught.value.issues
    assert (issue.loc, issue.type, issue.ctx) == (("query", "limit"), "greater_than_equal", {"ge": 1})


async def test_an_unknown_code_is_an_api_error_with_the_envelope_fields() -> None:
    with pytest.raises(ApiError) as caught:
        await _api(reply(418, _envelope("client_fixture_unmapped", "short and stout", {"spout": True}))).call(
            UserController.get_user, id=1
        )
    err = caught.value
    assert (err.status, err.code, err.message, err.detail) == (
        418,
        "client_fixture_unmapped",
        "short and stout",
        {"spout": True},
    )
    assert err.to_payload() == _envelope("client_fixture_unmapped", "short and stout", {"spout": True})
    from lauren.exceptions import LaurenError

    assert isinstance(err, Exception) and not isinstance(err, LaurenError)


async def test_an_error_without_an_envelope_is_an_api_error() -> None:
    with pytest.raises(ApiError) as caught:
        await _api(reply(502, content=b"<html>Bad Gateway</html>", media="text/html")).call(
            UserController.get_user, id=1
        )
    assert (caught.value.status, caught.value.code) == (502, "http_error")
    assert "Bad Gateway" in caught.value.message
    with pytest.raises(ApiError) as empty:
        await _api(reply(500)).call(UserController.get_user, id=1)
    assert empty.value.code == "http_error" and empty.value.message == ""


async def test_user_error_classes_can_be_registered_with_the_client() -> None:
    class OutOfStock(ConflictError):
        code = "out_of_stock"

    api = ApiClient(
        Recorder(reply(409, _envelope("out_of_stock", "none left"))), app=APP, errors=[OutOfStock]
    )
    with pytest.raises(OutOfStock):
        await api.call(UserController.get_user, id=1)


async def test_the_first_class_declaring_a_code_wins_over_inheriting_subclasses() -> None:
    class Inherits(NotFoundError):  # no code of its own: must not shadow NotFoundError
        pass

    with pytest.raises(NotFoundError) as caught:
        await _api(reply(404, _envelope("not_found"))).call(UserController.get_user, id=1)
    assert type(caught.value) is NotFoundError and Inherits is not None


# -- from_payload -------------------------------------------------------------------


def test_from_payload_inverts_to_payload_without_calling_init() -> None:
    original = QuotaExceeded("pro")
    rebuilt = QuotaExceeded.from_payload(original.to_payload(), status=429, headers=original.headers)
    assert rebuilt.to_payload() == original.to_payload()
    assert rebuilt.retry_after == 7 and rebuilt.status_code == 429
    assert isinstance(rebuilt, QuotaExceeded) and str(rebuilt) == "quota exceeded on pro"


def test_from_payload_keeps_a_one_off_code_and_status_on_the_instance() -> None:
    err = NotFoundError.from_payload(_envelope("user_missing", "x"), status=410)
    assert (err.code, err.status_code) == ("user_missing", 410)
    assert NotFoundError.code == "not_found" and NotFoundError.status_code == 404


def test_from_payload_reads_a_problem_object_and_skips_reserved_headers() -> None:
    problem = {
        "type": "about:blank",
        "title": "Not Found",
        "status": 404,
        "detail": "d",
        "code": "c",
        "context": {"a": 1},
    }
    err = NotFoundError.from_payload(
        problem, headers=[("content-type", "x"), ("x-id", "1"), ("bad name", "v")]
    )
    assert (err.code, err.message, err.detail) == ("c", "d", {"a": 1})
    assert err.headers == (("x-id", "1"),)
    nothing = NotFoundError.from_payload("not a mapping")  # type: ignore[arg-type]
    assert (nothing.message, nothing.detail) == ("", {})


def test_from_payload_without_retry_after_or_allow_headers() -> None:
    assert TooManyRequestsError.from_payload(_envelope("too_many_requests")).retry_after is None
    odd = TooManyRequestsError.from_payload(_envelope("too_many_requests"), headers={"retry-after": "soon"})
    assert odd.retry_after is None
    allowed = MethodNotAllowedError.from_payload(
        _envelope("method_not_allowed"), headers={"allow": "GET,HEAD"}
    )
    assert allowed.allow == ["GET", "HEAD"]
    assert MethodNotAllowedError.from_payload(_envelope("method_not_allowed")).allow == []


# -- streams ------------------------------------------------------------------------


def _stream(chunks: list[bytes], *, status: int = 200, media: str = "application/x-ndjson") -> RawResponse:
    async def body() -> Any:
        for chunk in chunks:
            yield chunk

    return RawResponse(status, [("content-type", media)], aiter=body())


async def test_ndjson_items_decode_across_chunk_boundaries() -> None:
    from tests.integration.client_app import StreamController

    lines = b'{"n": 1}\n{"n": 2}\n\n{"n": 3}'
    raw = _stream([lines[:5], lines[5:14], lines[14:]])
    stream = await _api(raw).call(StreamController.ticks)
    assert [t async for t in stream] == [Tick(1), Tick(2), Tick(3)]


async def test_server_sent_events_become_events_or_decoded_items() -> None:
    from tests.integration.client_app import StreamController

    wire = (
        b": keep-alive\r\n\r\nid: 1\r\nevent: greeting\r\ndata: a\r\ndata: b\r\nretry: 1500\r\n\r\ndata: tail"
    )
    events = await _api(_stream([wire], media="text/event-stream")).call(StreamController.events)
    got = [e async for e in events]
    assert [(e.id, e.event, e.data, e.retry, e.comment) for e in got] == [
        (None, None, None, None, "keep-alive"),
        ("1", "greeting", "a\nb", 1500, None),
        (None, None, "tail", None, None),
    ]
    items = await _api(_stream([b'data: {"n": 4}\n\n'], media="text/event-stream")).call(
        StreamController.ticks
    )
    assert [t async for t in items] == [Tick(4)]


async def test_a_bad_stream_frame_and_an_error_status_are_reported() -> None:
    from tests.integration.client_app import StreamController

    broken = await _api(_stream([b'{"n": "x"}\n'])).call(StreamController.ticks)
    with pytest.raises(ApiError, match="item 0"):
        [t async for t in broken]
    garbled = await _api(_stream([b"not json\n"])).call(StreamController.ticks)
    with pytest.raises(ApiError, match="not valid JSON"):
        [t async for t in garbled]
    with pytest.raises(ApiError) as caught:
        await _api(_stream([b'{"error":{"code":"nope","message":"m"}}'], status=500)).call(
            StreamController.ticks
        )
    assert caught.value.code == "nope"


async def test_closing_a_stream_early_releases_the_connection() -> None:
    from tests.integration.client_app import StreamController

    closed: list[bool] = []

    async def chunks() -> Any:
        yield b'{"n": 1}\n{"n": 2}\n'

    async def close() -> None:
        closed.append(True)

    raw = RawResponse(200, [("content-type", "application/x-ndjson")], aiter=chunks(), aclose=close)
    async with await _api(raw).call(StreamController.ticks) as stream:
        assert await stream.__anext__() == Tick(1)
    assert closed == [True]

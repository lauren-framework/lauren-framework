"""Binding handler arguments to the wire: what the client sends, never touching a server."""

from __future__ import annotations

import contextlib
import dataclasses
import datetime
import json
import uuid
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qsl

import pytest

from lauren import (
    BackgroundTasks,
    Header,
    Json,
    LaurenFactory,
    Query,
    Request,
    controller,
    get,
    module,
    post,
)
from lauren.client import ApiClient, ApiError, RawRequest
from lauren.serialization import StdlibJSONEncoder
from lauren.validation import ValidationFailed
from tests.integration.client_app import (
    Color,
    CreateUser,
    FileController,
    Filters,
    MiscController,
    Recorder,
    UserController,
    UserOut,
    build_app,
    reply,
)

APP = build_app()


def _client(*answers: Any, app: Any = APP, **options: Any) -> tuple[ApiClient, Recorder]:
    recorder = Recorder(*(answers or (reply(200, {}),)))
    return ApiClient(recorder, app=app, **options), recorder


async def _try(api: ApiClient, handler: Any, **params: Any) -> Any:
    """Call and ignore a decoding failure (the canned answer rarely fits the route)."""
    with contextlib.suppress(ApiError):
        return await api.call(handler, **params)


async def _sent(handler: Any, *answers: Any, app: Any = APP, **params: Any) -> RawRequest:
    """The request ``call`` built; the canned answer rarely fits the route, so decoding errors are ignored."""
    api, recorder = _client(*answers, app=app)
    await _try(api, handler, **params)
    return recorder.last


async def test_path_values_are_percent_encoded_per_segment() -> None:
    request = await _sent(
        MiscController.echo,
        name="a b/c%é",
        count=2,
        tags=[1],
        x_token="t",
    )
    assert request.path == "/misc/echo/a%20b%2Fc%25%C3%A9/2"
    assert request.method == "GET"


async def test_a_wildcard_path_keeps_its_separators_and_encodes_each_part() -> None:
    request = await _sent(FileController.tree, path="docs/a b/ü.txt")
    assert request.path == "/files/tree/docs/a%20b/%C3%BC.txt"


async def test_dot_segments_never_traverse() -> None:
    request = await _sent(FileController.tree, path="../etc")
    assert request.path == "/files/tree/%2E%2E/etc"


async def test_list_parameters_repeat_their_key() -> None:
    request = await _sent(UserController.list_users, dietary=["vegan", "halal,kosher"], limit=3)
    assert request.query == (("dietary", "vegan"), ("dietary", "halal,kosher"), ("limit", "3"))
    assert request.target == "/users?dietary=vegan&dietary=halal%2Ckosher&limit=3"


async def test_an_empty_list_and_none_are_left_out() -> None:
    request = await _sent(UserController.list_users, dietary=[], limit=None)
    assert request.query == ()


async def test_scalars_use_the_wire_text_the_server_parses() -> None:
    when = datetime.datetime(2020, 1, 2, 3, 4, 5)
    ident = uuid.UUID(int=9)
    request = await _sent(
        MiscController.echo,
        name="n",
        count=1,
        tags=[],
        x_token="t",
        flag=True,
        when=when,
        color=Color.BLUE,
        ident=ident,
    )
    assert dict(request.query) == {
        "flag": "true",
        "when": "2020-01-02T03:04:05",
        "color": "blue",
        "ident": str(ident),
    }


async def test_header_and_cookie_parameters_use_wire_names_and_a_cookie_header() -> None:
    request = await _sent(MiscController.echo, name="n", count=1, tags=[], x_token="abc", session="s1")
    assert request.header("x-token") == "abc"
    assert request.header("cookie") == "session=s1"


async def test_values_that_cannot_travel_intact_are_refused() -> None:
    api, recorder = _client()
    for bad in ("a;b", "a b", 'a"b', "é"):
        with pytest.raises(ValueError, match="Cookie header cannot carry"):
            await api.call(MiscController.echo, name="n", count=1, tags=[], x_token="t", session=bad)
    with pytest.raises(ValueError, match="control characters"):
        await api.call(MiscController.echo, name="n", count=1, tags=[], x_token="a\r\nb")
    assert recorder.requests == []


async def test_the_default_accept_is_json_and_a_caller_header_wins() -> None:
    api, recorder = _client()
    await _try(api, UserController.get_user, id=1)
    assert recorder.last.header("accept") == "application/json"
    await _try(
        api, UserController.get_user, id=1, headers={"Accept": "application/problem+json", "x-id": "7"}
    )
    assert recorder.last.header("accept") == "application/problem+json"
    assert recorder.last.header("x-id") == "7"


async def test_a_model_query_parameter_spreads_over_its_wire_fields() -> None:
    request = await _sent(UserController.search, filters=Filters(q="a b", tags=["x", "y"], limit=4))
    assert sorted(request.query) == [("limit", "4"), ("q", "a b"), ("tags", "x"), ("tags", "y")]
    from_dict = await _sent(UserController.search, filters={"q": "z"})
    assert from_dict.query == (("q", "z"),)


async def test_a_json_body_is_projected_onto_the_declared_type() -> None:
    @dataclass
    class Loud(CreateUser):
        password: str = "hunter2"

    request = await _sent(UserController.create, body=Loud(name="Ada", tags=["x"]))
    assert json.loads(request.body) == {"name": "Ada", "tags": ["x"]}
    assert request.header("content-type") == "application/json"


async def test_a_plain_dict_is_projected_when_it_fits_and_sent_as_given_when_it_does_not() -> None:
    fits = await _sent(UserController.create, body={"name": "Raw", "extra": 1})
    assert json.loads(fits.body) == {"name": "Raw"}
    odd = await _sent(UserController.create, body={"name": "x", "tags": 5})  # cannot be projected
    assert json.loads(odd.body) == {"name": "x", "tags": 5}


async def test_the_body_goes_through_the_apps_json_encoder() -> None:
    class Marked(StdlibJSONEncoder):
        def encode(self, value: Any) -> bytes:
            return b"MARK" + super().encode(value)

    app = build_app(json_encoder=Marked())
    request = await _sent(UserController.create, app=app, body=CreateUser(name="x"))
    assert request.body.startswith(b"MARK")


async def test_pydantic_bodies_use_their_aliases() -> None:
    pydantic = pytest.importorskip("pydantic")

    class Person(pydantic.BaseModel):
        user_name: str = pydantic.Field(alias="userName")

    @controller("/pp")
    class People:
        @post("/")
        async def make(self, body: Json[Person]) -> dict[str, str]:
            return {"name": body.user_name}

    @module(controllers=[People])
    class Root:
        pass

    request = await _sent(People.make, app=LaurenFactory.create(Root), body=Person(userName="bob"))
    assert json.loads(request.body) == {"userName": "bob"}


async def test_urlencoded_and_multipart_bodies() -> None:
    form = await _sent(FileController.signup, form={"email": "a@b.c", "interests": ["x", "y"]})
    assert form.header("content-type") == "application/x-www-form-urlencoded"
    assert parse_qsl(form.body.decode()) == [("email", "a@b.c"), ("interests", "x"), ("interests", "y")]
    model = await _sent(FileController.signup, form=dataclasses.replace(_signup(), age=5))
    assert ("age", "5") in parse_qsl(model.body.decode())

    upload = await _sent(
        FileController.upload, file=("a.txt", b"hello", "text/plain"), title="T", tags=["a", "b"]
    )
    assert upload.header("content-type").startswith("multipart/form-data; boundary=")  # type: ignore[union-attr]
    assert b'name="file"; filename="a.txt"' in upload.body and b"hello" in upload.body
    assert upload.body.count(b'name="tags"') == 2


def _signup() -> Any:
    from tests.integration.client_app import Signup

    return Signup(email="e@x.io")


async def test_raw_bytes_and_text_bodies() -> None:
    request = await _sent(FileController.raw, data=b"\x00\x01")
    assert request.body == b"\x00\x01"
    assert request.header("content-type") == "application/octet-stream"
    text = await _sent(FileController.raw, data="héllo")
    assert text.body == "héllo".encode()


async def test_special_sources_are_rejected_with_the_accepted_names() -> None:
    @controller("/sp")
    class Special:
        @get("/")
        async def read(self, request: Request, tasks: BackgroundTasks, q: Query[str] = "") -> None: ...

    @module(controllers=[Special])
    class Root:
        pass

    api, recorder = _client(app=LaurenFactory.create(Root))
    with pytest.raises(TypeError, match=r"'request' is filled by the server .* accepted: q"):
        await api.call(Special.read, request=object())
    with pytest.raises(TypeError, match=r"'tasks' is filled by the server"):
        await api.call(Special.read, tasks=object())
    assert recorder.requests == []


async def test_missing_and_unknown_parameters_fail_before_anything_is_sent() -> None:
    api, recorder = _client()
    with pytest.raises(TypeError, match="missing required parameter 'id'; accepted: id"):
        await api.call(UserController.get_user)
    with pytest.raises(TypeError, match="unknown parameter 'nope'; accepted: id"):
        await api.call(UserController.get_user, id=1, nope=2)
    with pytest.raises(TypeError, match="missing required parameter 'dietary'"):
        await api.call(UserController.list_users)
    with pytest.raises(TypeError, match="takes bytes"):
        await api.call(FileController.raw, data=5)
    with pytest.raises(TypeError, match="takes Filters or a mapping, got int"):
        await api.call(UserController.search, filters=3)
    with pytest.raises(TypeError, match="takes CreateUser or a mapping, got list"):
        await api.call(UserController.create, body=[1])
    assert recorder.requests == []


async def test_a_multi_route_handler_needs_route_and_the_choice_is_honoured() -> None:
    api, recorder = _client(reply(200, {"ok": "yes"}))
    with pytest.raises(LookupError, match="pass route=<name>"):
        await api.call(MiscController.twice)
    await api.call(MiscController.twice, route="misc.b")
    assert recorder.last.path == "/misc/b"
    await api.call(MiscController.twice, route=("GET", "/misc/a"))
    assert recorder.last.path == "/misc/a"


async def test_a_handler_that_is_not_a_route_is_a_lookup_error() -> None:
    api, _ = _client()
    with pytest.raises(LookupError, match="not a route handler"):
        await api.call(lambda: None)
    with pytest.raises(LookupError):
        await api.call("no.such.route")
    with pytest.raises(TypeError, match="route name"):
        await api.call(42)


async def test_bindings_are_resolved_once_per_handler() -> None:
    api, _ = _client()
    first = api.plan(UserController.get_user)
    assert api.plan(UserController.get_user) is first
    assert api.plan("users.show") is not first  # a different target resolves on its own


async def test_validate_params_stops_a_bad_value_on_the_client() -> None:
    api, recorder = _client(reply(200, []), validate_params=True)
    with pytest.raises(ValidationFailed) as caught:
        await api.call(UserController.list_users, dietary=["a"], limit=0)
    assert caught.value.issues[0].type == "greater_than_equal"
    with pytest.raises(ValidationFailed):
        await api.call(UserController.get_user, id="abc")
    assert recorder.requests == []
    lax, rec = _client(reply(200, []))
    await lax.call(UserController.list_users, dietary=["a"], limit=0)  # the server decides
    assert len(rec.requests) == 1


async def test_a_per_call_timeout_overrides_the_client_default() -> None:
    api, recorder = _client(timeout=5.0)
    await _try(api, UserController.get_user, id=1)
    assert recorder.last.timeout == 5.0
    await _try(api, UserController.get_user, id=1, timeout=0.5)
    assert recorder.last.timeout == 0.5


async def test_client_construction_needs_exactly_one_contract_source() -> None:
    with pytest.raises(TypeError, match="exactly one of"):
        ApiClient(Recorder())
    with pytest.raises(TypeError, match="exactly one of"):
        ApiClient(Recorder(), app=APP, contract={"contract_version": 1})


async def test_host_parameters_fill_the_host_header() -> None:
    from lauren import HostParam

    @controller("/h", host="{tenant}.example.com")
    class Tenants:
        @get("/")
        async def read(self, tenant: HostParam[str], hdr: Header[str] = "x") -> None: ...

    @module(controllers=[Tenants])
    class Root:
        pass

    request = await _sent(Tenants.read, app=LaurenFactory.create(Root), tenant="acme")
    assert request.header("host") == "acme.example.com"


def test_a_user_out_round_trip_helper_exists() -> None:
    assert UserOut(1, "a").id == 1

"""``MergePatch[Model]`` through an app: media types, 422s, OpenAPI, clients and startup errors."""

from __future__ import annotations

import dataclasses
import importlib
import inspect
import json
import typing
from pathlib import Path
from typing import Annotated, Any

import pytest

pytest.importorskip("pydantic")
import pydantic

import lauren._typing.forwardref as forwardref
from lauren import (
    ContentConfig,
    Json,
    LaurenFactory,
    MergePatch,
    MsgpackCodec,
    StartupError,
    UnresolvableParameterError,
    controller,
    get,
    module,
    on_message,
    patch,
    ws_controller,
)
from lauren.client import ApiClient, generate_python_client
from lauren.testing import TestClient
from lauren.validation import Alias, Ge

MERGE = {"content-type": "application/merge-patch+json"}


@dataclasses.dataclass
class Address:
    city: str
    zip: str | None = None


@dataclasses.dataclass
class User:
    name: str
    age: Annotated[int, Ge(0)] = 18
    home: Annotated[Address | None, Alias("homeAddress")] = None
    past: list[Address] = dataclasses.field(default_factory=list)


class Doc(pydantic.BaseModel):
    title: str
    size: int = 0


def _create(*controllers: type, **options: Any) -> Any:
    @module(controllers=list(controllers))
    class App:
        pass

    return LaurenFactory.create(App, **options)


@controller("/users")
class Users:
    @patch("/one", max_body_size=200)
    async def one(self, changes: MergePatch[User]) -> dict:
        user = changes.apply(User("Ada", 36, Address("Turin", "1")))
        return {
            "user": dataclasses.asdict(user),
            "set": sorted(changes.fields_set),
            "removed": sorted(changes.fields_removed),
        }

    @patch("/doc", consumes=["application/merge-patch+json"])
    async def doc(self, changes: MergePatch[Doc]) -> Doc:
        return changes.apply(Doc(title="t", size=1))

    @patch("/maybe")
    async def maybe(self, changes: MergePatch[User] | None = None) -> dict:
        return {"given": changes is not None}

    @get("/one")
    async def show(self) -> User:
        return User("Ada")


@pytest.fixture(scope="module")
def client() -> TestClient:
    return TestClient(_create(Users, openapi_url="/openapi.json"))


def _send(client: TestClient, body: Any, headers: dict[str, str] = MERGE, path: str = "/users/one") -> Any:
    content = body if isinstance(body, bytes) else json.dumps(body).encode()
    return client.patch(path, content=content, headers=headers)


@pytest.mark.parametrize("media", ["application/merge-patch+json", "application/json; charset=utf-8"])
def test_the_handler_applies_the_patch(client: TestClient, media: str) -> None:
    response = _send(client, {"age": None, "homeAddress": {"zip": None}}, {"content-type": media})
    assert response.status_code == 200
    assert response.json() == {
        "user": {"name": "Ada", "age": 18, "home": {"city": "Turin", "zip": None}, "past": []},
        "set": ["age", "home"],
        "removed": ["age"],
    }


@pytest.mark.parametrize(
    "headers", [{"content-type": "application/json-patch+json"}, {"content-type": "text/plain"}, {}]
)
def test_other_media_types_are_415_with_accept_patch(client: TestClient, headers: dict[str, str]) -> None:
    response = _send(client, {}, headers)
    assert response.status_code == 415
    assert response.headers["accept-patch"] == "application/merge-patch+json, application/json"


def test_consumes_narrows_the_accepted_types(client: TestClient) -> None:
    assert _send(client, {"size": 2}, path="/users/doc").json() == {"title": "t", "size": 2}
    refused = _send(client, {"size": 2}, {"content-type": "application/json"}, "/users/doc")
    assert refused.status_code == 415
    assert refused.headers["accept-patch"] == "application/merge-patch+json"


@pytest.mark.parametrize(
    ("body", "loc", "kind"),
    [
        ({"name": None}, ["body", "name"], "missing"),
        ({"age": -1}, ["body", "age"], "greater_than_equal"),
        ({"homeAddress": {"city": 5}}, ["body", "homeAddress", "city"], "string_type"),
        ({"past": [{"zip": "1"}]}, ["body", "past", 0, "city"], "missing"),
        ([{"op": "add"}], ["body"], "dict_type"),
        (None, ["body"], "dict_type"),
        (b"{", ["body"], "json_invalid"),
        (b"", ["body"], "missing"),
    ],
)
def test_failures_are_the_normal_422(client: TestClient, body: Any, loc: list[Any], kind: str) -> None:
    response = _send(client, body)
    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] in ("extractor_error", "extractor_field_error")
    assert error["detail"]["field"] == "changes"
    assert [(issue["loc"], issue["type"]) for issue in error["detail"]["issues"]] == [(loc, kind)]


def test_a_non_object_patch_names_the_model(client: TestClient) -> None:
    assert "merge patch for User must be a JSON object" in _send(client, [1]).json()["error"]["message"]


def test_nesting_and_size_are_bounded(client: TestClient) -> None:
    deep = b'{"a":' * 65 + b"1" + b"}" * 65
    app = TestClient(_create(_Roomy))
    response = _send(app, deep, path="/roomy")
    assert response.status_code == 422 and "deeper than 64" in response.text
    very_deep = b'{"a":' * 50_000 + b"1" + b"}" * 50_000
    assert _send(app, very_deep, path="/roomy").status_code == 422
    assert _send(client, {"name": "x" * 300}).status_code == 413


@controller("/roomy")
class _Roomy:
    @patch("/")
    async def one(self, changes: MergePatch[User]) -> dict:
        return {}


def test_an_optional_patch_may_be_absent(client: TestClient) -> None:
    assert client.patch("/users/maybe").json() == {"given": False}
    assert _send(client, {}, path="/users/maybe").json() == {"given": True}


def test_malformed_body_status_and_other_codecs() -> None:
    pytest.importorskip("msgspec")  # MsgpackCodec
    content = ContentConfig(malformed_body_status=400, codecs=[MsgpackCodec()])
    app = TestClient(_create(Users, content=content))
    assert _send(app, b"{").status_code == 400
    assert _send(app, b"\x80", {"content-type": "application/msgpack"}).status_code == 415


def test_requests_do_no_reflection(monkeypatch: pytest.MonkeyPatch, client: TestClient) -> None:
    _send(client, {})

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("reflection on the request path")

    for owner, name in [
        (typing, "get_type_hints"),
        (inspect, "signature"),
        (forwardref, "resolve_type_hints"),
        (dataclasses, "fields"),
    ]:
        monkeypatch.setattr(owner, name, forbidden)
    assert _send(client, {"size": 2}, path="/users/doc").status_code == 200
    assert _send(client, {"homeAddress": {"city": 5}}).status_code == 422


# -- startup -----------------------------------------------------------------


def test_startup_refuses_what_cannot_be_patched() -> None:
    @controller("/x")
    class Bad:
        @patch("/")
        async def one(self, changes: MergePatch[list[User]]) -> dict:
            return {}

    with pytest.raises(UnresolvableParameterError, match="MergePatch takes one model class") as info:
        _create(Bad)
    assert info.value.detail["reason"] == "unsupported_type" and info.value.detail["param"] == "changes"


def test_startup_refuses_a_media_type_that_is_not_json() -> None:
    pytest.importorskip("msgspec")  # MsgpackCodec

    @controller("/y")
    class NotJson:
        @patch("/", consumes=["application/msgpack"])
        async def one(self, changes: MergePatch[User]) -> dict:
            return {}

    with pytest.raises(StartupError) as failed:
        _create(NotJson, content=ContentConfig(codecs=[MsgpackCodec()]))
    assert failed.value.detail["reason"] == "invalid_merge_patch_consumes"


def test_a_websocket_handler_cannot_take_a_patch() -> None:
    @ws_controller("/ws")
    class Gateway:
        @on_message("edit")
        async def edit(self, changes: MergePatch[User]) -> None: ...

    with pytest.raises(UnresolvableParameterError, match="HTTP request body"):
        _create(Gateway)


# -- documents and clients ----------------------------------------------------


def test_openapi_describes_the_patch(client: TestClient) -> None:
    document = client.get("/openapi.json").json()
    operation = document["paths"]["/users/one"]["patch"]
    content = operation["requestBody"]["content"]
    ref = {"schema": {"$ref": "#/components/schemas/UserPatch"}}
    assert content == {"application/merge-patch+json": ref, "application/json": ref}
    assert {"413", "415", "422"} <= operation["responses"].keys()
    assert list(document["paths"]["/users/doc"]["patch"]["requestBody"]["content"]) == [
        "application/merge-patch+json"
    ]

    schemas = document["components"]["schemas"]
    body = schemas["UserPatch"]
    assert "required" not in body and body["properties"].keys() == {"name", "age", "homeAddress", "past"}
    assert body["properties"]["name"] == {"type": ["string", "null"]}
    assert body["properties"]["age"] == {"type": ["integer", "null"], "minimum": 0}
    assert body["properties"]["homeAddress"] == {
        "anyOf": [{"$ref": "#/components/schemas/AddressPatch"}, {"type": "null"}]
    }
    # An array is replaced whole, so its items are complete objects.
    assert body["properties"]["past"]["anyOf"][0]["items"] == {"$ref": "#/components/schemas/Address"}
    assert "required" not in schemas["AddressPatch"] and schemas["Address"]["required"] == ["city"]
    # The model's own schema, which the GET route returns, is untouched.
    assert schemas["User"]["required"] == ["name"]
    doc = schemas.get("Doc") or schemas["Doc-Output"]  # pydantic 2.0 tells the two directions apart
    assert doc["properties"]["size"]["type"] == "integer"
    assert "default" not in json.dumps(schemas["DocPatch"])


def test_the_documented_schema_accepts_partial_documents(client: TestClient) -> None:
    jsonschema = pytest.importorskip("jsonschema")
    document = client.get("/openapi.json").json()
    schema = {
        "$ref": "#/components/schemas/UserPatch",
        "components": document["components"],
    }
    check = jsonschema.Draft202012Validator(schema)
    assert check.is_valid({}) and check.is_valid({"name": None, "homeAddress": {"zip": None}})
    assert not check.is_valid({"past": [{"zip": "1"}]}) and not check.is_valid({"age": "x"})


async def test_the_typed_client_sends_the_document_as_it_is() -> None:
    async with ApiClient.in_process(_create(Users)) as api:
        result = await api.call(Users.one, changes={"age": None, "homeAddress": {"zip": None}})
        assert result["user"]["age"] == 18 and result["user"]["home"] == {"city": "Turin", "zip": None}
        assert (await api.call(Users.doc, changes={"size": 9})) == Doc(title="t", size=9)


@pytest.mark.parametrize("models", ["dataclass", "pydantic"])
async def test_a_generated_client_keeps_nulls_and_sets_the_media_type(
    models: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    httpx = pytest.importorskip("httpx")
    app = _create(Users, openapi_url="/openapi.json")
    package = f"merge_patch_client_{models}"
    generated = generate_python_client(app, package=package, client_name="Users", models=models)
    generated.write(tmp_path / package)
    monkeypatch.syspath_prepend(str(tmp_path))
    importlib.invalidate_caches()
    loaded = importlib.import_module(package)
    http = httpx.AsyncClient(transport=httpx.ASGITransport(app=app))
    async with loaded.AsyncUsersClient("http://testserver", client=http) as api:
        result = await api.one(body={"age": None})
        assert result["removed"] == ["age"]
        assert (await api.doc(body={"size": 3})).size == 3  # this route takes merge-patch+json only


@controller("/mixed")
class Mixed:
    @patch("/")
    async def replace(self, body: Json[User]) -> dict:
        return {"name": body.name}


def test_json_bodies_are_unchanged() -> None:
    app = TestClient(_create(Mixed))
    assert _send(app, {"name": "x"}, path="/mixed").json() == {"name": "x"}
    assert _send(app, {"name": "x"}, {}, "/mixed").status_code == 200

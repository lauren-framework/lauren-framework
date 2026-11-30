"""The generated Python client: it compiles, type-checks under ``mypy --strict``, calls the app and detects drift."""

from __future__ import annotations

import copy
import datetime
import importlib
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

import pytest

from lauren import OpenAPIConfig
from lauren.client import (
    ClientDrift,
    GeneratedClient,
    generate_python_client,
    lauren_extensions,
)
from lauren.testing import lifespan
from tests.integration.client_app import Color, build_app

httpx = pytest.importorskip("httpx")

_counter = iter(range(10_000))


def _unique(prefix: str) -> str:
    return f"{prefix}_{next(_counter)}"


def _load(generated: GeneratedClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Write the package and import it fresh."""
    generated.write(tmp_path / generated.package)
    monkeypatch.syspath_prepend(str(tmp_path))
    importlib.invalidate_caches()
    return importlib.import_module(generated.package)


def _mypy(directory: Path, package: str) -> str:
    result = subprocess.run(
        [sys.executable, "-m", "mypy", "--strict", "--no-incremental", "--cache-dir", os.devnull, package],
        cwd=directory,
        capture_output=True,
        check=False,
    )
    return (result.stdout + result.stderr).decode("utf-8", errors="replace")


@pytest.fixture(scope="module")
def document() -> dict[str, Any]:
    return build_app(openapi=OpenAPIConfig(transformers=[lauren_extensions])).openapi()


# -- the vendor extensions ------------------------------------------------------------------------


def test_the_extension_tags_operations_with_route_name_and_controller(document: dict[str, Any]) -> None:
    show = document["paths"]["/users/{id}"]["get"]
    assert show["x-lauren-route-name"] == "users.show"
    assert show["x-lauren-controller"] == "UserController"
    assert show["responses"]["404"]["x-lauren-error-codes"] == ["user_not_found"]
    assert document["paths"]["/misc/b"]["get"]["x-lauren-route-name"] == "misc.b"
    assert "x-lauren-route-name" not in document["paths"]["/misc/a"]["get"]  # an ambiguous derived name


def test_imperative_routes_carry_no_controller_name() -> None:
    from lauren import Lauren

    api = Lauren(openapi=OpenAPIConfig(transformers=[lauren_extensions]))

    @api.get("/ping", name="ping")
    async def ping() -> dict[str, int]:
        return {"n": 1}

    api._compile_now()
    operation = api.openapi()["paths"]["/ping"]["get"]
    assert operation["x-lauren-route-name"] == "ping" and "x-lauren-controller" not in operation


# -- generation ------------------------------------------------------------------------------------


def test_the_package_layout_and_manifest(document: dict[str, Any]) -> None:
    generated = generate_python_client(document, package="users_client", source_label="main:app")
    assert set(generated.files) == {
        "__init__.py",
        "_runtime.py",
        "client.py",
        "errors.py",
        "models.py",
        "py.typed",
        ".lauren-client.json",
    }
    manifest = json.loads(generated.files[".lauren-client.json"])
    assert manifest["contract_sha256"] == generated.contract_sha256
    assert manifest["source"] == "main:app" and manifest["generator_version"]
    assert "UserController_get_user" in manifest["operations"] and "UserOut" in manifest["schemas"]
    assert "class UsersClient" in generated.files["client.py"]
    assert "class AsyncUsersClient" in generated.files["client.py"]
    assert "class UserNotFoundError(ApiError)" in generated.files["errors.py"]


def test_generation_is_deterministic_and_the_hash_follows_the_document(document: dict[str, Any]) -> None:
    first = generate_python_client(copy.deepcopy(document), package="c")
    second = generate_python_client(copy.deepcopy(document), package="c")
    assert first.files == second.files and first.contract_sha256 == second.contract_sha256
    changed = copy.deepcopy(document)
    changed["info"]["title"] = "other"
    assert generate_python_client(changed, package="c").contract_sha256 != first.contract_sha256


def test_an_app_is_accepted_directly() -> None:
    generated = generate_python_client(build_app(), package="from_app")
    assert "get_user" in generated.files["client.py"]


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"package": "not-a-name"}, "valid Python identifier"),
        ({"package": "class"}, "valid Python identifier"),
        ({"package": "ok", "models": "attrs"}, "models must be"),
    ],
)
def test_bad_arguments_are_rejected(document: dict[str, Any], kwargs: dict[str, Any], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        generate_python_client(document, **kwargs)


def test_a_non_openapi_input_is_rejected() -> None:
    with pytest.raises(ValueError, match="OpenAPI 3"):
        generate_python_client({"swagger": "2.0"})
    with pytest.raises(TypeError, match="OpenAPI document"):
        generate_python_client(object())


# -- the generated code runs ------------------------------------------------------------------------


@pytest.mark.parametrize("style", ["dataclass", "pydantic"])
async def test_the_generated_async_client_calls_the_app(
    style: str, document: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if style == "pydantic":
        pytest.importorskip("pydantic")
    package = _unique(f"users_{style}")
    module = _load(
        generate_python_client(document, package=package, models=style, client_name="Users"),
        tmp_path,
        monkeypatch,
    )
    models = importlib.import_module(f"{package}.models")
    app = build_app()
    async with lifespan(app):
        http = httpx.AsyncClient(transport=httpx.ASGITransport(app=app))
        async with module.AsyncUsersClient("http://testserver", client=http) as api:
            user = await api.get_user(id=3)
            assert (user.id, user.name, user.joined) == (3, "user-3", datetime.date(2020, 1, 2))
            created = await api.create(body=models.CreateUser(name="Ada", tags=["x"]), x_trace="t")
            assert created.name == "Ada"
            assert [u.name for u in await api.list_users(dietary=["a,b", "c"], limit=2)] == ["a,b", "c"]
            assert await api.search(q="a b", tags=["x", "y"], limit=2) == {
                "q": "a b",
                "tags": ["x", "y"],
                "limit": 2,
            }
            removed = await api.remove(id=1)
            assert removed is None
            assert await api.text() == "hello" and await api.blob() == b"\x00\x01blob"
            echoed = await api.echo(
                name="n",
                count=2,
                tags=[1, 2],
                x_token="t",
                flag=True,
                when=datetime.datetime(2020, 1, 1, 1, 2, 3),
                color=models.Color.BLUE,
                ident=uuid.UUID(int=5),
            )
            assert echoed["color"] == "blue" and echoed["tags"] == [1, 2] and echoed["flag"] is True
            assert await api.signup(email="a@b.c", age=3, interests=["x"]) == {
                "email": "a@b.c",
                "age": 3,
                "interests": ["x"],
            }
            assert (await api.upload(file=("a.txt", b"hello", "text/plain"), title="T", tags=["a"]))[
                "size"
            ] == 5
            assert (await api.raw(data=b"abc"))["size"] == 3
            assert [t.n async for t in api.ticks(count=3)] == [0, 1, 2]
            events = [e async for e in api.events(count=2)]
            assert [(e.event, e.data) for e in events] == [("greeting", "hello-0"), ("greeting", "hello-1")]
            upsert = await api.upsert(id=2, body=models.CreateUser(name="B"))
            assert upsert.id == 2
        await http.aclose()


async def test_generated_errors_are_typed_by_code(
    document: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    package = _unique("users_errors")
    module = _load(
        generate_python_client(document, package=package, client_name="Users"), tmp_path, monkeypatch
    )
    errors = importlib.import_module(f"{package}.errors")
    app = build_app()
    async with lifespan(app):
        http = httpx.AsyncClient(transport=httpx.ASGITransport(app=app))
        async with module.AsyncUsersClient("http://testserver", client=http) as api:
            with pytest.raises(errors.UserNotFoundError) as missing:
                await api.get_user(id=999)
            assert (missing.value.status, missing.value.code, missing.value.detail) == (
                404,
                "user_not_found",
                {"id": 999},
            )
            with pytest.raises(errors.ConflictError):
                await api.conflict(id=1)
            with pytest.raises(errors.ValidationError) as invalid:
                await api.list_users(dietary=["a"], limit=0)
            (issue,) = invalid.value.issues
            assert issue.loc == ("query", "limit") and issue.type == "greater_than_equal"
            with pytest.raises(errors.ApiError) as unmapped:
                await api.quota()  # quota_exceeded is not declared with @raises: a plain ApiError
            assert type(unmapped.value) is errors.ApiError and unmapped.value.code == "quota_exceeded"
            assert issubclass(errors.UserNotFoundError, errors.ApiError)
        await http.aclose()


async def test_generated_errors_read_problem_details(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = build_app(error_format="rfc9457", openapi=OpenAPIConfig(transformers=[lauren_extensions]))
    package = _unique("users_problem")
    module = _load(generate_python_client(app, package=package, client_name="Users"), tmp_path, monkeypatch)
    errors = importlib.import_module(f"{package}.errors")
    async with lifespan(app):
        http = httpx.AsyncClient(transport=httpx.ASGITransport(app=app))
        async with module.AsyncUsersClient("http://testserver", client=http) as api:
            with pytest.raises(errors.UserNotFoundError) as missing:
                await api.get_user(id=999)
            assert missing.value.detail == {"id": 999}
            with pytest.raises(errors.ValidationError) as invalid:
                await api.list_users(dietary=["a"], limit=0)
            assert invalid.value.issues
        await http.aclose()


def test_the_sync_client_works_on_mock_transport(
    document: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    package = _unique("users_sync")
    module = _load(
        generate_python_client(document, package=package, client_name="Users"), tmp_path, monkeypatch
    )
    seen: list[Any] = []

    def handler(request: Any) -> Any:
        seen.append(request)
        if request.url.path == "/users/1":
            return httpx.Response(200, json={"id": 1, "name": "x"})
        if request.url.path == "/streams/ticks":
            return httpx.Response(
                200, content=b'{"n": 1}\n\n{"n": 2}\n', headers={"content-type": "application/x-ndjson"}
            )
        return httpx.Response(204)

    with module.UsersClient(
        "http://svc/", client=httpx.Client(transport=httpx.MockTransport(handler))
    ) as api:
        assert api.get_user(id=1).name == "x"
        assert [t.n for t in api.ticks()] == [1, 2]
        removed = api.remove(id=9)
        assert removed is None
    assert str(seen[0].url) == "http://svc/users/1"
    assert seen[0].headers["accept"] == "application/json"


@pytest.mark.parametrize("style", ["dataclass", "pydantic"])
def test_the_generated_package_passes_mypy_strict(
    style: str, document: dict[str, Any], tmp_path: Path
) -> None:
    pytest.importorskip("mypy")
    if style == "pydantic":
        pytest.importorskip("pydantic")
    generated = generate_python_client(document, package="typed_client", models=style)
    generated.write(tmp_path / "typed_client")
    report = _mypy(tmp_path, "typed_client")
    assert "Success: no issues found" in report, report


# -- a hand-written document: every schema shape --------------------------------------------------------


SHAPES: dict[str, Any] = {
    "openapi": "3.1.0",
    "info": {"title": "Zoo", "version": "1"},
    "paths": {
        "/pets/{pet-id}": {
            "parameters": [{"name": "pet-id", "in": "path", "required": True, "schema": {"type": "integer"}}],
            "get": {
                "operationId": "PetController_get_pet",
                "x-lauren-controller": "PetController",
                "parameters": [
                    {"name": "class", "in": "query", "schema": {"type": "string"}},
                    {"name": "X-Request-Id", "in": "header", "schema": {"type": "string", "format": "uuid"}},
                ],
                "responses": {
                    "200": {
                        "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Pet"}}}
                    },
                    "404": {
                        "content": {"application/json": {}},
                        "x-lauren-error-codes": ["pet-not-found", "gone"],
                    },
                },
            },
            "delete": {"responses": {"204": {"description": "gone"}}},
        },
        "/pets": {
            "post": {
                "operationId": "PetController_create",
                "requestBody": {
                    "required": True,
                    "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Pet"}}},
                },
                "responses": {
                    "201": {
                        "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Pet"}}}
                    },
                    "202": {
                        "content": {
                            "application/json": {
                                "schema": {"type": "array", "items": {"$ref": "#/components/schemas/Pet"}}
                            }
                        }
                    },
                },
            },
            "get": {
                "operationId": "PetController_list",
                "responses": {
                    "200": {
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "additionalProperties": {"$ref": "#/components/schemas/Pet"},
                                }
                            }
                        }
                    }
                },
            },
        },
        "/shapes": {
            "get": {
                "operationId": "PetController_shapes",
                "responses": {
                    "200": {
                        "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Shape"}}}
                    }
                },
            }
        },
    },
    "components": {
        "schemas": {
            "Kind": {"enum": ["dog", "cat", "3d", "class"], "type": "string"},
            "Level": {"enum": [1, 2], "type": "integer"},
            "Owner": {
                "type": "object",
                "properties": {"name": {"type": "string"}},
                "required": ["name"],
            },
            "Pet": {
                "type": "object",
                "description": 'Says "hi"',
                "properties": {
                    "kind": {"$ref": "#/components/schemas/Kind"},
                    "level": {"$ref": "#/components/schemas/Level", "default": 1},
                    "born": {"type": "string", "format": "date"},
                    "seen": {"type": ["string", "null"], "format": "date-time"},
                    "tags": {"type": "array", "items": {"type": "string"}, "default": []},
                    "weights": {"type": "object", "additionalProperties": {"type": "number"}},
                    "owner": {"anyOf": [{"$ref": "#/components/schemas/Owner"}, {"type": "null"}]},
                    "nick": {"type": ["string", "null"], "default": "rex"},
                    "grid": {"type": "array", "items": {"type": "array", "items": {"type": "integer"}}},
                    "mode": {"enum": ["a", "b"]},
                    "code": {"const": "x"},
                    "id": {"type": "string", "format": "uuid"},
                    "price": {"type": "string", "format": "decimal"},
                    "class": {"type": "string"},
                    "anything": {},
                },
                "required": ["kind", "born", "class"],
            },
            "Circle": {"type": "object", "properties": {"r": {"type": "number"}}, "required": ["r"]},
            "Square": {"type": "object", "properties": {"side": {"type": "integer"}}, "required": ["side"]},
            "Shape": {
                "oneOf": [{"$ref": "#/components/schemas/Circle"}, {"$ref": "#/components/schemas/Square"}]
            },
            "LaurenErrorEnvelope": {"type": "object"},
        }
    },
}


def test_every_schema_shape_round_trips_through_the_generated_models(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    package = _unique("zoo")
    module = _load(generate_python_client(SHAPES, package=package), tmp_path, monkeypatch)
    models = importlib.import_module(f"{package}.models")
    assert not hasattr(models, "LaurenErrorEnvelope")
    wire = {
        "kind": "3d",
        "level": 2,
        "born": "2020-02-03",
        "seen": "2021-01-02T03:04:05",
        "tags": ["a"],
        "weights": {"x": 1.5},
        "owner": {"name": "Ada"},
        "nick": None,
        "grid": [[1, 2], [3]],
        "mode": "a",
        "code": "x",
        "id": str(uuid.UUID(int=1)),
        "price": "9.50",
        "class": "mammal",
        "anything": [1, "z"],
    }
    pet = models.Pet.from_json(wire)
    assert pet.kind is models.Kind.V_3D and pet.level is models.Level.V_2
    assert pet.born == datetime.date(2020, 2, 3) and pet.seen == datetime.datetime(2021, 1, 2, 3, 4, 5)
    assert pet.owner == models.Owner(name="Ada") and pet.nick is None and pet.class_ == "mammal"
    assert pet.to_json()["kind"] == "3d" and pet.to_json()["owner"] == {"name": "Ada"}
    assert pet.to_json()["class"] == "mammal" and pet.to_json()["seen"] == "2021-01-02T03:04:05"
    minimal = models.Pet.from_json({"kind": "dog", "born": "2020-01-01", "class": "x"})
    assert minimal.tags == [] and minimal.nick == "rex" and minimal.seen is None
    assert set(minimal.to_json()) >= {"kind", "born", "class", "tags", "nick", "level"}
    assert "seen" not in minimal.to_json()  # an unset optional field is not sent as null
    assert module.__all__ and "PetNotFoundError" in module.__all__


def test_operations_of_the_hand_written_document(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    package = _unique("zoo_ops")
    module = _load(generate_python_client(SHAPES, package=package, client_name="Zoo"), tmp_path, monkeypatch)
    errors = importlib.import_module(f"{package}.errors")
    models = importlib.import_module(f"{package}.models")
    seen: list[Any] = []

    def handler(request: Any) -> Any:
        seen.append(request)
        pet = {"kind": "dog", "born": "2020-01-01", "class": "c"}
        if request.method == "GET" and request.url.path == "/pets/9":
            return httpx.Response(200, json=pet)
        if request.method == "GET" and request.url.path == "/pets/404":
            return httpx.Response(
                404, json={"error": {"code": "pet-not-found", "message": "nope", "detail": {}}}
            )
        if request.method == "POST":
            return httpx.Response(201 if request.headers.get("x-mode") != "list" else 202, json=pet)
        if request.url.path == "/pets":
            return httpx.Response(200, json={"rex": pet})
        if request.url.path == "/shapes":
            return httpx.Response(200, json={"side": 3})
        return httpx.Response(204)

    with module.ZooClient("http://zoo", client=httpx.Client(transport=httpx.MockTransport(handler))) as zoo:
        pet = zoo.get_pet(pet_id=9, class_="mammal", x_request_id=uuid.UUID(int=4))
        assert isinstance(pet, models.Pet)
        query = seen[0].url.params
        assert query["class"] == "mammal" and seen[0].headers["x-request-id"] == str(uuid.UUID(int=4))
        with pytest.raises(errors.PetNotFoundError):
            zoo.get_pet(pet_id=404)
        created = zoo.create(body=pet)
        assert isinstance(created, models.Pet)
        assert list(zoo.list()) == ["rex"]
        assert zoo.shapes() == models.Square(side=3)  # oneOf: Circle needs "r", so Square matches
        assert zoo.delete_pets_pet_id(pet_id=1) is None  # no operationId: named from method and path
    assert module.__name__ == package


def test_a_document_without_operation_ids_or_responses_still_generates() -> None:
    doc = {
        "openapi": "3.0.3",
        "info": {"title": "T", "version": "1"},
        "paths": {
            "/a": {"parameters": [{"name": "q", "in": "query", "schema": {"type": "string"}}], "get": {}},
            "/b": {
                "post": {
                    "requestBody": {
                        "content": {
                            "application/octet-stream": {"schema": {"type": "string", "format": "binary"}}
                        }
                    },
                    "responses": {"200": {"content": {"text/plain": {"schema": {"type": "string"}}}}},
                }
            },
        },
    }
    generated = generate_python_client(doc, package="bare")
    compile(generated.files["client.py"], "client.py", "exec")
    assert "def get_a(" in generated.files["client.py"] and "def post_b(" in generated.files["client.py"]


# -- drift -------------------------------------------------------------------------------------------


def test_drift_detection(document: dict[str, Any], tmp_path: Path) -> None:
    generated = generate_python_client(document, package="drift_client")
    target = tmp_path / "drift_client"
    generated.write(target)
    assert generated.check(target) == ClientDrift(stale=False) and generated.check(target).ok
    assert generated.check(target).summary() == "up to date"

    # the contract grows an operation and changes a schema
    newer = copy.deepcopy(document)
    newer["paths"]["/ping"] = {
        "get": {"operationId": "Ping_ping", "responses": {"200": {"description": "ok"}}}
    }
    newer["components"]["schemas"]["UserOut"]["properties"]["email"] = {"type": "string"}
    del newer["paths"]["/users/{id}"]["delete"]
    fresh = generate_python_client(newer, package="drift_client")
    drift = fresh.check(target)
    assert not drift.ok and drift.stale
    assert drift.operations_added == ("Ping_ping",)
    assert drift.operations_removed == ("UserController_remove",)
    assert "UserOut" in drift.schemas_changed
    assert {"client.py", "models.py", ".lauren-client.json"} <= set(drift.changed)
    text = drift.summary()
    assert "stale" in text and "operations added: Ping_ping" in text and "schemas changed" in text

    (target / "client.py").unlink()
    (target / "stray.py").write_text("x = 1\n", encoding="utf-8")
    again = generated.check(target)
    assert again.missing == ("client.py",) and again.extra == ("stray.py",)
    assert generated.check(tmp_path / "nowhere").stale


def test_a_corrupt_manifest_still_reports_drift(document: dict[str, Any], tmp_path: Path) -> None:
    generated = generate_python_client(document, package="c")
    generated.write(tmp_path)
    (tmp_path / ".lauren-client.json").write_text("{not json", encoding="utf-8")
    drift = generated.check(tmp_path)
    assert drift.stale and ".lauren-client.json" in drift.changed


def test_the_runtime_helpers_are_importable_standalone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    package = _unique("rt")
    _load(generate_python_client(SHAPES, package=package), tmp_path, monkeypatch)
    rt = importlib.import_module(f"{package}._runtime")
    assert rt.wire(Color.RED) == "red" and rt.text(True) == "true" and rt.text(None) == "None"
    assert rt.pairs([("a", [1, None, 2]), ("b", None), ("c", False)]).multi_items() == [
        ("a", "1"),
        ("a", "2"),
        ("c", "false"),
    ]
    assert rt.header_values({"a": [1, 2], "b": None, "c": True}) == {"a": "1,2", "c": "true"}
    assert rt.expand("/x/{a}/{b}", {"a": "p/q", "b": 3}) == "/x/p%2Fq/3"
    assert rt.union("5", [int, lambda v: v + "!"]) == 5
    assert rt.union({"a": 1}, [lambda v: v["b"], lambda v: v["a"]]) == 1
    with pytest.raises(ValueError, match="matches none"):
        rt.union(1, [lambda v: v["x"]])
    with pytest.raises(TypeError, match="cannot encode"):
        rt.wire(object())
    parser = rt.SseParser()
    assert [parser.feed(line) for line in ("data: 1", "")][1].data == "1"
    assert parser.feed(": only a comment") is None and parser.flush() is None

"""The code generator on a hand-written document: every request and response shape, both model styles."""

from __future__ import annotations

import datetime
import importlib
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from lauren.client import generate_python_client

httpx = pytest.importorskip("httpx")

_counter = iter(range(10_000))


def _ref(name: str) -> dict[str, str]:
    return {"$ref": f"#/components/schemas/{name}"}


def _json(schema: Any) -> dict[str, Any]:
    return {"application/json": {"schema": schema}}


DOC: dict[str, Any] = {
    "openapi": "3.1.0",
    "info": {"title": "Shapes", "version": "1"},
    "paths": {
        "/items/{item_id}": {
            "parameters": [
                {"name": "item_id", "in": "path", "required": True, "schema": {"type": "integer"}}
            ],
            "get": {
                "operationId": "Items_get",
                "summary": 'Get "one" item',
                "parameters": [
                    {
                        "name": "item_id",
                        "in": "path",
                        "required": True,
                        "schema": {"type": "integer", "minimum": 1},
                    },
                    {"name": "include", "in": "query", "schema": {"type": "array", "items": _ref("Kind")}},
                    {"name": "since", "in": "query", "schema": {"type": "string", "format": "date-time"}},
                    {"name": "X-Trace", "in": "header", "schema": {"type": ["string", "null"]}},
                    {"name": "sid", "in": "cookie", "schema": {"type": "string"}},
                    {"name": "ignored", "in": "formData", "schema": {"type": "string"}},
                ],
                "responses": {
                    "200": {"content": _json(_ref("Item"))},
                    "2XX": {"description": "ignored"},
                    "404": {"x-lauren-error-codes": ["item_missing"], "content": _json({})},
                    "default": {"description": "ignored"},
                },
            },
        },
        "/items": {
            "post": {
                "operationId": "Items_create",
                "requestBody": {"content": _json(_ref("Item"))},
                "responses": {
                    "201": {"content": _json(_ref("Item"))},
                    "200": {"content": _json(_ref("Item"))},
                },
            }
        },
        "/items/bulk": {
            "put": {
                "operationId": "Items_bulk",
                "requestBody": {"required": True, "content": _json({"type": "array", "items": _ref("Item")})},
                "responses": {
                    "200": {"content": _json({"type": "object", "additionalProperties": _ref("Item")})},
                    "202": {"content": _json(_ref("Pile"))},
                },
            }
        },
        "/upload": {
            "post": {
                "operationId": "Files_upload",
                "requestBody": {
                    "required": True,
                    "content": {
                        "multipart/form-data": {
                            "schema": {
                                "type": "object",
                                "properties": {
                                    "file": {
                                        "type": "string",
                                        "contentMediaType": "application/octet-stream",
                                    },
                                    "files": {
                                        "type": "array",
                                        "items": {
                                            "type": "string",
                                            "contentMediaType": "application/octet-stream",
                                        },
                                    },
                                    "caption": {"type": "string"},
                                    "tags": {
                                        "anyOf": [
                                            {"type": "array", "items": {"type": "string"}},
                                            {"type": "null"},
                                        ]
                                    },
                                },
                                "required": ["file"],
                            }
                        }
                    },
                },
                "responses": {"200": {"content": _json({"type": "object", "additionalProperties": True})}},
            }
        },
        "/signup": {
            "post": {
                "operationId": "Files_signup",
                "requestBody": {
                    "content": {
                        "application/x-www-form-urlencoded": {"schema": _ref("Signup")},
                        "multipart/form-data": {"schema": _ref("Signup")},
                    }
                },
                "responses": {"200": {"content": _json({"type": "object"})}},
            }
        },
        "/blob": {
            "post": {
                "operationId": "Files_blob",
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/octet-stream": {
                            "schema": {"type": "string", "contentMediaType": "application/octet-stream"}
                        }
                    },
                },
                "responses": {
                    "200": {
                        "content": {
                            "application/octet-stream": {
                                "schema": {"type": "string", "contentMediaType": "application/octet-stream"}
                            }
                        }
                    }
                },
            }
        },
        "/note": {
            "get": {
                "operationId": "Files_note",
                "responses": {"200": {"content": {"text/plain": {"schema": {"type": "string"}}}}},
            },
            "post": {
                "operationId": "Files_note_post",
                "requestBody": {"content": {"text/plain": {"schema": {"type": "string"}}}},
                "responses": {"204": {"description": "ok"}},
            },
        },
        "/ticks": {
            "get": {
                "operationId": "Streams_ticks",
                "x-streaming": True,
                "responses": {
                    "200": {
                        "content": {
                            "text/event-stream": {"schema": _ref("Item")},
                            "application/x-ndjson": {"schema": _ref("Item")},
                        }
                    }
                },
            }
        },
        "/events": {
            "get": {
                "operationId": "Streams_events",
                "responses": {"200": {"content": {"text/event-stream": {"schema": {"type": "string"}}}}},
            }
        },
        "/maybe": {
            "get": {
                "operationId": "Misc_maybe",
                "responses": {
                    "200": {"content": _json({"anyOf": [_ref("Item"), {"type": "null"}]})},
                    "204": {"description": "nothing"},
                },
            }
        },
        "/none": {"delete": {"operationId": "Misc_none", "responses": {"204": {}}}},
        "/any": {"get": {"operationId": "Misc_any", "responses": {"200": {"content": _json({})}}}},
        "/count": {
            "get": {
                "operationId": "Misc_count",
                "responses": {
                    "200": {"content": _json({"type": "integer"})},
                    "201": {"content": _json({"type": "string"})},
                },
            }
        },
    },
    "components": {
        "schemas": {
            "Kind": {"enum": ["a", "b"], "type": "string"},
            "Level": {"enum": [1, 2, None], "description": "Levels"},
            "Item": {
                "type": "object",
                "properties": {
                    "id": {"type": "integer"},
                    "kind": {**_ref("Kind"), "default": "b"},
                    "level": _ref("Level"),
                    "labels": {"type": "array", "items": {"type": "string"}, "default": ["x"]},
                    "meta": {"type": "object", "additionalProperties": {"type": "integer"}, "default": {}},
                    "owner": {"anyOf": [_ref("Owner"), {"type": "null"}]},
                    "created": {"type": "string", "format": "date-time", "default": "2020-01-01T00:00:00"},
                    "score": {"type": "number", "default": 1.5},
                    "ok": {"type": "boolean"},
                    "blob": {"type": "string", "contentMediaType": "application/octet-stream"},
                    "mixed": {"oneOf": [{"type": "integer"}, {"type": "string"}]},
                    "pair": {"type": ["integer", "string"]},
                    "nothing": {"type": "null"},
                    "pinned": {"const": 3},
                    "choice": {"enum": ["p", "q"]},
                    "merged": {"allOf": [_ref("Owner")]},
                    "several": {"allOf": [_ref("Owner"), {"type": "object"}]},
                    "gone": _ref("Missing"),
                    "again": _ref("Loop"),
                    "user-name": {"type": "string"},
                    "user_name": {"type": "string"},
                    "None": {"type": "string"},
                    "class": {"type": "string", "default": "z"},
                },
                "required": ["id", "level"],
            },
            "Owner": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]},
            "Signup": {
                "type": "object",
                "properties": {
                    "email": {"type": "string"},
                    "age": {"type": "integer"},
                    "agree": {"type": "boolean"},
                    "avatar": {"type": "string", "contentMediaType": "application/octet-stream"},
                },
                "required": ["email"],
            },
            "Pile": {"type": "array", "items": _ref("Item")},
            "Loop": {"type": "array", "items": _ref("Loop")},
            "Empty": {"type": "object", "properties": {}},
            "Tree": {
                "type": "object",
                "properties": {"children": {"type": "array", "items": _ref("Tree")}},
            },
            "Plain": {"type": "string"},
            "LaurenValidationIssue": {"type": "object"},
        }
    },
}


def _load(style: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Any, Any, Any]:
    package = f"shapes_{style}_{next(_counter)}"
    generated = generate_python_client(DOC, package=package, models=style, client_name="Shapes")
    generated.write(tmp_path / package)
    monkeypatch.syspath_prepend(str(tmp_path))
    importlib.invalidate_caches()
    return (
        importlib.import_module(package),
        importlib.import_module(f"{package}.models"),
        importlib.import_module(f"{package}.errors"),
    )


@pytest.fixture(params=["dataclass", "pydantic"])
def style(request: pytest.FixtureRequest) -> str:
    if request.param == "pydantic":
        pytest.importorskip("pydantic")
    return str(request.param)


def test_every_shape_generates_importable_code(
    style: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module, models, errors = _load(style, tmp_path, monkeypatch)
    assert {"Kind", "Level", "Item", "Owner", "Signup", "Tree"} <= set(models.__all__)
    assert "Lauren" not in "".join(models.__all__)
    assert errors.ERRORS_BY_CODE["item_missing"].__name__ == "ItemMissingError"
    assert hasattr(module, "ShapesClient") and hasattr(module, "AsyncShapesClient")
    assert models.Level.V_1.value == 1 and models.Level(2) is models.Level.V_2
    names = [name for name in dir(module.ShapesClient) if not name.startswith("_")]
    assert {
        "get",
        "create",
        "bulk",
        "upload",
        "signup",
        "blob",
        "note",
        "note_post",
        "ticks",
        "events",
        "maybe",
        "none",
        "any",
        "count",
    } <= set(names)


def test_requests_and_responses_of_every_shape(
    style: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module, models, errors = _load(style, tmp_path, monkeypatch)
    seen: list[Any] = []
    item = {"id": 1, "level": 2, "kind": "a"}

    def handler(request: Any) -> Any:
        seen.append(request)
        path = request.url.path
        if path == "/items/404":
            return httpx.Response(
                404, json={"error": {"code": "item_missing", "message": "m", "detail": {"id": 404}}}
            )
        if path.startswith("/items/") and path != "/items/bulk":
            return httpx.Response(200, json=item)
        if path == "/items" and request.method == "POST":
            return httpx.Response(201, json=item)
        if path == "/items/bulk":
            return httpx.Response(200, json={"a": item})
        if path in ("/upload", "/signup"):
            return httpx.Response(200, json={"seen": request.headers["content-type"].split(";")[0]})
        if path == "/blob":
            return httpx.Response(
                200, content=request.content[::-1], headers={"content-type": "application/octet-stream"}
            )
        if path == "/note" and request.method == "GET":
            return httpx.Response(200, text="plain", headers={"content-type": "text/plain"})
        if path == "/ticks":
            return httpx.Response(
                200,
                content=json.dumps(item).encode() + b"\n\n",
                headers={"content-type": "application/x-ndjson"},
            )
        if path == "/events":
            return httpx.Response(
                200, content=b"event: e\ndata: 1\n\ndata: 2", headers={"content-type": "text/event-stream"}
            )
        if path == "/maybe":
            return httpx.Response(200, json=item)
        if path == "/count":
            return httpx.Response(200, json=7)
        if path == "/any":
            return httpx.Response(200, json=[1, "x"])
        return httpx.Response(204)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    with module.ShapesClient("http://shapes", client=client, headers={"x-default": "d"}) as api:
        got = api.get(
            item_id=3,
            include=[models.Kind.A, models.Kind.B],
            since=datetime.datetime(2020, 1, 2),
            x_trace="t",
            sid="s",
        )
        assert got.id == 1
        request = seen[0]
        assert (
            request.url.params.get_list("include") == ["a", "b"]
            and request.url.params["since"] == "2020-01-02T00:00:00"
        )
        assert (
            request.headers["x-trace"] == "t"
            and request.headers["x-default"] == "d"
            and request.headers["cookie"] == "sid=s"
        )
        with pytest.raises(errors.ApiError) as missing:
            api.get(item_id=404)
        assert missing.value.code == "item_missing" and type(missing.value).__name__ == "ItemMissingError"
        assert api.create().id == 1  # the optional body is left out
        assert seen[-1].content == b""
        created = api.create(body=got)
        assert created.id == 1 and json.loads(seen[-1].content)["id"] == 1
        bulk = api.bulk(body=[got])
        assert list(bulk) == ["a"]
        assert api.upload(file=b"xyz", files=[b"1", ("n.bin", b"2")], caption="c", tags=None) == {
            "seen": "multipart/form-data"
        }
        assert api.signup(email="e@x.y", age=3, agree=True) == {"seen": "application/x-www-form-urlencoded"}
        assert api.blob(data=b"abc") == b"cba"
        assert api.note() == "plain"
        assert api.note_post(body="text") is None
        assert seen[-1].content == b"text" and seen[-1].headers["content-type"] == "text/plain"
        assert [t.id for t in api.ticks()] == [1]
        assert [(e.event, e.data) for e in api.events()] == [("e", "1"), (None, "2")]
        assert api.maybe().id == 1
        assert api.none() is None
        assert api.any() == [1, "x"]
        assert api.count() == 7


async def test_the_async_client_streams_and_decodes(
    style: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module, models, errors = _load(style, tmp_path, monkeypatch)

    def handler(request: Any) -> Any:
        if request.url.path == "/ticks":
            return httpx.Response(
                200, content=b'{"id": 5, "level": 1}\n', headers={"content-type": "application/x-ndjson"}
            )
        if request.url.path == "/events":
            return httpx.Response(200, content=b"data: a\n\n", headers={"content-type": "text/event-stream"})
        return httpx.Response(500, json={"error": {"code": "boom", "message": "bad", "detail": {}}})

    async with module.AsyncShapesClient(
        "http://shapes", client=httpx.AsyncClient(transport=httpx.MockTransport(handler))
    ) as api:
        assert [t.id async for t in api.ticks()] == [5]
        assert [e.data async for e in api.events()] == ["a"]
        with pytest.raises(errors.ApiError, match="boom"):
            await api.get(item_id=1)
    failing = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                500, json={"error": {"code": "boom", "message": "bad", "detail": {}}}
            )
        )
    )
    async with module.AsyncShapesClient("http://shapes", client=failing) as down:
        with pytest.raises(errors.ApiError, match="boom"):
            async for _ in down.events():
                pass


def test_models_round_trip_their_defaults(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, models, _ = _load("dataclass", tmp_path, monkeypatch)
    item = models.Item.from_json({"id": 1, "level": 2})
    assert item.kind is models.Kind.B and item.labels == ["x"] and item.meta == {} and item.score == 1.5
    assert item.created == datetime.datetime(2020, 1, 1) and item.class_ == "z" and item.owner is None
    wire = models.Item.from_json(
        {
            "id": 2,
            "level": 1,
            "owner": {"name": "o"},
            "mixed": "s",
            "pair": 3,
            "blob": "raw",
            "kind": "a",
            "labels": ["l"],
        }
    ).to_json()
    assert (
        wire["owner"] == {"name": "o"}
        and wire["kind"] == "a"
        and wire["labels"] == ["l"]
        and wire["level"] == 1
    )
    tree = models.Tree.from_json({"children": [{"children": []}]})
    assert tree.children is not None and tree.children[0].children == [] and models.Tree().to_json() == {}


@pytest.mark.parametrize("model_style", ["dataclass", "pydantic"])
def test_the_shapes_package_passes_mypy_strict(model_style: str, tmp_path: Path) -> None:
    pytest.importorskip("mypy")
    if model_style == "pydantic":
        pytest.importorskip("pydantic")
    generated = generate_python_client(DOC, package="shapes_typed", models=model_style, client_name="Shapes")
    generated.write(tmp_path / "shapes_typed")
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "mypy",
            "--strict",
            "--no-incremental",
            "--cache-dir",
            os.devnull,
            "shapes_typed",
        ],
        cwd=tmp_path,
        capture_output=True,
        check=False,
    )
    report = (result.stdout + result.stderr).decode("utf-8", errors="replace")
    assert "Success: no issues found" in report, report

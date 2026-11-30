"""The code generator on unusual documents: name collisions, loose schemas and odd bodies."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from lauren.client import generate_python_client

pytest.importorskip("httpx")


def _ref(name: str) -> dict[str, str]:
    return {"$ref": f"#/components/schemas/{name}"}


def _json(schema: Any) -> dict[str, Any]:
    return {"application/json": {"schema": schema}}


EDGE_DOC: dict[str, Any] = {
    "openapi": "3.1.0",
    "info": {"title": "Edges", "version": "1"},
    "paths": {
        "/a": {
            "get": {
                "operationId": "Alpha_list",
                "responses": {"200": {"content": _json(_ref("user_out"))}, "301": {"description": "moved"}},
            }
        },
        "/b": {
            "get": {
                "operationId": "Beta_list",
                "responses": {"200": {"content": _json(_ref("UserOut"))}},
            }
        },
        "/c": {
            "get": {
                "operationId": "alpha_list",
                "parameters": [
                    {"name": "a-b", "in": "query", "schema": {"type": "string"}},
                    {"name": "a_b", "in": "query", "schema": {"type": "string"}},
                    {"name": "free", "in": "query", "schema": {"title": "anything"}},
                ],
                "responses": {"200": {"content": _json({"anyOf": [{"type": "null"}]})}},
            }
        },
        "/form": {
            "post": {
                "operationId": "form_post",
                "requestBody": {
                    "content": {
                        "application/x-www-form-urlencoded": {
                            "schema": {
                                "type": "object",
                                "properties": {
                                    "x-y": {"type": "string"},
                                    "x_y": {"type": "string"},
                                    "tags": {
                                        "anyOf": [
                                            {"type": "array", "items": {"type": "string"}},
                                            {"type": "null"},
                                        ]
                                    },
                                    "plain": {"anyOf": [{"type": "string"}, {"type": "null"}]},
                                },
                            }
                        }
                    }
                },
                "responses": {"204": {"description": "ok"}},
            }
        },
        "/text": {
            "post": {
                "operationId": "text_post",
                "requestBody": {"content": {"text/plain": {"schema": {"type": "object"}}}},
                "responses": {"204": {"description": "ok"}},
            }
        },
        "/empty": {
            "post": {
                "operationId": "empty_post",
                "requestBody": {"required": True, "content": {}},
                "responses": {"204": {"description": "ok"}},
            }
        },
    },
    "components": {
        "schemas": {
            "user_out": {"type": "object", "properties": {"id": {"type": "integer"}}},
            "UserOut": {"type": "object", "properties": {"name": {"type": "string"}}},
        }
    },
}


@pytest.mark.parametrize("models", ["dataclass", "pydantic"])
def test_name_collisions_and_loose_schemas_still_generate_valid_python(models: str, tmp_path: Path) -> None:
    if models == "pydantic":
        pytest.importorskip("pydantic")
    generated = generate_python_client(EDGE_DOC, package="edges", models=models, client_name="Edges")
    generated.write(tmp_path / "edges")
    sources = {path.name: path.read_text(encoding="utf-8") for path in (tmp_path / "edges").glob("*.py")}
    for name, source in sources.items():
        compile(source, name, "exec")
    client = sources["client.py"]
    assert "def alpha_list(" in client and "def beta_list(" in client and "def alpha_list_2(" in client
    assert "a_b: " in client and "a_b_: " in client  # the two query names no longer collide
    assert "x_y: " in client and "x_y_: " in client
    models_source = sources["models.py"]
    assert "class UserOut" in models_source and "class UserOut_" in models_source

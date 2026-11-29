"""Validate AsyncAPI documents against the vendored AsyncAPI 3.0.0 JSON Schema.

``asyncapi-3.0.0.schema.json`` is the official schema (spec-json-schemas, 3.0.0)
and ``asyncapi-ws-channel-binding-0.1.0.schema.json`` the WebSocket channel
binding it references. The other bindings and extensions the schema points at
are stubbed permissively: nothing here emits them.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

HERE = Path(__file__).parent
SCHEMA = HERE / "asyncapi-3.0.0.schema.json"
WS_BINDING = HERE / "asyncapi-ws-channel-binding-0.1.0.schema.json"


def asyncapi_errors(document: dict[str, Any]) -> list[str]:
    """Return every violation of the AsyncAPI 3.0.0 schema, as ``path: message`` strings."""
    jsonschema = pytest.importorskip("jsonschema")
    referencing = pytest.importorskip("referencing")
    from referencing.jsonschema import DRAFT7

    schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
    binding = json.loads(WS_BINDING.read_text(encoding="utf-8"))

    def retrieve(uri: str) -> Any:
        if uri == binding["$id"]:
            return referencing.Resource.from_contents(binding, default_specification=DRAFT7)
        if uri.startswith(("http://asyncapi.com/bindings/", "http://asyncapi.com/extensions/")):
            return referencing.Resource.from_contents({}, default_specification=DRAFT7)
        raise LookupError(uri)

    registry = referencing.Registry(retrieve=retrieve).with_resource(
        schema["$id"], referencing.Resource.from_contents(schema, default_specification=DRAFT7)
    )
    validator = jsonschema.Draft7Validator(schema, registry=registry)
    return [
        f"{'/'.join(map(str, error.absolute_path))}: {error.message[:300]}"
        for error in sorted(validator.iter_errors(document), key=lambda error: list(error.absolute_path))
    ]

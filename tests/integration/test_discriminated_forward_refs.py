"""Integration: a ``Discriminated`` union whose classes refer to the union itself.

While such a union is being built, the annotations of its classes that name it cannot be evaluated. Its tags have to be
right all the same, for every kind of class and wherever the union is used.
"""

import importlib
import importlib.util
import itertools
import os
import pathlib
import subprocess
import sys
from collections.abc import Iterator
from typing import Any

import pytest

import lauren
from lauren import Json, LaurenFactory, Stream, controller, get, module, post
from lauren.testing import TestClient, WsTestClient
from lauren.validation import ValidationPolicy
from lauren.websockets import WebSocket, on_message, ws_controller

IMPORTS = """
from dataclasses import dataclass
from typing import Annotated, Literal, Optional, TypedDict, Union
from lauren import Discriminated
"""

#: How each kind of class is written; ``{ref}`` is the annotation that leads back to the union.
CLASSES = {
    "dataclass": """
@dataclass
class {name}:
    kind: Literal["{tag}"]
    child: {ref} = None
""",
    "typeddict": """
class {name}(TypedDict, total=False):
    kind: Literal["{tag}"]
    child: {ref}
""",
    "struct": """
import msgspec
class {name}(msgspec.Struct, tag_field="kind", tag="{tag}"):
    child: {ref} = None
""",
    "pydantic": """
import pydantic
class {name}(pydantic.BaseModel):
    kind: Literal["{tag}"]
    child: {ref} = None
""",
}
UNION = 'Discriminated[Union[Leaf, Branch], "kind"]'
REFS = {"named": "Optional[Tree]", "inline": f"Optional[{UNION}]"}
#: ``future``: all annotations are strings; ``quoted``: only the reference is one; ``plain``: none (Python 3.14).
STYLES = ["future", "quoted", *(["plain"] if sys.version_info >= (3, 14) else [])]

KINDS = [
    "dataclass",
    "typeddict",
    pytest.param(
        "struct", marks=pytest.mark.skipif(not importlib.util.find_spec("msgspec"), reason="needs msgspec")
    ),
    pytest.param(
        "pydantic",
        marks=pytest.mark.skipif(not importlib.util.find_spec("pydantic"), reason="needs pydantic"),
    ),
]
POLICIES = ["legacy", "warn", "enforce"]

GOOD = {"kind": "branch", "child": {"kind": "leaf", "child": None}}
UNKNOWN = {"kind": "tree"}
UNKNOWN_CHILD = {"kind": "branch", "child": {"kind": "tree"}}


def _source(kind: str, ref: str, style: str) -> str:
    annotation = REFS[ref] if style != "quoted" else repr(REFS[ref])
    future = "from __future__ import annotations\n" if style == "future" else ""
    classes = "".join(
        CLASSES[kind].format(name=name, tag=tag, ref=annotation)
        for name, tag in (("Leaf", "leaf"), ("Branch", "branch"))
    )
    # A module may well have a global with the name of a tag.
    return f"{future}{IMPORTS}\nimport json as leaf\n{classes}\nTree = {UNION}\n"


def _import(directory: pathlib.Path, source: str) -> Any:
    """Import ``source`` as a module, first in a process of its own: an import that never ends must not hang the tests."""
    name = f"discriminated_models_{abs(hash((str(directory), source)))}"
    (directory / f"{name}.py").write_text(source)
    root = pathlib.Path(lauren.__file__).parents[1]
    path = os.pathsep.join([str(directory), str(root), *filter(None, sys.path)])
    subprocess.run(
        [sys.executable, "-c", f"import {name}"],
        env={**os.environ, "PYTHONPATH": path},
        timeout=60,
        check=True,
    )
    sys.path.insert(0, str(directory))
    try:
        return importlib.import_module(name)
    finally:
        sys.path.remove(str(directory))


_loaded: dict[tuple[str, str, str], Any] = {}


@pytest.fixture(params=itertools.product(REFS, STYLES), ids="-".join)
def spelling(request: pytest.FixtureRequest) -> tuple[str, str]:
    return request.param


@pytest.fixture
def tree(kind: str, spelling: tuple[str, str], tmp_path_factory: pytest.TempPathFactory) -> Any:
    key = (kind, *spelling)
    if key not in _loaded:
        _loaded[key] = _import(tmp_path_factory.mktemp("models"), _source(*key))
    return _loaded[key].Tree


def _app(union: Any, policy: str) -> Any:
    @controller("/")
    class Trees:
        @post("/body")
        async def body(self, body: Json[union]) -> dict:
            return {"type": type(body).__name__}

        @post("/stream")
        async def stream(self, items: Stream[union]) -> dict:
            return {"types": [type(item).__name__ async for item in items]}

        @get("/filter", response_model=union, response_validation="filter")
        async def filtered(self) -> Any:
            return {**GOOD, "child": {**GOOD["child"], "secret": 1}, "secret": 1}

        @get("/strict", response_model=union, response_validation="strict")
        async def strict(self) -> Any:
            return GOOD

        @get("/broken", response_model=union, response_validation="filter")
        async def broken(self) -> Any:
            return UNKNOWN_CHILD

    @ws_controller("/ws")
    class Gateway:
        @on_message("tree")
        async def tree(self, ws: WebSocket, message: Json[union]) -> None:
            await ws.send_json({"type": type(message).__name__})

    @module(controllers=[Trees, Gateway])
    class App: ...

    return LaurenFactory.create(
        App, validation=ValidationPolicy(stdlib_models=policy), openapi_url="/openapi.json"
    )


@pytest.mark.parametrize("kind", KINDS)
def test_the_tags_are_the_literal_values(tree: Any) -> None:
    marker = tree.__metadata__[0]
    assert {tag: cls.__name__ for tag, cls in marker.mapping.items()} == {"leaf": "Leaf", "branch": "Branch"}


@pytest.mark.parametrize("policy", POLICIES)
@pytest.mark.parametrize("kind", KINDS)
def test_bodies_and_streams(kind: str, tree: Any, policy: str) -> None:
    client = TestClient(_app(tree, policy))
    name = "dict" if kind == "typeddict" else "Branch"

    assert client.post("/body", json=GOOD).json() == {"type": name}
    refused = client.post("/body", json=UNKNOWN)
    assert refused.status_code == 422
    assert "ForwardRef" not in refused.text
    assert "'leaf'" in refused.text

    assert client.post("/stream", json=GOOD).json() == {"types": [name]}
    assert client.post("/stream", json=UNKNOWN).status_code == 422
    if policy == "enforce" or kind in ("struct", "pydantic"):
        assert client.post("/body", json=UNKNOWN_CHILD).status_code == 422
        assert client.post("/stream", json=UNKNOWN_CHILD).status_code == 422


@pytest.mark.parametrize("policy", POLICIES)
@pytest.mark.parametrize("kind", KINDS)
def test_responses(tree: Any, policy: str) -> None:
    client = TestClient(_app(tree, policy))
    assert client.get("/filter").json() == GOOD
    assert client.get("/strict").json() == GOOD
    assert client.get("/broken").status_code == 500


def _mappings(schema: Any) -> Iterator[dict[str, str]]:
    if isinstance(schema, dict):
        if "discriminator" in schema:
            # Pydantic 2.0 has separate schemas for input.
            yield {tag: ref.removesuffix("-Input") for tag, ref in schema["discriminator"]["mapping"].items()}
        schema = list(schema.values())
    if isinstance(schema, list):
        for part in schema:
            yield from _mappings(part)


@pytest.mark.parametrize("kind", KINDS)
def test_the_openapi_document(tree: Any) -> None:
    document = TestClient(_app(tree, "enforce")).get("/openapi.json").json()
    schema = document["paths"]["/body"]["post"]["requestBody"]["content"]["application/json"]["schema"]
    mapping = {"leaf": "#/components/schemas/Leaf", "branch": "#/components/schemas/Branch"}
    assert next(_mappings(schema)) == mapping
    assert list(_mappings(document["components"])) in ([], [mapping] * 2)  # Pydantic lists the classes only


@pytest.mark.parametrize("policy", POLICIES)
@pytest.mark.parametrize("kind", KINDS)
async def test_websocket_messages(kind: str, tree: Any, policy: str) -> None:
    async with WsTestClient(_app(tree, policy)).connect("/ws") as ws:
        await ws.send_json({"event": "tree", "data": GOOD})
        assert await ws.receive_json() == {"type": "dict" if kind == "typeddict" else "Branch"}
        await ws.send_json({"event": "tree", "data": UNKNOWN})
        assert "'leaf'" in str(await ws.receive_json())


def test_a_tag_inherited_from_another_module(tmp_path: pathlib.Path) -> None:
    """The annotation is evaluated with the names of the module it is written in."""
    (tmp_path / "discriminated_bases.py").write_text(
        "from __future__ import annotations\n"
        "import typing as t\n"
        "from dataclasses import dataclass\n"
        'LeafTag = t.Literal["leaf"]\n'
        "class DictBase(t.TypedDict):\n    kind: t.Required[LeafTag]\n"
        "@dataclass\nclass ClassBase:\n    kind: t.Annotated[LeafTag, 'doc']\n"
    )
    source = (
        "from __future__ import annotations\n"
        "from discriminated_bases import ClassBase, DictBase\n"
        "from lauren import Discriminated\n"
        "class DictLeaf(DictBase):\n    child: DictTree\n"
        "class ClassLeaf(ClassBase):\n    child: ClassTree\n"
        'DictTree = Discriminated[DictLeaf, "kind"]\n'
        'ClassTree = Discriminated[ClassLeaf, "kind"]\n'
    )
    models = _import(tmp_path, source)
    assert models.DictTree.__metadata__[0].mapping == {"leaf": models.DictLeaf}
    assert models.ClassTree.__metadata__[0].mapping == {"leaf": models.ClassLeaf}

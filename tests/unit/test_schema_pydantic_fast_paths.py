"""What ``lauren`` skips in Pydantic's JSON Schema generator must not change the result."""

from __future__ import annotations

from datetime import date

import pytest

pydantic = pytest.importorskip("pydantic")

from lauren.validation import TypeCompiler  # noqa: E402


class Label(str):
    """Not a plain ``str``: left to Pydantic."""


class Leaf(pydantic.BaseModel):
    text: str = "a"
    number: int = 3
    flag: bool = False
    nothing: str | None = None


class Tree(pydantic.BaseModel):
    names: list[str] = []
    filled: list[int] = [1, 2]
    table: dict[str, int] = {}
    ratio: float = 0.5
    day: date = date(2026, 1, 2)
    label: str = Label("x")
    leaf: Leaf = Leaf()
    parent: Tree | None = None


Tree.model_rebuild()


def test_defaults_and_references_are_the_ones_pydantic_writes():
    theirs = Tree.model_json_schema()
    ours = TypeCompiler().compile(Tree).json_schema()
    assert ours["$defs"] == theirs["$defs"]
    assert ours["$ref"] == "#/$defs/Tree"


def test_an_empty_default_is_not_shared_with_the_model():
    schema = TypeCompiler().compile(Tree).json_schema()
    schema["$defs"]["Tree"]["properties"]["names"]["default"].append("changed")
    assert Tree().names == []


def test_pydantic_does_not_look_for_shorter_definition_names(monkeypatch):
    json_schema = pytest.importorskip("pydantic.json_schema")
    remapping = getattr(json_schema, "_DefinitionsRemapping", None)
    if remapping is None:
        pytest.skip("this pydantic remaps differently")

    def fail(*args, **kwargs):
        raise AssertionError("copies every definition, several times")

    monkeypatch.setattr(remapping, "from_prioritized_choices", staticmethod(fail))
    assert "Leaf" in TypeCompiler().compile(Tree).json_schema()["$defs"]

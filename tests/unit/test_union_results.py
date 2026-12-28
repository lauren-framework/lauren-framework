"""What a refused member of a union did to its parts must not show in the result of the accepted one."""

from __future__ import annotations

import dataclasses
from typing import Any, NamedTuple, TypedDict, Union

import pytest

from lauren._schema import _nodes
from lauren._schema._contract import build_projector
from lauren._schema._nodes import ModelNode
from lauren.validation import TypeCompiler, ValidationFailed


@dataclasses.dataclass
class Leaf:
    tags: list[str]


@dataclasses.dataclass
class First:
    leaf: Leaf | list[str]

    def __post_init__(self) -> None:
        self.leaf.tags.append("first")
        raise ValueError("refused")


@dataclasses.dataclass
class Second:
    leaf: Leaf | list[str]


@dataclasses.dataclass
class Tree:
    tags: list[str]
    child: Tree | None = None


@dataclasses.dataclass
class FirstTree:
    leaf: Tree

    def __post_init__(self) -> None:
        self.leaf.child.tags.append("first")
        raise ValueError("refused")


@dataclasses.dataclass
class SecondTree:
    leaf: Tree


class FirstTuple(NamedTuple("FirstTuple", [("leaf", Union[Leaf, list[str]])])):
    def __new__(cls, leaf: Any) -> Any:
        leaf.tags.append("first")
        raise ValueError("refused")


@dataclasses.dataclass
class Outer:
    """Accepts what it changes, and is then refused for another field."""

    leaf: Inner | None
    number: int


@dataclasses.dataclass
class Inner:
    leaf: Leaf | list[str]

    def __post_init__(self) -> None:
        self.leaf.tags.append("inner")


@dataclasses.dataclass
class Other:
    leaf: Inner | Leaf


def validate(tp: Any, value: Any) -> Any:
    return TypeCompiler().compile(tp).validate(value)


def test_a_refused_model_leaves_no_trace() -> None:
    body = {"leaf": {"tags": ["t"]}}
    assert validate(First | Second, body) == Second(Leaf(["t"]))
    assert validate(Union[FirstTuple, Second], body) == Second(Leaf(["t"]))
    assert validate(list[First | Second], [body, body]) == [Second(Leaf(["t"]))] * 2
    assert body == {"leaf": {"tags": ["t"]}}


def test_nor_does_it_below_recursive_models_without_a_union() -> None:
    body = {"leaf": {"tags": ["t"], "child": {"tags": ["u"], "child": None}}}
    assert validate(FirstTree | SecondTree, body) == SecondTree(Tree(["t"], Tree(["u"])))


def test_an_accepted_part_is_built_once_for_its_place() -> None:
    body = {"leaf": {"leaf": {"tags": ["t"]}}, "number": "x"}
    assert validate(Outer | Other, body).leaf.leaf.tags == ["t", "inner"]


def test_an_object_that_stands_in_two_places_gives_two_results() -> None:
    leaf = {"tags": ["t"]}
    first, second = validate(list[Leaf | Second], [leaf, leaf])
    assert first == second and first is not second and first.tags is not second.tags
    nested = {"leaf": leaf}
    first, second = validate(list[Leaf | Second], [nested, nested])
    assert first == second and first.leaf is not second.leaf


@dataclasses.dataclass
class No:
    child: No | Yes | None = None
    items: list[No | Yes] = dataclasses.field(default_factory=list)

    def __post_init__(self) -> None:
        raise ValueError("refused")


@dataclasses.dataclass
class Yes:
    child: No | Yes | None = None
    items: list[No | Yes] = dataclasses.field(default_factory=list)


def chain(depth: int, bottom: int = 0) -> dict[str, Any]:
    body: dict[str, Any] = {"items": [{"items": [{"items": []}]} for _ in range(bottom)]}
    for _ in range(depth):
        body = {"child": body}
    return body


def test_building_results_anew_does_not_double_either(monkeypatch: pytest.MonkeyPatch) -> None:
    count = [0]
    collect = ModelNode._collect

    def counted(self: ModelNode, value: Any) -> dict[str, Any]:
        count[0] += 1
        return collect(self, value)

    monkeypatch.setattr(ModelNode, "_collect", counted)
    assert type(validate(No | Yes, chain(13))) is Yes  # 2 ** 14 without a memory
    assert count[0] < 5 * 13**2


def test_only_a_value_that_never_got_through_is_refused() -> None:
    assert type(validate(No | Yes, chain(6, bottom=1000))) is Yes
    assert type(validate(No | Yes, chain(40))) is Yes
    with pytest.raises(ValidationFailed) as failed:
        validate(No | Yes, chain(40, bottom=1000))
    assert [(i.loc, i.type, i.msg) for i in failed.value.issues] == [
        ((), "value_error", "the value is nested too deeply")
    ]
    with pytest.raises(ValidationFailed) as failed:
        validate(list[No | Yes], [chain(1), chain(40, bottom=1000)])
    assert [i.loc for i in failed.value.issues] == [(1,)]
    assert _nodes.VERDICTS.get() is None


class XA(TypedDict):
    child: Union[XA, XB, Any]
    a: int


class XB(TypedDict):
    child: Union[XA, XB, Any]
    b: int


def test_a_response_union_with_any_is_filtered_once_per_level() -> None:
    reads = [0]

    class Counted(dict[str, Any]):
        def __getitem__(self, key: str) -> Any:
            reads[0] += 1
            return super().__getitem__(key)

        def get(self, key: str, default: Any = None) -> Any:
            reads[0] += 1
            return super().get(key, default)

    def value(depth: int) -> Any:
        body: Any = {"other": [[1]]}
        for _ in range(depth):
            body = Counted(child=body)  # neither ``a`` nor ``b``: only ``Any`` takes it
        body["a"] = 1
        return body

    project = build_projector(TypeCompiler().compile(XA).node, strict=False, limit=50)
    assert project(value(13)) == value(13)
    reads[0] = 0
    project(value(13))
    assert 13 <= reads[0] < 40 * 13

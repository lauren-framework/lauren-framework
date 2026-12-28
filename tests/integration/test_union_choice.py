"""Which member of a union of models a value becomes: the one Pydantic's smart mode picks, on every transport."""

from __future__ import annotations

import dataclasses
import sys
from typing import Any, Optional, TypedDict, Union

import pytest

import lauren.streaming
from lauren._schema._compiler import LAX
from lauren.validation import TypeCompiler, ValidationPolicy

from .test_nested_model_bodies import REFUSED, _body, _frame, _item

TRANSPORTS = pytest.mark.parametrize("transport", [_body, _item, _frame])


def _pydantic(name: str, fields: dict[str, Any], **config: Any) -> Any:
    pydantic = pytest.importorskip("pydantic")
    fields = {key: value if isinstance(value, tuple) else (value, ...) for key, value in fields.items()}
    return pydantic.create_model(name, __config__=pydantic.ConfigDict(**config), **fields)


def _struct(name: str, fields: dict[str, Any]) -> Any:
    msgspec = pytest.importorskip("msgspec")
    return msgspec.defstruct(name, [(k, *v) if isinstance(v, tuple) else (k, v) for k, v in fields.items()])


def _dataclass(name: str, fields: dict[str, Any]) -> Any:
    return dataclasses.make_dataclass(
        name, [(k, *v) if isinstance(v, tuple) else (k, v) for k, v in fields.items()]
    )


KINDS = pytest.mark.parametrize("make", [_pydantic, _struct, _dataclass])


def _like(make: Any) -> dict[str, Any]:
    small = make("Small", {"id": int})
    big = make("Big", {"id": int, "note": str})
    # A Struct cannot have a union of Structs as a field.
    either = big if make is _struct else Union[small, big]
    return {
        "Small": small,
        "Big": big,
        "Number": make("Number", {"id": int, "size": (int, 0)}),
        "Text": make("Text", {"id": str}),
        "HoldsSmall": make("HoldsSmall", {"a": small, "b": (int, 0), "c": (int, 0)}),
        "HoldsBig": make("HoldsBig", {"a": big}),
        "HoldsSmalls": make("HoldsSmalls", {"a": list[small]}),
        "HoldsEither": make("HoldsEither", {"a": either}),
        "First": make("First", {"x": (int, 1)}),
        "Second": make("Second", {"y": (int, 1)}),
    }


ONE, BOTH = {"id": 1}, {"id": 1, "note": "x"}
#: Members, value, the winner.
CASES: list[tuple[tuple[str, ...], Any, str]] = [
    (("Small", "Big"), BOTH, "Big"),
    (("Big", "Small"), BOTH, "Big"),
    (("Small", "Big"), ONE, "Small"),
    (("Big", "Small"), ONE, "Small"),
    (("Small", "Number"), ONE, "Small"),  # equal counts: the first
    (("Number", "Small"), ONE, "Number"),
    (("Small", "Number"), {"id": 1, "size": 2}, "Number"),
    (("Number", "Text"), {"id": "a"}, "Text"),
    (("First", "Second"), {}, "First"),
    (("First", "Second"), {"y": 2}, "Second"),
    # The fields of nested models count too.
    (("HoldsSmall", "HoldsBig"), {"a": BOTH}, "HoldsBig"),
    (("HoldsSmall", "HoldsBig"), {"a": BOTH, "b": 1}, "HoldsSmall"),  # equal
    (("HoldsBig", "HoldsSmall"), {"a": BOTH, "b": 1, "c": 2}, "HoldsSmall"),
    (("HoldsSmall", "HoldsEither"), {"a": BOTH}, "HoldsEither"),
]


@TRANSPORTS
@KINDS
@pytest.mark.parametrize(("members", "value", "winner"), CASES, ids=str)
def test_the_member_with_the_most_fields_wins(
    transport: Any, make: Any, members: tuple[str, ...], value: Any, winner: str
) -> None:
    # Pydantic itself validates items, frames and what is inside its models.
    if make is _pydantic and (transport is not _body or "HoldsEither" in members) and not _smart():
        pytest.skip("this Pydantic takes the first")
    models = _like(make)
    policy = "enforce" if make is _dataclass else None  # bodies of dataclasses only are not converted
    union = Union[tuple(models[name] for name in members)]
    assert type(transport(union, value, policy)[0]) is models[winner]
    assert [type(item) for item in transport(list[union], [value], policy)[0]] == [models[winner]]
    if make is not _struct and transport is _body and _smart():
        import pydantic

        assert type(pydantic.TypeAdapter(union).validate_python(value)) is models[winner]


def _smart() -> bool:
    """Pydantic counts fields since 2.8, and those of nested models too since 2.10."""
    pydantic = pytest.importorskip("pydantic")
    return tuple(map(int, pydantic.VERSION.split(".")[:2])) >= (2, 10)


@TRANSPORTS
@KINDS
def test_lists_and_dicts_of_models_are_weighed(transport: Any, make: Any) -> None:
    if make is _pydantic and not _smart():
        pytest.skip("this Pydantic takes the first")
    models = _like(make)
    policy = "enforce" if make is _dataclass else None
    small, big = models["Small"], models["Big"]
    assert type(transport(Union[list[small], list[big]], [BOTH], policy)[0][0]) is big
    assert type(transport(Union[dict[str, small], dict[str, big]], {"k": BOTH}, policy)[0]["k"]) is big
    assert type(transport(Optional[Union[small, big]], BOTH, policy)[0]) is big
    assert transport(Optional[Union[small, big]], None, policy)[0] is None
    assert transport(Union[small, big], {"note": "x"}, policy)[0] == REFUSED


AS_PYDANTIC = [
    ("Number | Text", {"id": "5"}),  # a conversion counts less than none
    ("Text | Number", {"id": 5}),
    ("Open | Big", BOTH),
    ("Big | Open", BOTH),
    ("Big | Open", {**BOTH, "more": 1}),
    ("Small | dict", BOTH),
    ("dict | Small", ONE),
    ("Small | dict", {"id": "1"}),
    ("Small | dict[str, Any]", {"other": 1}),
    ("list[Small] | list[Big] | str", []),
    ("Row | Big", BOTH),
    ("Point | Big", BOTH),
    ("Point | Small", ONE),
    ("Row | Small", {"id": "1"}),
]


@TRANSPORTS
@pytest.mark.parametrize(("members", "value"), AS_PYDANTIC, ids=str)
def test_everything_is_as_pydantic_has_it(transport: Any, members: str, value: Any) -> None:
    if not _smart():
        pytest.skip("this Pydantic takes the first")
    import pydantic
    import typing_extensions

    # New classes for every case: to ``typing``, which caches, ``A | B`` and ``B | A`` are the same.
    names = _like(_pydantic) | {
        "Open": _pydantic("Open", {"id": int}, extra="allow"),
        "Row": typing_extensions.TypedDict("Row", {"id": int}),
        "Point": _dataclass("Point", {"id": int}),
        "Any": Any,
    }
    union = Union[tuple(eval(member, names) for member in members.split(" | "))]  # noqa: S307
    expected = pydantic.TypeAdapter(union).validate_python(value)
    got = transport(union, value)[0]
    assert got == expected and type(got) is type(expected)


@TRANSPORTS
def test_models_of_different_libraries_are_weighed(transport: Any) -> None:
    small, big = _like(_pydantic)["Small"], _like(_struct)["Big"]
    for union in (Union[small, big], Union[big, small]):
        assert type(transport(union, BOTH)[0]) is big
        assert type(transport(union, ONE)[0]) is small


@pytest.mark.parametrize("transport", [_item, _frame])
def test_dataclasses_without_pydantic(transport: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "pydantic", None)
    monkeypatch.setattr(lauren.streaming, "_PYDANTIC_AVAILABLE", False)
    models = _like(_dataclass)
    small, big = models["Small"], models["Big"]
    assert transport(Union[small, big], BOTH)[0] == big(1, "x")


def test_a_member_that_only_the_default_policy_converts_is_weighed_too() -> None:
    """``true`` is an ``int`` for Pydantic only. The smaller member needs no conversion, but would lose the rest."""
    small = _pydantic("Small", {"note": str})
    big = dataclasses.make_dataclass("Big", [("note", str), ("item", small), ("count", int)])
    value = {"note": "x", "item": {"note": "y"}, "count": True}
    assert _body(Union[small, big], value)[0] == big("x", small(note="y"), 1)


def test_the_choice_does_not_depend_on_the_neighbours() -> None:
    import datetime as dt

    small = _pydantic("Small", {"id": int})
    union = list[Union[small, dt.datetime, int]]
    assert _body(union, ["5"])[0] == [5]
    assert _body(union, ["5", "1.0", ONE])[0][::2] == [5, small(id=1)]


def test_deep_unions_stay_affordable(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every level tries a member strictly and then laxly. That must not double the work for each level."""

    class Tree(TypedDict, total=False):
        child: Union[Tree, int, None]  # noqa: F821

    monkeypatch.setitem(globals(), "Tree", Tree)
    node = TypeCompiler(ValidationPolicy()).node(Tree, LAX)
    calls = 0

    def count(frame: Any, event: str, arg: Any) -> None:
        nonlocal calls
        calls += event == "call" and frame.f_code.co_name == "_heaviest"

    value: Any = "x"
    for _ in range(40):
        value = {"child": value}
    sys.setprofile(count)
    try:
        with pytest.raises(Exception):  # noqa: B017, PT011
            node.validate(value)
    finally:
        sys.setprofile(None)
    assert calls < 40 * 40

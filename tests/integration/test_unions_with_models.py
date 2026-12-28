"""Under the default policy, a union with a model refuses only what none of its members accepts."""

from __future__ import annotations

import dataclasses
import datetime as dt
import enum
import sys
from typing import Annotated, Any, Literal, Optional, TypedDict, Union

import pytest

import lauren.streaming
from lauren import Discriminated

from .test_nested_model_bodies import (
    GOOD,
    REFUSED,
    TRANSPORTS,
    _body,
    _frame,
    _item,
    _pydantic_models,
    _structs,
)


class Level(enum.IntEnum):
    LOW = 1
    HIGH = 2


@pytest.fixture(params=["pydantic model", "struct", "struct without pydantic"])
def model(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Any:
    if request.param == "pydantic model":
        return _pydantic_models()
    struct = _structs()
    if request.param == "struct":
        pytest.importorskip("pydantic")
    else:
        monkeypatch.setitem(sys.modules, "pydantic", None)
        monkeypatch.setattr(lauren.streaming, "_PYDANTIC_AVAILABLE", False)
    return struct


#: Values that lauren's native rules refuse and Pydantic's accept.
LENIENT = [
    (dt.datetime, 1700000000),
    (dt.datetime, "1700000000"),
    (dt.date, 0),
    (dt.date, "2024-01-02T00:00:00"),
    (dt.time, 36000),
    (dt.timedelta, "10:00"),
    (int, True),
    (int, "1.0"),
    (float, True),
    (bool, 1.0),
    (bool, "t"),
    (Level, True),
    (Level, 1.0),
]


@TRANSPORTS
@pytest.mark.parametrize(("member", "sent"), LENIENT, ids=str)
def test_a_value_of_another_member_is_accepted(transport: Any, member: Any, sent: Any, model: Any) -> None:
    holder = dataclasses.make_dataclass("Holder", [("a", Union[model, member])])
    for tp, value in (
        (Union[model, member], sent),
        (Optional[Union[member, model]], sent),
        (list[Union[model, member]], [GOOD, sent]),
        (dict[str, Union[model, member]], {"k": sent}),
        (holder, {"a": sent}),
        (list[holder], [{"a": sent}]),
    ):
        assert transport(tp, value)[0] != REFUSED, (tp, value)


UTC = dt.timezone.utc
CONVERTED = [
    dt.datetime(2023, 11, 14, 22, 13, 20, tzinfo=UTC),
    dt.datetime(2023, 11, 14, 22, 13, 20, tzinfo=UTC),
    dt.date(1970, 1, 1),
    dt.date(2024, 1, 2),
    dt.time(10, tzinfo=UTC),
    dt.timedelta(hours=10),
    1,
    1,
    1.0,
    True,
    True,
    Level.LOW,
    Level.LOW,
]


@TRANSPORTS
@pytest.mark.parametrize(("case", "expected"), zip(LENIENT, CONVERTED, strict=True), ids=str)
def test_such_a_value_is_converted(transport: Any, case: Any, expected: Any, model: Any) -> None:
    member, sent = case
    result = transport(list[Union[model, member]], [sent, GOOD])[0]
    assert result[0] == expected and type(result[0]) is type(expected)
    assert type(result[1]) is model


def test_enforce_keeps_the_native_rules(model: Any) -> None:
    assert _body(Union[model, dt.datetime], 1700000000, "enforce")[0] == REFUSED
    assert _body(list[Union[model, bool]], ["t"], "enforce")[0] == REFUSED


@TRANSPORTS
@pytest.mark.parametrize("member", [dt.datetime, dt.date, int, bool, str, Level, list[int], dict[str, int]])
def test_a_value_no_member_accepts_is_refused(transport: Any, member: Any, model: Any) -> None:
    bad = {"n": 2, "text": None}
    assert transport(Union[model, member], bad)[0] == REFUSED
    assert transport(list[Union[member, model]], [GOOD, bad])[0] == REFUSED


@dataclasses.dataclass
class Event:
    when: dt.datetime
    level: Level = Level.LOW
    count: Annotated[int, "a note"] = 0

    def __post_init__(self) -> None:
        if self.count == 13:
            raise ValueError("unlucky")


class Row(TypedDict):
    when: dt.datetime
    more: dict[int, list[dt.date]]


def _pair(model: Any) -> Any:
    return dataclasses.make_dataclass("Pair", [("a", model), ("when", dt.datetime)])


@TRANSPORTS
def test_other_members_are_checked_by_the_same_lenient_rules(transport: Any, model: Any) -> None:
    event, row, pair = Union[model, Event], Union[Row, model], Union[model, _pair(model)]
    for tp, sent, accepted in (
        (event, {"when": 1700000000}, True),
        (event, {"when": 1700000000, "level": 2.0, "count": "3.0"}, True),
        (event, {"when": "soon"}, False),
        (event, {"level": 1}, False),
        (event, {"when": 0, "level": 5}, False),
        (event, {"when": 0, "count": 13}, False),
        (row, {"when": 0, "more": {"1": [0]}}, True),
        (row, {"when": 0, "more": {"x": [0]}}, False),
        (row, {"when": 0, "more": {"1": ["x"]}}, False),
        (pair, {"a": GOOD, "when": 0}, True),
        (pair, {"a": {"n": 1}, "when": 0}, False),
    ):
        assert (transport(tp, sent)[0] != REFUSED) is accepted, (tp, sent)
        assert (transport(list[tp], [sent])[0] != REFUSED) is accepted, (tp, sent)


@dataclasses.dataclass
class Tree:
    part: _Part  # noqa: F821 - set by the test
    children: list[Tree] = dataclasses.field(default_factory=list)


@TRANSPORTS
def test_recursive_types_with_a_union(transport: Any, model: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(globals(), "_Part", Union[model, dt.datetime])
    for tp in (Tree, Union[model, Tree]):
        assert (
            transport(tp, {"part": 0, "children": [{"part": GOOD, "children": [{"part": 5}]}]})[0] != REFUSED
        )
        assert (
            transport(tp, {"part": 0, "children": [{"part": GOOD, "children": [{"part": {}}]}]})[0] == REFUSED
        )


@dataclasses.dataclass
class Cat:
    kind: Literal["cat"]
    born: dt.date


@TRANSPORTS
def test_tagged_unions(transport: Any, model: Any) -> None:
    fields = [("kind", Literal["box"]), ("item", Union[model, dt.datetime])]
    box = dataclasses.make_dataclass("Box", fields)
    pet = Discriminated[Union[Cat, box], "kind"]
    for tp, wrap in (
        (pet, lambda v: v),
        (list[pet], lambda v: [v]),
        (Union[model, list[pet]], lambda v: [v]),
    ):
        assert transport(tp, wrap({"kind": "box", "item": 1700000000}))[0] != REFUSED
        assert transport(tp, wrap({"kind": "box", "item": {"n": 1}}))[0] == REFUSED
        assert transport(tp, wrap({"kind": "cat", "born": 0}))[0] != REFUSED
        assert transport(tp, wrap({"kind": "bird"}))[0] == REFUSED


@pytest.mark.parametrize("transport", [_frame, _item])
def test_without_pydantic_items_are_refused_by_the_same_rules(
    transport: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(sys.modules, "pydantic", None)
    monkeypatch.setattr(lauren.streaming, "_PYDANTIC_AVAILABLE", False)
    for (member, sent), expected in zip(LENIENT, CONVERTED, strict=True):
        assert transport(member, sent)[0] == expected
        assert transport(list[member], [sent])[0] == [expected]
    assert transport(list[dt.date], ["x"])[0] == REFUSED
    assert transport(dt.date, 1)[0] == REFUSED  # not midnight
    assert transport(int, "1.5")[0] == REFUSED

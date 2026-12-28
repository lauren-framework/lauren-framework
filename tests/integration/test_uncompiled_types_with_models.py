"""Types that lauren cannot validate natively still refuse an invalid model inside them."""

from __future__ import annotations

import collections
import dataclasses
import datetime as dt
import ipaddress
import json
import logging
import sys
from collections.abc import Callable, Collection, Iterable
from typing import Any, Generic, NamedTuple, Optional, TypedDict, TypeVar, Union

import pytest

import lauren.streaming
from lauren.testing import TestClient

from .test_nested_model_bodies import BAD, GOOD, REFUSED, _app, _body, _frame, _item, model  # noqa: F401

T = TypeVar("T")
K = TypeVar("K")


class Unknown:
    """No library knows this type."""


@dataclasses.dataclass
class Page(Generic[T]):
    items: list[T]
    first: Optional[T] = None
    count: int = 0


@dataclasses.dataclass
class Chain(Generic[T]):
    item: T
    rest: Optional[Chain[T]] = None


@dataclasses.dataclass
class Growing(Generic[T]):
    item: T
    rest: Optional[Growing[list[T]]] = None


class Row(TypedDict, Generic[T]):
    item: T


class Pair(NamedTuple, Generic[T, K]):
    a: T
    b: K


def _beside(inner: Any, other: Any) -> Any:
    return dataclasses.make_dataclass(
        "Beside", [("item", inner), ("other", Optional[other], None), ("count", int, 0)]
    )


def _page_of(inner: Any) -> Any:
    @dataclasses.dataclass
    class ModelPage(Page[inner]):
        extra: int = 0

    return ModelPage


SHAPES: dict[str, Any] = {
    "iterable": (lambda m: Iterable[m], lambda v: [GOOD, v]),
    "collection": (lambda m: Collection[m], lambda v: [v]),
    "deque": (lambda m: collections.deque[m], lambda v: [v]),
    "ordered dict": (lambda m: collections.OrderedDict[str, m], lambda v: {"k": v}),
    "defaultdict": (lambda m: collections.defaultdict[str, m], lambda v: {"k": v}),
    "dict of deques": (lambda m: dict[str, collections.deque[m]], lambda v: {"k": [v]}),
    "generic dataclass": (lambda m: Page[m], lambda v: {"items": [GOOD, v]}),
    "generic dataclass optional": (lambda m: Page[m], lambda v: {"items": [], "first": v}),
    "generic of list": (lambda m: list[Page[list[m]]], lambda v: [{"items": [[v]]}]),
    "recursive generic": (lambda m: Chain[m], lambda v: {"item": GOOD, "rest": {"item": v}}),
    "growing generic": (lambda m: Growing[m], lambda v: {"item": GOOD, "rest": {"item": [v]}}),
    "inherited generic": (_page_of, lambda v: {"items": [v]}),
    "generic typed dict": (lambda m: Row[m], lambda v: {"item": v}),
    "generic named tuple": (lambda m: Pair[int, m], lambda v: {"a": 1, "b": v}),
    "beside an unknown type": (lambda m: _beside(m, Unknown), lambda v: {"item": v}),
    "beside a callable": (lambda m: _beside(m, Callable[[], int]), lambda v: {"item": v}),
    "beside an address": (lambda m: _beside(m, ipaddress.IPv4Address), lambda v: {"item": v}),
    "union with a deque": (lambda m: Union[m, collections.deque[int]], lambda v: v),
}

TRANSPORTS = pytest.mark.parametrize("transport", [_body, _item, _frame])


@pytest.mark.parametrize("shape", SHAPES)
def test_an_invalid_model_is_refused(shape: str, model: Any) -> None:  # noqa: F811
    make, wrap = SHAPES[shape]
    result, issues = _body(make(model), wrap(BAD))
    assert result == REFUSED and issues[0]["loc"][0] == "body"
    # The valid value is what "legacy" makes of it.
    result, expected = _body(make(model), wrap(GOOD))[0], _body(make(model), wrap(GOOD), "legacy")[0]
    assert repr(result) == repr(expected)
    assert _body(make(model), wrap(BAD), "legacy")[0] != REFUSED


@pytest.mark.msgspec
@pytest.mark.parametrize("transport", [_item, _frame])
@pytest.mark.parametrize("shape", SHAPES)
def test_an_invalid_struct_in_items_and_frames_is_refused(transport: Any, shape: str) -> None:
    import msgspec

    struct = msgspec.defstruct("Struct", [("text", str), ("n", int, 1)])
    make, wrap = SHAPES[shape]
    assert transport(make(struct), wrap(BAD))[0] == REFUSED
    result, expected = (
        transport(make(struct), wrap(GOOD))[0],
        transport(make(struct), wrap(GOOD), "legacy")[0],
    )
    assert result != REFUSED and repr(result) == repr(expected)


@dataclasses.dataclass
class Plain:
    text: str
    n: int = 1


@pytest.mark.parametrize("transport", [_item, _frame])
@pytest.mark.parametrize("shape", SHAPES)
def test_without_pydantic_invalid_dataclasses_in_items_and_frames_are_refused(
    transport: Any, shape: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(sys.modules, "pydantic", None)
    monkeypatch.setattr(lauren.streaming, "_PYDANTIC_AVAILABLE", False)
    make, wrap = SHAPES[shape]
    assert transport(make(Plain), wrap(BAD))[0] == REFUSED
    assert transport(make(Plain), wrap(GOOD))[0] != REFUSED


def test_a_body_with_only_wrong_stdlib_values_is_accepted(model: Any) -> None:  # noqa: F811
    for tp, sent in (
        (Page[model], {"items": [GOOD], "count": "x"}),
        (Page[int], {"items": ["x"]}),
        (collections.deque[int], ["x"]),
        (_beside(model, Unknown), {"item": GOOD, "other": 5, "count": "x"}),
        (_beside(model, ipaddress.IPv4Address), {"item": GOOD, "other": "x"}),
        (collections.OrderedDict[int, model], {"x": GOOD}),
        (Pair[int, model], {"a": "x", "b": GOOD}),
    ):
        assert _body(tp, sent)[0] != REFUSED, (tp, sent)


def test_a_union_with_a_type_nobody_knows_is_not_judged(model: Any) -> None:  # noqa: F811
    assert _body(Union[model, Unknown], BAD)[0] == BAD


def test_the_startup_warning_stays(model: Any, caplog: pytest.LogCaptureFixture) -> None:  # noqa: F811
    with caplog.at_level(logging.WARNING, logger="lauren"):
        _app(Page[model], [], None)
    assert "is not validated natively" in caplog.text


@dataclasses.dataclass
class Tree:
    item: _Item  # noqa: F821 - set by the test
    children: list[Tree] = dataclasses.field(default_factory=list)


@dataclasses.dataclass
class UnionTree:
    item: _Item  # noqa: F821 - set by the test
    child: Union[UnionTree, _Item, None] = None  # noqa: F821


def _status(tp: Any, body: str) -> int:
    with TestClient(_app(tp, [], None), raise_server_exceptions=False) as client:
        return client.post("/body", content=body, headers={"content-type": "application/json"}).status_code


def _deep(levels: int, leaf: str, key: str = "children", around: str = "[%s]") -> str:
    before, after = around.split("%s")
    good = json.dumps(GOOD)
    return f'{{"item": {good}, "{key}": {before}' * levels + leaf + f"{after}}}" * levels


def test_a_very_deep_body_is_judged_as_a_flat_one(model: Any, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    monkeypatch.setitem(globals(), "_Item", model)
    good, bad = json.dumps({"item": GOOD}), json.dumps({"item": BAD})
    for levels in (10, 200, 260, 330, 400):
        # Nothing is converted here, so the depth does not matter.
        assert _status(collections.deque[Tree], f"[{_deep(levels, good)}]") == 200, levels
        assert _status(collections.deque[Tree], f"[{_deep(levels, bad)}]") == 422, levels
        assert _status(Tree, _deep(levels, bad)) == 422, levels
    assert _status(Tree, _deep(200, good)) == 200
    assert _status(Tree, _deep(400, good)) == 422  # too deep to convert, but no server error


def test_a_body_too_deep_for_a_union_is_refused(model: Any, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    monkeypatch.setitem(globals(), "_Item", model)
    good, bad = json.dumps({"item": GOOD}), json.dumps({"item": BAD})
    assert _status(Optional[UnionTree], _deep(5, good, "child", "%s")) == 200
    assert _status(Optional[UnionTree], _deep(5, bad, "child", "%s")) == 422
    # Nobody can judge this one. Accepting it would let deep nesting switch the check off.
    assert _status(Optional[UnionTree], _deep(400, bad, "child", "%s")) == 422


@pytest.mark.parametrize("transport", [_item, _frame])
def test_more_values_that_pydantic_accepts(transport: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "pydantic", None)
    monkeypatch.setattr(lauren.streaming, "_PYDANTIC_AVAILABLE", False)
    for tp, sent in (
        (dt.datetime, "2024-01-01t10:00:00z"),
        (dt.time, "10:00:00z"),
        (dt.date, "2024-01-01t00:00:00z"),
        (dt.timedelta, "P1Y"),
        (dt.timedelta, "-P1Y2M3DT4H"),
        (dt.timedelta, "P1MT"),
    ):
        assert type(transport(tp, sent)[0]) is tp
    for tp, wrong in ((dt.timedelta, float("nan")), (dt.timedelta, "P"), (dt.time, "z"), (dt.date, "t")):
        assert transport(tp, wrong)[0] == REFUSED, (tp, wrong)


@pytest.mark.parametrize("transport", [_item, _frame])
def test_a_dataclass_beside_an_unknown_type_is_not_constructed(
    transport: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(sys.modules, "pydantic", None)
    monkeypatch.setattr(lauren.streaming, "_PYDANTIC_AVAILABLE", False)

    @dataclasses.dataclass
    class Server:
        item: Plain
        host: ipaddress.IPv4Address

        def __post_init__(self) -> None:
            if isinstance(self.host, str):
                raise ValueError("the host was not converted")

    Server.__annotations__.update(item=Plain, host=ipaddress.IPv4Address)
    # The pre-engine code may construct it, so only the verdict of the check is of interest.
    legacy = transport(collections.deque[Server], [{"item": GOOD, "host": "10.0.0.1"}], "legacy")[0]
    assert repr(transport(collections.deque[Server], [{"item": GOOD, "host": "10.0.0.1"}])[0]) == repr(legacy)
    assert transport(collections.deque[Server], [{"item": BAD, "host": "10.0.0.1"}])[0] == REFUSED


def test_a_wrong_key_does_not_condemn_the_model_beside_it(model: Any) -> None:  # noqa: F811
    tp = collections.OrderedDict[int, model]
    assert _body(tp, {"x": GOOD, "1": GOOD})[0] == {"x": GOOD, "1": GOOD}
    assert _body(tp, {"x": BAD})[0] == REFUSED


def test_a_late_invalid_model_is_found_among_many_wrong_values(model: Any) -> None:  # noqa: F811
    pair = tuple[int, model]
    wrong = [["x", GOOD]] * 300
    assert _body(collections.deque[pair], wrong)[0] != REFUSED
    assert _body(collections.deque[pair], [*wrong, [1, BAD]])[0] == REFUSED


def test_type_variables_of_base_classes_are_kept_apart(model: Any) -> None:  # noqa: F811
    @dataclasses.dataclass
    class Lists(Page[list[T]], Generic[T]):
        last: Optional[T] = None

    class Rows(Row[list[T]], Generic[T]):
        last: T

    Lists.__annotations__["last"] = Optional[T]
    Rows.__annotations__["last"] = T
    assert _body(Lists[model], {"items": [[GOOD]], "last": GOOD})[0] != REFUSED
    assert _body(Lists[model], {"items": [[BAD]], "last": GOOD})[0] == REFUSED
    assert _body(Lists[model], {"items": [], "last": BAD})[0] == REFUSED
    assert _body(Rows[model], {"item": [GOOD], "last": GOOD})[0] != REFUSED
    assert _body(Rows[model], {"item": [BAD], "last": GOOD})[0] == REFUSED


def test_the_issue_names_the_place(model: Any) -> None:  # noqa: F811
    for tp, sent, place in (
        (collections.deque[model], [GOOD, BAD], [1]),
        (dict[str, collections.deque[model]], {"k": [GOOD], "l": [GOOD, GOOD, BAD]}, ["l", 2]),
        (Page[Page[model]], {"items": [{"items": [GOOD]}, {"items": [GOOD, BAD]}]}, ["items", 1, "items", 1]),
        (Page[model], {"items": BAD}, ["items"]),
        (collections.deque[model], BAD, []),
    ):
        issue = _body(tp, sent)[1][0]
        missing = ["text"] if sent != BAD and sent != {"items": BAD} else []
        assert issue["loc"] == ["body", *place, *missing]


@pytest.mark.msgspec
def test_a_generic_struct() -> None:
    import msgspec

    class Box(msgspec.Struct, Generic[T]):
        item: T

    for tp, wrap in ((Box[int], lambda v: v), (list[Box[int]], lambda v: [v])):
        for transport in (_body, _item, _frame):
            assert transport(tp, wrap({"item": 1}))[0] != REFUSED
            assert transport(tp, wrap({"item": "x"}))[0] == REFUSED

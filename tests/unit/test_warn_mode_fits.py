"""Warn mode may skip the validator only for values it certainly accepts."""

from __future__ import annotations

import collections
import dataclasses
import datetime as dt
import decimal
import enum
import json
import logging
import random
import uuid
from typing import Any, Literal, NamedTuple, NotRequired, Optional, TypedDict, Union

import pytest

from lauren import Discriminated, Json, LaurenFactory, Stream, controller, module, post
from lauren._schema import _params
from lauren._schema._compiler import TypeCompiler
from lauren._schema._fits import compile_fits
from lauren._schema._issues import _Invalid
from lauren.testing import AsyncTestClient
from lauren.validation import ValidationPolicy


class Color(enum.Enum):
    RED = "red"


@dataclasses.dataclass
class Tag:
    name: str
    rank: int = 0


@dataclasses.dataclass
class Item:
    id: int
    name: str
    price: float
    ok: bool = True
    tags: list[str] = dataclasses.field(default_factory=list)
    main: Optional[Tag] = None
    more: list[Tag] = dataclasses.field(default_factory=list)
    extra: Any = None


@dataclasses.dataclass
class Tree:
    value: int
    children: list["Tree"] = dataclasses.field(default_factory=list)


@dataclasses.dataclass(frozen=True, slots=True)
class Frozen:
    n: int


@dataclasses.dataclass
class Checked:
    n: int

    def __post_init__(self) -> None:
        if self.n < 0:
            raise ValueError("negative")


@dataclasses.dataclass
class Base:
    n: int


class HandWritten(Base):
    def __init__(self, n: int) -> None:
        if n < 0:
            raise ValueError("negative")
        super().__init__(n)


@dataclasses.dataclass
class Guarded:
    n: int

    def __setattr__(self, name: str, value: Any) -> None:
        if value < 0:
            raise ValueError("negative")
        super().__setattr__(name, value)


class Positive:
    def __set_name__(self, owner: type, name: str) -> None:
        self.name = name

    def __get__(self, instance: Any, owner: Any = None) -> Any:
        if instance is None:
            raise AttributeError(self.name)
        return instance.__dict__[self.name]

    def __set__(self, instance: Any, value: Any) -> None:
        if value < 0:
            raise ValueError("negative")
        instance.__dict__[self.name] = value


@dataclasses.dataclass
class WithDescriptor:
    n: int = Positive()  # type: ignore[assignment]


def _wrapped(cls: Any) -> Any:
    init = cls.__init__

    def checked(self: Any, n: int) -> None:
        if n < 0:
            raise ValueError("negative")
        init(self, n)

    cls.__init__ = checked
    return cls


@_wrapped
@dataclasses.dataclass
class Wrapped:
    n: int


def _fails() -> int:
    raise ValueError("no default")


@dataclasses.dataclass
class HiddenFactory:
    n: int
    made: int = dataclasses.field(init=False, default_factory=_fails)


@dataclasses.dataclass
class Factory:
    n: int = dataclasses.field(default_factory=_fails)


class Movie(TypedDict):
    title: str
    year: NotRequired[int]


class Point(NamedTuple):
    x: int
    y: int = 0


@dataclasses.dataclass
class Cat:
    kind: Literal["cat"]
    lives: int


@dataclasses.dataclass
class Dog:
    kind: Literal["dog"]
    name: str


TYPES: list[Any] = [
    Item, Tree, Frozen, Checked, HandWritten, Guarded, WithDescriptor, Wrapped, HiddenFactory, Factory, Movie, Point,
    Discriminated[Union[Cat, Dog], "kind"], dict, list, int, float, str, bool, Any, Optional[int], list[int],
    list[float], list[Optional[str]], list[list[int]], list[Item], list[Checked], list[Any], set[int], set[Any],
    tuple[int, ...], tuple[int, str], dict[str, int], dict[int, int], dict[str, Tag], dict[str, Any],
    Optional[Checked], Union[int, str], Union[Tag, int], dt.date, dt.datetime, uuid.UUID, decimal.Decimal, Color,
    Literal["a", 1], bytes, list[dt.date], dict[str, Color],
]  # fmt: skip

LEAVES = [
    0, 1, -1, 7, 10**400, 1.5, 2.0, float("nan"), float("inf"), True, False, None, "", "a", "1", "red", "cat", "dog",
    "2026-01-02", "00000000-0000-0000-0000-000000000007", "true",
]  # fmt: skip
KEYS = [
    "id", "name", "price", "ok", "tags", "main", "more", "extra", "rank", "value", "children", "n", "made", "title",
    "year", "x", "y", "kind", "lives", "1", "zzz",
]  # fmt: skip


def _sample(rng: random.Random, depth: int = 0) -> Any:
    pick = rng.random()
    if depth > 3 or pick < 0.45:
        return rng.choice(LEAVES)
    if pick < 0.65:
        return [_sample(rng, depth + 1) for _ in range(rng.randrange(4))]
    return {rng.choice(KEYS): _sample(rng, depth + 1) for _ in range(rng.randrange(8))}


GOOD: dict[Any, Any] = {
    Item: {
        "id": 1, "name": "a", "price": 2, "tags": ["x"], "main": {"name": "m"}, "more": [{"name": "t", "rank": 1}],
        "extra": {"any": [None]}, "unknown": 1,
    },
    Tree: {"value": 1, "children": [{"value": 2, "children": []}, {"value": 3}]},
    Frozen: {"n": 1},
    Checked: {"n": 1},
    HandWritten: {"n": 1},
    Guarded: {"n": 1},
    WithDescriptor: {"n": 1},
    Wrapped: {"n": 1},
    Movie: {"title": "t", "year": 1},
}  # fmt: skip


def _mutations(value: Any) -> Any:
    """``value`` with one part replaced or left out, for every part."""
    if isinstance(value, dict):
        for key in value:
            yield {k: v for k, v in value.items() if k != key}
            for other in _mutations(value[key]):
                yield {**value, key: other}
    elif isinstance(value, list):
        for index, element in enumerate(value):
            for other in _mutations(element):
                yield [*value[:index], other, *value[index + 1 :]]
    yield from LEAVES


@pytest.mark.parametrize("extra", ["ignore", "forbid"])
@pytest.mark.parametrize("json_mode", ["lax", "strict"])
@pytest.mark.parametrize("tp", TYPES, ids=lambda tp: getattr(tp, "__name__", str(tp))[:40])
def test_a_value_that_fits_has_no_issues(tp: Any, json_mode: Any, extra: Any) -> None:
    node = TypeCompiler(ValidationPolicy(json_mode=json_mode, extra=extra)).compile(tp).node
    fits = compile_fits(node)
    rng = random.Random(str(tp))
    values = [_sample(rng) for _ in range(400)] + LEAVES
    if tp in (GOOD.keys() if isinstance(tp, collections.abc.Hashable) else ()):
        values += [GOOD[tp], *_mutations(GOOD[tp])]
    for value in values:
        try:
            certain = fits(value)
        except Exception:  # the caller treats it as "not sure"
            continue
        if certain:
            node.validate(value)  # must not raise


@pytest.mark.parametrize("tp", GOOD, ids=lambda tp: tp.__name__)
def test_a_good_value_fits(tp: Any) -> None:
    assert compile_fits(TypeCompiler().compile(tp).node)(GOOD[tp]) is True


def test_values_that_are_converted_fit_too() -> None:
    fits = compile_fits(TypeCompiler().compile(Item).node)
    assert (
        fits({"id": "1", "name": "a", "price": "2.5", "ok": "yes", "main": {"name": "m", "rank": 2.0}})
        is True
    )


@pytest.mark.parametrize("tp", [Checked, HandWritten, Guarded, WithDescriptor, Wrapped])
def test_code_of_the_application_is_still_run(tp: Any) -> None:
    node = TypeCompiler().compile(tp).node
    assert compile_fits(node)({"n": -1}) is False
    with pytest.raises(_Invalid):
        node.validate({"n": -1})


async def _logs(
    tp: Any,
    bodies: list[Any],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    *,
    quick: bool,
) -> Any:
    async def one(self: Any, body: Any) -> dict[str, Any]:
        return {"got": repr(body)}

    async def many(self: Any, body: Any) -> dict[str, Any]:
        return {"got": [repr(item) async for item in body]}

    one.__annotations__["body"], many.__annotations__["body"] = Json[tp], Stream[tp]
    routes = {"one": post("/one")(one), "many": post("/many")(many)}
    app = module(controllers=[controller("/")(type("Api", (), routes))])(type("App", (), {}))
    with monkeypatch.context() as patch:
        if not quick:
            patch.setattr(_params, "compile_fits", lambda node: None)
        client = AsyncTestClient(LaurenFactory.create(app))
    caplog.clear()
    answers = []
    with caplog.at_level(logging.WARNING):
        for body in bodies:
            raw = json.dumps(body).encode()
            for path, media in (("/one", "application/json"), ("/many", "application/x-ndjson")):
                response = await client.post(path, content=raw, headers={"content-type": media})
                answers.append((response.status_code, response.text))
    return answers, [r.getMessage() for r in caplog.records if "would reject" in r.getMessage()]


@pytest.mark.parametrize("tp", [Item, Tree, Checked, Movie, list[Item], dict[str, Tag]], ids=str)
async def test_warn_mode_logs_and_answers_the_same(
    tp: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    good = GOOD.get(tp) or ([GOOD[Item]] if tp == list[Item] else {"a": {"name": "x"}})
    bodies = [good, *_mutations(good)]
    full = await _logs(tp, bodies, monkeypatch, caplog, quick=False)
    quick = await _logs(tp, bodies, monkeypatch, caplog, quick=True)
    assert full[1], "the bodies contain violations"
    assert quick == full


async def test_a_good_body_is_not_validated_a_second_time(monkeypatch: pytest.MonkeyPatch) -> None:
    called: list[Any] = []
    monkeypatch.setattr(
        _params.ParamPlan, "_native_issues", lambda self, raw: called.append(raw), raising=True
    )

    async def handle(self: Any, body: Json[Item]) -> dict[str, Any]:
        return {"id": body.id}

    handle.__annotations__["body"] = Json[Item]
    app = module(controllers=[controller("/")(type("Api", (), {"h": post("/")(handle)}))])(
        type("App", (), {})
    )
    client = AsyncTestClient(LaurenFactory.create(app))
    assert (await client.post("/", json=GOOD[Item])).json() == {"id": 1}
    assert called == []
    await client.post("/", json={**GOOD[Item], "id": "x"})
    assert len(called) == 1

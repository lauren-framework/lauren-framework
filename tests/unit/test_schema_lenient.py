"""Without Pydantic, ``lenient`` validators accept every value that Pydantic accepts for a stdlib type."""

from __future__ import annotations

import datetime as dt
import decimal
import enum
import uuid
from typing import Any, Literal

import pytest

import lauren.streaming
from lauren._schema._compiler import TypeCompiler
from lauren._schema._issues import _Invalid
from lauren._schema._lenient import lenient
from lauren.validation import ValidationPolicy


class Level(enum.IntEnum):
    LOW = 1
    HIGH = 2


class Color(enum.Enum):
    RED = "red"


TYPES = [
    int,
    float,
    bool,
    str,
    bytes,
    dt.datetime,
    dt.date,
    dt.time,
    dt.timedelta,
    decimal.Decimal,
    uuid.UUID,
]
TYPES += [Level, Color, Literal["a", 1]]  # type: ignore[list-item]
VALUES: list[Any] = [
    None,
    True,
    False,
    0,
    1,
    2,
    -1,
    0.0,
    1.0,
    1.5,
    10**30,
    36000,
    86400,
    86399.5,
    -86400,
    1e300,
]
VALUES += [
    1700000000,
    1700000000000,
    20000000000,
    20000000001,
    [],
    {},
    [1],
    "",
    "1",
    "1.0",
    "1.50",
    " 1 ",
    "+1",
]
VALUES += [
    "-1",
    "1_000",
    "1e3",
    "nan",
    "yes",
    "off",
    "t",
    "F",
    "n",
    "Y",
    "a",
    "red",
    "2024-01-02",
    "20240102",
]
VALUES += ["2024-01-02T03:04:05", "2024-01-02 03:04:05Z", "2024-01-02T00:00:00", "2024-01-02T00:00:00Z", "x"]
VALUES += [
    "1700000000",
    "1700000000000",
    "-1700000000.5",
    "10:00",
    "-10:00",
    "01:02:03",
    "10:00:00.123+02:00",
]
VALUES += [
    "P1D",
    "-PT5M",
    "1 day, 00:00:01",
    "1 days 10:00",
    "1d 10:00",
    "6f1c6e1e-3d0a-4b8e-9a52-1b9c1a1d2e27",
]


def _accepts(validate: Any, value: Any) -> bool:
    try:
        validate(value)
    except (ValueError, _Invalid):
        return False
    return True


@pytest.mark.pydantic
@pytest.mark.parametrize("tp", TYPES, ids=str)
def test_nothing_that_pydantic_accepts_is_refused(tp: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    import pydantic

    monkeypatch.setattr(lauren.streaming, "_pydantic_available", lambda: False)
    validator = lenient(TypeCompiler(ValidationPolicy()).compile(tp).node)
    by_pydantic = pydantic.TypeAdapter(tp).validate_python
    accepted = [value for value in VALUES if _accepts(by_pydantic, value)]
    assert accepted
    assert [value for value in accepted if not _accepts(validator.validate, value)] == []


def test_wrong_values_are_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lauren.streaming, "_pydantic_available", lambda: False)
    for tp, values in (
        (int, ["x", 1.5, "1.5", None, {}, float("inf")]),
        (bool, [2, "x", []]),
        (dt.datetime, [True, "x", 1e300, {}]),
        (dt.date, [1, "2024-01-02T03:04:05", "x"]),
        (dt.time, [-1, 86400, True]),
        (dt.timedelta, ["x"]),
        (Level, [3, "x", None]),
        (Literal["a", 1], [2, "b", []]),
    ):
        validator = lenient(TypeCompiler(ValidationPolicy()).compile(tp).node)
        assert [value for value in values if _accepts(validator.validate, value)] == []

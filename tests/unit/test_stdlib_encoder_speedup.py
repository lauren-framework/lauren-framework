"""``StdlibJSONEncoder.encode_compact`` builds the C encoder itself; it has to write what ``json`` writes."""

from __future__ import annotations

import enum
import json
import random
import threading
from collections import OrderedDict, defaultdict, namedtuple
from typing import Any

import pytest

from lauren import serialization
from lauren.serialization import StdlibJSONEncoder

Point = namedtuple("Point", "x y")


class Level(enum.IntEnum):
    LOW = 1


class Color(str, enum.Enum):
    RED = "red"


class Plain(enum.Enum):
    ONE = 1


class Ratio(float, enum.Enum):
    HALF = 0.5


class Name(str):
    def __str__(self) -> str:
        return "not used"


class Count(int):
    def __repr__(self) -> str:
        return "not used"


class Price(float):
    def __repr__(self) -> str:
        return "not used"


class Custom:
    pass


def _default(value: Any) -> Any:
    if isinstance(value, Custom):
        return {"custom": [1, Name("n")]}
    raise TypeError(f"no {type(value).__name__}")


LEAVES = [
    None, True, 0, -5, 2**70, 1.5, 1e300, float("nan"), float("inf"), float("-inf"), "", "é\u2028\x00\"\\", "\U0001f600",
    Name("sub"), Level.LOW, Point(1, "y"), Custom(), (), [], {}, {1: 2, None: 3, 1.5: 4, Level.LOW: 6},
    Count(3), Price(2.5), Price("nan"), Price("inf"), Color.RED, Ratio.HALF, Plain.ONE, {Plain.ONE: 1}, {Name("k"): 1},
    {Count(3): 1}, {Price(2.5): 1}, {Price("-inf"): 1}, {float("nan"): 1}, {Color.RED: 1}, {Ratio.HALF: 1}, {True: 1},
    {Custom(): 1}, [Custom(), {"deep": Custom()}],
    OrderedDict(b=1, a=2), defaultdict(int, z=1), {(1, 2): 3}, object(), b"bytes", "\ud800",
]  # fmt: skip


def _value(choose: random.Random, depth: int) -> Any:
    kind = choose.random()
    if depth == 0 or kind < 0.4:
        return choose.choice(LEAVES)
    if kind < 0.7:
        return [_value(choose, depth - 1) for _ in range(choose.randrange(4))]
    return {f"k{i}": _value(choose, depth - 1) for i in range(choose.randrange(4))}


def _outcome(encode: Any, value: Any) -> Any:
    try:
        return encode(value)
    except Exception as exc:
        return type(exc), str(exc)


def test_random_values_are_written_like_json_dumps() -> None:
    plain = json.JSONEncoder(default=_default, separators=(",", ":"), ensure_ascii=False)
    encoder = StdlibJSONEncoder(default=_default)
    choose = random.Random(452)
    failed = 0
    for value in [*LEAVES, *(_value(choose, 4) for _ in range(5000))]:
        expected = _outcome(lambda v: plain.encode(v).encode("utf-8"), value)
        assert _outcome(encoder.encode_compact, value) == expected
        failed += isinstance(expected, tuple)
    assert failed > 100


def test_a_cycle_is_found_and_does_not_disturb_the_next_value() -> None:
    encoder = StdlibJSONEncoder()
    loop: list[Any] = [1]
    loop.append(loop)
    for _ in range(2):
        with pytest.raises(ValueError, match="Circular reference"):
            encoder.encode_compact(loop)
    loop.pop()
    assert encoder.encode_compact([loop, loop]) == b"[[1],[1]]"


def test_a_cycle_through_default_is_found() -> None:
    encoder = StdlibJSONEncoder(default=lambda value: {"again": [value]})
    plain = json.JSONEncoder(default=lambda value: {"again": [value]}, separators=(",", ":"))
    value = [Custom()]
    expected = _outcome(plain.encode, value)
    assert expected == (ValueError, "Circular reference detected")
    assert _outcome(encoder.encode_compact, value) == expected


def _nested(depth: int, wrap: Any) -> Any:
    value: Any = 1
    for _ in range(depth):
        value = wrap(value)
    return value


@pytest.mark.parametrize("wrap", [lambda v: [v], lambda v: {"k": v}], ids=["list", "dict"])
def test_nesting_is_as_deep_as_with_json(wrap: Any) -> None:
    plain = json.JSONEncoder(separators=(",", ":"), ensure_ascii=False)
    encoder = StdlibJSONEncoder()
    for depth in (100, 500, 100_000):
        value = _nested(depth, wrap)
        expected = _outcome(lambda v: plain.encode(v).encode("utf-8"), value)
        found = _outcome(encoder.encode_compact, value)
        if isinstance(expected, bytes):  # how deep it may get depends on the version and the stack
            assert found == expected
        else:
            assert depth > 500 and found[0] is expected[0] is RecursionError
        assert encoder.encode_compact([1]) == b"[1]"  # it still works afterwards


def test_a_default_that_never_ends_is_a_recursion_error() -> None:
    encoder = StdlibJSONEncoder(default=lambda _: [Custom()])
    with pytest.raises(RecursionError):
        encoder.encode_compact(Custom())


def test_the_same_value_can_be_encoded_while_it_is_encoded() -> None:
    """From ``default`` and from another thread: no cycle is reported by mistake."""
    shared: dict[str, Any] = {"a": Custom()}
    results: list[bytes] = []

    def default(value: Any) -> Any:
        if threading.current_thread() is threading.main_thread():
            other = threading.Thread(target=lambda: results.append(encoder.encode_compact(shared)))
            other.start()
            other.join()
        return "custom"

    encoder = StdlibJSONEncoder(default=default)
    results.append(encoder.encode_compact(shared))
    assert results == [b'{"a":"custom"}'] * 2


@pytest.mark.parametrize("make", [None, lambda *args: _refuse()])
def test_without_a_usable_c_encoder_json_does_it(monkeypatch: pytest.MonkeyPatch, make: Any) -> None:
    monkeypatch.setattr(serialization._stdlib_json.encoder, "c_make_encoder", make)
    plain = json.JSONEncoder(separators=(",", ":"))
    chosen = serialization._compact_dumps(plain)
    assert chosen == plain.encode


def _refuse() -> Any:
    raise TypeError("make_encoder() takes other arguments")

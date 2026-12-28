"""What handlers, ``__post_init__``, sets and typed dicts get when a body with a model in it is converted."""

from __future__ import annotations

import dataclasses
import json
import logging
from typing import Any, Optional, TypedDict, Union

import pytest

from lauren.testing import TestClient

from .test_nested_model_bodies import GOOD, REFUSED, _app, _body, _frame, _item, model  # noqa: F401

SECRET = {"text": "s3cret"}


def _errors(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == "lauren" and r.levelno == logging.ERROR]


def _status(tp: Any, sent: Any) -> int:
    with TestClient(_app(tp, [], None), raise_server_exceptions=False) as client:
        return client.post(
            "/body", content=json.dumps(sent), headers={"content-type": "application/json"}
        ).status_code


def _holder(item: Any, convert: Any) -> Any:
    def __post_init__(self: Any) -> None:
        self.items = [convert(entry) for entry in self.items]

    return dataclasses.make_dataclass(
        "Order", [("items", list[item])], namespace={"__post_init__": __post_init__}
    )


@pytest.mark.parametrize(
    ("convert", "status", "name"),
    [
        (lambda model: lambda item: model(**item), 422, "TypeError"),
        (lambda model: lambda item: item["text"], 422, "TypeError"),
        (lambda model: lambda item: item.get("text"), 500, "AttributeError"),
        (lambda model: lambda item: {}[item.text], 500, "KeyError"),
    ],
)
def test_a_post_init_written_for_dicts_is_reported_once(
    model: Any,  # noqa: F811
    convert: Any,
    status: int,
    name: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    order = _holder(model, convert(model))
    assert [_status(order, {"items": [SECRET]}) for _ in range(3)] == [status] * 3
    reports = [text for text in _errors(caplog) if "__post_init__" in text]
    assert len(reports) == 1 and f"Order.__post_init__ raised {name}" in reports[0]
    assert "s3cret" not in reports[0]


def test_a_post_init_that_takes_both_works(model: Any) -> None:  # noqa: F811
    order = _holder(model, lambda item: model(**item) if isinstance(item, dict) else item)
    for policy in (None, "legacy"):
        assert _body(order, {"items": [GOOD]}, policy)[0].items == [model(**GOOD)]


def test_a_post_init_that_refuses_a_value_is_not_reported(
    model: Any,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
) -> None:
    def refuse(item: Any) -> Any:
        raise ValueError("no")

    assert _body(_holder(model, refuse), {"items": [GOOD]})[0] == REFUSED
    assert _errors(caplog) == []


def test_a_body_that_is_not_converted_reports_nothing(caplog: pytest.LogCaptureFixture) -> None:
    """The check that ``warn`` runs beside the handler meets converted values, the handler does not."""
    import datetime as dt

    def __post_init__(self: Any) -> None:
        self.at = dt.datetime.fromisoformat(self.at)

    event = dataclasses.make_dataclass(
        "Event", [("at", dt.datetime)], namespace={"__post_init__": __post_init__}
    )
    assert _body(event, {"at": "2026-01-02T00:00:00"})[0].at == dt.datetime(2026, 1, 2)
    assert _errors(caplog) == []


# -- sets -------------------------------------------------------------------------------


@pytest.mark.parametrize("container", [set, frozenset])
def test_a_set_of_an_unhashable_model_is_reported_at_startup(
    model: Any,  # noqa: F811
    container: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    class Row(TypedDict):
        items: container[Optional[Union[model, int]]]  # type: ignore[valid-type]

    Row.__annotations__["items"] = container[Optional[Union[model, int]]]
    for tp in (container[model], list[container[model]], Row):
        caplog.clear()
        _app(tp, [], None)
        text = [r.getMessage() for r in caplog.records if "is not hashable" in r.getMessage()]
        assert any("set of Model" in line and "Use list[Model]" in line for line in text), tp
    # The app starts: what it does is only wrong for bodies with an item.
    assert _body(container[model], [])[0] == container()
    assert _body(container[model], [GOOD])[0] == REFUSED


def test_sets_that_work_are_not_reported(caplog: pytest.LogCaptureFixture) -> None:
    pydantic, msgspec = pytest.importorskip("pydantic"), pytest.importorskip("msgspec")

    class Frozen(pydantic.BaseModel, frozen=True):
        text: str

    class Struct(msgspec.Struct, frozen=True):
        text: str

    class Identity(msgspec.Struct, eq=False):
        text: str

    for item in (Frozen, Struct, Identity):
        for tp in (set[item], dict[str, set[item]]):
            _app(tp, [], None)
        assert [type(entry) for entry in _body(set[item], [{"text": "a"}])[0]] == [item]
    assert "not hashable" not in caplog.text


# -- typed dicts --------------------------------------------------------------------------


@pytest.mark.parametrize("transport", [_body, _item, _frame])
@pytest.mark.parametrize("extra", [None, "ignore", "allow", "forbid"])
def test_undeclared_keys_of_a_typed_dict(transport: Any, extra: str | None, model: Any) -> None:  # noqa: F811
    # Pydantic refuses that of ``typing`` before Python 3.12.
    typing_extensions = pytest.importorskip("typing_extensions")
    row = typing_extensions.TypedDict("row", {"item": model})  # type: ignore[misc]
    if extra is not None:
        row.__pydantic_config__ = {"extra": extra}
    sent = {"item": GOOD, "more": 1}
    expected = {
        None: {"item": model(**GOOD)},
        "ignore": {"item": model(**GOOD)},
        "allow": {"item": model(**GOOD), "more": 1},
        "forbid": REFUSED,
    }[extra]
    assert transport(row, sent)[0] == expected

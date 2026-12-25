"""JSON bodies follow Pydantic's JSON-mode rules, whichever JSON library is installed.

JSON has no dates, UUIDs, sets, ...: a ``strict=True`` model has to accept their JSON form (a string, an array),
as ``model_validate_json`` does. ``model_validate`` on decoded data refuses it.
"""

from __future__ import annotations

import base64
import dataclasses
import datetime as dt
import decimal
import enum
import importlib.util
import json
import logging
import sys
import uuid
from typing import Annotated, Any, Literal, Optional, Union

import pytest

from lauren import Discriminated, Json, JsonCodec, LaurenFactory, Stream, controller, module, post
from lauren.testing import AsyncTestClient
from lauren.types import ContentConfig
from lauren.validation import ValidationPolicy

pydantic = pytest.importorskip("pydantic")
BaseModel, ConfigDict, Field = pydantic.BaseModel, pydantic.ConfigDict, pydantic.Field

ID = "00000000-0000-0000-0000-000000000007"


class Color(enum.Enum):
    RED = "red"


class Event(BaseModel):
    model_config = ConfigDict(strict=True)
    day: dt.date


class Lax(BaseModel):
    day: dt.date


class OneField(BaseModel):
    day: dt.date = Field(strict=True)
    count: int = 0


class Outer(BaseModel):
    event: Event
    more: list[Event] = []


class Cat(BaseModel):
    model_config = ConfigDict(strict=True)
    kind: Literal["cat"]
    born: dt.date


class Dog(BaseModel):
    model_config = ConfigDict(strict=True)
    kind: Literal["dog"]
    born: dt.date


@dataclasses.dataclass
class Holder:
    event: Event


PydanticPet = Annotated[Union[Cat, Dog], Field(discriminator="kind")]
NativePet = Discriminated[Union[Cat, Dog], "kind"]


@pytest.fixture(params=["nothing", "msgspec", "orjson", "stdlib"])
def content(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Any:
    """The app's content policy with one JSON library, or with none installed."""
    name = request.param
    if name == "nothing":
        monkeypatch.setitem(sys.modules, "msgspec", None)
        monkeypatch.setitem(sys.modules, "orjson", None)
        return None
    if name != "stdlib" and importlib.util.find_spec(name) is None:
        pytest.skip(f"{name} is not installed")
    return ContentConfig(codecs=[JsonCodec(backend=name)])


def _client(
    body_type: Any, content: Any, *, seen: list[Any] | None = None, **options: Any
) -> AsyncTestClient:
    async def handle(self: Any, body: Any) -> dict[str, Any]:
        if seen is not None:
            seen.append(body)
        return {"got": repr(body)}

    handle.__annotations__["body"] = body_type
    app = module(controllers=[controller("/")(type("Api", (), {"handle": post("/")(handle)}))])(
        type("App", (), {})
    )
    return AsyncTestClient(LaurenFactory.create(app, content=content, **options))


async def _send(client: AsyncTestClient, body: Any) -> Any:
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    return await client.post("/", content=raw, headers={"content-type": "application/json"})


DAY = {"day": "2026-01-02"}
CAT = {"kind": "cat", "born": "2026-01-02"}


@pytest.mark.parametrize(
    ("body_type", "body"),
    [
        (Event, DAY),
        (Json[Event], DAY),
        (OneField, DAY),
        (Outer, {"event": DAY, "more": [DAY]}),
        (Json[PydanticPet], CAT),
        (Json[NativePet], CAT),
    ],
    ids=["implicit", "Json", "strict field", "nested", "pydantic union", "native union"],
)
async def test_a_strict_model_accepts_a_date_whatever_is_installed(
    body_type: Any, body: Any, content: Any
) -> None:
    seen: list[Any] = []
    response = await _send(_client(body_type, content, seen=seen), body)
    assert response.status_code == 200, response.text
    assert "datetime.date(2026, 1, 2)" in response.json()["got"]
    assert isinstance(seen[0], BaseModel)


@pytest.mark.parametrize("policy", ["warn", "enforce"])
@pytest.mark.parametrize(
    ("body_type", "body"),
    [
        (Json[list[Event]], [DAY, DAY]),
        (Json[dict[str, Event]], {"a": DAY}),
        (Json[Optional[Event]], DAY),
        (Json[Union[Event, int]], DAY),
        (Json[Holder], {"event": DAY}),
        (Json[NativePet], CAT),
        (Json[list[NativePet]], [CAT]),
    ],
    ids=["list", "dict", "optional", "union", "dataclass", "native union", "list of unions"],
)
async def test_strict_models_inside_other_types(
    body_type: Any, body: Any, policy: str, content: Any, caplog: pytest.LogCaptureFixture
) -> None:
    client = _client(body_type, content, validation=ValidationPolicy(stdlib_models=policy))
    with caplog.at_level(logging.WARNING):
        response = await _send(client, body)
    assert response.status_code == 200, response.text
    assert "would reject" not in caplog.text
    if policy == "enforce":
        assert "datetime.date(2026, 1, 2)" in response.json()["got"]


@pytest.mark.parametrize(
    ("field_type", "sent", "expected"),
    [
        (dt.date, "2026-01-02", dt.date(2026, 1, 2)),
        (dt.datetime, "2026-01-02T03:04:05", dt.datetime(2026, 1, 2, 3, 4, 5)),
        (dt.time, "03:04:05", dt.time(3, 4, 5)),
        (dt.timedelta, "PT5S", dt.timedelta(seconds=5)),
        (bytes, "abc", b"abc"),
        (decimal.Decimal, "1.10", decimal.Decimal("1.10")),
        (uuid.UUID, ID, uuid.UUID(ID)),
        (Color, "red", Color.RED),
        (set[int], [1, 2], {1, 2}),
        (frozenset[int], [1], frozenset({1})),
        (tuple[int, str], [1, "a"], (1, "a")),
        (dict[int, int], {"1": 2}, {1: 2}),
    ],
    ids=str,
)
async def test_every_type_json_has_no_form_for(
    field_type: Any, sent: Any, expected: Any, content: Any
) -> None:
    model = pydantic.create_model("M", __config__=ConfigDict(strict=True), value=(field_type, ...))
    try:
        model.model_validate_json(json.dumps({"value": sent}))
    except pydantic.ValidationError:
        pytest.skip("this Pydantic refuses it in JSON itself")  # 2.0: non-string dict keys
    seen: list[Any] = []
    for body_type in (Json[model], Json[list[model]]):
        client = _client(body_type, content, seen=seen, validation=ValidationPolicy(stdlib_models="enforce"))
        body = {"value": sent}
        response = await _send(client, body if body_type == Json[model] else [body])
        assert response.status_code == 200, response.text
    assert [seen[0].value, seen[1][0].value] == [expected, expected]
    assert type(seen[0].value) is type(expected)


@pytest.mark.parametrize("sent", ["1", 1.5, True, None, [1]])
async def test_strict_still_refuses_what_json_can_express(sent: Any, content: Any) -> None:
    model = pydantic.create_model("M", __config__=ConfigDict(strict=True), n=(int, ...), day=(dt.date, ...))
    for body_type in (Json[model], Json[list[model]]):
        client = _client(body_type, content, validation=ValidationPolicy(stdlib_models="enforce"))
        body = {"n": sent, "day": "2026-01-02"}
        one = body_type == Json[model]
        response = await _send(client, body if one else [body])
        assert response.status_code == 422
        # The date is fine, so only the number may be reported.
        issues = response.json()["error"]["detail"]["issues"]
        where = ["body", "n"] if one else ["body", 0, "n"]
        assert [(i["loc"], i["type"], i["msg"]) for i in issues] == [
            (where, "int_type", "Input should be a valid integer")
        ]


async def test_the_errors_of_a_strict_model(content: Any) -> None:
    model = pydantic.create_model(
        "M", __config__=ConfigDict(strict=True), day=(dt.date, ...), ids=(set[int], ...), inner=(Event, ...)
    )
    response = await _send(_client(Json[model], content), {"day": "x", "ids": [1, "a"], "inner": 5})
    detail = response.json()["error"]["detail"]
    assert [(i["loc"], i["type"]) for i in detail["issues"]] == [
        (["body", "day"], "date_parsing"),
        (["body", "ids", 1], "int_type"),
        (["body", "inner"], "model_type"),
    ]
    # Wording that Pydantic changes between its modes stays the one lauren always used.
    assert detail["issues"][2]["msg"] == "Input should be a valid dictionary or instance of Event"
    kinds = ("date_parsing", "int_type", "model_type")
    assert len(detail["errors"]) == 3
    assert all(f"'type': '{kind}'" in error for kind, error in zip(kinds, detail["errors"]))


async def test_a_model_whose_names_resolve_after_startup(content: Any) -> None:
    class Node(BaseModel):
        model_config = ConfigDict(strict=True)
        day: dt.date
        child: Optional["Later"] = None  # type: ignore[name-defined]  # noqa: F821

    client = _client(Json[Node], content)
    Node.model_rebuild(_types_namespace={"Later": Event, "Optional": Optional, "dt": dt})
    response = await _send(client, {**DAY, "child": DAY})
    assert response.status_code == 200, response.text


async def test_a_lax_model_reports_the_same_errors_as_before(content: Any) -> None:
    class Many(BaseModel):
        day: dt.date
        ids: set[int]
        inner: Lax
        took: dt.timedelta

    response = await _send(_client(Json[Many], content), {"day": 10**30, "ids": 1, "inner": 5, "took": "x"})
    error = response.json()["error"]
    assert (response.status_code, error["code"]) == (422, "extractor_error")
    assert [(i["loc"][1], i["type"]) for i in error["detail"]["issues"]] == [
        ("day", "date_from_datetime_parsing"),
        ("ids", "set_type"),
        ("inner", "model_type"),
        ("took", "time_delta_parsing"),
    ]
    messages = [i["msg"] for i in error["detail"]["issues"]]
    assert messages[1:3] == [
        "Input should be a valid set",
        "Input should be a valid dictionary or instance of Lax",
    ]
    assert messages[3].startswith("Input should be a valid timedelta")


class Loose(BaseModel):
    model_config = ConfigDict(extra="allow")
    value: Any = None


class StrictLoose(Loose):
    model_config = ConfigDict(strict=True)


@pytest.mark.parametrize("model", [Loose, StrictLoose])
@pytest.mark.parametrize(
    ("raw", "value"),
    [
        (b'{"value": 1, "value": 2}', 2),
        (b'{"value": {"a": 1, "a": 2}}', {"a": 2}),
        (b'{"value": 123456789012345678901234567890}', 123456789012345678901234567890),
        (b'{"value": NaN}', "nan"),
        (b'{"value": -Infinity}', float("-inf")),
        ('{"value": "é"}'.encode("utf-16"), "é"),
        (b'{"value": "\\ud800"}', "\ud800"),
        (b'{"value": ' + b"[" * 300 + b"]" * 300 + b"}", "deep"),
    ],
    ids=["duplicate", "nested duplicate", "big int", "nan", "infinity", "utf-16", "lone surrogate", "deep"],
)
async def test_documents_only_some_parsers_accept(raw: bytes, value: Any, model: Any, content: Any) -> None:
    if (
        content is not None
        and content.codecs[0].backend == "orjson"
        and value == 123456789012345678901234567890
    ):
        pytest.skip("orjson reads it as a float: documented")
    seen: list[Any] = []
    response = await _send(_client(Json[model], content, seen=seen), raw)
    assert response.status_code == 200, response.text
    if value == "nan":
        assert seen[0].value != seen[0].value
    elif value == "deep":
        assert isinstance(seen[0].value, list)
    else:
        assert seen[0].value == value


@pytest.mark.parametrize(
    "raw", [b"{", b'{"day": }', b"{'day': 1}", b'{"day": 01}', b"\xff{}", b"[1,]", b"{} x"]
)
async def test_malformed_json_is_reported_by_the_stdlib(raw: bytes, content: Any) -> None:
    got = []
    for model in (Event, Lax):
        response = await _send(_client(Json[model], content), raw)
        error = response.json()["error"]
        assert (response.status_code, error["detail"]["reason"]) == (422, "malformed_body")
        assert [i["type"] for i in error["detail"]["issues"]] == ["json_invalid"]
        got.append(error)
    try:
        json.loads(raw)
    except ValueError as exc:
        assert all(str(exc) in error["message"] for error in got)


@pytest.mark.parametrize("backend", ["auto", "stdlib"])
async def test_a_codec_of_the_application_decodes_and_strict_models_still_read_json(backend: str) -> None:
    class Shouting(JsonCodec):
        def decode(self, data: bytes) -> Any:
            return super().decode(data.lower())

    client = _client(Json[Cat], ContentConfig(codecs=[Shouting(backend=backend)]))
    response = await _send(client, b'{"KIND": "CAT", "BORN": "2026-01-02"}')
    assert response.status_code == 200, response.text


async def test_base64_bytes_are_decoded_whatever_is_installed(content: Any) -> None:
    if tuple(int(p) for p in pydantic.VERSION.split(".")[:2]) < (2, 9):
        pytest.skip("val_json_bytes='base64' is not reliable")

    class Blob(BaseModel):
        model_config = ConfigDict(val_json_bytes="base64")
        data: bytes

    seen: list[Any] = []
    sent = {"data": base64.b64encode(b"\xff\x00").decode()}
    policy = ValidationPolicy(stdlib_models="enforce")
    assert (await _send(_client(Json[Blob], content, seen=seen), sent)).status_code == 200
    assert (
        await _send(_client(Json[list[Blob]], content, seen=seen, validation=policy), [sent])
    ).status_code == 200
    assert seen[0].data == seen[1][0].data == b"\xff\x00"
    assert (await _send(_client(Json[Blob], content), {"data": "!"})).status_code == 422


async def test_stream_items_are_json_too() -> None:
    async def handle(self: Any, body: Any) -> dict[str, Any]:
        return {"got": [repr(item.day) async for item in body]}

    handle.__annotations__["body"] = Stream[Event]
    app = module(controllers=[controller("/")(type("Api", (), {"handle": post("/")(handle)}))])(
        type("App", (), {})
    )
    client = AsyncTestClient(LaurenFactory.create(app))
    lines = b'{"day": "2026-01-02"}\n{"day": "2026-01-03"}\n'
    response = await client.post("/", content=lines, headers={"content-type": "application/x-ndjson"})
    assert response.status_code == 200, response.text
    assert response.json()["got"] == ["datetime.date(2026, 1, 2)", "datetime.date(2026, 1, 3)"]


async def test_queries_and_other_formats_keep_their_rules() -> None:
    msgspec = pytest.importorskip("msgspec")
    from lauren import Query, get
    from lauren.codecs import MsgpackCodec

    @controller("/")
    class Api:
        @get("/q")
        async def query(self, q: Query[OneField]) -> dict[str, Any]:
            return {}

        @post("/m", consumes=["application/msgpack"])
        async def pack(self, body: Json[Event]) -> dict[str, Any]:
            return {}

    Api.query.__annotations__["q"], Api.pack.__annotations__["body"] = Query[OneField], Json[Event]

    @module(controllers=[Api])
    class App: ...

    client = AsyncTestClient(LaurenFactory.create(App, content=ContentConfig(codecs=[MsgpackCodec()])))
    assert (await client.get("/q?day=2026-01-02")).status_code == 422
    sent = msgspec.msgpack.encode(DAY)
    response = await client.post("/m", content=sent, headers={"content-type": "application/msgpack"})
    assert response.status_code == 422

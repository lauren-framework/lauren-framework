"""A tuple that came with the request does not set the status or headers of the response; one the handler makes does."""

from __future__ import annotations

import dataclasses
import gc
import json
from collections.abc import Callable
from typing import Annotated, Any, NamedTuple, NewType, Optional, TypedDict, Union

import pytest

from lauren import (
    Accepted,
    ContentConfig,
    Cookie,
    Created,
    Depends,
    Form,
    Header,
    Json,
    LaurenFactory,
    MergePatch,
    MsgpackCodec,
    Path,
    Query,
    Stream,
    controller,
    get,
    injectable,
    module,
    patch,
    post,
)
from lauren._schema._received import Received, Types, watch
from lauren.testing import TestClient
from lauren.validation import ValidationPolicy

pydantic = pytest.importorskip("pydantic")
msgspec = pytest.importorskip("msgspec")

Pair = tuple[str, int]
Triple = tuple[str, int, dict[str, str]]


class Model(pydantic.BaseModel):
    pair: Pair


class Full(pydantic.BaseModel):
    pair: Triple


class Outer(pydantic.BaseModel):
    inner: dict[str, list[Model]]


class Root(pydantic.RootModel[Pair]):
    pass


#: Old versions of Pydantic do not read this annotation as text, which ``from __future__ import annotations`` makes of it.
Typed: Any = type(
    "Typed",
    (pydantic.BaseModel,),
    {
        "__module__": __name__,
        "__annotations__": {"__pydantic_extra__": dict[str, Pair]},
        "model_config": pydantic.ConfigDict(extra="allow"),
    },
)


class Record(msgspec.Struct):
    pair: Pair


@dataclasses.dataclass
class Data:
    pair: Pair


@dataclasses.dataclass(slots=True, frozen=True)
class Slotted:
    pair: Pair


class Mapped(TypedDict):
    pair: Pair


class Named(NamedTuple):
    pair: Pair
    n: int = 0


Alias = NewType("Alias", Model)


def _pair(value: Any) -> Any:
    return value.pair


def _same(value: Any) -> Any:
    return value


def _key(value: Any) -> Any:
    return value["pair"]


JSON, LINES = {"content-type": "application/json"}, {"content-type": "application/x-ndjson"}
FORM = {"content-type": "application/x-www-form-urlencoded"}
PAIR: list[Any] = ["a", 404]
FULL: list[Any] = [*PAIR, {"x-injected": "yes", "content-type": "text/html"}]


def _app(tp: Any, handler: Any, *, route: Any = post, path: str = "/x", **options: Any) -> Any:
    handler.__annotations__ = {"v": tp, **options.pop("returns", {})}
    routes = controller("/")(type("Routes", (), {"handler": route(path)(handler)}))
    app_module = module(controllers=[routes], providers=options.pop("providers", []))
    return LaurenFactory.create(app_module(type("AppModule", (), {})), **options)


def _returns(answer: Callable[[Any], Any]) -> Any:
    async def handler(self: Any, v: Any) -> Any:
        return answer(v)

    return handler


def _ask(app: Any, method: str = "POST", url: str = "/x", **request: Any) -> Any:
    with TestClient(app, raise_server_exceptions=False) as client:
        return client.request(method, url, **request)


def _json(tp: Any, sent: Any, answer: Any = _same, **options: Any) -> Any:
    return _ask(_app(tp, _returns(answer), **options), content=json.dumps(sent).encode(), headers=JSON)


POLICIES = pytest.mark.parametrize("policy", ["warn", "enforce", "legacy"])


def _policy(name: str) -> dict[str, Any]:
    return {"validation": ValidationPolicy(stdlib_models=name)}


@POLICIES
@pytest.mark.parametrize(
    ("tp", "sent", "answer", "expected"),
    [
        (Json[Pair], PAIR, _same, PAIR),
        (Json[tuple[Union[str, int], ...]], PAIR, _same, PAIR),
        (Json[Optional[Pair]], PAIR, _same, PAIR),
        (Json[Triple], FULL, _same, FULL),
        (Json[Model], {"pair": PAIR}, _pair, PAIR),
        (Json[Alias], {"pair": PAIR}, _pair, PAIR),
        (Json[Full], {"pair": FULL}, _pair, FULL),
        (Json[Record], {"pair": PAIR}, _pair, PAIR),
        (Json[Data], {"pair": PAIR}, _pair, PAIR),
        (Json[Slotted], {"pair": PAIR}, _pair, PAIR),
        (Json[Mapped], {"pair": PAIR}, _key, PAIR),
        (Json[Mapped], {"pair": PAIR}, lambda v: v.pop("pair"), PAIR),
        (Json[Named], {"pair": PAIR}, lambda v: _key(v) if isinstance(v, dict) else v.pair, PAIR),
        (Json[Root], PAIR, lambda v: v.root, PAIR),
        (Json[Typed], {"k": PAIR}, lambda v: v.k, PAIR),
        (Json[Outer], {"inner": {"k": [{"pair": PAIR}]}}, lambda v: v.inner["k"].pop().pair, PAIR),
    ],
)
def test_a_tuple_of_a_json_body(tp: Any, sent: Any, answer: Any, expected: Any, policy: str) -> None:
    response = _json(tp, sent, answer, **_policy(policy))
    assert (response.status_code, response.json()) == (200, expected)
    assert "x-injected" not in response.headers
    assert response.headers["content-type"].startswith("application/json")


NUMBERS = ["1", "404"]


@POLICIES
@pytest.mark.parametrize(
    ("tp", "url", "headers", "answer"),
    [
        (Query[Pair], "/x?v=1&v=404", {}, _same),
        (Query[tuple[int, ...]], "/x?v=1&v=404", {}, _same),
        (Query[Model], "/x?pair=1&pair=404", {}, _pair),
        (Query[Record], "/x?pair=1&pair=404", {}, _pair),
        (Query[Data], "/x?pair=1&pair=404", {}, _pair),
        (Header[Pair], "/x", {"v": "1,404"}, _same),
        (Cookie[Pair], "/x", {"cookie": "v=1,404"}, _same),
    ],
)
def test_a_tuple_of_the_url_or_headers(tp: Any, url: str, headers: Any, answer: Any, policy: str) -> None:
    response = _ask(_app(tp, _returns(answer), route=get, **_policy(policy)), "GET", url, headers=headers)
    assert response.status_code == 200 and list(map(str, response.json())) == NUMBERS


@POLICIES
def test_a_tuple_of_the_path(policy: str) -> None:
    app = _app(Path[Pair], _returns(_same), route=get, path="/x/{v}", **_policy(policy))
    response = _ask(app, "GET", "/x/1,404")
    assert response.status_code == 200 and list(map(str, response.json())) == NUMBERS


@POLICIES
@pytest.mark.parametrize(
    ("tp", "sent", "answer"),
    [
        (Form[Model], b"pair=1&pair=404", _pair),
        (Form[Data], b"pair=1&pair=404", _pair),
        (Form[Pair], b"v=1&v=404", _same),
    ],
)
def test_a_tuple_of_a_form(tp: Any, sent: bytes, answer: Any, policy: str) -> None:
    response = _ask(_app(tp, _returns(answer), **_policy(policy)), content=sent, headers=FORM)
    assert response.status_code == 200 and list(map(str, response.json())) == NUMBERS


@POLICIES
@pytest.mark.parametrize(("tp", "sent", "answer"), [(Pair, PAIR, _same), (Model, {"pair": PAIR}, _pair)])
def test_a_tuple_of_a_stream(tp: Any, sent: Any, answer: Any, policy: str) -> None:
    async def first(self: Any, v: Any) -> Any:
        items = [item async for item in v]
        assert len(items) == 2000
        return answer(items[0])

    response = _ask(
        _app(Stream[tp], first, **_policy(policy)),
        content=(json.dumps(sent) + "\n").encode() * 2000,
        headers=LINES,
    )
    assert (response.status_code, response.json()) == (200, PAIR)


@POLICIES
def test_a_tuple_of_a_merge_patch(policy: str) -> None:
    app = _app(
        MergePatch[Model],
        _returns(lambda v: v.apply(Model(pair=("z", 1))).pair),
        route=patch,
        **_policy(policy),
    )
    response = _ask(
        app,
        "PATCH",
        content=json.dumps({"pair": PAIR}).encode(),
        headers={"content-type": "application/merge-patch+json"},
    )
    assert (response.status_code, response.json()) == (200, PAIR)


def test_a_sync_handler() -> None:
    def handler(self: Any, v: Any) -> Any:
        return v

    response = _ask(_app(Query[tuple[int, ...]], handler, route=get), "GET", "/x?v=1&v=404")
    assert (response.status_code, response.json()) == (200, [1, 404])


@pytest.mark.parametrize(("wrap", "status"), [(lambda v: (v, 201), 201), (Created, 201), (Accepted, 202)])
def test_as_the_body_of_another_answer(wrap: Any, status: int) -> None:
    response = _json(Json[Full], {"pair": FULL}, lambda v: wrap(v.pair))
    assert (response.status_code, response.json()) == (status, FULL)
    assert "x-injected" not in response.headers


def test_with_a_declared_status_a_contract_and_another_media_type() -> None:
    async def declared(self: Any, v: Any) -> Any:
        return v.pair

    app = _app(
        Json[Full], declared, returns={"return": Annotated[list[Any], None]}, response_validation="strict"
    )
    response = _ask(app, content=json.dumps({"pair": FULL}).encode(), headers=JSON)
    assert (response.status_code, response.json()) == (200, FULL)
    content = ContentConfig(
        codecs=[MsgpackCodec()], default_produces=("application/msgpack", "application/json")
    )
    app = _app(Json[Model], _returns(_pair), content=content)
    response = _ask(
        app, content=json.dumps({"pair": PAIR}).encode(), headers={**JSON, "accept": "application/msgpack"}
    )
    assert response.status_code == 200 and msgspec.msgpack.decode(response.content) == PAIR


# ---------------------------------------------------------------------------
# What the handler decides
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("answer", "status", "body"),
    [
        (lambda v: ({"ok": 1}, 201), 201, {"ok": 1}),
        (lambda v: (v.pair[0], v.pair[1]), 404, None),
        (lambda v: ([v.pair], 202), 202, [PAIR]),
        (lambda v: (v, 203, {"x-own": "1"}), 203, {"pair": PAIR}),
    ],
)
def test_a_tuple_the_handler_makes_keeps_its_meaning(answer: Any, status: int, body: Any) -> None:
    response = _json(Json[Model], {"pair": PAIR}, answer)
    assert response.status_code == status and (body is None or response.json() == body)
    assert response.headers.get("x-own") == ("1" if status == 203 else None)


def test_a_tuple_of_a_dependency_keeps_its_meaning() -> None:
    @injectable()
    class Answers:
        busy = ({"error": "busy"}, 503)

    async def handler(self: Any, v: Any) -> Any:
        return v.busy

    assert _ask(_app(Depends[Answers], handler, providers=[Answers])).status_code == 503


@pytest.mark.parametrize("status", [0, 99, 1000, 99999, -1, True])
@pytest.mark.parametrize("options", [{}, {"returns": {"return": dict}, "response_validation": "strict"}])
def test_a_status_nobody_can_send_is_an_error(status: int, options: Any) -> None:
    assert _json(Json[Model], {"pair": PAIR}, lambda v: ({}, status), **dict(options)).status_code == 500


@pytest.mark.parametrize(
    "headers", [{"x-a": "1\r\nset-cookie: a=b"}, {"x-a\r\nb": "1"}, {"x a": "1"}, {"x-a": 1}]
)
def test_headers_nobody_can_send_are_an_error(headers: Any) -> None:
    response = _json(Json[Model], {"pair": PAIR}, lambda v: ({}, 200, headers))
    assert response.status_code == 500 and "set-cookie" not in response.headers


# ---------------------------------------------------------------------------
# Costs
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("tp", "expected"),
    [
        (Json[dict], ()),
        (Json[list[dict[str, Any]]], ()),
        (Query[int], ()),
        (Stream[dict], ()),
        (Json[Outer], ("v",)),
        (Json[Typed], ("v",)),
        (Stream[Slotted], ("v",)),
    ],
)
def test_only_parameters_that_can_have_a_tuple_are_watched(tp: Any, expected: Any) -> None:
    app = _app(tp, _returns(lambda v: {}))
    compiled = next(h for h in app._handlers.values() if h.path_template == "/x")
    found = watch(compiled.extractions, Types())
    assert (() if found is None else found.names) == expected


def test_a_stream_without_end_does_not_fill_the_memory() -> None:
    received, kept = Received([]), []
    types = Types()
    node = types.node(Model)
    for number in range(20_000):
        item = Model(pair=("a", number))
        received.note(node, types.ways(node), item, 10)
        if number % 100 == 0:
            kept.append(item)
        del item
    gc.collect()
    assert len(received._later) < 1000
    assert all(type(received.as_data(item.pair)) is list for item in kept)


@pytest.mark.skipif(pydantic.VERSION.startswith("2.0."), reason="Pydantic 2.0 cannot read the type")
def test_metadata_that_cannot_be_hashed_does_not_stop_the_app() -> None:
    class Entry(pydantic.BaseModel):
        sizes: dict[str, Annotated[int, {"unit": "ms"}, ["note"]]] = {}
        pairs: dict[str, Annotated[Pair, {"unit": "ms"}]] = {}

    @controller("/")
    class Items:
        @post("/")
        async def plain(self, body: Json[dict[str, Annotated[int, {"unit": "ms"}]]]) -> Any:
            return body

        @post("/pair")
        async def pair(self, body: Json[Entry]) -> Any:
            return body.pairs["a"]

    Items.plain.__annotations__["body"] = Json[dict[str, Annotated[int, {"unit": "ms"}]]]
    Items.pair.__annotations__["body"] = Json[Entry]

    @module(controllers=[Items])
    class App:
        pass

    client = TestClient(LaurenFactory.create(App))
    assert client.post("/", json={"a": 1}).json() == {"a": 1}
    response = client.post("/pair", json={"pairs": {"a": ["x", 404]}})
    assert (response.status_code, response.json()) == (200, ["x", 404])

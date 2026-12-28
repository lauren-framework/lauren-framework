"""``Annotated`` metadata can be anything, also a ``dict``, which has no hash."""

from __future__ import annotations

import dataclasses
from typing import Annotated, Any, NamedTuple, Optional, TypedDict, Union

import pytest

from lauren import (
    Cookie,
    Form,
    Header,
    Json,
    LaurenFactory,
    Path,
    Query,
    Stream,
    controller,
    get,
    module,
    post,
)
from lauren.exceptions import UnresolvableParameterError
from lauren.testing import TestClient
from lauren.validation import ValidationPolicy

Size = Annotated[int, {"unit": "ms"}, ["note"]]
Hashable = Annotated[int, "note"]


@dataclasses.dataclass
class Data:
    sizes: list[Size]


class Mapped(TypedDict):
    sizes: list[Size]


class Named(NamedTuple):
    sizes: list[Size]


def _client(routes: type, policy: str, **options: Any) -> TestClient:
    app_module = module(controllers=[controller("/")(routes)])(type("AppModule", (), {}))
    return TestClient(
        LaurenFactory.create(
            app_module,
            validation=ValidationPolicy(stdlib_models=policy),
            openapi_url="/openapi.json",
            **options,
        )
    )


def _single(
    tp: Any, policy: str, *, method: Any = post, path: str = "/x", answer: Any = None, **options: Any
) -> Any:
    async def handler(self: Any, v: Any) -> Any:
        return v if answer is None else answer(v)

    handler.__annotations__ = {"v": tp, "return": options.pop("returns", Any)}
    return _client(type("Routes", (), {"handler": method(path)(handler)}), policy, **options)


POLICIES = pytest.mark.parametrize("policy", ["warn", "enforce", "legacy"])


@POLICIES
@pytest.mark.parametrize(
    ("tp", "same"),
    [
        (list[Size], list[Hashable]),
        (Optional[list[Size]], Optional[list[Hashable]]),
        (tuple[Size, ...], tuple[Hashable, ...]),
        (Annotated[list[Size], {}], list[Hashable]),
    ],
)
def test_query(tp: Any, same: Any, policy: str) -> None:
    answers = []
    for item in (tp, same):
        client = _single(Query[item], policy, method=get, answer=list)
        response = client.get("/x?v=1&v=2")
        parameters = client.get("/openapi.json").json()["paths"]["/x"]["get"]["parameters"]
        answers.append((response.status_code, response.json(), parameters))
    assert answers[0] == answers[1]
    assert answers[0][0] == 200


@POLICIES
def test_header_cookie_and_path(policy: str) -> None:
    sent = [
        (Header, "/x", {"headers": {"v": "1,2"}}, "/x"),
        (Cookie, "/x", {"headers": {"cookie": "v=1,2"}}, "/x"),
        (Path, "/x/1,2", {}, "/x/{v}"),
    ]
    for marker, url, request, path in sent:
        with_metadata = _single(marker[list[Size]], policy, method=get, path=path).get(url, **request)
        without = _single(marker[list[Hashable]], policy, method=get, path=path).get(url, **request)
        assert (with_metadata.status_code, with_metadata.json()) == (without.status_code, without.json())


@POLICIES
def test_form(policy: str) -> None:
    for tp, answer, field in ((list[Size], list, "v"), (Data, lambda v: v.sizes, "sizes")):
        response = _single(Form[tp], policy, answer=answer).post(
            "/x",
            content=f"{field}=1&{field}=2".encode(),
            headers={"content-type": "application/x-www-form-urlencoded"},
        )
        assert [int(item) for item in response.json()] == [1, 2]


@POLICIES
@pytest.mark.parametrize(
    ("tp", "sent"),
    [
        (list[Size], [1, 2]),
        (dict[str, Size], {"a": 1}),
        (set[Size], [1]),
        (Union[list[Size], str], [1]),
        (Data, {"sizes": [1]}),
        (list[Data], [{"sizes": [1]}]),
        (Mapped, {"sizes": [1]}),
        (Named, {"sizes": [1]}),
    ],
)
def test_json(tp: Any, sent: Any, policy: str) -> None:
    client = _single(Json[tp], policy, answer=lambda v: ["ok"])
    assert client.post("/x", json=sent).json() == ["ok"]
    if policy == "enforce":
        assert client.post("/x", json={"sizes": ["no"], "a": "no"}).status_code == 422


@pytest.mark.parametrize("mode", ["filter", "strict"])
def test_return_types(mode: str) -> None:
    client = _single(
        Query[int], "warn", method=get, answer=lambda v: [v], returns=list[Size], response_validation=mode
    )
    assert client.get("/x?v=1").json() == [1]


def test_stream() -> None:
    async def handler(self: Any, v: Any) -> Any:
        return [item async for item in v]

    handler.__annotations__ = {"v": Stream[list[Size]]}
    client = _client(type("Routes", (), {"handler": post("/x")(handler)}), "enforce")
    response = client.post("/x", content=b"[1]\n[2]\n", headers={"content-type": "application/x-ndjson"})
    assert response.json() == [[1], [2]]


def test_a_parameter_without_a_marker() -> None:
    assert _single(Size, "warn", method=get).get("/x?v=1").json() == 1
    for tp in (list[Size], list[Hashable]):  # as before, only a plain ``list[int]`` needs no marker
        with pytest.raises(UnresolvableParameterError):
            _single(tp, "warn", method=get)

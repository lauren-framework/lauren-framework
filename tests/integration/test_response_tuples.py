"""``response_tuples="data"``: a returned tuple is never a status, whatever is in it and wherever it is returned."""

import dataclasses
import json
from http import HTTPStatus
from types import FunctionType
from typing import Annotated, Any, Generic, Literal, NamedTuple, Optional, TypeVar, Union

import pytest

from lauren import (
    AppOptions,
    Accepted,
    ContentConfig,
    Created,
    Json,
    Lauren,
    LaurenFactory,
    MsgpackCodec,
    Ok,
    Response,
    StreamingResponse,
    controller,
    exception_handler,
    get,
    interceptor,
    module,
    post,
    use_exception_handlers,
    use_interceptors,
)
from lauren.exceptions import DecoratorUsageError, StartupError
from lauren.reflect import get_all_routes
from lauren.testing import TestClient

DATA = {"response_tuples": "data"}
PAIR = ("a", 404)
FULL = ("<b>", 200, {"content-type": "text/html", "x-injected": "1"})


@dataclasses.dataclass
class User:
    id: int


def _app(
    handler: Any, *, returns: Any = None, route: Any = None, decorate: Any = None, **options: Any
) -> Any:
    annotations = {name: hint for name, hint in handler.__annotations__.items() if name != "return"}
    # A copy: each app has its own route.
    handler = FunctionType(handler.__code__, handler.__globals__, closure=handler.__closure__)
    handler.__annotations__ = {**annotations, "return": returns} if returns is not None else annotations
    routes = controller("/")(type("Routes", (), {"handler": (route or get("/x"))(handler)}))
    routes = decorate(routes) if decorate is not None else routes
    app_module = module(controllers=[routes])(type("AppModule", (), {}))
    return LaurenFactory.create(app_module, **{**DATA, **options})


def _returns(value: Any) -> Any:
    async def handler(self: Any) -> Any:
        return value

    return handler


def _get(app: Any, **headers: str) -> Any:
    return TestClient(app, raise_server_exceptions=False).get("/x", headers=headers)


def _is_data(response: Any, value: Any, status: int = 200) -> None:
    assert (response.status_code, response.json()) == (status, json.loads(json.dumps(value)))
    assert response.headers["content-type"].startswith("application/json")
    assert "x-injected" not in response.headers


# -- requests ------------------------------------------------------------------------------


@pytest.mark.parametrize("value", [PAIR, FULL, (None, 404), ("a", 42), ({"a": 1}, 201), (PAIR, 201)])
def test_a_returned_tuple_is_data(value: Any) -> None:
    _is_data(_get(_app(_returns(value))), value)
    if value != ("a", 42):  # no status at all
        assert _get(_app(_returns(value), response_tuples="status")).status_code == value[1]


def test_a_declared_status_stays() -> None:
    _is_data(_get(_app(_returns(FULL), route=get("/x", status_code=202))), FULL, 202)


@pytest.mark.parametrize(("wrap", "status"), [(Ok, 200), (Created, 201), (Accepted, 202)])
def test_typed_results_and_responses_set_the_status(wrap: Any, status: int) -> None:
    _is_data(_get(_app(_returns(wrap(FULL)))), FULL, status)
    _is_data(_get(_app(_returns(wrap(FULL)), returns=wrap[tuple[str, int, dict[str, str]]])), FULL, status)
    response = _get(_app(_returns(wrap("a", headers={"x-own": "1"}))))
    assert (response.status_code, response.headers["x-own"]) == (status, "1")
    assert _get(_app(_returns(Response.json({}, status=418)))).status_code == 418


@pytest.mark.parametrize("mode", ["off", "filter", "strict"])
@pytest.mark.parametrize("value", [PAIR, FULL])
def test_response_validation_sees_the_whole_tuple(mode: str, value: Any) -> None:
    model = tuple[str, int] if value is PAIR else tuple[str, int, dict[str, str]]
    route = get("/x", response_model=model)
    _is_data(_get(_app(_returns(value), route=route, response_validation=mode)), value)
    _is_data(_get(_app(_returns(Ok(value)), returns=Ok[model], response_validation=mode)), value)
    if mode == "strict":
        response = _get(_app(_returns(("a", "b", "c")), route=route, response_validation=mode))
        assert response.json()["error"]["code"] == "response_validation_error"


@pytest.mark.parametrize("value", [PAIR, (None, 404), FULL])
@pytest.mark.parametrize("declared", [None, 202])
def test_a_negotiated_response(value: Any, declared: Any) -> None:
    msgspec = pytest.importorskip("msgspec")
    content = ContentConfig(
        codecs=[MsgpackCodec()], default_produces=("application/msgpack", "application/json")
    )
    app = _app(_returns(value), route=get("/x", status_code=declared), content=content)
    response = _get(app, accept="application/msgpack")
    assert response.status_code == (declared or 200)
    assert response.headers["content-type"] == "application/msgpack"
    assert msgspec.msgpack.decode(response.content) == json.loads(json.dumps(value))


class Refused(Exception):
    pass


@exception_handler(Refused)
class Catches:
    async def catch(self, exc: Exception, request: Any) -> Any:
        return exc.args[0]


@exception_handler(Refused)
def catches(exc: Exception, request: Any) -> Any:
    return exc.args[0]


@interceptor()
class Replaces:
    async def intercept(self, ctx: Any, call_handler: Any) -> Any:
        await call_handler.handle()
        return FULL


@pytest.mark.parametrize("handler", [Catches, catches])
@pytest.mark.parametrize("everywhere", [False, True])
def test_the_tuple_of_an_exception_handler(handler: Any, everywhere: bool) -> None:
    async def refuse(self: Any) -> Any:
        raise Refused(FULL)

    if everywhere:
        app = _app(refuse, global_exception_handlers=[handler])
    else:
        app = _app(refuse, decorate=use_exception_handlers(handler))
    _is_data(_get(app), FULL)


def test_the_tuple_of_an_interceptor() -> None:
    _is_data(_get(_app(_returns({}), decorate=use_interceptors(Replaces))), FULL)
    _is_data(_get(_app(_returns({}), global_interceptors=[Replaces])), FULL)


def test_the_items_of_a_stream() -> None:
    async def items(self: Any) -> Any:
        async def give() -> Any:
            yield PAIR

        return give()

    response = _get(_app(items, returns=StreamingResponse[tuple[str, int]]))
    assert (response.status_code, response.json()) == (200, list(PAIR))


def test_tuples_of_the_request_are_not_tracked() -> None:
    async def later(self: Any, v: Json[tuple[str, int]]) -> Any:
        return v

    tracked = _app(later, route=post("/x"), response_tuples="status")
    assert [h.watch.names for h in tracked._handlers.values()] == [("v",)]
    app = _app(later, route=post("/x"))
    assert [h.watch for h in app._handlers.values()] == [None]
    _is_data(TestClient(app).post("/x", json=list(PAIR)), PAIR)


# -- startup -------------------------------------------------------------------------------

T = TypeVar("T")


class Row(NamedTuple):
    name: str
    count: int


class Box(Generic[T]):
    pass


@pytest.mark.parametrize(
    "returns",
    [
        tuple[User, int],
        tuple[dict, int, dict[str, str]],
        tuple[dict, int, Any],
        tuple[int, int],
        tuple[User, HTTPStatus],
        tuple[User, Literal[201]],
        tuple[User, Annotated[int, "status"]],
        tuple[User, Union[int, None]],
        Annotated[tuple[User, int], "doc"],
        Optional[tuple[User, int]],
        Union[User, tuple[dict, int]],
    ],
)
def test_an_annotation_that_says_status_is_refused_at_startup(returns: Any) -> None:
    async def handler(self: Any) -> Any: ...

    with pytest.raises(DecoratorUsageError, match=r"handler.*response_tuples='data'.*Ok\[tuple") as info:
        _app(handler, returns=returns)
    assert info.value.detail["reason"] == "status_tuple"
    _app(handler, returns=returns, response_tuples="status")


@pytest.mark.parametrize(
    "returns",
    [
        tuple[str, str],
        tuple[int, ...],
        tuple[str, bool],
        tuple[str, Literal[1, 2]],
        tuple[str, int, str],
        tuple[str, int, int, int],
        tuple,
        list[tuple[str, int]],
        Ok[tuple[str, int]],
        Row,
        Any,
    ],
)
def test_other_annotations_are_accepted(returns: Any) -> None:
    async def handler(self: Any) -> Any: ...

    _app(handler, returns=returns)


def test_a_type_alias_is_looked_into() -> None:
    extensions = pytest.importorskip("typing_extensions")
    plain = extensions.TypeAliasType("plain", tuple[User, int])
    generic = extensions.TypeAliasType("generic", tuple[T, int], type_params=(T,))

    async def handler(self: Any) -> Any: ...

    for returns in (plain, generic[User], Union[plain, None]):
        with pytest.raises(DecoratorUsageError):
            _app(handler, returns=returns)


def test_exception_handlers_and_interceptors_are_checked_too() -> None:
    @exception_handler(Refused)
    class Answer:
        async def catch(self, exc: Exception, request: Any) -> tuple[dict, int]:
            return {}, 409

    @exception_handler(Refused)
    def answer(exc: Exception, request: Any) -> tuple[dict, int]:
        return {}, 409

    @interceptor()
    class Wrap:
        async def intercept(self, ctx: Any, call_handler: Any) -> tuple[dict, int]:
            return {}, 409

    for options in (
        {"decorate": use_exception_handlers(Answer)},
        {"decorate": use_exception_handlers(answer)},
        {"decorate": use_interceptors(Wrap)},
        {"global_exception_handlers": [Answer]},
        {"global_exception_handlers": [answer]},
        {"global_interceptors": [Wrap]},
    ):
        with pytest.raises(DecoratorUsageError) as info:
            _app(_returns({}), **options)
        assert info.value.detail["reason"] == "status_tuple"
        _app(_returns({}), **options, response_tuples="status")


def test_openapi_and_reflect_describe_the_whole_tuple() -> None:
    async def handler(self: Any) -> Any: ...

    def described(**options: Any) -> tuple[Any, Any]:
        app = _app(handler, returns=tuple[str, int, str], openapi_url="/openapi.json", **options)
        TestClient(app)  # starts it
        (route,) = [r for r in get_all_routes(app) if r.full_path == "/x"]
        content = app.openapi()["paths"]["/x"]["get"]["responses"]["200"]["content"]
        return route.responses_typed[0].body_type, content

    declared, content = described()
    assert declared == tuple[str, int, str]
    assert content["application/json"]["schema"]["type"] == "array"
    declared, content = described(response_tuples="status")
    assert (declared, list(content)) == (str, ["text/plain"])


def test_the_option() -> None:
    imperative = Lauren(response_tuples="data", openapi_url=None)

    @imperative.get("/x")
    async def pair() -> Any:
        return PAIR

    _is_data(_get(imperative), PAIR)
    assert _app(_returns({})).response_tuples == "data"
    assert _app(_returns({}), response_tuples="status").response_tuples == "status"
    assert AppOptions().response_tuples == "status"
    with pytest.raises(StartupError) as info:
        _app(_returns({}), response_tuples="off")
    assert info.value.detail["reason"] == "invalid_response_tuples"


# -- the warning -----------------------------------------------------------------


def test_one_warning_for_each_route_that_seems_to_mean_a_status(caplog: pytest.LogCaptureFixture) -> None:
    @controller("/")
    class Routes:
        gone = get("/gone")(_returns(({"error": "gone"}, 404)))
        made = get("/made/{id}")(_returns(({"id": 1}, 201, {"x-a": "1"})))
        row = get("/row")(_returns(("ann", 7)))
        three = get("/three")(_returns(("ann", 404, "b")))
        flag = get("/flag")(_returns(("ann", True)))
        typed = get("/typed")(_returns(Ok(("ann", 404))))

    @module(controllers=[Routes])
    class Root: ...

    def warned(**options: Any) -> list[str]:
        caplog.clear()
        client = TestClient(LaurenFactory.create(Root, **options))
        for path in ("/gone", "/made/1", "/made/2", "/row", "/three", "/flag", "/typed") * 2:
            client.get(path)
        return [
            r.getMessage().split(" returned")[0] for r in caplog.records if "looks like" in r.getMessage()
        ]

    assert warned(response_tuples="data") == ["GET /gone", "GET /made/{id}"]
    del Routes.flag
    assert warned() == []


def test_the_warning_for_an_exception_handler_and_an_interceptor(caplog: pytest.LogCaptureFixture) -> None:
    @exception_handler(LookupError)
    async def missing(exc: Any, request: Any) -> Any:
        return {"error": "missing"}, 404

    @interceptor()
    class Replaces:
        async def intercept(self, ctx: Any, call_handler: Any) -> Any:
            await call_handler.handle()
            return {"own": 1}, 202

    @controller("/")
    class Routes:
        @get("/raise")
        @use_exception_handlers(missing)
        async def fails(self) -> Any:
            raise LookupError

        @get("/replace")
        @use_interceptors(Replaces)
        async def replaced(self) -> Any:
            return {}

    @module(controllers=[Routes])
    class Root: ...

    client = TestClient(LaurenFactory.create(Root, response_tuples="data"))
    for path in ("/raise", "/replace") * 2:
        assert client.get(path).status_code == 200
    warnings = [r.getMessage() for r in caplog.records if "looks like" in r.getMessage()]
    assert [text.split(" returned")[0] for text in warnings] == ["GET /raise", "GET /replace"]

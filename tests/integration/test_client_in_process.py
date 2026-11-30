"""The typed client against a real app: every call round-trips through ASGI and matches ``TestClient``."""

from __future__ import annotations

import asyncio
import dataclasses
import datetime
import json
import sys
import uuid
from dataclasses import dataclass
from typing import Any

import pytest

from lauren import (
    Created,
    HostParam,
    Lauren,
    LaurenFactory,
    NoContent,
    NotFoundError,
    Query,
    Scope,
    StreamingResponse,
    controller,
    get,
    injectable,
    module,
    post,
    post_construct,
    pre_destruct,
)
from lauren.client import (
    ApiClient,
    ApiError,
    ApiStream,
    ClientContract,
    InProcessTransport,
    SyncApiClient,
    build_contract,
)
from lauren.exceptions import ConflictError, ExtractorError, MethodNotAllowedError
from lauren.testing import AsyncTestClient, TestClient
from tests.integration.client_app import (
    Color,
    CreateUser,
    FileController,
    Filters,
    MiscController,
    QuotaExceeded,
    Signup,
    StreamController,
    Tick,
    UserController,
    UserNotFound,
    UserOut,
    build_app,
)


@pytest.fixture
async def api() -> Any:
    async with ApiClient.in_process(build_app()) as client:
        yield client


# -- calls round-trip and equal the same request sent with the test client -----------------


async def test_a_call_returns_the_declared_type_and_matches_a_raw_request(api: ApiClient) -> None:
    user = await api.call(UserController.get_user, id=42)
    assert user == UserOut(42, "user-42", datetime.date(2020, 1, 2))
    raw = await api.transport.client.get("/users/42")  # type: ignore[attr-defined]
    assert raw.json() == {"id": 42, "name": "user-42", "joined": "2020-01-02"}


@pytest.mark.parametrize(
    ("handler", "params", "url"),
    [
        (UserController.get_user, {"id": 9}, "/users/9"),
        (
            UserController.list_users,
            {"dietary": ["a", "b,c"], "limit": 2},
            "/users?dietary=a&dietary=b%2Cc&limit=2",
        ),
        (UserController.as_dict, {"id": 4}, "/users/4/dict"),
        (UserController.search, {"filters": Filters(q="x y", limit=3)}, "/users/search/models?q=x+y&limit=3"),
        (MiscController.echo_list, {"items": ["p", "q"]}, "/misc/echo-list?items=p&items=q"),
        (FileController.tree, {"path": "a b/c"}, "/files/tree/a%20b/c"),
    ],
)
async def test_results_equal_the_same_request_sent_with_the_test_client(
    api: ApiClient, handler: Any, params: dict[str, Any], url: str
) -> None:
    result = await api.call(handler, **params)
    raw = await api.transport.client.get(url)  # type: ignore[attr-defined]
    assert raw.status_code == 200
    expected = raw.json()
    as_json = json.loads(
        json.dumps(result, default=lambda o: dataclasses.asdict(o) if dataclasses.is_dataclass(o) else str(o))
    )
    assert as_json == expected


async def test_created_carries_the_location_and_the_decoded_value(api: ApiClient) -> None:
    created = await api.call(UserController.create, body=CreateUser(name="Ada"), x_trace="t-1")
    assert isinstance(created, Created)
    assert created.value == UserOut(7, "Ada") and created.location == "/users/7"
    raw = await api.transport.client.post("/users", json={"name": "Ada"})  # type: ignore[attr-defined]
    assert (raw.status_code, raw.headers["location"], raw.headers["x-echo-trace"]) == (
        201,
        "/users/7",
        "none",
    )


async def test_union_results_and_wrappers(api: ApiClient) -> None:
    assert (await api.call(UserController.upsert, id=1, body={"name": "A"})).value.name == "A"
    created = await api.call(UserController.upsert, id=2, body={"name": "B"})
    assert isinstance(created, Created) and created.location == "/users/2"
    assert await api.call(UserController.remove, id=3) == NoContent()
    accepted = await api.call(UserController.enqueue, id=5)
    assert accepted.location == "/jobs/5" and accepted.value == UserOut(5, "queued")


async def test_collections_typed_dicts_and_model_queries(api: ApiClient) -> None:
    assert await api.call(UserController.list_users, dietary=["vegan", "halal"]) == [
        UserOut(0, "vegan"),
        UserOut(1, "halal"),
    ]
    assert await api.call(UserController.as_dict, id=4) == {"id": 4, "name": "typed-dict"}
    found = await api.call(UserController.search, filters=Filters(q="x y", tags=["a", "b,c"], limit=2))
    assert found == {"q": "x y", "tags": ["a", "b,c"], "limit": 2}


async def test_scalars_headers_cookies_and_enums_round_trip(api: ApiClient) -> None:
    when = datetime.datetime(2021, 2, 3, 4, 5, 6)
    ident = uuid.UUID(int=77)
    echoed = await api.call(
        MiscController.echo,
        name="a b%é",
        count=3,
        tags=[4, 5],
        x_token="tok",
        session="s1",
        flag=True,
        when=when,
        color=Color.BLUE,
        ident=ident,
    )
    assert echoed == {
        "name": "a b%é",
        "count": 3,
        "tags": [4, 5],
        "x_token": "tok",
        "session": "s1",
        "flag": True,
        "when": when.isoformat(),
        "color": "blue",
        "ident": str(ident),
    }


async def test_uploads_forms_raw_bytes_and_wildcards(api: ApiClient) -> None:
    uploaded = await api.call(
        FileController.upload, file=("n.txt", b"12345", "text/plain"), title="T", tags=["a", "b"]
    )
    assert uploaded == {"filename": "n.txt", "size": 5, "title": "T", "tags": ["a", "b"]}
    assert await api.call(FileController.signup, form=Signup("a@b.c", 4, ["x"])) == {
        "email": "a@b.c",
        "age": 4,
        "interests": ["x"],
    }
    assert await api.call(FileController.raw, data=b"wxyz!") == {"size": 5, "head": "wxyz"}
    assert await api.call(FileController.tree, path="a b/ü/c.txt") == {"path": "a b/ü/c.txt"}


async def test_text_bytes_untyped_and_response_routes(api: ApiClient) -> None:
    assert await api.call(MiscController.text) == "hello"
    assert await api.call(MiscController.blob) == b"\x00\x01blob"
    assert await api.call(MiscController.untyped) == {"loose": [1, 2]}
    assert await api.call(MiscController.void) is None
    response = await api.call(MiscController.response)
    assert (response.status, response.body) == (202, b"made by hand")


async def test_a_paged_route_returns_the_envelope(api: ApiClient) -> None:
    page = await api.call(UserController.page, limit=2, offset=1)
    assert page["items"] == [2, 3] and page["meta"]["total"] == 3


async def test_calling_by_route_name_and_choosing_among_stacked_routes(api: ApiClient) -> None:
    assert (await api.call("users.show", id=9)).id == 9
    assert await api.call(MiscController.twice, route="misc.b") == {"ok": "yes"}
    assert await api.call(MiscController.twice, route=("GET", "/misc/a")) == {"ok": "yes"}
    with pytest.raises(LookupError, match="route="):
        await api.call(MiscController.twice)


# -- errors -------------------------------------------------------------------------------


async def test_server_errors_come_back_as_the_servers_classes(api: ApiClient) -> None:
    with pytest.raises(UserNotFound) as missing:
        await api.call(UserController.get_user, id=999)
    assert (missing.value.code, missing.value.detail) == ("user_not_found", {"id": 999})
    with pytest.raises(NotFoundError):  # the base class still catches it
        await api.call(UserController.get_user, id=999)
    with pytest.raises(ConflictError) as conflict:
        await api.call(UserController.conflict, id=2)
    assert conflict.value.detail == {"id": 2}
    with pytest.raises(QuotaExceeded) as quota:
        await api.call(UserController.quota)
    assert quota.value.retry_after == 7 and quota.value.headers == (("retry-after", "7"),)
    with pytest.raises(MethodNotAllowedError) as nope:
        await api.call(MiscController.mna)
    assert nope.value.allow == ["POST", "PUT"]


async def test_validation_errors_carry_issues(api: ApiClient) -> None:
    with pytest.raises(ExtractorError) as caught:
        await api.call(UserController.list_users, dietary=["a"], limit=0)
    assert [i.loc for i in caught.value.issues] == [("query", "limit")]
    with pytest.raises(ExtractorError) as typo:
        await api.call(UserController.create, body={"nme": "oops"})
    assert typo.value.issues and typo.value.issues[0].type == "missing"


async def test_an_unmapped_code_is_an_api_error(api: ApiClient) -> None:
    with pytest.raises(ApiError) as caught:
        await api.call(MiscController.teapot)
    assert (caught.value.status, caught.value.code, caught.value.detail) == (
        418,
        "client_fixture_unmapped",
        {"spout": True},
    )
    assert not isinstance(caught.value, ExtractorError)


async def test_validate_params_in_process(api: ApiClient) -> None:
    strict = ApiClient(api.transport, app=build_app(), validate_params=True)
    from lauren.validation import ValidationFailed

    with pytest.raises(ValidationFailed):
        await strict.call(UserController.list_users, dietary=["a"], limit=0)


# -- streams ------------------------------------------------------------------------------


async def test_a_streaming_route_yields_decoded_items(api: ApiClient) -> None:
    stream = await api.call(StreamController.ticks, count=4)
    assert isinstance(stream, ApiStream)
    assert [t async for t in stream] == [Tick(i) for i in range(4)]


async def test_an_event_stream_route_yields_server_sent_events(api: ApiClient) -> None:
    events = await api.call(StreamController.events, count=2)
    assert [(e.event, e.data, e.id) for e in [e async for e in events]] == [
        ("greeting", "hello-0", "0"),
        ("greeting", "hello-1", "1"),
    ]


_ENDLESS = {"closed": False}


@controller("/endless")
class Endless:
    @get("/")
    async def ticks(self) -> StreamingResponse[Tick]:
        async def produce() -> Any:
            try:
                n = 0
                while True:
                    yield Tick(n)
                    n += 1
                    await asyncio.sleep(0)
            finally:
                _ENDLESS["closed"] = True

        return produce()  # type: ignore[return-value]


@module(controllers=[Endless])
class EndlessRoot:
    pass


async def test_closing_a_stream_early_stops_the_server_side_generator() -> None:
    async with ApiClient.in_process(LaurenFactory.create(EndlessRoot)) as endless:
        async with await endless.call(Endless.ticks) as stream:
            first = [await stream.__anext__() for _ in range(3)]
        assert first == [Tick(0), Tick(1), Tick(2)]
        for _ in range(200):  # the server notices the disconnect on its own loop turns
            if _ENDLESS["closed"]:
                break
            await asyncio.sleep(0.05)
    assert _ENDLESS["closed"]


# -- lifecycle, isolation and sharing ----------------------------------------------------------


async def test_async_with_runs_the_apps_startup_and_shutdown_hooks() -> None:
    events: list[str] = []

    @injectable(scope=Scope.SINGLETON)
    class Resource:
        @post_construct
        async def open(self) -> None:
            events.append("open")

        @pre_destruct
        async def close(self) -> None:
            events.append("close")

    @controller("/r")
    class Uses:
        def __init__(self, resource: Resource) -> None:
            self.resource = resource

        @get("/")
        async def read(self) -> dict[str, int]:
            return {"n": len(events)}

    @module(controllers=[Uses], providers=[Resource])
    class Root:
        pass

    app = LaurenFactory.create(Root)
    api = ApiClient.in_process(app)
    assert events == []  # building the client never starts the app
    assert api.plan(Uses.read).path_template == "/r"
    async with api:
        assert events == ["open"]
        assert await api.call(Uses.read) == {"n": 1}
    assert events == ["open", "close"]


async def test_two_clients_for_two_apps_do_not_interfere() -> None:
    def counter_app(label: str) -> Any:
        @dataclass
        class Seen:
            who: str
            n: int

        @injectable(scope=Scope.SINGLETON)
        class Counter:
            def __init__(self) -> None:
                self.n = 0

        @controller("/c")
        class Counting:
            def __init__(self, counter: Counter) -> None:
                self.counter = counter

            @post("/")
            async def bump(self) -> Seen:
                self.counter.n += 1
                return Seen(label, self.counter.n)

        @module(controllers=[Counting], providers=[Counter])
        class Root:
            pass

        return LaurenFactory.create(Root), Counting

    (app_a, ctl_a), (app_b, ctl_b) = counter_app("a"), counter_app("b")
    async with ApiClient.in_process(app_a) as a, ApiClient.in_process(app_b) as b:
        results = [
            await a.call(ctl_a.bump),
            await b.call(ctl_b.bump),
            await a.call(ctl_a.bump),
            await a.call(ctl_a.bump),
            await b.call(ctl_b.bump),
        ]
    assert [
        (r["who"] if isinstance(r, dict) else r.who, r["n"] if isinstance(r, dict) else r.n) for r in results
    ] == [
        ("a", 1),
        ("b", 1),
        ("a", 2),
        ("a", 3),
        ("b", 2),
    ]


async def test_sharing_an_existing_async_test_client() -> None:
    app = build_app()
    async with AsyncTestClient(app) as http:
        api = ApiClient.in_process(app, client=http)
        async with api:  # does not start or stop the app: its owner does
            assert (await api.call(UserController.get_user, id=2)).id == 2
        assert (await http.get("/users/3")).status_code == 200  # still running


async def test_a_second_driver_for_a_driven_app_is_refused_clearly() -> None:
    app = build_app()
    async with AsyncTestClient(app):
        with pytest.raises(RuntimeError, match="already driven"):
            async with ApiClient.in_process(app):
                pass


async def test_imperative_apps_work_and_are_compiled_once() -> None:
    imperative = Lauren()

    @imperative.get("/hello/{name}")
    async def hello(name: str, shout: Query[bool] = False) -> dict[str, str]:
        return {"greeting": f"hi {name.upper() if shout else name}"}

    async with ApiClient.in_process(imperative) as client:
        assert await client.call(hello, name="ada") == {"greeting": "hi ada"}
        assert await client.call(hello, name="ada", shout=True) == {"greeting": "hi ADA"}


async def test_host_routed_routes_are_reached_by_their_host() -> None:
    @controller("/hosted", host="{tenant}.example.com")
    class Hosted:
        @get("/")
        async def who(self, tenant: HostParam[str]) -> dict[str, str]:
            return {"tenant": tenant}

    @module(controllers=[Hosted])
    class Root:
        pass

    async with ApiClient.in_process(LaurenFactory.create(Root)) as hosted:
        assert await hosted.call(Hosted.who, tenant="acme") == {"tenant": "acme"}


async def test_problem_details_apps_map_errors_too() -> None:
    async with ApiClient.in_process(build_app(error_format="rfc9457")) as problems:
        with pytest.raises(UserNotFound) as caught:
            await problems.call(UserController.get_user, id=999)
        assert caught.value.detail == {"id": 999}
        with pytest.raises(ExtractorError) as invalid:
            await problems.call(UserController.list_users, dietary=["x"], limit=0)
        assert invalid.value.issues


# -- a contract client (no server types) ---------------------------------------------------------


async def test_a_contract_client_calls_by_operation_id_and_decodes_plain_data() -> None:
    app = build_app()
    contract = ClientContract.from_json(build_contract(app).to_json())
    assert contract.sha256 == build_contract(app).sha256
    async with InProcessTransport(app) as transport:
        remote = ApiClient.from_contract(contract, transport=transport)
        assert await remote.call("UserController_get_user", id=3) == {
            "id": 3,
            "name": "user-3",
            "joined": "2020-01-02",
        }
        created = await remote.call("users.create", body={"name": "Ada"})
        assert created.location == "/users/7" and created.value["name"] == "Ada"
        with pytest.raises(NotFoundError) as caught:  # a built-in code maps to the built-in class
            await remote.call("UserController_get_user", id=999)
        assert isinstance(caught.value, NotFoundError)
        ticks = await remote.call("StreamController_ticks", count=2)
        assert [t async for t in ticks] == [{"n": 0, "at": None}, {"n": 1, "at": None}]
        with pytest.raises(LookupError, match="no operation"):
            await remote.call("nope")
        with pytest.raises(TypeError, match="by name"):
            await remote.call(UserController.get_user, id=1)


# -- synchronous clients ----------------------------------------------------------------------------


def test_the_sync_facade_drives_the_app_on_a_persistent_loop() -> None:
    app = build_app()
    with ApiClient.sync_in_process(app) as sync:
        assert isinstance(sync, SyncApiClient)
        assert sync.call(UserController.get_user, id=5).id == 5
        created = sync.call(UserController.create, body={"name": "S"})
        assert created.location == "/users/7"
        with pytest.raises(UserNotFound):
            sync.call(UserController.get_user, id=999)
        assert list(sync.call(StreamController.ticks, count=3)) == [Tick(0), Tick(1), Tick(2)]
        assert [e.data for e in sync.call(StreamController.events, count=1)] == ["hello-0"]
        assert sync.call(UserController.remove, id=1) == NoContent()
        assert sync.plan(UserController.get_user).name == "users.show"


def test_a_sync_client_can_share_an_existing_test_client() -> None:
    app = build_app()
    with TestClient(app) as http:
        sync = SyncApiClient.in_process(app, client=http)
        with sync:
            assert sync.call("users.show", id=1).id == 1
        assert http.get("/users/2").status_code == 200


def test_a_sync_stream_can_be_closed_early() -> None:
    with ApiClient.sync_in_process(build_app()) as sync:
        with sync.call(StreamController.ticks, count=50) as stream:
            assert next(stream) == Tick(0)


# -- the optional dependency --------------------------------------------------------------------


def test_the_http_transport_names_the_extra_when_httpx_is_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "httpx", None)
    with pytest.raises(ImportError, match=r"lauren\[client\]"):
        ApiClient.http("http://example.test", app=build_app())
    with pytest.raises(ImportError, match=r"lauren\[client\]"):
        SyncApiClient.http("http://example.test", app=build_app())

"""``lauren.reflect.get_route_plan``: the compiled shape of a route, read before startup."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pytest

from lauren import (
    Accepted,
    Created,
    Header,
    HeaderField,
    QueryField,
    Json,
    Lauren,
    LaurenFactory,
    NoContent,
    Query,
    Request,
    controller,
    get,
    module,
    post,
    raises,
)
from lauren.exceptions import ConflictError
from lauren.reflect import BodyPlan, ParamPlan, ResultPlan, RoutePlan, WireField, get_route_plan
from lauren.types import Response
from tests.integration.client_app import (
    Color,
    CreateUser,
    FileController,
    MiscController,
    StreamController,
    UserController,
    UserNotFound,
    build_app,
)


@pytest.fixture(scope="module")
def app() -> Any:
    return build_app()


def _by_name(plan: RoutePlan) -> dict[str, ParamPlan]:
    return {param.name: param for param in plan.params}


def test_plan_works_before_startup_and_reads_method_path_and_name(app: Any) -> None:
    assert not app._started
    plan = get_route_plan(app, UserController.get_user)
    assert (plan.method, plan.path_template, plan.name) == ("GET", "/users/{id}", "users.show")
    assert plan.key == ("GET", "/users/{id}")
    assert plan.handler is UserController.get_user


def test_path_query_header_and_cookie_parameters_use_wire_names(app: Any) -> None:
    plan = get_route_plan(app, MiscController.echo)
    params = _by_name(plan)
    assert params["name"].source == "path" and params["name"].required
    assert params["tags"] == ParamPlan("tags", "query", "tags", list[int], True, True)
    assert params["x_token"].wire_name == "x-token" and params["x_token"].source == "header"
    assert params["session"].source == "cookie" and not params["session"].required
    assert params["flag"].type is bool and not params["flag"].required
    assert params["color"].type is Color
    assert plan.accepted[:3] == ("name", "count", "tags")


def test_aliases_are_the_wire_names() -> None:
    @controller("/b")
    class Aliased:
        @get("/")
        async def read(
            self,
            who: Header[str] = HeaderField(alias="X-Who", default=""),  # type: ignore[assignment]
            page: Query[int] = QueryField(alias="page-no", default=1),  # type: ignore[assignment]
        ) -> None: ...

    @module(controllers=[Aliased])
    class Root:
        pass

    params = _by_name(get_route_plan(LaurenFactory.create(Root), Aliased.read))
    assert params["who"].wire_name == "X-Who"
    assert params["page"].wire_name == "page-no"


def test_model_query_parameters_list_their_wire_fields(app: Any) -> None:
    plan = get_route_plan(app, UserController.search)
    (param,) = plan.params
    assert param.is_model and param.wire_name == ""
    assert param.fields == (
        WireField("q"),
        WireField("tags", array=True),
        WireField("limit"),
    )


def test_json_body_plan(app: Any) -> None:
    plan = get_route_plan(app, UserController.create)
    assert plan.body == BodyPlan(
        "json", ("application/json", "application/*+json"), CreateUser, True, name="body"
    )
    assert [p.name for p in plan.params] == ["x_trace"]
    assert plan.server_params == ()


def test_form_and_upload_bodies(app: Any) -> None:
    upload = get_route_plan(app, FileController.upload).body
    assert upload is not None and upload.kind == "multipart" and upload.name is None
    assert [(p.name, p.source, p.wire_name, p.array) for p in upload.params] == [
        ("file", "file", "file", False),
        ("title", "form", "title", False),
        ("tags", "form", "tags", True),
    ]
    signup = get_route_plan(app, FileController.signup).body
    assert signup is not None and signup.kind == "form"
    assert signup.media_types == ("application/x-www-form-urlencoded",)
    (model,) = signup.params
    assert model.is_model and [f.wire_name for f in model.fields] == ["email", "age", "interests"]
    assert model.fields[0].required


def test_bytes_body_and_wildcard_path(app: Any) -> None:
    assert get_route_plan(app, FileController.raw).body == BodyPlan(
        "bytes", ("application/octet-stream",), bytes, True, name="data"
    )
    tree = get_route_plan(app, FileController.tree)
    assert tree.path_template == "/files/tree/{*path}" or tree.path_template.endswith("{path:path}")
    assert [p.name for p in tree.params] == ["path"]


def test_results_declare_status_wrapper_and_body(app: Any) -> None:
    assert get_route_plan(app, UserController.create).results == (ResultPlan(201, _user_out(), Created),)
    upsert = get_route_plan(app, UserController.upsert)
    assert [(r.status, r.wrapper.__name__ if r.wrapper else None) for r in upsert.results] == [
        (200, "Ok"),
        (201, "Created"),
    ]
    assert get_route_plan(app, UserController.remove).results == (ResultPlan(204, None, NoContent),)
    assert get_route_plan(app, UserController.enqueue).results[0].wrapper is Accepted
    assert get_route_plan(app, MiscController.response).results[0].body_type is Response
    assert get_route_plan(app, MiscController.untyped).results[0].body_type is Any


def _user_out() -> Any:
    from tests.integration.client_app import UserOut

    return UserOut


def test_raises_and_responses_come_from_the_f01_contract(app: Any) -> None:
    plan = get_route_plan(app, UserController.get_user)
    assert plan.raises == (UserNotFound,)
    assert [(r.status, r.source) for r in plan.responses] == [(200, "declared"), (404, "raises")]
    assert plan.status_code == 200
    assert get_route_plan(app, UserController.conflict).raises == (ConflictError,)


def test_streams(app: Any) -> None:
    ticks = get_route_plan(app, StreamController.ticks)
    assert ticks.stream == "items" and ticks.stream_item.__name__ == "Tick"
    events = get_route_plan(app, StreamController.events)
    assert events.stream == "sse" and events.stream_item is None
    assert get_route_plan(app, UserController.get_user).stream is None


def test_pagination_parameters_become_query_parameters(app: Any) -> None:
    plan = get_route_plan(app, UserController.page)
    assert [(p.name, p.source, p.wire_name) for p in plan.params] == [
        ("limit", "query", "limit"),
        ("offset", "query", "offset"),
    ]


def test_server_filled_parameters_are_listed_but_not_accepted() -> None:
    @controller("/s")
    class Special:
        @get("/")
        async def read(self, request: Request, q: Query[str] = "") -> None: ...

    @module(controllers=[Special])
    class Root:
        pass

    plan = get_route_plan(LaurenFactory.create(Root), Special.read)
    assert plan.server_params == (("request", "request"),)
    assert plan.accepted == ("q",)


def test_a_template_placeholder_the_handler_does_not_declare_is_still_a_path_parameter() -> None:
    @controller("/t")
    class Hidden:
        @get("/{ident}/x")
        async def read(self, request: Request) -> None: ...

    @module(controllers=[Hidden])
    class Root:
        pass

    plan = get_route_plan(LaurenFactory.create(Root), Hidden.read)
    assert [(p.name, p.source, p.required) for p in plan.params] == [("ident", "path", True)]


def test_a_handler_bound_to_several_routes_needs_route(app: Any) -> None:
    with pytest.raises(LookupError, match="route=<name>"):
        get_route_plan(app, MiscController.twice)
    named = get_route_plan(app, MiscController.twice, route="misc.b")
    by_pair = get_route_plan(app, MiscController.twice, route=("GET", "/misc/a"))
    assert named.path_template == "/misc/b" and by_pair.path_template == "/misc/a"
    with pytest.raises(LookupError, match="has no route GET /nope"):
        get_route_plan(app, MiscController.twice, route=("GET", "/nope"))


def test_a_route_name_resolves_and_unknown_handlers_do_not(app: Any) -> None:
    assert get_route_plan(app, "users.show").path_template == "/users/{id}"
    with pytest.raises(LookupError):
        get_route_plan(app, "users.nope")
    with pytest.raises(LookupError, match="not a route handler"):
        get_route_plan(app, lambda: None)


def test_imperative_apps_are_compiled_on_demand() -> None:
    api = Lauren()

    @api.get("/ping/{n}")
    async def ping(n: int) -> dict[str, int]:
        return {"n": n}

    plan = get_route_plan(api, ping)
    assert (plan.method, plan.path_template) == ("GET", "/ping/{n}")
    assert [p.name for p in plan.params] == ["n"]


def test_a_host_routed_plan_keeps_the_host_pattern() -> None:
    from lauren import HostParam

    @controller("/h", host="{tenant}.example.com")
    class Tenants:
        @get("/")
        async def read(self, tenant: HostParam[str]) -> None: ...

    @module(controllers=[Tenants])
    class Root:
        pass

    plan = get_route_plan(LaurenFactory.create(Root), Tenants.read)
    assert plan.host == "{tenant}.example.com"
    assert [(p.name, p.source) for p in plan.params] == [("tenant", "host")]


def test_body_and_conflict_free_json_route_has_no_unrelated_params() -> None:
    @dataclass
    class Payload:
        n: int

    @controller("/p")
    class Plain:
        @post("/")
        @raises(ConflictError)
        async def create(self, body: Json[Payload]) -> Created[Payload]:
            return Created(body)

    @module(controllers=[Plain])
    class Root:
        pass

    plan = get_route_plan(LaurenFactory.create(Root), Plain.create)
    assert plan.params == () and plan.body is not None and plan.body.name == "body"

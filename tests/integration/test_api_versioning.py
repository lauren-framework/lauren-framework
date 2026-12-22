"""API versioning through a real app: every strategy, routing semantics, URLs, docs, clients."""

from __future__ import annotations

import json
from datetime import date
from typing import Any

import pytest

from lauren import (
    VERSION_NEUTRAL,
    ApiVersion,
    Deprecation,
    ExecutionContext,
    HealthModule,
    LaurenFactory,
    Request,
    RoutingConfig,
    UrlBuilder,
    UrlSigningConfig,
    ValidSignature,
    Versioning,
    any_method,
    controller,
    deprecated,
    get,
    head,
    injectable,
    module,
    post,
    use_guards,
    version,
)
from lauren.cache import CacheModule, cache_response, idempotent
from lauren.client import ApiClient, SyncApiClient, build_contract
from lauren.exceptions import OpenAPISchemaError, StartupError
from lauren.openapi import DocsUI, OpenAPIConfig, OpenAPIDocument
from lauren.reflect import (
    describe_app,
    get_all_routes,
    get_all_ws_gateways,
    get_route_metadata,
    get_route_plan,
)
from lauren.testing import TestClient, WsTestClient
from lauren.websockets import WebSocket, on_connect, ws_controller


@version("1")
@controller("/users", name="users")
class UsersV1:
    @deprecated(on=date(2026, 1, 1), successor="users.show")
    @get("/{id:int}", name="show")
    async def show(self, id: int, request: Request) -> dict:
        return {"v": 1, "self": str(request.url_path_for("users.show", id=id))}

    @get("/legacy", name="legacy")
    async def legacy(self) -> dict:
        return {"legacy": True}


@version("2", "3")
@controller("/users", name="users")
class UsersV2:
    @get("/{id:int}", name="show")
    async def show(self, id: int, v: ApiVersion, request: Request) -> dict:
        return {"v": v, "self": str(request.url_path_for("users.show", id=id))}

    @post("/", name="create")
    async def create(self, v: ApiVersion) -> dict:
        return {"created": v}


@version(VERSION_NEUTRAL)
@controller("/ping")
class Ping:
    @get("/")
    async def ping(self, v: ApiVersion | None, ctx: ExecutionContext) -> dict:
        assert ctx.api_version == v
        return {"v": v}


def build(versioning: Any, *controllers: type, **options: Any) -> Any:
    chosen = controllers or (UsersV1, UsersV2, Ping)
    root = module(controllers=list(chosen), imports=options.pop("imports", []))(type("Root", (), {}))
    return LaurenFactory.create(root, versioning=versioning, **options)


def _by_header(v: str | None) -> dict[str, Any]:
    return {"headers": {"X-API-Version": v} if v else {}}


def _by_query(v: str | None) -> dict[str, Any]:
    return {"params": {"api-version": v} if v else {}}


def _by_media(v: str | None) -> dict[str, Any]:
    return {"headers": {"Accept": f"application/json; version={v}"} if v else {}}


def _by_vendor(v: str | None) -> dict[str, Any]:
    return {"headers": {"Accept": f"application/vnd.acme.v{v}+json"} if v else {}}


SAME_PATH = [
    pytest.param(Versioning.header(), _by_header, 400, "X-API-Version", id="header"),
    pytest.param(Versioning.query(), _by_query, 400, None, id="query"),
    pytest.param(Versioning.media_type(), _by_media, 406, "Accept", id="media_type"),
    pytest.param(
        Versioning.vendor_media_type("application/vnd.acme.v{version}+json"),
        _by_vendor,
        406,
        "Accept",
        id="vendor",
    ),
    pytest.param(
        Versioning.custom(lambda r: r.headers.get("x-api-version"), vary=["X-API-Version"]),
        _by_header,
        400,
        "X-API-Version",
        id="custom",
    ),
    pytest.param(
        Versioning.any_of(Versioning.header(), Versioning.query()),
        _by_query,
        400,
        "X-API-Version",
        id="any_of",
    ),
]


@pytest.mark.parametrize(("versioning", "ask", "status", "vary"), SAME_PATH)
def test_same_path_strategies_select_a_handler(versioning: Any, ask: Any, status: int, vary: Any) -> None:
    with TestClient(build(versioning)) as client:
        assert client.get("/users/7", **ask("1")).json()["v"] == 1
        for v in ("2", "3"):
            response = client.get("/users/7", **ask(v))
            assert response.json()["v"] == v
            assert response.headers.get("vary") == vary
        for v in ("9", None):
            refused = client.get("/users/7", **ask(v))
            assert refused.status_code == status
            assert refused.headers.get("vary") == vary
            assert refused.json()["error"]["detail"] == {
                "reason": "unsupported_version",
                "requested": v,
                "supported": ["1", "2", "3"],
            }
        assert client.get("/nope", **ask("1")).status_code == 404
        # Version-neutral routes answer with, without and despite a version.
        assert [client.get("/ping", **ask(v)).json()["v"] for v in ("2", None, "9")] == ["2", None, None]


def test_uri_versions_are_plain_routes() -> None:
    with TestClient(build(Versioning.uri(default="1"), global_prefix="/api")) as client:
        assert client.get("/api/v1/users/7").json() == {"v": 1, "self": "/api/v1/users/7"}
        assert client.get("/api/v3/users/7").json() == {"v": "3", "self": "/api/v3/users/7"}
        assert client.get("/api/ping").json() == {"v": None}
        assert client.get("/api/v4/users/7").status_code == 404
        assert client.get("/api/users/7").status_code == 404
        response = client.get("/api/v1/users/7")
        assert response.headers["link"] == '</api/v2/users/7>; rel="successor-version"'
        assert "vary" not in response.headers


def test_uri_prefix_exclusions_use_the_unversioned_path() -> None:
    app = build(
        Versioning.uri(""), UsersV1, UsersV2, global_prefix="/api", global_prefix_exclude=["/users/legacy"]
    )
    paths = {r.path_template for r in app.routes() if r.version == "1"}
    assert paths == {"/api/1/users/{id:int}", "/1/users/legacy"}


def test_the_default_version_answers_requests_without_one() -> None:
    with TestClient(build(Versioning.header(default="2"))) as client:
        assert client.get("/users/7").json()["v"] == "2"
        assert client.get("/users/7", headers={"X-API-Version": "1"}).json()["v"] == 1
        # The default version does not serve this path: say which one does.
        missing = client.get("/users/legacy")
        assert missing.status_code == 400
        assert missing.json()["error"]["detail"]["supported"] == ["1"]


def test_on_unsupported_overrides_the_status() -> None:
    with TestClient(build(Versioning.header(on_unsupported=404))) as client:
        response = client.get("/users/7", headers={"X-API-Version": "9"})
        assert response.status_code == 404
        assert response.json()["error"]["detail"]["reason"] == "unsupported_version"


def test_method_misses_stay_within_the_version() -> None:
    with TestClient(build(Versioning.header())) as client:
        refused = client.delete("/users/7", headers={"X-API-Version": "2"})
        assert refused.status_code == 405
        assert refused.headers["allow"] == "GET, HEAD"
        assert refused.headers["vary"] == "X-API-Version"
        assert client.head("/users/7", headers={"X-API-Version": "2"}).status_code == 200
        # A preflight cannot carry a version: every version's methods are listed.
        options = client.options("/users/7")
        assert options.status_code == 405 and options.headers["allow"] == "GET, HEAD"


def test_auto_options_answers_without_a_version() -> None:
    app = build(Versioning.header(), routing=RoutingConfig(auto_options=True))
    with TestClient(app) as client:
        response = client.options("/users")
        assert response.status_code == 204
        assert response.headers["allow"] == "OPTIONS, POST"


def test_versions_may_differ_in_converters_and_parameter_names() -> None:
    @version("1")
    @controller("/items")
    class V1:
        @get("/{slug}")
        async def show(self, slug: str) -> dict:
            return {"slug": slug}

    @version("2")
    @controller("/items")
    class V2:
        @get("/{id:int}")
        async def show(self, id: int) -> dict:
            return {"id": id}

        @get("/special")
        async def special(self) -> dict:
            return {"special": True}

    with TestClient(build(Versioning.header(), V1, V2)) as client:

        def ask(v: str, path: str) -> Any:
            return client.get(path, headers={"X-API-Version": v})

        assert ask("1", "/items/7").json() == {"slug": "7"}
        assert ask("2", "/items/7").json() == {"id": 7}
        assert ask("1", "/items/special").json() == {"slug": "special"}
        assert ask("2", "/items/special").json() == {"special": True}
        assert ask("2", "/items/abc").status_code == 400  # only version 1 serves it


def test_neutral_routes_complete_a_version_but_never_replace_its_routes() -> None:
    @version("1")
    @controller("/a")
    class V1:
        @get("/")
        async def read(self) -> dict:
            return {"from": "v1"}

    @version(VERSION_NEUTRAL)
    @controller("/a")
    class Neutral:
        @get("/")
        async def read(self) -> dict:
            return {"from": "neutral"}

        @head("/")
        async def probe(self) -> dict:
            return {}

        @post("/")
        async def write(self) -> dict:
            return {"from": "neutral"}

    @version("1")
    @controller("/any")
    class AnyV1:
        @any_method("/")
        async def every(self) -> dict:
            return {"from": "v1"}

    @version(VERSION_NEUTRAL)
    @controller("/any")
    class AnyNeutral:
        @get("/")
        async def read(self) -> dict:
            return {"from": "neutral"}

    with TestClient(build(Versioning.header(), V1, Neutral, AnyV1, AnyNeutral)) as client:
        v1 = {"X-API-Version": "1"}
        assert client.get("/a", headers=v1).json() == {"from": "v1"}
        assert client.post("/a", headers=v1).json() == {"from": "neutral"}
        assert client.get("/a").json() == {"from": "neutral"}
        assert client.get("/any", headers=v1).json() == {"from": "v1"}
        assert client.get("/any").json() == {"from": "neutral"}
        # A neutral route that shares its path with a versioned one varies too.
        assert client.get("/a").headers["vary"] == "X-API-Version"


def test_host_routes_are_versioned() -> None:
    def make(v: str, host: str | None) -> type:
        @version(v)
        @controller("/h", host=host)
        class H:
            @get("/")
            async def h(self, request: Request) -> dict:
                return {"v": v, "host": host, "params": dict(request.host_params)}

        return H

    app = build(Versioning.header(), make("1", None), make("1", "{t}.example.com"), make("2", None))
    with TestClient(app) as client:

        def ask(v: str, host: str) -> Any:
            return client.get("/h", headers={"X-API-Version": v, "Host": host}).json()

        assert ask("1", "acme.example.com") == {
            "v": "1",
            "host": "{t}.example.com",
            "params": {"t": "acme"},
        }
        assert ask("2", "acme.example.com")["host"] is None
        assert ask("1", "other.org")["host"] is None


def test_guards_run_after_the_version_is_chosen() -> None:
    seen: list[Any] = []

    @injectable()
    class Spy:
        async def can_activate(self, ctx: ExecutionContext) -> bool:
            seen.append((ctx.api_version, ctx.handler_class))
            return True

    with TestClient(build(Versioning.header(), global_guards=[Spy])) as client:
        client.get("/users/7", headers={"X-API-Version": "3"})
        client.get("/users/7", headers={"X-API-Version": "9"})
    assert seen == [("3", UsersV2)]


def test_the_version_does_not_leak_between_pooled_requests() -> None:
    with TestClient(build(Versioning.header())) as client:
        assert client.get("/ping", headers={"X-API-Version": "2"}).json() == {"v": "2"}
        assert client.get("/ping").json() == {"v": None}


def test_a_lower_quality_supported_media_type_is_used() -> None:
    with TestClient(build(Versioning.media_type())) as client:
        accept = "application/json;version=9, application/json;version=3;q=0.4"
        assert client.get("/users/7", headers={"Accept": accept}).json()["v"] == "3"


@pytest.mark.parametrize(
    ("versioning", "accept"),
    [
        (Versioning.media_type(), "application/json; version=1"),
        (
            Versioning.vendor_media_type("application/vnd.acme.v{version}+json"),
            "application/vnd.acme.v1+json",
        ),
    ],
)
def test_version_media_types_satisfy_declared_produces(versioning: Any, accept: str) -> None:
    @version("1")
    @controller("/a")
    class A:
        @get("/", produces=["application/json"])
        async def a(self) -> dict:
            return {"ok": True}

    with TestClient(build(versioning, A)) as client:
        assert client.get("/a", headers={"Accept": accept}).json() == {"ok": True}


def test_version_reporting() -> None:
    versioning = Versioning.header(report=True, deprecations={"2": Deprecation(on=date(2026, 1, 1))})
    with TestClient(build(versioning)) as client:
        headers = client.get("/users/7", headers={"X-API-Version": "3"}).headers
        assert headers["api-supported-versions"] == "1, 2, 3"
        assert headers["api-deprecated-versions"] == "1, 2"
        assert (
            client.post("/users", headers={"X-API-Version": "3"}).headers["api-supported-versions"] == "2, 3"
        )
        assert client.get("/ping").headers["api-supported-versions"] == "1, 2, 3"


def test_a_failing_extractor_is_a_server_error() -> None:
    def explode(request: Request) -> str:
        raise RuntimeError("boom")

    with TestClient(build(Versioning.custom(explode)), raise_server_exceptions=False) as client:
        assert client.get("/users/7").status_code == 500


def test_health_probes_stay_put() -> None:
    @version("1")
    @controller("/a")
    class A:
        @get("/")
        async def a(self) -> dict:
            return {}

    app = build(Versioning.uri(default="1"), A, imports=[HealthModule.for_root()], global_prefix="/api")
    with TestClient(app) as client:
        assert client.get("/health/live").status_code == 200


# -- URLs ---------------------------------------------------------------------------------


def test_links_stay_in_the_request_version_unless_told_otherwise() -> None:
    app = build(Versioning.uri(default="2"), public_base_url="https://api.example.com")
    urls = app.container.singletons()[UrlBuilder]
    assert str(urls.path_for("users.show", id=1)) == "/v2/users/1"
    assert str(urls.url_for("users.show", id=1, version="3")) == "https://api.example.com/v3/users/1"
    assert str(urls.path_for(UsersV1.show, id=1)) == "/v1/users/1"
    assert str(urls.path_for("users.legacy")) == "/v1/users/legacy"
    with pytest.raises(LookupError, match="no route for API version '9'"):
        urls.path_for("users.show", id=1, version="9")


def test_an_ambiguous_version_asks_for_one() -> None:
    urls = build(Versioning.uri()).container.singletons()[UrlBuilder]
    with pytest.raises(LookupError, match="pass version="):
        urls.path_for("users.show", id=1)


def test_query_versioned_links_carry_the_version() -> None:
    @version("1", "2")
    @controller("/files")
    class Files:
        @use_guards(ValidSignature)
        @get("/{name}", name="files.get")
        async def read(self, name: str, v: ApiVersion) -> dict:
            return {"v": v}

    app = build(Versioning.query(default="1"), Files, url_signing=UrlSigningConfig(secret="s" * 32))
    urls = app.container.singletons()[UrlBuilder]
    assert str(urls.path_for("files.get", name="a", version="2")) == "/files/a?api-version=2"
    signed = str(urls.signed_url_for("files.get", name="a", version="2", expires_in=60))
    with TestClient(app) as client:
        assert client.get(signed).json() == {"v": "2"}
        assert client.get(signed.replace("api-version=2", "api-version=1")).status_code == 403


def test_a_path_parameter_called_version_still_works() -> None:
    @version("1")
    @controller("/pkg")
    class Packages:
        @get("/{version}", name="pkg.show")
        async def show(self, version: str) -> dict:
            return {}

    urls = build(Versioning.uri(), Packages).container.singletons()[UrlBuilder]
    assert str(urls.path_for("pkg.show", version="2.0")) == "/v1/pkg/2.0"


# -- WebSockets ----------------------------------------------------------------------------


async def test_gateways_are_versioned_by_path() -> None:
    @version("1", "2")
    @ws_controller("/ws/chat", name="chat")
    class Chat:
        @on_connect
        async def hello(self, ws: WebSocket, v: ApiVersion) -> None:
            await ws.accept()
            await ws.send_json({"v": v, "url": str(ws.ws_url_for("chat").path)})

    app = build(Versioning.uri(), Chat, global_prefix="/api")
    async with WsTestClient(app).connect("/api/v2/ws/chat") as session:
        assert await session.receive_json() == {"v": "2", "url": "/api/v2/ws/chat"}
    assert {(g.path_template, g.version, g.name) for g in get_all_ws_gateways(app)} == {
        ("/api/v1/ws/chat", "1", "chat"),
        ("/api/v2/ws/chat", "2", "chat"),
    }


def test_gateways_refuse_same_path_versions_and_deprecation() -> None:
    @version("1")
    @ws_controller("/ws")
    class Versioned: ...

    @deprecated()
    @ws_controller("/ws")
    class Retired: ...

    for gateway, reason in (
        (Versioned, "gateway_version_unsupported"),
        (Retired, "gateway_deprecation_unsupported"),
    ):
        with pytest.raises(StartupError) as info:
            build(Versioning.header(), gateway)
        assert info.value.detail["reason"] == reason


def _started(app: Any, read: Any) -> Any:
    with TestClient(app):
        return read(app)


# -- caching --------------------------------------------------------------------------------


@pytest.mark.parametrize("versioning", [Versioning.header(), Versioning.media_type()])
def test_cached_responses_are_kept_per_version(versioning: Any) -> None:
    calls: list[str] = []

    def make(v: str) -> type:
        @version(v)
        @controller("/c")
        class C:
            @cache_response(ttl=60)
            @get("/")
            async def c(self) -> dict:
                calls.append(v)
                return {"v": v}

            @idempotent(ttl=60)
            @post("/")
            async def p(self) -> dict:
                return {"v": v}

        return C

    app = build(versioning, make("1"), make("2"), imports=[CacheModule.for_root()])
    ask = _by_header if versioning.strategies[0].kind == "header" else _by_media
    with TestClient(app) as client:
        for _ in range(2):
            assert [client.get("/c", **ask(v)).json()["v"] for v in ("1", "2")] == ["1", "2"]
        assert calls == ["1", "2"]
        first = client.post("/c", headers={**ask("1")["headers"], "Idempotency-Key": "k"})
        assert first.json() == {"v": "1"}
        other = client.post("/c", headers={**ask("2")["headers"], "Idempotency-Key": "k"})
        assert other.json() != {"v": "1"}


# -- documents ------------------------------------------------------------------------------


def test_one_document_per_version() -> None:
    app = build(Versioning.uri(default="2"), openapi_url="/openapi/{version}.json", docs_url="/docs")
    with TestClient(app) as client:
        v1, v2, v3 = (client.get(f"/openapi/{v}.json").json() for v in "123")
        assert set(v1["paths"]) == {"/v1/users/{id}", "/v1/users/legacy", "/ping"}
        assert set(v2["paths"]) == {"/v2/users/{id}", "/v2/users", "/ping"}
        old = v1["paths"]["/v1/users/{id}"]["get"]
        assert old["deprecated"] is True and old["x-api-version"] == "1"
        assert "deprecated" not in v2["paths"]["/v2/users/{id}"]["get"]
        # Operation ids are the same in every version, so generated clients keep their names.
        ids = [d["paths"][f"/v{v}/users/{{id}}"]["get"]["operationId"] for d, v in ((v2, 2), (v3, 3))]
        assert ids == ["UsersV2_show", "UsersV2_show"]
        page = client.get("/docs").text
        assert 'data-openapi-url="/openapi/2.json"' in page
        assert '<a href="/docs/1">1</a><a href="/docs" aria-current="page">2</a>' in page
        assert 'data-openapi-url="/openapi/3.json"' in client.get("/docs/3").text
    combined = app.openapi()["paths"]
    assert combined["/v3/users/{id}"]["get"]["operationId"] == "UsersV2_show_v3"


def test_the_combined_document_keeps_the_default_version_of_a_shared_path() -> None:
    app = build(Versioning.header(default="1"), openapi_url="/openapi.json")
    show = app.openapi()["paths"]["/users/{id}"]["get"]
    assert show["x-api-version"] == "1"
    parameter = next(p for p in show["parameters"] if p["name"] == "X-API-Version")
    assert parameter["schema"]["const"] == "1" and parameter["required"] is False
    create = app.openapi()["paths"]["/users"]["post"]
    assert create["x-api-version"] == "3"  # not in the default version: the newest


def test_version_filters_and_custom_ui_documents() -> None:
    config = OpenAPIConfig(
        url="/openapi/{version}.json",
        documents=[OpenAPIDocument(url="/all.json")],
        ui=[DocsUI("swagger", path="/docs"), DocsUI("redoc", path="/redoc", document="/all.json")],
    )
    app = build(Versioning.header(), openapi=config)
    with TestClient(app) as client:
        assert client.get("/all.json").status_code == 200
        assert 'data-openapi-url="/openapi/3.json"' in client.get("/docs").text  # the newest
        assert "docs-versions" not in client.get("/redoc").text
        assert client.get("/openapi/1.json").json()["paths"]["/users/{id}"]["get"]["x-api-version"] == "1"


def test_the_version_placeholder_needs_versions() -> None:
    @controller("/a")
    class A:
        @get("/")
        async def a(self) -> dict:
            return {}

    with pytest.raises(OpenAPISchemaError) as info:
        build(None, A, openapi_url="/openapi/{version}.json")
    assert info.value.detail["reason"] == "no_api_versions"
    with pytest.raises(OpenAPISchemaError):
        OpenAPIConfig(url="/{version}/{version}.json")
    with pytest.raises(OpenAPISchemaError):
        OpenAPIConfig(url="/{other}.json")


# -- reflection and clients ------------------------------------------------------------------


def test_reflection_and_manifest_show_versions() -> None:
    app = build(Versioning.header(default="1", report=True))
    routes = {(r.version, r.name): r for r in _started(app, get_all_routes)}
    assert routes["1", "users.show"].deprecated and routes["1", "users.show"].deprecation is not None
    assert routes["3", "users.show"].handler is UsersV2.show

    def pick(**kwargs: Any) -> Any:
        return get_route_metadata(app, "GET", "/users/{id:int}", **kwargs)

    assert pick().version == "1" and pick(version="2").version == "2" and pick(version="9") is None
    manifest = describe_app(app)
    assert manifest.sections["versioning"]["versions"] == ["1", "2", "3"]
    assert [r.version for r in manifest.routes if r.path == "/users/{id:int}"] == ["1", "2", "3"]
    json.dumps(manifest.sections)
    assert get_route_plan(app, "users.show").version == "1"
    plan = get_route_plan(app, "users.show", version="2")
    assert plan.version_wire == ("header", "X-API-Version", "2")
    assert get_route_plan(app, UsersV2.show, route=("GET", "/users/{id:int}"), version="3").version == "3"


def test_an_unversioned_app_has_no_versioning_section() -> None:
    @controller("/a")
    class A:
        @get("/")
        async def a(self) -> dict:
            return {}

    assert "versioning" not in describe_app(build(None, A)).sections


@pytest.mark.parametrize(("versioning", "ask", "status", "vary"), SAME_PATH[:4])
def test_typed_clients_ask_for_their_version(versioning: Any, ask: Any, status: int, vary: Any) -> None:
    app = build(versioning)
    with SyncApiClient.in_process(app, api_version="3") as api:
        assert api.call("users.show", id=7)["v"] == "3"
        assert api.call(UsersV2.create) == {"created": "3"}
        assert api.call(Ping.ping) == {"v": None}
        with pytest.raises(LookupError):
            api.call(UsersV1.show, id=7)
    with SyncApiClient.in_process(build(versioning)) as api:
        assert api.call(UsersV1.show, id=7)["v"] == 1  # one version: no choice to make


async def test_contract_clients_pin_a_version() -> None:
    app = build(Versioning.header(default="1"))
    contract = build_contract(app)
    transport = ApiClient.in_process(app).transport
    async with ApiClient(transport, contract=contract, api_version="2") as api:
        assert (await api.call("users.show", id=7))["v"] == "2"
    with pytest.raises(LookupError, match="api_version="):
        ApiClient(transport, contract=contract).plan("users.show")


# -- response kinds --------------------------------------------------------------------------


def test_lifecycle_headers_reach_every_kind_of_response(tmp_path: Any) -> None:
    from lauren import EventStream, Response, ServerSentEvent, StreamingResponse, use_guards

    target = tmp_path / "a.txt"
    target.write_text("hello")

    class Deny:
        async def can_activate(self, ctx: ExecutionContext) -> bool:
            return False

    async def events() -> Any:
        yield ServerSentEvent(data="x")

    @version("1")
    @deprecated(on=date(2026, 1, 1))
    @controller("/k")
    class Kinds:
        @get("/stream")
        async def stream(self) -> StreamingResponse[dict]:
            yield {"n": 1}
            yield {"n": 2}

        @get("/sse")
        async def sse(self) -> EventStream:
            return EventStream(events())

        @get("/file")
        async def file(self) -> Response:
            return await Response.file(target)

        @get("/denied")
        @use_guards(Deny)
        async def denied(self) -> dict:
            return {}

        @get("/crash")
        async def crash(self) -> dict:
            raise RuntimeError("boom")

        @get("/own")
        async def own(self) -> Response:
            response = Response.json({}).with_header("Deprecation", "@1")
            return response.with_header("Vary", "Origin")

    with TestClient(build(Versioning.header(), Kinds), raise_server_exceptions=False) as client:
        for path, status, body in (
            ("stream", 200, '"n":'),
            ("sse", 200, "data: x"),
            ("file", 200, "hello"),
            ("denied", 403, ""),
            ("crash", 500, ""),
        ):
            response = client.get(f"/k/{path}", headers={"X-API-Version": "1"})
            assert response.status_code == status and body in response.text.replace(" :", ":")
            assert response.headers["deprecation"] == "@1767225600", path
            assert "X-API-Version" in response.headers["vary"]
        own = client.get("/k/own", headers={"X-API-Version": "1"}).headers
        assert own["deprecation"] == "@1"
        assert own["vary"] == "Origin, X-API-Version"
        ranged = client.get("/k/file", headers={"X-API-Version": "1", "Range": "bytes=1-2"})
        assert (ranged.status_code, ranged.text) == (206, "el")
        assert ranged.headers["deprecation"] == "@1767225600"

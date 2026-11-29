"""Conditional requests, cache policy and optimistic concurrency through the full pipeline."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, AsyncIterator

import pytest

from lauren import (
    AppState,
    IfMatch,
    Json,
    Lauren,
    LaurenFactory,
    PreconditionFailedError,
    Request,
    Response,
    StartupError,
    cache_control,
    controller,
    delete,
    etag,
    exception_handler,
    get,
    interceptor,
    middleware,
    module,
    post,
    put,
    require_if_match,
    use_guards,
    use_interceptors,
    use_middlewares,
)
from lauren.logging import InMemoryLogger, LogLevel
from lauren.testing import TestClient
from lauren.types import ExecutionContext

MODIFIED = datetime(2026, 11, 1, 12, 0, 0, tzinfo=timezone.utc)
MODIFIED_HTTP = "Sun, 01 Nov 2026 12:00:00 GMT"
LATER_HTTP = "Mon, 02 Nov 2026 12:00:00 GMT"
EARLIER_HTTP = "Sat, 31 Oct 2026 12:00:00 GMT"


class Calls:
    """A tiny counter shared with the tests (one per app, never module state)."""

    def __init__(self) -> None:
        self.loads = 0
        self.saves = 0


def _build(*controllers: type, calls: Calls | None = None, **factory: Any) -> TestClient:
    @module(controllers=list(controllers))
    class AppModule:
        pass

    if calls is not None:
        factory["app_state"] = AppState({"calls": calls})
    return TestClient(LaurenFactory.create(AppModule, **factory))


# ---------------------------------------------------------------------------
# Automatic 304 / 412 for GET and HEAD
# ---------------------------------------------------------------------------


@controller("/articles")
@cache_control(max_age=60, private=True)
class ArticleController:
    @get("/{id:int}")
    async def show(self, id: int) -> Response:
        return (
            Response.json({"id": id, "title": "Hello"})
            .with_etag("v42")
            .with_last_modified(MODIFIED)
            .with_vary("Accept")
            .with_header("content-location", f"/articles/{id}")
            .with_header("x-trace", "kept")
        )

    @get("/plain/{id:int}")
    async def plain(self, id: int) -> dict:
        return {"id": id}


def test_a_matching_if_none_match_gets_a_304_that_keeps_the_validators() -> None:
    client = _build(ArticleController)
    first = client.get("/articles/1")
    assert first.status_code == 200 and first.json() == {"id": 1, "title": "Hello"}

    second = client.get("/articles/1", headers={"if-none-match": first.header("etag") or ""})

    assert second.status_code == 304
    assert second.body == b""
    assert second.header("etag") == '"v42"'
    assert second.header("last-modified") == MODIFIED_HTTP
    assert second.header("cache-control") == "private, max-age=60"
    assert second.header("vary") == "Accept"
    assert second.header("content-location") == "/articles/1"
    assert second.header("x-trace") == "kept"
    for dropped in ("content-type", "content-length", "content-encoding", "content-disposition"):
        assert second.header(dropped) is None, dropped


@pytest.mark.parametrize(
    "header,status",
    [
        ('"v42"', 304),
        ('W/"v42"', 304),  # weak comparison
        ('"nope", "v42"', 304),
        ("*", 304),
        ('"other"', 200),
        ("garbage", 200),
    ],
)
def test_if_none_match_forms(header: str, status: int) -> None:
    assert (
        _build(ArticleController).get("/articles/1", headers={"if-none-match": header}).status_code == status
    )


@pytest.mark.parametrize(
    "date,status",
    [(MODIFIED_HTTP, 304), (LATER_HTTP, 304), (EARLIER_HTTP, 200), ("not a date", 200)],
)
def test_if_modified_since(date: str, status: int) -> None:
    assert (
        _build(ArticleController).get("/articles/1", headers={"if-modified-since": date}).status_code
        == status
    )


def test_if_none_match_takes_precedence_over_if_modified_since() -> None:
    headers = {"if-none-match": '"other"', "if-modified-since": LATER_HTTP}
    assert _build(ArticleController).get("/articles/1", headers=headers).status_code == 200


def test_head_is_conditional_too() -> None:
    client = _build(ArticleController)
    assert client.head("/articles/1", headers={"if-none-match": '"v42"'}).status_code == 304
    head = client.head("/articles/1")
    assert head.status_code == 200 and head.body == b"" and head.header("etag") == '"v42"'


def test_a_failed_if_match_on_get_is_a_412_envelope() -> None:
    response = _build(ArticleController).get("/articles/1", headers={"if-match": '"stale"'})

    assert response.status_code == 412
    assert response.json()["error"]["code"] == "precondition_failed"
    assert response.json()["error"]["detail"] == {"precondition": "if-match"}


def test_if_match_that_matches_lets_the_get_through() -> None:
    assert _build(ArticleController).get("/articles/1", headers={"if-match": '"v42"'}).status_code == 200
    assert _build(ArticleController).get("/articles/1", headers={"if-match": "*"}).status_code == 200


def test_if_unmodified_since_before_the_modification_is_a_412() -> None:
    client = _build(ArticleController)
    assert client.get("/articles/1", headers={"if-unmodified-since": EARLIER_HTTP}).status_code == 412
    assert client.get("/articles/1", headers={"if-unmodified-since": LATER_HTTP}).status_code == 200


def test_conditional_headers_are_ignored_without_a_validator() -> None:
    client = _build(ArticleController)
    response = client.get(
        "/articles/plain/1",
        headers={"if-none-match": "*", "if-modified-since": LATER_HTTP, "if-match": '"x"'},
    )
    assert response.status_code == 200 and response.json() == {"id": 1}


def test_a_412_is_rendered_by_a_custom_exception_handler() -> None:
    @exception_handler(PreconditionFailedError)
    async def explain(exc: PreconditionFailedError, request: Request) -> Response:
        return Response.json({"stale": exc.detail["precondition"]}, status=412)

    client = _build(ArticleController, global_exception_handlers=[explain])
    response = client.get("/articles/1", headers={"if-match": '"stale"'})
    assert response.status_code == 412 and response.json() == {"stale": "if-match"}


# ---------------------------------------------------------------------------
# request.preconditions.check — skip the expensive work
# ---------------------------------------------------------------------------


@controller("/reports")
class ReportController:
    @get("/{id:int}")
    async def show(self, id: int, request: Request) -> Response:
        calls: Calls = request.app_state.calls
        tag = f"rev-{id}-1"
        if not_modified := request.preconditions.check(etag=tag, last_modified=MODIFIED):
            return not_modified
        calls.loads += 1  # the expensive part
        return Response.json({"id": id}).with_etag(tag).with_last_modified(MODIFIED)

    @put("/{id:int}")
    async def create_only(self, id: int, request: Request) -> dict:
        calls: Calls = request.app_state.calls
        exists = id in (1, 2)
        request.preconditions.check(etag="rev-1" if exists else None, exists=exists)
        calls.saves += 1
        return {"saved": id}


def test_check_short_circuits_before_the_expensive_work() -> None:
    calls = Calls()
    client = _build(ReportController, calls=calls)

    first = client.get("/reports/1")
    assert first.status_code == 200 and calls.loads == 1

    again = client.get("/reports/1", headers={"if-none-match": first.header("etag") or ""})
    assert again.status_code == 304
    assert again.header("etag") == '"rev-1-1"'
    assert again.header("last-modified") == MODIFIED_HTTP
    assert calls.loads == 1  # not loaded again

    changed = client.get("/reports/1", headers={"if-none-match": '"rev-1-0"'})
    assert changed.status_code == 200 and calls.loads == 2


def test_check_enforces_a_create_only_put() -> None:
    calls = Calls()
    client = _build(ReportController, calls=calls)

    assert client.put("/reports/9", headers={"if-none-match": "*"}).status_code == 200  # missing: may create
    assert client.put("/reports/1", headers={"if-none-match": "*"}).status_code == 412  # exists: must not
    assert calls.saves == 1


# ---------------------------------------------------------------------------
# IfMatch + @require_if_match — optimistic concurrency
# ---------------------------------------------------------------------------


@controller("/docs")
class DocumentController:
    version = "v1"

    @put("/{id:int}")
    @require_if_match()
    async def update(self, id: int, body: Json[dict], if_match: IfMatch, request: Request) -> Response:
        if_match.ensure(self.version)
        request.app_state.calls.saves += 1
        return Response.json({"id": id, **body}).with_etag("v2")

    @put("/lenient/{id:int}")
    async def lenient(self, id: int, if_match: IfMatch) -> dict:
        if_match.ensure(self.version)
        return {"present": if_match.present, "star": if_match.star, "tags": list(if_match.tags)}

    @delete("/{id:int}")
    @require_if_match()
    async def remove(self, id: int) -> dict:
        return {"deleted": id}


def test_a_current_if_match_lets_the_update_through() -> None:
    calls = Calls()
    client = _build(DocumentController, calls=calls)

    response = client.put("/docs/1", json={"title": "new"}, headers={"if-match": '"v1"'})

    assert response.status_code == 200
    assert response.header("etag") == '"v2"'
    assert calls.saves == 1


def test_a_stale_if_match_is_a_412_and_nothing_is_saved() -> None:
    calls = Calls()
    client = _build(DocumentController, calls=calls)

    response = client.put("/docs/1", json={"title": "new"}, headers={"if-match": '"v0"'})

    assert response.status_code == 412
    assert response.json()["error"]["code"] == "precondition_failed"
    assert calls.saves == 0


def test_a_missing_if_match_is_a_428_before_the_handler_runs() -> None:
    calls = Calls()
    client = _build(DocumentController, calls=calls)

    for response in (client.put("/docs/1", json={"title": "new"}), client.delete("/docs/1")):
        assert response.status_code == 428
        assert response.json()["error"]["code"] == "precondition_required"
        assert response.json()["error"]["detail"]["reason"] == "if_match_required"
    assert calls.saves == 0
    allowed = client.delete("/docs/1", headers={"if-match": "*"})
    assert allowed.status_code == 200


def test_if_match_star_and_lists() -> None:
    client = _build(DocumentController, calls=Calls())
    assert client.put("/docs/lenient/1", headers={"if-match": "*"}).json() == {
        "present": True,
        "star": True,
        "tags": [],
    }
    listed = client.put("/docs/lenient/1", headers={"if-match": '"a", "v1"'})
    assert listed.json() == {"present": True, "star": False, "tags": ['"a"', '"v1"']}
    assert (
        client.put("/docs/lenient/1", headers={"if-match": 'W/"v1"'}).status_code == 412
    )  # weak never matches


def test_without_the_header_a_lenient_route_proceeds() -> None:
    response = _build(DocumentController, calls=Calls()).put("/docs/lenient/1")
    assert response.status_code == 200 and response.json()["present"] is False


@controller("/locked")
@require_if_match()
class LockedController:
    @put("/{id:int}")
    async def put(self, id: int) -> dict:
        return {"id": id}

    @get("/{id:int}")
    async def read(self, id: int) -> dict:
        return {"id": id}


def test_a_controller_level_requirement_applies_to_each_route() -> None:
    client = _build(LockedController)
    assert client.put("/locked/1").status_code == 428
    assert client.get("/locked/1").status_code == 428
    assert client.put("/locked/1", headers={"if-match": '"x"'}).status_code == 200


# ---------------------------------------------------------------------------
# Cache policy: layering, errors, handler-set values
# ---------------------------------------------------------------------------


@controller("/catalog")
@cache_control(max_age=300, public=True, stale_while_revalidate=60)
class CatalogController:
    @get("/")
    async def listing(self) -> dict:
        return {"items": []}

    @get("/me")
    @cache_control(no_store=True)
    async def mine(self) -> dict:
        return {"me": True}

    @get("/own")
    async def own(self) -> Response:
        return Response.json({"own": True}).with_cache_control(no_cache=True)

    @get("/missing")
    async def missing(self) -> Response:
        return Response.json({"error": "nope"}, status=404)

    @get("/boom")
    async def boom(self) -> dict:
        from lauren import NotFoundError

        raise NotFoundError("gone")

    @post("/")
    async def create(self) -> dict:
        return {"created": True}


def test_controller_policy_applies_to_2xx_get_and_head() -> None:
    client = _build(CatalogController)
    assert client.get("/catalog/").header("cache-control") == "public, max-age=300, stale-while-revalidate=60"
    assert (
        client.head("/catalog/").header("cache-control") == "public, max-age=300, stale-while-revalidate=60"
    )


def test_route_policy_beats_the_controller_policy() -> None:
    assert _build(CatalogController).get("/catalog/me").header("cache-control") == "no-store"


def test_a_handler_set_cache_control_is_never_overwritten() -> None:
    assert _build(CatalogController).get("/catalog/own").header("cache-control") == "no-cache"


def test_errors_never_get_cacheable_headers() -> None:
    client = _build(CatalogController)
    assert client.get("/catalog/missing").header("cache-control") is None
    assert client.get("/catalog/boom").header("cache-control") is None


def test_unsafe_methods_are_left_alone() -> None:
    assert _build(CatalogController).post("/catalog/").header("cache-control") is None


def test_the_policy_is_applied_to_the_304_as_well() -> None:
    @controller("/t")
    @cache_control(max_age=5, private=True)
    class T:
        @get("/")
        async def read(self, request: Request) -> Response:
            return request.preconditions.check(etag="x") or Response.json({}).with_etag("x")

    client = _build(T)
    response = client.get("/t/", headers={"if-none-match": '"x"'})
    assert response.status_code == 304 and response.header("cache-control") == "private, max-age=5"


def test_app_default_applies_where_nothing_closer_is_declared() -> None:
    client = _build(
        CatalogController, ArticleController, default_cache_control={"max_age": 0, "private": True}
    )
    assert client.get("/articles/plain/1").header("cache-control") == "private, max-age=60"  # controller wins
    assert client.get("/catalog/").header("cache-control") != "private, max-age=0"

    @controller("/bare")
    class Bare:
        @get("/")
        async def read(self) -> dict:
            return {}

    assert (
        _build(Bare, default_cache_control={"max_age": 0, "private": True})
        .get("/bare/")
        .header("cache-control")
        == "private, max-age=0"
    )
    assert _build(Bare, default_cache_control="no-cache").get("/bare/").header("cache-control") == "no-cache"


def test_an_invalid_app_default_fails_at_create() -> None:
    with pytest.raises(StartupError) as caught:
        _build(CatalogController, default_cache_control={"public": True, "private": True})
    assert caught.value.detail["reason"] == "invalid_cache_control"


def test_the_high_level_app_forwards_the_options() -> None:
    app = Lauren(default_cache_control={"no_store": True}, auto_etag=True)

    @app.get("/x")
    async def x() -> dict:
        return {"x": 1}

    client = TestClient(app)
    response = client.get("/x")
    assert response.header("cache-control") == "no-store"
    assert (response.header("etag") or "").startswith('W/"')


# ---------------------------------------------------------------------------
# @etag
# ---------------------------------------------------------------------------


@controller("/tagged")
class Tagged:
    @get("/auto")
    @etag(auto=True)
    async def auto(self) -> dict:
        return {"n": 1}

    @get("/auto-size")
    @etag(auto=True, max_size=4)
    async def too_big(self) -> dict:
        return {"n": 1}

    @get("/func")
    @etag(func=lambda response: f"len-{len(response.body)}")
    async def func(self) -> dict:
        return {"n": 1}

    @get("/own-tag")
    @etag(auto=True)
    async def own_tag(self) -> Response:
        return Response.json({"n": 1}).with_etag("mine")

    @get("/stream")
    @etag(auto=True)
    async def stream(self) -> Response:
        async def chunks() -> AsyncIterator[bytes]:
            yield b"abc"

        return Response.stream(chunks())

    @post("/post")
    @etag(auto=True)
    async def post(self) -> dict:
        return {"n": 1}

    @get("/plain")
    async def plain(self) -> dict:
        return {"n": 1}


def test_auto_etag_hashes_the_body_and_enables_304s() -> None:
    client = _build(Tagged)
    first = client.get("/tagged/auto")
    tag = first.header("etag") or ""
    assert tag.startswith('W/"') and first.json() == {"n": 1}
    assert client.get("/tagged/auto").header("etag") == tag  # stable
    again = client.get("/tagged/auto", headers={"if-none-match": tag})
    assert again.status_code == 304 and again.header("etag") == tag


def test_auto_etag_skips_big_bodies_streams_and_other_methods() -> None:
    client = _build(Tagged)
    assert client.get("/tagged/auto-size").header("etag") is None
    assert client.get("/tagged/stream").header("etag") is None
    assert client.post("/tagged/post").header("etag") is None
    assert client.get("/tagged/plain").header("etag") is None


def test_etag_func_gives_a_strong_tag_and_a_handler_tag_wins() -> None:
    client = _build(Tagged)
    assert client.get("/tagged/func").header("etag") == '"len-7"'
    assert client.get("/tagged/own-tag").header("etag") == '"mine"'


def test_app_wide_auto_etag_covers_untagged_routes_but_not_the_closest_declaration() -> None:
    client = _build(Tagged, auto_etag=True)
    assert (client.get("/tagged/plain").header("etag") or "").startswith('W/"')
    assert client.get("/tagged/func").header("etag") == '"len-7"'  # the route's @etag(func=) is closer


# ---------------------------------------------------------------------------
# Where in the pipeline the step runs
# ---------------------------------------------------------------------------


@interceptor()
class StampInterceptor:
    async def intercept(self, context: ExecutionContext, call_handler: Any) -> Response:
        response = await call_handler.handle()
        return response.with_etag("stamped")


@middleware()
class ObserveMiddleware:
    seen: list[int] = []

    async def dispatch(self, request: Request, call_next: Any) -> Response:
        response = await call_next(request)
        type(self).seen.append(response.status)
        return response


@controller("/pipeline")
class PipelineController:
    @get("/stamped")
    @use_interceptors(StampInterceptor)
    async def stamped(self) -> dict:
        return {"ok": True}

    @get("/observed")
    @use_middlewares(ObserveMiddleware)
    async def observed(self) -> Response:
        return Response.json({"ok": True}).with_etag("o")


def test_validators_added_by_an_interceptor_are_honoured() -> None:
    client = _build(PipelineController)
    assert client.get("/pipeline/stamped").header("etag") == '"stamped"'
    assert client.get("/pipeline/stamped", headers={"if-none-match": '"stamped"'}).status_code == 304


def test_route_middlewares_observe_the_final_304() -> None:
    ObserveMiddleware.seen = []
    client = _build(PipelineController)
    assert client.get("/pipeline/observed", headers={"if-none-match": '"o"'}).status_code == 304
    assert ObserveMiddleware.seen == [304]


# ---------------------------------------------------------------------------
# Startup warnings
# ---------------------------------------------------------------------------


class AuthGuard:
    async def can_activate(self, context: ExecutionContext) -> bool:
        return True


def _warnings(log: InMemoryLogger) -> list[str]:
    return log.messages(level=LogLevel.WARN)


def test_public_cache_control_on_a_guarded_route_warns_at_startup() -> None:
    @controller("/private")
    @use_guards(AuthGuard)
    class Guarded:
        @get("/shared")
        @cache_control(public=True, max_age=60)
        async def shared(self) -> dict:
            return {}

        @get("/optin")
        @cache_control(public=True, max_age=60, allow_authenticated=True)
        async def optin(self) -> dict:
            return {}

        @get("/safe")
        @cache_control(private=True, max_age=60)
        async def safe(self) -> dict:
            return {}

    log = InMemoryLogger()
    _build(Guarded, logger=log)

    messages = _warnings(log)
    assert len(messages) == 1
    assert "GET /private/shared" in messages[0]
    assert "/optin" not in messages[0] and "/safe" not in messages[0]


def test_a_public_policy_behind_global_guards_warns_too() -> None:
    @controller("/g")
    @cache_control(public=True, max_age=60)
    class Open:
        @get("/")
        async def read(self) -> dict:
            return {}

    log = InMemoryLogger()
    _build(Open, logger=log, global_guards=[AuthGuard])
    assert any("GET /g" in message for message in _warnings(log))

    quiet = InMemoryLogger()
    _build(Open, logger=quiet)
    assert not _warnings(quiet)


def test_a_policy_on_a_non_get_route_warns_that_it_has_no_effect() -> None:
    @controller("/w")
    class Writes:
        @post("/")
        @cache_control(max_age=5)
        async def create(self) -> dict:
            return {}

    log = InMemoryLogger()
    _build(Writes, logger=log)
    assert any("has no effect" in message and "POST /w" in message for message in _warnings(log))


# ---------------------------------------------------------------------------
# OpenAPI
# ---------------------------------------------------------------------------


def test_openapi_documents_the_if_match_header_and_its_error_responses() -> None:
    @module(controllers=[DocumentController])
    class AppModule:
        pass

    paths = LaurenFactory.create(AppModule).openapi()["paths"]

    required = paths["/docs/{id}"]["put"]
    header = next(p for p in required["parameters"] if p["name"] == "If-Match")
    assert header["in"] == "header" and header["required"] is True
    assert {"412", "428"} <= set(required["responses"])

    lenient = paths["/docs/lenient/{id}"]["put"]
    header = next(p for p in lenient["parameters"] if p["name"] == "If-Match")
    assert header["required"] is False
    assert "412" in lenient["responses"] and "428" not in lenient["responses"]

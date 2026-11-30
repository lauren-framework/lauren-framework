"""``@app.get`` keeps every per-route decorator the function carries (F25).

``Lauren`` wraps a plain function into a method of a synthetic controller. The
wrapper used to copy a hand-written list of ``__lauren_*`` markers, so every
decorator added after that list (``@cache_control``, ``@etag``,
``@require_if_match``, ``@cache_response``, ``@idempotent``) was silently dropped
on an imperative route. The wrapper now carries every marker the function holds.
"""

import pytest

from lauren import (
    Lauren,
    Response,
    exception_handler,
    interceptor,
    middleware,
    use_encoder,
    use_exception_handlers,
    use_guards,
    use_interceptors,
    use_middlewares,
)
from lauren._app import _build_app_controller, _PendingRoute
from lauren.http_caching import cache_control, etag, require_if_match
from lauren.serialization import StdlibJSONEncoder
from lauren.testing import TestClient


@interceptor()
class _Tag:
    async def intercept(self, ctx, call_handler):
        return (await call_handler.handle()).with_header("x-tag", "1")


@middleware()
class _Stamp:
    async def dispatch(self, request, call_next):
        return (await call_next(request)).with_header("x-stamp", "1")


class _Deny:
    async def can_activate(self, ctx) -> bool:
        return False


class _Boom(Exception): ...


@exception_handler(_Boom)
class _BoomHandler:
    async def catch(self, exc, request) -> Response:
        return Response(b"handled", status=418)


class _MarkerEncoder(StdlibJSONEncoder):
    def encode(self, value):
        return b'{"encoder": "route"}'

    def encode_compact(self, value):
        return b'{"encoder": "route"}'


def _client(app: Lauren) -> TestClient:
    return TestClient(app)


def test_use_interceptors_applies_above_and_below_the_route_decorator():
    app = Lauren()

    @app.get("/below")
    @use_interceptors(_Tag)
    async def below() -> dict:
        return {"ok": True}

    @use_interceptors(_Tag)
    @app.get("/above")
    async def above() -> dict:
        return {"ok": True}

    with _client(app) as client:
        assert client.get("/below").headers.get("x-tag") == "1"
        assert client.get("/above").headers.get("x-tag") == "1"


def test_use_encoder_applies_to_an_imperative_route():
    app = Lauren()

    @app.get("/enc")
    @use_encoder(_MarkerEncoder())
    async def enc() -> dict:
        return {"plain": True}

    with _client(app) as client:
        assert client.get("/enc").json() == {"encoder": "route"}


def test_use_guards_middlewares_and_exception_handlers_apply():
    app = Lauren()

    @app.get("/guarded")
    @use_guards(_Deny)
    async def guarded() -> dict:
        return {"ok": True}

    @app.get("/stamped")
    @use_middlewares(_Stamp)
    async def stamped() -> dict:
        return {"ok": True}

    @app.get("/boom")
    @use_exception_handlers(_BoomHandler)
    async def boom() -> dict:
        raise _Boom()

    with _client(app) as client:
        assert client.get("/guarded").status_code == 403
        assert client.get("/stamped").headers.get("x-stamp") == "1"
        assert client.get("/boom").status_code == 418


def test_cache_control_applies_to_an_imperative_route():
    app = Lauren()

    @app.get("/cc")
    @cache_control(max_age=60, public=True)
    async def cc() -> dict:
        return {"ok": True}

    with _client(app) as client:
        assert client.get("/cc").headers.get("cache-control") == "public, max-age=60"


def test_etag_applies_to_an_imperative_route():
    app = Lauren()

    @app.get("/tagged")
    @etag(auto=True)
    async def tagged() -> dict:
        return {"ok": True}

    with _client(app) as client:
        first = client.get("/tagged")
        assert first.headers.get("etag", "").startswith('W/"')
        revalidated = client.get("/tagged", headers={"If-None-Match": first.headers["etag"]})
        assert revalidated.status_code == 304


def test_require_if_match_applies_to_an_imperative_route():
    app = Lauren()

    @app.put("/doc")
    @require_if_match()
    async def doc() -> dict:
        return {"ok": True}

    with _client(app) as client:
        assert client.put("/doc").status_code == 428


@pytest.mark.parametrize(
    "marker",
    [
        "__lauren_use_guards__",
        "__lauren_use_interceptors__",
        "__lauren_use_encoder__",
        "__lauren_cache_control__",
        "__lauren_etag__",
        "__lauren_require_if_match__",
        "__lauren_cache_response__",
        "__lauren_idempotent__",
        "__lauren_openapi_security__",
        "__lauren_a_decorator_from_the_future__",
    ],
)
def test_every_lauren_marker_on_the_function_reaches_the_synthetic_method(marker):
    sentinel = object()

    async def handler() -> dict:
        return {}

    setattr(handler, marker, sentinel)
    controller_cls = _build_app_controller([_PendingRoute(method="GET", path="/x", fn=handler, kwargs={})])

    assert getattr(controller_cls.handler, marker) is sentinel


def test_the_route_marker_of_the_original_function_is_not_duplicated():
    async def handler() -> dict:
        return {}

    controller_cls = _build_app_controller([_PendingRoute(method="GET", path="/x", fn=handler, kwargs={})])

    assert len(controller_cls.handler.__lauren_route__) == 1
    assert not hasattr(handler, "__lauren_route__")


def test_a_route_registered_with_the_library_decorator_is_not_registered_twice():
    from lauren import get

    app = Lauren()

    @app.get("/imperative")
    @get("/declarative")
    async def both() -> dict:
        return {"ok": True}

    with _client(app) as client:
        assert client.get("/imperative").status_code == 200
        assert client.get("/declarative").status_code == 404

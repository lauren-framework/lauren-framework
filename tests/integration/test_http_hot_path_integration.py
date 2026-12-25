"""The dispatcher's shortcuts and its general path answer the same requests the same way.

A route without interceptors skips the ``CallHandler`` chain, and an app without
global guards / interceptors uses the compiled chains as they are. The same
controller is therefore served by two apps: one bare, one with pass-through
global components that force the general path.
"""

from __future__ import annotations

from typing import Any

import pytest

from lauren import (
    CallHandler,
    ExecutionContext,
    LaurenFactory,
    Path,
    Query,
    controller,
    exception_handler,
    get,
    injectable,
    interceptor,
    module,
    use_exception_handlers,
    use_guards,
)
from lauren.exceptions import NotFoundError
from lauren.testing import TestClient
from lauren.types import Response


@injectable()
class DenyWithHeader:
    async def can_activate(self, ctx: ExecutionContext) -> bool:
        return "x-deny" not in ctx.request.headers


@interceptor()
class PassThrough:
    async def intercept(self, ctx: ExecutionContext, call_handler: CallHandler) -> Any:
        return await call_handler.handle()


@injectable()
class AllowAll:
    async def can_activate(self, ctx: ExecutionContext) -> bool:
        return True


class RouteError(Exception):
    pass


@exception_handler(RouteError)
class RouteHandler:
    async def catch(self, exc: RouteError, request: Any) -> Response:
        return Response.json({"handled_by": "route"}, status=409)


@exception_handler(RouteError, KeyError)
class GlobalHandler:
    async def catch(self, exc: Exception, request: Any) -> Response:
        return Response.json({"handled_by": "global"}, status=410)


@controller("/r")
@use_guards(DenyWithHeader)
class Routes:
    @get("/dict/{n}")
    async def as_dict(self, n: Path[int], q: Query[int] = 0) -> dict:
        return {"n": n, "q": q}

    @get("/sync")
    def sync(self) -> dict:
        return {"sync": True}

    @get("/none")
    async def none(self) -> None:
        return None

    @get("/tuple")
    async def as_tuple(self) -> Any:
        return {"made": 1}, 201, {"x-made": "yes"}

    @get("/response")
    async def response(self) -> Response:
        return Response.text("hi").with_header("x-a", "1")

    @get("/http-error")
    async def http_error(self) -> dict:
        raise NotFoundError("gone fishing", detail={"id": 7})

    @get("/crash")
    async def crash(self) -> dict:
        raise RuntimeError("boom")

    @get("/route-handler")
    @use_exception_handlers(RouteHandler)
    async def route_handler(self) -> dict:
        raise RouteError

    @get("/global-handler")
    async def global_handler(self) -> dict:
        raise KeyError("x")


@module(controllers=[Routes], providers=[DenyWithHeader, AllowAll])
class AppModule:
    pass


def _client(**options: Any) -> TestClient:
    app = LaurenFactory.create(AppModule, global_exception_handlers=[GlobalHandler], **options)
    return TestClient(app, raise_server_exceptions=False)


@pytest.mark.parametrize(
    ("path", "headers", "status"),
    [
        ("/r/dict/5?q=2", {}, 200),
        ("/r/dict/abc?q=zz", {}, 422),
        ("/r/dict/5", {"x-deny": "1"}, 403),
        ("/r/sync", {}, 200),
        ("/r/none", {}, 204),
        ("/r/tuple", {}, 201),
        ("/r/response", {}, 200),
        ("/r/http-error", {}, 404),
        ("/r/crash", {}, 500),
        ("/r/route-handler", {}, 409),
        ("/r/global-handler", {}, 410),
        ("/r/missing", {}, 404),
    ],
)
def test_the_short_and_the_general_dispatch_answer_alike(
    path: str, headers: dict[str, str], status: int
) -> None:
    short = _client()
    general = _client(global_interceptors=[PassThrough], global_guards=[AllowAll])
    for _ in range(2):  # the second round runs on pooled objects
        a, b = short.get(path, headers=headers), general.get(path, headers=headers)
        assert a.status_code == b.status_code == status
        assert a.content == b.content
        assert sorted(a.headers.items()) == sorted(b.headers.items())

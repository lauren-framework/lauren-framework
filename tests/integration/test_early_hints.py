"""``103 Early Hints`` through the dispatcher: who can send them, and when nothing is sent."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from lauren import (
    ExecutionContext,
    LaurenFactory,
    Link,
    Request,
    Response,
    controller,
    early_hints,
    get,
    injectable,
    middleware,
    module,
    use_guards,
    use_middlewares,
)
from lauren.signals import RequestFinished
from lauren.testing import AsyncTestClient, TestClient

EXTENSION = "http.response.early_hint"
CSS = Link.preload("/app.css", as_="style")
JS = Link.preload("/app.js", as_="script")
CDN = Link.preconnect("https://cdn.example.com")


@injectable()
class HintingGuard:
    async def can_activate(self, ctx: ExecutionContext) -> bool:
        await ctx.request.send_early_hints(CDN)
        return "deny" not in ctx.request.query_params


@middleware()
class HintingMiddleware:
    async def dispatch(self, request: Request, call_next: Any) -> Response:
        await request.send_early_hints(CDN)
        response = await call_next(request)
        await request.send_early_hints(JS)  # still before the final response
        return response


@controller("/")
class PageController:
    @get("/handler")
    async def handler(self, request: Request) -> dict:
        await request.send_early_hints(CSS, JS)
        await request.send_early_hints()
        await request.send_early_hints(CDN)
        return {}

    @get("/guard")
    @use_guards(HintingGuard)
    @early_hints(CSS)
    async def guard(self) -> dict:
        return {}

    @get("/middleware")
    @use_middlewares(HintingMiddleware)
    async def by_middleware(self) -> dict:
        return {}

    @get("/plain")
    async def plain(self) -> dict:
        return {}

    @get("/url/{id:int}", name="asset")
    async def with_url(self, id: int, request: Request) -> dict:
        await request.send_early_hints(Link.preload(request.url_path_for("asset", id=id), as_="fetch"))
        return {}

    @get("/string")
    async def string(self, request: Request) -> dict:
        await request.send_early_hints("</a>; rel=preload")  # type: ignore[arg-type]
        return {}

    @get("/stream")
    async def stream(self, request: Request) -> Response:
        async def body() -> Any:
            await request.send_early_hints(JS)
            yield b"x"

        await request.send_early_hints(CSS)
        return Response.stream(body())

    @get("/slow", timeout=0.05)
    async def slow(self, request: Request) -> dict:
        await request.send_early_hints(CSS)
        await asyncio.sleep(30)
        return {}

    @get("/error")
    async def error(self, request: Request) -> dict:
        await request.send_early_hints(CSS)
        raise RuntimeError("boom")


@controller("/site")
@early_hints(CSS, CDN)
class SiteController:
    @get("/")
    @early_hints(JS, CSS)
    def index(self) -> dict:
        return {}


@module(controllers=[PageController, SiteController])
class AppModule: ...


@pytest.fixture()
def app() -> Any:
    return LaurenFactory.create(AppModule)


@pytest.mark.parametrize(
    ("path", "links"),
    [
        ("/handler", [CSS, JS, CDN]),
        ("/guard", [CDN, CSS]),
        ("/guard?deny", [CDN]),  # the route's own links are not sent to a refused client
        ("/middleware", [CDN, JS]),
        ("/plain", []),
        ("/url/7", ["</url/7>; rel=preload; as=fetch"]),
        ("/site/", [CSS, CDN, JS]),  # controller first, no duplicate, sync handler
        ("/stream", [CSS]),  # nothing once the response has started
    ],
)
def test_who_sends_what(app: Any, path: str, links: list) -> None:
    with TestClient(app) as client:
        response = client.get(path)
    assert response.status_code == (403 if "deny" in path else 200)
    assert response.early_hints == [str(link) for link in links]
    assert response.header("link") is None


@pytest.mark.parametrize(("path", "status"), [("/slow", 504), ("/error", 500), ("/handler", 200)])
def test_hints_precede_errors_and_head_responses(app: Any, path: str, status: int) -> None:
    with TestClient(app) as client:
        response = client.request("HEAD" if status == 200 else "GET", path)
    assert response.status_code == status
    assert response.early_hints[0] == str(CSS)


def test_a_streamed_test_response_has_them(app: Any) -> None:
    with TestClient(app) as client, client.stream("GET", "/stream") as response:
        assert response.early_hints == [str(CSS)]


def test_a_string_is_refused_even_without_the_extension(app: Any) -> None:
    with TestClient(app, raise_server_exceptions=True) as client:
        with pytest.raises(TypeError, match="Link objects"):
            client.get("/string")


async def _drive(app: Any, path: str, send: Any = None, **scope: Any) -> list[dict]:
    sent: list[dict] = []

    async def record(message: dict) -> None:
        sent.append(message)

    async def receive() -> dict:
        return {"type": "http.request", "body": b"", "more_body": False}

    async with AsyncTestClient(app):
        await app(
            {
                "type": "http",
                "method": "GET",
                "path": path,
                "query_string": b"",
                "headers": [],
                "http_version": "2",
                **scope,
            },
            receive,
            send(record) if send else record,
        )
    return sent


async def test_the_message_follows_the_extension(app: Any) -> None:
    sent = await _drive(app, "/handler", extensions={EXTENSION: {}})
    assert sent[0] == {"type": EXTENSION, "links": [str(CSS).encode(), str(JS).encode()]}
    assert [m["type"] for m in sent] == [EXTENSION, EXTENSION, "http.response.start", "http.response.body"]


@pytest.mark.parametrize(
    "scope",
    [
        {},
        {"extensions": None},
        {"extensions": {"tls": {}}},
        {"extensions": {EXTENSION: {}}, "http_version": "1.0"},
    ],
)
@pytest.mark.parametrize("path", ["/handler", "/site/", "/guard"])
async def test_nothing_is_sent_without_support(app: Any, path: str, scope: dict) -> None:
    sent = await _drive(app, path, **scope)
    assert [m["type"] for m in sent] == ["http.response.start", "http.response.body"]


async def test_a_lost_client_does_not_fail_the_handler() -> None:
    reached: list[bool] = []

    @controller("/")
    class Lost:
        @get("/")
        async def index(self, request: Request) -> dict:
            await request.send_early_hints(CSS)
            await request.send_early_hints(JS)
            reached.append(request.disconnected)
            return {}

    @module(controllers=[Lost])
    class LostModule: ...

    attempts: list[str] = []

    def broken(_record: Any) -> Any:
        async def send(message: dict) -> None:
            attempts.append(message["type"])
            raise OSError("client is gone")

        return send

    await _drive(LaurenFactory.create(LostModule), "/", broken, extensions={EXTENSION: {}})
    assert reached == [True]
    assert attempts.count(EXTENSION) == 1


def test_no_hints_after_a_simulated_disconnect() -> None:
    @controller("/")
    class Late:
        @get("/")
        async def index(self, request: Request) -> dict:
            await request.send_early_hints(CSS)
            async with request.shield():
                await asyncio.sleep(0.2)
                await request.send_early_hints(JS)
            return {}

    @module(controllers=[Late])
    class LateModule: ...

    with TestClient(LaurenFactory.create(LateModule)) as client:
        response = client.get("/", disconnect_after=0.05)
    assert response.aborted and response.early_hints == [str(CSS)]


def test_with_a_send_wrapped_for_signals_and_in_a_mounted_app(app: Any) -> None:
    @module()
    class Root: ...

    root = LaurenFactory.create(Root)
    root.mount("/sub", app)
    finished: list[Any] = []

    @app.signals.on(RequestFinished)
    async def on_finished(event: Any) -> None:
        finished.append(event)

    with TestClient(root) as client:
        response = client.get("/sub/handler")
        assert response.early_hints == [str(CSS), str(JS), str(CDN)]
        assert client.get("/sub/plain").early_hints == []
    assert len(finished) == 2


def test_module_links_come_first() -> None:
    @controller("/")
    @early_hints(CSS)
    class Page:
        @get("/")
        @early_hints(JS)
        async def index(self) -> dict:
            return {}

    @early_hints(CDN)
    @module(controllers=[Page])
    class PageModule: ...

    with TestClient(LaurenFactory.create(PageModule)) as client:
        assert client.get("/").early_hints == [str(CDN), str(CSS), str(JS)]


def test_a_subclass_does_not_inherit_the_links() -> None:
    @controller("/child")
    class Child(SiteController):
        @get("/own")
        async def own(self) -> dict:
            return {}

    @module(controllers=[Child])
    class ChildModule: ...

    with TestClient(LaurenFactory.create(ChildModule)) as client:
        assert client.get("/child/own").early_hints == []

"""A retry of an ``@idempotent`` logout ends the session as the lost response would have done."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from lauren import (
    InMemoryRevocationStore,
    InMemorySessionStore,
    LaurenFactory,
    Request,
    Response,
    Session,
    SessionConfig,
    SignedCookieSessionStore,
    controller,
    get,
    middleware,
    module,
    post,
)
from lauren.cache import CacheModule, idempotent
from lauren.stores import MemoryStore, Store, StoresModule
from lauren.testing import TestClient

COOKIE = "lauren_session"


def _tenant(ctx: Any) -> str | None:
    return ctx.request.headers.get("x-scope")


@controller("/")
class AuthController:
    @post("/login/{user}")
    async def login(self, user: str, session: Session) -> dict:
        session.regenerate_id()
        session["user_id"] = user
        return {"ok": True}

    @get("/me")
    async def me(self, session: Session) -> dict:
        return {"user": session.get("user_id")}

    @post("/logout/invalidate")
    @idempotent(scope=_tenant)
    async def by_invalidate(self, session: Session) -> dict:
        session.invalidate()
        return {"bye": True}

    @post("/logout/clear")
    @idempotent(scope=_tenant)
    async def by_clear(self, session: Session) -> dict:
        session.clear()
        return {"bye": True}

    @post("/logout/clear-and-flash")
    @idempotent(scope=_tenant)
    async def by_clear_with_flash(self, session: Session) -> dict:
        session.clear()
        session["flash"] = "bye"
        return {"bye": True}

    @post("/switch")
    @idempotent(scope=_tenant)
    async def switch(self, session: Session) -> dict:
        session.clear()
        session.regenerate_id()
        session["user_id"] = "eve"
        return {"now": "eve"}

    @post("/reset")
    @idempotent(scope=_tenant)
    async def reset(self, session: Session) -> dict:
        session.clear()
        session["cart"] = [1]
        return {"cart": 1}

    @post("/visit")
    async def visit(self, session: Session) -> dict:
        session["cart"] = [1, 2]
        return {}

    @post("/logout/streamed")
    @idempotent(scope=_tenant)
    async def streamed(self, session: Session) -> Response:
        session.invalidate()

        async def body() -> Any:
            yield b"bye"

        return Response.stream(body())

    @post("/orders")
    @idempotent(scope=_tenant)
    async def order(self, session: Session) -> dict:
        session["orders"] = 1
        return {"order": 1}


LOGOUTS = ["/logout/invalidate", "/logout/clear", "/logout/clear-and-flash"]


def _client(store: Any = None, **options: Any) -> TestClient:
    @module(
        imports=[StoresModule.for_root(default=MemoryStore(max_entries=1000)), CacheModule.for_root()],
        controllers=[AuthController],
    )
    class AppModule:
        pass

    config = SessionConfig(
        secret="s" * 32,
        store=store or SignedCookieSessionStore(),
        cookie_name=COOKIE,
        secure=False,
        **options,
    )
    return TestClient(LaurenFactory.create(AppModule, sessions=config))


def _login(client: TestClient, user: str) -> str:
    client.cookies.clear()
    cookie = client.post(f"/login/{user}").cookies[COOKIE]
    client.cookies.clear()
    return cookie


def _send(client: TestClient, method: str, path: str, cookie: str | None, **headers: str) -> Any:
    client.cookies.clear()
    if cookie is not None:
        headers["cookie"] = f"{COOKIE}={cookie}"
    response = client.request(method, path, headers=headers)
    client.cookies.clear()
    return response


def _user(client: TestClient, cookie: str) -> str | None:
    return _send(client, "GET", "/me", cookie).json()["user"]


def _deletes_cookie(response: Any) -> bool:
    return any(
        c.startswith(f"{COOKIE}=;") and "Max-Age=0" in c for c in response.headers.getall("set-cookie")
    )


KEY = {"idempotency-key": "k"}
SCOPED = {**KEY, "x-scope": "t"}


@pytest.mark.parametrize("headers", [KEY, SCOPED], ids=["caller", "scope"])
@pytest.mark.parametrize("path", LOGOUTS)
def test_a_replayed_logout_deletes_the_session_cookie(path: str, headers: dict[str, str]) -> None:
    with _client() as client:
        cookie = _login(client, "ada")
        _send(client, "POST", path, cookie, **headers)  # its response is lost: the browser keeps the cookie
        retry = _send(client, "POST", path, cookie, **headers)
        assert retry.headers["idempotent-replayed"] == "true"
        assert retry.json() == {"bye": True}
        assert _deletes_cookie(retry)


STORES: dict[str, Callable[[], dict[str, Any]]] = {
    "server": lambda: {"store": InMemorySessionStore()},
    "cookie-revocation": lambda: {"revocation_store": InMemoryRevocationStore(), "max_age": 3600},
}


@pytest.mark.parametrize("path", LOGOUTS)
@pytest.mark.parametrize("kind", STORES)
def test_a_replayed_logout_deletes_the_cookie_of_a_session_that_has_ended(kind: str, path: str) -> None:
    with _client(**STORES[kind]()) as client:
        cookie = _login(client, "ada")
        _send(client, "POST", path, cookie, **SCOPED)
        assert _user(client, cookie) is None
        retry = _send(client, "POST", path, cookie, **SCOPED)
        assert retry.headers["idempotent-replayed"] == "true"
        assert _deletes_cookie(retry)


@pytest.mark.parametrize("path", LOGOUTS)
@pytest.mark.parametrize("kind", ["cookie", *STORES])
def test_another_session_is_neither_ended_nor_told_that_it_was(kind: str, path: str) -> None:
    with _client(**STORES.get(kind, dict)()) as client:
        ada, bob = _login(client, "ada"), _login(client, "bob")
        _send(client, "POST", path, ada, **SCOPED)
        other = _send(client, "POST", path, bob, **SCOPED)  # the scope names both
        assert other.status_code == 422
        assert other.json()["error"]["code"] == "idempotency_caller_mismatch"
        assert not other.headers.getall("set-cookie")
        assert _user(client, bob) == "bob"


def test_a_logout_whose_response_cannot_be_replayed_deletes_the_cookie_too() -> None:
    with _client() as client:
        cookie = _login(client, "ada")
        _send(client, "POST", "/logout/streamed", cookie, **SCOPED)
        retry = _send(client, "POST", "/logout/streamed", cookie, **SCOPED)
        assert retry.status_code == 409
        assert _deletes_cookie(retry)


def test_a_session_that_goes_on_gets_no_cookie_from_a_replay() -> None:
    with _client() as client:
        ada, bob = _login(client, "ada"), _login(client, "bob")
        assert _send(client, "POST", "/orders", ada, **SCOPED).headers.getall("set-cookie")
        for cookie in (ada, bob, None):
            retry = _send(client, "POST", "/orders", cookie, **SCOPED)
            assert retry.json() == {"order": 1}
            assert not retry.headers.getall("set-cookie")


def test_the_record_does_not_contain_the_session_cookie() -> None:
    with _client() as client:
        cookie = _login(client, "ada")
        _send(client, "POST", "/logout/invalidate", cookie, **SCOPED)
        entries = client.resolve(Store)._map._data  # type: ignore[attr-defined]
        assert entries
        assert not any(cookie.encode() in repr(entry).encode() for entry in entries.values())


@pytest.mark.parametrize("kind", ["cookie", *STORES])
def test_a_session_that_is_cleared_for_another_user_goes_on(kind: str) -> None:
    with _client(**STORES.get(kind, dict)()) as client:
        old = _login(client, "ada")
        new = _send(client, "POST", "/switch", old, **SCOPED).cookies[COOKIE]
        for cookie in (new, old):  # the first response arrived, or it was lost
            retry = _send(client, "POST", "/switch", cookie, **SCOPED)
            assert (retry.status_code, retry.json()) == (200, {"now": "eve"})
            assert not retry.headers.getall("set-cookie")
        assert _user(client, new) == "eve"


def test_without_a_user_a_cleared_session_that_holds_new_data_goes_on() -> None:
    with _client() as client:
        old = _send(client, "POST", "/visit", None).cookies[COOKIE]
        new = _send(client, "POST", "/reset", old, **SCOPED).cookies[COOKIE]
        for cookie in (new, old):
            retry = _send(client, "POST", "/reset", cookie, **SCOPED)
            assert (retry.status_code, retry.json()) == (200, {"cart": 1})
            assert not retry.headers.getall("set-cookie")


@pytest.mark.parametrize("path", LOGOUTS)
@pytest.mark.parametrize("with_id", [True, False])
def test_a_session_the_app_made_itself_is_not_ended_for_somebody_else(path: str, with_id: bool) -> None:
    rows = {"a": {"user_id": "ada"}, "b": {"user_id": "bob"}}

    @middleware()
    class OwnSessions:
        async def dispatch(self, request: Request, call_next: Any) -> Response:
            key = request.cookies.get("sid", "")
            session = Session(data=rows.get(key), id=key if with_id else "", is_new=key not in rows)
            request.state.session = session
            response = await call_next(request)
            if session.is_modified:
                rows.pop(key, None)
            return response

    @controller("/logout")
    class Logout:
        @post("/{how}")
        @idempotent(scope=_tenant)
        async def logout(self, how: str, request: Request) -> dict:
            session = request.state.session
            session.invalidate() if how == "invalidate" else session.clear()
            return {"bye": True}

    @module(imports=[CacheModule.for_root()], controllers=[Logout])
    class AppModule:
        pass

    with TestClient(LaurenFactory.create(AppModule, global_middlewares=[OwnSessions])) as client:
        first = client.post(path, headers={**SCOPED, "cookie": "sid=a"})
        assert first.status_code == 200 and list(rows) == ["b"]
        other = client.post(path, headers={**SCOPED, "cookie": "sid=b"})
        assert other.status_code == 422
        assert other.json()["error"]["code"] == "idempotency_caller_mismatch"
        assert list(rows) == ["b"]
        assert client.post(path, headers={**SCOPED, "cookie": "sid=a"}).json() == {"bye": True}

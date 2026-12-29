"""While the session or revocation store fails, nobody is logged in and nobody is logged out."""

from __future__ import annotations

import asyncio
import base64
import bz2
import gzip
import json
import logging
import lzma
import zlib
from types import SimpleNamespace
from typing import Any, Callable

import pytest

from lauren import (
    CacheModule,
    InMemoryRevocationStore,
    InMemorySessionStore,
    LaurenFactory,
    Session,
    SessionConfig,
    SignedCookieSessionStore,
    cache_response,
    controller,
    get,
    middleware,
    module,
    post,
    use_guards,
)
from lauren._sessions._config import resolve_session_config
from lauren._sessions._engine import _SessionEngine
from lauren._sessions._outage import UnavailableSession, is_outage
from lauren.cache import idempotent
from lauren.exceptions import SessionUnavailableError
from lauren.stores import MemoryStore, StoreSessionStore, StoresModule
from lauren.testing import TestClient

SECRET_DETAIL = "redis-7.internal:6379"


class Outage(Exception):
    """Like the errors of redis-py: not an ``OSError``."""


def _down(cls: type, names: tuple[str, ...]) -> type:
    """``cls`` with methods that raise while their name is in ``down``; calls are recorded."""

    def make(name: str) -> Any:
        async def call(self: Any, *args: Any, **kwargs: Any) -> Any:
            self.calls.append(name)
            if name in self.down:
                raise Outage(SECRET_DETAIL)
            return await getattr(cls, name)(self, *args, **kwargs)

        return call

    def init(self: Any) -> None:
        cls.__init__(self)
        self.down = set()
        self.calls = []

    return type(f"Failing{cls.__name__}", (cls,), {"__init__": init, **{n: make(n) for n in names}})


SESSION_CALLS = ("load", "save", "delete", "_end", "_has_ended")
REVOCATION_CALLS = ("_end_token", "is_token_revoked", "user_cutoff")
Sessions: Any = _down(InMemorySessionStore, SESSION_CALLS)


class _Own:
    """A store of the application: the public methods only, so it takes no notes about ended sessions."""

    requires_secret = True
    client_side = False

    def __init__(self) -> None:
        self._inner = InMemorySessionStore()
        self.new_id = self._inner.new_id
        self._count = self._inner._count

    async def load(self, session_id: str) -> dict[str, Any] | None:
        return await self._inner.load(session_id)

    async def save(self, session_id: str, data: dict[str, Any], *, max_age: int | None) -> None:
        await self._inner.save(session_id, data, max_age=max_age)

    async def delete(self, session_id: str) -> None:
        await self._inner.delete(session_id)


OwnSessions: Any = _down(_Own, ("load", "save", "delete"))
Revocations: Any = _down(InMemoryRevocationStore, REVOCATION_CALLS)


@middleware()
class Reader:
    """Reads the session when the client asks for it."""

    async def dispatch(self, request: Any, call_next: Any) -> Any:
        if request.headers.get("x-read"):
            bool(request.state.session)
        return await call_next(request)


class LoggedIn:
    async def can_activate(self, ctx: Any) -> bool:
        return "user_id" in ctx.request.state.session


def build(**config: Any) -> tuple[TestClient, list[str]]:
    runs: list[str] = []

    @controller("/s")
    class Api:
        @get("/plain")
        async def plain(self) -> dict[str, Any]:
            return {"ok": True}

        @get("/")
        async def show(self, session: Session) -> dict[str, Any]:
            runs.append("show")
            return {"user_id": session.get("user_id"), "new": session.is_new}

        @get("/guarded")
        @use_guards(LoggedIn)
        async def guarded(self) -> dict[str, Any]:
            runs.append("guarded")
            return {}

        @post("/login")
        async def login(self, session: Session) -> dict[str, Any]:
            session.regenerate_id()
            session["user_id"] = "u1"
            return {}

        @post("/write")
        async def write(self, session: Session) -> dict[str, Any]:
            runs.append("write")
            session["n"] = 1
            return {}

        @post("/bad-data")
        async def bad_data(self, session: Session) -> dict[str, Any]:
            session["n"] = object()
            return {}

        @post("/too-large")
        async def too_large(self, session: Session) -> dict[str, Any]:
            session.regenerate_id()
            session["n"] = "x" * 5000
            return {}

        @post("/logout")
        async def logout(self, session: Session) -> dict[str, Any]:
            session.invalidate()
            return {}

        @post("/pay")
        @idempotent()
        async def pay(self) -> dict[str, Any]:
            runs.append("pay")
            return {"payment": len(runs)}

        @post("/pay-scoped")
        @idempotent(scope=lambda ctx: ctx.request.state.session.get("user_id"))
        async def pay_scoped(self) -> dict[str, Any]:
            runs.append("pay")
            return {"payment": len(runs)}

        @post("/pay-token")
        @idempotent(scope=lambda ctx: ctx.request.headers["x-user"])
        async def pay_token(self) -> dict[str, Any]:
            runs.append("pay")
            return {"payment": len(runs)}

        @get("/mine")
        @cache_response(ttl=60, key=lambda ctx: ctx.request.state.session.get("user_id"))
        async def mine(self) -> dict[str, Any]:
            runs.append("mine")
            return {}

    imports = [StoresModule.for_root(default=MemoryStore(max_entries=100)), CacheModule.for_root()]

    @module(controllers=[Api], imports=imports)
    class AppModule: ...

    sessions = SessionConfig(secret="s" * 32, **config)
    return TestClient(LaurenFactory.create(AppModule, sessions=sessions, global_middlewares=[Reader])), runs


KINDS: dict[str, Callable[[], tuple[dict[str, Any], Any, set[str]]]] = {}


def _kind(name: str) -> Any:
    def add(make: Any) -> Any:
        KINDS[name] = make
        return make

    return add


@_kind("session store")
def _plain() -> Any:
    store = Sessions()
    return {"store": store}, store, {"load"}


@_kind("notes of a session store")
def _notes() -> Any:
    store = Sessions()
    return {"store": store}, store, {"_has_ended"}


@_kind("session store with revocation")
def _revocable() -> Any:
    store = Sessions()
    return {"store": store, "revocation_store": InMemoryRevocationStore()}, store, {"load"}


@_kind("cutoffs of a session store")
def _cutoffs() -> Any:
    store = Revocations()
    return {"store": InMemorySessionStore(), "revocation_store": store}, store, {"user_cutoff"}


@_kind("cutoffs of a cookie store")
def _cookie_cutoffs() -> Any:
    store = Revocations()
    return {"store": SignedCookieSessionStore(), "revocation_store": store}, store, {"user_cutoff"}


@_kind("tokens of a cookie store")
def _cookie_tokens() -> Any:
    store = Revocations()
    return {"store": SignedCookieSessionStore(), "revocation_store": store}, store, {"is_token_revoked"}


@pytest.fixture(params=KINDS.values(), ids=KINDS)
def failing(request: pytest.FixtureRequest) -> Any:
    """A logged-in client whose session cannot be loaded, and the function that repairs the store."""
    config, store, down = request.param()
    client, runs = build(**config)
    with client:
        assert client.post("/s/login").status_code == 200
        store.down = down
        yield client, runs, store.down.clear


def assert_unavailable(response: Any) -> None:
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "session_unavailable"
    assert SECRET_DETAIL not in response.text
    assert "Outage" not in response.text
    assert response.header("retry-after") is None
    assert response.header("set-cookie") is None


def test_a_route_that_does_not_use_the_session_answers(failing: Any) -> None:
    client, _, repair = failing
    response = client.get("/s/plain")
    assert response.status_code == 200
    assert response.header("set-cookie") is None
    repair()
    assert client.get("/s/").json() == {"user_id": "u1", "new": False}


@pytest.mark.parametrize(
    ("method", "path", "headers"),
    [
        ("GET", "/s/", {}),
        ("GET", "/s/guarded", {}),
        ("GET", "/s/plain", {"x-read": "1"}),
        ("GET", "/s/mine", {}),
        ("POST", "/s/write", {}),
        ("POST", "/s/login", {}),
        ("POST", "/s/logout", {}),
        ("POST", "/s/pay", {"idempotency-key": "k"}),
        ("POST", "/s/pay", {"idempotency-key": "k", "authorization": "Bearer t"}),
        ("POST", "/s/pay-scoped", {"idempotency-key": "k"}),
    ],
)
def test_every_use_of_the_session_is_a_503(failing: Any, method: str, path: str, headers: Any) -> None:
    client, runs, repair = failing
    assert_unavailable(client.request(method, path, headers=headers))
    assert runs == []
    repair()
    assert client.get("/s/").json() == {"user_id": "u1", "new": False}


async def test_other_errors_of_the_request_are_not_blamed_on_the_store() -> None:
    """Else every error in the log starts with the store's traceback, and names what no client may see."""
    store = Sessions()
    engine = _SessionEngine(resolve_session_config(SessionConfig(secret="s" * 32, store=store)))
    store.down = {"load"}
    request = SimpleNamespace(
        cookies={engine.cookie_name: engine.signer.sign("some-id")}, state=SimpleNamespace()
    )

    async def fails(_: Any) -> Any:
        raise RuntimeError("the handler's own")

    with pytest.raises(RuntimeError) as caught:
        await engine.dispatch(request, fails)  # type: ignore[arg-type]
    assert "unavailable" in repr(request.state.session)
    assert caught.value.__context__ is None


def test_idempotency_with_a_scope_of_its_own_does_not_need_the_session(failing: Any) -> None:
    client, runs, _ = failing
    for _ in range(2):
        response = client.post("/s/pay-token", headers={"idempotency-key": "k", "x-user": "u1"})
        assert response.json() == {"payment": 1}
    assert runs == ["pay"]


def test_a_visitor_without_a_cookie_is_new_during_an_outage() -> None:
    store = Sessions()
    client, _ = build(store=store)
    store.down = {"load"}
    with client:
        assert client.get("/s/").json() == {"user_id": None, "new": True}


def test_every_part_of_a_session_is_refused() -> None:
    session = UnavailableSession.create()
    for name in Session.__slots__:
        if name != "_handed_out":
            with pytest.raises(SessionUnavailableError):
                getattr(session, name)


def test_everything_but_repr_counts_as_use() -> None:
    session = UnavailableSession.create()
    uses: list[Callable[[], Any]] = [
        lambda: bool(session),
        lambda: len(session),
        lambda: "k" in session,
        lambda: list(session),
        lambda: session["k"],
        lambda: session.get("k"),
        lambda: session.setdefault("k", 1),
        lambda: session.pop("k", None),
        lambda: session.popitem(),
        lambda: session.update(k=1),
        lambda: session.__setitem__("k", 1),
        lambda: session.__delitem__("k"),
        lambda: session.keys().__len__(),
        lambda: list(session.items()),
        lambda: list(session.values()),
        lambda: session.as_dict(),
        lambda: session.clear(),
        lambda: session.id,
        lambda: session.is_new,
        lambda: session.is_modified,
        lambda: session.is_invalidated,
        lambda: session.invalidate(),
        lambda: session.regenerate_id(),
        lambda: session.mark_modified(),
        lambda: session == {},
    ]
    for use in uses:
        with pytest.raises(SessionUnavailableError):
            use()
    covered = {n for n in dir(Session) if not n.startswith("_")}
    assert covered == {
        *("get setdefault pop popitem update keys items values as_dict clear id is_new".split()),
        *("is_modified is_invalidated invalidate regenerate_id mark_modified".split()),
    }, "a new member of Session needs a line above"
    assert repr(session) == str(session) == f"{session}" == "Session(unavailable)"
    assert isinstance(session, Session)


# -- saving ----------------------------------------------------------------


def _logged_in(store: Any, revocable: bool) -> Any:
    config = {"revocation_store": InMemoryRevocationStore()} if revocable else {}
    client, runs = build(store=store, **config)
    with client:
        client.post("/s/login")
        store.calls.clear()
        yield client, store, runs


def _header(response: Any) -> dict[str, str]:
    return {"cookie": response.header("set-cookie").split(";")[0]}


@pytest.fixture(params=[False, True], ids=["plain", "revocable"])
def logged_in(request: pytest.FixtureRequest) -> Any:
    yield from _logged_in(Sessions(), request.param)


@pytest.fixture(params=[False, True], ids=["plain", "revocable"])
def own_store(request: pytest.FixtureRequest) -> Any:
    yield from _logged_in(OwnSessions(), request.param)


def test_a_change_that_cannot_be_saved_is_a_503(logged_in: Any) -> None:
    client, store, runs = logged_in
    store.down = {"save"}
    assert_unavailable(client.post("/s/write"))
    assert runs == ["write"]
    store.down = set()
    assert client.get("/s/").json()["user_id"] == "u1"


def test_a_new_id_is_saved_before_the_old_session_is_deleted(logged_in: Any) -> None:
    client, store, _ = logged_in
    client.post("/s/login")
    assert store.calls == ["load", "_has_ended", "save", "_end", "delete"]


def test_a_new_id_that_cannot_be_saved_leaves_the_old_session(logged_in: Any) -> None:
    client, store, _ = logged_in
    store.down = {"save"}
    assert_unavailable(client.post("/s/login"))
    store.down = set()
    assert client.get("/s/").json() == {"user_id": "u1", "new": False}
    assert store._count() == 1


def test_a_row_that_cannot_be_deleted_does_not_keep_its_session_alive(logged_in: Any) -> None:
    client, store, _ = logged_in
    old = _header(client.post("/s/login"))
    store.down = {"delete"}
    assert client.post("/s/login").status_code == 200  # the note has ended the old session
    assert store._count() == 2
    assert client.get("/s/").json() == {"user_id": "u1", "new": False}
    store.down = set()
    client.cookies.clear()
    assert client.get("/s/", headers=old).json() == {"user_id": None, "new": True}
    assert store._count() == 1  # deleted when it was seen again


def test_an_old_session_that_cannot_be_ended_stops_the_change_of_id(logged_in: Any) -> None:
    client, store, _ = logged_in
    store.down = {"_end"}
    assert_unavailable(client.post("/s/login"))
    assert store._count() == 1  # the new session is gone again
    assert client.get("/s/").json() == {"user_id": "u1", "new": False}


def test_an_own_store_that_cannot_delete_stops_the_change_of_id(own_store: Any) -> None:
    client, store, _ = own_store
    delete, failures = store.delete, [True]

    async def fail_once(session_id: str) -> None:
        if failures:
            failures.pop()
            raise Outage(SECRET_DETAIL)
        await delete(session_id)

    store.delete = fail_once
    assert_unavailable(client.post("/s/login"))
    assert store._count() == 1  # the new session is gone again
    assert client.get("/s/").json() == {"user_id": "u1", "new": False}
    assert client.post("/s/login").status_code == 200


def test_no_new_cookie_when_an_own_store_can_delete_neither_session(own_store: Any) -> None:
    client, store, _ = own_store
    store.down = {"delete"}
    assert_unavailable(client.post("/s/login"))
    assert store.calls == ["load", "load", "save", "delete", "delete"]


def test_data_that_cannot_be_serialized_stays_an_error_of_the_application() -> None:
    client, _ = build(store=MemoryStore(max_entries=100))
    with client:
        assert client.post("/s/bad-data").status_code == 500


@pytest.mark.parametrize("window", ["max_age", "idle_timeout"])
def test_a_lifetime_that_cannot_be_renewed_is_not_renewed_in_the_cookie(window: str) -> None:
    store = Sessions()
    client, _ = build(store=store, rolling=True, **{window: 60})
    with client:
        client.post("/s/login")
        assert client.get("/s/").header("set-cookie") is not None
        store.down = {"save"}
        response = client.get("/s/")
        assert response.json()["user_id"] == "u1"
        assert response.header("set-cookie") is None


# -- logout ----------------------------------------------------------------


def test_a_logout_that_fails_can_be_repeated(logged_in: Any) -> None:
    client, store, _ = logged_in
    store.down = {"_end"}
    assert_unavailable(client.post("/s/logout"))
    assert client.get("/s/").json()["user_id"] == "u1"
    store.down = set()
    assert "Max-Age=0" in client.post("/s/logout").header("set-cookie")
    assert store._count() == 0


def test_a_logout_is_done_once_it_is_noted(logged_in: Any) -> None:
    client, store, _ = logged_in
    cookie = _header(client.post("/s/login"))
    store.down = {"delete"}
    assert "Max-Age=0" in client.post("/s/logout").header("set-cookie")
    assert store._count() == 1
    assert client.get("/s/", headers=cookie).json() == {"user_id": None, "new": True}


def test_a_logout_that_an_own_store_fails_can_be_repeated(own_store: Any) -> None:
    client, store, _ = own_store
    store.down = {"delete"}
    assert_unavailable(client.post("/s/logout"))
    store.down = set()
    assert "Max-Age=0" in client.post("/s/logout").header("set-cookie")
    assert store._count() == 0


@pytest.mark.parametrize("path", ["/s/logout", "/s/login"])
def test_a_cookie_that_cannot_be_revoked_stays_the_only_one(path: str) -> None:
    revocation = Revocations()
    client, _ = build(store=SignedCookieSessionStore(), revocation_store=revocation)
    with client:
        client.post("/s/login")
        revocation.down = {"_end_token"}
        assert_unavailable(client.post(path))
        revocation.down = set()
        assert client.get("/s/").json() == {"user_id": "u1", "new": False}


def test_a_new_cookie_that_is_too_large_does_not_cost_the_old_one() -> None:
    client, _ = build(store=SignedCookieSessionStore(), revocation_store=InMemoryRevocationStore())
    with client:
        client.post("/s/login")
        assert client.post("/s/too-large").status_code == 500
        assert client.get("/s/").json() == {"user_id": "u1", "new": False}


# -- data that cannot be decoded -------------------------------------------


class Serializer:
    """JSON; ``fail`` is raised by ``loads``."""

    fail: Callable[[], BaseException] | None = None

    def dumps(self, data: dict[str, Any]) -> bytes:
        return json.dumps(data).encode()

    def loads(self, raw: bytes) -> dict[str, Any]:
        if self.fail is not None:
            raise self.fail()
        return json.loads(raw)


def _wrapped(cause: BaseException) -> BaseException:
    error = ValueError("cannot decode")
    error.__cause__ = cause
    return error


def _named(name: str) -> BaseException:
    return type(name, (Exception,), {})(SECRET_DETAIL)


def _raised_by(decompress: Callable[[bytes], bytes]) -> Callable[[], BaseException]:
    """What a serializer that compresses raises for a session that was stored without compression."""

    def error() -> BaseException:
        try:
            decompress(b'{"user_id": "u1"}')
        except Exception as exc:
            return exc
        raise AssertionError("no error")

    return error


GARBAGE = [
    lambda: ValueError("x"),
    lambda: KeyError("x"),
    lambda: _named("DecodeError"),
    _raised_by(gzip.decompress),
    _raised_by(bz2.decompress),
    _raised_by(lzma.decompress),
    _raised_by(zlib.decompress),
]
OUTAGES = [
    lambda: ConnectionRefusedError("x"),
    lambda: TimeoutError("x"),
    lambda: _wrapped(ConnectionResetError("x")),
    lambda: _wrapped(_named("ConnectionError")),
    lambda: _wrapped(_wrapped(_named("ReadTimeout"))),
]


@pytest.mark.parametrize("error", GARBAGE)
def test_a_stored_session_that_cannot_be_decoded_is_replaced(
    error: Any, caplog: pytest.LogCaptureFixture
) -> None:
    serializer = Serializer()
    client, _ = build(store=StoreSessionStore(MemoryStore(max_entries=100), serializer=serializer))
    with client, caplog.at_level(logging.ERROR, logger="lauren"):
        client.post("/s/login")
        serializer.fail = error
        for _ in range(3):
            assert client.get("/s/").json() == {"user_id": None, "new": True}
        assert [r.message for r in caplog.records if "decoded" in r.message] == [
            "a stored session cannot be decoded; its user has to log in again"
        ]
        serializer.fail = None
        assert client.post("/s/login").status_code == 200
        assert client.get("/s/").json() == {"user_id": "u1", "new": False}


@pytest.mark.parametrize("revocable", [False, True])
@pytest.mark.parametrize("error", GARBAGE)
def test_a_cookie_that_cannot_be_decoded_is_replaced(error: Any, revocable: bool) -> None:
    """Its signature is right, for example after the application changed its serializer."""
    serializer = Serializer()
    revocation = {"revocation_store": InMemoryRevocationStore()} if revocable else {}
    client, _ = build(store=SignedCookieSessionStore(), serializer=serializer, **revocation)
    with client:
        client.post("/s/login")
        serializer.fail = error
        assert client.get("/s/").json() == {"user_id": None, "new": True}
        serializer.fail = None
        assert client.post("/s/login").status_code == 200
        assert client.get("/s/").json() == {"user_id": "u1", "new": False}


@pytest.mark.parametrize("raw", [b"[]", b"1", b"null", b"\xff", b"{"])
async def test_a_payload_that_is_no_session_is_no_session(raw: bytes) -> None:
    backend = MemoryStore(max_entries=10)
    store = StoreSessionStore(backend, serializer=Serializer())
    await store.store.set("a", raw)
    assert await store.load("a") is None


@pytest.mark.parametrize("error", OUTAGES)
@pytest.mark.parametrize("cookie_store", [False, True])
def test_a_serializer_that_cannot_reach_its_service_logs_nobody_out(error: Any, cookie_store: bool) -> None:
    serializer = Serializer()
    config: dict[str, Any] = (
        {"store": SignedCookieSessionStore(), "serializer": serializer}
        if cookie_store
        else {"store": StoreSessionStore(MemoryStore(max_entries=100), serializer=serializer)}
    )
    client, _ = build(**config)
    with client:
        client.post("/s/login")
        serializer.fail = error
        assert_unavailable(client.get("/s/"))
        assert client.get("/s/plain").status_code == 200
        serializer.fail = None
        assert client.get("/s/").json()["user_id"] == "u1"


def test_a_cutoff_that_cannot_be_read_lets_nobody_in() -> None:
    backend = MemoryStore(max_entries=100)
    client, _ = build(store=InMemorySessionStore(), revocation_store=backend)

    async def spoil() -> None:
        await backend.namespace("revocation").set("user:u1", b"not a time")

    with client:
        client.post("/s/login")
        asyncio.run(spoil())
        assert_unavailable(client.get("/s/"))


def test_errors_of_redis_count_as_outages() -> None:
    redis = pytest.importorskip("redis")
    assert is_outage(redis.ConnectionError("x"))
    assert is_outage(redis.TimeoutError("x"))
    assert is_outage(redis.BusyLoadingError("x"))
    assert not is_outage(json.JSONDecodeError("x", "", 0))


def test_errors_of_httpx_count_as_outages() -> None:
    httpx = pytest.importorskip("httpx")
    assert is_outage(httpx.ConnectTimeout("x"))
    assert is_outage(httpx.RemoteProtocolError("Server disconnected without sending a response."))


def test_an_outage_is_logged_once_with_its_cause(caplog: pytest.LogCaptureFixture) -> None:
    store = Sessions()
    client, _ = build(store=store)
    with client, caplog.at_level(logging.ERROR, logger="lauren"):
        client.post("/s/login")
        store.down = {"load"}
        for _ in range(10):
            client.get("/s/plain")
    records = [r for r in caplog.records if "could not load a session" in r.message]
    assert len(records) == 1
    assert records[0].exc_info is not None and SECRET_DETAIL in str(records[0].exc_info[1])


def test_the_engine_reads_a_revocable_cookie_as_before() -> None:
    client, _ = build(store=SignedCookieSessionStore(), revocation_store=InMemoryRevocationStore())
    with client:
        cookie = client.post("/s/login").header("set-cookie").split(";")[0].split("=", 1)[1]
        payload = cookie.rsplit(".", 1)[0].strip('"')
        envelope = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    assert set(envelope) == {"d", "t", "j", "x"}

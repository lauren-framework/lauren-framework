"""``SessionConfig(load_timeout=...)``: how long a request waits for the stores that know its session."""

from __future__ import annotations

import asyncio
import copy
import dataclasses
import logging
import math
import os
import sys
import time
import uuid
import warnings
from typing import Any
from urllib.parse import urlsplit

import pytest

from lauren import (
    InMemoryRevocationStore,
    InMemorySessionStore,
    LaurenFactory,
    Session,
    SessionConfig,
    SignedCookieSessionStore,
    WebSocket,
    controller,
    get,
    module,
    on_message,
    post,
    ws_controller,
)
from lauren.exceptions import SessionConfigError
from lauren.testing import AsyncTestClient, TestClient, WsTestClient
from tests.fixtures.redis_store import redis_store_class

REDIS_URL = os.environ.get("REDIS_URL", "")
LIMIT = 0.05
SESSION_CALLS = ("load", "save", "delete", "_end", "_has_ended", "_forget_successor")
REVOCATION_CALLS = ("_end_token", "is_token_revoked", "user_cutoff")


def _slow(cls: type, names: tuple[str, ...]) -> Any:
    """``cls`` whose methods wait ``delays[name]`` seconds first, and keep a record of what came of it."""

    def make(name: str) -> Any:
        async def call(self: Any, *args: Any, **kwargs: Any) -> Any:
            self.calls.append(name)
            if name in self.delays:
                try:
                    await self.wait(self.delays[name])
                except asyncio.CancelledError:
                    self.cancelled.append(name)
                    raise
            return await getattr(cls, name)(self, *args, **kwargs)

        return call

    async def wait(self: Any, delay: float) -> None:
        await asyncio.sleep(delay)

    def init(self: Any) -> None:
        cls.__init__(self)
        self.delays, self.calls, self.cancelled = {}, [], []

    methods = {name: make(name) for name in names}
    return type(f"Slow{cls.__name__}", (cls,), {"__init__": init, "wait": wait, **methods})


SlowSessions = _slow(InMemorySessionStore, SESSION_CALLS)
SlowRevocations = _slow(InMemoryRevocationStore, REVOCATION_CALLS)


def build(**config: Any) -> Any:
    @controller("/s")
    class Api:
        @get("/plain")
        async def plain(self) -> dict[str, Any]:
            return {"ok": True}

        @get("/")
        async def show(self, session: Session) -> dict[str, Any]:
            return {"user_id": session.get("user_id"), "new": session.is_new}

        @post("/login")
        async def login(self, session: Session) -> dict[str, Any]:
            session.regenerate_id()
            session["user_id"] = "u1"
            return {}

        @post("/write")
        async def write(self, session: Session) -> dict[str, Any]:
            session["n"] = 1
            return {}

        @post("/logout")
        async def logout(self, session: Session) -> dict[str, Any]:
            session.invalidate()
            return {}

    @ws_controller("/ws")
    class Gateway:
        @on_message("ping")
        async def ping(self, ws: WebSocket) -> None:
            await ws.send_json({"event": "pong", "data": hasattr(ws.state, "session")})

    @module(controllers=[Api, Gateway])
    class AppModule: ...

    return LaurenFactory.create(AppModule, sessions=SessionConfig(secret="s" * 32, secure=False, **config))


def assert_unavailable(response: Any) -> None:
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "session_unavailable"
    assert response.header("set-cookie") is None


def sessions_only(**config: Any) -> Any:
    store = SlowSessions()
    return {"store": store, **config}, store, "load"


def notes() -> Any:
    store = SlowSessions()
    return {"store": store}, store, "_has_ended"


def with_revocation() -> Any:
    return sessions_only(revocation_store=InMemoryRevocationStore())


def cutoffs() -> Any:
    store = SlowRevocations()
    return {"store": InMemorySessionStore(), "revocation_store": store}, store, "user_cutoff"


def cookie_tokens() -> Any:
    store = SlowRevocations()
    return {"store": SignedCookieSessionStore(), "revocation_store": store}, store, "is_token_revoked"


def rolling() -> Any:
    return sessions_only(rolling=True)


@pytest.fixture(
    params=[sessions_only, notes, with_revocation, cutoffs, cookie_tokens, rolling],
    ids=lambda make: make.__name__,
)
def hanging(request: pytest.FixtureRequest) -> Any:
    """A logged-in client, and the store whose call ``name`` then hangs."""
    config, store, name = request.param()
    with TestClient(build(load_timeout=LIMIT, **config)) as client:
        assert client.post("/s/login").status_code == 200
        store.delays[name] = 3600
        store.calls.clear()
        yield client, store, name


# -- a store that hangs ----------------------------------------------------


@pytest.mark.parametrize(("path", "status"), [("/s/plain", 200), ("/missing", 404)])
def test_requests_that_do_not_use_the_session_are_answered(hanging: Any, path: str, status: int) -> None:
    client, store, name = hanging
    started = time.monotonic()
    response = client.get(path)
    assert time.monotonic() - started < 5
    assert response.status_code == status
    assert response.header("set-cookie") is None
    assert store.cancelled == [name]


@pytest.mark.parametrize(
    ("method", "path"), [("GET", "/s/"), ("POST", "/s/write"), ("POST", "/s/login"), ("POST", "/s/logout")]
)
def test_requests_that_use_the_session_get_a_503(hanging: Any, method: str, path: str) -> None:
    client, store, name = hanging
    assert_unavailable(client.request(method, path))
    # Nothing is saved, deleted or ended after the load was given up.
    assert set(store.calls) <= {"load", "_has_ended", "is_token_revoked", "user_cutoff"}
    store.delays.clear()
    assert client.get("/s/").json() == {"user_id": "u1", "new": False}


def test_the_log_names_the_option(hanging: Any, caplog: pytest.LogCaptureFixture) -> None:
    client, _, _ = hanging
    with caplog.at_level(logging.ERROR, logger="lauren"):
        client.get("/s/plain")
        client.get("/s/plain")
    messages = [r.getMessage() for r in caplog.records if "could not load a session" in r.getMessage()]
    assert messages == ["could not load a session within load_timeout; requests that use it get a 503"]


def test_an_error_of_the_store_is_not_blamed_on_the_option(caplog: pytest.LogCaptureFixture) -> None:
    class Broken(InMemorySessionStore):
        async def load(self, session_id: str) -> Any:
            raise TimeoutError("the client's own")

    app = build(store=Broken(), load_timeout=60)
    with TestClient(app) as client, caplog.at_level(logging.ERROR, logger="lauren"):
        client.post("/s/login")
        assert_unavailable(client.get("/s/"))
    assert "could not load a session; requests that use it get a 503" in caplog.messages


def test_a_visitor_without_a_cookie_does_not_wait() -> None:
    config, store, name = sessions_only()
    store.delays[name] = 3600
    with TestClient(build(load_timeout=LIMIT, **config)) as client:
        assert client.get("/s/").json() == {"user_id": None, "new": True}
    assert store.calls == []


# -- a store that is slow --------------------------------------------------


@pytest.mark.parametrize("make", [sessions_only, with_revocation, rolling])
def test_a_load_within_the_limit_counts(make: Any) -> None:
    config, store, name = make()
    with TestClient(build(load_timeout=30, **config)) as client:
        client.post("/s/login")
        store.delays[name] = 0.02
        assert client.get("/s/").json() == {"user_id": "u1", "new": False}
        assert client.post("/s/logout").status_code == 200
        assert client.get("/s/").json() == {"user_id": None, "new": True}
    assert store.cancelled == []


def test_the_limit_is_for_all_calls_of_a_load_together() -> None:
    config, store, _ = sessions_only()
    with TestClient(build(load_timeout=1.0, **config)) as client:
        client.post("/s/login")
        store.delays.update(load=0.6, _has_ended=0.6)
        assert_unavailable(client.get("/s/"))
    assert store.cancelled == ["_has_ended"]


def test_saving_has_no_limit() -> None:
    """Whether a save that was cut off has happened, nobody would know."""
    config, store, _ = sessions_only()
    with TestClient(build(load_timeout=LIMIT, **config)) as client:
        store.delays["save"] = LIMIT * 4
        assert client.post("/s/login").status_code == 200
        assert client.get("/s/").json() == {"user_id": "u1", "new": False}
    assert store.cancelled == []


@pytest.mark.parametrize("make", [sessions_only, with_revocation, cutoffs, cookie_tokens, rolling])
def test_without_the_option_a_request_waits(make: Any) -> None:
    config, store, name = make()
    with TestClient(build(**config)) as client:
        client.post("/s/login")
        store.delays[name] = LIMIT * 4
        started = time.monotonic()
        assert client.get("/s/plain").json() == {"ok": True}
        assert client.get("/s/").json() == {"user_id": "u1", "new": False}
        assert time.monotonic() - started >= LIMIT * 8
    assert store.cancelled == []


# -- a load that ends after it was given up --------------------------------


def test_a_store_that_finishes_anyway_changes_nothing_later() -> None:
    """The call behind a shield runs on. Meanwhile the visitor has written, and logged out."""

    class Shielded(SlowSessions):  # type: ignore[misc, valid-type]
        late: list[Any] = []

        async def load(self, session_id: str) -> Any:
            task = asyncio.ensure_future(super().load(session_id))
            self.late.append(task)
            return await asyncio.shield(task)

    store = Shielded()
    with TestClient(build(store=store, load_timeout=0.2)) as client:
        cookie = {"cookie": client.post("/s/login").header("set-cookie").split(";")[0]}
        store.delays["load"] = 0.8
        assert_unavailable(client.post("/s/write"))
        store.delays.clear()
        assert client.post("/s/logout").status_code == 200
        store.calls.clear()
        time.sleep(1)
        client.get("/s/plain", headers={"cookie": ""})
        assert store.late[0].done() and not store.late[0].cancelled()
        assert store.calls == []  # neither saved nor ended by the late load
        assert client.get("/s/", headers=cookie).json() == {"user_id": None, "new": True}


def test_a_store_that_ignores_the_cancellation_counts_if_it_answers() -> None:
    class Stubborn(SlowSessions):  # type: ignore[misc, valid-type]
        async def wait(self, delay: float) -> None:
            try:
                await asyncio.sleep(delay)
            except asyncio.CancelledError:
                pass

    store = Stubborn()
    with TestClient(build(store=store, load_timeout=LIMIT)) as client:
        client.post("/s/login")
        store.delays["load"] = 3600
        assert client.get("/s/").json() == {"user_id": "u1", "new": False}


# -- the client leaves -----------------------------------------------------


def _scope(app: Any, cookie: str, path: str = "/s/") -> dict[str, Any]:
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [(b"host", b"test"), (b"cookie", cookie.encode())],
        "client": ("127.0.0.1", 1),
        "server": ("127.0.0.1", 80),
    }


async def _login(app: Any) -> str:
    async with AsyncTestClient(app) as client:
        response = await client.post("/s/login")
        return str(response.header("set-cookie")).split(";")[0]


@pytest.mark.parametrize("limit", [None, 60.0])
async def test_a_server_that_cancels_the_request_cancels_the_load(limit: float | None) -> None:
    """The limit must not turn the cancellation into an answer."""
    store = SlowSessions()
    app = build(store=store, load_timeout=limit)
    cookie = await _login(app)
    store.delays["load"] = 3600
    store.calls.clear()
    sent: list[Any] = []

    async def receive() -> Any:
        return {"type": "http.disconnect"}

    async def send(message: Any) -> None:
        sent.append(message)

    task = asyncio.create_task(app(_scope(app, cookie), receive, send))
    while not store.calls:
        await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 5)
    assert (store.calls, store.cancelled, sent) == (["load"], ["load"], [])


async def test_a_client_that_left_does_not_keep_the_load_waiting() -> None:
    """Most servers do not cancel anything: the request ends with the limit."""
    store = SlowSessions()
    app = build(store=store, load_timeout=LIMIT)
    cookie = await _login(app)
    store.delays["load"] = 3600
    store.calls.clear()

    async def receive() -> Any:
        return {"type": "http.disconnect"}

    async def send(message: Any) -> None: ...

    await asyncio.wait_for(app(_scope(app, cookie), receive, send), 5)
    assert (store.calls, store.cancelled) == (["load"], ["load"])


# -- WebSockets ------------------------------------------------------------


async def test_a_websocket_loads_no_session() -> None:
    store = SlowSessions()
    app = build(store=store, load_timeout=LIMIT)
    cookie = await _login(app)
    store.delays["load"] = 3600
    store.calls.clear()
    async with WsTestClient(app).connect("/ws", headers={"cookie": cookie}) as ws:
        await ws.send_json({"event": "ping"})
        assert await ws.receive_json() == {"event": "pong", "data": False}
    assert store.calls == []


# -- the options -----------------------------------------------------------


@pytest.mark.parametrize(
    "value", [0, -1, 0.0, -0.5, math.nan, math.inf, -math.inf, True, False, "1", b"1", [1], 10**400]
)
def test_a_value_that_makes_no_sense_stops_the_app_at_startup(value: Any) -> None:
    with pytest.raises(SessionConfigError, match="load_timeout must be a positive number of seconds or None"):
        build(load_timeout=value)


@pytest.mark.parametrize("value", [None, 1, 0.5, 30.0])
def test_values_that_make_sense(value: Any) -> None:
    build(load_timeout=value)


def test_load_timeout_is_the_last_field() -> None:
    """The fields can be given by position."""
    assert dataclasses.fields(SessionConfig)[-1].name == "load_timeout"


@pytest.mark.parametrize("value", [True, False])
def test_setting_autoload_warns(value: bool) -> None:
    with pytest.warns(DeprecationWarning, match=r"SessionConfig\(autoload=\) has no effect") as caught:
        config = SessionConfig(secret="s" * 32, autoload=value)
    assert config.autoload is value
    assert [w.filename for w in caught] == [__file__]


def test_leaving_autoload_out_does_not_warn() -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        config = SessionConfig(secret="s" * 32)
        for same in (config, dataclasses.replace(config, rolling=True), copy.deepcopy(config)):
            assert same.autoload == True  # noqa: E712 - as before, also if somebody compares it
            assert "autoload=True" in repr(same)
        dataclasses.replace(copy.deepcopy(config), rolling=True)
        build()


# -- Redis -----------------------------------------------------------------


class _Proxy:
    """Between a client and Redis; while ``flowing`` is not set, commands arrive but answers are held back."""

    def __init__(self, url: str) -> None:
        self._url = urlsplit(url)
        self._tasks: set[asyncio.Task[None]] = set()
        self.flowing = asyncio.Event()
        self.flowing.set()

    async def start(self) -> str:
        self._server = await asyncio.start_server(self._connected, "127.0.0.1", 0)
        port = self._server.sockets[0].getsockname()[1]
        login = self._url.netloc.rpartition("@")
        return self._url._replace(netloc=f"{login[0]}{login[1]}127.0.0.1:{port}").geturl()

    async def _connected(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        assert task is not None
        self._tasks.add(task)
        up_reader, up_writer = await asyncio.open_connection(self._url.hostname, self._url.port or 6379)

        async def copy_to(source: asyncio.StreamReader, target: asyncio.StreamWriter, hold: bool) -> None:
            while data := await source.read(65536):
                if hold:
                    await self.flowing.wait()
                target.write(data)
                await target.drain()
            target.close()

        try:
            await asyncio.gather(
                copy_to(reader, up_writer, False), copy_to(up_reader, writer, True), return_exceptions=True
            )
        finally:
            up_writer.close()
            writer.close()
            self._tasks.discard(task)

    async def stop(self) -> None:
        self.flowing.set()
        self._server.close()
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)


@pytest.mark.skipif(not REDIS_URL, reason="REDIS_URL is not set")
@pytest.mark.parametrize("revocable", [False, True])
async def test_a_load_that_is_given_up_leaves_no_connection_behind(revocable: bool) -> None:
    """The answers of Redis get stuck. The pool has two connections, ten requests give up on them."""
    import redis.asyncio as redis

    proxy = _Proxy(REDIS_URL)
    backend = redis_store_class()(await proxy.start(), max_connections=2)
    prefix = f"test-{uuid.uuid4().hex}"
    store = backend.namespace(prefix)
    config = {"revocation_store": store} if revocable else {}
    app = build(store=store, load_timeout=1.0, **config)
    admin = redis.from_url(REDIS_URL)

    def headers(response: Any) -> dict[str, str]:
        return {"cookie": response.header("set-cookie").split(";")[0]}

    try:
        async with AsyncTestClient(app) as client:
            cookie = headers(await client.post("/s/login"))
            client.cookies.clear()
            proxy.flowing.clear()
            started = time.monotonic()
            answers = await asyncio.gather(
                *[client.get("/s/plain", headers=cookie) for _ in range(5)],
                *[client.post("/s/logout", headers=cookie) for _ in range(5)],
            )
            # ``asyncio.wait_for`` of 3.11 can lose a cancellation; the 5 seconds of redis-py then end the call.
            assert time.monotonic() - started < (5 if sys.version_info >= (3, 12) else 20)
            assert [a.status_code for a in answers] == [200] * 5 + [503] * 5
            assert not backend._r.connection_pool._in_use_connections
            proxy.flowing.set()
            # No answer to a call that was given up may reach a later one.
            for _ in range(10):
                response = await client.get("/s/", headers=cookie)
                assert response.json() == {"user_id": "u1", "new": False}
            assert (await client.post("/s/logout", headers=cookie)).status_code == 200
            assert (await client.get("/s/", headers=cookie)).json() == {"user_id": None, "new": True}
    finally:
        await proxy.stop()
        keys = [key async for key in admin.scan_iter(f"{prefix}*")]
        if keys:
            await admin.delete(*keys)
        await admin.aclose()

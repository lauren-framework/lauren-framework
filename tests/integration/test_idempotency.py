"""``@idempotent`` end to end: replay, in-flight 409, mismatch 422, missing header 400."""

from __future__ import annotations

import asyncio
import hashlib
import json
from typing import Any

import pytest

from lauren import (
    InMemorySessionStore,
    LaurenFactory,
    Response,
    Session,
    SessionConfig,
    StartupError,
    controller,
    injectable,
    module,
    post,
    put,
    use_guards,
)
from lauren.cache import Cache, CacheModule, idempotent
from lauren.stores import MemoryStore
from lauren.testing import AsyncTestClient, TestClient


@injectable()
class Ledger:
    def __init__(self) -> None:
        self.runs = 0


@controller("/pay")
class PaymentController:
    def __init__(self, ledger: Ledger) -> None:
        self.ledger = ledger

    @post("/")
    @idempotent(ttl=3600)
    async def create(self) -> Response:
        self.ledger.runs += 1
        return Response.json({"payment": self.ledger.runs}, status=201).with_cookie("receipt", "r1")

    @post("/optional")
    @idempotent(required=False)
    async def optional(self) -> dict:
        self.ledger.runs += 1
        return {"run": self.ledger.runs}

    @post("/flaky")
    @idempotent()
    async def flaky(self) -> dict:
        self.ledger.runs += 1
        if self.ledger.runs == 1:
            raise RuntimeError("downstream timeout")
        return {"run": self.ledger.runs}

    @post("/fails")
    @idempotent()
    async def fails(self) -> Response:
        self.ledger.runs += 1
        return Response.json({"run": self.ledger.runs}, status=503)

    @put("/tenant")
    @idempotent(scope=lambda ctx: ctx.request.headers.get("x-tenant"), header="X-Request-Key")
    async def tenant(self) -> dict:
        self.ledger.runs += 1
        return {"run": self.ledger.runs}


@module(imports=[CacheModule.for_root()], providers=[Ledger], controllers=[PaymentController])
class PaymentsModule:
    pass


@pytest.fixture
def client() -> Any:
    with TestClient(LaurenFactory.create(PaymentsModule)) as c:
        yield c


def runs(client: TestClient) -> int:
    return client.resolve(Ledger).runs


def test_a_retry_with_the_same_key_replays_the_stored_response(client: TestClient) -> None:
    first = client.post("/pay/", headers={"Idempotency-Key": "k1"}, json={"amount": 5})
    retry = client.post("/pay/", headers={"Idempotency-Key": "k1"}, json={"amount": 5})
    assert (first.status_code, retry.status_code) == (201, 201)
    assert first.json() == retry.json() == {"payment": 1}
    assert retry.headers["idempotent-replayed"] == "true"
    assert "idempotent-replayed" not in first.headers
    assert runs(client) == 1


def test_a_replay_never_carries_set_cookie(client: TestClient) -> None:
    first = client.post("/pay/", headers={"Idempotency-Key": "k1"})
    retry = client.post("/pay/", headers={"Idempotency-Key": "k1"})
    assert "set-cookie" in first.headers
    assert "set-cookie" not in retry.headers


def test_a_different_key_runs_the_handler_again(client: TestClient) -> None:
    client.post("/pay/", headers={"Idempotency-Key": "k1"})
    assert client.post("/pay/", headers={"Idempotency-Key": "k2"}).json() == {"payment": 2}


def test_the_same_key_with_another_payload_is_rejected_with_422(client: TestClient) -> None:
    client.post("/pay/", headers={"Idempotency-Key": "k1"}, json={"amount": 5})
    mismatch = client.post("/pay/", headers={"Idempotency-Key": "k1"}, json={"amount": 6})
    assert mismatch.status_code == 422
    assert mismatch.json()["error"]["code"] == "idempotency_key_mismatch"
    assert runs(client) == 1


def test_a_missing_required_key_is_rejected_with_400(client: TestClient) -> None:
    response = client.post("/pay/")
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "idempotency_key_missing"
    assert response.json()["error"]["detail"] == {"header": "Idempotency-Key"}
    assert runs(client) == 0


def test_an_over_long_key_is_rejected_with_400(client: TestClient) -> None:
    response = client.post("/pay/", headers={"Idempotency-Key": "k" * 256})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "idempotency_key_invalid"


def test_an_optional_key_may_be_omitted(client: TestClient) -> None:
    assert client.post("/pay/optional").json() == {"run": 1}
    assert client.post("/pay/optional").json() == {"run": 2}
    assert client.post("/pay/optional", headers={"Idempotency-Key": "a"}).json() == {"run": 3}
    assert client.post("/pay/optional", headers={"Idempotency-Key": "a"}).json() == {"run": 3}


def test_a_handler_that_raised_stores_nothing_so_the_retry_runs(client: TestClient) -> None:
    assert client.post("/pay/flaky", headers={"Idempotency-Key": "k"}).status_code == 500
    retry = client.post("/pay/flaky", headers={"Idempotency-Key": "k"})
    assert retry.json() == {"run": 2}
    assert "idempotent-replayed" not in retry.headers


def test_server_errors_are_not_stored(client: TestClient) -> None:
    client.post("/pay/fails", headers={"Idempotency-Key": "k"})
    assert client.post("/pay/fails", headers={"Idempotency-Key": "k"}).json() == {"run": 2}


def test_scope_partitions_keys_and_the_header_name_is_configurable(client: TestClient) -> None:
    a = client.put("/pay/tenant", headers={"X-Request-Key": "k", "x-tenant": "a"}).json()
    b = client.put("/pay/tenant", headers={"X-Request-Key": "k", "x-tenant": "b"}).json()
    a_again = client.put("/pay/tenant", headers={"X-Request-Key": "k", "x-tenant": "a"}).json()
    assert (a, b, a_again) == ({"run": 1}, {"run": 2}, {"run": 1})


# -- without scope=: whose response is it? ---------------------------------------------


def _pay(client: TestClient, **headers: str) -> Any:
    names = {name.replace("_", "-"): value for name, value in headers.items()}
    return client.post("/pay/optional", headers={"Idempotency-Key": "same", **names}, json={"amount": 5})


@pytest.mark.parametrize("header", ["Authorization", "X_API_Key", "X_Auth_Token"])
def test_two_callers_with_the_same_key_never_share_a_response(client: TestClient, header: str) -> None:
    alice, bob = (_pay(client, **{header: f"Bearer {name}"}) for name in ("alice", "bob"))
    assert (alice.json(), bob.json()) == ({"run": 1}, {"run": 2})
    assert "idempotent-replayed" not in bob.headers
    retry = _pay(client, **{header: "Bearer alice"})
    assert retry.json() == {"run": 1}
    assert retry.headers["idempotent-replayed"] == "true"


@pytest.mark.parametrize("cookie", ["user=bob", ""])
def test_a_response_is_not_replayed_to_other_cookies(client: TestClient, cookie: str) -> None:
    assert _pay(client, Cookie="user=alice").json() == {"run": 1}
    refused = _pay(client, **({"Cookie": cookie} if cookie else {}))
    assert refused.status_code == 422
    assert refused.json()["error"]["code"] == "idempotency_caller_mismatch"
    assert "scope=" not in refused.text  # advice for the developer, not for the client
    assert _pay(client, Cookie="user=alice").json() == {"run": 1}
    assert runs(client) == 1


def test_cookies_do_not_matter_next_to_a_bearer_token(client: TestClient) -> None:
    _pay(client, Authorization="Bearer alice", Cookie="_ga=1")
    assert _pay(client, Authorization="Bearer alice", Cookie="_ga=2").json() == {"run": 1}


def test_a_shared_basic_login_does_not_hide_different_cookies(client: TestClient) -> None:
    _pay(client, Authorization="Basic c3RhZ2luZw==", Cookie="user=alice")
    assert _pay(client, Authorization="Basic c3RhZ2luZw==", Cookie="user=bob").status_code == 422


def test_a_session_identifies_the_caller() -> None:
    @controller("/s")
    class Shop:
        def __init__(self, ledger: Ledger) -> None:
            self.ledger = ledger

        @post("/login/{name}")
        async def login(self, name: str, session: Session) -> dict:
            session["name"] = name
            return {}

        @post("/buy")
        @idempotent()
        async def buy(self, session: Session) -> dict:
            self.ledger.runs += 1
            return {"buyer": session["name"]}

    @module(imports=[CacheModule.for_root()], providers=[Ledger], controllers=[Shop])
    class ShopModule: ...

    sessions = SessionConfig(secret="s" * 32, store=InMemorySessionStore(), secure=False)
    app = LaurenFactory.create(ShopModule, sessions=sessions)
    with TestClient(app) as client:
        jars = {}
        for name in ("alice", "bob"):
            login = client.post(f"/s/login/{name}", headers={"Cookie": "x=1"})
            jars[name] = login.headers["set-cookie"].partition(";")[0]
            client.cookies.clear()

        def buy(name: str, extra: str) -> Any:
            response = client.post(
                "/s/buy", headers={"Idempotency-Key": "same", "Cookie": f"{jars[name]}; ga={extra}"}
            )
            client.cookies.clear()
            return response

        assert buy("alice", "1").json() == {"buyer": "alice"}
        assert buy("bob", "1").json() == {"buyer": "bob"}
        assert buy("alice", "2").json() == {"buyer": "alice"}
        assert runs(client) == 2


@pytest.mark.parametrize("tenant", [{}, {"X-Tenant": ""}], ids=["none", "empty"])
def test_a_scope_that_names_nobody_falls_back_to_the_credentials(
    client: TestClient, tenant: dict[str, str]
) -> None:
    def put(**headers: str) -> Any:
        return client.put("/pay/tenant", headers={"X-Request-Key": "k", **tenant, **headers}).json()

    assert put(Authorization="Bearer alice") == {"run": 1}
    assert put(Authorization="Bearer bob") == {"run": 2}


def _digest_of_1_16(key: str) -> str:
    """What lauren 1.16.0 made of a key without ``scope=``: the same for every caller."""
    return hashlib.sha256(f"\0{key}".encode()).hexdigest()


def _stored(client: TestClient) -> dict[str, bytes]:
    data = client.resolve(Cache).store._base._map._data
    return {key.removeprefix("cache:idem:"): entry[0] for key, entry in data.items() if ":idem:" in key}


CREDENTIALS: list[dict[str, str]] = [
    {},
    {"Cookie": "user=alice"},
    {"Authorization": "Basic YTpi"},
    {"Authorization": "Bearer alice"},
]


def _send(client: TestClient, path: str, headers: dict[str, str], amount: int = 5) -> Any:
    keys = {"Idempotency-Key": "same", "X-Request-Key": "same"}
    method = client.put if path == "/pay/tenant" else client.post
    return method(path, headers={**keys, **headers}, json={"amount": amount})


#: Requests without a scope: no ``scope=``, and one that returns ``None`` or ``""``.
UNSCOPED = [("/pay/optional", {}), ("/pay/tenant", {}), ("/pay/tenant", {"X-Tenant": ""})]


@pytest.mark.parametrize("headers", CREDENTIALS)
@pytest.mark.parametrize(("path", "tenant"), UNSCOPED)
def test_lauren_1_16_finds_nothing_that_is_stored_without_a_scope(
    client: TestClient,
    path: str,
    tenant: dict[str, str],
    headers: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """It does not know that a record has an owner and would replay it to every caller."""
    claimed: list[str] = []
    claim = MemoryStore.set_if_absent

    async def recorded(self: MemoryStore, key: str, value: bytes, *, ttl: float | None = None) -> bool:
        claimed.append(key.removeprefix("cache:idem:"))
        return await claim(self, key, value, ttl=ttl)

    monkeypatch.setattr(MemoryStore, "set_if_absent", recorded)
    assert _send(client, path, tenant | headers).json() == {"run": 1}
    old = _digest_of_1_16("same")
    (record,) = _stored(client)
    assert record.startswith("rec:") and record != f"rec:{old}"
    assert claimed == [record.replace("rec:", "lock:")]


@pytest.mark.parametrize("headers", CREDENTIALS)
@pytest.mark.parametrize(("path", "tenant"), UNSCOPED)
def test_a_response_stored_by_lauren_1_16_is_neither_replayed_nor_repeated(
    client: TestClient, path: str, tenant: dict[str, str], headers: dict[str, str]
) -> None:
    from lauren._cache._response import decode_response, encode_response

    assert _send(client, path, tenant).json() == {"run": 1}
    ((key, record),) = _stored(client).items()
    response, header = decode_response(record)
    store = client.resolve(Cache).store.namespace("idem")

    async def store_like_1_16() -> None:
        await store.delete(key)
        await store.set(f"rec:{_digest_of_1_16('same')}", encode_response(response, extra={"f": header["f"]}))

    asyncio.run(store_like_1_16())
    refused = _send(client, path, tenant | headers)
    assert refused.status_code == 422
    assert refused.json()["error"]["code"] == "idempotency_caller_mismatch"
    assert runs(client) == 1
    # Another payload is another request, maybe of another caller.
    assert _send(client, path, tenant | headers, amount=6).json() == {"run": 2}


@pytest.mark.parametrize("headers", CREDENTIALS)
@pytest.mark.parametrize(("path", "tenant"), UNSCOPED)
def test_a_key_used_at_another_host_is_neither_replayed_nor_run(
    client: TestClient, path: str, tenant: dict[str, str], headers: dict[str, str]
) -> None:
    """The host may name a tenant, or be a second name of one service."""
    sent = tenant | headers
    assert _send(client, path, sent | {"Host": "acme.example.com"}).json() == {"run": 1}
    refused = _send(client, path, sent | {"Host": "globex.example.com"})
    assert refused.status_code == 422
    assert refused.json()["error"]["code"] == "idempotency_caller_mismatch"
    assert runs(client) == 1
    # Workers of one service may listen on different ports.
    for spelling in ("acme.example.com", "ACME.example.com", "acme.example.com:8001"):
        assert _send(client, path, sent | {"Host": spelling}).json() == {"run": 1}


def test_a_scope_decides_alone_who_shares_a_key(client: TestClient) -> None:
    for host in ("a.example.com", "b.example.com"):
        assert _send(client, "/pay/tenant", {"X-Tenant": "7", "Host": host}).json() == {"run": 1}


@pytest.mark.parametrize("headers", CREDENTIALS)
def test_a_response_stored_by_lauren_1_16_1_is_neither_replayed_nor_repeated(
    client: TestClient, headers: dict[str, str]
) -> None:
    """Its record names the caller but not the host."""
    from lauren._cache._response import decode_response, encode_response

    assert _send(client, "/pay/optional", headers).json() == {"run": 1}
    ((key, record),) = _stored(client).items()
    # 1.16.1 has to find it as well: a retry that reaches such a worker must not run again.
    identity = (
        json.dumps([["authorization", [headers["Authorization"]]]]) if "Authorization" in headers else ""
    )
    digest = hashlib.sha256(identity.encode()).hexdigest() if identity else ""
    assert key == "rec:" + hashlib.sha256(f"\0caller\0{digest}\0same".encode()).hexdigest()
    response, header = decode_response(record)
    old = {name: header[name] for name in ("f", "c")}
    asyncio.run(client.resolve(Cache).store.namespace("idem").set(key, encode_response(response, extra=old)))
    refused = _send(client, "/pay/optional", headers)
    assert refused.status_code == 422
    assert refused.json()["error"]["code"] == "idempotency_caller_mismatch"
    assert runs(client) == 1


def test_a_guarded_route_without_a_visible_caller_warns_once(caplog: pytest.LogCaptureFixture) -> None:
    @injectable()
    class MutualTls:
        async def can_activate(self, ctx: Any) -> bool:
            return True

    @controller("/g")
    class Guarded:
        @post("/")
        @use_guards(MutualTls)
        @idempotent()
        async def guarded(self) -> dict:
            return {}

    @module(imports=[CacheModule.for_root()], providers=[MutualTls], controllers=[Guarded])
    class GuardedModule: ...

    with TestClient(LaurenFactory.create(GuardedModule)) as client:
        client.post("/g/", headers={"Idempotency-Key": "a", "Authorization": "Bearer alice"})
        assert "scope=" not in caplog.text
        for key in ("b", "c"):
            client.post("/g/", headers={"Idempotency-Key": key})
    assert caplog.text.count("scope=") == 1


async def test_the_same_key_while_in_flight_answers_409() -> None:
    gate = asyncio.Event()
    started = asyncio.Event()

    @controller("/slow")
    class Slow:
        @post("/")
        @idempotent()
        async def handler(self) -> dict:
            started.set()
            await gate.wait()
            return {"done": True}

    @module(imports=[CacheModule.for_root()], controllers=[Slow])
    class SlowModule:
        pass

    async with AsyncTestClient(LaurenFactory.create(SlowModule)) as client:
        first = asyncio.ensure_future(client.post("/slow/", headers={"Idempotency-Key": "k"}))
        await started.wait()
        conflict = await client.post("/slow/", headers={"Idempotency-Key": "k"})
        gate.set()
        done = await first
        replay = await client.post("/slow/", headers={"Idempotency-Key": "k"})
    assert conflict.status_code == 409
    assert conflict.headers["retry-after"] == "1"
    assert conflict.json()["error"]["code"] == "idempotency_key_in_use"
    assert done.json() == replay.json() == {"done": True}
    assert replay.headers["idempotent-replayed"] == "true"


def test_idempotent_without_a_cache_fails_startup() -> None:
    @controller("/x")
    class NoCache:
        @post("/")
        @idempotent()
        async def handler(self) -> dict:
            return {}  # pragma: no cover

    @module(controllers=[NoCache])
    class NoCacheModule:
        pass

    with pytest.raises(StartupError) as info:
        LaurenFactory.create(NoCacheModule)
    assert info.value.detail["reason"] == "cache_module_missing"
    assert "@idempotent" in str(info.value)


class _RacingStore:
    """Delegates to the real store; the lease succeeds just after the other request finished."""

    def __init__(self, inner: Any, finish: Any) -> None:
        self._inner = inner
        self._finish = finish

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    async def set_if_absent(self, key: str, value: bytes, *, ttl: float | None = None) -> bool:
        if key.startswith("lock:"):
            await self._finish(key.removeprefix("lock:"))
        return await self._inner.set_if_absent(key, value, ttl=ttl)


def test_a_request_finishing_between_the_check_and_the_lease_is_replayed(client: TestClient) -> None:
    from lauren._cache._idempotency import IdempotencyInterceptor

    client.post("/pay/", headers={"Idempotency-Key": "other"})
    interceptor = client.resolve(IdempotencyInterceptor)
    real = interceptor._store

    ((_, record),) = _stored(client).items()

    async def finish(digest: str) -> None:
        # Simulate the concurrent first request storing its response just now.
        await real.set(f"rec:{digest}", record)

    interceptor._store = _RacingStore(real, finish)
    raced = client.post("/pay/", headers={"Idempotency-Key": "raced"})
    assert raced.headers["idempotent-replayed"] == "true"
    assert runs(client) == 1

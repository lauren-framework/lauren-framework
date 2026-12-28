"""``@cache_response`` end to end: hits, safety rules, guards, keys, tags, startup checks."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import pytest

from lauren import (
    CallHandler,
    Depends,
    ExecutionContext,
    HostParam,
    LaurenFactory,
    NotFoundError,
    Request,
    Response,
    Session,
    SessionConfig,
    StartupError,
    controller,
    get,
    head,
    injectable,
    interceptor,
    module,
    post,
    use_guards,
    use_interceptors,
)
from lauren.cache import Cache, CacheModule, cache_response
from lauren.stores import MemoryStore
from lauren.testing import AsyncTestClient, TestClient
from lauren.urls import ProxyConfig


class ManualClock:
    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now


@injectable()
class Calls:
    def __init__(self) -> None:
        self.counts: dict[str, int] = {}

    def bump(self, name: str) -> int:
        self.counts[name] = self.counts.get(name, 0) + 1
        return self.counts[name]


@injectable()
class AdminOnly:
    async def can_activate(self, ctx: ExecutionContext) -> bool:
        return ctx.request.headers.get("x-role") == "admin"


@interceptor()
class Stamp:
    async def intercept(self, ctx: ExecutionContext, call_handler: CallHandler) -> Response:
        response = await call_handler.handle()
        return response.with_header("x-stamped", "yes")


class _Chunks:
    def __init__(self) -> None:
        self._sent = False

    def __aiter__(self) -> _Chunks:
        return self

    async def __anext__(self) -> bytes:
        if self._sent:
            raise StopAsyncIteration
        self._sent = True
        return b"chunk"


@controller("/c")
class CatalogController:
    def __init__(self, calls: Calls, cache: Cache) -> None:
        self.calls = calls
        self.cache = cache

    @get("/plain")
    @cache_response(ttl=30, debug_header=True)
    async def plain(self) -> dict:
        return {"n": self.calls.bump("plain")}

    @get("/cookie")
    @cache_response(ttl=30)
    async def cookie(self) -> Response:
        return Response.json({"n": self.calls.bump("cookie")}).with_cookie("pref", "dark")

    @get("/private")
    @cache_response(ttl=30)
    async def private(self) -> Response:
        return Response.json({"n": self.calls.bump("private")}).with_header("cache-control", "private")

    @get("/stream")
    @cache_response(ttl=30)
    async def stream(self) -> Response:
        self.calls.bump("stream")
        return Response.stream(_Chunks(), media_type="text/plain")

    @post("/write")
    @cache_response(ttl=30)
    async def write(self) -> dict:
        return {"n": self.calls.bump("write")}

    @get("/lang")
    @cache_response(ttl=30, vary=("accept-language",))
    async def lang(self) -> dict:
        return {"n": self.calls.bump("lang")}

    @get("/admin")
    @use_guards(AdminOnly)
    @cache_response(ttl=30)
    async def admin(self) -> dict:
        return {"n": self.calls.bump("admin")}

    @get("/me")
    @cache_response(ttl=30, key=lambda ctx: ctx.request.headers.get("x-user"))
    async def me(self) -> dict:
        return {"n": self.calls.bump("me")}

    @get("/products/{pid}")
    @cache_response(ttl=30, tags=lambda ctx: (f"product:{ctx.request.path_params['pid']}", "catalog"))
    async def product(self, pid: str) -> dict:
        return {"pid": pid, "n": self.calls.bump(f"product:{pid}")}

    @post("/products/{pid}/touch")
    async def touch(self, pid: str) -> dict:
        await self.cache.invalidate_tags(f"product:{pid}")
        return {"ok": True}

    @get("/search")
    @cache_response(ttl=30)
    async def search(self) -> dict:
        return {"n": self.calls.bump("search")}

    @get("/both")
    @head("/both")
    @cache_response(ttl=30)
    async def both(self) -> dict:
        return {"n": self.calls.bump("both")}

    @get("/fresh")
    @cache_response(ttl=30, respect_client_no_cache=True)
    async def fresh(self) -> dict:
        return {"n": self.calls.bump("fresh")}

    @get("/stamped")
    @use_interceptors(Stamp)
    @cache_response(ttl=30)
    async def stamped(self) -> dict:
        return {"n": self.calls.bump("stamped")}

    @get("/missing")
    @cache_response(ttl=30)
    async def missing(self) -> Response:
        return Response.json({"n": self.calls.bump("missing")}, status=404)

    @get("/raises")
    @cache_response(ttl=30)
    async def raises(self) -> dict:
        self.calls.bump("raises")
        raise NotFoundError("gone")

    @get("/short")
    @cache_response(ttl=5)
    async def short(self) -> dict:
        return {"n": self.calls.bump("short")}

    @get("/whoami")
    @cache_response(ttl=30)
    async def whoami(self, request: Request) -> dict:
        self.calls.bump("whoami")
        return {"user": request.headers.get("authorization", "anonymous")}

    @get("/shared-catalog")
    @cache_response(ttl=30, allow_authenticated=True)
    async def shared_catalog(self) -> dict:
        return {"n": self.calls.bump("shared-catalog")}

    @get("/per-token")
    @cache_response(ttl=30, vary=("authorization",))
    async def per_token(self, request: Request) -> dict:
        self.calls.bump("per-token")
        return {"user": request.headers.get("authorization")}

    @get("/paged")
    @cache_response(ttl=30, query=("page",))
    async def paged(self, page: int = 1) -> dict:
        return {"page": page, "n": self.calls.bump("paged")}


def build(clock: ManualClock | None = None) -> Any:
    store = MemoryStore(max_entries=1_000, clock=clock) if clock is not None else None

    @module(
        imports=[CacheModule.for_root(store=store, clock=clock)],
        providers=[Calls, AdminOnly, Stamp],
        controllers=[CatalogController],
    )
    class AppModule:
        pass

    return LaurenFactory.create(AppModule)


@pytest.fixture
def client() -> Any:
    with TestClient(build()) as c:
        yield c


def calls(client: TestClient, name: str) -> int:
    return client.resolve(Calls).counts.get(name, 0)


def test_second_identical_get_is_served_from_the_cache(client: TestClient) -> None:
    first, second = client.get("/c/plain"), client.get("/c/plain")
    assert first.json() == second.json() == {"n": 1}
    assert (first.headers["x-cache"], second.headers["x-cache"]) == ("MISS", "HIT")
    assert "age" not in first.headers and second.headers["age"] == "0"
    assert calls(client, "plain") == 1


def test_age_reflects_the_time_since_the_entry_was_stored() -> None:
    clock = ManualClock()
    with TestClient(build(clock)) as c:
        c.get("/c/plain")
        clock.now += 12
        assert c.get("/c/plain").headers["age"] == "12"


def test_entries_expire_after_ttl() -> None:
    clock = ManualClock()
    with TestClient(build(clock)) as c:
        c.get("/c/short")
        clock.now += 6
        assert c.get("/c/short").json() == {"n": 2}


@pytest.mark.parametrize("path", ["/c/cookie", "/c/private", "/c/stream"])
def test_unsafe_responses_are_never_cached(client: TestClient, path: str) -> None:
    client.get(path)
    second = client.get(path)
    assert calls(client, path.rsplit("/", 1)[1]) == 2
    assert "age" not in second.headers


def test_a_cookie_is_never_replayed_to_another_client(client: TestClient) -> None:
    assert "pref=dark" in client.get("/c/cookie").headers["set-cookie"]


def test_post_is_never_cached(client: TestClient) -> None:
    assert client.post("/c/write").json() == {"n": 1}
    assert client.post("/c/write").json() == {"n": 2}


def test_vary_headers_key_separate_entries(client: TestClient) -> None:
    en = client.get("/c/lang", headers={"accept-language": "en"}).json()
    fr = client.get("/c/lang", headers={"accept-language": "fr"}).json()
    en_again = client.get("/c/lang", headers={"accept-language": "en"}).json()
    assert (en, fr, en_again) == ({"n": 1}, {"n": 2}, {"n": 1})


def test_guards_run_before_the_cache_lookup(client: TestClient) -> None:
    assert client.get("/c/admin", headers={"x-role": "admin"}).status_code == 200
    assert client.get("/c/admin").status_code == 403
    assert client.get("/c/admin", headers={"x-role": "admin"}).json() == {"n": 1}


def test_per_user_keys_keep_users_apart(client: TestClient) -> None:
    alice = client.get("/c/me", headers={"x-user": "alice"}).json()
    bob = client.get("/c/me", headers={"x-user": "bob"}).json()
    assert (alice, bob) == ({"n": 1}, {"n": 2})
    assert client.get("/c/me", headers={"x-user": "alice"}).json() == {"n": 1}


def test_a_key_function_returning_none_bypasses_the_cache(client: TestClient) -> None:
    client.get("/c/me")
    client.get("/c/me")
    assert calls(client, "me") == 2


def test_tag_invalidation_evicts_only_the_tagged_entries(client: TestClient) -> None:
    client.get("/c/products/1")
    client.get("/c/products/2")
    client.post("/c/products/1/touch")
    assert client.get("/c/products/1").json() == {"pid": "1", "n": 2}
    assert client.get("/c/products/2").json() == {"pid": "2", "n": 1}


def test_query_parameter_order_does_not_split_entries(client: TestClient) -> None:
    client.get("/c/search?a=1&b=2")
    assert client.get("/c/search?b=2&a=1").json() == {"n": 1}
    assert client.get("/c/search?a=2&b=2").json() == {"n": 2}


def test_head_shares_the_get_entry(client: TestClient) -> None:
    client.get("/c/both")
    assert client.head("/c/both").status_code == 200
    assert calls(client, "both") == 1


def test_a_head_request_never_populates_the_get_entry(client: TestClient) -> None:
    client.head("/c/both")
    client.get("/c/both")
    assert calls(client, "both") == 2
    client.get("/c/both")
    assert calls(client, "both") == 2


def test_client_no_cache_forces_a_refresh_when_allowed(client: TestClient) -> None:
    client.get("/c/fresh")
    assert client.get("/c/fresh", headers={"cache-control": "no-cache"}).json() == {"n": 2}
    assert client.get("/c/fresh").json() == {"n": 2}
    client.get("/c/plain")
    assert client.get("/c/plain", headers={"cache-control": "no-cache"}).json() == {"n": 1}


def test_user_interceptors_also_see_cache_hits(client: TestClient) -> None:
    client.get("/c/stamped")
    hit = client.get("/c/stamped")
    assert hit.headers["x-stamped"] == "yes" and "age" in hit.headers


def test_returned_404_is_cached_but_a_raised_error_is_not(client: TestClient) -> None:
    assert client.get("/c/missing").status_code == 404
    assert client.get("/c/missing").status_code == 404
    assert calls(client, "missing") == 1
    client.get("/c/raises")
    client.get("/c/raises")
    assert calls(client, "raises") == 2


def test_credentialed_requests_bypass_a_shared_entry(client: TestClient) -> None:
    alice = client.get("/c/whoami", headers={"authorization": "Bearer alice"}).json()
    bob = client.get("/c/whoami", headers={"authorization": "Bearer bob"}).json()
    assert (alice, bob) == ({"user": "Bearer alice"}, {"user": "Bearer bob"})
    client.get("/c/whoami")
    anonymous = client.get("/c/whoami")
    assert anonymous.json() == {"user": "anonymous"} and "age" in anonymous.headers
    assert client.get("/c/whoami", headers={"authorization": "Bearer carol"}).json() == {
        "user": "Bearer carol"
    }
    assert calls(client, "whoami") == 4


def test_allow_authenticated_shares_one_entry_between_callers(client: TestClient) -> None:
    client.get("/c/shared-catalog", headers={"authorization": "Bearer alice"})
    assert client.get("/c/shared-catalog", headers={"authorization": "Bearer bob"}).json() == {"n": 1}


def test_vary_on_authorization_keeps_one_entry_per_token(client: TestClient) -> None:
    client.get("/c/per-token", headers={"authorization": "Bearer alice"})
    client.get("/c/per-token", headers={"authorization": "Bearer alice"})
    assert client.get("/c/per-token", headers={"authorization": "Bearer bob"}).json() == {
        "user": "Bearer bob"
    }
    assert calls(client, "per-token") == 2


def test_a_query_allow_list_stops_cache_busting_parameters(client: TestClient) -> None:
    client.get("/c/paged?page=2&_=1")
    assert client.get("/c/paged?page=2&_=2").json() == {"page": 2, "n": 1}
    assert client.get("/c/paged?page=3").json() == {"page": 3, "n": 2}


def test_openapi_marks_cached_operations() -> None:
    app = build()
    paths = app.openapi()["paths"]
    assert paths["/c/plain"]["get"]["x-cache-ttl"] == 30.0
    assert "x-cache-ttl" not in paths["/c/products/{pid}/touch"]["post"]


async def test_concurrent_misses_run_the_handler_once() -> None:
    gate = asyncio.Event()
    count = 0

    @controller("/slow")
    class Slow:
        @get("/")
        @cache_response(ttl=30)
        async def slow(self) -> dict:
            nonlocal count
            count += 1
            await gate.wait()
            return {"n": count}

    @module(imports=[CacheModule.for_root()], controllers=[Slow])
    class SlowModule:
        pass

    async with AsyncTestClient(LaurenFactory.create(SlowModule)) as client:
        requests = [asyncio.ensure_future(client.get("/slow/")) for _ in range(5)]
        while count == 0:
            await asyncio.sleep(0.001)
        for _ in range(20):
            await asyncio.sleep(0)
        gate.set()
        responses = await asyncio.gather(*requests)
    assert [r.json() for r in responses] == [{"n": 1}] * 5
    assert count == 1


async def test_concurrent_requests_do_not_share_an_unstorable_response() -> None:
    gate = asyncio.Event()
    count = 0

    @controller("/per-request")
    class PerRequest:
        @get("/")
        @cache_response(ttl=30)
        async def handler(self) -> Response:
            nonlocal count
            count += 1
            mine = count
            await gate.wait()
            return Response.json({"n": mine}).with_cookie("id", str(mine))

    @module(imports=[CacheModule.for_root()], controllers=[PerRequest])
    class PerRequestModule:
        pass

    async with AsyncTestClient(LaurenFactory.create(PerRequestModule)) as client:
        requests = [asyncio.ensure_future(client.get("/per-request/")) for _ in range(3)]
        while count == 0:
            await asyncio.sleep(0.001)
        for _ in range(20):
            await asyncio.sleep(0)
        gate.set()
        responses = await asyncio.gather(*requests)
    assert sorted(r.json()["n"] for r in responses) == [1, 2, 3]


# ---------------------------------------------------------------------------
# Startup validation and warnings
# ---------------------------------------------------------------------------


def test_cache_response_without_a_cache_fails_startup() -> None:
    @controller("/x")
    class NoCache:
        @get("/")
        @cache_response(ttl=5)
        async def handler(self) -> dict:
            return {}  # pragma: no cover

    @module(controllers=[NoCache])
    class NoCacheModule:
        pass

    with pytest.raises(StartupError) as info:
        LaurenFactory.create(NoCacheModule)
    assert info.value.detail == {
        "reason": "cache_module_missing",
        "handler": "NoCache.handler",
        "method": "GET",
        "path": "/x",
    }


def test_a_user_registered_cache_satisfies_the_startup_check() -> None:
    from lauren import use_value

    @controller("/x")
    class Ctl:
        @get("/")
        @cache_response(ttl=5)
        async def handler(self) -> dict:
            return {"ok": True}

    cache = Cache(MemoryStore(max_entries=10))

    @module(controllers=[Ctl], providers=[use_value(provide=Cache, value=cache)])
    class Own:
        pass

    with TestClient(LaurenFactory.create(Own)) as client:
        client.get("/x/")
        assert client.get("/x/").headers.get("age") == "0"


def test_session_routes_without_a_key_log_a_warning(caplog: pytest.LogCaptureFixture) -> None:
    @controller("/acct")
    class Account:
        @get("/")
        @cache_response(ttl=5)
        async def handler(self, session: Session) -> dict:
            return {}  # pragma: no cover

        @get("/keyed")
        @cache_response(ttl=5, key=lambda ctx: ctx.request.state.get("user"))
        async def keyed(self, session: Session) -> dict:
            return {}  # pragma: no cover

    @module(imports=[CacheModule.for_root()], controllers=[Account])
    class AccountModule:
        pass

    with caplog.at_level(logging.WARNING, logger="lauren"):
        LaurenFactory.create(AccountModule, sessions=SessionConfig(secret="s" * 32))
    messages = [
        r.getMessage() for r in caplog.records if "read the session but have no key=" in r.getMessage()
    ]
    assert len(messages) == 1 and "GET /acct" in messages[0] and "/acct/keyed" not in messages[0]


@controller("/plans")
class _Plans:
    @get("/shared")
    @cache_response(ttl=5)
    async def shared(self) -> dict:
        return {}  # pragma: no cover

    @get("/guarded")
    @use_guards(AdminOnly)
    @cache_response(ttl=5)
    async def guarded(self) -> dict:
        return {}  # pragma: no cover

    @get("/keyed")
    @use_guards(AdminOnly)
    @cache_response(ttl=5, key=lambda ctx: ctx.request.state.get("user"))
    async def keyed(self) -> dict:
        return {}  # pragma: no cover

    @get("/vary")
    @use_guards(AdminOnly)
    @cache_response(ttl=5, vary=("cookie",))
    async def vary(self) -> dict:
        return {}  # pragma: no cover

    @get("/api-key")
    @use_guards(AdminOnly)
    @cache_response(ttl=5, vary=("X-API-Key",))
    async def api_key(self) -> dict:
        return {}  # pragma: no cover

    @get("/declared")
    @use_guards(AdminOnly)
    @cache_response(ttl=5, allow_authenticated=True)
    async def declared(self) -> dict:
        return {}  # pragma: no cover

    @get("/session")
    @use_guards(AdminOnly)
    @cache_response(ttl=5)
    async def session(self, session: Session) -> dict:
        return {}  # pragma: no cover


@pytest.mark.parametrize(
    "where, routes",
    [
        ("route", ["GET /plans/guarded"]),
        ("module", ["GET /plans/guarded", "GET /plans/shared"]),
        ("app", ["GET /plans/guarded", "GET /plans/shared"]),
    ],
)
def test_guarded_routes_without_a_key_log_a_warning(
    where: str, routes: list[str], caplog: pytest.LogCaptureFixture
) -> None:
    guards = [AdminOnly]

    @module(
        imports=[CacheModule.for_root()], controllers=[_Plans], guards=guards if where == "module" else None
    )
    class PlansModule:
        pass

    with caplog.at_level(logging.WARNING, logger="lauren"):
        LaurenFactory.create(
            PlansModule,
            sessions=SessionConfig(secret="s" * 32),
            global_guards=guards if where == "app" else None,
        )
    messages = [r.getMessage() for r in caplog.records if "behind a guard" in r.getMessage()]
    assert len(messages) == 1
    assert f"({', '.join(routes)})" in messages[0]
    assert "key=" in messages[0] and "allow_authenticated=True" in messages[0]


# ---------------------------------------------------------------------------
# The host belongs to the key
# ---------------------------------------------------------------------------


@controller("/report", host="{tenant}.example.com")
class TenantReport:
    @get("/")
    @cache_response(ttl=60)
    async def report(self, tenant: HostParam[str]) -> dict:
        return {"tenant": tenant}


@controller("/site", name="site")
class Site:
    def __init__(self, calls: Calls) -> None:
        self.calls = calls

    @get("/links", name="links")
    @cache_response(ttl=60, tags=("links",))
    async def links(self, request: Request) -> dict:
        self.calls.bump("links")
        return {"host": request.host, "url": request.url_for("site.links"), "base": request.base_url}

    @get("/mine")
    @cache_response(ttl=60, key=lambda ctx: ctx.request.headers.get("x-user"))
    async def mine(self, request: Request) -> dict:
        return {"host": request.host}

    @get("/count")
    async def count(self) -> dict:
        return {"runs": self.calls.counts.get("links", 0)}

    @post("/drop")
    async def drop(self, cache: Depends[Cache]) -> dict:
        await cache.invalidate_tags("links")
        return {}


def _site(**options: Any) -> Any:
    @module(controllers=[Site, TenantReport], providers=[Calls], imports=[CacheModule.for_root()])
    class SiteModule:
        pass

    return LaurenFactory.create(SiteModule, **options)


def test_a_tenant_never_gets_the_response_of_another_tenant() -> None:
    with TestClient(_site()) as client:
        for tenant in ("acme", "globex", "acme"):
            response = client.get("/report/", headers={"host": f"{tenant}.example.com"})
            assert response.json() == {"tenant": tenant}


@pytest.mark.parametrize("path", ["/site/links", "/site/mine"])
def test_each_host_has_its_own_entry_without_host_routing(path: str) -> None:
    with TestClient(_site()) as client:
        for host in ("evil.example", "shop.example", "shop.example:8080"):
            body = client.get(path, headers={"host": host, "x-user": "7"}).json()
            assert body["host"] == host.partition(":")[0]
            if "url" in body:
                assert body["url"] == f"http://{host}/site/links"


def test_spellings_of_one_host_share_an_entry() -> None:
    with TestClient(_site()) as client:
        for host in ("shop.example", "SHOP.example", "shop.example:80"):
            client.get("/site/links", headers={"host": host})
        assert client.get("/site/count").json() == {"runs": 1}


def test_a_tag_drops_the_entries_of_every_host() -> None:
    hosts = ("a.example", "b.example")
    with TestClient(_site()) as client:
        for _ in range(2):
            for host in hosts:
                client.get("/site/links", headers={"host": host})
        assert client.get("/site/count").json() == {"runs": 2}
        client.post("/site/drop")
        for host in hosts:
            client.get("/site/links", headers={"host": host})
        assert client.get("/site/count").json() == {"runs": 4}


def test_the_entry_belongs_to_the_url_a_trusted_proxy_forwards() -> None:
    app = _site(proxy=ProxyConfig(trusted=["10.0.0.0/8"], trust_prefix=True))
    with TestClient(app, client=("10.0.0.5", 4000)) as client:
        for proto, prefix in (("http", ""), ("https", ""), ("https", "/shop")):
            sent = {"host": "shop.example", "x-forwarded-proto": proto, "x-forwarded-prefix": prefix}
            body = client.get("/site/links", headers=sent).json()
            assert body["url"] == f"{proto}://shop.example{prefix}/site/links"


def test_two_mounts_of_one_store_do_not_share_entries() -> None:
    store = MemoryStore(max_entries=100)

    def inner() -> Any:
        @module(controllers=[Site], providers=[Calls], imports=[CacheModule.for_root(store=store)])
        class Inner:
            pass

        return LaurenFactory.create(Inner)

    app = _site(mounts={"/acme": inner(), "/globex": inner()})
    with TestClient(app) as client:
        for name in ("acme", "globex"):
            assert client.get(f"/{name}/site/links").json()["url"].endswith(f"/{name}/site/links")

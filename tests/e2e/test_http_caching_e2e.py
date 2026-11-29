"""A catalog API and an asset bundle behind a simulated shared cache.

The cache honours ``Cache-Control`` (``max-age``, ``private``, ``no-store``),
``Vary`` and the validators the way an RFC 9111 shared cache does, and it runs
on a fake clock. The scenario asserts what F17 promises end to end: once warm,
repeat traffic is answered by the cache or by body-less ``304`` revalidations,
a stale ``If-Match`` cannot overwrite a concurrent update, fingerprinted
assets are fetched exactly once, and authenticated responses are never stored.
"""

from __future__ import annotations

import gzip
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from lauren import (
    IfMatch,
    Json,
    LaurenFactory,
    Request,
    Response,
    UnauthorizedError,
    cache_control,
    controller,
    etag,
    get,
    module,
    put,
    require_if_match,
    use_guards,
)
from lauren.logging import InMemoryLogger, LogLevel
from lauren.static_files import StaticFilesModule
from lauren.testing import TestClient
from lauren.testing._response import TestResponse


# ---------------------------------------------------------------------------
# The origin
# ---------------------------------------------------------------------------


class Store:
    """The mutable "database" behind the catalog (one per app)."""

    def __init__(self) -> None:
        self.products = {1: {"name": "Lamp", "version": 1}, 2: {"name": "Desk", "version": 1}}


class TokenGuard:
    deny_error = UnauthorizedError

    async def can_activate(self, ctx: Any) -> bool:
        return ctx.request.headers.get("authorization", "").startswith("Bearer ")


@controller("/catalog")
@cache_control(max_age=60, public=True, stale_while_revalidate=30)
class Catalog:
    @get("/")
    @etag(auto=True)
    async def listing(self, request: Request) -> dict:
        store: Store = request.app_state.store
        return {"items": [{"id": pid, **product} for pid, product in store.products.items()]}

    @get("/{id:int}")
    async def show(self, id: int, request: Request) -> Response:
        store: Store = request.app_state.store
        product = store.products[id]
        tag = f"p{id}-v{product['version']}"
        if not_modified := request.preconditions.check(etag=tag):
            return not_modified
        language = request.headers.get("accept-language", "en")
        label = {"en": product["name"], "fr": f"{product['name']} (fr)"}.get(language, product["name"])
        return Response.json({"id": id, "name": label}).with_etag(tag).with_vary("Accept-Language")

    @put("/{id:int}")
    @require_if_match()
    async def update(self, id: int, body: Json[dict], if_match: IfMatch, request: Request) -> Response:
        store: Store = request.app_state.store
        product = store.products[id]
        if_match.ensure(f"p{id}-v{product['version']}")
        product.update(body)
        product["version"] += 1
        return Response.json({"id": id, **product}).with_etag(f"p{id}-v{product['version']}")


@controller("/account")
@use_guards(TokenGuard)
class Account:
    @get("/me")
    @cache_control(private=True, max_age=300)
    async def me(self, request: Request) -> dict:
        return {"user": request.headers["authorization"].removeprefix("Bearer ")}

    @get("/secret")
    @cache_control(no_store=True)
    async def secret(self) -> dict:
        return {"secret": True}


def _dist(root: Path) -> Path:
    dist = root / "dist"
    dist.mkdir()
    (dist / "app.3f9a1c2b.js").write_bytes(b"console.log('v1');" * 50)
    (dist / "app.3f9a1c2b.js.gz").write_bytes(gzip.compress(b"console.log('v1');" * 50))
    (dist / "logo.png").write_bytes(b"\x89PNG" * 200)
    return dist


def _origin(tmp_path: Path, log: InMemoryLogger) -> tuple[TestClient, Store]:
    from lauren import AppState

    store = Store()

    @module(
        controllers=[Catalog, Account],
        imports=[
            StaticFilesModule.for_root(
                "/assets",
                directory=_dist(tmp_path),
                immutable=r"\.[0-9a-f]{8,}\.",
                precompressed=("gzip",),
                max_age=300,
            )
        ],
    )
    class App:
        pass

    return TestClient(LaurenFactory.create(App, app_state=AppState({"store": store}), logger=log)), store


# ---------------------------------------------------------------------------
# The simulated shared cache
# ---------------------------------------------------------------------------


@dataclass
class _Entry:
    response: TestResponse
    stored_at: int
    vary: dict[str, str | None]

    def directive(self, name: str) -> str | None:
        for part in (self.response.header("cache-control") or "").split(","):
            key, _, value = part.strip().partition("=")
            if key.lower() == name:
                return value or "true"
        return None

    @property
    def fresh_for(self) -> int:
        value = self.directive("max-age")
        return int(value) if value and value != "true" else 0


@dataclass
class SharedCache:
    """A tiny RFC 9111 shared cache on a fake clock."""

    origin: TestClient
    now: int = 0
    entries: dict[str, list[_Entry]] = field(default_factory=dict)
    traffic: list[tuple[str, str, int, int]] = field(default_factory=list)  # method path status body-bytes

    def get(self, path: str, headers: dict[str, str] | None = None) -> TestResponse:
        headers = {k.lower(): v for k, v in (headers or {}).items()}
        entry = self._lookup(path, headers)
        if entry is not None and self.now - entry.stored_at < entry.fresh_for:
            return entry.response  # fresh: no origin traffic at all
        outgoing = dict(headers)
        if entry is not None:  # stale: revalidate
            if entry.response.header("etag"):
                outgoing["if-none-match"] = entry.response.header("etag") or ""
            elif entry.response.header("last-modified"):
                outgoing["if-modified-since"] = entry.response.header("last-modified") or ""
        response = self.origin.get(path, headers=outgoing)
        self.traffic.append(("GET", path, response.status_code, len(response.body)))
        if response.status_code == 304 and entry is not None:
            entry.stored_at = self.now  # the 304 refreshed the stored response
            return entry.response
        self._store(path, headers, response)
        return response

    # -- storage rules (RFC 9111 §3) ------------------------------------------------

    def _store(self, path: str, request_headers: dict[str, str], response: TestResponse) -> None:
        control = (response.header("cache-control") or "").lower()
        directives = {part.strip().partition("=")[0] for part in control.split(",") if part.strip()}
        if response.status_code != 200 or {"no-store", "private"} & directives or "max-age" not in control:
            return
        vary_names = [
            name.strip().lower() for name in (response.header("vary") or "").split(",") if name.strip()
        ]
        vary = {name: request_headers.get(name) for name in vary_names}
        bucket = self.entries.setdefault(path, [])
        bucket[:] = [e for e in bucket if e.vary != vary]
        bucket.append(_Entry(response, self.now, vary))

    def _lookup(self, path: str, request_headers: dict[str, str]) -> _Entry | None:
        for entry in self.entries.get(path, []):
            if all(request_headers.get(name) == value for name, value in entry.vary.items()):
                return entry
        return None

    def origin_requests(self, path: str | None = None) -> list[tuple[str, str, int, int]]:
        return [t for t in self.traffic if path is None or t[1] == path]


# ---------------------------------------------------------------------------
# The scenario
# ---------------------------------------------------------------------------


def test_revalidation_traffic_shrinks_to_304s(tmp_path: Path) -> None:
    origin, _ = _origin(tmp_path, InMemoryLogger())
    cache = SharedCache(origin)

    first = cache.get("/catalog/")
    assert first.status_code == 200 and (first.header("etag") or "").startswith('W/"')

    # Within max-age the cache answers alone.
    for _ in range(5):
        cache.now += 10
        assert cache.get("/catalog/").body == first.body
    assert len(cache.origin_requests("/catalog/")) == 1

    # Once stale, the cache revalidates: a body-less 304, the stored body is reused.
    cache.now += 60
    again = cache.get("/catalog/")
    assert again.body == first.body
    assert cache.origin_requests("/catalog/")[-1] == ("GET", "/catalog/", 304, 0)

    # The 304 renewed the entry: another minute of free hits, then one more cheap revalidation.
    cache.now += 59
    cache.get("/catalog/")
    assert len(cache.origin_requests("/catalog/")) == 2
    cache.now += 120
    cache.get("/catalog/")
    revalidations = cache.origin_requests("/catalog/")
    assert [status for _, _, status, _ in revalidations] == [200, 304, 304]
    assert sum(size for _, _, _, size in revalidations[1:]) == 0


def test_an_update_invalidates_the_stored_copy_through_its_validator(tmp_path: Path) -> None:
    origin, store = _origin(tmp_path, InMemoryLogger())
    cache = SharedCache(origin)
    before = cache.get("/catalog/1", headers={"accept-language": "en"})
    etag = before.header("etag") or ""

    # Optimistic concurrency: a stale tag cannot overwrite, the current one can.
    assert (
        origin.put("/catalog/1", json={"name": "Lamp 2"}, headers={"if-match": '"p1-v0"'}).status_code == 412
    )
    assert origin.put("/catalog/1", json={"name": "Lamp 2"}).status_code == 428
    updated = origin.put("/catalog/1", json={"name": "Lamp 2"}, headers={"if-match": etag})
    assert updated.status_code == 200 and updated.header("etag") == '"p1-v2"'
    # ...and the old tag is now stale, so a second writer holding it loses.
    assert origin.put("/catalog/1", json={"name": "Lamp 3"}, headers={"if-match": etag}).status_code == 412
    assert store.products[1]["name"] == "Lamp 2"

    cache.now += 61
    after = cache.get("/catalog/1", headers={"accept-language": "en"})
    assert after.json()["name"] == "Lamp 2"
    assert cache.origin_requests("/catalog/1")[-1][2] == 200  # the validator no longer matched


def test_vary_keeps_each_language_in_its_own_entry(tmp_path: Path) -> None:
    origin, _ = _origin(tmp_path, InMemoryLogger())
    cache = SharedCache(origin)

    en = cache.get("/catalog/2", headers={"accept-language": "en"})
    fr = cache.get("/catalog/2", headers={"accept-language": "fr"})
    assert en.json()["name"] == "Desk" and fr.json()["name"] == "Desk (fr)"
    assert en.header("vary") == "Accept-Language"

    cache.get("/catalog/2", headers={"accept-language": "en"})
    cache.get("/catalog/2", headers={"accept-language": "fr"})
    assert len(cache.origin_requests("/catalog/2")) == 2  # one per language, then served from cache


def test_fingerprinted_assets_are_fetched_once_and_plain_ones_revalidate(tmp_path: Path) -> None:
    origin, _ = _origin(tmp_path, InMemoryLogger())
    cache = SharedCache(origin)
    asset = "/assets/app.3f9a1c2b.js"

    first = cache.get(asset, headers={"accept-encoding": "gzip"})
    assert first.header("cache-control") == "public, max-age=31536000, immutable"
    assert first.header("content-encoding") == "gzip" and first.header("vary") == "Accept-Encoding"
    cache.now += 30 * 24 * 3600
    cache.get(asset, headers={"accept-encoding": "gzip"})
    assert len(cache.origin_requests(asset)) == 1

    logo = "/assets/logo.png"
    cache.get(logo)
    cache.now += 301
    assert cache.get(logo).status_code == 200
    assert [status for _, _, status, _ in cache.origin_requests(logo)] == [200, 304]


def test_authenticated_responses_are_never_stored(tmp_path: Path) -> None:
    log = InMemoryLogger()
    origin, _ = _origin(tmp_path, log)
    cache = SharedCache(origin)

    assert origin.get("/account/me").status_code == 401  # the guard still guards
    alice = cache.get("/account/me", headers={"authorization": "Bearer alice"})
    bob = cache.get("/account/me", headers={"authorization": "Bearer bob"})
    assert alice.json() == {"user": "alice"} and bob.json() == {"user": "bob"}
    assert alice.header("cache-control") == "private, max-age=300"

    secret = cache.get("/account/secret", headers={"authorization": "Bearer alice"})
    assert secret.header("cache-control") == "no-store"
    cache.get("/account/secret", headers={"authorization": "Bearer alice"})

    assert "/account/me" not in cache.entries and "/account/secret" not in cache.entries
    assert len(cache.origin_requests("/account/me")) == 2  # both users reached the origin
    assert len(cache.origin_requests("/account/secret")) == 2
    assert not [
        m for m in log.messages(level=LogLevel.WARN) if "cached as public" in m
    ]  # all of it is private

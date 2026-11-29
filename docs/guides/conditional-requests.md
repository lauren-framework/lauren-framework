# Conditional Requests, Cache-Control & File Delivery

HTTP already knows how to avoid re-sending bytes the client holds and how to
stop two writers from overwriting each other. Lauren speaks it for you: set a
validator (`ETag`, `Last-Modified`) on a response and a matching request is
answered `304 Not Modified`; ask for `If-Match` on an update and a stale
client gets `412` (or `428` when it forgot the header). Files get the same
treatment plus byte ranges. A route that sets none of this behaves exactly as
before.

This page covers the application-level pieces. Files and directories are in
[File Responses & XML](file-responses.md) and [Proxy & Static Files](proxy-and-static-files.md);
server-side response storage is [Stores & Caching](caching.md).

## One minute tour

<!-- docs-contract: run -->
```python
from datetime import datetime, timezone

from lauren import (
    IfMatch, LaurenFactory, Request, Response, cache_control, controller, get,
    module, put, require_if_match,
)
from lauren.testing import TestClient

VERSION = {"n": 1}

@controller("/articles")
@cache_control(max_age=60, private=True)
class ArticleController:
    @get("/{id:int}")
    async def show(self, id: int, request: Request) -> Response:
        tag = f"v{VERSION['n']}"
        if not_modified := request.preconditions.check(etag=tag):
            return not_modified                   # 304 before any expensive work
        return (
            Response.json({"id": id, "title": "Hello"})
            .with_etag(tag)
            .with_last_modified(datetime(2026, 11, 1, tzinfo=timezone.utc))
        )

    @put("/{id:int}")
    @require_if_match()                           # no If-Match header: 428
    async def update(self, id: int, if_match: IfMatch) -> Response:
        if_match.ensure(f"v{VERSION['n']}")       # stale tag: 412
        VERSION["n"] += 1
        return Response.json({"id": id}).with_etag(f"v{VERSION['n']}")

@module(controllers=[ArticleController])
class ArticlesModule: ...

client = TestClient(LaurenFactory.create(ArticlesModule))
first = client.get("/articles/1")
assert first.header("cache-control") == "private, max-age=60"
assert client.get("/articles/1", headers={"if-none-match": first.header("etag")}).status_code == 304
assert client.put("/articles/1").status_code == 428
assert client.put("/articles/1", headers={"if-match": '"v1"'}).header("etag") == '"v2"'
assert client.put("/articles/1", headers={"if-match": '"v1"'}).status_code == 412
```

## Validators on a response

`Response` has four builders. Like every `with_*` method they return a new
response of the same type.

| Builder | Header | Notes |
|---|---|---|
| `with_etag("v42")` | `ETag: "v42"` | `weak=True` (or a `W/"v42"` argument) sends a weak tag. A tag with a quote, whitespace or non-Latin-1 text raises `ValueError`. |
| `with_last_modified(when)` | `Last-Modified` | A `datetime` (naive means UTC) or a POSIX timestamp, sent as an IMF-fixdate. |
| `with_cache_control(**directives)` | `Cache-Control` | Validated directives, see below. |
| `with_vary("Accept", ...)` | `Vary` | Merged with what is already there, case-insensitively, without repeats. |

`with_cache_control` takes the directive names with `-` written `_`:
`max_age`, `s_maxage`, `stale_while_revalidate`, `stale_if_error` (seconds or a
`timedelta`) and `public`, `private`, `no_cache`, `no_store`,
`must_revalidate`, `proxy_revalidate`, `immutable`, `no_transform` (`True`).
Contradictions — `public` with `private`, `no_store` with a freshness
directive, a negative age — raise `ValueError`. The header is always written in
the same order, so it is diff-friendly.

## Automatic `304` and `412` for `GET` and `HEAD`

After your handler and its interceptors have produced a response — and before
per-route middlewares unwind, so they see the final status — Lauren compares
the request's conditional headers with the response's `ETag` and
`Last-Modified`, in the order RFC 9110 §13.2.2 prescribes:

| Step | Request header | Outcome |
|---|---|---|
| 1 | `If-Match` (strong comparison; `*` matches) | no match: `412` |
| 2 | otherwise `If-Unmodified-Since` | modified since: `412` |
| 3 | `If-None-Match` (weak comparison; `*` matches) | match: `304` |
| 4 | otherwise `If-Modified-Since` | not modified: `304` |
| 5 | `Range` / `If-Range` (files, `GET` only) | `206`, `416`, or the full `200` |

Details worth knowing:

- Only `2xx` `GET` / `HEAD` responses that carry a validator are looked at;
  other methods and validator-less responses pass through untouched. The cost
  for everyone else is a couple of header lookups.
- A `304` keeps `ETag`, `Last-Modified`, `Cache-Control`, `Expires`, `Vary`,
  `Content-Location`, `Date` and every other header (cookies, security
  headers a middleware added) except the ones that describe the body
  (`Content-Type`, `Content-Length`, `Content-Encoding`, `Content-Disposition`,
  ...). It has no body.
- A `412` is a `PreconditionFailedError`, so a `@exception_handler` can render
  it your way.
- Weak comparison means `W/"v1"` in `If-None-Match` matches a strong `"v1"`;
  `If-Match` uses strong comparison, so a weak tag never matches there.
- A malformed date is ignored, as RFC 9110 §13.1.3 requires.
- Validators set by an interceptor count; set them last if a body-rewriting
  interceptor runs after yours.

### Skipping the expensive work

Setting `.with_etag(tag)` only saves bandwidth: the handler has already built
the body. When the tag is cheap and the body is not, ask first:

```python
@get("/{id:int}")
async def show(self, id: int, request: Request) -> Response:
    tag = await self.repo.version_tag(id)            # a cheap query
    if not_modified := request.preconditions.check(etag=tag):
        return not_modified                          # a ready 304 response
    article = await self.repo.load(id)               # skipped on a 304
    return Response.json(article.to_dict()).with_etag(tag)
```

`request.preconditions.check(*, etag=None, last_modified=None, weak=False,
exists=True)` returns a `304` response with the validators attached, `None`
when the request should go on, or raises `PreconditionFailedError` for a failed
`If-Match` / `If-Unmodified-Since`. `exists=False` says the resource is not
there yet, which lets `If-None-Match: *` through — a create-only `PUT`:

```python
@put("/{id:int}")
async def create_only(self, id: int, request: Request) -> Response:
    current = await self.repo.version_tag(id)        # None when missing
    request.preconditions.check(etag=current, exists=current is not None)
    ...
```

The view also exposes `conditional`, `if_match`, `if_none_match`,
`if_modified_since` and `if_unmodified_since` (parsed, `None` when malformed).

## Declarative policy: `@cache_control` and `@etag`

```python
from lauren import cache_control, controller, etag, get

@controller("/catalog")
@cache_control(max_age=300, public=True, stale_while_revalidate=60)
class Catalog:
    @get("/")
    @etag(auto=True)                  # weak ETag from a hash of the buffered body
    async def listing(self) -> list[dict]: ...

    @get("/me")
    @cache_control(no_store=True)     # the route's own declaration wins
    async def mine(self) -> dict: ...
```

`@cache_control(...)` adds `Cache-Control` to `2xx` and `304` responses to
`GET` / `HEAD` that do not set it themselves. **Errors never get cacheable
headers.** The closest declaration wins — route, then controller, then
`LaurenFactory.create(default_cache_control={"max_age": 0, "private": True})`
(a header string works too) — because a cache policy is one value, not an
accumulation. Repeating the decorator on one target merges its keywords with
the outer one winning, and `immutable=False` switches a directive off. It must
be written with parentheses, bad directives raise `DecoratorUsageError` when
the module is imported, and a controller's policy is not inherited by a
subclass (Lauren's usual strict inheritance).

!!! warning "`public` on an authenticated route"
    A shared cache (CDN, proxy) may store a `public` response and replay it to
    another user. A route behind guards — its own, its controller's or the
    app's global ones — whose effective policy is `public` logs a **startup
    warning** naming the route. Use `private=True` or `no_store=True`, or say
    you mean it with `@cache_control(public=True, allow_authenticated=True)`.
    The same warning family tells you when `@cache_control` / `@etag` sit on a
    route that is not `GET` / `HEAD` and so can have no effect.

`@etag(auto=True)` gives a buffered `200` response that has no `ETag` a weak
`W/"<blake2b-128 of the body>"`. Streaming responses are skipped, and so are
bodies over `max_size` bytes (1 MiB by default; `max_size=None` hashes
everything). `@etag(func=fn)` calls `fn(response) -> str | None` for a tag you
can compute cheaply (strong unless `weak=True`). A tag the handler set is
never replaced. To tag every untagged `GET` in the app:
`LaurenFactory.create(..., auto_etag=True)` — it costs one hash per response,
so it is opt-in.

## Optimistic concurrency: `IfMatch` and `@require_if_match()`

Two clients read an article, both edit it, the second `PUT` silently erases the
first: the lost update. The cure is the tag you already sent:

```python
from lauren import IfMatch, Json, Response, put, require_if_match

@put("/{id:int}")
@require_if_match()
async def update(self, id: int, body: Json[ArticleIn], if_match: IfMatch) -> Response:
    if_match.ensure(await self.repo.version_tag(id))     # PreconditionFailedError (412) when stale
    saved = await self.repo.save(id, body)
    return Response.json(saved.to_dict()).with_etag(saved.version_tag)
```

- `IfMatch` is a handler parameter. `present`, `star` and `tags` describe the
  header; `matches(tag)` answers the question and `ensure(tag)` raises the
  `412`. The comparison is strong (a weak tag never matches), `*` matches any
  resource that exists, and a missing header passes — that is what
  `@require_if_match()` is for.
- `@require_if_match()` (route or controller) answers a request without
  `If-Match` with **`428 Precondition Required`** — `PreconditionRequiredError`,
  `code="precondition_required"`, `detail={"reason": "if_match_required"}` —
  before your handler runs.
- The error shapes are the ordinary ones; with `error_format="rfc9457"` they
  render as problem details.

A well-behaved client reads the article, remembers its `ETag`, and sends it back
as `If-Match`. On `412` it re-reads, re-applies its edit and tries again.

## CDN and cache notes

- `private` / `no_store` are the safe defaults for anything authenticated;
  `public, max-age=...` belongs on assets and catalogs everyone may see.
- `Vary` tells a shared cache which request headers selected the
  representation: `with_vary("Accept-Language")` when the body depends on one.
- `stale_while_revalidate` / `stale_if_error` (RFC 5861) let a CDN serve a stale
  copy while it revalidates or when the origin errors.
- Stat-based file tags change on every deploy even when the bytes did not;
  fingerprinted assets avoid revalidating at all with `immutable` (see
  [Proxy & Static Files](proxy-and-static-files.md#fingerprinted-assets-spa-fallback-and-precompressed-files)).

## Files

`Response.file(...)` is a conditional, range-aware response: `Content-Length`,
`ETag`, `Last-Modified`, `Accept-Ranges: bytes`, `206` / `416` for `Range`,
`If-Range`, and Unicode-safe `Content-Disposition` filenames. See
[File Responses & XML](file-responses.md). Uploading files is
[File Uploads](file-uploads.md).

# Proxy & Static Files

## Running Behind a Reverse Proxy

When your app is served at a sub-path (e.g. `/api`) behind nginx or another
reverse proxy, pass `root_path` to `LaurenFactory.create`. To trust the
proxy's `X-Forwarded-*` headers (real client address, `https` scheme, and if
you turn them on, public host and prefix) and to build URLs that include
the prefix, see [URLs, Proxies & Signed Links](urls-and-proxies.md).

### nginx scenario

nginx strips nothing — `scope["path"]` arrives with the full prefix:

```python
app = LaurenFactory.create(AppModule, root_path="/api")
```

Lauren automatically strips `/api` from every incoming path before routing,
so a request to `/api/users` reaches your `GET /users` handler unchanged.

### uvicorn `--root-path`

When uvicorn is started with `--root-path /api`, it sets `scope["root_path"]`
and pre-strips the prefix from `scope["path"]`.  Lauren detects this and does
**not** double-strip — the right thing happens automatically.

```bash
uvicorn myapp:app --root-path /api
```

### OpenAPI `servers`

If you specify `root_path` but no explicit `openapi_servers`, the generated
OpenAPI document automatically includes a `servers` entry:

```json
{ "servers": [{ "url": "/api" }] }
```

Override this by supplying your own servers:

```python
app = LaurenFactory.create(
    AppModule,
    root_path="/api",
    openapi_servers=[{"url": "https://example.com/api"}],
)
```

---

## Mounting ASGI Sub-Applications

`app.mount(path, sub_app)` attaches any ASGI application at a path prefix.
Requests whose path starts with that prefix are forwarded to the sub-app;
Lauren strips the prefix from `scope["path"]` and appends it to
`scope["root_path"]` before forwarding.

```python
from starlette.staticfiles import StaticFiles

app = LaurenFactory.create(AppModule)
app.mount("/static", StaticFiles(directory="static"))
app.mount("/admin", admin_app)   # any ASGI app
```

Alternatively, pass a `mounts` dict to the factory:

```python
app = LaurenFactory.create(
    AppModule,
    mounts={
        "/static": StaticFiles(directory="static"),
        "/admin": admin_app,
    },
)
```

Prefix matching uses **longest-prefix-first** ordering regardless of the
registration order, so `/api/v2` always wins over `/api` when both are mounted.

### How the scope is modified

| Field | Before | After |
|---|---|---|
| `scope["path"]` | `/static/logo.png` | `/logo.png` |
| `scope["root_path"]` | `""` (or upstream value) | `"" + "/static"` |

The sub-app therefore sees itself as serving from the root, while browsers and
CDNs see the full `root_path` for relative-URL generation.

### Your global middlewares do not run for a mount

Lauren hands the request to the sub-app before its own request handling starts. So nothing that you pass to the
outer `LaurenFactory.create` as `global_middlewares=`, `global_guards=`, `global_interceptors=`,
`global_exception_handlers=` or `sessions=` applies to it. That includes
[`trusted_hosts`, `rate_limit` and `cors`](middlewares.md): a mount accepts every host, has no rate limit and answers
no preflight request, until the sub-app does so itself.

What the outer app does pass on is the address, scheme and host that [`ProxyConfig`](urls-and-proxies.md#trusted-reverse-proxies)
found.

Give a mounted Lauren app the same list:

<!-- docs-contract: run -->
```python
from lauren import LaurenFactory, controller, get, module
from lauren.middlewares import cors, rate_limit, trusted_hosts
from lauren.testing import TestClient


@controller("/ping")
class PingController:
    @get("/")
    async def ping(self) -> dict:
        return {"ok": True}


@module(controllers=[PingController])
class AppModule:
    pass


@module(controllers=[PingController])
class AdminModule:
    pass


shared = [
    trusted_hosts(allowed_hosts=["api.example.com"]),
    cors(allow_origins=["https://app.example.com"]),
    rate_limit(per_minute=100),
]
app = LaurenFactory.create(
    AppModule,
    global_middlewares=shared,
    mounts={
        "/open": LaurenFactory.create(AdminModule),                                # none of them runs
        "/admin": LaurenFactory.create(AdminModule, global_middlewares=shared),    # all of them run
    },
)

with TestClient(app) as client:
    stranger = {"host": "evil.example"}
    assert client.get("/ping/", headers=stranger).status_code == 400
    assert client.get("/open/ping/", headers=stranger).status_code == 200
    assert client.get("/admin/ping/", headers=stranger).status_code == 400

    ours = {"host": "api.example.com", "origin": "https://app.example.com"}
    first = client.get("/ping/", headers=ours)
    second = client.get("/admin/ping/", headers=ours)
    assert second.headers["access-control-allow-origin"] == "https://app.example.com"
    # One rate_limit() counts for both apps. Call it twice for separate limits.
    assert [first.headers["x-ratelimit-remaining"], second.headers["x-ratelimit-remaining"]] == ["99", "98"]
```

Lauren middlewares do not fit a foreign app such as Starlette's `StaticFiles`. Use the middlewares of its own
framework, or let the reverse proxy check hosts and limit requests. If you only want a prefix and a policy for one
part of your own app, you do not need a mount: a module with
[`prefix=` and `guards=`](module-routing.md) stays inside the outer app, and the global middlewares run.

### Startup and shutdown

A mounted app starts and stops with the outer app. You do not have to wire up its lifespan:

- **A Lauren app** runs its own startup, `@post_construct` hooks included, before the outer app takes requests. An app
  that already runs is left alone.
- **Any other ASGI app** receives the lifespan events `startup` and `shutdown`. One that does not support them, such as
  `StaticFiles`, is mounted all the same.

Mount before the outer app starts: an app that is mounted later gets requests, but is not started. If a mounted app
fails to start, the outer app does not start either. At shutdown, the apps stop in reverse order. Pass
`lifespan=False` to keep the events from an ASGI app that something else starts and stops; a Lauren app is started
anyway:

```python
app.mount("/sub", sub, lifespan=False)
```

---

## Serving Static Files

`StaticFilesModule` is a NestJS-inspired feature module that registers a
controller serving files from a local directory.

### Basic usage

```python
from lauren import LaurenFactory, module
from lauren.static_files import StaticFilesModule

@module(
    controllers=[...],
    imports=[
        StaticFilesModule.for_root("/static", directory="./public"),
    ],
)
class AppModule:
    pass

app = LaurenFactory.create(AppModule)
```

- `GET /static` → serves `public/index.html`
- `GET /static/css/app.css` → serves `public/css/app.css`
- `GET /static/docs/` → serves `public/docs/index.html` (`/static/docs` redirects to `/static/docs/`)
- `GET /static/missing.png` → **404**

Files are streamed from disk — never read whole into memory — with
`Content-Length`, `Accept-Ranges`, an `ETag` and a `Last-Modified` taken from
the file's `stat`. `text/*`, JavaScript, JSON, XML and SVG are sent with
`charset=utf-8`.

### Multiple mounts

Each `for_root()` call produces an independent module — import as many as you
need:

```python
@module(
    imports=[
        StaticFilesModule.for_root("/static", directory="./public"),
        StaticFilesModule.for_root("/assets", directory="./dist/assets"),
    ],
)
class AppModule:
    pass
```

### Cache control

A `Cache-Control: public, max-age=3600` header is attached to every 200
response by default.  Change the TTL or disable it:

```python
# 24-hour cache
StaticFilesModule.for_root("/s", directory="./dist", max_age=86400)

# No caching headers
StaticFilesModule.for_root("/s", directory="./dist", max_age=0)
```

### Conditional GET and ranges

Every file carries a stat-based `ETag` (`"<mtime_ns>-<size>"`, no hashing) and a
`Last-Modified`. Browsers and CDNs that send `If-None-Match` (weak tags and `*`
match, as RFC 9110 requires) or `If-Modified-Since` back receive a **304 Not
Modified** without the body and without the file being opened. `Range` and
`If-Range` work too — `206`, `416` — so video seeking and resumable downloads
just work, and `HEAD` returns the headers alone. The mechanics are shared with
[`Response.file`](file-responses.md#byte-ranges), several ranges included, and described in
[Conditional Requests](conditional-requests.md).

### Security

Path traversal is blocked at the controller level: any path that resolves
outside the configured directory returns **403 Forbidden**.  The router also
normalises `..` segments before they reach the controller, so most traversal
attempts never reach the handler at all.

### Dotfiles

Build pipelines routinely leave dotfiles in the served tree — `.env.production`,
`.git/`, `.htpasswd`, `.DS_Store`, editor swap files. `StaticFilesModule` does
**not** serve them: a request whose path has *any* segment starting with `.`
(`/static/.env`, `/static/.git/config`, `/static/a/.hidden/b.txt`) gets the
same empty **404** as a missing file, so their existence is not revealed.
`/.well-known/` (RFC 8615 — ACME challenges, `security.txt`, app links) keeps
working. The `dotfiles=` option selects the policy:

```python
StaticFilesModule.for_root("/s", directory="./dist")                      # "allow_well_known" (default)
StaticFilesModule.for_root("/s", directory="./dist", dotfiles="deny")     # also hide /.well-known/
StaticFilesModule.for_root("/s", directory="./dist", dotfiles="allow")    # serve every dotfile (old default)
```

| Request | `"allow_well_known"` (default) | `"deny"` | `"allow"` |
|---|---|---|---|
| `/s/.env`, `/s/.git/config`, `/s/a/.hidden/b.txt` | 404 | 404 | 200 |
| `/s/.well-known/security.txt` | 200 | 404 | 200 |
| `/s/.well-known/.secret` | 404 | 404 | 200 |

The policy is applied to the normalised request path before the filesystem is
touched, and again to the resolved path, so `/s/../dist/.env` (which leaves the
root and comes back) and symlinks into dot-directories are hidden as well. If a
[`precompressed`](#fingerprinted-assets-spa-fallback-and-precompressed-files) variant
is a symlink to a hidden file, the uncompressed file is sent instead. An
unknown value raises `ValueError` from `for_root`. Only reach for
`dotfiles="allow"` when every dotfile in the directory is meant to be public.

### Fingerprinted assets, SPA fallback and precompressed files

```python
StaticFilesModule.for_root(
    "/",
    directory="./dist",
    immutable=r"\.[0-9a-f]{8,}\.",      # app.3f9a1c2b.js -> max-age=31536000, immutable
    spa_fallback="index.html",          # unknown paths a browser asks for as text/html -> the shell
    precompressed=("br", "gzip"),       # app.js.br / app.js.gz served per Accept-Encoding
)
```

- **`immutable`** — a regular expression searched in the request path. Matching
  files (a bundler's content hashes) get `Cache-Control: public,
  max-age=31536000, immutable`, so browsers never revalidate them. The rest keep
  `max_age`.
- **`index`** — the file a directory request serves (`"index.html"` by default;
  `None` serves no directory index). `/docs` (no slash) redirects with `308` to
  `/docs/` so relative links in the page resolve.
- **`spa_fallback`** — a `GET` / `HEAD` that would be a `404` but *asks for
  `text/html`* (a browser navigation; `*/*` and `application/json` do not count)
  gets this file, sent with `Cache-Control: no-cache` so a new deploy is seen at
  once. API clients still see the `404`. Off by default.
- **`precompressed`** — for `app.js`, an `app.js.br` / `.gz` / `.zst` sibling is
  served (with `Content-Encoding`, the original's `Content-Type`, its own `ETag`)
  when `Accept-Encoding` allows it; the order of the tuple is the server's
  preference. Every response from such a mount says `Vary: Accept-Encoding`.
  Lauren does not compress on the fly; use a middleware or the reverse proxy for that.
- **`follow_symlinks=False`** — also refuse a symlink *inside* the tree (a link
  that leaves it is always a `403`). The default keeps today's behaviour.

### Compressed files requested by name

A request for `/app.js.gz` itself, or for `/backup.tar.gz`, is a download: the file
is sent as it is, with the type of the compressed file and no `Content-Encoding`,
so the browser saves what is on the disk.

| File | `Content-Type` | `Content-Encoding` |
|---|---|---|
| `.gz`, `.tgz` | `application/gzip` | none |
| `.br` | `application/x-brotli` | none |
| `.bz2`, `.xz`, `.Z` | `application/x-bzip2`, `application/x-xz`, `application/x-compress` | none |
| `.svgz` | `image/svg+xml; charset=utf-8` | `gzip` |

`.svgz` differs because it is an image format: browsers show it only with
`Content-Encoding: gzip`. To send `app.js.gz` as a script, link to `app.js` and use
`precompressed`.

### Keeping small files in memory

Every request looks at the disk in a worker thread, twice when a body is sent.
For small files that are requested often, a cache avoids both:

```python run
from lauren import module
from lauren.static_files import StaticFileCache, StaticFilesModule

@module(
    imports=[
        StaticFilesModule.for_root(
            "/assets",
            directory="public",
            check_dir=False,
            cache=StaticFileCache(max_bytes=16 * 1024 * 1024, max_file_size=256 * 1024, check_interval=1.0),
        )
    ]
)
class CachedAssetsModule: ...
```

- **`check_interval`** — the longest time, in seconds, that a changed or deleted
  file can still be served as it was. The first request after it looks at the
  file again, and reads it only if it changed. `0` looks on every request, which
  still saves the read.
- **`max_bytes`** — memory for contents, compressed forms and bookkeeping, per process and per
  `for_root`. The files used least recently make room for others.
- **`max_file_size`** — larger files are read from disk as usual.

With `spa_fallback`, deep links such as `/orders/1` are answered from memory too. The
cache remembers for `check_interval` that `/orders` does not exist, and a file created
there shows after that time at most. Paths without a file have room of their own, about
1 MB, so made-up ones push out no real file. Unusual spellings such as `a//b` are served
but not kept.

The values above are the defaults, and `cache` is off unless you pass one.
Headers, `304` answers and ranges are the same with and without it. A file that
changed within the last three seconds is not kept yet, because two quick changes
can have the same timestamp. Measured under Uvicorn, a cached 1 KB file takes
about a third of the CPU time.

#### Compressing cached files

With the [`compression`](middlewares.md#compression) middleware, cached files are also sent
compressed, which static files otherwise are not:

- Each file is compressed once per algorithm, in a worker thread, and the result is
  kept in the cache. It counts against `max_bytes` and goes when the file changes.
- Since it is sent often, the level is at least 9 for `zstd` and 8 for `br`. That takes
  about 5 ms for 200 KB. A higher `zstd_level` or `br_level` of yours is used instead.
- A file that shrinks by less than 5 % is remembered and sent as it is.
- If `max_bytes` is too small for your files and their compressed forms, most answers are
  sent uncompressed rather than compressed again for every request.
- The compressed response has a weak `ETag` and no `Accept-Ranges`. A `Range` request
  still gets a part of the uncompressed file.

A file that is not in the cache (too large, or changed within the last three seconds) is
sent uncompressed. Files with a [`precompressed`](#fingerprinted-assets-spa-fallback-and-precompressed-files)
variant and those marked `Cache-Control: no-transform` are left alone.

### Startup checks

`for_root` validates what it can while the modules are declared. With
`check_dir=True` a directory that does not exist raises `StartupError`
(`detail={"reason": "static_dir_missing", "directory": ...}`) instead of
answering `404` to every request in production; so does an `spa_fallback` that
is not a file in it (`"static_fallback_missing"`). The default `check_dir="warn"`
logs the same finding as a warning; `False` skips it. An `immutable` pattern that
is not a regular expression, an `index` with a path in it, an unknown
`precompressed` encoding or a bad `check_dir` raise `StartupError` with
`detail={"reason": "invalid_static_option", "option": ...}`. With
`dotfiles="allow"` a warning names the dotfiles found at the top of the
directory.

Uploading files into a directory like this is the other half of the story: see
[File Uploads](file-uploads.md); generating a download response from a handler
is [File Responses & XML](file-responses.md).

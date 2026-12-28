# Built-in Middlewares

> CORS, rate limits, compression, security headers and the other middlewares a web service
> needs in production, in `lauren.middlewares`.

| Factory | What it does |
|---|---|
| [`cors`](#cors) | Allows origins by name or pattern, with or without credentials |
| [`rate_limit`](#rate-limiting) | Token bucket per client or your own key, in memory or shared in Redis |
| [`concurrency_limit`](#concurrency-limit) | Bounds how many requests run at once; queues a few, refuses the rest with a `503` |
| [`compression`](#compression) | Compresses responses and streams with Zstandard, Brotli or gzip |
| [`gzip`](#gzip) | Compresses responses with gzip only; leaves streams alone |
| [`decompression`](#decompression) | Accepts compressed request bodies, safe against decompression bombs |
| [`security_headers`](#security-headers) | HSTS, `X-Frame-Options`, `Referrer-Policy` and more; your own CSP |
| [`request_id`](#request-id) | Creates or passes on `X-Request-ID` |
| [`trusted_hosts`](#trusted-hosts) | Rejects requests for hosts that are not yours |
| [`request_log`](#request-log) | One JSON line per request |
| [`https_redirect`](#https-redirect) | HTTP to HTTPS, also behind a proxy you trust |
| [`body_size_limit`](#body-size-limit) | `413` for large bodies, also chunked ones |
| [`timeout`](#timeout) | Cancels slow requests with a `504` |

They come with `pip install lauren`; only the Redis store for
rate limits, Brotli, and Zstandard before Python 3.14 need an extra. An
application that does not import `lauren.middlewares` does not load it. Dangerous combinations of
options are errors when you create the middleware, before the application starts.

---

## Add middlewares

A lowercase name such as `cors` is a factory: call it with your options, and pass the class it
returns to Lauren.

<!-- docs-contract: run -->
```python
from lauren import LaurenFactory, controller, get, module
from lauren.middlewares import cors, rate_limit, request_id, security_headers


@controller("/status")
class StatusController:
    @get("/")
    async def status(self) -> dict:
        return {"status": "ok"}


@module(controllers=[StatusController])
class AppModule:
    pass


app = LaurenFactory.create(
    AppModule,
    global_middlewares=[
        request_id(),
        security_headers(),
        cors(allow_origins=["https://app.example.com"], allow_credentials=True),
        rate_limit(per_minute=100),
    ],
)
```

Global middlewares see every HTTP request, also those without a matching route. For one
controller or route, use `@use_middlewares`:

<!-- docs-contract: run -->
```python
from lauren import use_middlewares


@use_middlewares(rate_limit(per_second=2, capacity=10))
@controller("/reports")
class ReportsController:
    @get("/")
    async def report(self) -> dict:
        return {"rows": []}
```

Each middleware also has a class with the default options, such as `RequestIdMiddleware`. To write
your own, see [Custom Middleware](custom-middleware.md).

## Choose the order

The first middleware in the list is the outermost: it sees the request first and the response
last. This order works for most applications:

<!-- docs-contract: run -->
```python
from lauren.middlewares import (
    body_size_limit,
    concurrency_limit,
    gzip,
    https_redirect,
    request_log,
    timeout,
    trusted_hosts,
)

global_middlewares = [
    request_id(),  # first, so everything after it can use the ID
    request_log(),  # sees the final status and duration, also of rejected requests
    security_headers(),  # on every response, also on errors
    trusted_hosts(allowed_hosts=["api.example.com"]),
    https_redirect(),
    cors(allow_origins=["https://app.example.com"]),  # outside rate_limit: browsers can read a 429
    rate_limit(per_minute=100),
    concurrency_limit(max_in_flight=200, exempt_paths=["/health"]),  # after the cheap refusals
    body_size_limit(max_bytes=1_000_000),
    gzip(),
    timeout(seconds=30),
]
```

When a middleware answers itself, for example with a `429`, those inside it do not run, and
those outside it still see the response.

!!! warning "Mounted apps have their own list"
    Global middlewares do not run for `app.mount(...)` or `mounts=`. `trusted_hosts`, `rate_limit` and `cors`
    protect a mounted app only if you pass them to that app too, see
    [Your global middlewares do not run for a mount](proxy-and-static-files.md#your-global-middlewares-do-not-run-for-a-mount).

## Behind a reverse proxy

Behind a proxy or load balancer, every request comes from the proxy's address over plain HTTP.
Tell Lauren which proxies to trust. It then works out the real client address, scheme and host,
and these middlewares use them:

<!-- docs-contract: run -->
```python
from lauren.urls import ProxyConfig

app = LaurenFactory.create(
    AppModule,
    global_middlewares=global_middlewares,
    proxy=ProxyConfig(trusted=["10.0.0.0/8"]),
)
```

Without it, all clients share one rate limit and `https_redirect` causes a redirect loop.

## Which one: middleware or framework option?

Some of these overlap with options of the framework itself. They work together, but you rarely
need both.

| You want | Use |
|---|---|
| A time limit for handlers | `timeout=` on the route or `default_timeout=` ([Request Deadlines](request-deadlines.md)). The `timeout` middleware when it must also cover global middlewares |
| A body limit | `max_body_size=` on the factory or route. `body_size_limit` for a ceiling that routes cannot raise |
| A request ID in logs and traces only | Nothing: every request has `current_context().request_id` |
| The ID on the response | `ObservabilityConfig(echo_request_id=True)`, or `request_id()` for `request.state.request_id`, another header or a wider inbound syntax. With both, there is one ID and one header |
| The client's address, scheme and host behind a proxy | [`ProxyConfig`](urls-and-proxies.md). The middlewares use what it resolves and never read forwarded headers of strangers |
| One log line per request | `request_log()` for Python's `logging`, [`request_logging()`](logging-pipeline.md#request-logging) for the logging pipeline, or a [`RequestFinished`](observability.md) listener for metrics. One of them |
| CORS on a WebSocket | Browsers do not apply CORS there: check `Origin` in `@on_connect` or a guard |

## Error responses

A middleware that refuses a request answers in the application's `error_format`: the
`{"error": {...}}` envelope, or `application/problem+json` with `error_format="rfc9457"`. The
codes are `rate_limited` (429), `overloaded` (503), `untrusted_host` (400), `request_body_too_large` (413),
`invalid_compressed_body` (400), `unsupported_content_encoding` (415) and `request_timeout` (504). Exception
handlers do not see these responses.

## Limits of a middleware

- Lauren runs middlewares for HTTP requests only, not for WebSocket connections.
- An exception that leaves a middleware is turned into a response outside all of them. That
  response has no CORS or security headers. Exceptions from handlers are not affected.

---

## CORS

Browsers block scripts on one origin from reading responses of another. `cors` lists the
origins that may.

<!-- docs-contract: run -->
```python
from lauren.middlewares import cors

cors(
    allow_origins=["https://app.example.com"],
    allow_credentials=True,  # cookies and Authorization
    allow_headers=["authorization", "content-type"],
    expose_headers=["x-request-id"],
)
```

For many subdomains, use a pattern. It must match the whole origin:

<!-- docs-contract: run -->
```python
cors(allow_origin_regex=r"https://[a-z0-9-]+\.example\.com")
```

`cors()` without options allows every origin, without credentials. Use it for public APIs only.

**Good to know**

- `allow_credentials=True` with `allow_origins=["*"]` is an error: any website could then act as
  your user.
- `allow_headers=["*"]` does not cover `Authorization`. Browsers want that one by name.
- Preflight requests are answered with a `204` and never reach your handlers, so you do not need
  `@options` routes.
- CORS decides who may *read* a response. A simple cross-origin `POST` still runs, so it does not
  replace CSRF protection.
- Responses get `Vary: Origin` when they depend on the origin, so caches keep them apart.

All options: [`cors`](../reference/middlewares.md#lauren.middlewares.cors).

## Rate limiting

Each client has a bucket of tokens. A request takes one, and the bucket refills at a constant
rate. When it is empty, the client gets a `429` with a `Retry-After` header.

<!-- docs-contract: run -->
```python
from lauren.middlewares import client_ip_key, rate_limit

rate_limit(per_minute=60)
```

`capacity` sets how many requests may come at once. This allows bursts of 50, and 10 requests per
second over time, for each signed-in user:

<!-- docs-contract: run -->
```python
rate_limit(
    per_second=10,
    capacity=50,
    key=lambda request: request.state.get("user_id") or client_ip_key(request),
    exempt=lambda request: request.path == "/health",
)
```

### Who is a client?

By default the client's address. An IPv6 client can use any address in its /64 network, so the
whole network shares one bucket.

Behind a reverse proxy, configure
[`ProxyConfig`](#behind-a-reverse-proxy). Otherwise everybody shares the
proxy's bucket. The middleware does not read `X-Forwarded-For` itself, because clients can write
anything into it. For the same reason, do not use a header as `key` unless you verified it.

### More than one worker

`InMemoryRateLimitStore`, the default, belongs to one process: with four workers, a client gets
four times the limit. `RedisRateLimitStore` shares the buckets. It needs Redis 5 or
later and `pip install "lauren[redis]"`.

<!-- docs-contract: fragment -->
```python
from lauren.middlewares import RedisRateLimitStore

store = RedisRateLimitStore.from_url("redis://localhost:6379/0", socket_timeout=0.5)

rate_limit(per_minute=60, store=store, fail_open=True)
```

- Set a `socket_timeout`: every request waits for Redis. It also limits the wait for a free connection when
  all `max_connections` (50 by default) are in use.
- When Redis is down, requests fail with a `500`. With `fail_open=True` they go through
  without a limit, and a warning is logged.
- Call `await store.aclose()` when the application stops. To use your own client, pass it to
  `RedisRateLimitStore(client)`.
- Limits with a different rate or capacity never share a bucket. For two *equal* limits in one
  store, give each a `name`.

You can also write a store. Implement
[`RateLimitStore`](../reference/middlewares.md#lauren.middlewares.RateLimitStore), whose one method must be
atomic.

### Memory

The in-memory store drops buckets that have been full and unused for an hour, and never holds
more than 100,000. Both numbers are options of `InMemoryRateLimitStore`.

All options: [`rate_limit`](../reference/middlewares.md#lauren.middlewares.rate_limit).

## Concurrency limit

Past its capacity, an application makes every request slower until none is answered in time.
`concurrency_limit` runs a fixed number of requests at once, lets a few wait in line, and refuses
the others immediately with a `503` and a `Retry-After` header.

<!-- docs-contract: run -->
```python
from lauren.middlewares import concurrency_limit

concurrency_limit(
    max_in_flight=100,
    max_queue=50,  # waiting requests, first come first served
    queue_timeout=0.5,  # seconds in line before the 503
    exempt_paths=["/health"],  # a busy application is not a dead one
)
```

A request holds its slot until its response is over: the last byte was sent, or the client left.
Background tasks run after that and hold no slot.

### Choose the numbers

- `max_in_flight`: measure how many requests your application handles at once before latency
  climbs. Handlers that wait for a database need no more slots than its pool has connections.
- `max_queue` and `queue_timeout` absorb short bursts. A long queue only delays the refusal.
  `max_queue` equals `max_in_flight` by default, and `queue_timeout` is one second.

### Streams

A stream or server-sent events response holds its slot for as long as it is open. Give such routes
a limit of their own and exempt them from the general one:

<!-- docs-contract: run -->
```python
general = concurrency_limit(max_in_flight=100, exempt_paths=["/health", "/events"])


@use_middlewares(concurrency_limit(max_in_flight=1_000, max_queue=0))
@controller("/events")
class EventsController: ...
```

### Share it fairly

With `key`, every key has slots and a queue of its own. Add a limit without `key` for the total:

<!-- docs-contract: run -->
```python
global_middlewares = [
    concurrency_limit(max_in_flight=20, key=lambda request: request.state.get("tenant")),
    concurrency_limit(max_in_flight=100),
]
```

**Good to know**

- **The limit belongs to one process.** Four workers run up to four times `max_in_flight`. There
  is no shared store: what a limit protects, such as the event loop, belongs to the process too.
- One class is one limit in an application, wherever you use it. Call the factory again for a
  separate limit. Do not put the same class twice around one route: each request would need two
  slots.
- A request whose client leaves while it waits gives up its place, once its body has arrived.
- When the client leaves while the handler runs, the slot stays taken until the handler ends. Use
  [`on_disconnect="cancel"`](request-deadlines.md) to end it sooner.
- A `def` handler that passed its deadline still runs in its thread, but its slot is free as soon
  as the `504` was sent.
- Use [`rate_limit`](#rate-limiting) to limit one client over time; use both together if you need
  both.

All options: [`concurrency_limit`](../reference/middlewares.md#lauren.middlewares.concurrency_limit).

## Compression

Compresses text, JSON, JavaScript, XML and SVG responses of 500 bytes or more with Zstandard,
Brotli or gzip. The client's `Accept-Encoding` decides which one.

<!-- docs-contract: run -->
```python
from lauren.middlewares import compression

compression(minimum_size=1024)
```

gzip always works. The others need a library:

| Algorithm | Install |
|---|---|
| `zstd` | nothing from Python 3.14 on; before that, `pip install "lauren[zstd]"` |
| `br` | `pip install "lauren[brotli]"` |

By default the middleware offers every algorithm whose library is installed, in the order `zstd`,
`br`, `gzip`. When a client accepts several equally, as browsers do, the first one wins. Choose
your own list and order with `algorithms`. If you name one whose library is missing, creating the
middleware raises an error that says what to install:

```python
compression(algorithms=["br", "gzip"], br_level=4)
```

A 100 KB JSON list of records at the default levels, measured with Python 3.13 on a cloud VM
(AMD EPYC):

| Algorithm | Level | Size | Time |
|---|---|---|---|
| `zstd` | 3 | 25.2 KB | 0.17 ms |
| `br` | 5 | 24.8 KB | 1.3 ms |
| `gzip` | 6 | 25.2 KB | 2.0 ms |

Your bodies will give other numbers, so measure with them before you change a level. Bodies of
128 KB or more are compressed in a thread, so they do not block other requests. At the slowest
levels (`br_level` from 9, `zstd_level` from 13) that starts at 4 KB.

**Good to know**

- **Streams are compressed chunk by chunk.** The client can read each chunk as soon as you send it.
  Many tiny chunks compress badly, so join them if you can. `minimum_size` does not apply to a
  stream, unless you set its `Content-Length`.
- **Server-sent events are not compressed.** Every open connection would keep a compressor in
  memory, between 75 KB (gzip) and 800 KB (Zstandard). To compress them anyway, add
  `"text/event-stream"` to `compressible_types`.
- **Files are not compressed**, unless they are in a
  [`StaticFileCache`](proxy-and-static-files.md#compressing-cached-files): `Response.file` and
  other static files keep byte ranges. For those,
  [`precompressed=`](proxy-and-static-files.md) serves files compressed at build time.
- **ETags become weak.** `If-None-Match` still works. `If-Match` needs a strong tag, so send
  `Cache-Control: no-transform` on resources where clients use it. Such responses are not
  compressed.
- **Secrets.** When a response contains both a secret and text an attacker chose, its compressed
  size can reveal the secret (the BREACH attack). Keep them apart, or send `no-transform`.
- **Use it instead of `gzip`, not with it.** With both, the inner one compresses and the outer one
  does nothing.

All options: [`compression`](../reference/middlewares.md#lauren.middlewares.compression).

## GZip

Compresses text, JSON, JavaScript, XML and SVG responses of 500 bytes or more, for clients that
accept it. [`compression`](#compression) does the same with better algorithms, and also compresses
streams.

<!-- docs-contract: run -->
```python
from lauren.middlewares import gzip

gzip(minimum_size=1024, compresslevel=5)
```

**Good to know**

- **Streams are not compressed**: `Response.stream`, server-sent events and `Response.file`.
- **ETags become weak.** `If-None-Match` still works. `If-Match` needs a strong tag, so send
  `Cache-Control: no-transform` on resources where clients use it. Such responses are not
  compressed.
- **Secrets.** When a response contains both a secret and text an attacker chose, its compressed
  size can reveal the secret (the BREACH attack). Keep them apart, or send `no-transform`.

All options: [`gzip`](../reference/middlewares.md#lauren.middlewares.gzip).

## Decompression

Accepts request bodies that the client compressed, as telemetry exporters and bulk imports do.
Without it, handlers get the compressed bytes.

<!-- docs-contract: run -->
```python
from lauren.middlewares import decompression

decompression()
```

It decodes `gzip` (also as `x-gzip`), `br` and `zstd`, and two of them on top of each other. The
[same libraries](#compression) as for `compression` are needed, and `algorithms` narrows the list.
The body is decoded while your handler reads it, so buffered bodies, streams and multipart uploads
all work. Your handler sees the headers of a normal request, without `Content-Encoding` and
`Content-Length`.

### Which limit counts which bytes

A few kilobytes can expand to gigabytes. Decoding therefore stops as soon as the output reaches the
limit, and the client gets a `413`.

| Limit | Counts |
|---|---|
| `max_body_size` of the application or route | Decompressed bytes |
| `decompression(max_bytes=...)` | Decompressed bytes. Not set: `max_body_size` |
| `body_size_limit`, before `decompression` in the list | Compressed bytes |
| `body_size_limit`, after it | Decompressed bytes |

The smallest one wins. To allow larger bodies, raise `max_body_size`; `max_bytes` cannot do that.
The exception is a typed [`Stream`](typed-streaming.md) body, to which `max_body_size` does not
apply. There, `max_bytes` alone decides.

The compressed body may have twice the limit plus 64 KiB, as data that decodes to nothing costs
time too.

### Refused requests

| Status | Code | When |
|---|---|---|
| `415` | `unsupported_content_encoding` | Another coding, or more than two. `Accept-Encoding` lists the supported ones |
| `400` | `invalid_compressed_body` | Corrupt or truncated data, or a Zstandard window above 8 MiB |
| `413` | `request_body_too_large` | A limit was exceeded |

**Good to know**

- **A handler that reads a stream has already seen the first bytes** when a `400` or `413` occurs.
  Do not keep a partial result.
- **Signatures of the raw body.** A middleware that checks one must come before `decompression` in
  the list. Reading the body there applies `max_body_size` to the compressed bytes too. The guard
  for [signed webhooks](signed-webhooks.md) runs after it and checks the decompressed bytes.
- Large bodies are decoded in a thread, so they do not block other requests.

All options: [`decompression`](../reference/middlewares.md#lauren.middlewares.decompression).

## Security headers

Sends headers that turn on browser protections.

<!-- docs-contract: run -->
```python
from lauren.middlewares import security_headers

security_headers()
```

| Option | Header | Default |
|---|---|---|
| `hsts` | `Strict-Transport-Security` | `max-age=31536000; includeSubDomains` |
| `content_type_options` | `X-Content-Type-Options` | `nosniff` |
| `frame_options` | `X-Frame-Options` | `DENY` |
| `referrer_policy` | `Referrer-Policy` | `strict-origin-when-cross-origin` |
| `permissions_policy` | `Permissions-Policy` | `camera=(), microphone=(), geolocation=()` |
| `coop` | `Cross-Origin-Opener-Policy` | `same-origin` |
| `corp` | `Cross-Origin-Resource-Policy` | `same-origin` |
| `csp` | `Content-Security-Policy` | not sent |

Pass a string to change a header and `None` to leave it out. `extra` adds others. There is no
default for `csp`, because a good policy depends on your pages:

<!-- docs-contract: run -->
```python
security_headers(
    csp="default-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'self'",
    frame_options="SAMEORIGIN",
    corp="cross-origin",  # other sites may embed your images
    extra={"X-Robots-Tag": "noindex"},
)
```

A header your handler sets itself is kept.

!!! warning
    The default HSTS value makes browsers refuse plain HTTP for your domain **and all its
    subdomains** for a year. Start with something like `hsts="max-age=300"` until you know that
    every subdomain supports HTTPS.

All options: [`security_headers`](../reference/middlewares.md#lauren.middlewares.security_headers).

## Request ID

Gives every request an ID, so you can find everything that belongs to it in your logs.

<!-- docs-contract: run -->
```python
from lauren import Request, controller, get
from lauren.middlewares import request_id

request_id()


@controller("/whoami")
class WhoAmI:
    @get("/")
    async def whoami(self, request: Request) -> dict:
        return {"request_id": request.state.request_id}
```

The ID is also in the `X-Request-ID` response header. If the request already has that header, its
ID is kept, so one ID can follow a request through several services. An ID that is longer than 200
characters or has unusual characters, such as spaces or quotes, is replaced.

A new ID is the framework's own (see
[Request Context & Observability](observability.md)), so
`ObservabilityConfig(request_id_factory=...)` also decides what it looks like. Whatever ID
this middleware settles on becomes `current_context().request_id`: the response, your logs
and the framework's log lines name the same one.

At the edge, where clients could send misleading IDs, always create a new one:

<!-- docs-contract: run -->
```python
request_id(trust_inbound=False)
```

An inner `request_id()` or `request_logging()` keeps the ID the outer one chose. It never
goes back to the header that the outer one refused.

All options: [`request_id`](../reference/middlewares.md#lauren.middlewares.request_id).

## Trusted hosts

Answers `400` when the `Host` header names a host that is not yours. Otherwise an attacker can put
their own host into links your application builds, such as password resets, or into your cache.

<!-- docs-contract: run -->
```python
from lauren.middlewares import trusted_hosts

trusted_hosts(allowed_hosts=["example.com", "*.example.com"])
```

- `"*.example.com"` matches every subdomain, but not `example.com` itself.
- Write hosts without a port. Any port is accepted.
- `www_redirect=True` redirects `www.example.com` to `example.com`.
- With [`ProxyConfig(trust_host=True)`](urls-and-proxies.md#trusted-reverse-proxies), the host your
  proxy forwards is checked instead of `Host`.
- Health checks often use an IP address as host. Add it to the list if they get a `400`.
- WebSocket connections are not checked.

!!! warning "The default class provides no protection"
    `TrustedHostsMiddleware` cannot know your hosts. It is configured with `["*"]`, accepts all of
    them, and emits a warning. Use `trusted_hosts(allowed_hosts=[...])`.

All options: [`trusted_hosts`](../reference/middlewares.md#lauren.middlewares.trusted_hosts).

## Request log

Writes one line of JSON per request to the `lauren.access` logger.

<!-- docs-contract: run -->
```python
import logging

from lauren.middlewares import json_emit, request_log

logging.basicConfig(level=logging.INFO, format="%(message)s")

request_log()
```

```json
{"method": "GET", "path": "/users/7", "status": 200, "duration_ms": 3.1, "client": "203.0.113.7", "request_id": "5f0c...", "route": "/users/{id}"}
```

Python hides `INFO` messages until you configure logging, as `basicConfig` does here. To silence
the access log, raise the level of the `lauren.access` logger.

This logger is Python's `logging` and needs no other setup. If your application uses the
[logging pipeline](logging-pipeline.md), use
[`request_logging()`](logging-pipeline.md#request-logging) instead, so that request lines pass
through the same redaction and backends. Do not install both.

Add your own fields, or send the records somewhere else:

<!-- docs-contract: run -->
```python
records = []

request_log(
    emit=records.append,  # any function that takes a dict
    extra_extractor=lambda request, response, seconds: {
        "tenant": request.headers.get("x-tenant"),
    },
)

request_log(emit=json_emit(logger_name="myapp.access", level=logging.DEBUG))
```

**Good to know**

- The query string is not logged, because it can contain secrets.
- For a streamed response, `duration_ms` is the time until the first byte.
- A request that ends with an exception has `"error": true`, and a cancelled one has the status
  `499` and `"cancelled": true`. `extra_extractor` then gets `None` as the response.
- `emit` runs on the event loop. If it could be slow, use a
  [`QueueHandler`](https://docs.python.org/3/library/logging.handlers.html#queuehandler).

All options: [`request_log`](../reference/middlewares.md#lauren.middlewares.request_log).

## HTTPS redirect

Redirects `http://` requests to the same URL with `https://`.

<!-- docs-contract: run -->
```python
from lauren.middlewares import https_redirect

https_redirect(exempt_paths=["/health"])
```

The default status, 307, keeps the method and body. `permanent=True` sends a 301, which browsers
remember.

### Behind a proxy

When a proxy handles TLS, your application sees plain HTTP. The proxy reports the real scheme in
`X-Forwarded-Proto`, but clients can send that header too. So it only counts when it comes from a
proxy you named, and **without that, clients end up in a redirect loop**.

It is best to configure 
[`ProxyConfig`](#behind-a-reverse-proxy), which fixes the scheme for the whole
application. If you cannot, name the proxies here:

<!-- docs-contract: run -->
```python
https_redirect(trusted_proxies=["10.0.0.0/8"])
```

Combine it with [`security_headers`](#security-headers), which sends HSTS, so that browsers use
HTTPS from the start.

All options: [`https_redirect`](../reference/middlewares.md#lauren.middlewares.https_redirect).

## Body size limit

Answers `413` when a request body is too large.

<!-- docs-contract: run -->
```python
from lauren.middlewares import body_size_limit

body_size_limit(max_bytes=5_000_000)
```

A `Content-Length` above the limit is rejected at once. Otherwise the bytes are counted while your
handler reads them, so chunked uploads are limited too, and streaming handlers keep streaming.

**Good to know**

- `LaurenFactory.create(max_body_size=...)`, 1 MiB by default, always applies, and a route can
  override it with `max_body_size=`. The smaller limit wins, so raise that one too if you allow
  larger bodies. Prefer it for a plain limit; use this middleware for a ceiling no route can
  raise, or for a group of routes.
- `POST`, `PUT` and `PATCH` are checked. Change that with `methods_with_body`.
- A handler that reads a stream has already seen the first bytes when the limit is reached. Do not
  keep a partial result.

All options: [`body_size_limit`](../reference/middlewares.md#lauren.middlewares.body_size_limit).

## Timeout

Answers `504` when a request takes too long.

<!-- docs-contract: run -->
```python
from lauren.middlewares import timeout

timeout(seconds=10)
```

Your handler is cancelled at the `await` where it is waiting. Release resources in `finally`, and
protect work that must not stop halfway. Use
`request.shield()`:

<!-- docs-contract: run -->
```python
from lauren import Request, controller, post


@controller("/orders")
class OrdersController:
    @post("/")
    async def create(self, request: Request) -> dict:
        async with request.shield():
            ...  # charge the card and store the order
        return {"ok": True}
```

**Good to know**

- **Prefer the framework's deadline** for handlers: `@get(..., timeout=10)` or
  `LaurenFactory.create(default_timeout=10)`. It covers guards, extraction and the handler,
  answers on time when a sync (`def`) handler is still running in its thread, and tells your
  code how much time is left. See [Request Deadlines](request-deadlines.md).
- This middleware also covers the middlewares inside it. It waits for a `def` handler, so the
  `504` is sent only when that thread is done.
- Sending a stream is not limited, only the time until it starts.

All options: [`timeout`](../reference/middlewares.md#lauren.middlewares.timeout).

## See also

- [Middlewares reference](../reference/middlewares.md): every option
- [Custom Middleware](custom-middleware.md) and [Plugins](plugins.md)
- [URLs, Proxies & Signed Links](urls-and-proxies.md)

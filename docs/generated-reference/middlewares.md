# Middlewares

CORS, rate limits, compression, security headers and the other built-in middlewares.

## Factories

### `cors`

Cross-Origin Resource Sharing (CORS) middleware.

Preflights (``OPTIONS`` with ``Origin`` and ``Access-Control-Request-Method``) from an
allowed origin are answered directly with a ``204``. Every other request continues down
the chain, and the response gets the CORS headers when the origin is allowed.

An origin that is not allowed gets no CORS headers, so the browser hides the response.
CORS is not access control: the request itself still runs.

### `rate_limit`

Token-bucket rate-limiting middleware.

Each key (by default the client's address) has a bucket of ``capacity`` tokens that
refills at a constant rate. A request takes one token; with an empty bucket the
middleware answers ``429 Too Many Requests`` with a ``Retry-After`` header.

Response headers:

* ``X-RateLimit-Limit``: the bucket capacity.
* ``X-RateLimit-Remaining``: whole tokens left after this request.
* ``X-RateLimit-Reset``: seconds until the bucket is full again; on a ``429``, seconds
  until the next request can succeed.

The client address is ``request.client``. Behind a reverse proxy, configure
``LaurenFactory.create(..., proxy=ProxyConfig(trusted=[...]))``; otherwise every client
shares the proxy's bucket. Forwarding headers are never read here, because a client can
write anything into them.

### `concurrency_limit`

Concurrency-limit middleware: bounded queueing and load shedding.

At most ``max_in_flight`` requests run at the same time. The next ``max_queue`` wait in
line, first come first served, for up to ``queue_timeout`` seconds. Every other request is
answered at once with ``503 Service Unavailable`` and ``Retry-After``, so an overloaded
application keeps serving what it can instead of making everybody wait.

* **A slot is held until the request is over**: the last byte of the response was sent,
  also for a stream or server-sent events, or the client left. Background tasks run after
  that and hold no slot.
* **Per process.** Every worker process has its own slots and queue, so ``N`` workers run
  up to ``N`` times ``max_in_flight`` requests.
* **A client that leaves while it waits** gives up its place, once its request body has
  arrived.

### `compression`

Response compression middleware with Zstandard, Brotli and gzip.

The coding is negotiated from ``Accept-Encoding``: the highest weight wins, and your order
of preference decides between equal ones. A response is compressed when its media type is
compressible and it has at least ``minimum_size`` bytes.

A stream is compressed chunk by chunk. Each chunk is flushed, so the client can decode it
as soon as it is sent, and the body is never collected. The size of a stream is not known
beforehand: ``minimum_size`` only counts when the stream declares a ``Content-Length``.

These responses are left alone:

* server-sent events, unless ``compressible_types`` names ``text/event-stream``. Such a
  connection stays open for a long time, and each one would keep a compressor in memory
  (about 75 KB for gzip, 500 KB for Brotli and 800 KB for Zstandard) to save a few bytes
  per event;
* files (``Response.file``, static files): they keep their byte ranges, strong ``ETag`` and
  ``sendfile``. ``StaticFilesModule`` serves precompressed files. The exception are files in a
  :class:`~lauren.static_files.StaticFileCache`: they are compressed once per coding, and the
  result is kept in that cache. A ``Range`` request still gets uncompressed bytes;
* responses that already have a ``Content-Encoding``;
* partial content (``206``) and anything else without a full body. The answer to a ``HEAD``
  has the headers of the compressed ``GET``, without a ``Content-Length``;
* responses marked ``Cache-Control: no-transform`` or carrying a body digest.

A compressed response is a different representation, so a strong ``ETag`` becomes a weak
one and ``Accept-Ranges`` is removed. ``If-None-Match`` keeps working. ``If-Match`` needs
a strong tag: send ``Cache-Control: no-transform`` on resources that rely on it.

Compressing a secret together with attacker-chosen input in one response can leak the
secret through its length (BREACH). Do not echo request data next to one.

### `gzip`

GZip response compression middleware.

A buffered response is compressed when its media type is compressible, it has at least
``minimum_size`` bytes and the client accepts ``gzip``.

These responses are never touched:

* streams (``Response.stream``, SSE, ``Response.file``): compressing them here would
  buffer the whole body. Use ``compression``, which can compress streams;
* responses that already have a ``Content-Encoding``;
* partial content (``206``) and anything else without a full body;
* responses marked ``Cache-Control: no-transform`` or carrying a body digest.

A compressed response is a different representation, so a strong ``ETag`` becomes a weak
one and ``Accept-Ranges`` is removed. ``If-None-Match`` keeps working. ``If-Match`` needs
a strong tag: send ``Cache-Control: no-transform`` on resources that rely on it.

Compressing a secret together with attacker-chosen input in one response can leak the
secret through its length (BREACH). Do not echo request data next to one.

### `decompression`

Request decompression middleware for gzip, Brotli and Zstandard.

A request whose ``Content-Encoding`` names a supported coding is decoded while the
application reads it: ``body()``, ``stream()``, ``ByteStream``, multipart uploads and typed
streams all get the decoded bytes. Nothing is decoded when nothing is read. The application
sees neither ``Content-Encoding`` nor the compressed ``Content-Length``. As the decoded
length is not known, the request says ``Transfer-Encoding: chunked`` instead.

**Decompression bombs.** The decoders hand out their output in pieces and stop at the
limit, so a small body never expands to more than the limit plus one piece. Three more
limits bound the work and memory of a hostile body:

* the compressed body, and what is between two stacked codings, may have twice the limit
  plus 64 KiB. Such a body can carry any amount of data that decodes to nothing;
* a Zstandard window may have 8 MiB, the most RFC 9659 allows for this coding. Without
  this, a few bytes could reserve 128 MiB. Brotli and gzip windows are at most 16 MiB and
  32 KiB by design;
* at most two codings may be stacked.

There is no limit on the ratio: repetitive data reaches a high one honestly, and the
absolute limit already bounds the damage.

**Which limit counts what.** ``max_bytes`` and Lauren's ``max_body_size`` count
*decompressed* bytes. ``body_size_limit`` counts what it sees: *compressed* bytes outside
this middleware (earlier in the list), *decompressed* ones inside it.

**Errors**, in the app's ``error_format``: ``415`` with ``Accept-Encoding`` for a coding that
is not supported, ``400`` for corrupt or truncated data, ``413`` above a limit. A handler
that streams may have received a part of the body before a ``400`` or ``413``.

### `security_headers`

Security-headers middleware.

Adds the standard OWASP-recommended response headers that protect
browsers against a range of attacks (clickjacking, MIME sniffing,
mixed content, info leakage via the ``Referer`` header, untrusted
resources via CSP, etc.).

Each header can be customised or disabled (set to ``None``) — but the
defaults are deliberately strict so the middleware delivers value out
of the box on a fresh app without any tuning.

Defaults
--------

* ``Strict-Transport-Security: max-age=31536000; includeSubDomains``
* ``X-Content-Type-Options: nosniff``
* ``X-Frame-Options: DENY``
* ``Referrer-Policy: strict-origin-when-cross-origin``
* ``Permissions-Policy: camera=(), microphone=(), geolocation=()``
* ``Cross-Origin-Opener-Policy: same-origin``
* ``Cross-Origin-Resource-Policy: same-origin``
* (CSP is **not** set by default — apps tend to need a custom policy.)

Pass ``hsts=None`` (etc.) to disable any individual header. Pass a
custom string to override.

### `request_id`

Request-ID propagation middleware.

* A well-formed ID in the incoming request is kept, so it follows a request across
  services. Anything else is replaced: the value ends up in logs and in the response.
* Without one, the framework's own request ID is used (a fresh UUIDv4 hex, unless
  ``ObservabilityConfig(request_id_factory=...)`` says otherwise).
* The ID is stored on ``request.state``, added to the response, and becomes
  ``current_context().request_id``, so logs, traces and the response name the same one.

``ObservabilityConfig(echo_request_id=True)`` alone also returns an ID. Use this
middleware for the state attribute, another header name or the wider inbound syntax.

### `trusted_hosts`

Trusted-hosts middleware.

Rejects requests whose host is not in an allow-list. That stops Host header attacks:
cache poisoning, poisoned password-reset links, requests for another virtual host.

The allow-list accepts:

* exact hosts: ``"example.com"`` (any port);
* subdomains at any depth: ``"*.example.com"``, which does **not** match
  ``"example.com"`` itself;
* ``"*"``: every host. This turns the check off, and warns.

Matching ignores case, the port and a trailing dot. When a proxy trusted through
``ProxyConfig`` forwards a host, that one is checked, because it is what
``request.host`` and generated URLs use.

Lauren runs middlewares for HTTP only: WebSocket handshakes are not checked.

### `request_log`

Structured request-log (access-log) middleware.

Emits one record per request. By default it is a JSON line at ``INFO`` on the
``lauren.access`` logger; Python shows ``INFO`` records only once logging is configured
(for example with ``logging.basicConfig(level=logging.INFO)``).

Default fields: ``method``, ``path`` (without the query string, which may hold secrets),
``status``, ``duration_ms``, ``client``, ``request_id`` and ``route`` (the template, such
as ``/users/{id}``).

The record is written when the response is ready to be sent, so for a stream
``duration_ms`` does not include the body.

### `https_redirect`

HTTPS-redirect middleware.

Redirects plain-HTTP requests to the same URL with the ``https://`` scheme.

Behind a TLS-terminating proxy the application only sees HTTP, so something has to say
which scheme the client used. ``X-Forwarded-Proto`` is client-controlled until a proxy
you trust writes it, so it is ignored unless you say which peers to believe:

* ``LaurenFactory.create(..., proxy=ProxyConfig(trusted=[...]))`` (recommended): Lauren
  resolves ``request.scheme`` for the whole application, and this middleware uses it;
* ``trusted_proxies=[...]`` here, for this middleware alone.

Without either, a proxied HTTPS request looks like HTTP and is redirected again and
again. A warning is logged the first time a request looks like that.

### `body_size_limit`

Request body-size limit middleware.

Two checks enforce the limit:

* a declared ``Content-Length`` above it is answered with ``413`` before a single body
  byte is read;
* the bytes that actually arrive are counted while the application reads them, so a
  chunked, HTTP/2 or otherwise undeclared body cannot get around the limit. Nothing is
  buffered: a streaming handler still streams, and a request whose body is never read
  costs nothing.

Lauren's own ``max_body_size`` (1 MiB unless configured) still applies: the smaller of the
two limits wins.

### `timeout`

Per-request timeout middleware.

If the rest of the chain has not produced a response in time, it is cancelled and the
client gets a ``504`` with a structured error envelope.

* **Streaming.** The clock stops when the handler returns its response; the body of a
  stream or an SSE response may take as long as it likes.
* **Cancellation.** The handler gets :class:`asyncio.CancelledError` at its current
  ``await``. Release resources in ``finally`` blocks, and put work that must not be
  interrupted inside ``async with request.shield():``.
* **Sync handlers.** A ``def`` handler runs in a thread, which cannot be cancelled: the
  ``504`` is only sent once the thread finishes. Use Lauren's own ``timeout=`` route
  option or ``default_timeout=`` for those; it answers on time and abandons the thread.

## Rate-limit keys and stores

### `client_ip_key`

```python
def client_ip_key(request: Request) -> str
```

The default rate-limit key: the client's address, or ``"anonymous"``.

An IPv6 client usually controls a whole /64 network, so all of its addresses share
one key. Call this from your own ``key`` function as the fallback for anonymous
requests.

### `RateLimitStore`

```python
class RateLimitStore
```

Pluggable storage backend.

``consume`` must be atomic: two concurrent calls may never both take the last token.

#### `RateLimitStore.consume`

```python
def consume(self, key: str, capacity: int, refill_per_second: float) -> tuple[bool, float, float]
```

Try to take one token from the bucket of ``key``.

Returns ``(allowed, remaining, reset_seconds)``. ``reset_seconds`` is the time
until the bucket is full again when the request is allowed, and the time until
one token is available when it is not.

### `InMemoryRateLimitStore`

```python
class InMemoryRateLimitStore(ttl_seconds: float = 3600.0, eviction_interval_seconds: float = 60.0, max_entries: int = 100000)
```

Process-local token-bucket store with bounded memory.

Every worker process has its own buckets, so ``N`` workers allow ``N`` times the
limit. Use :class:`~lauren.middlewares.RedisRateLimitStore` to share them.

Parameters
----------
ttl_seconds:
    A bucket idle for longer than this is dropped once it has refilled. A full
    bucket behaves exactly like an absent one, so this never resets a limit.
eviction_interval_seconds:
    How often, at most, a request pays for looking for such buckets.
max_entries:
    Hard cap on the number of buckets. When it is reached the least recently used
    one is dropped, whatever its state.

#### `InMemoryRateLimitStore.consume`

```python
def consume(self, key: str, capacity: int, refill_per_second: float) -> tuple[bool, float, float]
```

See :meth:`RateLimitStore.consume`.

### `RedisRateLimitStore`

```python
class RedisRateLimitStore(client: Any, key_prefix: str = 'rl:')
```

A :class:`~lauren.middlewares.RateLimitStore` on a ``redis.asyncio`` client.

Parameters
----------
client:
    A ``redis.asyncio.Redis`` instance (or a compatible one). You own it: configure
    its timeouts, and close it on shutdown.
key_prefix:
    Put in front of every key.

#### `RedisRateLimitStore.from_url`

```python
def from_url(cls, url: str, key_prefix: str = 'rl:', options: Any = {}) -> RedisRateLimitStore
```

Create the client too; ``options`` go to its connection pool and the connections.

With all ``max_connections`` (default: 50) in use, a request waits for a free one, for as
long as the ``socket_timeout``, or 20 seconds without one.

Raises :class:`ImportError` when the ``redis`` extra is not installed.

#### `RedisRateLimitStore.consume`

```python
def consume(self, key: str, capacity: int, refill_per_second: float) -> tuple[bool, float, float]
```

See :meth:`lauren.middlewares.RateLimitStore.consume`.

#### `RedisRateLimitStore.aclose`

```python
def aclose(self) -> None
```

Close the client.

## Helpers

### `json_emit`

```python
def json_emit(logger_name: str = 'lauren.access', level: int = logging.INFO) -> Callable[[dict[str, Any]], None]
```

Build an ``emit`` callable that logs each record as one line of JSON.

Values JSON cannot represent are converted with ``str()``.

### `LOOPBACK_PROXIES`

### `MiddlewareOptionError`

```python
class MiddlewareOptionError
```

A factory in ``lauren.middlewares`` received an invalid option; also a :class:`ValueError`.

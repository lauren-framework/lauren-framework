# Types

Core request/response types and state containers.

## Request & Response

### `Request`

```python
class Request(method: str, path: str, raw_query_string: bytes = b'', headers: Headers | None = None, path_params: dict[str, str] | None = None, client: ClientInfo | None = None, server: ServerInfo | None = None, receive: Callable[[], Awaitable[dict[str, Any]]] | None = None, app_state: AppState | None = None, max_body_size: int = 1048576, extensions: dict[str, Any] | None = None, scheme: str = 'http', root_path: str = '', authority: str | None = None, urls: Any = None)
```

Incoming HTTP request.

The request owns its ASGI scope and the ``receive`` callable required to
consume the body. State, route metadata, and app state are attached by the
runtime before the handler executes.

The URL model — ``scheme``, ``host``, ``port``, ``root_path``,
``base_url``, ``full_url`` and ``client`` — comes from the ASGI scope and
the ``Host`` header, or from a trusted proxy when the app is built with
``proxy=ProxyConfig(...)``. ``url_for`` / ``url_path_for`` /
``ws_url_for`` build URLs to the app's named routes.

Instances are **pooled and reused** by :class:`lauren._arena.RequestArena`:
``reset()`` clears the instance's entire ``__dict__`` between requests, so
an attribute set here (e.g. ``request.tenant_id = ...``) is visible only for
the lifetime of the current request and must never be relied upon to
persist. Copy anything you need to keep.

#### `Request.reset`

```python
def reset(self, method: str, path: str, raw_query_string: bytes, headers: Headers, client: ClientInfo, server: ServerInfo, receive: Callable[[], Awaitable[dict[str, Any]]], app_state: AppState, max_body_size: int, extensions: dict[str, Any] | None = None, scheme: str = 'http', root_path: str = '', authority: str | None = None, urls: Any = None) -> None
```

Re-initialise this :class:`Request` in place for reuse.

The :class:`lauren._arena.RequestArena` pools ``Request``
instances along with its container dicts. ``reset()`` lets the
dispatcher hand the same object to a new request without
re-running ``__init__`` — the saving is small per-call but
compounds measurably under load.

Every attribute set by ``__init__`` is re-set here. Per-request
caches (``_query_params``, ``_cookies``, ``_body``), ``_state`` and
the route metadata (``_matched_route`` etc.) go back to their
class-level defaults, so the previous request's data cannot leak
across the pool.

``Request`` is deliberately **not** slotted, so *all* state —
the canonical fields below and anything user code, middleware,
or an extension attached — lives in ``self.__dict__``. ``reset``
therefore clears the whole ``__dict__`` before re-populating the
canonical fields, which guarantees no attribute from the previous
request survives onto this one. This is a correctness invariant,
not hygiene: a leaked attribute would be observable on an
unrelated request served by the same pooled instance.

#### `Request.send_early_hints`

```python
def send_early_hints(self, links: Link = ()) -> None
```

Send a ``103 Early Hints`` response with these ``Link`` headers, before the final response.

The browser can then load the resources while the response is still being
prepared. May be called several times. Nothing happens when the server does not
support it, once the response has started, or when the client is gone::

    await request.send_early_hints(Link.preload("/static/app.css", as_="style"))

#### `Request.is_disconnected`

```python
def is_disconnected(self) -> bool
```

Has the client gone away? Never blocks and never consumes body bytes.

While the request body is incomplete this returns the current flag
without touching ``receive()`` — peeking then could swallow a body
chunk. Once the body is complete it asks the server (and starts no task).

#### `Request.wait_disconnected`

```python
def wait_disconnected(self) -> None
```

Wait until the client goes away.

Starts the request's disconnect watcher on first use; the watcher
begins reading only after the request body is complete. A handler that
declares a body it never reads is therefore not watched.

#### `Request.shield`

```python
def shield(self) -> Shield
```

A block that a client disconnect or an expired deadline cannot cancel.

Works as ``with`` and ``async with``; the cancellation takes effect at
the first ``await`` after the block.

#### `Request.body`

```python
def body(self) -> bytes
```

#### `Request.text`

```python
def text(self, encoding: str = 'utf-8') -> str
```

The body as text. Bytes that are not ``encoding`` raise the error :meth:`json` describes.

#### `Request.json`

```python
def json(self) -> Any
```

The body decoded from JSON, ``None`` when it is empty.

A body that is not JSON raises the error the extractors raise: a 422
:class:`~lauren.exceptions.ExtractorError`, or a :class:`~lauren.exceptions.BadRequestError`
with ``ContentConfig(malformed_body_status=400)``. It is also the error of the
decoder (``json.JSONDecodeError``, ``UnicodeDecodeError``), so either can be caught.

#### `Request.form`

```python
def form(self) -> dict[str, list[str]]
```

The fields of a URL-encoded body. One that is not UTF-8 raises the error :meth:`json` describes.

More than ``MultipartConfig.max_fields`` raise ``RequestBodyTooLarge`` (413).

#### `Request.multipart`

```python
def multipart(self) -> FormData
```

Parse a multipart body once into text/file values with bounded storage.

Share the form extraction cache. Uploaded files stay open through the
response and its background tasks, then the request closes them.

#### `Request.stream`

```python
def stream(self) -> AsyncIterator[bytes]
```

#### `Request.get_handler_class`

```python
def get_handler_class(self) -> type | None
```

#### `Request.get_route_handler_func`

```python
def get_route_handler_func(self) -> Callable[..., Any] | None
```

#### `Request.get_route_template`

```python
def get_route_template(self) -> str | None
```

#### `Request.get_matched_route`

```python
def get_matched_route(self) -> Any | None
```

### `Response`

```python
class Response(body: bytes | str | None = b'', status: int = 200, headers: Headers | MutableHeaders | None = None, media_type: str | None = None, stream: AsyncIterable[bytes] | None = None)
```

Immutable HTTP response value object.

Mutating methods (``with_*``) return a new instance. Bodies may be a
``bytes`` blob or an async iterable for streaming responses.

#### `Response.json`

```python
def json(cls, data: Any, status: int = 200, headers: Headers | None = None, encoder: Any = None) -> 'Response'
```

Build a JSON response.

When ``encoder`` is provided it must implement the
:class:`lauren.serialization.JSONEncoder` protocol — the
dispatcher passes in the app's active encoder so every
response uses the configured backend. When omitted (e.g.
tests that build responses directly, or pre-app call sites),
falls back to the process-wide default which starts as the
stdlib encoder and can be swapped via
:func:`lauren.serialization.set_active_encoder`.

#### `Response.text`

```python
def text(cls, data: str, status: int = 200, headers: Headers | None = None) -> 'Response'
```

#### `Response.html`

```python
def html(cls, data: str, status: int = 200, headers: Headers | None = None) -> 'Response'
```

#### `Response.bytes`

```python
def bytes(cls, data: bytes, status: int = 200, media_type: str = 'application/octet-stream', headers: Headers | None = None) -> 'Response'
```

#### `Response.empty`

```python
def empty(cls, status: int = 204) -> 'Response'
```

#### `Response.no_content`

```python
def no_content(cls) -> 'Response'
```

#### `Response.created`

```python
def created(cls, data: Any | None = None, location: str | None = None) -> 'Response'
```

#### `Response.accepted`

```python
def accepted(cls, data: Any | None = None) -> 'Response'
```

#### `Response.redirect`

```python
def redirect(cls, location: str, status: int = 307) -> 'Response'
```

Redirect to ``location``. Characters outside ASCII are percent-encoded as UTF-8, all others
are sent as written; a control character raises :class:`ValueError`.

#### `Response.stream`

```python
def stream(cls, iterable: AsyncIterable[bytes], status: int = 200, media_type: str = 'application/octet-stream', headers: Headers | None = None, on_shutdown: str | None = None) -> 'Response'
```

Stream the chunks of ``iterable``.

``on_shutdown`` says what happens when the app shuts down meanwhile:
``"finish"`` lets the stream run on (at most ``drain_timeout`` seconds),
``"end"`` closes the iterable and completes the body, for a stream that
never ends by itself. Default: what ``StreamShutdown(event_streams=)`` says
for ``text/event-stream``, else ``"finish"``. A body with a
``Content-Length`` always finishes.

#### `Response.file`

```python
def file(cls, path: str, media_type: str | None = None, filename: str | None = None, inline: bool = False, chunk_size: int = 262144, headers: 'Headers | None' = None, etag: Any = True, last_modified: bool = True, accept_ranges: bool = True, max_age: int | None = None) -> 'Response'
```

Stream a file from the filesystem asynchronously.

Reads in worker threads and takes one non-blocking
``stat`` so the event loop is never blocked, even for large files.
MIME type is auto-detected from the file extension when
``media_type`` is omitted. The response carries ``Content-Length``, a
stat-based ``ETag``, ``Last-Modified`` and ``Accept-Ranges: bytes``;
a conditional ``GET`` is answered ``304`` and a ``Range`` request
``206`` / ``416`` without the handler doing anything (RFC 9110).

:param path: Filesystem path to the file (``str`` or ``Path``).
:param media_type: Content-Type override.  Detected automatically
    from the extension when ``None`` (falls back to
    ``application/octet-stream`` for unknown extensions).
:param filename: Name sent in the ``Content-Disposition`` header.
    Defaults to the basename of ``path``. Any Unicode name works: a
    non-ASCII name gets an ASCII fallback plus an RFC 8187
    ``filename*`` parameter. A control character (such as a line
    break) and a lone surrogate become ``_``.
:param inline: When ``True`` the browser displays the file inline
    (``Content-Disposition: inline``).  When ``False`` (the default)
    the browser opens a Save-As dialog
    (``Content-Disposition: attachment``).
:param chunk_size: Bytes read at a time, and so held in memory per response.  Default is 256 KB.
:param headers: Extra response headers merged before the
    Content-Type and Content-Disposition headers are applied.
:param etag: ``True`` (default) for a strong stat-based ``ETag``
    (``"<mtime_ns>-<size>"``), ``"weak"`` for a weak one, ``False``
    for none, or a callable ``(path, stat_result) -> str`` (a content
    hash, say).
:param last_modified: Send ``Last-Modified`` from the file's mtime.
:param accept_ranges: Honour ``Range`` requests (``Accept-Ranges: bytes``).
:param max_age: Convenience for ``Cache-Control: max-age=<seconds>``.
:raises FileNotFoundError: When ``path`` does not point to an
    existing file.
:return: A :class:`~lauren.http_caching.FileResponse` ready to be
    returned from a handler.

Example — serve a generated PDF::

    @get("/report")
    async def report(self) -> Response:
        return await Response.file(
            "/tmp/report.pdf",
            filename="quarterly-report.pdf",
        )

Example — serve an image inline::

    @get("/logo")
    async def logo(self) -> Response:
        return await Response.file(
            "static/logo.png",
            inline=True,
        )

#### `Response.xml`

```python
def xml(cls, data: str, status: int = 200, headers: 'Headers | None' = None) -> 'Response'
```

Build an XML response with ``Content-Type: application/xml``.

:param data: Raw XML content as a string (encoded to UTF-8) or bytes.
:param status: HTTP status code (default 200).
:param headers: Optional extra headers.

Example::

    @get("/feed")
    async def atom_feed(self) -> Response:
        xml = "<feed>...</feed>"
        return Response.xml(xml)

#### `Response.sse`

```python
def sse(cls, iterable: AsyncIterable[str | dict[str, Any]], status: int = 200, encoder: Any = None) -> 'Response'
```

#### `Response.with_status`

```python
def with_status(self, status: int) -> 'Response'
```

#### `Response.with_header`

```python
def with_header(self, key: str, value: str) -> 'Response'
```

#### `Response.with_headers`

```python
def with_headers(self, mapping: Mapping[str, str]) -> 'Response'
```

#### `Response.without_header`

```python
def without_header(self, key: str) -> 'Response'
```

#### `Response.with_media_type`

```python
def with_media_type(self, media_type: str) -> 'Response'
```

#### `Response.with_body`

```python
def with_body(self, body: bytes | str) -> 'Response'
```

#### `Response.with_etag`

```python
def with_etag(self, tag: str, weak: bool = False) -> 'Response'
```

Set the ``ETag`` validator: ``with_etag("v42")`` sends ``"v42"``, ``weak=True`` sends ``W/"v42"``.

An already-quoted tag (``'"v42"'``, ``'W/"v42"'``) is kept as given. A
GET / HEAD carrying it is answered ``304`` when the client's
``If-None-Match`` still matches.

#### `Response.with_last_modified`

```python
def with_last_modified(self, when: 'datetime | int | float') -> 'Response'
```

Set ``Last-Modified`` from a ``datetime`` (naive means UTC) or POSIX timestamp.

#### `Response.with_cache_control`

```python
def with_cache_control(self, directives: Any = {}) -> 'Response'
```

Set ``Cache-Control`` from directive keywords, replacing any earlier value.

``max_age`` / ``s_maxage`` / ``stale_while_revalidate`` /
``stale_if_error`` take seconds (or a ``timedelta``); ``public``,
``private``, ``no_cache``, ``no_store``, ``must_revalidate``,
``proxy_revalidate``, ``immutable`` and ``no_transform`` take
``True``. Contradictions (``public`` with ``private``, ``no_store``
with ``max_age``) raise :class:`ValueError`.

#### `Response.with_vary`

```python
def with_vary(self, names: str = ()) -> 'Response'
```

Add header names to ``Vary``: merged with the existing value, case-insensitively, without repeats.

#### `Response.with_cookie`

```python
def with_cookie(self, key: str, value: str, max_age: int | None = None, path: str = '/', domain: str | None = None, secure: bool = False, http_only: bool = False, same_site: str | None = None) -> 'Response'
```

Return a copy that also sets the cookie ``key``.

``value`` is sent as written. Raises ``ValueError`` for input that would
change the cookie's meaning: a ``;`` in the value, path or domain, a
``=``, ``;`` or whitespace in the name, an empty name, a ``max_age`` that
is not a whole number, or an unknown ``same_site``. Percent-encode a
value that can contain ``;``.

#### `Response.delete_cookie`

```python
def delete_cookie(self, key: str, path: str = '/') -> 'Response'
```

### `Headers`

```python
class Headers(items: list[tuple[str, str]] | None = None)
```

Case-insensitive, ordered, multi-value header container.

The primary lookup returns the first value for simplicity; use
:meth:`getall` to retrieve every value for a header name.

#### `Headers.get`

```python
def get(self, key: str, default: Any = None) -> Any
```

#### `Headers.getall`

```python
def getall(self, key: str) -> list[str]
```

#### `Headers.raw`

```python
def raw(self) -> list[tuple[str, str]]
```

#### `Headers.mutable_copy`

```python
def mutable_copy(self) -> 'MutableHeaders'
```

### `MutableHeaders`

```python
class MutableHeaders(items: list[tuple[str, str]] | None = None)
```

Mutable variant used when building responses.

A :class:`Response` keeps its headers in one, so this is where they are
checked: a name that is not a token, and a value with a control character
(such as CR, LF or NUL) or a character outside latin-1, raise :class:`ValueError`.

#### `MutableHeaders.set`

```python
def set(self, key: str, value: str) -> None
```

#### `MutableHeaders.append`

```python
def append(self, key: str, value: str) -> None
```

#### `MutableHeaders.delete`

```python
def delete(self, key: str) -> None
```

### `ClientInfo`

```python
class ClientInfo(host: str | None, port: int | None)
```

## Early hints

### `Link`

```python
class Link(url: object, rel: str, as_: str | None = None, crossorigin: Crossorigin = None, type: str | None = None, fetchpriority: Literal['high', 'low', 'auto'] | None = None)
```

One value of a ``Link`` header: a resource the browser should fetch or connect to early.

Use :meth:`preload` and :meth:`preconnect`; the constructor takes any other relation,
such as ``Link("/app.js", rel="modulepreload")``. ``str(link)`` is the header value.
Invalid arguments raise :class:`ValueError`, so no input can add a header or a second link.

Parameters
----------
url:
    A path or an absolute URL, also the result of ``request.url_for(...)``. Characters
    that a URL may not contain are percent-encoded; control characters are an error.
    It is not changed otherwise: a relative URL is resolved by the client.
rel:
    The link relation.
as_:
    What the resource is used as, such as ``"style"``, ``"script"``, ``"font"``,
    ``"image"`` or ``"fetch"``.
crossorigin:
    ``True`` or ``"anonymous"`` fetches without credentials, ``"use-credentials"`` with
    them. It must match how the page loads the resource, or the browser loads it twice.
    Browsers always load fonts without credentials, so this is the default for
    ``as_="font"``.
type:
    The media type. A browser that does not support it ignores the link.
fetchpriority:
    ``"high"``, ``"low"`` or ``"auto"``.

#### `Link.preload`

```python
def preload(cls, url: object, as_: str, crossorigin: Crossorigin = None, type: str | None = None, fetchpriority: Literal['high', 'low', 'auto'] | None = None) -> Link
```

Fetch a resource the page will need.

#### `Link.preconnect`

```python
def preconnect(cls, origin: object, crossorigin: Crossorigin = None) -> Link
```

Open a connection to another origin, such as ``https://cdn.example.com``.

### `early_hints`

```python
def early_hints(links: Link = ()) -> Callable[[_T], _T]
```

Send these links as early hints for a route, or for every route of a controller or module.

They are sent when the guards have allowed the request, before the body is read and the
handler runs. A route sends the links of the closest module that has any, of its
controller, then its own. Subclasses of a controller do not inherit them.

## State

### `State`

```python
class State(initial: Mapping[str, Any] | None = None)
```

Request-scoped state bag with typed accessors.

Attributes can be set either via attribute-style (``state.user = u``) or
with :meth:`set`. Typed retrieval helps middleware/handlers avoid silent
type errors. A :class:`~lauren.StateKey` gives a slot a name *and* a type:
``state[CurrentUser] = user`` stores under the key's name and
``state[CurrentUser]`` reads it back (raising the key's ``on_missing`` —
:class:`MissingStateError` by default — when absent). Item access, ``in``,
:meth:`get`, :meth:`set` and :meth:`has` accept a key or a plain string.

#### `State.set`

```python
def set(self, key: StateKey[Any] | str, value: Any) -> None
```

#### `State.get`

```python
def get(self, key: Any, default: Any = None) -> Any
```

#### `State.has`

```python
def has(self, key: StateKey[Any] | str) -> bool
```

#### `State.get_typed`

```python
def get_typed(self, key: str, expected: type[T]) -> T | None
```

#### `State.require`

```python
def require(self, key: str, expected: type[T]) -> T
```

#### `State.asdict`

```python
def asdict(self) -> dict[str, Any]
```

### `AppState`

```python
class AppState(initial: Mapping[str, Any] | None = None)
```

Read-only application-level state.

Writes raise :class:`RuntimeError` after the app has been sealed (once
startup completed). ``StateKey`` item access works as on :class:`State`.

#### `AppState.seal`

```python
def seal(self) -> None
```

#### `AppState.set`

```python
def set(self, key: StateKey[Any] | str, value: Any) -> None
```

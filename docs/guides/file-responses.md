# File Responses & XML

Lauren provides two built-in factories for sending file content and XML from handlers: `Response.file()` and `Response.xml()`.

## `Response.file()` — streaming file download

`Response.file()` is an **async** factory: one non-blocking `stat`, then the file is opened with `anyio.open_file` and streamed in chunks. The event loop is never blocked, even for gigabyte-scale files. The result is a `FileResponse` that already speaks the HTTP of file delivery — length, validators, byte ranges and conditional requests — so a handler only says which file to send.

```python title="app/documents.py"
from pathlib import Path
from lauren import Response, controller, get

@controller("/documents")
class DocumentController:
    @get("/{name}")
    async def download(self, name: str) -> Response:
        path = Path("/var/reports") / name
        return await Response.file(path, filename=name)
```

The handler returns a streaming response with:

- `Content-Type` auto-detected from the file extension (`application/pdf`, `image/png`, …)
- `Content-Disposition: attachment; filename="<name>"` so the browser shows a Save-As dialog
- `Content-Length`, so clients can show progress and HTTP/1.1 needs no chunked transfer
- a strong `ETag` and a `Last-Modified` taken from the file's `stat`, and `Accept-Ranges: bytes`

### Serving inline (browser preview)

Pass `inline=True` to ask the browser to display the file instead of downloading it:

```python
@get("/logo")
async def logo(self) -> Response:
    return await Response.file("static/logo.png", inline=True)
```

The `Content-Disposition` header becomes `inline; filename="logo.png"`.

### Overriding the MIME type

`Response.file()` uses `mimetypes.guess_type()` automatically; a compressed file such as `app.js.gz` gets the type of the
compressed file (`application/gzip`). Override it when the extension is absent or wrong:

<!-- docs-contract: fragment -->
```python
return await Response.file("/tmp/export", media_type="application/vnd.ms-excel", filename="export.xls")
```

### Full signature

<!-- docs-contract: fragment -->
```python
await Response.file(
    path,                           # str or Path
    *,
    media_type: str | None = None,  # auto-detected when None
    filename: str | None = None,    # defaults to the basename of path
    inline: bool = False,           # True → inline, False → attachment
    chunk_size: int = 262144,       # bytes read at a time (default 256 KB)
    headers=None,                   # extra response headers
    etag=True,                      # True | "weak" | False | callable(path, stat) -> str
    last_modified=True,             # send Last-Modified from the file's mtime
    accept_ranges=True,             # honour Range requests
    max_age=None,                   # convenience for Cache-Control: max-age=<seconds>
) -> FileResponse
```

Raises `FileNotFoundError` when `path` does not point to an existing file. Map it to a 404 with an exception handler:

```python
from lauren import Response, exception_handler

@exception_handler(FileNotFoundError)
async def on_missing_file(exc: FileNotFoundError, request) -> Response:   # (exc, request)
    return Response(b"file not found", status=404)
```

### Filenames: any Unicode name

`Content-Disposition` is built to RFC 6266 with the RFC 8187 `filename*`
parameter, so any name downloads correctly:

<!-- docs-contract: fragment -->
```python
return await Response.file(path, filename="報告書 \"Q3\".pdf")
# Content-Disposition: attachment; filename="___ \"Q3\".pdf"; filename*=UTF-8''%E5%A0%B1%E5%91%8A%E6%9B%B8%20%22Q3%22.pdf
```

A plain ASCII name stays `filename="report.pdf"`. Anything else — quotes,
backslashes, `%`, accents, CJK, emoji — also gets an ASCII fallback (accents
folded, other characters `_`) for clients without `filename*` support. The
header is always Latin-1 encodable: a non-Latin-1 name used to turn the
download into a `500`. A control character (CR, LF, NUL…) in `filename` becomes
`_`. Only `content_disposition()`, for headers you build yourself, raises
`ValueError` for one.

### Validators and conditional requests

The `ETag` is `"<mtime_ns hex>-<size hex>"` — cheap, no hashing — and changes
whenever the file does. Clients that send `If-None-Match` or
`If-Modified-Since` get a **`304 Not Modified`** and the file is never opened;
`HEAD` returns the headers without opening it either. Pass `etag="weak"`,
`etag=False`, or a callable `(path, stat) -> str` to tag by content hash; stat
tags change on a redeploy even when the bytes did not. `max_age=3600` adds
`Cache-Control: max-age=3600`; for anything richer chain
`.with_cache_control(public=True, max_age=3600)`. See
[Conditional Requests](conditional-requests.md).

### Byte ranges

A `GET` with a `Range` header is answered from the file:

| Request | Response |
|---|---|
| `Range: bytes=0-499`, `bytes=500-`, `bytes=-500` | `206` with `Content-Range: bytes 0-499/1234` and the matching `Content-Length` |
| several ranges, `bytes=0-99,200-299` | `206` with `Content-Type: multipart/byteranges; boundary=...` |
| a range past the end | `416` with `Content-Range: bytes */1234` |
| `If-Range: <etag or date>` that no longer matches | the full `200` (the file changed; a weak tag never matches) |
| another unit, malformed syntax | the full `200` |

That is what video and audio seeking, resumable downloads and PDF.js partial
loads need. `accept_ranges=False` turns the feature off. Conditional headers
are evaluated first, so a matching `If-None-Match` beats `Range`.

With several ranges, each part of the body has its own `Content-Range` and the
file's `Content-Type`, in the order of the request. Ranges past the end are
dropped, and ranges that overlap or touch are merged; if one is left, it is sent
as an ordinary `206`. The file is opened once and read in chunks.

RFC 9110 lets a server ignore `Range`, and Lauren sends the full `200` instead of
several parts when:

- the parts and their headers would be at least as large as the file, so a range
  request never costs more than a plain download;
- the header lists more than 50 ranges, whether or not they overlap;
- the file has a `Content-Encoding`, such as a precompressed static file. The
  header would apply to the multipart body too, and clients would try to
  decompress it as a whole. A single range of such a file is still a `206`.

When the ASGI server advertises the `http.response.pathsend` extension, a full
`200` is handed to it by path instead of being streamed through Python (a
middleware that replaces the body disables that for the response).

### Files that change while they are served

The headers are made when `Response.file` looks at the file, and the file is
opened a moment later, when the response is sent. If it was replaced or written
to in between, the current file is sent whole, with its own `Content-Length`,
`ETag` and `Last-Modified`, also when the request asked for a range. An `ETag`
of your own is left out, because it named the old content. If the file is gone,
the client gets an empty `404`.

If the file cannot be opened or its first bytes cannot be read (no permission, too
many open files, a disk error), the client gets a `500` and the error is logged.
A global exception handler for `OSError` can answer instead. A later read error
cuts the response off, because its headers have been sent.

A file that is written to while it is being read can still arrive as a mix of
both versions. Replace files atomically (write a temporary file, then
`os.replace`) to rule that out.

Reading happens in worker threads, `chunk_size` bytes at a time. That is also
what one response holds in memory, apart from the server's own buffers.

### Serving user-generated content safely

Always validate the filename against an allowlist or resolve it within a trusted base directory to prevent path traversal:

```python
import pathlib

BASE = pathlib.Path("/var/user-files").resolve()

@get("/download/{name}")
async def serve(self, name: str) -> Response:
    resolved = (BASE / name).resolve()
    if not str(resolved).startswith(str(BASE)):
        return Response(b"", status=403)
    return await Response.file(resolved, filename=name)
```

For a full static-file server with validators, ranges, cache headers, SPA fallback and built-in traversal protection, use [`StaticFilesModule`](proxy-and-static-files.md) instead. Receiving files is the other direction: see [File Uploads](file-uploads.md).

---

## `Response.xml()` — XML responses

`Response.xml()` is a synchronous factory that sets `Content-Type: application/xml`:

```python title="app/feeds.py"
from lauren import Response, controller, get

@controller("/feed")
class FeedController:
    @get("/atom")
    async def atom(self) -> Response:
        xml = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>My Feed</title>
  <entry><title>Hello</title></entry>
</feed>"""
        return Response.xml(xml)
```

`data` can be a `str` (encoded to UTF-8) or `bytes`:

<!-- docs-contract: fragment -->
```python
# bytes form — already encoded
return Response.xml(b"<root/>", status=201)
```

### Signature

<!-- docs-contract: fragment -->
```python
Response.xml(
    data: str | bytes,
    *,
    status: int = 200,
    headers=None,
) -> Response
```

---

## Choosing the right factory

| Goal | Factory |
|---|---|
| Download a file from disk | `await Response.file(path)` |
| Display a file in the browser | `await Response.file(path, inline=True)` |
| Stream file with a custom name | `await Response.file(path, filename="report.pdf")` |
| Return XML | `Response.xml("<root/>")` |
| Return raw bytes (in-memory) | `Response.bytes(data, media_type="...")` |
| Resume or seek inside a download | nothing to do: `Range` / `If-Range` are handled |
| Revalidate with `304` | nothing to do: `ETag` / `Last-Modified` are sent |
| Serve many static files from a directory | `StaticFilesModule` |

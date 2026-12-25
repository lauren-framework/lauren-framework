# 103 Early Hints

A page that takes 300 ms to render leaves the browser idle for 300 ms, although
you already know which stylesheet it needs. A `103 Early Hints` response
([RFC 8297](https://www.rfc-editor.org/rfc/rfc8297)) carries `Link` headers ahead of the real one,
so the browser can start loading while the handler still works.

<!-- docs-contract: run -->
```python
import asyncio

from lauren import LaurenFactory, Link, Request, Response, controller, early_hints, get, module
from lauren.testing import TestClient

CSS = Link.preload("/static/app.css", as_="style")

@controller("/")
class PageController:
    @get("/articles/{id:int}")
    async def show(self, id: int, request: Request) -> Response:
        await request.send_early_hints(CSS, Link.preconnect("https://cdn.example.com"))
        await asyncio.sleep(0.01)                 # the slow part
        return Response.html("<h1>Hello</h1>").with_header("link", str(CSS))

    @get("/about")
    @early_hints(CSS)                             # always the same links: declare them
    def about(self) -> Response:
        return Response.html("<h1>About</h1>")

@module(controllers=[PageController])
class PagesModule: ...

client = TestClient(LaurenFactory.create(PagesModule))
assert client.get("/articles/1").early_hints == [
    "</static/app.css>; rel=preload; as=style",
    "<https://cdn.example.com>; rel=preconnect",
]
assert client.get("/about").early_hints == ["</static/app.css>; rel=preload; as=style"]
```

Hints are not part of the final response, and not every client receives them. Links that
matter belong in the page, or in a `Link` header of the final response as in `show` above.

## Sending hints

`await request.send_early_hints(*links)` works wherever you have the request: in a handler,
guard, interceptor or middleware. You can call it several times; each call sends one `103`.

`@early_hints(*links)` declares links that never change, on a route, a controller or a module.
They are sent after the guards have allowed the request, before the body is read. A route
sends the links of the closest module that has any, of its controller, then its own. A controller does not inherit them from a base class.
This is also the way to send hints from a handler written with plain `def`.

!!! warning "Hints sent before a check reach clients that fail it"
    A middleware or guard that sends hints does so before later guards have run. Do not put
    anything in those links that an unauthorized client should not see.

## Building links

| Call | Value |
|---|---|
| `Link.preload("/app.css", as_="style")` | `</app.css>; rel=preload; as=style` |
| `Link.preload("/a.woff2", as_="font")` | `</a.woff2>; rel=preload; as=font; crossorigin` |
| `Link.preload("/hero.avif", as_="image", type="image/avif", fetchpriority="high")` | `</hero.avif>; rel=preload; as=image; type="image/avif"; fetchpriority=high` |
| `Link.preconnect("https://cdn.example.com")` | `<https://cdn.example.com>; rel=preconnect` |
| `Link("/app.js", rel="modulepreload")` | `</app.js>; rel=modulepreload` |

- The URL can be a string or a URL from `request.url_for(...)` or `request.url_path_for(...)`,
  which include the root path and mounts. A path is sent as written, so behind a prefix build
  it with one of these.
- Characters a URL may not contain are percent-encoded. A control character, such as a line
  break, raises `ValueError`, and so does any invalid parameter: a value from outside cannot
  add a header or a second link.
- Browsers load fonts without credentials, even from the same origin. `as_="font"` therefore
  adds `crossorigin`; without it the browser would load the font twice.

## Which servers send them

The server has to offer the ASGI extension `http.response.early_hint`. With any other server
`send_early_hints` does nothing, so you do not have to check.

| Server | Early hints |
|---|---|
| Hypercorn (checked with 0.18) | HTTP/2 and HTTP/3 |
| Uvicorn (checked with 0.58) | HTTP/2, with its `zttp` implementation only |
| Granian (2.8), Daphne (4.2) | no |

Neither Hypercorn nor Uvicorn offers them over HTTP/1.1, where some clients and proxies mistake
a `103` for the final response. Lauren never sends them to an HTTP/1.0 client, which must not
get one. A proxy in front of the server may also drop them.

Nothing is sent once the response has started or the client has gone. Calls made then, for
example from the body of a streaming response, have no effect.

## Testing

The test clients support early hints. `response.early_hints` lists the `Link` values received
before the response, as strings and in order. It is empty when there were none.

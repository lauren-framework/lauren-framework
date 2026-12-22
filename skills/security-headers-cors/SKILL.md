---
name: security-headers-cors
description: Adds HTTP security headers (CSP, HSTS, X-Frame-Options, etc.) and a configurable CORS policy to a Lauren application using custom middleware. Use when hardening a production API against clickjacking, MIME sniffing, XSS, and cross-origin abuse.
---

> Use `codemap find "SecurityHeadersMiddleware"` to locate any existing security middleware before adding new ones.

# Security Headers & CORS Policy Configuration

Two middleware classes cover the most common hardening requirements:

| Middleware | Purpose |
|---|---|
| `SecurityHeadersMiddleware` | Injects OWASP-recommended response headers on every reply. |
| `SimpleCorsMiddleware` | Validates the `Origin` header and injects `Access-Control-*` headers. |

## Default security headers

```python
DEFAULT_SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "X-XSS-Protection": "1; mode=block",
    "Strict-Transport-Security": "max-age=31536000; includeSubDomains",
    "Content-Security-Policy": "default-src 'self'; script-src 'self'; object-src 'none'",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "Permissions-Policy": "geolocation=(), microphone=(), camera=()",
}
```

## SecurityHeadersMiddleware

```python
from __future__ import annotations

from lauren import middleware, injectable, Scope
from lauren.types import Request, Response

@middleware()
@injectable(scope=Scope.SINGLETON)
class SecurityHeadersMiddleware:
    """Appends security headers to every outgoing response."""

    def __init__(self, headers: dict | None = None) -> None:
        self._headers = headers or DEFAULT_SECURITY_HEADERS

    async def dispatch(self, request: Request, call_next) -> Response:
        response = await call_next(request)
        for key, value in self._headers.items():
            response = response.with_header(key, value)
        return response
```

## SimpleCorsMiddleware

```python
@middleware()
@injectable(scope=Scope.SINGLETON)
class SimpleCorsMiddleware:
    """Basic CORS policy: validates Origin, adds Access-Control-* headers."""

    def __init__(
        self,
        allow_origins: list[str] | None = None,
        allow_methods: list[str] | None = None,
        allow_headers: list[str] | None = None,
    ) -> None:
        self._allow_origins = set(allow_origins or ["*"])
        self._allow_methods = allow_methods or ["GET", "POST", "PUT", "DELETE", "OPTIONS"]
        self._allow_headers = allow_headers or ["Content-Type", "Authorization"]

    async def dispatch(self, request: Request, call_next) -> Response:
        origin = request.headers.get("origin", "")
        if "*" in self._allow_origins or origin in self._allow_origins:
            response = await call_next(request)
            cors_origin = origin if origin else "*"
            response = response.with_header("Access-Control-Allow-Origin", cors_origin)
            response = response.with_header(
                "Access-Control-Allow-Methods", ", ".join(self._allow_methods)
            )
            response = response.with_header(
                "Access-Control-Allow-Headers", ", ".join(self._allow_headers)
            )
            return response
        return await call_next(request)
```

## Module wiring

```python
from lauren import module, controller, get, LaurenFactory

@controller("/api")
class ApiController:
    @get("/data")
    async def data(self) -> dict:
        return {"hello": "world"}

@module(controllers=[ApiController], providers=[SecurityHeadersMiddleware, SimpleCorsMiddleware])
class AppModule:
    pass

app = LaurenFactory.create(
    AppModule,
    global_middlewares=[SecurityHeadersMiddleware, SimpleCorsMiddleware],
)
```

## Custom CSP per environment

Pass `headers=` to override defaults. Use `use_value` / `use_factory` to wire environment-specific configuration:

```python
from lauren._di.custom import use_factory

def make_security_headers() -> SecurityHeadersMiddleware:
    csp = os.environ.get("CSP_POLICY", "default-src 'self'")
    return SecurityHeadersMiddleware(headers={
        **DEFAULT_SECURITY_HEADERS,
        "Content-Security-Policy": csp,
    })
```

## Production CORS with specific origins

```python
CORS_ALLOW_ORIGINS = [
    "https://app.example.com",
    "https://admin.example.com",
]

app = LaurenFactory.create(
    AppModule,
    global_middlewares=[SecurityHeadersMiddleware, SimpleCorsMiddleware],
    # Pass specific origins via global_providers + use_factory or subclass SimpleCorsMiddleware
)
```

`SimpleCorsMiddleware` does not answer preflights or handle credentials, `Max-Age` or `Vary`, and core
ships no CORS middleware. If you need them, add them here (see the
[preflight-aware example](../migrating-from-fastapi/middleware.md#cors)) or configure the reverse proxy.

## Cache policy on authenticated routes

A shared cache (CDN, proxy) may store a `public` response and replay it to
another user. Declare the policy per route and let the framework warn you:

```python fragment
from lauren import cache_control, controller, get, use_guards

@controller("/account")
@use_guards(AuthGuard)
@cache_control(private=True, max_age=0)        # per-user data: never public
class AccountController:
    @get("/me")
    async def me(self) -> dict: ...

    @get("/secret")
    @cache_control(no_store=True)              # not even the browser keeps it
    async def secret(self) -> dict: ...
```

`@cache_control(public=True)` on a guarded route logs a startup warning unless
it says `allow_authenticated=True`; errors never get cacheable headers. App-wide
default: `LaurenFactory.create(..., default_cache_control={"private": True,
"max_age": 0})`. See
[Conditional Requests & Cache-Control](../../docs/guides/conditional-requests.md).

## CORS does not stop cross-site JSON posts

CORS only hides the *response*: a browser sends `text/plain`,
`application/x-www-form-urlencoded` and `multipart/form-data` cross-origin
without a preflight, and a forged `<form enctype="text/plain">` can produce a
valid JSON body. Turn on the content-type backstop so JSON routes reject it
with 415 before the body is read:

```python fragment
from lauren import ContentConfig, LaurenFactory

app = LaurenFactory.create(AppModule, content=ContentConfig(strict_content_type=True))
```

Start with `strict_content_type="warn"` to log offending clients first. Form-encoded
routes that use cookie auth still need a CSRF token; core does not provide one, so
check it in a guard or middleware.

## HTTPS redirect behind a reverse proxy

Configure `proxy=ProxyConfig(trusted=["10.0.0.0/8"])` on `LaurenFactory.create`
and have your proxy supply `X-Forwarded-Proto`. Middleware should read
`request.scheme` (`"https"` for a client using TLS), **not** parse
`X-Forwarded-Proto` itself or derive a scheme from `request.url` (which is
`path?query` in 1.x). Core has no HTTPS redirect: do it in the reverse
proxy, or in a middleware that reads `request.scheme` after `ProxyConfig`
resolves the trusted peer. Only send HSTS over HTTPS; for
signed URLs use `Referrer-Policy: no-referrer` to avoid leaking `sig`/`exp`
through outbound links. See
[URLs, Proxies & Signed Links](../../docs/guides/urls-and-proxies.md).

## Testing

```python
def test_security_headers_present():
    client = build_client()
    r = client.get("/api/data")
    assert r.header("x-frame-options") == "DENY"
    assert r.header("x-content-type-options") == "nosniff"

def test_cors_allow_origin_added():
    client = build_client()
    r = client.get("/api/data", headers={"origin": "https://app.example.com"})
    assert r.header("access-control-allow-origin") == "https://app.example.com"
```

---
name: security-headers-cors
description: Hardens a Lauren application with the built-in middlewares of lauren.middlewares - CORS, security headers (CSP, HSTS, X-Frame-Options), trusted hosts, HTTPS redirect, body limits, compression, request ids, access log and timeouts - in the right order and behind a proxy. Use when asked to add or debug CORS or security headers, or to prepare a Lauren API for production.
---

# Security Headers, CORS and the Other Built-in Middlewares

`lauren.middlewares` ships with `pip install lauren`. Do not write a CORS or
security-header middleware by hand.

## Start from this

```python run
from lauren import LaurenFactory, ProxyConfig, controller, get, module
from lauren.middlewares import (
    body_size_limit, cors, gzip, https_redirect, rate_limit, request_id,
    request_log, security_headers, timeout, trusted_hosts,
)

@controller("/api")
class ApiController:
    @get("/data")
    async def data(self) -> dict:
        return {"hello": "world"}

@module(controllers=[ApiController])
class AppModule: ...

app = LaurenFactory.create(
    AppModule,
    global_middlewares=[                          # the first is the outermost
        request_id(),
        request_log(),
        security_headers(
            hsts="max-age=300",                   # raise it once every subdomain has HTTPS
            csp="default-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'self'",
        ),
        trusted_hosts(allowed_hosts=["api.example.com"]),
        https_redirect(exempt_paths=["/health"]),
        cors(allow_origins=["https://app.example.com"], allow_credentials=True,
             allow_headers=["authorization", "content-type"]),
        rate_limit(per_minute=100),               # inside cors: browsers can read a 429
        body_size_limit(max_bytes=1_000_000),
        gzip(),
        timeout(seconds=30),
    ],
    proxy=ProxyConfig(trusted=["10.0.0.0/8"]),    # only behind a proxy: its real addresses
)
```

Leave out what the application does not need.

## Check these

- **Is there a reverse proxy or load balancer?** Then `proxy=ProxyConfig(trusted=[...])` is
  required. Without it `https_redirect` loops and all clients share one rate limit. Does the proxy
  replace `Host` and always overwrite `X-Forwarded-Host`? Then add `trust_host=True`. Never read
  `X-Forwarded-*` yourself: use `request.scheme`, `request.host` and `request.client`.
- **Is there more than one worker?** Share rate limits with `RedisRateLimitStore`; see
  [`api-rate-limiting`](../api-rate-limiting/SKILL.md).
- **Do health checks use an IP address as host?** Add it to `allowed_hosts`.
- **Does every subdomain support HTTPS?** Only then use the default `hsts` (one year,
  `includeSubDomains`).
- **Does the page need its own CSP?** There is no default; `csp=` sets one. A header the handler
  sets itself is kept.
- **Are uploads larger than 1 MiB?** Raise the factory's `max_body_size` as well.
- **Do URLs carry signatures?** Set `referrer_policy="no-referrer"` so that `sig` / `exp` do not
  leak. See [URLs, Proxies & Signed Links](../../docs/guides/urls-and-proxies.md).

## When something is wrong

| Symptom | Cause |
|---|---|
| Endless redirects, or everybody gets `429` together | The proxy is not in `ProxyConfig(trusted=...)` |
| `400` `untrusted_host` behind a proxy, or its internal name in links | The proxy replaces `Host`: pass it on, or see `trust_host` above |
| `MiddlewareOptionError` about credentials | `allow_credentials=True` needs explicit origins |
| `Authorization` is refused in a preflight | Name it in `allow_headers`; `*` does not cover it |
| A CORS error for a `4xx` / `5xx` in the browser | A middleware outside `cors` answered or raised |
| `412` for `If-Match` | `gzip` made the `ETag` weak; send `Cache-Control: no-transform` |
| `UserWarning` about host validation | `trusted_hosts(allowed_hosts=["*"])` checks nothing |
| No access log | Python's `logging` does not show `INFO` for `lauren.access` |

Every option: [Built-in Middlewares](../../docs/guides/middlewares.md).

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

## Testing

```python run
from lauren.testing import TestClient

client = TestClient(LaurenFactory.create(
    AppModule,
    global_middlewares=[security_headers(), cors(allow_origins=["https://app.example.com"])],
))

ok = client.get("/api/data", headers={"origin": "https://app.example.com"})
assert ok.header("x-frame-options") == "DENY"
assert ok.header("access-control-allow-origin") == "https://app.example.com"

other = client.get("/api/data", headers={"origin": "https://evil.example"})
assert other.header("access-control-allow-origin") is None
```

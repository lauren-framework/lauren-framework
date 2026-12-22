---
name: using-companion-packages
description: Wires the Lauren companion packages into a production Lauren application. Covers CORS and other HTTP middleware from lauren-middlewares, JWT and API-key authentication guards from lauren-guards, and structured logging with request tracing from lauren-logging. Use when adding cross-cutting concerns (auth, CORS, logging) to a Lauren backend.
---

# Using Lauren Companion Packages

> Use `codemap find "SymbolName"` to locate any symbol before reading — it gives
> exact file + line range and is faster than grep.

The framework core stays small on purpose; cross-cutting concerns live in three companion packages:

| Package | Install | What it provides |
|---|---|---|
| `lauren-middlewares` | Not on PyPI yet (see [cors.md](cors.md)) | CORS, rate-limit, GZip, security headers, request-id, trusted hosts, HTTPS redirect, body-size limit, timeout |
| `lauren-guards` | `pip install lauren-guards` | `jwt_bearer`, `api_key`, `bearer_token`, `basic_auth`, `oauth2_introspection`, `require_roles`, `require_scopes`, `csrf`, `ip_allowlist` |
| `lauren-logging` | Not on PyPI yet (see [logging.md](logging.md)) | `LoggingModule`, `LoggingConfig` presets, processor pipeline, `InMemoryBackend` for tests |

## CORS

See [cors.md](cors.md) for config options, per-route overrides, and preflight handling.

## Authentication guards

See [auth.md](auth.md) for `jwt_bearer`, `api_key`, and the public-route bypass subclass pattern.

## Structured logging

See [logging.md](logging.md) for `LoggingConfig` presets, request-log middleware, and `Logger` injection.

## Installing with plugins

A companion that ships a `LaurenPlugin` installs with one entry in `plugins=[...]`; the
plugin adds its middleware, provider and module in the right place (the order of
`plugins` is the order of installation, and a plugin may `require` earlier ones):

```python fragment
app = LaurenFactory.create(
    AppModule,
    plugins=[LoggingPlugin(LoggingConfig.for_production(...)), CorsPlugin(allow_origins=["https://myapp.com"])],
)
```

The manual wiring below keeps working for every companion.

## Wiring all three together

```python
# main.py
from lauren import LaurenFactory
from app.app_module import AppModule

from lauren_middlewares import cors, request_id
from lauren_logging import LoggingModule, LoggingConfig

logging_module, _ = LoggingModule.for_root(LoggingConfig.for_development())

# Middleware factories return configured classes — pass classes, not instances.
app = LaurenFactory.create(
    AppModule,
    global_middlewares=[
        cors(allow_origins=["https://myapp.com"]),
        request_id(),                   # adds X-Request-ID to every response
    ],
)
```

```python
# app/app_module.py
from lauren import module
from lauren_logging import LoggingModule, LoggingConfig

_logging_module, _ = LoggingModule.for_root(LoggingConfig.for_development())

@module(imports=[_logging_module, ...])
class AppModule: ...
```

Guards are applied per-controller or per-route; they don't go in `global_middlewares`.

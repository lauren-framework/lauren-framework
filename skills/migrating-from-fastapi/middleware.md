# Middleware & Error Handling — FastAPI vs Lauren

## Middleware

**FastAPI (function-style):**
```python
from starlette.middleware.base import BaseHTTPMiddleware

class LoggingMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        print(f"→ {request.method} {request.url}")
        response = await call_next(request)
        print(f"← {response.status_code}")
        return response

app.add_middleware(LoggingMiddleware)
```

**Lauren:**
```python
from lauren import injectable, middleware, Scope
from lauren.types import Request, Response

@middleware()
@injectable(scope=Scope.SINGLETON)
class LoggingMiddleware:
    async def dispatch(self, request: Request, call_next) -> Response:
        print(f"→ {request.method} {request.path}")   # Request.url is a str
        response = await call_next(request)
        print(f"← {response.status_code}")
        return response
```

Register globally: `LaurenFactory.create(AppModule, global_middlewares=[LoggingMiddleware])`
(or `Lauren(global_middlewares=[LoggingMiddleware])`).
Or per controller / route: `@use_middlewares(LoggingMiddleware)` — `@module` has no
middleware option.

## Interceptors (no FastAPI equivalent)

Lauren interceptors wrap handler *execution* (not raw bytes) — useful for timing, caching, response transforms:

```python
from lauren import injectable, interceptor, Scope
from lauren.types import ExecutionContext

@interceptor()
@injectable(scope=Scope.SINGLETON)
class TimingInterceptor:
    async def intercept(self, ctx: ExecutionContext, call_handler) -> Response:
        start = time.monotonic()
        response = await call_handler.handle()
        response.headers["X-Response-Time"] = f"{(time.monotonic() - start) * 1000:.1f}ms"
        return response
```

Apply with `@use_interceptors(TimingInterceptor)` on a controller or route.

## Exception handlers

**FastAPI:**
```python
from fastapi import Request
from fastapi.responses import JSONResponse

@app.exception_handler(ValueError)
async def value_error_handler(request: Request, exc: ValueError):
    return JSONResponse(status_code=400, content={"detail": str(exc)})
```

**Lauren:**
```python
from lauren import exception_handler
from lauren.types import Request, Response

@exception_handler()
class ValueErrorHandler:
    handles = ValueError

    async def catch(self, exc: ValueError, request: Request) -> Response:
        from lauren.types import Response as R
        return R.json({"detail": str(exc)}, status_code=400)
```

Register in module: `@module(exception_handlers=[ValueErrorHandler])`

## CORS

**FastAPI:**
```python
from fastapi.middleware.cors import CORSMiddleware
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"])
```

**Lauren** (core has no CORS middleware; write one, or let the reverse proxy answer):
```python
from lauren import LaurenFactory, middleware
from lauren.types import Request, Response

ALLOWED_ORIGINS = frozenset({"https://app.example.com"})

@middleware()
class CorsMiddleware:
    async def dispatch(self, request: Request, call_next) -> Response:
        origin = request.headers.get("origin")
        preflight = request.method == "OPTIONS" and "access-control-request-method" in request.headers
        response = Response(b"", status=204) if preflight else await call_next(request)
        response = response.with_vary("Origin")
        if origin not in ALLOWED_ORIGINS:
            return response                       # no CORS headers: the browser blocks the read
        response = response.with_header("Access-Control-Allow-Origin", origin)
        if preflight:
            response = response.with_headers({
                "Access-Control-Allow-Methods": "GET, POST, PUT, PATCH, DELETE",
                "Access-Control-Allow-Headers": "Content-Type, Authorization",
            })
        return response

# Global middleware runs before routing, so it sees preflights. Pass the class, not an instance.
app = LaurenFactory.create(AppModule, global_middlewares=[CorsMiddleware])
```

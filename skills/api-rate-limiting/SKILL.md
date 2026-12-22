---
name: api-rate-limiting
description: Limits request rates in a Lauren application with the built-in rate_limit middleware - per client, per user or per route, in memory or shared between workers in Redis. Use when protecting endpoints from abuse, enforcing quotas, adding fair-use policies, or debugging unexpected 429 responses.
---

# API Rate Limiting

`rate_limit` in `lauren.middlewares` is a token bucket: `capacity` requests at once, refilled at the
given rate. An empty bucket answers `429` with `Retry-After`. Do not write a limiter by hand.

```python run
from lauren import LaurenFactory, controller, get, module, use_middlewares
from lauren.middlewares import client_ip_key, rate_limit

@controller("/api")
class ApiController:
    @get("/cheap")
    async def cheap(self) -> dict:
        return {"ok": True}

    @get("/expensive")
    @use_middlewares(rate_limit(per_minute=6, capacity=1, name="expensive"))
    async def expensive(self) -> dict:
        return {"ok": True}

@module(controllers=[ApiController])
class AppModule: ...

app = LaurenFactory.create(
    AppModule,
    global_middlewares=[rate_limit(per_second=10, capacity=50, exempt=lambda r: r.path == "/health")],
)
```

## Per user instead of per address

Global middlewares run before guards. Let an outer middleware that verified the credentials store
the user, then key on it:

```python run
rate_limit(per_minute=60, key=lambda request: request.state.get("user_id") or client_ip_key(request))
```

A key taken from an unverified header lets clients pick a new bucket for every request.

## Behind a proxy

Configure `proxy=ProxyConfig(trusted=["10.0.0.0/8"])` on `LaurenFactory.create`, or all clients share
the proxy's bucket. Do not read `X-Forwarded-For` yourself: clients can write anything into it.

## Several workers

The default store belongs to one process: four workers allow four times the limit. Share it
(`pip install "lauren[redis]"`):

```python fragment
from lauren.middlewares import RedisRateLimitStore, rate_limit

store = RedisRateLimitStore.from_url("redis://localhost:6379/0", socket_timeout=0.5)
rate_limit(per_minute=60, store=store, fail_open=True)   # let requests through when Redis is down
```

Call `await store.aclose()` in an `on_shutdown` callback. Two *equal* limits in one store need
different `name`s.

## Test it

```python run
from lauren.testing import TestClient

client = TestClient(app)
assert client.get("/api/expensive").status_code == 200
refused = client.get("/api/expensive")
assert refused.status_code == 429 and refused.header("retry-after")
```

A limit that depends on business data (a paid quota) belongs in a guard that raises
`TooManyRequestsError(retry_after=...)`. More: [Rate limiting](../../docs/guides/middlewares.md#rate-limiting).

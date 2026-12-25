# Middlewares

The built-in middlewares. See the [guide](../guides/middlewares.md) for how to combine
them. Every option is keyword-only; an invalid one raises `MiddlewareOptionError`, a
`StartupError` and `ValueError`.

## Factories

::: lauren.middlewares.cors

::: lauren.middlewares.rate_limit

::: lauren.middlewares.concurrency_limit

::: lauren.middlewares.compression

::: lauren.middlewares.gzip

::: lauren.middlewares.decompression

::: lauren.middlewares.security_headers

::: lauren.middlewares.request_id

::: lauren.middlewares.trusted_hosts

::: lauren.middlewares.request_log

::: lauren.middlewares.https_redirect

::: lauren.middlewares.body_size_limit

::: lauren.middlewares.timeout

## Rate-limit keys and stores

::: lauren.middlewares.client_ip_key

::: lauren.middlewares.RateLimitStore

::: lauren.middlewares.InMemoryRateLimitStore

::: lauren.middlewares.RedisRateLimitStore

## Helpers

::: lauren.middlewares.json_emit

::: lauren.middlewares.LOOPBACK_PROXIES

::: lauren.MiddlewareOptionError

"""Production middlewares: CORS, rate limits, compression, security headers and more.

Each one is a **factory function** that returns a middleware *class*, configured and
ready for ``global_middlewares=[...]`` or ``@use_middlewares(...)``::

    from lauren import LaurenFactory
    from lauren.middlewares import cors, gzip, rate_limit, request_id, security_headers

    app = LaurenFactory.create(
        AppModule,
        global_middlewares=[
            request_id(),
            security_headers(),
            cors(allow_origins=["https://example.com"]),
            rate_limit(per_minute=60),
            gzip(minimum_size=1024),
        ],
    )

The class of each with the default options (``CorsMiddleware``,
``RateLimitMiddleware``, ...) is exported too. ``import lauren`` does not import this
package. See ``docs/guides/middlewares.md``.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from ..exceptions import MiddlewareOptionError
from ._redis_rate_limit import RedisRateLimitStore
from .body_size_limit import BodySizeLimitMiddleware, body_size_limit
from .compression import compression
from .concurrency_limit import ConcurrencyLimitMiddleware, concurrency_limit
from .decompression import decompression
from .cors import CorsMiddleware, cors
from .gzip import GZipMiddleware, gzip
from .https_redirect import LOOPBACK_PROXIES, HttpsRedirectMiddleware, https_redirect
from .rate_limit import (
    InMemoryRateLimitStore,
    RateLimitMiddleware,
    RateLimitStore,
    client_ip_key,
    rate_limit,
)
from .request_id import RequestIdMiddleware, request_id
from .request_log import RequestLogMiddleware, json_emit, request_log
from .security_headers import SecurityHeadersMiddleware, security_headers
from .timeout import TimeoutMiddleware, timeout
from .trusted_hosts import TrustedHostsMiddleware, trusted_hosts

if TYPE_CHECKING:
    CompressionMiddleware: type[Any]
    DecompressionMiddleware: type[Any]

#: Default classes built on first use, as they load the compression libraries.
_LAZY: dict[str, Callable[..., type[Any]]] = {
    "CompressionMiddleware": compression,
    "DecompressionMiddleware": decompression,
}


def __getattr__(name: str) -> Any:
    factory = _LAZY.get(name)
    if factory is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    cls: type[Any] = factory()
    cls.__name__ = cls.__qualname__ = name
    globals()[name] = cls
    return cls


def __dir__() -> list[str]:
    return sorted({*globals(), *__all__})


__all__ = [
    "LOOPBACK_PROXIES",
    "BodySizeLimitMiddleware",
    "CompressionMiddleware",
    "ConcurrencyLimitMiddleware",
    "CorsMiddleware",
    "DecompressionMiddleware",
    "GZipMiddleware",
    "HttpsRedirectMiddleware",
    "InMemoryRateLimitStore",
    "MiddlewareOptionError",
    "RateLimitMiddleware",
    "RateLimitStore",
    "RedisRateLimitStore",
    "RequestIdMiddleware",
    "RequestLogMiddleware",
    "SecurityHeadersMiddleware",
    "TimeoutMiddleware",
    "TrustedHostsMiddleware",
    "body_size_limit",
    "client_ip_key",
    "compression",
    "concurrency_limit",
    "cors",
    "decompression",
    "gzip",
    "https_redirect",
    "json_emit",
    "rate_limit",
    "request_id",
    "request_log",
    "security_headers",
    "timeout",
    "trusted_hosts",
]

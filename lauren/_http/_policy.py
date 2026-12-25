"""Per-route HTTP policy (``@cache_control``, ``@etag``, ``@require_if_match``, ``@early_hints``) and the dispatch step.

Phase 5 of ``LaurenFactory.create`` calls :func:`compile_http_policies`, which
folds the decorators, the controller's own declarations and the app defaults
into one immutable :class:`HttpPolicy` per route (``CompiledHandler.http_policy``).
At request time :func:`finalize_response` is the only entry point: no
metadata is read and nothing is reflected.
"""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass
from typing import Any, Callable, Mapping

from ..decorators import CACHE_CONTROL_META, ETAG_META, REQUIRE_IF_MATCH_META
from ..exceptions import DecoratorUsageError, PreconditionRequiredError, StartupError
from ..types import Request, Response
from ._cache_control import normalize_directives, serialize_directives
from ._conditional import not_modified_response
from ._early_hints import EARLY_HINTS_META, Link
from ._file import FileResponse
from ._validators import (
    CONDITIONAL_HEADERS,
    evaluate_conditions,
    format_etag,
    parse_http_date,
    precondition_failed,
)

_CONDITIONAL: frozenset[str] = frozenset(CONDITIONAL_HEADERS)

#: Largest body ``@etag(auto=True)`` hashes by default; bigger responses go without a tag.
AUTO_ETAG_MAX_SIZE = 1_048_576


@dataclass(frozen=True, slots=True)
class CacheControlSpec:
    """What ``@cache_control(...)`` stores on a route or controller."""

    directives: Mapping[str, Any]
    allow_authenticated: bool = False
    #: A header string kept verbatim (``default_cache_control="..."``); ``directives`` then only flags ``public``.
    raw: str | None = None

    @property
    def header(self) -> str:
        return self.raw if self.raw is not None else serialize_directives(self.directives)


@dataclass(frozen=True, slots=True)
class EtagSpec:
    """What ``@etag(...)`` stores: a body-hash tag (``auto``) or a tag function of the response."""

    auto: bool = False
    func: Callable[[Response], str | None] | None = None
    weak: bool = True
    max_size: int | None = AUTO_ETAG_MAX_SIZE

    def tag_for(self, response: Response) -> str | None:
        """The ``ETag`` value for ``response``, or ``None`` when it cannot be tagged."""
        if self.func is not None:
            tag = self.func(response)
            return None if tag is None else format_etag(tag, weak=self.weak)
        if response.status != 200 or response.stream_body is not None:
            return None
        body = response.body
        if self.max_size is not None and len(body) > self.max_size:
            return None
        return format_etag(hashlib.blake2b(body, digest_size=16).hexdigest(), weak=True)


@dataclass(frozen=True, slots=True)
class HttpPolicy:
    """The compiled HTTP policy of one route."""

    cache_control: str | None = None
    etag: EtagSpec | None = None
    require_if_match: bool = False
    #: ``Link`` values sent as ``103 Early Hints`` after the guards.
    early_hints: tuple[Link, ...] = ()

    def apply(self, response: Response) -> Response:
        """Add ``Cache-Control`` / an automatic ``ETag`` to a 2xx or 304 response that lacks them."""
        status = response.status
        if status != 304 and not 200 <= status < 300:
            return response
        headers = response.headers
        if self.cache_control is not None and "cache-control" not in headers:
            response = response.with_header("cache-control", self.cache_control)
        if (
            self.etag is not None
            and status != 304
            and "etag" not in headers
            and not isinstance(response, FileResponse)
        ):
            tag = self.etag.tag_for(response)
            if tag is not None:
                response = response.with_header("etag", tag)
        return response


def require_if_match(request: Request) -> None:
    """Raise ``428`` when a route declared ``@require_if_match()`` got no ``If-Match``."""
    if "if-match" not in request.headers:
        raise PreconditionRequiredError(
            "this route requires an If-Match header",
            detail={"reason": "if_match_required", "header": "If-Match"},
        )


def finalize_response(request: Request, response: Response, policy: HttpPolicy | None) -> Response:
    """The post-handler step for ``GET`` / ``HEAD``: policy headers, 304 / 412, byte ranges.

    Runs after the interceptors and before the per-route middlewares unwind.
    Other methods, and responses that carry no validator for a request that
    has no conditional header, return untouched.
    """
    method = request.method
    if method != "GET" and method != "HEAD":
        return response
    if policy is not None:
        response = policy.apply(response)
    status = response.status
    if not 200 <= status < 300:
        return response
    # One pass over the (short) header list: ``Headers.get`` raises and catches KeyError on a miss.
    etag = stamp = None
    for key, value in response.headers.raw():
        if key == "etag":
            etag = value
        elif key == "last-modified":
            stamp = value
    if etag is not None or stamp is not None:
        request_headers = request.headers
        if any(key in _CONDITIONAL for key, _ in request_headers.raw()):
            decided = evaluate_conditions(
                method,
                request_headers,
                etag=etag,
                last_modified=parse_http_date(stamp) if stamp else None,
            )
            if decided is not None:
                if decided[0] == 412:
                    raise precondition_failed(decided[1])
                return not_modified_response(response)
    if method == "GET" and isinstance(response, FileResponse):
        return response.negotiate_range(request.headers)
    return response


# ---------------------------------------------------------------------------
# Startup compilation
# ---------------------------------------------------------------------------


def parse_default_cache_control(value: Any) -> CacheControlSpec | None:
    """Validate ``LaurenFactory.create(default_cache_control=...)``: a mapping of directives or a header string."""
    if value is None:
        return None
    if isinstance(value, str):
        if not value.strip():
            raise StartupError(
                "default_cache_control must not be an empty string",
                detail={"reason": "invalid_cache_control", "option": "default_cache_control"},
            )
        raw = value.strip()
        public = any(part.split("=")[0].strip().lower() == "public" for part in raw.split(","))
        return CacheControlSpec({"public": True} if public else {}, raw=raw)
    if isinstance(value, Mapping):
        try:
            directives = normalize_directives(value)
            if not directives:
                raise ValueError("default_cache_control needs at least one directive")
        except ValueError as exc:
            raise StartupError(
                f"default_cache_control is invalid: {exc}",
                detail={"reason": "invalid_cache_control", "option": "default_cache_control"},
            ) from exc
        return CacheControlSpec(directives)
    raise StartupError(
        "default_cache_control must be a mapping of Cache-Control directives (or a header string), "
        f"got {type(value).__name__}",
        detail={"reason": "invalid_cache_control", "option": "default_cache_control"},
    )


def _own(cls: type, name: str) -> Any:
    """A controller's own declaration (strict inheritance: subclasses do not inherit it)."""
    return cls.__dict__.get(name)


def _module(policies: Any, name: str) -> Any:
    """The closest module declaration (the owning module, then its routing-tree ancestors), or ``None``."""
    return policies.nearest(name) if policies is not None else None


def compile_http_policies(
    compiled_handlers: dict[tuple[str, str], Any],
    *,
    default_cache_control: CacheControlSpec | None,
    auto_etag: bool,
    global_guards: tuple[type, ...] | list[type],
    logger: Any,
) -> None:
    """Phase 5: attach each route's :class:`HttpPolicy` and warn about risky combinations.

    Closest declaration wins for ``Cache-Control`` (route, controller, the
    owning module and its routing-tree ancestors, then the app default) and for
    ``@etag`` (route, controller, module, then ``auto_etag=``);
    ``@require_if_match()`` applies when declared on any of them. A ``public``
    policy on a route behind guards (module guards included) is logged once as a
    warning.
    """
    public_on_guarded: list[str] = []
    ineffective: list[str] = []
    for (method, path), ch in compiled_handlers.items():
        fn = ch.handler_fn
        cls = ch.controller_cls
        module_policies = getattr(ch, "module_policies", None)
        route_cc = getattr(fn, CACHE_CONTROL_META, None)
        route_etag = getattr(fn, ETAG_META, None)
        spec = route_cc or _own(cls, CACHE_CONTROL_META) or _module(module_policies, CACHE_CONTROL_META)
        spec = spec or default_cache_control
        etag_spec = route_etag or _own(cls, ETAG_META) or _module(module_policies, ETAG_META)
        if etag_spec is None and auto_etag:
            etag_spec = EtagSpec(auto=True)
        needs_if_match = bool(
            getattr(fn, REQUIRE_IF_MATCH_META, False)
            or _own(cls, REQUIRE_IF_MATCH_META)
            or _module(module_policies, REQUIRE_IF_MATCH_META)
        )
        hints = (
            *(_module(module_policies, EARLY_HINTS_META) or ()),
            *(_own(cls, EARLY_HINTS_META) or ()),
            *getattr(fn, EARLY_HINTS_META, ()),
        )
        if spec is None and etag_spec is None and not needs_if_match and not hints:
            continue
        ch.http_policy = HttpPolicy(
            cache_control=None if spec is None else spec.header,
            etag=etag_spec,
            require_if_match=needs_if_match,
            early_hints=tuple(dict.fromkeys(hints)),
        )
        if (route_cc is not None or route_etag is not None) and method not in ("GET", "HEAD"):
            ineffective.append(f"{method} {path}")
        guarded = bool(ch.guards) or bool(global_guards)
        if spec is not None and guarded and "public" in spec.directives and not spec.allow_authenticated:
            public_on_guarded.append(f"{method} {path}")
    for message, routes in (
        (
            "routes behind guards are cached as public: a shared cache may store and replay "
            "one user's response to another; use private=True, no_store=True, or opt in with "
            "allow_authenticated=True",
            public_on_guarded,
        ),
        (
            "@cache_control / @etag on routes that are not GET or HEAD has no effect "
            "(the policy applies to GET and HEAD responses only)",
            ineffective,
        ),
    ):
        if routes:
            text = f"{message} ({', '.join(sorted(routes)[:3])}{', ...' if len(routes) > 3 else ''})"
            logging.getLogger("lauren").warning(text)
            logger.warn(text, context="HttpCaching", routes=sorted(routes))


def check_directives(
    directives: Mapping[str, Any], *, decorator: str, require_any: bool = True
) -> dict[str, Any]:
    """Validate ``@cache_control`` keywords at decoration time (``DecoratorUsageError``).

    ``require_any=False`` lets a single layer consist of switch-offs only
    (``immutable=False``); the merged result of the layers is still checked.
    """
    try:
        normalized = normalize_directives(directives)
        if require_any and not normalized:
            raise ValueError("it needs at least one directive")
    except ValueError as exc:
        raise DecoratorUsageError(
            f"@{decorator}(...): {exc}",
            detail={"decorator": decorator, "reason": "invalid_cache_control"},
        ) from exc
    return normalized


__all__ = [
    "AUTO_ETAG_MAX_SIZE",
    "CacheControlSpec",
    "EtagSpec",
    "HttpPolicy",
    "check_directives",
    "compile_http_policies",
    "finalize_response",
    "parse_default_cache_control",
    "require_if_match",
]

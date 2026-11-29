"""HTTP caching, conditional requests and file delivery (RFC 9110 / 9111).

The public surface of feature F17:

* ``Response.with_etag`` / ``with_last_modified`` / ``with_cache_control`` /
  ``with_vary`` set validators and caching headers on a response. A ``GET`` /
  ``HEAD`` response that carries ``ETag`` / ``Last-Modified`` is answered
  ``304 Not Modified`` automatically when the request's ``If-None-Match`` /
  ``If-Modified-Since`` still match (and ``412`` when ``If-Match`` /
  ``If-Unmodified-Since`` do not).
* ``request.preconditions.check(...)`` is the explicit form, to skip expensive
  work before building the body (:class:`Preconditions`).
* :func:`cache_control` and :func:`etag` declare a caching policy on a route or
  controller, validated at decoration time and applied without reflection.
* :class:`IfMatch` and :func:`require_if_match` give ``PUT`` / ``PATCH`` /
  ``DELETE`` optimistic concurrency (``412`` on a stale tag, ``428`` when the
  header is missing).
* :class:`FileResponse` (what ``Response.file`` returns) sends ``Content-Length``,
  stat-based validators, single byte ranges (``206`` / ``416`` / ``If-Range``)
  and RFC 6266 / 8187 ``Content-Disposition`` filenames.

Example::

    from lauren import IfMatch, Response, cache_control, controller, get, put, require_if_match

    @controller("/articles")
    @cache_control(max_age=60, private=True)
    class Articles:
        @get("/{id:int}")
        async def show(self, id: int, request: Request) -> Response:
            tag = await self.repo.version_tag(id)
            if not_modified := request.preconditions.check(etag=tag):
                return not_modified
            return Response.json(await self.repo.load(id)).with_etag(tag)

        @put("/{id:int}")
        @require_if_match()
        async def update(self, id: int, if_match: IfMatch) -> Response:
            if_match.ensure(await self.repo.version_tag(id))
            ...
"""

from __future__ import annotations

from typing import Any, Callable, TypeVar

from ._http._conditional import (
    Preconditions,
    evaluate_preconditions,
    not_modified_response,
    precondition_failed,
)
from ._http._disposition import content_disposition
from ._http._file import FileResponse, stat_etag
from ._http._policy import AUTO_ETAG_MAX_SIZE, CacheControlSpec, EtagSpec, check_directives
from ._http._validators import (
    EntityTag,
    field_value,
    format_etag,
    format_http_date,
    parse_entity_tags,
    parse_http_date,
    strong_match,
    weak_match,
)
from ._metadata import reject_bare_usage
from .decorators import CACHE_CONTROL_META, ETAG_META, REQUIRE_IF_MATCH_META
from .exceptions import DecoratorUsageError
from .extractors import Extraction, ExtractionMarker
from .types import ExecutionContext

_T = TypeVar("_T")


def _describe(target: object) -> str:
    return str(getattr(target, "__qualname__", None) or repr(target))


def _own_value(target: Any, name: str) -> Any:
    """The target's own declaration: a class reads its ``__dict__`` (strict inheritance)."""
    if isinstance(target, type):
        return target.__dict__.get(name)
    return getattr(target, name, None)


def _attach(decorator: str, target: Any, name: str, value: Any) -> None:
    try:
        setattr(target, name, value)
    except (AttributeError, TypeError) as exc:  # pragma: no cover - read-only targets
        raise DecoratorUsageError(
            f"@{decorator} cannot attach metadata to {target!r}",
            detail={"decorator": decorator, "target": _describe(target), "reason": "not_decoratable"},
        ) from exc


def cache_control(*args: Any, allow_authenticated: bool = False, **directives: Any) -> Callable[[_T], _T]:
    """Declare the ``Cache-Control`` of a route, or of every route of a controller.

    The keywords are the directive names with ``-`` written ``_``:
    ``max_age``, ``s_maxage``, ``stale_while_revalidate``, ``stale_if_error``
    (seconds or ``timedelta``) and ``public``, ``private``, ``no_cache``,
    ``no_store``, ``must_revalidate``, ``proxy_revalidate``, ``immutable``,
    ``no_transform`` (``True``). Contradictions (``public`` with ``private``,
    ``no_store`` with ``max_age``, a negative age) raise
    :class:`~lauren.exceptions.DecoratorUsageError` at decoration time, and
    ``@cache_control`` without parentheses is rejected.

    The header is added to 2xx and ``304`` responses to ``GET`` / ``HEAD`` that
    do not set ``Cache-Control`` themselves; errors never get it. The closest
    declaration wins (route, then controller, then
    ``LaurenFactory.create(default_cache_control=...)``) — a policy is one
    value, not an accumulation. Repeating the decorator on one target merges
    the directives, the later (outer) keyword winning; ``immutable=False``
    drops a directive.

    A ``public`` policy on a route behind guards logs a startup warning: a
    shared cache could replay one user's response to another. Opt in with
    ``allow_authenticated=True`` when the data really is public.
    """
    if args:
        reject_bare_usage("cache_control", args[0])
    if not directives:
        raise DecoratorUsageError(
            "@cache_control(...): it needs at least one directive.",
            detail={"decorator": "cache_control", "reason": "invalid_cache_control"},
        )
    check_directives(directives, decorator="cache_control", require_any=False)

    def decorator(target: _T) -> _T:
        existing = _own_value(target, CACHE_CONTROL_META)
        merged = {**existing.directives, **directives} if existing is not None else directives
        try:
            normalized = check_directives(merged, decorator="cache_control")
        except DecoratorUsageError as exc:
            exc.detail["target"] = _describe(target)  # type: ignore[index]
            raise
        allow = allow_authenticated or (existing is not None and existing.allow_authenticated)
        _attach("cache_control", target, CACHE_CONTROL_META, CacheControlSpec(normalized, allow))
        return target

    return decorator


def etag(
    *args: Any,
    auto: bool = False,
    func: Callable[[Any], str | None] | None = None,
    weak: bool | None = None,
    max_size: int | None = AUTO_ETAG_MAX_SIZE,
) -> Callable[[_T], _T]:
    """Give a route's ``GET`` / ``HEAD`` responses an ``ETag`` when the handler set none.

    ``@etag(auto=True)`` hashes the buffered ``200`` body into a weak tag
    ``W/"<blake2b-128>"`` (streaming responses, and bodies over ``max_size``
    bytes — 1 MiB by default, ``None`` for no limit — are skipped).
    ``@etag(func=fn)`` calls ``fn(response)`` for a cheap tag instead
    (return ``None`` to skip; strong unless ``weak=True``). Exactly one of
    ``auto`` / ``func`` is required. The decorator is also available app-wide
    as ``LaurenFactory.create(auto_etag=True)``.
    """
    if args:
        reject_bare_usage("etag", args[0])
    problem: str | None = None
    if auto == (func is not None):
        problem = "pass exactly one of auto=True or func=callable"
    elif func is not None and not callable(func):
        problem = f"func must be callable, got {type(func).__name__}"
    elif auto and weak is False:
        problem = "an automatic body-hash tag is always weak; drop weak=False"
    elif max_size is not None and (
        isinstance(max_size, bool) or not isinstance(max_size, int) or max_size < 1
    ):
        problem = "max_size must be a positive number of bytes or None"
    if problem is not None:
        raise DecoratorUsageError(
            f"@etag(...): {problem}.",
            detail={"decorator": "etag", "reason": "invalid_etag"},
        )
    spec = EtagSpec(auto=auto, func=func, weak=True if auto else bool(weak), max_size=max_size)

    def decorator(target: _T) -> _T:
        _attach("etag", target, ETAG_META, spec)
        return target

    return decorator


def require_if_match(*args: Any) -> Callable[[_T], _T]:
    """Make the ``If-Match`` header mandatory on a route (or every route of a controller).

    A request without it is answered ``428 Precondition Required``
    (:class:`~lauren.exceptions.PreconditionRequiredError`,
    ``detail={"reason": "if_match_required"}``) before the handler runs. The
    handler then compares the tag with :class:`IfMatch` (``412`` on a stale
    one). Must be written with parentheses.
    """
    if args:
        reject_bare_usage("require_if_match", args[0])

    def decorator(target: _T) -> _T:
        _attach("require_if_match", target, REQUIRE_IF_MATCH_META, True)
        return target

    return decorator


class IfMatch(ExtractionMarker):
    """The request's ``If-Match`` header, for optimistic concurrency.

    Declare it as a handler parameter and compare it with the resource's
    current tag::

        @put("/{id:int}")
        @require_if_match()
        async def update(self, id: int, body: Json[ArticleIn], if_match: IfMatch) -> Response:
            if_match.ensure(await self.repo.version_tag(id))     # 412 when stale
            saved = await self.repo.save(id, body)
            return Response.json(saved.to_dict()).with_etag(saved.version_tag)

    Comparison is the strong one RFC 9110 §13.1.1 mandates: a weak tag never
    matches, and ``*`` matches any existing resource. Without the header
    :attr:`present` is ``False`` and :meth:`matches` / :meth:`ensure` pass —
    add ``@require_if_match()`` to make the header mandatory.
    """

    source = "if_match"

    def __init__(self, value: str | None = None) -> None:
        self._raw = value
        self._star: bool = False
        self._tags: tuple[EntityTag, ...] = ()
        if value is not None:
            self._star, self._tags = parse_entity_tags(value)

    @property
    def present(self) -> bool:
        """Whether the request carried an ``If-Match`` header."""
        return self._raw is not None

    @property
    def star(self) -> bool:
        """Whether the header was ``*`` (any existing representation)."""
        return self._star

    @property
    def tags(self) -> tuple[str, ...]:
        """The listed entity-tags as header text (``'"v1"'``, ``'W/"v2"'``)."""
        return tuple(str(tag) for tag in self._tags)

    def matches(self, tag: str | None, *, weak: bool = False) -> bool:
        """Whether the precondition holds for a resource whose current tag is ``tag``.

        ``None`` means the resource does not exist, which only the absence of
        the header satisfies. ``tag`` may be bare (``v42``) or quoted.
        """
        if self._raw is None:
            return True
        if tag is None:
            return False
        if self._star:
            return True
        current = format_etag(tag, weak=weak)
        return any(strong_match(str(candidate), current) for candidate in self._tags)

    def ensure(self, tag: str | None, *, weak: bool = False) -> None:
        """Raise :class:`~lauren.exceptions.PreconditionFailedError` (``412``) unless :meth:`matches`."""
        if not self.matches(tag, weak=weak):
            raise precondition_failed("If-Match")

    def __repr__(self) -> str:
        return f"IfMatch({self._raw!r})"

    async def extract(self, execution_context: ExecutionContext, extraction: Extraction) -> IfMatch:
        return IfMatch(field_value(execution_context.request.headers, "if-match"))


__all__ = [
    "AUTO_ETAG_MAX_SIZE",
    "EntityTag",
    "FileResponse",
    "IfMatch",
    "Preconditions",
    "cache_control",
    "content_disposition",
    "etag",
    "evaluate_preconditions",
    "format_etag",
    "format_http_date",
    "not_modified_response",
    "parse_http_date",
    "require_if_match",
    "stat_etag",
    "strong_match",
    "weak_match",
]

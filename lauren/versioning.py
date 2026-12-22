"""API versioning and the deprecation lifecycle.

Declare which versions a handler serves with :func:`version` and tell the app where requests
carry the version with ``versioning=``; each version gets its own fully typed handler, chosen
before guards run::

    from lauren import LaurenFactory, Versioning, controller, get, module, version

    @version("1")
    @controller("/users")
    class UsersV1:
        @get("/{id:int}")
        async def show(self, id: int) -> dict:
            return {"name": "Ada Lovelace"}

    @version("2")
    @controller("/users")
    class UsersV2:
        @get("/{id:int}")
        async def show(self, id: int) -> dict:
            return {"first": "Ada", "last": "Lovelace"}

    @module(controllers=[UsersV1, UsersV2])
    class AppModule: ...

    app = LaurenFactory.create(AppModule, versioning=Versioning.uri(default="1"))
    # GET /v1/users/7 and GET /v2/users/7

:func:`deprecated` (and ``Versioning(..., deprecations={...})``) announces a retirement with the
standard ``Deprecation``, ``Sunset`` and ``Link`` response headers and can stop serving the route
after its sunset date. The guide is ``docs/guides/api-versioning.md``.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import fields
from datetime import date, datetime
from typing import Any, TypeVar

from ._metadata import reject_bare_usage
from ._versioning._model import (
    DEPRECATION_META,
    VERSION_META,
    VERSION_NEUTRAL,
    AfterSunset,
    Deprecation,
    VersionNeutral,
    version_problem,
)
from ._versioning._strategies import Versioning
from .exceptions import BadRequestError, DecoratorUsageError, StartupError
from .extractors import Extraction, ExtractionMarker

_T = TypeVar("_T")


def _describe(target: object) -> str:
    return str(getattr(target, "__qualname__", None) or repr(target))


def _carrier(target: Any) -> Any:
    """The object the factory reads method-level markers from: the function inside a descriptor."""
    if isinstance(target, type):
        return target
    if isinstance(target, (staticmethod, classmethod)):
        return target.__func__
    seen: set[int] = set()
    while not callable(target) and hasattr(target, "__wrapped__") and id(target) not in seen:
        seen.add(id(target))
        target = target.__wrapped__
    return target


def _own(target: Any, name: str) -> Any:
    """The target's own declaration: a class reads its ``__dict__`` (strict inheritance)."""
    if isinstance(target, type):
        return target.__dict__.get(name)
    return getattr(_carrier(target), name, None)


def _attach(decorator: str, target: Any, name: str, value: Any) -> None:
    carrier = _carrier(target)
    if not callable(carrier):
        raise DecoratorUsageError(
            f"@{decorator}(...) decorates a route handler, a controller or a module, got {target!r}",
            detail={"decorator": decorator, "target": _describe(target), "reason": "not_decoratable"},
        )
    setattr(carrier, name, value)


def version(*versions: str | VersionNeutral) -> Callable[[_T], _T]:
    """Declare the API version(s) a route, a controller or a module serves.

    ``@version("2")``, ``@version("2", "3")`` or ``@version(VERSION_NEUTRAL)`` (served for every
    version and for requests without one). The **closest declaration wins**: route, then
    controller, then module (``@module(version=...)``), then ``Versioning(default=...)`` — a route
    that declares versions replaces the controller's set. Stacking on one target accumulates.
    On a class the declaration belongs to that class only (a subclass re-declares it).

    Needs ``LaurenFactory.create(..., versioning=Versioning.uri())`` (or another strategy):
    without it, startup fails with ``reason="versioning_disabled"`` — except for
    ``VERSION_NEUTRAL``, which reusable modules may always declare.
    """
    if len(versions) == 1 and not isinstance(versions[0], (str, VersionNeutral)) and callable(versions[0]):
        reject_bare_usage("version", versions[0])
    problem = "it needs at least one version" if not versions else version_problem(versions)
    if problem is not None:
        raise DecoratorUsageError(
            f'@version(...): {problem}; write @version("2") or @version(VERSION_NEUTRAL)',
            detail={"decorator": "version", "reason": "invalid_version", "got": repr(versions)},
        )

    def decorator(target: _T) -> _T:
        existing = _own(target, VERSION_META) or ()
        _attach("version", target, VERSION_META, tuple(dict.fromkeys((*existing, *versions))))
        return target

    return decorator


def deprecated(
    *args: Any,
    on: date | datetime | None = None,
    sunset: date | datetime | None = None,
    link: str | None = None,
    successor: str | Callable[..., Any] | None = None,
    after_sunset: AfterSunset = "serve",
) -> Callable[[_T], _T]:
    """Announce the retirement of a route, a controller or a module.

    Every response of the route — errors included — carries ``Deprecation`` (from ``on``, RFC
    9745), ``Sunset`` (from ``sunset``, RFC 8594) and ``Link`` headers: ``rel="deprecation"`` for
    ``link`` and ``rel="successor-version"`` for ``successor``, a route name or handler reference
    whose URL is built with the request's own path parameters. ``after_sunset`` is ``"serve"``,
    ``"warn"`` (one log line per route) or ``"gone"`` (410 once ``sunset`` has passed). With no
    arguments it only marks the operation ``deprecated`` in OpenAPI, like ``deprecated=True``.

    The closest declaration wins as a whole (route, controller, module, then
    ``Versioning(deprecations=...)``). Stacking on one target combines the arguments; giving one
    argument two values raises :class:`~lauren.exceptions.DecoratorUsageError`. It works with or
    without ``versioning=``. See :class:`Deprecation` for the fields.
    """
    if args:
        reject_bare_usage("deprecated", args[0])
    given = {
        name: value
        for name, value in {"on": on, "sunset": sunset, "link": link, "successor": successor}.items()
        if value is not None
    }
    if after_sunset != "serve":
        given["after_sunset"] = after_sunset

    def build(values: dict[str, Any], target: object = None) -> Deprecation:
        try:
            return Deprecation(**values)
        except StartupError as exc:
            detail = {**(exc.detail or {}), "decorator": "deprecated"}
            if target is not None:
                detail["target"] = _describe(target)
            raise DecoratorUsageError(f"@deprecated(...): {exc.message}", detail=detail) from None

    if "after_sunset" not in given or sunset is not None:
        build(given)  # fail on the decorator's own line; "gone" alone may stack over a sunset

    def decorator(target: _T) -> _T:
        existing = _own(target, DEPRECATION_META)
        merged = dict(given)
        if existing is not None:
            for item in fields(Deprecation):
                before = getattr(existing, item.name)
                if before == item.default:
                    continue
                if item.name in given and given[item.name] != before:
                    raise DecoratorUsageError(
                        f"@deprecated is applied twice to {_describe(target)} with different {item.name}= values",
                        detail={
                            "decorator": "deprecated",
                            "target": _describe(target),
                            "option": item.name,
                            "reason": "conflicting_deprecation",
                        },
                    )
                merged[item.name] = before
        _attach("deprecated", target, DEPRECATION_META, build(merged, target))
        return target

    return decorator


class ApiVersion(str, ExtractionMarker):
    """The API version serving this request, as a handler parameter.

    ``async def orders(self, v: ApiVersion)`` receives a string (``v == "3"``) — handy when one
    handler serves several versions. Declare ``ApiVersion | None`` on a ``VERSION_NEUTRAL`` route,
    where a request may have none; a required one then answers 400, or fails startup
    (``reason="api_version_unavailable"``) where no version can ever be known. The same value is
    ``request.api_version`` and ``ExecutionContext.api_version``.
    """

    source = "api_version"

    async def extract(self, execution_context: Any, extraction: Extraction) -> object:
        value = execution_context.api_version
        if value is not None:
            return value  # a plain str: msgspec and orjson refuse str subclasses
        if extraction.has_default:
            return extraction.default
        raise BadRequestError("this request needs an API version", detail={"reason": "api_version_required"})


__all__ = [
    "VERSION_NEUTRAL",
    "ApiVersion",
    "Deprecation",
    "Versioning",
    "deprecated",
    "version",
]

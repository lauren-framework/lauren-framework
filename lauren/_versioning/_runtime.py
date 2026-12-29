"""Factory hooks and request-time selection for API versioning (private).

``LaurenFactory.create`` builds one :class:`VersionRuntime` per app:

1. Phase 5 asks :meth:`VersionRuntime.expand` for the ``(route, version, path)`` triples of every
   handler (closest declaration wins; checked against the ``versioning=`` option);
2. once route names exist, :meth:`VersionRuntime.finish` folds deprecations, ``Vary`` and version
   reporting into one :class:`VersionPolicy` per route that needs any;
3. at request time :meth:`VersionRuntime.find` replaces the plain router lookup of apps whose
   versions share a path (every strategy but ``uri``).

The router keeps one route tree per version, each completed with the version-neutral routes, so
selection is one extraction, one dict lookup and one ordinary route lookup. Apps without
``versioning=`` never reach this module after startup.
"""

from __future__ import annotations

import dataclasses
import logging
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, NamedTuple

from .._routing._versions import VersionNode, allowed_by_version
from ..exceptions import (
    GoneError,
    HTTPError,
    MethodNotAllowedError,
    OpenAPISchemaError,
    RouteNotFoundError,
    StartupError,
)
from ._model import DEPRECATION_META, VERSION_META, Deprecation, _utcnow, natural_key

if TYPE_CHECKING:
    from ._strategies import WireVersion

#: Placeholder of per-version document URLs (``openapi_url="/openapi/{version}.json"``).
VERSION_PLACEHOLDER = "{version}"
#: Template combinations :meth:`VersionRuntime._served` remembers (an app rarely has more than routes).
_MAX_SERVED = 1024


class _Served(NamedTuple):
    """What the versions answer at one path, in release order."""

    versions: tuple[str, ...]
    #: Allowed method → the versions that answer it.
    by_method: dict[str, tuple[str, ...]]


# ---------------------------------------------------------------------------
# Per-route policy
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class VersionPolicy:
    """What a route adds to its responses, precomputed at startup."""

    label: str
    #: ``Deprecation`` / ``Sunset`` / ``api-*-versions``; a header the handler set itself wins.
    headers: tuple[tuple[str, str], ...] = ()
    vary: tuple[str, ...] = ()
    links: tuple[str, ...] = ()
    #: The successor's ``NamedRoute`` (its URL needs the request's path parameters).
    successor: Any = None
    #: ``after_sunset`` when it changes anything (``"warn"`` / ``"gone"``), with the sunset timestamp.
    after_sunset: str | None = None
    sunset: float = 0.0
    sunset_text: str = ""
    clock: Any = _utcnow
    logger: Any = None
    _warned: bool = field(default=False, repr=False)

    def enter(self, request: Any) -> None:
        """Before the route runs: refuse (410) or report a request after the sunset date."""
        if self.after_sunset is None or self.clock().timestamp() < self.sunset:
            return
        if self.after_sunset == "gone":
            raise GoneError(
                "this API route has been retired", detail={"reason": "sunset", "sunset": self.sunset_text}
            )
        if not self._warned:
            self._warned = True
            message = f"{self.label} is still called after its sunset date ({self.sunset_text})"
            logging.getLogger("lauren").warning(message)
            if self.logger is not None:
                self.logger.warn(message, context="Versioning", route=self.label)

    def apply(self, request: Any, response: Any) -> Any:
        """The response with this route's version headers (a copy: handlers may share responses)."""
        from .._http._cache_control import merge_vary
        from ..types import MutableHeaders

        headers = MutableHeaders._of(response.headers.raw())
        for name, value in self.headers:
            if name not in headers:
                headers.set(name, value)
        for link in self.links:
            headers.append("link", link)
        if self.successor is not None:
            url = self._successor_url(request)
            if url is not None:
                headers.append("link", f'<{url}>; rel="successor-version"')
        if self.vary:
            headers.set("vary", merge_vary(headers.getall("vary"), self.vary))
        return response._clone(headers=headers)

    def _successor_url(self, request: Any) -> str | None:
        """The successor's URL for this request, ``None`` when its template refuses a value.

        A stricter successor (``{id:int}`` after ``{id}``) has no URL for some old ones; the link
        is then left out rather than pointing nowhere.
        """
        from .._urls._registry import target_url

        route = self.successor
        names = route.param_names
        params = {k: v for k, v in (*request.path_params.items(), *request.host_params.items()) if k in names}
        try:
            return str(target_url(request, route, params))
        except ValueError:
            return None


# ---------------------------------------------------------------------------
# Path shapes: "the same path" across versions, whatever the parameters are called
# ---------------------------------------------------------------------------


def _shape(path: str) -> tuple[str, ...]:
    out: list[str] = []
    for segment in path.strip("/").split("/"):
        if segment.startswith("{"):
            out.append("**" if segment.startswith("{*") or segment.endswith(":path}") else "*")
        elif segment:
            out.append(segment)
    return tuple(out)


def _overlap(a: Sequence[str], b: Sequence[str]) -> bool:
    """Whether some request path matches both shapes."""
    for left, right in zip(a, b):
        if left == "**" or right == "**":
            return True
        if left != right and "*" not in (left, right):
            return False
    longer = a if len(a) > len(b) else b
    shorter = min(len(a), len(b))
    return len(a) == len(b) or (len(longer) == shorter + 1 and longer[-1] == "**")


# ---------------------------------------------------------------------------
# The app's runtime
# ---------------------------------------------------------------------------


class VersionRuntime:
    """The ``versioning=`` option of one app, compiled."""

    def __init__(self, config: Any, *, logger: Any) -> None:
        #: Strategies whose vendor media types :meth:`plain_accept` translates.
        self._vendors: tuple[Any, ...] = ()
        if config is not None:
            from ._strategies import VendorStrategy, Versioning

            if not isinstance(config, Versioning):
                raise StartupError(
                    f"versioning= expects Versioning.uri() or another strategy, got {config!r}",
                    detail={"reason": "invalid_versioning", "got": repr(config)},
                )
            self._vendors = tuple(s for s in config.strategies if isinstance(s, VendorStrategy))
        self.config: Versioning | None = config
        #: Versions share their path (every strategy but ``uri``): the router keeps one tree each.
        self.same_path = config is not None and not config.is_uri
        #: Known versions in release order (``supported``, else natural order); set by :meth:`finish`.
        self.versions: tuple[str, ...] = ()
        self._logger = logger
        self._seen: dict[str, None] = {}
        #: ``(controller, route, version)`` → the path without the version segment.
        self._bases: dict[tuple[type, Any, str | None], str] = {}
        self._router: Any = None
        self._vary: tuple[str, ...] = (
            tuple(dict.fromkeys(name for s in config.strategies for name in s.vary)) if config else ()
        )
        self._deprecations: dict[int, tuple[Deprecation, list[str]]] = {}
        #: What the versions answer where a path reaches these route templates (see :meth:`_served`).
        self._served_at: dict[tuple[VersionNode, ...], _Served] = {}

    # -- Phase 5: declarations ----------------------------------------------------

    def _resolve(self, label: str, *levels: Any) -> tuple[str | None, ...]:
        """The versions of one route: the first level that declares any (``None``: neutral)."""
        declared = next((level for level in levels if level), None)
        config = self.config
        if config is None:
            versions = [v for v in declared or () if isinstance(v, str)]
            if versions:
                raise StartupError(
                    f"{label} declares @version({', '.join(map(repr, versions))}) but versioning is not "
                    "enabled; pass versioning=Versioning.uri() (or another strategy) to LaurenFactory.create",
                    detail={"reason": "versioning_disabled", "handler": label, "versions": versions},
                )
            return (None,)
        if declared is None:
            return (config.default,)
        out: list[str | None] = []
        for item in declared:
            if not isinstance(item, str):
                out.append(None)
                continue
            if config.supported is not None and item not in config.supported:
                raise StartupError(
                    f"{label} declares version {item!r}, which is not in supported={list(config.supported)}",
                    detail={
                        "reason": "unsupported_version_declared",
                        "handler": label,
                        "version": item,
                        "supported": list(config.supported),
                    },
                )
            self._seen[item] = None
            out.append(item)
        return tuple(out)

    def _segment(self, version: str | None) -> str:
        """The path piece of ``version`` (``""`` unless versions are path segments)."""
        if version is None or self.config is None:
            return ""
        from ._strategies import UriStrategy

        strategy = self.config.strategies[0]
        return strategy.segment(version) if isinstance(strategy, UriStrategy) else ""

    def expand(
        self, composer: Any, controller: type, prefix: str, fn: Any, policies: Any, routes: Iterable[Any]
    ) -> Iterator[tuple[Any, str | None, str]]:
        """``(route metadata, version, final path)`` of every route ``fn`` registers."""
        versions = self._resolve(
            f"{controller.__name__}.{fn.__name__}",
            getattr(fn, VERSION_META, None),
            controller.__dict__.get(VERSION_META),
            policies.nearest(VERSION_META),
        )
        for meta in routes:
            for version in versions:
                path = composer.http_path(controller, prefix, meta.path, self._segment(version))
                self._bases[controller, meta, version] = (
                    composer.http_path(controller, prefix, meta.path) if self._segment(version) else path
                )
                yield meta, version, path

    def expand_gateways(self, gateways: Iterable[type], graph: Any) -> Iterator[tuple[type, str | None, str]]:
        """``(gateway, version, path segment)``: gateways are versioned by path only."""
        for cls in gateways:
            own = cls.__dict__.get(VERSION_META)
            if DEPRECATION_META in cls.__dict__:
                raise StartupError(
                    f"WebSocket gateway {cls.__name__} declares @deprecated, but a handshake has no response "
                    "to announce it on; send an event to connected clients instead",
                    detail={"reason": "gateway_deprecation_unsupported", "gateway": cls.__name__},
                )
            nearest = graph.policies_for(graph.module_for_controller(cls)).nearest(VERSION_META)
            if self.same_path:
                if any(isinstance(v, str) for v in own or ()):
                    raise StartupError(
                        f"WebSocket gateway {cls.__name__} declares @version, but gateways are versioned "
                        "by path only (Versioning.uri); give each version its own gateway path",
                        detail={"reason": "gateway_version_unsupported", "gateway": cls.__name__},
                    )
                yield cls, None, ""
                continue
            for version in self._resolve(cls.__name__, own, nearest):
                yield cls, version, self._segment(version)

    def known_versions(self) -> tuple[str, ...]:
        """Every version of the app in release order (call once all routes are expanded)."""
        config = self.config
        if config is None:
            return ()
        if config.supported is not None:
            return config.supported
        seen = {*self._seen, *([config.default] if config.default is not None else [])}
        return tuple(sorted(seen, key=natural_key))

    # -- end of Phase 5: policies --------------------------------------------------

    def query_for(self, version: str | None) -> tuple[tuple[str, str], ...]:
        """The query parameters a URL needs to reach ``version`` (``Versioning.query``)."""
        if version is None or self.config is None:
            return ()
        for strategy in self.config.strategies:
            wire = strategy.wire(version)
            if wire is not None and wire.location == "query":
                return ((wire.name, wire.value),)
        return ()

    def wire_for(self, version: str | None) -> WireVersion | None:
        """How a client asks for ``version`` (``None``: nothing to send, or an opaque extractor)."""
        if version is None or self.config is None:
            return None
        wires = (strategy.wire(version) for strategy in self.config.strategies)
        return next((wire for wire in wires if wire is not None), None)

    def _deprecation(self, ch: Any) -> Deprecation | None:
        found = (
            getattr(ch.handler_fn, DEPRECATION_META, None)
            or ch.controller_cls.__dict__.get(DEPRECATION_META)
            or (ch.module_policies.nearest(DEPRECATION_META) if ch.module_policies is not None else None)
        )
        if found is None and self.config is not None and ch.version is not None:
            found = self.config.deprecations.get(ch.version)
        return found

    def finish(
        self, handlers: Mapping[Any, Any], gateways: Mapping[Any, Any], table: Any, router: Any
    ) -> None:
        """Compile every route's :class:`VersionPolicy` (needs the route names)."""
        self._router = router
        self.versions = self.known_versions()
        if self.same_path:
            for version in self.versions:
                router.add_version(version)
        params = {
            entry.handler_key: {*entry.param_names, *entry.host_param_names} for entry in router.routes()
        }
        config = self.config
        if config is not None:
            unknown = sorted(set(config.deprecations).difference(self.versions))
            if unknown:
                raise StartupError(
                    f"versioning deprecations name unknown version(s) {', '.join(map(repr, unknown))}; "
                    f"known: {', '.join(map(repr, self.versions)) or 'none'}",
                    detail={"reason": "invalid_deprecation", "versions": unknown},
                )
        self._check_api_version_params(handlers, gateways)
        routes = {
            key: ch
            for key, ch in handlers.items()
            if not str(getattr(ch.route_meta, "name", None) or "").startswith("_lauren.")
        }
        for ch in routes.values():
            ch.deprecation = self._deprecation(ch)
        by_path: dict[tuple[str | None, tuple[str, ...]], list[Any]] = {}
        shapes: dict[Any, tuple[str, ...]] = {}
        for key, ch in routes.items():
            shapes[key] = _shape(
                self._bases.get((ch.controller_cls, ch.route_meta, ch.version), ch.path_template)
            )
            by_path.setdefault((ch.host, shapes[key]), []).append(ch)
        versioned_shapes = {shapes[key] for key, ch in routes.items() if ch.version is not None}
        for key, ch in routes.items():
            headers: list[tuple[str, str]] = []
            links: list[str] = []
            successor = None
            deprecation = ch.deprecation
            label = f"{ch.route_meta.method} {ch.path_template}" + (
                f" (version {ch.version})" if ch.version is not None and self.same_path else ""
            )
            if deprecation is not None:
                headers.extend(deprecation.headers())
                link = deprecation.link_header()
                if link is not None:
                    links.append(link)
                if deprecation.successor is not None:
                    successor = self._successor(
                        key, ch, deprecation.successor, table, routes, label, params[key]
                    )
                self._note_past_sunset(deprecation, label)
            if config is not None and config.report:
                headers.extend(self._report(by_path[ch.host, shapes[key]]))
            varies = self.same_path and (
                ch.version is not None or any(_overlap(shapes[key], other) for other in versioned_shapes)
            )
            after = deprecation.after_sunset if deprecation is not None else "serve"
            if not (headers or links or successor or (varies and self._vary) or after != "serve"):
                continue
            sunset_at = deprecation.sunset_at if deprecation is not None else None
            ch.version_policy = VersionPolicy(
                label,
                tuple(headers),
                self._vary if varies else (),
                tuple(links),
                successor,
                after if after != "serve" else None,
                sunset_at.timestamp() if sunset_at is not None else 0.0,
                sunset_at.isoformat() if sunset_at is not None else "",
                config.clock if config is not None else _utcnow,
                self._logger,
            )
        for deprecation, labels in self._deprecations.values():
            message = (
                f"{len(labels)} route(s) past their sunset date {deprecation.sunset} are still served "
                f"(e.g. {', '.join(labels[:3])}); remove them or set after_sunset='gone'"
            )
            logging.getLogger("lauren").warning(message)
            self._logger.warn(message, context="Versioning", routes=labels)

    def _check_api_version_params(self, handlers: Mapping[Any, Any], gateways: Mapping[Any, Any]) -> None:
        """A required ``ApiVersion`` where no request can ever have a version is a mistake."""
        if self.same_path:
            handlers = {}
        found = [
            (ch.controller_cls, ch.handler_fn.__name__, ext)
            for ch in handlers.values()
            if ch.version is None
            for ext in ch.extractions
        ]
        for gateway in gateways.values():
            if gateway.version is None:
                plans = [gateway.on_connect_extractions, gateway.on_disconnect_extractions]
                plans += [gateway.on_error_extractions, *(m.extractions for m in gateway.messages.values())]
                found.extend((gateway.controller_cls, "gateway", ext) for plan in plans for ext in plan)
        for cls, name, ext in found:
            if ext.source == "api_version" and not ext.has_default:
                raise StartupError(
                    f"{cls.__name__}.{name}: parameter {ext.name!r} needs an ApiVersion, but the route has no "
                    "version; declare @version(...) or annotate it ApiVersion | None",
                    detail={
                        "reason": "api_version_unavailable",
                        "handler": f"{cls.__name__}.{name}",
                        "parameter": ext.name,
                    },
                )

    def _note_past_sunset(self, deprecation: Deprecation, label: str) -> None:
        at = deprecation.sunset_at
        clock = self.config.clock if self.config is not None else _utcnow
        if at is not None and deprecation.after_sunset == "serve" and at <= clock():
            self._deprecations.setdefault(id(deprecation), (deprecation, []))[1].append(label)

    def _report(self, siblings: Sequence[Any]) -> list[tuple[str, str]]:
        """The ``api-*-versions`` headers of one path (a path without versions: the whole app's)."""
        assert self.config is not None
        present = {ch.version for ch in siblings if ch.version is not None}
        if present:
            retired = {ch.version for ch in siblings if ch.version is not None and ch.deprecation is not None}
        else:
            present, retired = set(self.versions), set(self.config.deprecations)
        out = []
        for name, members in (("api-supported-versions", present), ("api-deprecated-versions", retired)):
            listed = [v for v in self.versions if v in members]
            if listed:
                out.append((name, ", ".join(listed)))
        return out

    def _successor(
        self,
        key: Any,
        ch: Any,
        target: Any,
        table: Any,
        routes: Mapping[Any, Any],
        label: str,
        params: set[str],
    ) -> Any:
        """The route a ``successor=`` names: of several versions, the next one still current."""

        def fail(why: str, reason: str = "unknown_successor") -> StartupError:
            name = target if isinstance(target, str) else getattr(target, "__qualname__", repr(target))
            return StartupError(
                f"{label} is deprecated with successor={name!r}: {why}",
                detail={"reason": reason, "route": label, "successor": str(name)},
            )

        try:
            found = [r for r in table.http_candidates(target) if r.key != key]
        except (LookupError, TypeError) as exc:
            raise fail(str(exc)) from None
        if not found:
            raise fail("it names the deprecated route itself")
        if len({r.version for r in found}) > 1:
            order = {v: i for i, v in enumerate(self.versions)}
            own = order.get(ch.version, -1)
            later = [r for r in found if r.version is not None and order.get(r.version, -1) > own]
            current = [r for r in later if routes[r.key].deprecation is None]
            pool = current or later or [r for r in found if r.version is None]
            if not pool:
                raise fail(f"it has no version after {ch.version!r}")
            nearest = min(order.get(r.version, -1) for r in pool)
            found = [r for r in pool if order.get(r.version, -1) == nearest]
        if len(found) > 1:
            found = [r for r in found if r.method == ch.route_meta.method] or found
        if len(found) > 1:
            raise fail("it names several routes; use a route name (name=)")
        route = found[0]
        missing = sorted(route.param_names.difference(params))
        if missing:
            raise fail(
                f"{route.label} needs path parameter(s) {', '.join(map(repr, missing))} the deprecated route "
                "does not have; use link= instead",
                "invalid_deprecation",
            )
        return route

    # -- request time ---------------------------------------------------------------

    def find(self, request: Any, path: str) -> tuple[Any, dict[str, str], Mapping[str, str]]:
        """Route ``request`` within the version it asks for (same-path strategies only).

        Raises what :meth:`Router.find` raises, or the unsupported-version error.
        """
        config = self.config
        assert config is not None
        wanted: tuple[str, ...] = ()
        strategy = config.strategies[0]
        for candidate in config.strategies:
            wanted = candidate.candidates(request)
            if wanted:
                strategy = candidate
                break
        asked = bool(wanted)
        if not wanted and config.default is not None:
            wanted = (config.default,)
        router, method = self._router, request.method.upper()
        host = request.host if router.has_hosts else None
        refused: MethodNotAllowedError | None = None
        known = False
        for version in wanted:
            tree = router.version_tree(version)
            if tree is None:
                continue
            known = True
            try:
                found = _lookup(tree, method, path, host)
            except MethodNotAllowedError as exc:
                refused = refused or exc
            except RouteNotFoundError:
                continue
            else:
                request._api_version = version
                return found
        if not known:
            # No version, or one no route declares: only version-neutral routes answer.
            try:
                return _lookup(router, method, path, host)
            except MethodNotAllowedError as exc:
                refused = exc
            except RouteNotFoundError:
                pass
        raise self._refusal(method, path, host, strategy, wanted, refused, known, asked)

    def _refusal(
        self,
        method: str,
        path: str,
        host: str | None,
        strategy: Any,
        wanted: Sequence[str],
        refused: MethodNotAllowedError | None,
        known: bool,
        asked: bool,
    ) -> HTTPError:
        """Why nothing matched: 405 in the requested version, an unsupported version, or a 404."""
        served = self._served(path, host)
        vary = [("vary", ", ".join(self._vary))] if self._vary and served is not None else None
        if method == "OPTIONS" and served is not None and not (known and asked):
            # A CORS preflight or a capability query carries no version: every version's methods.
            union = sorted({*served.by_method, *(refused.allow if refused else ())})
            return MethodNotAllowedError(f"{method} not allowed for {path}", allow=union, headers=vary)
        serving = served.by_method.get(method) if served is not None else None
        if refused is not None and (known or not serving):
            return MethodNotAllowedError(str(refused), allow=refused.allow, headers=vary)
        if served is None:
            return RouteNotFoundError(f"No route matches {method} {path}")
        assert self.config is not None
        supported = list(serving or served.versions)
        requested = wanted[0] if wanted else None
        message = (
            f"API version {requested!r} is not supported here"
            if requested is not None
            else "this request needs an API version"
        )
        from ._strategies import UNSUPPORTED_ERRORS  # loaded with the ``Versioning`` in ``config``

        error = UNSUPPORTED_ERRORS[self.config.on_unsupported or strategy.status]
        return error(
            f"{message}; supported: {', '.join(supported)}",
            detail={"reason": "unsupported_version", "requested": requested, "supported": supported},
            headers=vary,
        )

    def _served(self, path: str, host: str | None) -> _Served | None:
        """What each version answers at ``path``, ``None`` when no version has it.

        The answer depends only on the route templates the path reaches, so it is worked out once
        for each combination of them: the cost of a refusal does not grow with the versions.
        """
        nodes = self._router.version_nodes(path, host)
        if not nodes:
            return None
        served = self._served_at.get(nodes)
        if served is None:
            allowed = allowed_by_version(nodes)
            versions = tuple(version for version in self.versions if version in allowed)
            by_method: dict[str, list[str]] = {}
            for version in versions:
                for method in allowed[version]:
                    by_method.setdefault(method, []).append(version)
            served = _Served(versions, {method: tuple(found) for method, found in by_method.items()})
            if len(self._served_at) < _MAX_SERVED:
                self._served_at[nodes] = served
        return served

    def plain_accept(self, header: str | None) -> str | None:
        """``Accept`` for response negotiation: vendor version types read as what they stand for."""
        if header:
            for strategy in self._vendors:
                header = strategy.plain_accept(header)
        return header

    # -- documents ------------------------------------------------------------------

    def expand_documents(self, config: Any) -> tuple[Any, dict[str, dict[str, str]]]:
        """``OpenAPIConfig`` with ``{version}`` in ``url`` expanded to one document per version.

        The second value is the version selector of each docs page (page path → version → path). A docs UI without an explicit ``document`` serves the default (else the newest) version at
        its own path and every version at ``<path>/<version>``.
        """
        if not config.url or VERSION_PLACEHOLDER not in config.url:
            return config, {}
        versions = self.known_versions()
        if not versions:
            raise OpenAPISchemaError(
                f"the OpenAPI url {config.url!r} has a {{version}} placeholder but the app has no versions; "
                "pass versioning=Versioning.uri(default='1') (or supported=[...]) to LaurenFactory.create",
                detail={"reason": "no_api_versions", "url": config.url},
            )
        from ..openapi import OpenAPIDocument

        urls = {v: config.url.replace(VERSION_PLACEHOLDER, v) for v in versions}
        assert self.config is not None
        primary = self.config.default if self.config.default is not None else versions[-1]
        uis: list[Any] = []
        selectors: dict[str, dict[str, str]] = {}
        for ui in config.ui:
            if ui.document is not None:
                uis.append(ui)
                continue
            pages = {v: ui.path if v == primary else f"{ui.path.rstrip('/')}/{v}" for v in versions}
            for version in (primary, *(v for v in versions if v != primary)):
                uis.append(dataclasses.replace(ui, path=pages[version], document=urls[version]))
                selectors[pages[version]] = pages
        expanded = dataclasses.replace(
            config,
            url=None,
            documents=(
                *config.documents,
                *(OpenAPIDocument(url=url, versions=(version,)) for version, url in urls.items()),
            ),
            ui=tuple(uis),
        )
        return expanded, selectors

    def manifest_section(self) -> dict[str, Any] | None:
        """The manifest's ``versioning`` section (``None`` for an app without versioning)."""
        config = self.config
        if config is None:
            return None
        return {
            "strategies": [strategy.describe() for strategy in config.strategies],
            "default": config.default,
            "versions": list(self.versions),
            "report": config.report,
            "deprecations": {
                version: {
                    "on": str(item.on) if item.on is not None else None,
                    "sunset": str(item.sunset) if item.sunset is not None else None,
                    "after_sunset": item.after_sunset,
                }
                for version, item in sorted(config.deprecations.items(), key=lambda kv: natural_key(kv[0]))
            },
        }


def _lookup(
    router: Any, method: str, path: str, host: str | None
) -> tuple[Any, dict[str, str], Mapping[str, str]]:
    if router.has_hosts:
        found: tuple[Any, dict[str, str], Mapping[str, str]] = router.find_host(method, path, host)
        return found
    entry, params = router.find(method, path)
    return entry, params, {}


__all__ = ["VERSION_PLACEHOLDER", "VersionPolicy", "VersionRuntime"]

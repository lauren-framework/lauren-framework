"""The per-app route-name registry and :class:`UrlBuilder` (private).

``LaurenFactory.create`` builds one :class:`RouteTable` per app at the end of
Phase 5 (HTTP routes and WebSocket gateways, which are separate namespaces)
and binds it into the app's :class:`UrlBuilder`. Lookups are dict reads; a
URL is a join over the route's precompiled :class:`UrlTemplate`.

Naming rules:

* An explicit name is ``[module name.][controller name.]route name`` — the
  module and controller parts appear when those declare ``name=``.
* A route without ``name=`` gets the derived name ``ControllerClass.method``
  when its handler has exactly one route on that controller (``Lauren`` app
  routes use the function name). Derived names are never namespaced.
* Explicit names must be unique (``RouterConflictError``,
  ``reason="duplicate_route_name"``). An explicit name shadows an equal
  derived one; derived names shared by several routes (same class name in two
  modules) are left ambiguous — looking them up raises — instead of failing
  apps that never build URLs.
* API versions are a separate axis: a name must be unique *per version*, so
  ``users.show`` may name the version 1 and the version 2 route. Of several
  versions, a lookup picks ``version=``, else the current request's version,
  else the default version, else the version-neutral route.
"""

from __future__ import annotations

import difflib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from ..exceptions import RouterConflictError
from ._template import UrlTemplate
from ._url import DEFAULT_PORTS, HTTP_TO_WS, URL, compose_origin, encode_query, join_root, parse_authority


@dataclass(frozen=True, slots=True)
class NamedRoute:
    """One HTTP route or WebSocket gateway, as the URL builder sees it."""

    #: Full name, or ``None`` when the route has none.
    name: str | None
    #: ``name=`` as declared on the route / gateway decorator.
    local_name: str | None
    method: str
    path_template: str
    template: UrlTemplate
    #: The handler function (HTTP) or the gateway class (WebSocket).
    handler: Any
    #: The controller / gateway class.
    owner: type
    host: str | None = None
    host_pattern: Any = None
    #: API version (``None``: version-neutral), the query that selects it, and the compiled handler's key.
    version: str | None = None
    query: tuple[tuple[str, str], ...] = ()
    key: Any = None

    @property
    def param_names(self) -> frozenset[str]:
        """Path and host parameter names."""
        hosts = self.host_pattern.param_names if self.host_pattern is not None else ()
        return self.template.param_names.union(hosts)

    def expand(self, params: Mapping[str, Any]) -> str:
        """Expand path parameters while permitting separately bound host labels."""
        host_names = self.host_pattern.param_names if self.host_pattern is not None else ()
        return self.template.expand(
            {k: v for k, v in params.items() if k not in host_names}, label=self.label
        )

    def href(self, params: Mapping[str, Any]) -> str:
        """:meth:`expand` plus the query parameter that selects the route's version, if any."""
        path = self.expand(params)
        return f"{path}?{'&'.join(encode_query(self.query))}" if self.query else path

    def host_for(self, params: Mapping[str, Any]) -> str | None:
        """Format a routed host, reporting missing labels as parameter errors."""
        if self.host_pattern is None:
            return None
        try:
            return self.host_pattern.build(params)
        except KeyError as exc:
            raise ValueError(f"route {self.label!r}: {exc.args[0]}") from None

    @property
    def label(self) -> str:
        return self.name or f"{self.method} {self.path_template} ({self.owner.__name__})"


@dataclass(frozen=True, slots=True)
class RouteSpec:
    """A compiled route, before naming."""

    method: str
    path_template: str
    handler: Any
    owner: type
    #: Full explicit name, or ``None``.
    explicit: str | None
    local_name: str | None
    #: Derived name candidate, or ``None`` (multi-route handler).
    derived: str | None
    segments: tuple[Any, ...] | None = None
    host: str | None = None
    host_pattern: Any = None
    version: str | None = None
    query: tuple[tuple[str, str], ...] = ()
    key: Any = None


def _target_origin(entry: NamedRoute, params: Mapping[str, Any], origin: str) -> str:
    """Use a route's compiled host, retaining the base scheme and public port."""
    host = entry.host_for(params)
    if host is None:
        return origin
    if not origin:
        raise RuntimeError("absolute host-routed URLs need public_base_url= on LaurenFactory.create")
    scheme, _, authority = origin.partition("://")
    parsed = parse_authority(authority)
    assert parsed is not None
    return compose_origin(scheme, host, parsed[1] or DEFAULT_PORTS[scheme])


def _describe(spec: RouteSpec | NamedRoute) -> str:
    target = getattr(spec.handler, "__qualname__", None) or spec.owner.__name__
    version = f", version {spec.version}" if spec.version is not None else ""
    return f"{target} ({spec.method} {spec.path_template}{version})"


def _unwrap_chain(handler: Any) -> list[Any]:
    """The handler plus every object in its ``__wrapped__`` chain."""
    chain: list[Any] = []
    seen: set[int] = set()
    current = handler
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        chain.append(current)
        current = getattr(current, "__wrapped__", None)
    return chain


class _Namespace:
    """Names → routes for one namespace (HTTP or WebSocket)."""

    __slots__ = ("kind", "by_name", "ambiguous", "routes")

    def __init__(self, kind: str, specs: list[RouteSpec], *, log: Callable[[str], None]) -> None:
        self.kind = kind
        explicit: dict[tuple[str, str | None], list[RouteSpec]] = {}
        derived: dict[tuple[str, str | None], list[RouteSpec]] = {}
        for spec in specs:
            if spec.explicit is not None:
                explicit.setdefault((spec.explicit, spec.version), []).append(spec)
            elif spec.derived is not None:
                derived.setdefault((spec.derived, spec.version), []).append(spec)
        for (name, _), owners in explicit.items():
            if len(owners) > 1:
                handlers = [_describe(spec) for spec in owners]
                raise RouterConflictError(
                    f"{kind} route name {name!r} is used by {len(owners)} routes: {', '.join(handlers)}",
                    detail={
                        "reason": "duplicate_route_name",
                        "name": name,
                        "kind": kind,
                        "handlers": handlers,
                    },
                )
        names: dict[int, str | None] = {}
        self.ambiguous: dict[str, tuple[str, ...]] = {}
        for spec in specs:
            names[id(spec)] = spec.explicit
        explicit_names = {name for name, _ in explicit}
        for (name, _), owners in derived.items():
            if name in explicit_names:
                log(f"derived {kind} route name {name!r} is shadowed by an explicit name= and not assigned")
                continue
            if len(owners) > 1:
                self.ambiguous[name] = self.ambiguous.get(name, ()) + tuple(
                    _describe(spec) for spec in owners
                )
                log(
                    f"derived {kind} route name {name!r} is shared by {len(owners)} routes and not assigned; "
                    "give them explicit name= values to build URLs by name"
                )
                continue
            names[id(owners[0])] = name
        self.routes: tuple[NamedRoute, ...] = tuple(
            NamedRoute(
                name=names[id(spec)],
                local_name=spec.local_name,
                method=spec.method,
                path_template=spec.path_template,
                template=UrlTemplate(spec.path_template, segments=spec.segments),
                handler=spec.handler,
                owner=spec.owner,
                host=spec.host,
                host_pattern=spec.host_pattern,
                version=spec.version,
                query=spec.query,
                key=spec.key,
            )
            for spec in specs
        )
        #: Name → its route of every version.
        self.by_name: dict[str, list[NamedRoute]] = {}
        for route in self.routes:
            if route.name is not None:
                self.by_name.setdefault(route.name, []).append(route)

    def lookup(self, name: str) -> list[NamedRoute]:
        routes = self.by_name.get(name)
        if routes is not None:
            return routes
        if name in self.ambiguous:
            raise LookupError(
                f"{self.kind} route name {name!r} is ambiguous: it is derived for "
                f"{', '.join(self.ambiguous[name])}; give the routes explicit name= values"
            )
        close = difflib.get_close_matches(name, list(self.by_name), n=3)
        hint = f"; did you mean {', '.join(map(repr, close))}?" if close else ""
        raise LookupError(f"no {self.kind} route named {name!r}{hint}")


class RouteTable:
    """Every named route of one app: HTTP routes and WebSocket gateways."""

    __slots__ = ("http", "ws", "default_version", "_by_handler", "_by_gateway")

    def __init__(
        self,
        http: list[RouteSpec],
        ws: list[RouteSpec],
        *,
        log: Callable[[str], None] = lambda message: None,
        default_version: str | None = None,
    ) -> None:
        self.default_version = default_version
        self.http = _Namespace("HTTP", http, log=log)
        self.ws = _Namespace("WebSocket", ws, log=log)
        self._by_handler: dict[Any, list[NamedRoute]] = {}
        for route in self.http.routes:
            for key in _unwrap_chain(route.handler):
                self._by_handler.setdefault(key, []).append(route)
        self._by_gateway: dict[Any, list[NamedRoute]] = {}
        for route in self.ws.routes:
            self._by_gateway.setdefault(route.owner, []).append(route)

    def http_candidates(self, target: Any) -> list[NamedRoute]:
        """Every route of a name or a handler reference, in all versions."""
        return self.http.lookup(target) if isinstance(target, str) else self._candidates(target)

    def pick_version(
        self, target: Any, candidates: list[NamedRoute], version: str | None, current: str | None
    ) -> list[NamedRoute]:
        """``candidates`` of one version: ``version``, else ``current``, the default, version-neutral."""
        versions = {route.version for route in candidates}
        if version is not None:
            if version in versions:
                return [route for route in candidates if route.version == version]
            known = ", ".join(repr(v) for v in versions if v is not None) or "none"
            raise LookupError(
                f"{_qualname(target)} has no route for API version {version!r}; its versions: {known}"
            )
        if len(versions) == 1:
            return candidates
        for choice in (current, self.default_version, None):
            if choice in versions and (choice is not None or None in versions):
                return [route for route in candidates if route.version == choice]
        raise LookupError(
            f"{_qualname(target)} serves several API versions; pass version= to choose one of: "
            f"{', '.join(sorted(repr(v) for v in versions))}"
        )

    def http_route(
        self, target: Any, route: str | None = None, *, version: str | None = None, current: str | None = None
    ) -> NamedRoute:
        """Resolve a route name or a handler reference (``route=`` picks among several)."""
        candidates = self.pick_version(target, self.http_candidates(target), version, current)
        if isinstance(target, str):
            return candidates[0]
        if route is not None:
            chosen = [c for c in candidates if route in (c.name, c.local_name)]
            if len(chosen) == 1:
                return chosen[0]
            raise LookupError(
                f"{_qualname(target)} has no single route named {route!r}; its routes: {_listing(candidates)}"
            )
        if len(candidates) == 1:
            return candidates[0]
        raise LookupError(
            f"{_qualname(target)} handles {len(candidates)} routes; pass route=<name> to choose one of: "
            f"{_listing(candidates)}"
        )

    def _candidates(self, target: Any) -> list[NamedRoute]:
        for key in (target, getattr(target, "__func__", None), *_unwrap_chain(target)[1:]):
            if key is None:
                continue
            try:
                found = self._by_handler.get(key)
            except TypeError:  # unhashable target
                found = None
            if found:
                return found
        if callable(target):
            raise LookupError(f"{_qualname(target)} is not a route handler of this app")
        raise TypeError(f"expected a route name (str) or a handler reference, got {type(target).__name__}")

    def ws_candidates(self, target: Any) -> list[NamedRoute]:
        """Every version of a gateway name or a gateway class."""
        if isinstance(target, str):
            return self.ws.lookup(target)
        found = self._by_gateway.get(target) if isinstance(target, type) else None
        if found is None:
            raise LookupError(f"{_qualname(target)} is not a WebSocket gateway of this app")
        return found

    def ws_route(self, target: Any, *, version: str | None = None, current: str | None = None) -> NamedRoute:
        """Resolve a gateway name or a gateway class."""
        return self.pick_version(target, self.ws_candidates(target), version, current)[0]

    def select(
        self,
        target: Any,
        route: str | None,
        params: Mapping[str, Any],
        current: str | None = None,
        *,
        ws: bool = False,
    ) -> tuple[NamedRoute, Mapping[str, Any]]:
        """The route a URL is built for, and its parameters.

        ``version=`` arrives among ``params``: it selects an API version when the target has any,
        unless one of its routes has a parameter of that name.
        """
        version = None
        if "version" in params:
            found = self.ws_candidates(target) if ws else self.http_candidates(target)
            if any(r.version is not None for r in found) and not any(
                "version" in r.param_names for r in found
            ):
                params = dict(params)
                version = str(params.pop("version"))
        if ws:
            return self.ws_route(target, version=version, current=current), params
        return self.http_route(target, route, version=version, current=current), params


def target_url(access: Any, route: NamedRoute, params: Mapping[str, str]) -> URL:
    """The link from the current request to ``route`` with raw path values (``ValueError`` if one is refused)."""
    scheme, host, port, root, _ = access._url_parts()
    origin = ""
    if route.host_pattern is not None:
        origin = _target_origin(route, params, compose_origin(scheme, host, port))
    return URL(origin + join_root(root, route.href(route.template.parse(params))))


def _qualname(target: Any) -> str:
    if isinstance(target, str):
        return f"route {target!r}"
    return str(getattr(target, "__qualname__", None) or getattr(target, "__name__", None) or repr(target))


def _listing(routes: list[NamedRoute]) -> str:
    return ", ".join(
        f"{route.name!r} ({route.method} {route.path_template})"
        if route.name
        else f"<unnamed> ({route.method} {route.path_template})"
        for route in routes
    )


def _not_bound() -> RuntimeError:
    return RuntimeError("UrlBuilder is not bound yet: routes are known once LaurenFactory.create returns")


class UrlBuilder:
    """Builds URLs to this app's routes — in services, jobs and background tasks.

    One per app, injectable everywhere (``def __init__(self, urls: UrlBuilder)``).
    Paths include the app's public root path (the path of ``public_base_url=``,
    else ``root_path=``); absolute URLs use ``public_base_url=`` — a request's
    ``Host`` header is never consulted here. Inside a request handler prefer
    ``request.url_for`` / ``request.url_path_for``, which know the request's
    own root path, scheme and host.

    ``target`` is a route name (``"users.show"``) or a handler reference
    (``UserController.show``); ``route=`` picks one route of a handler that
    has several. ``version="2"`` picks an API version of a versioned route (by
    default the app's default version). Unknown targets raise
    :class:`LookupError`, wrong path parameters :class:`ValueError`.
    """

    __slots__ = ("_table", "_origin", "_root_path", "_signer")

    def __init__(
        self, *, public_base_url: str | None = None, root_path: str = "", signer: Any = None
    ) -> None:
        origin, root = "", root_path
        if public_base_url:
            origin, base_path = split_base_url(public_base_url)
            root = base_path or root_path
        self._table: RouteTable | None = None
        self._origin = origin
        self._root_path = root.rstrip("/")
        self._signer = signer

    def _bind(self, table: RouteTable) -> None:
        self._table = table

    @property
    def _routes(self) -> RouteTable:
        table = self._table
        if table is None:
            raise _not_bound()
        return table

    # -- hooks used by Request / WebSocket accessors and LaurenApp ----------------

    def _http_url(
        self,
        target: Any,
        route: str | None,
        params: Mapping[str, Any],
        *,
        origin: str,
        root: str,
        version: str | None = None,
    ) -> URL:
        entry, params = self._routes.select(target, route, params, version)
        path = entry.href(params)
        return URL(_target_origin(entry, params, origin) + join_root(root, path))

    def _ws_url(
        self, target: Any, params: Mapping[str, Any], *, origin: str, root: str, version: str | None = None
    ) -> URL:
        entry, params = self._routes.select(target, None, params, version, ws=True)
        path = entry.expand(params)
        scheme, _, authority = _target_origin(entry, params, origin).partition("://")
        return URL(f"{HTTP_TO_WS.get(scheme, scheme)}://{authority}{join_root(root, path)}")

    def _route_path(
        self, target: Any, route: str | None, params: Mapping[str, Any], version: str | None = None
    ) -> str:
        entry, params = self._routes.select(target, route, params, version)
        return entry.href(params)

    def _gateway_path(self, target: Any, params: Mapping[str, Any]) -> str:
        entry, params = self._routes.select(target, None, params, ws=True)
        return entry.expand(params)

    def _verify(self, request: Any) -> str | None:
        signer = self._signer
        if signer is None:  # pragma: no cover - the factory refuses ValidSignature without signing
            raise RuntimeError("url_signing is not configured")
        from ._signing import request_origin

        # The bytes the handler reads: ``request.url`` would show ``é`` and ``%C3%A9`` as the same.
        query = getattr(request, "_raw_query_string", None)
        if query is None:
            query = getattr(request, "query_string", None)
        if query is None:
            query = request.url.partition("?")[2]
        elif isinstance(query, bytes):
            query = query.decode("latin-1")
        origin = request_origin(request) if signer.bind_host else ""
        path = getattr(request, "_lauren_raw_path", None) if signer.raw_path else None
        if path is None:
            path = request.path
        return signer.verify(method=request.method, origin=origin, path=path, query=query)  # type: ignore[no-any-return]

    # -- public API ----------------------------------------------------------------

    @property
    def public_base_url(self) -> str | None:
        """The configured ``public_base_url`` (origin + root path), or ``None``."""
        return self._origin + self._root_path if self._origin else None

    @property
    def root_path(self) -> str:
        """The public path prefix every path from :meth:`path_for` starts with."""
        return self._root_path

    def path_for(self, target: Any, /, *, route: str | None = None, **params: Any) -> URL:
        """The public path of a route (``/backend/users/7``)."""
        return URL(join_root(self._root_path, self._route_path(target, route, params)))

    def url_for(self, target: Any, /, *, route: str | None = None, **params: Any) -> URL:
        """The absolute URL on the configured origin, or the target's declared host.

        Require ``public_base_url`` for its scheme and public port; a host
        pattern uses the supplied host labels instead of that origin's host.
        """
        return self._http_url(
            target, route, params, origin=self._require_origin("url_for"), root=self._root_path
        )

    def ws_url_for(self, target: Any, /, **params: Any) -> URL:
        """The absolute ``ws://`` / ``wss://`` URL, using a routed gateway's host."""
        return self._ws_url(target, params, origin=self._require_origin("ws_url_for"), root=self._root_path)

    def signed_url_for(
        self,
        target: Any,
        /,
        *,
        expires_in: Any = None,
        query: Any = None,
        route: str | None = None,
        **params: Any,
    ) -> URL:
        """A signed link to a route, verified by the :class:`ValidSignature` guard.

        ``expires_in`` (seconds or a ``timedelta``) defaults to
        ``UrlSigningConfig.default_ttl``; ``query`` (a mapping or pairs) adds
        signed query parameters. The URL is absolute when ``public_base_url``
        is configured, otherwise a root-path-aware path. ``RuntimeError`` when
        ``url_signing=`` is not configured.
        """
        entry, values = self._routes.select(target, route, params)
        path = entry.expand(values)
        if entry.query:
            given = query.items() if isinstance(query, Mapping) else (query or ())
            query = [*entry.query, *given]
        return self._signed(
            entry.method,
            path,
            query,
            expires_in,
            ws=False,
            origin=_target_origin(entry, values, self._origin),
        )

    def signed_ws_url_for(
        self, target: Any, /, *, expires_in: Any = None, query: Any = None, **params: Any
    ) -> URL:
        """A signed ``ws://`` / ``wss://`` link to a gateway (name or class); needs ``public_base_url``."""
        self._require_origin("signed_ws_url_for")
        entry, values = self._routes.select(target, None, params, ws=True)
        path = entry.expand(values)
        return self._signed(
            "GET", path, query, expires_in, ws=True, origin=_target_origin(entry, values, self._origin)
        )

    def _signed(
        self, method: str, path: str, query: Any, expires_in: Any, *, ws: bool, origin: str | None = None
    ) -> URL:
        origin = self._origin if origin is None else origin
        signer = self._signer
        if signer is None:
            raise RuntimeError(
                "url_signing is not configured: pass url_signing=UrlSigningConfig(secret=...) to LaurenFactory.create"
            )
        items: list[tuple[str, Any]] = []
        if query is not None:
            items.extend((str(k), v) for k, v in (query.items() if isinstance(query, Mapping) else query))
        signed_query = signer.sign(
            method="GET" if method == "*" else method,
            origin=origin,
            path=path,
            query=items,
            expires_in=expires_in,
        )
        full = f"{join_root(self._root_path, path)}?{signed_query}"
        if not origin:
            return URL(full)
        if ws:
            scheme, _, rest = origin.partition("://")
            return URL(f"{HTTP_TO_WS.get(scheme, scheme)}://{rest}{full}")
        return URL(origin + full)

    def _require_origin(self, method: str) -> str:
        if not self._origin:
            raise RuntimeError(
                f"UrlBuilder.{method} needs public_base_url= on LaurenFactory.create "
                "(absolute URLs never come from a request's Host header outside the request)"
            )
        return self._origin


def split_base_url(value: str) -> tuple[str, str]:
    """``"https://api.example.com/backend/"`` → ``("https://api.example.com", "/backend")``.

    Raises :class:`ValueError` when ``value`` is not an absolute ``http(s)``
    URL with a valid host and no query, fragment or credentials.
    """
    from urllib.parse import urlsplit

    if not isinstance(value, str) or any(ch in value for ch in " \t\r\n<>\\"):
        raise ValueError("expected an absolute http(s) URL")
    parts = urlsplit(value)
    if parts.scheme not in ("http", "https") or not parts.netloc or "@" in parts.netloc:
        raise ValueError("expected an absolute http(s) URL without credentials")
    if parts.query or parts.fragment or "?" in value or "#" in value:
        raise ValueError("a base URL has no query or fragment")
    authority = parse_authority(parts.netloc)
    if authority is None:
        raise ValueError(f"{parts.netloc!r} is not a valid host[:port]")
    host, port = authority
    path = parts.path.rstrip("/")
    if path.startswith("//") or any(segment in (".", "..") for segment in path.split("/")):
        raise ValueError("a public base URL path must have a single leading slash and no dot segments")
    return compose_origin(parts.scheme, host, port), path


__all__ = ["NamedRoute", "RouteSpec", "RouteTable", "UrlBuilder", "split_base_url", "target_url"]

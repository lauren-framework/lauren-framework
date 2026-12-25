"""``ApiClient`` / ``SyncApiClient``: call a Lauren app's handlers by reference (private; public as ``lauren.client``)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable, Mapping
from typing import Any, TypeVar, overload

# The package before its submodule: one import-lock order for every thread.
from ..reflect import RoutePlan
from ..reflect._plan import compiled_app, plan_from_handler, resolve_route
from ._contract import ClientContract
from ._decode import ApiStream, ResponseDecoder, SyncApiStream, error_registry
from ._encode import Wire, build_request
from ._transports import HttpxTransport, InProcessTransport, SyncHttpxTransport, SyncInProcessTransport
from ._wire import RawRequest, RawResponse, SyncTransport, Transport

__all__ = ["ApiClient", "SyncApiClient"]

R = TypeVar("R")
_Route = str | tuple[str, str] | None
_Headers = Mapping[str, str] | Iterable[tuple[str, str]] | None


class _Bound:
    """One resolved route: its plan, URL expander and response decoder."""

    __slots__ = ("plan", "expand", "decoder")

    def __init__(
        self, plan: RoutePlan, expand: Callable[[Mapping[str, Any]], str], decoder: ResponseDecoder
    ) -> None:
        self.plan = plan
        self.expand = expand
        self.decoder = decoder


class _Core:
    """Route resolution, request binding and response decoding — everything but the transport."""

    def __init__(
        self,
        *,
        app: Any = None,
        contract: ClientContract | Mapping[str, Any] | str | None = None,
        validate_params: bool = False,
        timeout: float | None = None,
        errors: Iterable[type] = (),
        api_version: str | None = None,
    ) -> None:
        if (app is None) == (contract is None):
            raise TypeError(
                "pass exactly one of app= (a LaurenApp / Lauren) and contract= (a ClientContract)"
            )
        self.validate_params = validate_params
        self.timeout = timeout
        #: The API version calls are pinned to (``None``: the app's default version).
        self.api_version = api_version
        self._errors = error_registry(errors)
        self._cache: dict[Any, _Bound] = {}
        self._app: Any = None
        self._contract: ClientContract | None = None
        if app is not None:
            self._app = compiled_app(app)
            self.wire = Wire(
                getattr(self._app, "type_compiler", None),
                getattr(self._app, "_json_encoder", None),
                getattr(getattr(self._app, "_content", None), "registry", None),
            )
        else:
            self.wire = Wire()
            self._contract = _as_contract(contract)

    # -- resolution ---------------------------------------------------------------

    def bound(self, target: Any, route: Any = None) -> _Bound:
        key: Any = (target, route)
        try:
            hash(key)
        except TypeError:  # an unhashable target is resolved on every call
            key = None
        found = self._cache.get(key) if key is not None else None
        if found is None:
            if self._contract is not None:
                found = self._resolve_contract(target, route)
            else:
                found = self._resolve_app(target, route)
            if key is not None:
                self._cache[key] = found
        return found

    def _resolve_app(self, target: Any, route: Any) -> _Bound:
        named, method, ch = _resolve_version(self._app, target, route, self.api_version)
        plan = plan_from_handler(method, ch, named.name, app=self._app)
        return _Bound(
            plan, lambda values: named.template.expand(values, label=named.label), self._decoder(plan)
        )

    def _resolve_contract(self, target: Any, route: Any) -> _Bound:
        from .._urls._template import UrlTemplate

        if not isinstance(target, str):
            raise TypeError(
                "a client built from a contract calls operations by name: pass the route name or the "
                f"operationId as a string, not {type(target).__name__}"
            )
        assert self._contract is not None
        matches = [
            (entry, plan)
            for entry, plan in self._contract.plans()
            if target in (entry.get("operation_id"), entry.get("name"))
        ]
        if isinstance(route, tuple):
            matches = [
                (e, p) for e, p in matches if (p.method, p.path_template) == (route[0].upper(), route[1])
            ]
        elif isinstance(route, str):
            matches = [(e, p) for e, p in matches if route in (e.get("operation_id"), e.get("name"))]
        if self.api_version is not None:
            # The pinned version, else a version-neutral operation.
            matches = [m for m in matches if m[1].version == self.api_version] or [
                m for m in matches if m[1].version is None
            ]
        if not matches:
            known = sorted(
                {
                    str(n)
                    for e, _ in self._contract.plans()
                    for n in (e.get("operation_id"), e.get("name"))
                    if n
                }
            )
            raise LookupError(
                f"the contract has no operation {target!r}; known: {', '.join(known) or 'none'}"
            )
        if len(matches) > 1:
            listing = ", ".join(f"{p.method} {p.path_template}" for _, p in matches)
            raise LookupError(
                f"{target!r} matches {len(matches)} operations ({listing}); pass route= or pin the client with api_version="
            )
        plan = matches[0][1]
        template = UrlTemplate(plan.path_template)
        return _Bound(plan, lambda values: template.expand(values, label=target), self._decoder(plan))

    def _decoder(self, plan: RoutePlan) -> ResponseDecoder:
        return ResponseDecoder(plan, self.wire, self._errors)

    def plan(self, target: Any, route: Any = None) -> RoutePlan:
        return self.bound(target, route).plan

    # -- binding ------------------------------------------------------------------

    def prepare(
        self,
        target: Any,
        route: Any,
        headers: Any,
        timeout: float | None,
        params: Mapping[str, Any],
    ) -> tuple[_Bound, RawRequest]:
        bound = self.bound(target, route)
        request = build_request(
            bound.plan,
            params,
            expand=bound.expand,
            wire=self.wire,
            headers=headers,
            timeout=timeout if timeout is not None else self.timeout,
            validate=self.validate_params,
        )
        return bound, request


def _resolve_version(app: Any, target: Any, route: Any, version: str | None) -> tuple[Any, str, Any]:
    """:func:`resolve_route` in the client's pinned API version; version-neutral routes serve any."""
    try:
        return resolve_route(app, target, route, version)
    except LookupError:
        if version is None:
            raise
        found = resolve_route(app, target, route)
        if found[2].version is not None:
            raise
        return found


def _as_contract(value: Any) -> ClientContract:
    if isinstance(value, ClientContract):
        return value
    if isinstance(value, (str, bytes)):
        return ClientContract.from_json(value)
    return ClientContract.from_dict(value)


class ApiClient:
    """Call a Lauren app's route handlers **by reference** and get typed results back.

    The client reads the app's compiled routes (never starts it): parameters are bound by
    handler parameter name under their wire names, bodies are encoded the way the server
    decodes them, and responses are decoded into the **declared** return type — typed
    wrappers (``Created``, ``NoContent`` …) included. Error envelopes are re-raised as the
    server's own error class when the ``code`` is known, else as :class:`ApiError`.

    ::

        async with ApiClient.in_process(app) as api:
            user = await api.call(UserController.get_user, id=42)          # -> UserOut
            created = await api.call(UserController.create, body=CreateUser(name="Ada"))

    Build one with :meth:`in_process` (no sockets, tests), :meth:`http` (service-to-service)
    or :meth:`from_contract` (no server import); give a custom :class:`Transport` to the
    constructor for anything else. ``validate_params=True`` validates argument values with
    the app's own validators before sending, to tell client bugs from server bugs.
    ``api_version="2"`` pins every call to that version of a versioned app: the header, query
    parameter or ``Accept`` value its ``versioning=`` expects is sent for you.
    """

    def __init__(
        self,
        transport: Transport,
        *,
        app: Any = None,
        contract: ClientContract | Mapping[str, Any] | str | None = None,
        validate_params: bool = False,
        timeout: float | None = None,
        errors: Iterable[type] = (),
        api_version: str | None = None,
    ) -> None:
        self._transport = transport
        self._core = _Core(
            app=app,
            contract=contract,
            validate_params=validate_params,
            timeout=timeout,
            errors=errors,
            api_version=api_version,
        )

    # -- constructors -------------------------------------------------------------

    @classmethod
    def in_process(
        cls,
        app: Any,
        *,
        client: Any = None,
        validate_params: bool = False,
        timeout: float | None = None,
        errors: Iterable[type] = (),
        api_version: str | None = None,
        **options: Any,
    ) -> ApiClient:
        """A client that drives ``app`` through ASGI on the current event loop — no sockets.

        ``async with`` starts and stops the app (lifespan). Pass ``client=`` (an
        :class:`~lauren.testing.AsyncTestClient`) when one already drives the app; remaining
        keyword options configure the :class:`~lauren.testing.AsyncTestClient` this builds.
        """
        transport = InProcessTransport(app, client=client, **options)
        return cls(
            transport,
            app=app,
            validate_params=validate_params,
            timeout=timeout,
            errors=errors,
            api_version=api_version,
        )

    @classmethod
    def http(
        cls,
        base_url: str,
        *,
        app: Any = None,
        contract: ClientContract | Mapping[str, Any] | str | None = None,
        client: Any = None,
        validate_params: bool = False,
        timeout: float | None = None,
        errors: Iterable[type] = (),
        api_version: str | None = None,
        **options: Any,
    ) -> ApiClient:
        """A client for the service at ``base_url``; the contract comes from ``app=`` or ``contract=``.

        ``app`` is the remote service's app, imported but **not started** (its compiled routes are
        the contract). Needs httpx (``pip install "lauren[client]"``); pass your own
        ``httpx.AsyncClient`` as ``client=`` for auth, proxies or retries.
        """
        transport = HttpxTransport(base_url, client=client, **options)
        return cls(
            transport,
            app=app,
            contract=contract,
            validate_params=validate_params,
            timeout=timeout,
            errors=errors,
            api_version=api_version,
        )

    @classmethod
    def from_contract(
        cls,
        contract: ClientContract | Mapping[str, Any] | str,
        *,
        base_url: str | None = None,
        transport: Transport | None = None,
        client: Any = None,
        timeout: float | None = None,
        errors: Iterable[type] = (),
        api_version: str | None = None,
        **options: Any,
    ) -> ApiClient:
        """A client for an app the consumer cannot import, from a saved :class:`ClientContract`.

        Operations are called by route name or ``operationId`` (strings); bodies decode to plain
        JSON data and error codes outside the built-in catalog raise :class:`ApiError`. Supply
        ``base_url`` (HTTP via httpx) or any ``transport``.
        """
        if transport is None:
            if base_url is None:
                raise TypeError("from_contract needs base_url= (HTTP) or transport=")
            transport = HttpxTransport(base_url, client=client, **options)
        return cls(transport, contract=contract, timeout=timeout, errors=errors, api_version=api_version)

    @classmethod
    def sync_in_process(cls, app: Any, **options: Any) -> SyncApiClient:
        """The blocking twin for synchronous tests: :meth:`SyncApiClient.in_process`."""
        return SyncApiClient.in_process(app, **options)

    # -- calls --------------------------------------------------------------------

    @property
    def transport(self) -> Transport:
        """The transport requests are sent through."""
        return self._transport

    def plan(self, handler: Any, *, route: str | tuple[str, str] | None = None) -> RoutePlan:
        """The :class:`~lauren.reflect.RoutePlan` a call to ``handler`` uses.

        Raises ``LookupError`` for an unknown or ambiguous handler — a cheap way to validate a
        client's bindings at start-up.
        """
        return self._core.plan(handler, route)

    @overload
    async def call(
        self,
        handler: str,
        /,
        *,
        route: _Route = None,
        headers: _Headers = None,
        timeout: float | None = None,
        **params: Any,
    ) -> Any: ...

    @overload
    async def call(
        self,
        handler: Callable[..., Awaitable[R]],
        /,
        *,
        route: _Route = None,
        headers: _Headers = None,
        timeout: float | None = None,
        **params: Any,
    ) -> R: ...

    @overload
    async def call(
        self,
        handler: Callable[..., R],
        /,
        *,
        route: _Route = None,
        headers: _Headers = None,
        timeout: float | None = None,
        **params: Any,
    ) -> R: ...

    async def call(
        self,
        handler: Any,
        /,
        *,
        route: str | tuple[str, str] | None = None,
        headers: Mapping[str, str] | Iterable[tuple[str, str]] | None = None,
        timeout: float | None = None,
        **params: Any,
    ) -> Any:
        """Call ``handler`` (a route function, or a route name / operationId string) and decode the answer.

        ``params`` bind by **handler parameter name**: path, query, header and cookie values, the
        body parameter (usually ``body=``), form fields and uploads. ``route=`` picks one route of a
        handler bound to several (a route name or ``(method, path_template)``). Server-only parameters
        (``Request``, DI, sessions …), unknown names and missing required ones raise ``TypeError``
        before anything is sent. A handler parameter named ``route``, ``headers`` or ``timeout``
        cannot be passed this way.

        Returns the declared return type: a model, ``Created(value, location=...)``, ``NoContent()``,
        or — for a streaming route — an :class:`ApiStream` of decoded items. Raises the server's
        error class for a known ``code``, else :class:`ApiError`.
        """
        bound, request = self._core.prepare(handler, route, headers, timeout, params)
        raw = await self._transport.send(request)
        try:
            return await self._finish(bound, raw)
        except BaseException:
            await raw.aclose()
            raise

    async def _finish(self, bound: _Bound, raw: RawResponse) -> Any:
        decoder = bound.decoder
        if raw.status >= 400:
            await raw.aread()
            raise decoder.error(raw)
        if bound.plan.stream is not None and raw.streamed:
            return ApiStream(raw, decoder.frames(raw))
        if raw.streamed:
            await raw.aread()
        return decoder.success(raw)

    # -- lifecycle ----------------------------------------------------------------

    async def __aenter__(self) -> ApiClient:
        enter = getattr(self._transport, "__aenter__", None)
        if enter is not None:
            await enter()
        return self

    async def __aexit__(self, *exc_info: Any) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Release the transport (stop an in-process app, close an owned ``httpx`` client)."""
        close = getattr(self._transport, "aclose", None)
        if close is not None:
            await close()


class SyncApiClient:
    """The blocking :class:`ApiClient`: same calls, no ``await``.

    Built on a synchronous transport: :meth:`in_process` uses
    :class:`~lauren.testing.TestClient`'s persistent event-loop thread, so sync tests get the
    typed client too; :meth:`http` uses ``httpx.Client``. A streaming route returns an iterator
    (:class:`SyncApiStream`) of decoded items.
    """

    def __init__(
        self,
        transport: SyncTransport,
        *,
        app: Any = None,
        contract: ClientContract | Mapping[str, Any] | str | None = None,
        validate_params: bool = False,
        timeout: float | None = None,
        errors: Iterable[type] = (),
        api_version: str | None = None,
    ) -> None:
        self._transport = transport
        self._core = _Core(
            app=app,
            contract=contract,
            validate_params=validate_params,
            timeout=timeout,
            errors=errors,
            api_version=api_version,
        )

    @classmethod
    def in_process(
        cls,
        app: Any,
        *,
        client: Any = None,
        validate_params: bool = False,
        timeout: float | None = None,
        errors: Iterable[type] = (),
        api_version: str | None = None,
        **options: Any,
    ) -> SyncApiClient:
        """Drive ``app`` through a :class:`~lauren.testing.TestClient` (``client=`` shares an existing one)."""
        transport = SyncInProcessTransport(app, client=client, **options)
        return cls(
            transport,
            app=app,
            validate_params=validate_params,
            timeout=timeout,
            errors=errors,
            api_version=api_version,
        )

    @classmethod
    def http(
        cls,
        base_url: str,
        *,
        app: Any = None,
        contract: ClientContract | Mapping[str, Any] | str | None = None,
        client: Any = None,
        validate_params: bool = False,
        timeout: float | None = None,
        errors: Iterable[type] = (),
        api_version: str | None = None,
        **options: Any,
    ) -> SyncApiClient:
        """The blocking :meth:`ApiClient.http` on ``httpx.Client``."""
        transport = SyncHttpxTransport(base_url, client=client, **options)
        return cls(
            transport,
            app=app,
            contract=contract,
            validate_params=validate_params,
            timeout=timeout,
            errors=errors,
            api_version=api_version,
        )

    @property
    def transport(self) -> SyncTransport:
        """The transport requests are sent through."""
        return self._transport

    def plan(self, handler: Any, *, route: str | tuple[str, str] | None = None) -> RoutePlan:
        """The :class:`~lauren.reflect.RoutePlan` a call to ``handler`` uses."""
        return self._core.plan(handler, route)

    @overload
    def call(
        self,
        handler: str,
        /,
        *,
        route: _Route = None,
        headers: _Headers = None,
        timeout: float | None = None,
        **params: Any,
    ) -> Any: ...

    @overload
    def call(
        self,
        handler: Callable[..., Awaitable[R]],
        /,
        *,
        route: _Route = None,
        headers: _Headers = None,
        timeout: float | None = None,
        **params: Any,
    ) -> R: ...

    @overload
    def call(
        self,
        handler: Callable[..., R],
        /,
        *,
        route: _Route = None,
        headers: _Headers = None,
        timeout: float | None = None,
        **params: Any,
    ) -> R: ...

    def call(
        self,
        handler: Any,
        /,
        *,
        route: str | tuple[str, str] | None = None,
        headers: Mapping[str, str] | Iterable[tuple[str, str]] | None = None,
        timeout: float | None = None,
        **params: Any,
    ) -> Any:
        """The blocking :meth:`ApiClient.call`."""
        bound, request = self._core.prepare(handler, route, headers, timeout, params)
        raw = self._transport.send(request)
        try:
            return self._finish(bound, raw)
        except BaseException:
            raw.close()
            raise

    def _finish(self, bound: _Bound, raw: RawResponse) -> Any:
        decoder = bound.decoder
        if raw.status >= 400:
            raw.read()
            raise decoder.error(raw)
        if bound.plan.stream is not None and raw.streamed:
            return SyncApiStream(raw, decoder.frames(raw))
        if raw.streamed:
            raw.read()
        return decoder.success(raw)

    def __enter__(self) -> SyncApiClient:
        enter = getattr(self._transport, "__enter__", None)
        if enter is not None:
            enter()
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.close()

    def close(self) -> None:
        """Release the transport (stop an in-process app, close an owned ``httpx`` client)."""
        close = getattr(self._transport, "close", None)
        if close is not None:
            close()

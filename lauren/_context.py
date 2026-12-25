"""The request context: one task-local slot, owned by the app that serves the work.

``current_context()`` answers "which request, job or connection am I serving, and
what is its id, route and trace?" from anywhere — a repository, an ORM hook, an
HTTP client wrapper — without being handed a parameter. The slot is a
:class:`contextvars.ContextVar`; ``LaurenApp`` sets it with a token around the
whole lifecycle of a request (handler, streamed body, background tasks) and resets
it in a ``finally``, so no value outlives the work it describes and two apps (or
two concurrent requests) never see each other's context. ``anyio`` and
``asyncio`` copy the context into worker threads and tasks, so sync handlers and
spawned tasks see it too.

A context never holds the ``Request`` (requests are pooled and reset between
uses). It copies the method and path, and keeps a reference to the inbound header
list only to read the request id and the trace context lazily — nothing is parsed,
minted or allocated for an app that never reads them.

This module imports nothing from the HTTP layer so that ``types`` and the
disconnect machinery can call into it without a cycle.
"""

from __future__ import annotations

import asyncio
import contextvars
import re
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from ._trace import TraceContext
from .exceptions import StartupError

if TYPE_CHECKING:
    from ._deadline import Deadline

#: What kind of work a context describes.
ContextKind = Literal["http", "websocket", "background", "job", "command"]

CONTEXT_KINDS: tuple[str, ...] = ("http", "websocket", "background", "job", "command")

#: ``server_timing=`` values.
SERVER_TIMING_MODES: tuple[str, ...] = ("off", "debug", "always")

#: An accepted inbound request id: at most 128 characters of ``[A-Za-z0-9._:-]``
#: (no whitespace, no control characters — an id ends up in log lines and headers).
_VALID_REQUEST_ID = re.compile(r"[A-Za-z0-9._:\-]{1,128}\Z")
_HEADER_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z\-]+\Z")

#: The inbound id kept in ``baggage`` when it was rejected (truncated: it is client data).
_INBOUND_ID_KEEP = 256

_UNSET: Any = object()
_new = object.__new__
_now = time.perf_counter


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ObservabilityConfig:
    """Request ids, ``Server-Timing`` and phase timings (``LaurenFactory.create(observability=...)``).

    Every default keeps today's behaviour: no header is added, no id is minted
    until something reads it, no timing is recorded.
    """

    #: Header carrying the id, read from the request and (with ``echo_request_id``) written to the response.
    request_id_header: str = "x-request-id"
    #: Accept a valid inbound id (<= 128 chars of ``[A-Za-z0-9._:-]``); anything else is replaced.
    trust_inbound_request_id: bool = True
    #: Add the request id to every response (forces the id to be minted).
    echo_request_id: bool = False
    #: Mints an id when the request has none (default: ``uuid4().hex``).
    request_id_factory: Callable[[], str] | None = None
    #: ``RequestContext.route`` of a request no route matched (404, 405, a redirect).
    unmatched_route_label: str = "<unmatched>"
    #: Record per-phase timings in ``RequestContext.timings``.
    phase_timings: bool = False
    #: ``"off"``, ``"debug"`` (only while the app runs with ``debug=``) or ``"always"``.
    server_timing: Literal["off", "debug", "always"] = "off"


def check_observability_config(value: Any) -> ObservabilityConfig:
    """Validate ``LaurenFactory.create(observability=...)``: ``StartupError`` names the bad field."""
    if value is None:
        return ObservabilityConfig()
    if not isinstance(value, ObservabilityConfig):
        raise _bad("observability", value, "observability must be an ObservabilityConfig")
    header = value.request_id_header
    if not isinstance(header, str) or not _HEADER_NAME.match(header):
        raise _bad("request_id_header", header, "request_id_header must be a valid HTTP header name")
    for name in ("trust_inbound_request_id", "echo_request_id", "phase_timings"):
        if not isinstance(getattr(value, name), bool):
            raise _bad(name, getattr(value, name), f"{name} must be a bool")
    factory = value.request_id_factory
    if factory is not None and not callable(factory):
        raise _bad(
            "request_id_factory", factory, "request_id_factory must be a zero-argument callable or None"
        )
    label = value.unmatched_route_label
    if not isinstance(label, str) or not label:
        raise _bad("unmatched_route_label", label, "unmatched_route_label must be a non-empty string")
    if value.server_timing not in SERVER_TIMING_MODES:
        raise _bad(
            "server_timing",
            value.server_timing,
            f"server_timing must be one of {', '.join(map(repr, SERVER_TIMING_MODES))}",
        )
    return value


def _bad(field: str, got: Any, message: str) -> StartupError:
    return StartupError(
        f"{message}, got {got!r}", detail={"reason": "observability_config", "field": field, "got": repr(got)}
    )


class StopNotice:
    """Tells an app's running work that the app is about to stop; it cannot be taken back.

    One per app, so contexts reach it through their runtime and a request costs nothing more.
    """

    __slots__ = ("given", "waiting")

    def __init__(self) -> None:
        self.given = False
        self.waiting: set[asyncio.Future[None]] = set()

    def give(self) -> None:
        """Wake everybody who waits. Safe in a signal handler and from any thread."""
        self.given = True
        for future in tuple(self.waiting):
            try:
                future.get_loop().call_soon_threadsafe(_wake, future)
            except RuntimeError:
                self.waiting.discard(future)  # its event loop is closed: nobody is left to wake

    async def wait(self) -> None:
        if self.given:
            return
        future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self.waiting.add(future)
        try:
            if not self.given:  # by another thread, just now
                await future
        finally:
            self.waiting.discard(future)


def _wake(future: asyncio.Future[None]) -> None:
    if not future.done():
        future.set_result(None)


class ObservabilityRuntime:
    """One app's resolved observability settings plus its signal bus (built once at startup).

    Contexts keep a reference to it so they can mint ids and emit events without
    reaching for the app; it holds no per-request state.
    """

    __slots__ = (
        "config",
        "signals",
        "header",
        "trust",
        "echo",
        "unmatched",
        "timings",
        "server_timing",
        "stamps",
        "render_error",
        "stop",
        "_factory",
    )

    def __init__(self, config: ObservabilityConfig, signals: Any, *, debug: bool = False) -> None:
        self.config = config
        self.signals = signals
        self.header = config.request_id_header.lower()
        self.trust = config.trust_inbound_request_id
        self.echo = config.echo_request_id
        self.unmatched = config.unmatched_route_label
        mode = config.server_timing
        #: ``Server-Timing`` is written to responses.
        self.server_timing = mode == "always" or (mode == "debug" and debug)
        #: Phase timings are recorded (``phase_timings=``, or needed for the header).
        self.timings = config.phase_timings or self.server_timing
        #: Something is added to every response.
        self.stamps = self.echo or self.server_timing
        #: ``LaurenApp._render_middleware_error``: ``(error, path) -> Response``, in the app's
        #: ``error_format``.
        self.render_error: Callable[..., Any] | None = None
        #: What ``RequestContext.stopping`` reads.
        self.stop = StopNotice()
        self._factory = config.request_id_factory

    def mint(self) -> str:
        """A fresh request id."""
        factory = self._factory
        if factory is None:
            return uuid.uuid4().hex
        return str(factory())


#: Used by contexts created without an app (``context_scope`` outside one).
DEFAULT_RUNTIME = ObservabilityRuntime(ObservabilityConfig(), None)


# ---------------------------------------------------------------------------
# The context
# ---------------------------------------------------------------------------

_CURRENT: contextvars.ContextVar[RequestContext | None] = contextvars.ContextVar(
    "lauren_request_context", default=None
)


class RequestContext:
    """What the framework knows about the work being served right now.

    ``kind`` is ``"http"``, ``"websocket"``, ``"background"``, ``"job"`` or
    ``"command"``. ``route`` is the *template* (``/users/{id}``), set once routing
    finishes — never use ``path`` (high cardinality) as a metric label or span
    name. ``baggage`` is the sanctioned place for tenant / user ids that library
    code further down reads. ``request_id`` and ``trace`` are resolved on first
    use.

    The context is not the request: it holds copies of a few fields, never the
    pooled ``Request``. Equality is identity.
    """

    __slots__ = (
        "kind",
        "method",
        "path",
        "route",
        "started_at",
        "parent",
        "deadline",
        "client_disconnected",
        "timings",
        "_baggage",
        "_request_id",
        "_trace",
        "_hdr",
        "_obs",
        "_routed",
        "_labels",
        "_token",
        "_error",
        "_finished",
        "_on_finish",
        "_lease",
        "_prefix",
        "_counter",
    )

    kind: str
    #: ``"GET"``, … ; ``None`` for non-HTTP kinds.
    method: str | None
    #: The raw path (high cardinality — never a metric label).
    path: str
    #: The route template, ``None`` until routing finished (``"<unmatched>"`` when nothing matched).
    route: str | None
    #: ``time.perf_counter()`` when the context was created.
    started_at: float
    #: The context this one was derived from (a background task's request).
    parent: RequestContext | None
    #: The request's :class:`~lauren.Deadline` when its route has a ``timeout=``; ``None`` otherwise.
    deadline: Deadline | None
    #: The client is known to have gone away (set as soon as the framework sees it).
    client_disconnected: bool
    #: Phase -> seconds when ``ObservabilityConfig(phase_timings=True)``; ``None`` otherwise.
    timings: dict[str, float] | None

    def __init__(
        self,
        kind: ContextKind | str,
        method: str | None = None,
        path: str = "",
        *,
        route: str | None = None,
        handler: str | None = None,
        controller: str | None = None,
        module: str | None = None,
        started_at: float | None = None,
        parent: RequestContext | None = None,
        baggage: Mapping[str, Any] | None = None,
        request_id: str | None = None,
        traceparent: str | None = None,
        tracestate: str | None = None,
        runtime: ObservabilityRuntime | None = None,
    ) -> None:
        if kind not in CONTEXT_KINDS:
            raise ValueError(f"kind must be one of {', '.join(map(repr, CONTEXT_KINDS))}, got {kind!r}")
        self.kind = kind
        self.method = method
        self.path = path
        self.route = route
        self.started_at = _now() if started_at is None else started_at
        self.parent = parent
        self.deadline = None
        self.client_disconnected = False
        self.timings = None
        self._baggage: dict[str, Any] | None = dict(baggage) if baggage else None
        self._request_id: str | None = request_id
        self._trace: Any = _UNSET
        if traceparent is not None:
            self._trace = TraceContext.parse(traceparent, tracestate)
        self._hdr: Any = None
        self._obs: ObservabilityRuntime = runtime or (parent._obs if parent is not None else DEFAULT_RUNTIME)
        self._routed: Any = parent._routed if parent is not None else None
        self._labels: tuple[str | None, str | None, str | None] | None = (
            (handler, controller, module) if (handler or controller or module) else None
        )
        self._token: contextvars.Token[RequestContext | None] | None = None
        self._error: BaseException | None = None
        self._finished = False
        self._on_finish: list[Callable[[], None]] | None = None
        self._lease: Any = None
        self._prefix: str = parent._prefix if parent is not None else ""
        self._counter: Any = None

    @classmethod
    def _http(cls, obs: ObservabilityRuntime, method: str, path: str, hdr: Any) -> RequestContext:
        """The request context ``LaurenApp`` creates per HTTP request (the hot path)."""
        self = _new(cls)
        self.kind = "http"
        self.method = method
        self.path = path
        self.route = None
        self.started_at = _now()
        self.parent = None
        self.deadline = None
        self.client_disconnected = False
        self.timings = {} if obs.timings else None
        self._baggage = None
        self._request_id = None
        self._trace = _UNSET
        self._hdr = hdr
        self._obs = obs
        self._routed = None
        self._labels = None
        self._token = None
        self._error = None
        self._finished = False
        self._on_finish = None
        self._lease = None
        self._prefix = ""
        self._counter = None
        return self

    def _message(self, event: str, handler: str | None) -> RequestContext:
        """The context of one inbound WebSocket frame, made per frame (the hot path).

        ``self.child("websocket", handler=handler, baggage={"event": event})`` with
        the connection's DI scope attached.
        """
        labels = self._labels or (None, None, None)
        child = RequestContext(
            "websocket",
            self.method,
            self.path,
            route=self.route,
            handler=handler or labels[0],
            controller=labels[1],
            module=labels[2],
            parent=self,
        )
        child._baggage = {**self._baggage, "event": event} if self._baggage else {"event": event}
        child._lease = self._lease
        return child

    # -- Lazily resolved values --------------------------------------------

    @property
    def request_id(self) -> str:
        """The request id: a valid inbound header value, else a fresh one (minted on first read).

        A derived context (background task, WebSocket message) shares its parent's id.
        """
        rid = self._request_id
        if rid is None:
            rid = self._request_id = self._resolve_request_id()
        return rid

    def _resolve_request_id(self) -> str:
        parent = self.parent
        if parent is not None:
            return parent.request_id
        obs = self._obs
        hdr = self._hdr
        if hdr is not None:
            raw = header_value(hdr, obs.header)
            if raw is not None:
                if obs.trust and _VALID_REQUEST_ID.match(raw):
                    return raw
                self.baggage.setdefault("inbound_request_id", raw[:_INBOUND_ID_KEEP])
        return obs.mint()

    @property
    def trace(self) -> TraceContext | None:
        """The inbound W3C trace context (``None`` when the request carried none or an invalid one).

        A derived context continues its parent's trace with a fresh span id.
        """
        trace = self._trace
        if trace is _UNSET:
            trace = self._trace = self._resolve_trace()
        return trace  # type: ignore[no-any-return]

    def _resolve_trace(self) -> TraceContext | None:
        parent = self.parent
        if parent is not None:
            inherited = parent.trace
            return inherited.child() if inherited is not None else None
        hdr = self._hdr
        if hdr is None:
            return None
        raw = header_value(hdr, "traceparent")
        if raw is None:
            return None
        state = ",".join(header_values(hdr, "tracestate")) or None
        return TraceContext.parse(raw, state)

    @property
    def stopping(self) -> bool:
        """``True`` once the app is about to stop: a plain flag, safe to read from sync handlers.

        It turns ``True`` with ``app.begin_draining()``, thus with the first signal under
        ``install_signal_handlers``, and at the latest when ``app.shutdown()`` begins. Requests
        are still served then, so long work can come to an end of its own. In a mounted app it
        also follows the app it is mounted in.
        """
        return self._obs.stop.given

    async def wait_stopping(self) -> None:
        """Wait until :attr:`stopping` is ``True``; returns at once when it already is."""
        await self._obs.stop.wait()

    @property
    def baggage(self) -> dict[str, Any]:
        """User-set values (tenant id, user id, …) that code downstream of the writer reads."""
        baggage = self._baggage
        if baggage is None:
            baggage = self._baggage = {}
        return baggage

    # -- Labels derived from the matched route -------------------------------

    @property
    def handler(self) -> str | None:
        """``"UserController.get_user"``: the route's handler (or the task / message handler)."""
        labels = self._labels
        if labels is not None and labels[0] is not None:
            return labels[0]
        routed = self._routed
        return route_labels(routed)[0] if routed is not None else None

    @handler.setter
    def handler(self, value: str | None) -> None:
        self._set_label(0, value)

    @property
    def controller(self) -> str | None:
        """The controller (or WebSocket gateway) class name."""
        labels = self._labels
        if labels is not None and labels[1] is not None:
            return labels[1]
        routed = self._routed
        return route_labels(routed)[1] if routed is not None else None

    @controller.setter
    def controller(self, value: str | None) -> None:
        self._set_label(1, value)

    @property
    def module(self) -> str | None:
        """The name of the ``@module`` class that owns the controller."""
        labels = self._labels
        if labels is not None and labels[2] is not None:
            return labels[2]
        routed = self._routed
        return route_labels(routed)[2] if routed is not None else None

    @module.setter
    def module(self, value: str | None) -> None:
        self._set_label(2, value)

    def _set_label(self, index: int, value: str | None) -> None:
        current = list(self._labels or (None, None, None))
        current[index] = value
        self._labels = (current[0], current[1], current[2])

    # -- Derived work --------------------------------------------------------

    def child(self, kind: ContextKind | str | None = None, **overrides: Any) -> RequestContext:
        """A context for work derived from this one (a background task, a WebSocket message).

        The child shares the request id, continues the trace with a new span id,
        and starts from a copy of the baggage; it has its own ``kind``,
        ``started_at`` and ``parent``. ``overrides`` may set ``method``, ``path``,
        ``route``, ``handler``, ``controller``, ``module``, ``request_id`` and
        ``baggage`` (merged over the copy).
        """
        extra_baggage = overrides.pop("baggage", None)
        inherited = self._labels or (None, None, None)
        child = RequestContext(
            kind or self.kind,
            overrides.pop("method", self.method),
            overrides.pop("path", self.path),
            route=overrides.pop("route", self.route),
            handler=overrides.pop("handler", None) or inherited[0],
            controller=overrides.pop("controller", None) or inherited[1],
            module=overrides.pop("module", None) or inherited[2],
            parent=self,
            request_id=overrides.pop("request_id", None),
            runtime=self._obs,
        )
        if overrides:
            raise TypeError(f"child() got unexpected overrides: {', '.join(sorted(overrides))}")
        if self._baggage or extra_baggage:
            child._baggage = {**(self._baggage or {}), **(extra_baggage or {})}
        return child

    def __repr__(self) -> str:
        shown = f" id={self._request_id}" if self._request_id is not None else ""
        where = f" {self.method}" if self.method else ""
        return f"<RequestContext {self.kind}{where} {self.route or self.path}{shown}>"


class ScopeRef:
    """The DI request scope of a WebSocket connection, reachable through its context.

    HTTP contexts point at the arena lease (which has the same two attributes);
    both let ``ModuleRef.resolve`` build a request-scoped provider inside the
    running request or connection.
    """

    __slots__ = ("request_cache", "framework_values")

    def __init__(self, request_cache: dict[Any, Any], framework_values: dict[Any, Any]) -> None:
        self.request_cache = request_cache
        self.framework_values = framework_values


def header_value(source: Any, name: str) -> str | None:
    """The first value of header ``name`` from a lauren ``Headers`` or a raw ASGI header list."""
    if isinstance(source, list):
        key = name.encode("latin-1")
        for k, v in source:
            if k == key or k.lower() == key:
                return v.decode("latin-1")  # type: ignore[no-any-return]
        return None
    return source.get(name)  # type: ignore[no-any-return]


def header_values(source: Any, name: str) -> list[str]:
    """Every value of header ``name`` (a repeated header), in order."""
    if isinstance(source, list):
        key = name.encode("latin-1")
        return [v.decode("latin-1") for k, v in source if k == key or k.lower() == key]
    return source.getall(name)  # type: ignore[no-any-return]


_labels_cache_attr = "_lauren_obs_labels"


def route_labels(compiled: Any) -> tuple[str, str, str | None]:
    """``(handler, controller, module)`` names of a compiled route, computed once per route."""
    cached = compiled.__dict__.get(_labels_cache_attr)
    if cached is None:
        controller = compiled.controller_cls.__name__
        owner = compiled.owning_module
        cached = compiled.__dict__[_labels_cache_attr] = (
            f"{controller}.{compiled.handler_fn.__name__}",
            controller,
            owner.__name__ if owner is not None else None,
        )
    return cached  # type: ignore[no-any-return]


# ---------------------------------------------------------------------------
# The slot
# ---------------------------------------------------------------------------


def current_context() -> RequestContext | None:
    """The :class:`RequestContext` of the request, connection, task or job running right now.

    ``None`` outside any of them. Safe to call from sync handlers (the context
    flows into worker threads), streamed bodies and background tasks.
    """
    return _CURRENT.get()


def require_context() -> RequestContext:
    """Like :func:`current_context`, but raise ``RuntimeError`` when there is none."""
    context = _CURRENT.get()
    if context is None:
        raise RuntimeError(
            "no request context is active: call require_context() while serving a request, a WebSocket "
            "connection, a background task, or inside `async with app.context_scope(...)`"
        )
    return context


def note_disconnect() -> None:
    """Flag the current context's client as gone (called where the framework detects it)."""
    context = _CURRENT.get()
    if context is not None:
        context.client_disconnected = True


def assign_request_id(
    request: Any,
    *,
    header: str,
    state_attr: str,
    trust: bool,
    accept: re.Pattern[str],
    generator: Callable[[], str] | None,
) -> str:
    """Choose the request id for a middleware and make it the framework's own.

    The first match wins: the id a middleware further out already stored under
    ``state_attr``, an acceptable inbound ``header``, ``generator()``, the current
    context's id, a new one. With ``trust=False`` a value the client sent is never
    returned, whoever accepted it. The current context takes the result, so
    ``current_context().request_id``, an ``echo_request_id`` header and every middleware
    name the same id. Storing it under ``state_attr`` is up to the caller.
    """
    context = _CURRENT.get()
    runtime = context._obs if context is not None else DEFAULT_RUNTIME
    inbound = request.headers.get(header)
    sent_by_client = () if trust else (inbound, request.headers.get(runtime.header))

    read = getattr(request.state, "get", None)
    rid = read(state_attr) if read is not None else None
    if not isinstance(rid, str) or not rid or rid in sent_by_client:
        if trust and inbound and accept.fullmatch(inbound):
            rid = inbound
        elif generator is not None:
            rid = generator()
        else:
            rid = context.request_id if context is not None else runtime.mint()
            if rid in sent_by_client:
                rid = runtime.mint()
    if context is not None:
        context._request_id = rid
    return rid


class ContextScope:
    """Run a block with a :class:`RequestContext` set, for work that is not an HTTP request.

    ``async with app.context_scope(kind="job", request_id=..., traceparent=...)``
    gives a job, command or consumer the same correlation as a request: library
    code inside reads ``current_context()``. It nests (the new context is a child
    of any current one) and always resets the slot, whatever the block does.
    ``with`` works too.
    """

    __slots__ = ("_context", "_token")

    def __init__(
        self,
        kind: ContextKind | str = "job",
        *,
        runtime: ObservabilityRuntime | None = None,
        name: str = "",
        request_id: str | None = None,
        traceparent: str | None = None,
        tracestate: str | None = None,
        route: str | None = None,
        handler: str | None = None,
        baggage: Mapping[str, Any] | None = None,
    ) -> None:
        enclosing = _CURRENT.get()
        if enclosing is not None and request_id is None and traceparent is None:
            self._context = enclosing.child(
                kind, route=route if route is not None else enclosing.route, handler=handler, baggage=baggage
            )
        else:
            self._context = RequestContext(
                kind,
                None,
                name,
                route=route,
                handler=handler,
                baggage=baggage,
                request_id=request_id,
                traceparent=traceparent,
                tracestate=tracestate,
                runtime=runtime or (enclosing._obs if enclosing is not None else None),
            )
        self._token: contextvars.Token[RequestContext | None] | None = None

    @property
    def context(self) -> RequestContext:
        """The context this scope sets."""
        return self._context

    def __enter__(self) -> RequestContext:
        self._token = _CURRENT.set(self._context)
        return self._context

    def __exit__(self, *exc_info: object) -> None:
        token, self._token = self._token, None
        if token is not None:
            _CURRENT.reset(token)

    async def __aenter__(self) -> RequestContext:
        return self.__enter__()

    async def __aexit__(self, *exc_info: object) -> None:
        self.__exit__()


__all__ = [
    "CONTEXT_KINDS",
    "ContextKind",
    "ContextScope",
    "DEFAULT_RUNTIME",
    "ObservabilityConfig",
    "ObservabilityRuntime",
    "RequestContext",
    "SERVER_TIMING_MODES",
    "ScopeRef",
    "assign_request_id",
    "check_observability_config",
    "current_context",
    "header_value",
    "header_values",
    "note_disconnect",
    "require_context",
    "route_labels",
]

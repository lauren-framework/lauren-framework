"""Read-only route plans: what a client must send and may expect back (:func:`get_route_plan`).

``LaurenFactory.create`` compiles every route's extraction plan, response
contract and URL template. :func:`get_route_plan` renders that compiled data as
immutable values — wire names, sources, body kind, declared results — so typed
clients, generators and tooling read it without touching private attributes.
Unlike :func:`~lauren.reflect.get_all_routes` it works **before** startup: the
plans exist as soon as ``create()`` returns.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from ._types import ReflectedResponse

#: ``{name}`` / ``{name:conv}`` / ``{*name}`` placeholders of a path template.
_PLACEHOLDER = re.compile(r"\{\*?([A-Za-z_][A-Za-z0-9_]*)(?::[^}]*)?\}")

__all__ = [
    "BodyPlan",
    "ParamPlan",
    "ResultPlan",
    "RoutePlan",
    "WireField",
    "get_route_plan",
]


@dataclass(frozen=True, slots=True)
class WireField:
    """One key of a model parameter (``Query[Filters]`` / ``Form[Signup]``)."""

    wire_name: str
    """The key on the wire (the field's alias when it has one)."""

    array: bool = False
    """The key repeats once per item (a list field)."""

    required: bool = False
    file: bool = False
    """The field is an uploaded file part."""


@dataclass(frozen=True, slots=True)
class ParamPlan:
    """One client-facing handler parameter: where it travels and under which name."""

    name: str
    """The handler parameter name (what callers pass to ``ApiClient.call``)."""

    source: Literal["path", "query", "header", "cookie", "host", "form", "file"]
    """Where the value travels. ``"host"`` fills a ``HostParam`` label of the route's host pattern;
    ``"form"`` / ``"file"`` are parts of a form or multipart body."""

    wire_name: str
    """The key on the wire: alias, or the parameter name (headers: ``_`` becomes ``-``).
    Empty for a model parameter, whose keys are in :attr:`fields`."""

    type: Any
    """The declared inner type (``list[str]`` for ``Query[list[str]]``)."""

    required: bool
    """The caller must pass it (no default and not optional)."""

    array: bool = False
    """The value is a list sent as repeated keys (comma-joined for headers and cookies)."""

    fields: tuple[WireField, ...] = ()
    """For a model parameter, its keys; for a free-form ``Form[dict]`` it stays empty."""

    check: Callable[[Any], Any] | None = field(default=None, repr=False, compare=False)
    """Validates a Python value against the declared type **and** its constraints, raising
    :class:`~lauren.validation.ValidationFailed` (``None`` when the parameter has no compiled plan)."""

    @property
    def is_model(self) -> bool:
        """The parameter spreads one value over several wire keys."""
        return not self.wire_name


@dataclass(frozen=True, slots=True)
class BodyPlan:
    """The request body of a route."""

    kind: Literal["json", "form", "multipart", "bytes", "stream"]
    """``"json"``: one value under :attr:`name`; ``"form"`` / ``"multipart"``: the parts in
    :attr:`params`; ``"bytes"``: raw bytes; ``"stream"``: an iterable of items sent as NDJSON."""

    media_types: tuple[str, ...]
    """The media types the route accepts (``consumes=``, else the one its parameter reads)."""

    type: Any
    """The declared body type (``None`` for form bodies)."""

    required: bool

    name: str | None = None
    """The handler parameter carrying the body (``None`` for forms)."""

    params: tuple[ParamPlan, ...] = ()
    """The form fields and uploads of a ``"form"`` / ``"multipart"`` body."""

    check: Callable[[Any], Any] | None = field(default=None, repr=False, compare=False)
    """Validates a Python body value like :attr:`ParamPlan.check` (``None`` for non-JSON bodies)."""


@dataclass(frozen=True, slots=True)
class ResultPlan:
    """One declared success of a route."""

    status: int
    body_type: Any
    """The declared body type, ``None`` for no body, :class:`~lauren.types.Response` for a
    passthrough, ``typing.Any`` when undeclared."""

    wrapper: type | None = None
    """The typed-result class (``Created`` …) the handler returns, or ``None`` for a plain value."""


@dataclass(frozen=True, slots=True)
class RoutePlan:
    """The compiled shape of one HTTP route, as a client sees it."""

    method: str
    path_template: str
    """The route's template with typed converters (``/files/{name:str}``), no host."""

    name: str | None
    """The F10 route name (explicit or derived), ``None`` when unnamed or ambiguous."""

    handler: Any
    """The handler function (``None`` for a plan read from a contract)."""

    params: tuple[ParamPlan, ...]
    """Path / query / header / cookie / host parameters a caller passes by name."""

    body: BodyPlan | None
    results: tuple[ResultPlan, ...]
    """The declared successes, in declaration order."""

    responses: tuple[ReflectedResponse, ...]
    """Every documented response: declared successes, ``@raises`` errors and ``responses=`` entries."""

    raises: tuple[type, ...]
    """The ``@raises`` error classes."""

    status_code: int
    """The effective success status of plain values."""

    consumes: tuple[str, ...] = ()
    produces: tuple[str, ...] = ()
    host: str | None = None
    """The canonical host pattern of a host-routed route."""

    stream: Literal["items", "sse"] | None = None
    """``"items"`` for ``StreamingResponse[T]``, ``"sse"`` for an ``EventStream`` route."""

    stream_item: Any = None
    """The item type ``T`` of a ``StreamingResponse[T]`` route."""

    server_params: tuple[tuple[str, str], ...] = ()
    """``(name, source)`` of every handler parameter the server fills (``Request``, DI, sessions …)."""

    version: str | None = None
    """The API version the route serves (``None``: version-neutral)."""

    version_wire: tuple[str, str, str] | None = None
    """How a client asks for :attr:`version`: ``("header" | "query" | "accept", name, value)``;
    ``None`` when the path says it or nothing is needed."""

    @property
    def key(self) -> tuple[str, str]:
        """``(METHOD, path_template)`` — unique per app and host."""
        return (self.method, self.path_template)

    @property
    def accepted(self) -> tuple[str, ...]:
        """The names a caller may pass: every parameter, then the body's."""
        names = [param.name for param in self.params]
        if self.body is not None:
            names.extend([self.body.name] if self.body.name else (p.name for p in self.body.params))
        return tuple(names)


def _checker(plan: Any) -> Callable[[Any], Any] | None:
    """A function validating Python values with ``plan``'s compiled node (``ValidationFailed``)."""
    node = getattr(plan, "node", None)
    if node is None:
        return None

    def check(value: Any) -> Any:
        from .._schema._issues import ValidationFailed, _Invalid

        try:
            return node.validate(value)
        except _Invalid as exc:
            raise ValidationFailed(exc.issues) from None

    return check


def _wire_fields(binding: Any) -> tuple[WireField, ...]:
    return tuple(
        WireField(field.wire, bool(field.sequence), bool(field.required), bool(field.file))
        for field in binding.fields
    )


def _pagination_params(ext: Any) -> tuple[ParamPlan, ...]:
    plan, cfg = ext.compiled, ext.compiled.config
    if plan.kind == "offset":
        names: tuple[tuple[str, Any], ...] = ((cfg.limit_param, int), (cfg.offset_param, int))
    elif plan.kind == "page":
        names = ((cfg.page_param, int), (cfg.per_page_param, int))
    else:
        names = ((cfg.cursor_param, str), (cfg.limit_param, int))
    return tuple(ParamPlan(name, "query", name, tp, False) for name, tp in names)


def _query_like(ext: Any, source: str) -> ParamPlan:
    plan = ext.compiled
    required = not ext.has_default
    wires = getattr(plan, "wires", None)
    if wires is not None:
        return ParamPlan(
            ext.name,
            "query",
            "",
            ext.inner_type,
            required and not plan.optional,
            fields=tuple(WireField(wire, bool(array)) for wire, array in wires),
        )
    descriptor = ext.field_descriptor
    key = getattr(plan, "key", None)
    if key is None:  # a hand-built extraction without a compiled plan
        key = descriptor.alias if descriptor and descriptor.alias else ext.name
        if source == "header" and not (descriptor and descriptor.alias):
            key = key.replace("_", "-")
    array = bool(
        getattr(plan, "is_list", False)
        or getattr(plan, "native_list", False)
        or getattr(plan, "split", False)
    )
    return ParamPlan(
        ext.name,
        source,  # type: ignore[arg-type]
        key,
        ext.inner_type,
        required,
        array,
        check=_checker(plan),
    )


def _form_params(ext: Any) -> tuple[ParamPlan, ...]:
    binding = ext.compiled
    required = not ext.has_default
    if binding is None or not getattr(binding, "fields", None):
        return (ParamPlan(ext.name, "form", "", ext.inner_type, required),)
    if binding.mode == "model":
        return (ParamPlan(ext.name, "form", "", ext.inner_type, required, fields=_wire_fields(binding)),)
    field = binding.fields[0]
    return (
        ParamPlan(
            ext.name,
            "file" if field.file else "form",
            field.wire,
            ext.inner_type,
            required,
            bool(field.sequence),
        ),
    )


def _results(table: Any) -> tuple[ResultPlan, ...]:
    from .._asgi._contracts import NO_BODY, OPAQUE, UNTYPED
    from ..types import Response

    if table is None:
        return ()
    out: list[ResultPlan] = []
    for member in table.members:
        body = member.body
        if body is NO_BODY:
            body = None
        elif body is OPAQUE:
            body = Response
        elif body is UNTYPED:
            body = Any
        out.append(ResultPlan(member.status, body, member.wrapper))
    return tuple(out)


def _stream_kind(ch: Any) -> Literal["items", "sse"] | None:
    from .._schema._compiler import split_annotated
    from ..sse import EventStream

    if ch.streaming_item_type is not None:
        return "items"
    base = split_annotated(getattr(ch, "return_annotation", None))[0]
    if base is EventStream:
        return "sse"
    table = ch.response_table
    if table is not None and any(member.body is EventStream for member in table.members):
        return "sse"
    return None


def plan_from_handler(method: str, ch: Any, name: str | None, *, app: Any = None) -> RoutePlan:
    """The :class:`RoutePlan` of one compiled handler (``name`` is its F10 route name).

    ``app`` tells how a client asks for the route's API version.
    """
    from ._app_reader import _reflected

    reflected = _reflected(method, ch.path_template, ch, name)
    params: list[ParamPlan] = []
    form: list[ParamPlan] = []
    server: list[tuple[str, str]] = []
    body: BodyPlan | None = None
    for ext in ch.extractions:
        source = ext.source
        if source in ("path", "query", "header", "cookie"):
            params.append(_query_like(ext, source))
        elif source == "host_param":
            params.append(ParamPlan(ext.name, "host", ext.name, ext.inner_type, not ext.has_default))
        elif source == "pagination":
            params.extend(_pagination_params(ext))
        elif source in ("form", "upload_file"):
            form.extend(_form_params(ext))
        elif source == "json":
            body = BodyPlan(
                "json",
                tuple(ch.consumes) or ("application/json",),
                ext.inner_type,
                not ext.has_default,
                name=ext.name,
                check=_checker(ext.compiled),
            )
        elif source == "merge_patch":
            # A client sends the patch document as it is: read as the model, a
            # partial mapping would be invalid and its nulls could be lost.
            body = BodyPlan(
                "json",
                tuple(ch.consumes),
                dict[str, Any],
                not ext.has_default,
                name=ext.name,
                check=_checker(ext.compiled),
            )
        elif source in ("bytes", "byte_stream"):
            body = BodyPlan(
                "bytes",
                tuple(ch.consumes) or ("application/octet-stream",),
                bytes,
                not ext.has_default,
                name=ext.name,
            )
        elif source == "stream":
            body = BodyPlan(
                "stream",
                ("application/x-ndjson", "application/json+stream", "text/event-stream"),
                ext.inner_type,
                not ext.has_default,
                name=ext.name,
            )
        else:
            server.append((ext.name, source))
    if form:
        multipart = any(p.source == "file" or any(f.file for f in p.fields) for p in form)
        accepted = tuple(ch.consumes)
        if multipart or (ch.form_plan is not None and ch.form_plan.requires_multipart):
            kind: Literal["form", "multipart"] = "multipart"
            media = tuple(m for m in accepted if m == "multipart/form-data") or ("multipart/form-data",)
        else:
            kind = "form"
            media = accepted or ("application/x-www-form-urlencoded",)
            if "application/x-www-form-urlencoded" in media:
                media = ("application/x-www-form-urlencoded",)
            else:
                kind = "multipart"
        body = BodyPlan(kind, media, None, any(p.required for p in form), params=tuple(form))
    covered = {p.wire_name for p in params if p.source == "path"}
    params.extend(
        ParamPlan(slot, "path", slot, str, True)
        for slot in dict.fromkeys(_PLACEHOLDER.findall(ch.path_template))
        if slot not in covered
    )
    table = ch.response_table
    versions = getattr(app, "_versions", None)
    return RoutePlan(
        method=method,
        path_template=ch.path_template,
        name=name,
        handler=ch.handler_fn,
        params=tuple(params),
        body=body,
        results=_results(table),
        responses=reflected.responses_typed,
        raises=reflected.raises,
        status_code=reflected.status_code,
        consumes=tuple(ch.consumes),
        produces=tuple(ch.produces),
        host=ch.host,
        stream=_stream_kind(ch),
        stream_item=ch.streaming_item_type,
        server_params=tuple(server),
        version=ch.version,
        version_wire=versions.wire_for(ch.version) if versions is not None else None,
    )


def compiled_app(app: Any) -> Any:
    """The :class:`~lauren.LaurenApp` behind ``app`` (a ``Lauren`` app is compiled on demand)."""
    compile_now = getattr(app, "_compile_now", None)
    if callable(compile_now) and not hasattr(app, "_handlers"):
        return compile_now()
    return app


def resolve_route(
    app: Any, handler: Any, route: str | tuple[str, str] | None = None, version: str | None = None
) -> tuple[Any, str, Any]:
    """``(NamedRoute, method, CompiledHandler)`` of ``handler`` on ``app`` (``LookupError`` when none)."""
    app = compiled_app(app)
    table = getattr(getattr(app, "_urls", None), "_table", None)
    handlers: dict[Any, Any] = getattr(app, "_handlers", None) or {}
    if table is None or not handlers:
        raise LookupError("the app has no compiled routes; build it with LaurenFactory.create first")
    if isinstance(route, tuple):
        method, path = route[0].upper(), route[1]
        listed = table.http_candidates(handler)
        picked = [r for r in listed if r.method == method and r.path_template == path]
        if picked:
            picked = table.pick_version(handler, picked, version, None)
        if len(picked) != 1:
            raise LookupError(
                f"{_label(handler)} has no route {method} {path}; its routes: "
                + (", ".join(f"{r.method} {r.path_template}" for r in listed) or "none")
            )
        named = picked[0]
    else:
        named = table.http_route(handler, route, version=version)
    ch = handlers.get(named.key)
    if ch is None:
        raise LookupError(f"{_label(handler)} ({named.method} {named.path_template}) is not a compiled route")
    return named, named.method, ch


def get_route_plan(
    app: Any, handler: Any, *, route: str | tuple[str, str] | None = None, version: str | None = None
) -> RoutePlan:
    """Return the :class:`RoutePlan` of ``handler`` on ``app``, before or after startup.

    ``handler`` is the route function (``UserController.get_user``, a ``Lauren``
    imperative function) or an F10 route name. A handler bound to several routes
    (stacked ``@get``) needs ``route=``: a route name, or ``(method, path_template)``.
    ``version=`` picks an API version of a versioned route (default: the app's default
    version). ``LookupError`` lists the candidates when the choice is ambiguous and when
    no route matches.

    Example::

        plan = get_route_plan(app, UserController.get_user)
        plan.method, plan.path_template   # ("GET", "/users/{id}")
        [p.name for p in plan.params]     # ["id"]
    """
    named, method, ch = resolve_route(app, handler, route, version)
    return plan_from_handler(method, ch, named.name, app=compiled_app(app))


def _label(handler: Any) -> str:
    return str(getattr(handler, "__qualname__", None) or handler)

"""Build OpenAPI contracts from startup-compiled routing and validation plans."""

from __future__ import annotations

import copy
import re
from collections.abc import Mapping
from typing import Any, ForwardRef, get_origin

from .._openapi._schema import _SchemaRegistry
from .._pagination._openapi import contribute_openapi as _contribute_pagination
from .._routing import ANY_METHOD
from .._routing._converters import is_builtin_converter
from .._schema._compiler import TypeCompiler, split_annotated, type_name
from .._schema._params import ModelPlan
from ..decorators import CACHE_RESPONSE_META, IDEMPOTENT_META, OPENAPI_SECURITY_META
from ..exceptions import OpenAPISchemaError
from ..openapi import OpenAPIConfig, OpenAPIContext, OpenAPIDocument, OpenAPIIssue, RouteInfo
from ..sse import EventStream
from ..streaming import FORMAT_TO_MEDIA_TYPE
from ._contracts import NO_BODY, OPAQUE, UNTYPED, describe_status

DEFAULT_INFO: dict[str, Any] = {"title": "lauren application", "version": "1.0.0"}
#: Keywords whose value maps names to schemas: the names are not keywords.
_NAMED_SCHEMAS = frozenset({"properties", "patternProperties", "$defs", "dependentSchemas", "schemas"})
_PARAM_LOCATIONS = {"path": "path", "query": "query", "header": "header", "cookie": "cookie"}


def _uses_if_match(compiled: Any) -> bool:
    """Whether a route reads ``If-Match`` (an ``IfMatch`` parameter or ``@require_if_match()``)."""
    policy = compiled.http_policy
    return (policy is not None and policy.require_if_match) or any(
        ext.source == "if_match" for ext in compiled.extractions
    )


_STATUS = re.compile(r"^[1-5](?:[0-9]{2}|XX)$")
_LOCATION_HEADER = {
    "description": "URL of the resource",
    "schema": {"type": "string", "format": "uri-reference"},
}


def _merge(target: dict[str, Any], extra: Mapping[str, Any]) -> None:
    for key, value in extra.items():
        if isinstance(value, Mapping) and isinstance(target.get(key), dict):
            _merge(target[key], value)
        else:
            target[key] = copy.deepcopy(value)


def _collect_guard_security(guards: tuple[type, ...]) -> list[dict[str, list[str]]] | None:
    groups: list[Any] = []
    for guard in guards:
        metadata = getattr(guard, OPENAPI_SECURITY_META, None)
        if metadata is not None and metadata.requirements:
            groups.append(metadata.requirements)
    if not groups:
        return None
    if len(groups) == 1:
        return [dict(requirement) for requirement in groups[0]]
    merged: dict[str, list[str]] = {}
    for group in groups:
        for requirement in group:
            merged.update(requirement)
    return [merged]


def _plain_schema(tp: Any) -> dict[str, Any]:
    registry = _SchemaRegistry(TypeCompiler())
    root = registry.schema(tp)
    document = {"schema": root, "components": {"schemas": registry.schemas}}
    registry.finalize(document)
    if "$ref" in root:
        definition = registry.schemas.get(root["$ref"].rsplit("/", 1)[-1], {})
        if "enum" in definition:
            return copy.deepcopy(definition)
    return root


def _python_type_to_schema(tp: Any) -> dict[str, Any]:
    """Compatibility helper using the native emitter, not a second translator.

    The legacy helper described unsupported types as ``{}`` rather than raising;
    the document builder itself reports them as issues (or errors in strict mode).
    """
    try:
        return _plain_schema(tp)
    except OpenAPISchemaError:
        return {}


class _ComponentRegistry:
    """Compatibility mapping for callers of the older private schema helpers."""

    def __init__(self) -> None:
        self._registry = _SchemaRegistry(TypeCompiler())
        self._schemas = self._registry.schemas

    def ensure(self, model: type) -> str:
        schema = self._registry.schema(model)
        doc = {"schema": schema, "components": {"schemas": self._schemas}}
        self._registry.finalize(doc)
        return schema["$ref"]

    def as_dict(self) -> dict[str, Any]:
        return dict(self._schemas)

    def __contains__(self, key: object) -> bool:
        return key in self._schemas

    def __getitem__(self, key: str) -> dict[str, Any]:
        return self._schemas[key]

    def __setitem__(self, key: str, value: dict[str, Any]) -> None:
        self._schemas[key] = value

    def setdefault(self, key: str, default: dict[str, Any]) -> dict[str, Any]:
        return self._schemas.setdefault(key, default)


def _ensure_component(components: dict[str, Any], model: type) -> str:
    """Compatibility entry point backed by the same native schema registry."""
    schemas = components["schemas"]
    if isinstance(schemas, _ComponentRegistry):
        return schemas.ensure(model)
    registry = _SchemaRegistry(TypeCompiler())
    result = registry.schema(model)
    document = {"schema": result, "components": {"schemas": registry.schemas}}
    registry.finalize(document)
    for name, schema in registry.schemas.items():
        if name in schemas and schemas[name] != schema:
            raise OpenAPISchemaError(
                "component names conflict", detail={"reason": "component_name_conflict", "name": name}
            )
        schemas[name] = schema
    return result["$ref"]


def _apply_field_descriptor(schema: dict[str, Any], descriptor: Any) -> dict[str, Any]:
    for attr, keyword in (
        ("ge", "minimum"),
        ("le", "maximum"),
        ("gt", "exclusiveMinimum"),
        ("lt", "exclusiveMaximum"),
        ("min_length", "minLength"),
        ("max_length", "maxLength"),
        ("pattern", "pattern"),
        ("example", "example"),
    ):
        value = getattr(descriptor, attr, None)
        if value is not None:
            schema[keyword] = value
    return schema


def _error_summary(error: type, status: int) -> str:
    description = (error.__dict__.get("__doc__") or "").strip()
    return description.split("\n", 1)[0].strip() if description else describe_status(status)


class _OpenAPIBuilder:
    def __init__(self, app: Any, config: OpenAPIConfig, document: OpenAPIDocument | None) -> None:
        self.app, self.config, self.document = app, config, document
        self.issues: list[OpenAPIIssue] = []
        self.notes: list[OpenAPIIssue] = []
        self.compiler = getattr(app, "type_compiler", None) or TypeCompiler()
        self.registry = _SchemaRegistry(
            self.compiler, component_names=config.component_names, on_issue=self.issue
        )
        self.components = self.registry.schemas
        self.routes: list[RouteInfo] = []
        self.operation_ids: set[str] = set()
        #: The next suffix to try per duplicated ID. IDs are never given back, so lower ones stay taken.
        self.operation_suffixes: dict[str, int] = {}
        self.where: dict[str, Any] = {}
        versions = getattr(app, "_versions", None)
        #: The app's compiled ``versioning=``, or ``None`` for an app without it.
        self.versioning = versions if versions is not None and versions.config is not None else None
        #: Handlers that serve several API versions in this document.
        self.multi_version: set[tuple[Any, Any]] = set()

    def issue(
        self, reason: str, target: Any = None, where: Mapping[str, Any] | None = None, message: str = ""
    ) -> None:
        location = dict(self.where if where is None else where)
        issue = OpenAPIIssue(
            str(location.get("route", "")),
            str(location.get("method", "")),
            str(location.get("location", "schema")),
            reason,
            type_name(target) if target is not None else "",
            message,
        )
        (self.notes if reason == "untyped_response" else self.issues).append(issue)

    def schema(
        self, tp: Any, *, node: Any = None, mode: str = "validation", location: str = "schema"
    ) -> dict[str, Any]:
        return self.registry.schema(tp, node=node, mode=mode, where={**self.where, "location": location})

    def _route_info(self, entry: Any, compiled: Any) -> RouteInfo:
        route = entry.metadata["route_meta"]
        controller = entry.metadata["controller_meta"]
        # Tags: the route's, else the controller's, else the owning module's (or its closest ancestor's).
        module_tags = getattr(getattr(compiled, "module_policies", None), "tags", ())
        return RouteInfo(
            compiled.controller_cls if compiled else entry.handler_class,
            compiled.handler_fn if compiled else entry.handler,
            entry.method,
            entry.path_template,
            getattr(compiled, "route_name", None) or route.name,
            tuple(getattr(compiled, "versions", ())),
            tuple(route.tags or controller.tags or module_tags),
            getattr(compiled, "owning_module", None),
        )

    def _included(self, info: RouteInfo, hidden: bool) -> bool:
        document = self.document
        if document is None:
            return not hidden
        selected = (
            (not document.tags or bool(set(info.tags).intersection(document.tags)))
            and (not document.modules or info.module in document.modules)
            and (
                not document.versions
                or bool(set(info.versions).intersection(document.versions))
                # A version-neutral route is part of every version.
                or (self.versioning is not None and not info.versions)
            )
        )
        if document.include is not None:
            try:
                selected = selected and bool(document.include(info))
            except Exception as exc:
                self.issue("document_filter_error", info.handler, message=str(exc))
                return False
        if hidden and selected and document.include is not None:
            self.issue(
                "hidden_route_in_document", info.handler, message="a document filter selected a hidden route"
            )
        return selected and not hidden

    def _operation_id(self, info: RouteInfo, meta: Any, count: int, ordinal: int) -> str:
        if meta.operation_id is not None:
            value = meta.operation_id
        elif callable(self.config.operation_ids):
            try:
                value = self.config.operation_ids(info)
            except Exception as exc:
                self.issue("operation_id_error", info.handler, message=str(exc))
                value = ""
        else:
            method = getattr(info.handler, "__name__", "operation")
            imperative = info.controller is not None and info.controller.__name__ == "_LaurenAppController"
            value = (
                method
                if self.config.operation_ids == "method" or imperative
                else f"{info.controller.__name__ if info.controller else 'App'}_{method}"
            )
            if count > 1:
                value += "_" + (
                    info.name.replace(".", "_") if meta.name and info.name else f"{info.method}_{ordinal}"
                )
        if (
            info.versions
            and not callable(self.config.operation_ids)
            and (info.controller, info.handler) in self.multi_version
        ):
            value += "_v" + re.sub(r"[^A-Za-z0-9]+", "_", info.versions[0])
        if not isinstance(value, str) or not value.strip():
            self.issue("invalid_operation_id", info.handler, message="operation IDs must be nonempty strings")
            value = f"operation_{len(self.operation_ids) + 1}"
        if value in self.operation_ids:
            self.issue("duplicate_operation_id", info.handler, message=f"duplicate operationId {value!r}")
            base, suffix = value, self.operation_suffixes.get(value, 2)
            while value in self.operation_ids:
                value = f"{base}_{suffix}"
                suffix += 1
            self.operation_suffixes[base] = suffix
        self.operation_ids.add(value)
        return value

    def _parameters(self, compiled: Any, entry: Any) -> list[dict[str, Any]]:
        parameters: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        for ext in compiled.extractions if compiled else ():
            location = _PARAM_LOCATIONS.get(ext.source)
            if location is None:
                continue
            plan = ext.compiled
            if isinstance(plan, ModelPlan):
                root = self.schema(plan.model, node=plan.node, location=f"{location}.{ext.name}")
                root = self._dereference(root)
                properties, required = root.get("properties", {}), root.get("required", ())
                fields = [
                    (name, properties.get(name, {}), name in required and not plan.optional, array)
                    for name, array in plan.wires
                ]
            else:
                descriptor = ext.field_descriptor
                name = descriptor.alias if descriptor and descriptor.alias else ext.name
                if location == "header":
                    name = name.replace("_", "-")
                schema = self.schema(
                    ext.inner_type, node=getattr(plan, "node", None), location=f"{location}.{name}"
                )
                converter = entry.converters.get(ext.name) if location == "path" else None
                if converter is not None and not (
                    is_builtin_converter(converter) and converter.name in ("str", "path")
                ):
                    if ext.inner_type in (str, converter.python_type):
                        schema = dict(converter.openapi_schema())
                fields = [(name, schema, location == "path" or not ext.has_default, self._array(schema))]
            for name, schema, required, array in fields:
                key = location, name.lower() if location == "header" else name
                if key in seen:
                    self.issue(
                        "duplicate_parameter",
                        ext.inner_type,
                        message=f"parameter {location}.{name} occurs twice",
                    )
                    continue
                seen.add(key)
                parameter: dict[str, Any] = {
                    "name": name,
                    "in": location,
                    "required": required,
                    "schema": schema,
                }
                if array and location == "query":
                    parameter.update(style="form", explode=True)
                descriptor = ext.field_descriptor
                if descriptor is not None and not isinstance(plan, ModelPlan):
                    if descriptor.description:
                        parameter["description"] = descriptor.description
                    if getattr(descriptor, "deprecated", False):
                        parameter["deprecated"] = True
                    examples = getattr(descriptor, "examples", None)
                    if isinstance(examples, Mapping):
                        parameter["examples"] = copy.deepcopy(dict(examples))
                    elif examples is not None:
                        schema["examples"] = copy.deepcopy(list(examples))
                    elif descriptor.example is not None:
                        parameter["example"] = descriptor.example
                    if ext.has_default and ext.default is not ... and ext.default is not None:
                        schema.setdefault("default", copy.deepcopy(ext.default))
                parameters.append(parameter)
        # A path template parameter the handler does not read (a module / controller prefix
        # parameter used by a guard, say) is still part of the URL: document it.
        for name in entry.param_names:
            if ("path", name) in seen:
                continue
            converter = entry.converters.get(name)
            schema = (
                dict(converter.openapi_schema())
                if converter is not None
                and not (is_builtin_converter(converter) and converter.name in ("str", "path"))
                else {"type": "string"}
            )
            parameters.append({"name": name, "in": "path", "required": True, "schema": schema})
        if compiled is not None and _uses_if_match(compiled) and ("header", "if-match") not in seen:
            policy = compiled.http_policy
            parameters.append(
                {
                    "name": "If-Match",
                    "in": "header",
                    "required": bool(policy is not None and policy.require_if_match),
                    "description": "Entity-tag of the version being modified (optimistic concurrency).",
                    "schema": {"type": "string"},
                }
            )
        idempotency = getattr(compiled.handler_fn, IDEMPOTENT_META, None) if compiled is not None else None
        if idempotency is not None and ("header", idempotency.header.lower()) not in seen:
            parameters.append(
                {
                    "name": idempotency.header,
                    "in": "header",
                    "required": idempotency.required,
                    "description": "Unique per operation: a retry with the same key gets the first response.",
                    "schema": {"type": "string", "minLength": 1, "maxLength": 255},
                }
            )
        version = getattr(compiled, "version", None)
        wire = self.versioning.wire_for(version) if self.versioning is not None else None
        if wire is not None and wire.location != "accept" and (wire.location, wire.name) not in seen:
            parameters.append(
                {
                    "name": wire.name,
                    "in": wire.location,
                    "required": version != self.versioning.config.default,  # type: ignore[union-attr]
                    "description": "Selects this API version.",
                    "schema": {"type": "string", "const": wire.value},
                    "x-lauren-version": True,
                }
            )
        return parameters

    def _shadowed(self, entries: list[Any]) -> set[Any]:
        """Entries another API version replaces: a document has one operation per path and method.

        Kept: the document's own version, else the default one, else the newest, else the
        version-neutral route.
        """
        if self.versioning is None:
            return set()
        from .._versioning._runtime import _shape

        order = {version: i for i, version in enumerate(self.versioning.versions)}
        default = self.versioning.config.default
        groups: dict[Any, dict[str | None, list[Any]]] = {}
        for entry in entries:
            key = entry.host, _shape(entry.path_template), entry.method
            groups.setdefault(key, {}).setdefault(entry.version, []).append(entry.handler_key)
        out: set[Any] = set()
        for versions in groups.values():
            kept = max(versions, key=lambda v: (v == default and v is not None, order.get(v, -1)))
            out.update(key for version, keys in versions.items() if version != kept for key in keys)
        return out

    @staticmethod
    def _array(schema: Mapping[str, Any]) -> bool:
        return schema.get("type") == "array" or any(
            _OpenAPIBuilder._array(item) for item in schema.get("anyOf", ())
        )

    def _dereference(self, schema: dict[str, Any]) -> dict[str, Any]:
        seen = set()
        while "$ref" in schema and schema["$ref"] not in seen:
            seen.add(schema["$ref"])
            schema = self.components.get(schema["$ref"].rsplit("/", 1)[-1], {})
        return schema

    def _body(self, compiled: Any) -> dict[str, Any] | None:
        if compiled is None:
            return None
        form = compiled.form_plan
        if form is not None:
            schema = form.schema(
                self.components, schema_factory=lambda tp, node: self.schema(tp, node=node, location="body")
            )
            encoding = form.encoding()
            return {
                "required": any(
                    not ext.has_default
                    for ext in compiled.extractions
                    if ext.source in ("form", "upload_file")
                ),
                "content": {
                    media: {
                        "schema": schema,
                        **({"encoding": encoding} if encoding and media == "multipart/form-data" else {}),
                    }
                    for media in compiled.consumes
                },
            }
        for ext in compiled.extractions:
            if ext.source not in ("json", "merge_patch", "bytes", "byte_stream", "stream"):
                continue
            streaming = ext.source == "stream"
            if ext.source in ("bytes", "byte_stream"):
                schema = {"type": "string", "contentMediaType": "application/octet-stream"}
                media = compiled.consumes or ("application/octet-stream",)
            else:
                schema = self.schema(
                    ext.inner_type, node=getattr(ext.compiled, "node", None), location="body"
                )
                media = (
                    tuple(FORMAT_TO_MEDIA_TYPE.values())
                    if streaming
                    else (
                        compiled.consumes
                        if compiled.consumes_declared or ext.source == "merge_patch"
                        else ("application/json",)
                    )
                )
            body: dict[str, Any] = {
                "required": not ext.has_default,
                "content": {name: {"schema": schema} for name in media},
            }
            examples = getattr(compiled.route_meta, "examples", None)
            if examples:
                for value in body["content"].values():
                    value["examples"] = copy.deepcopy(dict(examples))
            if streaming:
                body["x-streaming"] = True
            return body
        return None

    def _error_schema(
        self, *, validation: bool = False, code: str | None = None, status: int | None = None
    ) -> dict[str, Any]:
        problem = self.app._error_format != "default"
        if problem:
            name = "LaurenValidationProblem" if validation else "LaurenProblemDetails"
            properties: dict[str, Any] = {
                "type": {"type": "string"},
                "title": {"type": "string"},
                "status": {"type": "integer"},
                "detail": {"type": "string"},
                "instance": {"type": "string"},
                "code": {"type": "string"},
            }
            schema: dict[str, Any] = {"type": "object", "properties": properties}
            if validation:
                properties["issues"] = self._issues_schema()
        else:
            name = "LaurenValidationErrorEnvelope" if validation else "LaurenErrorEnvelope"
            detail: dict[str, Any] = {"type": "object"}
            if validation:
                detail["required"] = ["issues"]
                detail["properties"] = {"issues": self._issues_schema()}
            schema = {
                "type": "object",
                "required": ["error"],
                "properties": {
                    "error": {
                        "type": "object",
                        "required": ["code", "message"],
                        "properties": {
                            "code": {"type": "string"},
                            "message": {"type": "string"},
                            "detail": detail,
                        },
                    }
                },
            }
        self.components.setdefault(name, schema)
        reference: dict[str, Any] = {"$ref": f"#/components/schemas/{name}"}
        if code is not None:
            pinned: dict[str, Any] = {"code": {"const": code}}
            if problem and status is not None:
                pinned["status"] = {"const": status}
            fields = pinned if problem else {"error": {"properties": pinned}}
            reference = {"allOf": [reference, {"properties": fields}]}
        return reference

    def _issues_schema(self) -> dict[str, Any]:
        self.components.setdefault(
            "LaurenValidationIssue",
            {
                "type": "object",
                "required": ["loc", "type", "msg"],
                "properties": {
                    "loc": {"type": "array", "items": {"anyOf": [{"type": "string"}, {"type": "integer"}]}},
                    "type": {"type": "string"},
                    "msg": {"type": "string"},
                    "ctx": {"type": "object"},
                },
            },
        )
        return {"type": "array", "items": {"$ref": "#/components/schemas/LaurenValidationIssue"}}

    def _add_errors(self, responses: dict[str, Any], compiled: Any) -> None:
        if compiled is None:
            return
        mode = self.config.error_responses
        media = "application/json" if self.app._error_format == "default" else "application/problem+json"
        declared: dict[int, list[Any]] = {}
        if mode != "none":
            for spec in compiled.raises:
                declared.setdefault(spec.status_code, []).append(spec)
            for status, specs in declared.items():
                codes = list(dict.fromkeys(spec.code for spec in specs))
                schemas = [self._error_schema(code=code, status=status) for code in codes]
                responses[str(status)] = {
                    "description": "; ".join(
                        dict.fromkeys(
                            spec.description or _error_summary(spec.exc_type, status) for spec in specs
                        )
                    ),
                    "content": {media: {"schema": schemas[0] if len(schemas) == 1 else {"oneOf": schemas}}},
                    "x-lauren-error-codes": codes,
                }
        if mode != "auto":
            return
        statuses = set()
        if any(
            ext.source in (*_PARAM_LOCATIONS, "json", "merge_patch", "form", "upload_file", "state", "stream")
            for ext in compiled.extractions
        ):
            statuses.add(422)
        validates = 422 in statuses
        idempotent = getattr(compiled.handler_fn, IDEMPOTENT_META, None) is not None
        if idempotent:
            statuses.update((400, 409, 422))
        guards = (*self.app._global_guards, *compiled.guards)
        if guards:
            statuses.add(403)
        if any(getattr(guard, OPENAPI_SECURITY_META, None) is not None for guard in guards):
            statuses.add(401)
        if any(ext.reads_body for ext in compiled.extractions):
            statuses.add(413)
        if _uses_if_match(compiled):
            statuses.add(412)
            if compiled.http_policy is not None and compiled.http_policy.require_if_match:
                statuses.add(428)
        if compiled.content_gate is not None and compiled.content_gate.strict:
            statuses.add(415)
        if compiled.negotiation is not None and compiled.negotiation.strict:
            statuses.add(406)
        if compiled.lifetime is not None and compiled.lifetime.can_time_out:
            statuses.add(504)  # a time budget (``timeout=``, a trusted inbound deadline) can run out
        if self.config.include_500:
            statuses.add(500)
        for status in sorted(statuses):
            schema = self._error_schema(validation=status == 422 and validates)
            if status == 422 and validates and idempotent:
                schema = {"anyOf": [schema, self._error_schema()]}
            responses.setdefault(
                str(status),
                {
                    "description": describe_status(status),
                    "content": {media: {"schema": schema}},
                },
            )

    def _responses(self, compiled: Any, meta: Any) -> dict[str, Any]:
        responses: dict[str, Any] = {}
        table = compiled.response_table if compiled else None
        if table is None:
            responses["200"] = {"description": "Success"}
            self.issue("untyped_response", message="no compiled response annotation")
        else:
            for member in table.members:
                entry: dict[str, Any] = {"description": member.description or describe_status(member.status)}
                body, _ = split_annotated(member.body)
                if (
                    body is OPAQUE
                    and split_annotated(getattr(compiled, "return_annotation", None))[0] is EventStream
                ):
                    body = EventStream
                if table.stream_item is not None:
                    schema = self.schema(table.stream_item, mode="serialization", location="response")
                    entry["content"] = {media: {"schema": schema} for media in FORMAT_TO_MEDIA_TYPE.values()}
                elif body is UNTYPED:
                    self.issue("untyped_response", message="response body is not annotated")
                    if (
                        meta.responses
                        and not table.status_declared
                        and member.status not in meta.responses
                        and str(member.status) not in meta.responses
                    ):
                        continue
                    if compiled.negotiation is not None:
                        entry["content"] = {media: {} for media in compiled.produces}
                elif body is OPAQUE or body is NO_BODY:
                    pass
                elif isinstance(body, (str, ForwardRef)):
                    self.issue(
                        "unresolvable_response", body, message="return annotation could not be resolved"
                    )
                elif body is EventStream:
                    entry["content"] = {"text/event-stream": {"schema": {"type": "string"}}}
                elif body is str:
                    entry["content"] = {"text/plain": {"schema": {"type": "string"}}}
                elif body is bytes:
                    entry["content"] = {
                        "application/octet-stream": {
                            "schema": {"type": "string", "contentMediaType": "application/octet-stream"}
                        }
                    }
                else:
                    from .._pagination._page import PageResponse

                    if get_origin(body) not in PageResponse.__subclasses__():
                        schema = self.schema(member.body, mode="serialization", location="response")
                        produces = compiled.produces or ("application/json",)
                        entry["content"] = {media: {"schema": schema} for media in produces}
                if member.location:
                    entry.setdefault("headers", {})["Location"] = copy.deepcopy(_LOCATION_HEADER)
                responses[str(member.status)] = entry
            if meta.response_headers:
                primary = str(table.default_status)
                responses.setdefault(
                    primary, {"description": describe_status(table.default_status)}
                ).setdefault("headers", {}).update(
                    {
                        name: {"description": value, "schema": {"type": "string"}}
                        if isinstance(value, str)
                        else copy.deepcopy(value)
                        for name, value in meta.response_headers.items()
                    }
                )
        self._add_errors(responses, compiled)
        for status, value in meta.responses.items():
            key = str(status)
            if key != "default" and not _STATUS.fullmatch(key):
                self.issue("invalid_response_status", message=f"invalid response status {status!r}")
                continue
            if (
                key.isdigit()
                and key.startswith("2")
                and table is not None
                and int(key) not in {member.status for member in table.members}
            ):
                self.issue(
                    "manual_response_conflicts_with_contract",
                    message=f"manual status {key} differs from the declared response table",
                )
            responses[key] = (
                copy.deepcopy(value) if isinstance(value, Mapping) else {"description": str(value)}
            )
        return responses

    def build(self) -> dict[str, Any]:
        entries = []
        counts: dict[tuple[Any, ...], int] = {}
        for entry in self.app.router.routes():
            if entry.method == ANY_METHOD:
                continue
            compiled = self.app._handlers.get(entry.handler_key)
            info = self._route_info(entry, compiled)
            meta, ctrl = entry.metadata["route_meta"], entry.metadata["controller_meta"]
            hidden = not meta.include_in_schema or not getattr(ctrl, "include_in_schema", True)
            if not hidden:
                key = info.controller, info.handler, info.versions
                counts[key] = counts.get(key, 0) + 1
            entries.append((entry, compiled, info, meta, ctrl, hidden))
        # The registry finalizes late collisions after all visible operations.
        # Do not emit hidden routes or wrapper types merely to reserve names.
        paths: dict[str, Any] = {}
        guard_schemes: dict[str, Any] = {}
        tag_info = {str(tag["name"]): dict(tag) for tag in self.config.tags if "name" in tag}
        ordinals: dict[tuple[Any, ...], int] = {}
        selected = []
        for candidate in entries:
            info = candidate[2]
            self.where = {"route": info.path_template, "method": info.method, "location": "operation"}
            if self._included(info, candidate[5]):
                selected.append(candidate)
        shadowed = self._shadowed([candidate[0] for candidate in selected])
        selected = [candidate for candidate in selected if candidate[0].handler_key not in shadowed]
        served: dict[tuple[Any, Any], set[Any]] = {}
        for _, _, info, *_ in selected:
            served.setdefault((info.controller, info.handler), set()).add(info.versions)
        self.multi_version = {target for target, versions in served.items() if len(versions) > 1}
        for entry, compiled, info, meta, ctrl, _ in selected:
            self.where = {"route": info.path_template, "method": info.method, "location": "operation"}
            self.routes.append(info)
            key = info.controller, info.handler, info.versions
            ordinals[key] = ordinals.get(key, 0) + 1
            operation: dict[str, Any] = {
                "operationId": self._operation_id(info, meta, counts.get(key, 1), ordinals[key])
            }
            for name in ("summary", "description"):
                value = getattr(meta, name) or getattr(ctrl, name)
                if value:
                    operation[name] = value
            if info.tags:
                operation["tags"] = list(info.tags)
                for name in info.tags:
                    tag_info.setdefault(name, {"name": name})
            deprecation = getattr(compiled, "deprecation", None)
            if meta.deprecated or ctrl.deprecated or deprecation is not None:
                operation["deprecated"] = True
            if deprecation is not None and deprecation.sunset is not None:
                operation["x-sunset"] = deprecation.sunset.isoformat()
            if info.versions:
                operation["x-api-version"] = info.versions[0]
                wire = self.versioning.wire_for(info.versions[0]) if self.versioning is not None else None
                if wire is not None and wire.location == "accept":
                    operation["x-lauren-accept"] = wire.value
            parameters = self._parameters(compiled, entry)
            if parameters:
                operation["parameters"] = parameters
            body = self._body(compiled)
            if body is not None:
                operation["requestBody"] = body
            operation["responses"] = self._responses(compiled, meta)
            if compiled is not None:
                if (
                    compiled.streaming_item_type is not None
                    or split_annotated(getattr(compiled, "return_annotation", None))[0] is EventStream
                    or any(member.body is EventStream for member in compiled.response_table.members)
                ):
                    operation["x-streaming"] = True
                policy = getattr(compiled.handler_fn, CACHE_RESPONSE_META, None)
                if policy is not None:
                    operation["x-cache-ttl"] = policy.ttl
                table = compiled.response_table
                page_type = meta.response_model or (
                    table.bare.body if table is not None and table.bare is not None else None
                )
                _contribute_pagination(
                    operation,
                    extractions=compiled.extractions,
                    response_type=page_type,
                    status=str(table.default_status) if table is not None else "200",
                    components={"schemas": self.components},
                    app_config=self.app._pagination,
                    item_schema=lambda tp, _: self.schema(tp, mode="serialization"),
                )
                guards = (*self.app._global_guards, *compiled.guards)
                security = ctrl.security or _collect_guard_security(guards)
                for guard in guards if not ctrl.security else ():
                    metadata = getattr(guard, OPENAPI_SECURITY_META, None)
                    if metadata is not None:
                        guard_schemes.update(metadata.schemes)
                if security:
                    operation["security"] = [dict(value) for value in security]
            host = getattr(entry, "_host_pattern", None)
            if host is not None:
                server: dict[str, Any] = {"url": host.openapi_url()}
                if host.param_names:
                    server["variables"] = {name: {"default": name} for name in host.param_names}
                operation["servers"] = [server]
            extra = getattr(meta, "openapi_extra", None)
            if extra:
                _merge(operation, extra)
            item = paths.setdefault(entry.path_format, {})
            previous = item.get(entry.method.lower())
            if previous is not None:
                known = {server["url"] for server in previous.get("servers", ())}
                for server in operation.get("servers", ()):
                    if server["url"] not in known:
                        previous.setdefault("servers", []).append(server)
                continue
            item[entry.method.lower()] = operation
        document_info = {
            **DEFAULT_INFO,
            **dict(self.config.info or {}),
            **(dict(self.document.info or {}) if self.document else {}),
        }
        doc: dict[str, Any] = {
            "openapi": "3.1.0",
            "info": document_info,
            "paths": paths,
            "components": {"schemas": self.components},
        }
        servers = self.config.servers or ([{"url": self.app._root_path}] if self.app._root_path else ())
        if servers:
            doc["servers"] = [dict(server) for server in servers]
        security_schemes = {**guard_schemes, **(self.config.security_schemes or {})}
        if security_schemes:
            doc["components"]["securitySchemes"] = copy.deepcopy(security_schemes)
        if tag_info:
            doc["tags"] = list(tag_info.values())
        if self.config.webhooks:
            hooks: dict[str, Any] = {}
            for webhook in self.config.webhooks:
                self.where = {"route": webhook.name, "method": webhook.method, "location": "webhook"}
                operation = {
                    "requestBody": {
                        "required": True,
                        "content": {"application/json": {"schema": self.schema(webhook.payload)}},
                    },
                    "responses": copy.deepcopy(dict(webhook.responses))
                    if webhook.responses
                    else {"200": {"description": "OK"}},
                }
                if webhook.description:
                    operation["description"] = webhook.description
                hooks.setdefault(webhook.name, {})[webhook.method.lower()] = operation
            doc["webhooks"] = hooks
        self.registry.finalize(doc)
        context = OpenAPIContext(tuple(self.routes), self.compiler, self.config)
        for transformer in self.config.transformers:
            try:
                result = transformer(doc, context)
                if result is not None:
                    self.issue(
                        "invalid_transformer",
                        transformer,
                        message="a transformer must mutate the document and return None",
                    )
            except Exception as exc:
                self.issue("transformer_error", transformer, message=str(exc))
        self._validate(doc)
        self.app._openapi_issues = (*getattr(self.app, "_openapi_issues", ()), *self.issues)
        if self.issues and self.config.strict:
            raise OpenAPISchemaError(
                f"OpenAPI document has {len(self.issues)} issue(s)",
                detail={"issues": [issue.to_dict() for issue in self.issues]},
            )
        logger = getattr(self.app, "logger", None)
        if logger is not None:
            if self.issues:
                logger.warn(
                    f"OpenAPI: {len(self.issues)} issue(s); set strict=True to fail", context="OpenAPI"
                )
            for issue in (*self.issues, *self.notes):
                logger.verbose(
                    f"{issue.method} {issue.route} {issue.location}: {issue.reason}: {issue.message}",
                    context="OpenAPI",
                )
        return doc

    def _validate(self, doc: dict[str, Any]) -> None:
        self.where = {"location": "document"}
        if doc.get("openapi") != "3.1.0":
            self.issue("invalid_document", message="the document must declare OpenAPI 3.1.0")
        info = doc.get("info")
        if not isinstance(info, dict) or any(
            not isinstance(info.get(key), str) or not info[key] for key in ("title", "version")
        ):
            self.issue("invalid_document", message="info requires nonempty string title and version")
        methods = ("get", "put", "post", "delete", "options", "head", "patch", "trace")
        ids: set[str] = set()
        for section in ("paths", "webhooks"):
            paths = doc.get(section, {})
            if not isinstance(paths, dict):
                self.issue("invalid_document", message=f"{section} must be a mapping")
                continue
            for path, item in paths.items():
                self.where = {"route": str(path), "location": section}
                if (
                    not isinstance(path, str)
                    or (section == "paths" and not path.startswith("/"))
                    or not isinstance(item, dict)
                ):
                    self.issue("invalid_document", message=f"invalid {section} item {path!r}")
                    continue
                for method, operation in item.items():
                    if method not in methods:
                        continue
                    self.where = {"route": path, "method": method.upper(), "location": "operation"}
                    if not isinstance(operation, dict):
                        self.issue("invalid_operation", message="an operation must be a mapping")
                        continue
                    operation_id = operation.get("operationId")
                    if operation_id is not None or section == "paths":
                        if not isinstance(operation_id, str) or not operation_id.strip():
                            self.issue(
                                "invalid_operation_id", message="operationId must be a nonempty string"
                            )
                        elif operation_id in ids:
                            self.issue(
                                "duplicate_operation_id", message=f"duplicate operationId {operation_id!r}"
                            )
                        else:
                            ids.add(operation_id)
                    responses = operation.get("responses")
                    if not isinstance(responses, dict) or not responses:
                        self.issue("invalid_response", message="an operation needs a response mapping")
                    else:
                        for status, response in responses.items():
                            if not isinstance(status, str) or (
                                status != "default" and not _STATUS.fullmatch(status)
                            ):
                                self.issue(
                                    "invalid_response_status", message=f"invalid response status {status!r}"
                                )
                            if not isinstance(response, dict) or (
                                "$ref" not in response and not isinstance(response.get("description"), str)
                            ):
                                self.issue(
                                    "invalid_response", message=f"response {status!r} requires a description"
                                )
                            if (
                                status in ("204", "304")
                                and isinstance(response, dict)
                                and response.get("content")
                            ):
                                self.issue(
                                    "body_not_allowed", message=f"response {status} cannot carry content"
                                )
                    parameters = operation.get("parameters", [])
                    if not isinstance(parameters, list):
                        self.issue("invalid_parameter", message="parameters must be an array")
                        continue
                    seen: set[tuple[str, str]] = set()
                    for parameter in parameters:
                        if not isinstance(parameter, dict):
                            self.issue("invalid_parameter", message="each parameter must be a mapping")
                            continue
                        if "$ref" in parameter:
                            continue
                        name, location = parameter.get("name"), parameter.get("in")
                        if (
                            not isinstance(name, str)
                            or not name
                            or location not in ("query", "header", "path", "cookie")
                        ):
                            self.issue("invalid_parameter", message="parameter name/in is invalid")
                            continue
                        key = location, name.lower() if location == "header" else name
                        if key in seen:
                            self.issue(
                                "duplicate_parameter", message=f"parameter {location}.{name} occurs twice"
                            )
                        seen.add(key)
                        if location == "path" and parameter.get("required") is not True:
                            self.issue("invalid_parameter", message="path parameters must be required")
        active: set[int] = set()
        resolved: set[str] = set()  # most references repeat: the error schemas are on every operation

        def check_ref(ref: str) -> None:
            target: Any = doc
            for part in ref[2:].split("/"):
                part = part.replace("~1", "/").replace("~0", "~")
                if not isinstance(target, dict) or part not in target:
                    self.issue("unresolved_reference", message=f"unresolved $ref {ref}")
                    return
                target = target[part]
            resolved.add(ref)

        # ``value`` is a dict or a list at ``.../parent/key``, ``depth`` keys below the document.
        def visit(value: Any, parent: str, key: str, depth: int, in_schema: bool, opaque: bool) -> None:
            if id(value) in active:
                self.issue("invalid_document", message="the document contains a cyclic JSON value")
                return
            active.add(id(value))
            in_schema = (
                in_schema or key == "schema" or (depth == 2 and key == "schemas" and parent == "components")
            )
            try:
                if isinstance(value, list):
                    for index, nested in enumerate(value):
                        if isinstance(nested, (dict, list)):
                            visit(nested, key, str(index), depth + 1, in_schema, opaque)
                    return
                named_map = key in _NAMED_SCHEMAS
                if not opaque:
                    ref = value.get("$ref")
                    if isinstance(ref, str) and ref not in resolved and ref.startswith("#/"):
                        check_ref(ref)
                    if in_schema and not named_map and isinstance(value.get("nullable"), bool):
                        self.issue("invalid_nullability", message="OpenAPI 3.1 uses null types, not nullable")
                for name, nested in value.items():
                    if not isinstance(nested, (dict, list)):
                        continue
                    name = str(name)
                    payload = not named_map and (
                        name in ("example", "default", "enum", "const")
                        or (name == "examples" and isinstance(nested, list))
                        or (name == "value" and parent == "examples")
                        or name.startswith("x-")
                    )
                    visit(nested, key, name, depth + 1, in_schema, opaque or payload)
            finally:
                active.remove(id(value))

        visit(doc, "", "", 0, False, False)


def generate_openapi(
    app: Any, *, config: OpenAPIConfig | None = None, document: OpenAPIDocument | None = None
) -> dict[str, Any]:
    """Build one contract; normal application access serves its per-app cache."""
    if config is None:
        config = getattr(app, "_openapi_config", None) or OpenAPIConfig(
            info=getattr(app, "_openapi_info", None),
            servers=getattr(app, "_openapi_servers", None) or (),
            security_schemes=getattr(app, "_openapi_security_schemes", None),
            url=None,
            ui=(),
        )
    return _OpenAPIBuilder(app, config, document).build()

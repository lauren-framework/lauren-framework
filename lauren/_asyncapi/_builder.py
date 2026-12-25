"""Build an AsyncAPI 3.0 document from the startup-compiled WebSocket gateways.

The generator reads only what the factory already compiled — ``CompiledGateway``
and ``CompiledMessage`` (events, payload plans, reply types, guards), the
``@emits`` table and the gateway's protocol, limits and handshake parameters —
and emits every schema through the OpenAPI document's :class:`_SchemaRegistry`,
so a model that HTTP routes and gateways share gets one component, named the
same in both documents.

Mapping:

* a gateway is a channel (``address`` is its path, ``parameters`` its ``{name}`` segments);
* an ``@on_message`` is a ``receive`` operation whose message payload is the wire
  envelope with ``data`` typed by its ``Json[...]`` parameter, and — unless
  ``reply="never"`` — a ``reply`` message typed by its return annotation;
* an ``@emits`` is a ``send`` operation;
* guards decorated with ``@openapi_security`` become the operations' ``security``.
"""

from __future__ import annotations

import copy
import re
from collections.abc import Mapping
from typing import Any

from .._asgi._openapi import DEFAULT_INFO, _collect_guard_security
from .._openapi._schema import _SchemaRegistry
from .._schema._compiler import TypeCompiler, type_name
from .._schema._params import ModelPlan
from .._wsproto import JsonEnvelopeProtocol, WsReply
from ..asyncapi import AsyncAPIConfig, AsyncAPIContext, AsyncAPIIssue
from ..exceptions import OpenAPISchemaError

_REF = "#/components/securitySchemes/"
_NAME = re.compile(r"[^A-Za-z0-9._-]")
_CONVERTER = re.compile(r"\{(\w+)(?::[^}]*)?\}")
_REF_SCHEMA: dict[str, Any] = {
    "type": ["string", "integer"],
    "maxLength": 64,
    "description": "Optional correlation id; a frame that carries one gets exactly one reply that echoes it.",
}
_ERROR_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["code", "message"],
    "properties": {
        "code": {"type": "string"},
        "message": {"type": "string"},
        "detail": {"type": "object", "additionalProperties": True},
    },
}
_SPECIAL_EVENTS = {"*": "wildcard", "__binary__": "binary"}
_WS_BINDING_VERSION = "0.1.0"


def _key(name: str) -> str:
    """A map key safe in a ``$ref`` pointer and in AsyncAPI component names."""
    return _NAME.sub("_", _SPECIAL_EVENTS.get(name, name)) or "message"


def _unique(base: str, used: set[str]) -> str:
    candidate, index = base, 2
    while candidate in used:
        candidate, index = f"{base}_{index}", index + 1
    used.add(candidate)
    return candidate


def _address(path_template: str) -> str:
    """``/rooms/{id:int}`` → ``/rooms/{id}``: AsyncAPI addresses name parameters only."""
    return _CONVERTER.sub(lambda match: "{" + match.group(1) + "}", path_template) or "/"


def _tags(names: Any) -> list[dict[str, str]]:
    return [{"name": name} for name in names]


def _convert_scheme(scheme: Mapping[str, Any]) -> dict[str, Any]:
    """An OpenAPI security scheme in AsyncAPI 3.0 terms (``apiKey`` → ``httpApiKey``, flow scopes renamed)."""
    out = copy.deepcopy(dict(scheme))
    kind = out.get("type")
    if kind == "apiKey":
        out["type"] = "httpApiKey"
    elif kind == "mutualTLS":
        out = {"type": "X509", **({"description": out["description"]} if "description" in out else {})}
    elif kind == "oauth2":
        flows = out.get("flows")
        if isinstance(flows, dict):
            for flow in flows.values():
                if isinstance(flow, dict) and "scopes" in flow:
                    flow["availableScopes"] = flow.pop("scopes")
    return out


_NAME_MAPS = ("properties", "patternProperties", "definitions", "$defs", "schemas", "dependentSchemas")


def _asyncapi_discriminators(value: Any, *, names: bool = False) -> None:
    """Write OpenAPI-style discriminators the AsyncAPI 3.0 way: the property name as a string.

    The shared emitter produces ``{"propertyName": "kind", "mapping": {...}}``; an
    AsyncAPI Schema Object carries only ``"discriminator": "kind"`` (the ``oneOf``
    beside it already names the variants). ``names`` marks a ``{name: schema}``
    map, where a key called ``discriminator`` is a field, not the keyword.
    """
    if isinstance(value, dict):
        for key in list(value):
            nested = value[key]
            if key == "discriminator" and not names and isinstance(nested, dict) and "propertyName" in nested:
                value[key] = nested["propertyName"]
            else:
                _asyncapi_discriminators(nested, names=key in _NAME_MAPS)
    elif isinstance(value, list):
        for item in value:
            _asyncapi_discriminators(item)


class _AsyncAPIBuilder:
    def __init__(self, app: Any, config: AsyncAPIConfig) -> None:
        self.app, self.config = app, config
        self.issues: list[AsyncAPIIssue] = []
        self.compiler = getattr(app, "type_compiler", None) or TypeCompiler()
        self.registry = _SchemaRegistry(
            self.compiler, component_names=config.component_names, on_issue=self.issue
        )
        self.components = self.registry.schemas
        self.where: dict[str, Any] = {}
        self.schemes: dict[str, dict[str, Any]] = {}

    # -- issues & schemas -----------------------------------------------------

    def issue(
        self, reason: str, target: Any = None, where: Mapping[str, Any] | None = None, message: str = ""
    ) -> None:
        location = dict(self.where if where is None else where)
        self.issues.append(
            AsyncAPIIssue(
                str(location.get("route", "")),
                str(location.get("method", "WEBSOCKET")),
                str(location.get("location", "schema")),
                reason,
                type_name(target) if target is not None else "",
                message,
            )
        )

    def schema(self, tp: Any, *, mode: str = "validation", location: str = "schema") -> dict[str, Any]:
        return self.registry.schema(tp, mode=mode, where={**self.where, "location": location})

    # -- envelopes --------------------------------------------------------------

    def _envelope(
        self, protocol: Any, kind: str, event: str, data: dict[str, Any] | None
    ) -> tuple[dict[str, Any], str]:
        """``(payload schema, contentType)`` of one message in the gateway's wire format."""
        if not isinstance(protocol, JsonEnvelopeProtocol):
            return (data if data is not None else {"type": "string"}), "text/plain"
        event_schema: dict[str, Any] = {"type": "string"} if event in _SPECIAL_EVENTS else {"const": event}
        properties: dict[str, Any] = {"event": event_schema}
        if kind != "push":
            properties[protocol.ref_field] = _REF_SCHEMA
        if kind == "reply":
            ok = {
                "properties": {"ok": {"const": True}, **({"data": data} if data is not None else {})},
                "required": ["ok", *(["data"] if data is not None else [])],
            }
            failed = {
                "properties": {"ok": {"const": False}, "error": {"$ref": "#/components/schemas/WsError"}},
                "required": ["ok", "error"],
            }
            return {
                "type": "object",
                "required": ["event", "ok"],
                "properties": properties,
                "oneOf": [ok, failed],
            }, "application/json"
        required = ["event"]
        if data is not None:
            properties["data"] = data
            required.append("data")
        payload: dict[str, Any] = {"type": "object", "required": required, "properties": properties}
        return payload, "application/json"

    def _event_array(self, event: str, arguments: Any) -> dict[str, Any]:
        """The ``[event, *arguments]`` array of a Socket.IO event."""
        items: list[dict[str, Any]] = [{"const": event}]
        needed = 1
        for index, argument in enumerate(arguments):
            typed = argument.plan is not None
            items.append(self.schema(argument.type, location=f"event {event}.{index}") if typed else {})
            if argument.required:
                needed = index + 2
        return {"type": "array", "prefixItems": items, "minItems": needed}

    # -- security ---------------------------------------------------------------

    def _security(self, guards: tuple[type, ...]) -> list[dict[str, Any]] | None:
        requirements = _collect_guard_security(guards)
        if not requirements:
            return None
        out: list[dict[str, Any]] = []
        for requirement in requirements:
            for name, scopes in requirement.items():
                if name not in self.schemes:
                    self.issue("unknown_security_scheme", message=f"security scheme {name!r} is not defined")
                    continue
                entry = {**self.schemes[name], "scopes": list(scopes)} if scopes else {"$ref": _REF + name}
                if entry not in out:
                    out.append(entry)
        return out or None

    # -- handshake parameters -----------------------------------------------------

    def _binding(self, gateway: Any) -> dict[str, Any] | None:
        """The ``ws`` channel binding: ``Query[...]`` / ``Header[...]`` read by ``@on_connect``."""
        parts: dict[str, list[dict[str, Any]]] = {"query": [], "headers": []}
        for source, slot in (("query", "query"), ("header", "headers")):
            properties: dict[str, Any] = {}
            required: list[str] = []
            for ext in gateway.on_connect_extractions:
                if ext.source != source:
                    continue
                plan = ext.compiled
                if isinstance(plan, ModelPlan):
                    parts[slot].append(self.schema(plan.model, location=f"{source}.{ext.name}"))
                    continue
                descriptor = ext.field_descriptor
                name = descriptor.alias if descriptor is not None and descriptor.alias else ext.name
                if source == "header":
                    name = name.replace("_", "-")
                properties[name] = self.schema(ext.inner_type, location=f"{source}.{name}")
                if not ext.has_default:
                    required.append(name)
            if properties:
                simple: dict[str, Any] = {"type": "object", "properties": properties}
                if required:
                    simple["required"] = required
                parts[slot].append(simple)
        binding: dict[str, Any] = {}
        for slot, schemas in parts.items():
            if len(schemas) == 1 and "$ref" not in schemas[0]:
                binding[slot] = schemas[0]
            elif schemas:
                # A bare ``$ref`` would also read as an AsyncAPI Reference Object, which the
                # binding's ``oneOf`` rejects as ambiguous: wrap it.
                binding[slot] = {"type": "object", "allOf": schemas}
        if not binding:
            return None
        return {"bindingVersion": _WS_BINDING_VERSION, **binding}

    # -- build --------------------------------------------------------------------

    def build(self) -> dict[str, Any]:
        config, app = self.config, self.app
        openapi_config = getattr(app, "_openapi_config", None)
        raw_schemes = config.security_schemes
        if raw_schemes is None and openapi_config is not None:
            raw_schemes = openapi_config.security_schemes
        self.schemes = {name: _convert_scheme(value) for name, value in (raw_schemes or {}).items()}

        channels: dict[str, Any] = {}
        operations: dict[str, Any] = {}
        used_channels: set[str] = set()
        used_operations: set[str] = set()
        gateways = sorted(app._ws_gateways.values(), key=lambda gw: (gw.path_template, gw.host or ""))
        for gateway in gateways:
            address = _address(gateway.path_template)
            self.where = {"route": address, "method": "WEBSOCKET", "location": "channel"}
            channel_key = _unique(_key(gateway.controller_cls.__name__), used_channels)
            channel_ref = f"#/channels/{channel_key}"
            protocol = gateway.protocol
            meta = gateway.controller_meta
            channel: dict[str, Any] = {"address": address}
            for name in ("summary", "description"):
                value = getattr(meta, name)
                if value:
                    channel[name] = value
            if meta.tags:
                channel["tags"] = _tags(meta.tags)
            if gateway.param_names:
                channel["parameters"] = {name: {} for name in gateway.param_names}
            binding = self._binding(gateway)
            if binding is not None:
                channel["bindings"] = {"ws": binding}
            channel["x-lauren-protocol"] = {
                "name": protocol.name,
                **(
                    {"subprotocols": [item for item in protocol.subprotocols if item]}
                    if protocol.subprotocols
                    else {}
                ),
            }
            if gateway.shared is not None:  # which of the gateways at this address the channel is
                channel["x-lauren-protocol"]["namespace"] = protocol.share_key
            if gateway.host:
                channel["x-lauren-host"] = gateway.host
            limits: dict[str, Any] = {}
            if gateway.limits is not None:
                for name in ("max_message_bytes", "messages_per_second", "idle_timeout"):
                    if getattr(gateway.limits, name) is not None:
                        limits[name] = getattr(gateway.limits, name)
                if gateway.limits.messages_per_second is not None:
                    limits["burst"] = gateway.limits.bucket_capacity
            if gateway.heartbeat is not None:
                limits["heartbeat"] = gateway.heartbeat
            if limits:
                channel["x-lauren-limits"] = limits
            messages: dict[str, Any] = {}
            channel["messages"] = messages
            channels[channel_key] = channel

            connection_guards = (*app._global_ws_guards, *gateway.guards, *gateway.on_connect_guards)
            used_messages: set[str] = set()
            for event, compiled in sorted(gateway.messages.items()):
                self.where = {"route": address, "method": "WEBSOCKET", "location": f"message {event}"}
                message_key = _unique(_key(event), used_messages)
                json_ext = next((ext for ext in compiled.extractions if ext.source == "json"), None)
                data: dict[str, Any] | None = None
                if event == "__binary__":
                    data = {"type": "string", "contentEncoding": "base64"}
                elif json_ext is not None and compiled.payload_param is not None:
                    data = self.schema(json_ext.inner_type, location=f"message {event}.data")
                if event == "__binary__":
                    payload, content_type = data or {}, "application/octet-stream"
                else:
                    payload, content_type = self._envelope(protocol, "inbound", event, data)
                message: dict[str, Any] = {"name": event, "contentType": content_type, "payload": payload}
                declared = compiled.message_meta
                for name in ("summary", "description"):
                    value = getattr(declared, name)
                    if value:
                        message[name] = value
                messages[message_key] = message
                operation: dict[str, Any] = {
                    "action": "receive",
                    "channel": {"$ref": channel_ref},
                    "messages": [{"$ref": f"{channel_ref}/messages/{message_key}"}],
                }
                for name in ("summary", "description"):
                    value = getattr(declared, name)
                    if value:
                        operation[name] = value
                if meta.tags:
                    operation["tags"] = _tags(meta.tags)
                security = self._security((*connection_guards, *compiled.guards))
                if security:
                    operation["security"] = security
                # Replies are correlated by ``ref``, which only the JSON envelope carries.
                if (
                    compiled.reply_mode != "never"
                    and event != "__binary__"
                    and isinstance(protocol, JsonEnvelopeProtocol)
                ):
                    reply_key = _unique(f"{message_key}.reply", used_messages)
                    reply_data = self._reply_data(compiled, event)
                    reply_payload, reply_type = self._envelope(protocol, "reply", event, reply_data)
                    self.components.setdefault("WsError", copy.deepcopy(_ERROR_SCHEMA))
                    messages[reply_key] = {
                        "name": f"{event}.reply",
                        "contentType": reply_type,
                        "payload": reply_payload,
                    }
                    operation["reply"] = {
                        "channel": {"$ref": channel_ref},
                        "messages": [{"$ref": f"{channel_ref}/messages/{reply_key}"}],
                    }
                operations[_unique(f"{channel_key}.{_key(event)}", used_operations)] = operation

            for event, marked in sorted((gateway.event_arguments or {}).items()):
                self.where = {"route": address, "method": "WEBSOCKET", "location": f"event {event}"}
                message_key = _unique(_key(event), used_messages)
                messages[message_key] = message = {
                    "name": event,
                    "contentType": "application/json",
                    "payload": self._event_array(event, marked.arguments),
                }
                operation = {
                    "action": "receive",
                    "channel": {"$ref": channel_ref},
                    "messages": [{"$ref": f"{channel_ref}/messages/{message_key}"}],
                }
                if marked.summary:
                    message["summary"] = operation["summary"] = marked.summary
                if meta.tags:
                    operation["tags"] = _tags(meta.tags)
                security = self._security(connection_guards)
                if security:
                    operation["security"] = security
                operations[_unique(f"{channel_key}.{_key(event)}", used_operations)] = operation

            outbound_security = self._security(connection_guards)
            for event, emit in gateway.emits.declared.items():
                self.where = {"route": address, "method": "WEBSOCKET", "location": f"emits {event}"}
                data = self.schema(emit.model, mode="serialization", location=f"emits {event}.data")
                message_key = _unique(_key(event), used_messages)
                payload, content_type = self._envelope(protocol, "push", event, data)
                message = {"name": event, "contentType": content_type, "payload": payload}
                for name in ("summary", "description"):
                    value = getattr(emit, name)
                    if value:
                        message[name] = value
                messages[message_key] = message
                operation = {
                    "action": "send",
                    "channel": {"$ref": channel_ref},
                    "messages": [{"$ref": f"{channel_ref}/messages/{message_key}"}],
                }
                for name in ("summary", "description"):
                    value = getattr(emit, name)
                    if value:
                        operation[name] = value
                if meta.tags:
                    operation["tags"] = _tags(meta.tags)
                if outbound_security:
                    operation["security"] = outbound_security
                operations[_unique(f"{channel_key}.{_key(event)}", used_operations)] = operation

        info = {
            **DEFAULT_INFO,
            **dict(getattr(openapi_config, "info", None) or {}),
            **dict(config.info or {}),
        }
        doc: dict[str, Any] = {
            "asyncapi": "3.0.0",
            "info": info,
            "defaultContentType": "application/json",
        }
        if config.servers:
            doc["servers"] = copy.deepcopy({name: dict(server) for name, server in config.servers.items()})
        doc["channels"] = channels
        doc["operations"] = operations
        doc["components"] = {"schemas": self.components}
        if self.schemes:
            doc["components"]["securitySchemes"] = copy.deepcopy(self.schemes)
        self.registry.finalize(doc)
        _asyncapi_discriminators(doc)
        if not doc["components"].get("schemas"):
            doc["components"].pop("schemas", None)
        if not doc["components"]:
            del doc["components"]
        context = AsyncAPIContext(tuple(gateways), self.compiler, config)
        for transformer in config.transformers:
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
        app._asyncapi_issues = (*getattr(app, "_asyncapi_issues", ()), *self.issues)
        if self.issues and config.strict:
            raise OpenAPISchemaError(
                f"AsyncAPI document has {len(self.issues)} issue(s)",
                detail={"issues": [issue.to_dict() for issue in self.issues]},
            )
        if self.issues:
            app.logger.warn(
                f"AsyncAPI: {len(self.issues)} issue(s); set strict=True to fail", context="AsyncAPI"
            )
        for issue in self.issues:
            app.logger.verbose(
                f"{issue.route} {issue.location}: {issue.reason}: {issue.message}", context="AsyncAPI"
            )
        return doc

    def _reply_data(self, compiled: Any, event: str) -> dict[str, Any]:
        """The ``data`` schema of a reply: the return annotation, or ``null`` for an ack."""
        reply_type = compiled.reply_type
        if reply_type is None:
            # ``-> None`` acknowledges; a handler with no return annotation may answer with anything.
            return {"type": "null"} if compiled.reply_annotated else {}
        if reply_type is WsReply:
            return {}
        return self.schema(reply_type, mode="serialization", location=f"message {event}.reply")

    # -- validation -----------------------------------------------------------------

    def _validate(self, doc: dict[str, Any]) -> None:
        self.where = {"location": "document"}
        info = doc.get("info")
        if not isinstance(info, dict) or any(
            not isinstance(info.get(key), str) or not info[key] for key in ("title", "version")
        ):
            self.issue("invalid_document", message="info requires nonempty string title and version")
        for name, server in (doc.get("servers") or {}).items():
            if not isinstance(server, dict) or not all(
                isinstance(server.get(key), str) for key in ("host", "protocol")
            ):
                self.issue("invalid_server", message=f"server {name!r} needs string host and protocol")
        channels = doc.get("channels", {})
        for key, operation in doc.get("operations", {}).items():
            self.where = {"route": key, "method": "WEBSOCKET", "location": "operation"}
            if operation.get("action") not in ("send", "receive"):
                self.issue("invalid_operation", message="action must be send or receive")
            self._resolve(doc, operation.get("channel", {}).get("$ref"))
            for ref in (*operation.get("messages", ()), *operation.get("reply", {}).get("messages", ())):
                self._resolve(doc, ref.get("$ref"))
            for entry in operation.get("security", ()):
                if "$ref" in entry:
                    self._resolve(doc, entry["$ref"])
        for key, channel in channels.items():
            if not isinstance(channel.get("address"), str):
                self.where = {"route": key, "method": "WEBSOCKET", "location": "channel"}
                self.issue("invalid_channel", message="a channel needs a string address")
        self._references(doc, doc, "")

    def _references(self, doc: dict[str, Any], value: Any, where: str) -> None:
        """Every ``$ref`` of the document must resolve (a dangling schema reference is a generator bug)."""
        if isinstance(value, dict):
            ref = value.get("$ref")
            if isinstance(ref, str):
                self._resolve(doc, ref)
            for key, nested in value.items():
                if key != "$ref":
                    self._references(doc, nested, f"{where}/{key}")
        elif isinstance(value, list):
            for index, nested in enumerate(value):
                self._references(doc, nested, f"{where}/{index}")

    def _resolve(self, doc: dict[str, Any], ref: Any) -> None:
        if not isinstance(ref, str) or not ref.startswith("#/"):
            self.issue("unresolved_reference", message=f"unresolved $ref {ref!r}")
            return
        target: Any = doc
        for part in ref[2:].split("/"):
            part = part.replace("~1", "/").replace("~0", "~")
            if not isinstance(target, dict) or part not in target:
                self.issue("unresolved_reference", message=f"unresolved $ref {ref}")
                return
            target = target[part]


def generate_asyncapi(app: Any, *, config: AsyncAPIConfig) -> dict[str, Any]:
    """Build the AsyncAPI 3.0 document; normal access serves the per-app cache."""
    return _AsyncAPIBuilder(app, config).build()

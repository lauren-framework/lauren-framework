"""The serialisable client contract: what a consumer needs to call an app it cannot import (private).

:func:`build_contract` renders every compiled route (wire names, body kinds,
declared results, ``@raises`` codes) as plain JSON data, next to the hash of the
OpenAPI document it accompanies. :class:`ClientContract` loads that data back into
:class:`~lauren.reflect.RoutePlan` values, so ``ApiClient.from_contract`` binds and
decodes with the same code as an in-process client — minus the server's Python
types, so bodies decode to plain JSON data and unmapped errors raise ``ApiError``.
Generators read the same data (and the OpenAPI document) from ``contract_sha256``.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

# The package before its submodule: one import-lock order for every thread.
from ..reflect import BodyPlan, ParamPlan, ResultPlan, RoutePlan, WireField
from ..reflect._plan import plan_from_handler
from ..responses import Accepted, Created, NoContent, Ok

CONTRACT_VERSION = 1
_WRAPPERS: dict[str, type] = {"Ok": Ok, "Created": Created, "Accepted": Accepted, "NoContent": NoContent}


def _class_path(cls: type) -> str:
    return f"{cls.__module__}.{cls.__qualname__}"


def _body_kind(body: Any) -> str:
    from ..types import Response

    if body is None:
        return "none"
    if body is Response:
        return "opaque"
    if body is Any:
        return "untyped"
    if body is bytes:
        return "bytes"
    if body is str:
        return "text"
    return "json"


def _param(param: ParamPlan) -> dict[str, Any]:
    return {
        "name": param.name,
        "source": param.source,
        "wire_name": param.wire_name,
        "required": param.required,
        "array": param.array,
        "fields": [
            {"wire_name": f.wire_name, "array": f.array, "required": f.required, "file": f.file}
            for f in param.fields
        ],
    }


def _operation(plan: RoutePlan, operation_id: str | None) -> dict[str, Any]:
    body = plan.body
    versioned: dict[str, Any] = {}
    if plan.version is not None:
        versioned["version"] = plan.version
    if plan.version_wire is not None:
        versioned["version_wire"] = list(plan.version_wire)
    return {
        **versioned,
        "operation_id": operation_id,
        "name": plan.name,
        "method": plan.method,
        "path": plan.path_template,
        "host": plan.host,
        "params": [_param(p) for p in plan.params],
        "body": None
        if body is None
        else {
            "kind": body.kind,
            "media_types": list(body.media_types),
            "required": body.required,
            "name": body.name,
            "params": [_param(p) for p in body.params],
        },
        "results": [
            {
                "status": r.status,
                "body": _body_kind(r.body_type),
                "wrapper": r.wrapper.__name__ if r.wrapper is not None else None,
            }
            for r in plan.results
        ],
        "errors": [
            {
                "status": int(getattr(cls, "status_code", 0) or 0),
                "code": str(getattr(cls, "code", "")),
                "class": _class_path(cls),
            }
            for cls in plan.raises
        ],
        "status_code": plan.status_code,
        "consumes": list(plan.consumes),
        "produces": list(plan.produces),
        "stream": plan.stream,
        "server_params": [list(item) for item in plan.server_params],
    }


def _operation_ids(app: Any) -> dict[Any, str]:
    """``handler key → operationId`` read from the app's OpenAPI document (empty when it cannot be built)."""
    try:
        document = app.openapi()
    except Exception:  # noqa: BLE001 - a strict-mode failure must not stop a client contract
        return {}
    ids: dict[Any, str] = {}
    paths = document.get("paths", {})
    for entry in app.router.routes():
        operation = paths.get(getattr(entry, "path_format", None), {}).get(str(entry.method).lower())
        if entry.version is not None and isinstance(operation, Mapping):
            # Versions that share a path share its slot in the document; the others stay unnamed.
            if operation.get("x-api-version") != entry.version:
                continue
        if isinstance(operation, Mapping) and isinstance(operation.get("operationId"), str):
            ids[entry.handler_key] = operation["operationId"]
    return ids


def _canonical(data: Any) -> bytes:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


@dataclass(frozen=True)
class ClientContract:
    """The JSON-serialisable description of an app's routes for typed clients and generators.

    ``data`` is plain JSON (``to_json`` / ``from_json``); ``sha256`` is the hash of its
    canonical form, stable across runs, for drift checks.
    """

    data: Mapping[str, Any]

    @property
    def sha256(self) -> str:
        """The SHA-256 (hex) of the canonical JSON of this contract."""
        return hashlib.sha256(_canonical(self.data)).hexdigest()

    @property
    def error_format(self) -> str:
        """The app's ``error_format``: ``"default"``, ``"rfc9457"`` or ``"rfc7807"``."""
        return str(self.data.get("error_format", "default"))

    @property
    def operations(self) -> tuple[Mapping[str, Any], ...]:
        """The route entries (``operation_id``, ``name``, ``method``, ``path``, parameters, results …)."""
        return tuple(self.data.get("operations", ()))

    def to_json(self, *, indent: int | None = 2) -> str:
        """The contract as deterministic JSON text."""
        return json.dumps(self.data, sort_keys=True, indent=indent, ensure_ascii=False)

    @classmethod
    def from_json(cls, text: str | bytes) -> ClientContract:
        """Load a contract saved by :meth:`to_json`."""
        return cls.from_dict(json.loads(text))

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ClientContract:
        """Wrap contract data (``ValueError`` for another contract version)."""
        if not isinstance(data, Mapping) or data.get("contract_version") != CONTRACT_VERSION:
            raise ValueError(
                f"unsupported client contract: expected contract_version {CONTRACT_VERSION}, "
                f"got {data.get('contract_version') if isinstance(data, Mapping) else type(data).__name__!r}"
            )
        return cls(data)

    def plans(self) -> tuple[tuple[Mapping[str, Any], RoutePlan], ...]:
        """``(operation entry, RoutePlan)`` for every operation."""
        return tuple((entry, _plan_of(entry)) for entry in self.operations)


def _wire_param(data: Mapping[str, Any]) -> ParamPlan:
    return ParamPlan(
        data["name"],
        data["source"],
        data["wire_name"],
        Any,
        bool(data["required"]),
        bool(data.get("array", False)),
        tuple(
            WireField(f["wire_name"], bool(f["array"]), bool(f["required"]), bool(f.get("file", False)))
            for f in data.get("fields", ())
        ),
    )


def _plan_of(entry: Mapping[str, Any]) -> RoutePlan:
    from ..types import Response

    body = entry.get("body")
    bodies: dict[str, Any] = {"none": None, "opaque": Response, "untyped": Any, "bytes": bytes, "text": str}
    return RoutePlan(
        method=entry["method"],
        path_template=entry["path"],
        name=entry.get("name"),
        handler=None,
        params=tuple(_wire_param(p) for p in entry.get("params", ())),
        body=None
        if body is None
        else BodyPlan(
            body["kind"],
            tuple(body["media_types"]),
            Any,
            bool(body["required"]),
            name=body.get("name"),
            params=tuple(_wire_param(p) for p in body.get("params", ())),
        ),
        results=tuple(
            ResultPlan(r["status"], bodies.get(r["body"], Any), _WRAPPERS.get(r.get("wrapper") or ""))
            for r in entry.get("results", ())
        ),
        responses=(),
        raises=(),
        status_code=int(entry.get("status_code", 200)),
        consumes=tuple(entry.get("consumes", ())),
        produces=tuple(entry.get("produces", ())),
        host=entry.get("host"),
        stream=entry.get("stream"),
        stream_item=Any if entry.get("stream") == "items" else None,
        server_params=tuple((str(a), str(b)) for a, b in entry.get("server_params", ())),
        version=entry.get("version"),
        version_wire=tuple(entry["version_wire"]) if entry.get("version_wire") else None,
    )


def build_contract(app: Any) -> ClientContract:
    """Describe every compiled HTTP route of ``app`` (before or after startup).

    ``operation_id`` comes from the app's OpenAPI document when it can be built.
    """
    from .. import __version__
    from ..reflect._plan import compiled_app

    app = compiled_app(app)
    names = {r.key: r.name for r in getattr(getattr(app, "_urls", None), "_table").http.routes}
    ids = _operation_ids(app)
    operations: list[dict[str, Any]] = []
    errors: dict[tuple[str, int], dict[str, Any]] = {}
    for key, ch in sorted(
        app._handlers.items(),
        key=lambda item: (item[1].path_template, item[0][0], item[1].host or "", item[1].version or ""),
    ):
        if not ch.route_meta.include_in_schema:
            continue
        plan = plan_from_handler(key[0], ch, names.get(key), app=app)
        operations.append(_operation(plan, ids.get(key)))
        for cls in plan.raises:
            code, status = str(getattr(cls, "code", "")), int(getattr(cls, "status_code", 0) or 0)
            errors.setdefault((code, status), {"code": code, "status": status, "class": _class_path(cls)})
    data: dict[str, Any] = {
        "contract_version": CONTRACT_VERSION,
        "lauren_version": __version__,
        "error_format": app.error_format,
        "operations": operations,
        "errors": sorted(errors.values(), key=lambda item: (item["code"], item["status"])),
    }
    try:
        data["openapi_sha256"] = hashlib.sha256(_canonical(app.openapi())).hexdigest()
    except Exception:  # noqa: BLE001 - the contract stands without a document
        data["openapi_sha256"] = None
    return ClientContract(data)


__all__ = ["CONTRACT_VERSION", "ClientContract", "build_contract"]

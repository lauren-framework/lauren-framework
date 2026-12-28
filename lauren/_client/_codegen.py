"""Generate a standalone typed Python client package from an OpenAPI document (private).

The input is the F06 document (``app.openapi()``, a file, a URL's JSON): the same
contract the runtime client and third-party generators read. The output is a
package with models (stdlib ``dataclass`` by default, ``pydantic`` on request),
one typed error class per documented error ``code``, a sync and an async client
over ``httpx`` with fully typed keyword-only methods, a ``py.typed`` marker and a
``.lauren-client.json`` manifest whose ``contract_sha256`` makes committed
clients checkable for drift (:meth:`GeneratedClient.check`).
"""

from __future__ import annotations

import copy
import hashlib
import json
import keyword
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from ._encode import versioned_accept
from ._codegen_runtime import ERRORS_HEAD, ERRORS_TAIL, RUNTIME

__all__ = ["ClientDrift", "GeneratedClient", "generate_python_client"]

GENERATOR_VERSION = "1"
MANIFEST = ".lauren-client.json"
_METHODS = ("get", "put", "post", "delete", "options", "head", "patch", "trace")
_SHADOWING = frozenset({"list", "dict", "set", "tuple", "frozenset"})
_NDJSON = ("application/x-ndjson", "application/json+stream", "application/ndjson", "application/jsonl")


# ---------------------------------------------------------------------------
# names
# ---------------------------------------------------------------------------


def _words(name: str) -> list[str]:
    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", " ", name)
    return [w for w in re.split(r"[^A-Za-z0-9]+", spaced) if w]


def snake(name: str) -> str:
    """``getUser`` / ``Get-User`` / ``get user`` → ``get_user`` (a valid identifier)."""
    out = "_".join(w.lower() for w in _words(name)) or "value"
    return out if not out[0].isdigit() else f"_{out}"


def camel(name: str) -> str:
    """``user_not_found`` → ``UserNotFound``."""
    out = "".join(w[:1].upper() + w[1:] for w in _words(name)) or "Value"
    return out if not out[0].isdigit() else f"_{out}"


def _ident(name: str) -> str:
    """A safe parameter / attribute identifier for a wire name."""
    out = snake(name)
    return out + "_" if keyword.iskeyword(out) or out in _SHADOWING else out


# ---------------------------------------------------------------------------
# types
# ---------------------------------------------------------------------------


def _nullable(ann: str) -> str:
    """``ann`` that also accepts ``None`` (without repeating ``None``)."""
    return ann if ann in ("None", "Any") or ann.endswith("| None") else f"{ann} | None"


class _T:
    """A translated schema: its annotation and the expressions that decode / encode it."""

    ann = "Any"
    is_optional = False

    def dec(self, expr: str, depth: int = 0) -> str:
        return expr

    def enc(self, expr: str, depth: int = 0) -> str:
        return expr


class _Prim(_T):
    def __init__(self, ann: str, dec: str | None = None, enc: str | None = None) -> None:
        self.ann, self._dec, self._enc = ann, dec, enc

    def dec(self, expr: str, depth: int = 0) -> str:
        return self._dec.format(e=expr) if self._dec else expr

    def enc(self, expr: str, depth: int = 0) -> str:
        return self._enc.format(e=expr) if self._enc else expr


class _Ref(_T):
    def __init__(self, name: str, kind: str, style: str) -> None:
        self.ann, self.kind, self.style = name, kind, style

    def dec(self, expr: str, depth: int = 0) -> str:
        if self.kind == "enum":
            return f"{self.ann}({expr})"
        return (
            f"{self.ann}.from_json({expr})"
            if self.style == "dataclass"
            else f"{self.ann}.model_validate({expr})"
        )

    def enc(self, expr: str, depth: int = 0) -> str:
        if self.kind == "enum":
            return f"{expr}.value"
        return f"{expr}.to_json()" if self.style == "dataclass" else f"_rt.wire({expr})"


class _Opt(_T):
    is_optional = True

    def __init__(self, inner: _T) -> None:
        self.inner = inner
        self.ann = _nullable(inner.ann)

    def dec(self, expr: str, depth: int = 0) -> str:
        return f"(None if {expr} is None else {self.inner.dec(expr, depth)})"

    def enc(self, expr: str, depth: int = 0) -> str:
        return f"(None if {expr} is None else {self.inner.enc(expr, depth)})"


class _List(_T):
    def __init__(self, inner: _T) -> None:
        self.inner, self.ann = inner, f"list[{inner.ann}]"

    def dec(self, expr: str, depth: int = 0) -> str:
        var = f"_x{depth}"
        item = self.inner.dec(var, depth + 1)
        return f"list({expr})" if item == var else f"[{item} for {var} in {expr}]"

    def enc(self, expr: str, depth: int = 0) -> str:
        var = f"_x{depth}"
        item = self.inner.enc(var, depth + 1)
        return f"list({expr})" if item == var else f"[{item} for {var} in {expr}]"


class _Dict(_T):
    def __init__(self, inner: _T) -> None:
        self.inner, self.ann = inner, f"dict[str, {inner.ann}]"

    def dec(self, expr: str, depth: int = 0) -> str:
        k, v = f"_k{depth}", f"_v{depth}"
        item = self.inner.dec(v, depth + 1)
        return f"dict({expr})" if item == v else f"{{{k}: {item} for {k}, {v} in {expr}.items()}}"

    def enc(self, expr: str, depth: int = 0) -> str:
        k, v = f"_k{depth}", f"_v{depth}"
        item = self.inner.enc(v, depth + 1)
        return f"dict({expr})" if item == v else f"{{{k}: {item} for {k}, {v} in {expr}.items()}}"


class _Union(_T):
    def __init__(self, branches: list[_T]) -> None:
        self.branches = branches
        self.ann = " | ".join(dict.fromkeys(b.ann for b in branches))

    def dec(self, expr: str, depth: int = 0) -> str:
        var = f"_u{depth}"
        decoders = ", ".join(f"lambda {var}: {b.dec(var, depth + 1)}" for b in self.branches)
        return f"_rt.union({expr}, [{decoders}])"

    def enc(self, expr: str, depth: int = 0) -> str:
        return f"_rt.wire({expr})"


_ANY = _T()
_STRING_FORMATS: dict[str, _Prim] = {
    "date-time": _Prim("datetime.datetime", "datetime.datetime.fromisoformat({e})", "{e}.isoformat()"),
    "date": _Prim("datetime.date", "datetime.date.fromisoformat({e})", "{e}.isoformat()"),
    "time": _Prim("datetime.time", "datetime.time.fromisoformat({e})", "{e}.isoformat()"),
    "uuid": _Prim("uuid.UUID", "uuid.UUID({e})", "str({e})"),
    "decimal": _Prim("decimal.Decimal", "decimal.Decimal({e})", "str({e})"),
}


@dataclass
class _Model:
    name: str
    schema: Mapping[str, Any]
    kind: str  # "model" | "enum" | "alias"


class _Types:
    """JSON Schema → Python types over one document's components."""

    def __init__(self, schemas: Mapping[str, Any], style: str) -> None:
        self.style = style
        self.schemas = {name: schema for name, schema in schemas.items() if not name.startswith("Lauren")}
        self.names: dict[str, str] = {}
        for name in self.schemas:
            candidate = camel(name)
            while candidate in self.names.values():
                candidate += "_"
            self.names[name] = candidate
        self._resolving: set[str] = set()

    def kind(self, name: str) -> str:
        schema = self.schemas[name]
        if "enum" in schema and schema.get("type") in ("string", "integer", None):
            return "enum"
        if "properties" in schema and schema.get("type") in ("object", None):
            return "model"
        return "alias"

    def ref(self, schema: Mapping[str, Any]) -> _T:
        name = str(schema["$ref"]).rsplit("/", 1)[-1]
        if name not in self.schemas:
            return _ANY
        kind = self.kind(name)
        if kind == "alias":
            if name in self._resolving:
                return _ANY
            self._resolving.add(name)
            try:
                return self.of(self.schemas[name])
            finally:
                self._resolving.discard(name)
        return _Ref(self.names[name], kind, self.style)

    def of(self, schema: Mapping[str, Any] | bool | None) -> _T:  # noqa: PLR0911, PLR0912
        if not isinstance(schema, Mapping) or not schema:
            return _ANY
        if "$ref" in schema:
            return self.ref(schema)
        if "const" in schema:
            return _Prim(f"Literal[{schema['const']!r}]")
        if "enum" in schema:
            values = [v for v in schema["enum"] if v is not None]
            literal = _Prim("Literal[" + ", ".join(repr(v) for v in values) + "]") if values else _ANY
            return _Opt(literal) if None in schema["enum"] else literal
        for key in ("anyOf", "oneOf"):
            if key in schema:
                return self._union(list(schema[key]))
        if "allOf" in schema:
            parts = [p for p in schema["allOf"] if isinstance(p, Mapping) and "$ref" in p]
            return self.ref(parts[0]) if len(parts) == 1 and len(schema["allOf"]) == 1 else _ANY
        kind = schema.get("type")
        if isinstance(kind, list):
            members = [k for k in kind if k != "null"]
            inner = self.of({**schema, "type": members[0]}) if len(members) == 1 else _ANY
            return _Opt(inner) if "null" in kind else inner
        if kind == "string":
            if schema.get("contentMediaType"):
                return _Prim("bytes")
            return _STRING_FORMATS.get(str(schema.get("format")), _Prim("str"))
        if kind == "integer":
            return _Prim("int")
        if kind == "number":
            return _Prim("float", "float({e})")
        if kind == "boolean":
            return _Prim("bool")
        if kind == "null":
            return _Prim("None")
        if kind == "array":
            return _List(self.of(schema.get("items")))
        if kind == "object" or "properties" in schema or "additionalProperties" in schema:
            extra = schema.get("additionalProperties")
            if isinstance(extra, Mapping) and extra:
                return _Dict(self.of(extra))
            return _Prim("dict[str, Any]")
        return _ANY

    def _union(self, parts: list[Any]) -> _T:
        nullable = any(isinstance(p, Mapping) and p.get("type") == "null" for p in parts)
        branches = [self.of(p) for p in parts if not (isinstance(p, Mapping) and p.get("type") == "null")]
        if not branches:
            return _Prim("None")
        inner = branches[0] if len(branches) == 1 else _Union(branches)
        return _Opt(inner) if nullable else inner


# ---------------------------------------------------------------------------
# operations
# ---------------------------------------------------------------------------


@dataclass
class _Param:
    py: str
    wire: str
    where: str  # path | query | header | cookie
    type: _T
    required: bool
    #: A fixed value the caller never passes (the operation's API version).
    const: str | None = None


@dataclass
class _Field:
    py: str
    wire: str
    type: _T
    required: bool
    file: bool
    many: bool


@dataclass
class _Op:
    name: str
    method: str
    path: str
    doc: str
    params: list[_Param] = field(default_factory=list)
    body_kind: str = "none"  # none | json | form | multipart | bytes
    body_type: _T = _ANY
    body_required: bool = True
    body_name: str = "body"
    fields: list[_Field] = field(default_factory=list)
    success: list[tuple[int, _T | None]] = field(default_factory=list)
    stream: str | None = None  # ndjson | sse
    item: _T = _ANY
    accept: str = "application/json"
    body_media: str = "application/octet-stream"
    errors: list[tuple[int, list[str]]] = field(default_factory=list)


def _operation_name(op_id: str, controller: str | None) -> str:
    stripped = op_id
    if controller and op_id.startswith(controller + "_"):
        stripped = op_id[len(controller) + 1 :]
    return snake(stripped)


def _build_ops(doc: Mapping[str, Any], types: _Types) -> list[_Op]:  # noqa: PLR0912, PLR0915
    ops: list[_Op] = []
    raw: list[tuple[str, str, Mapping[str, Any], Mapping[str, Any]]] = []
    for path, item in doc.get("paths", {}).items():
        for method in _METHODS:
            if method in item:
                raw.append((path, method, item[method], item))
    short = [
        _operation_name(
            str(op.get("operationId") or f"{method}_{path}"),
            op.get("x-lauren-controller") or _guess_controller(op),
        )
        for path, method, op, _ in raw
    ]
    taken_names: set[str] = set()
    for (path, method, operation, item), name in zip(raw, short):
        if short.count(name) > 1:
            name = snake(str(operation.get("operationId") or f"{method}_{path}"))
        base, serial = name, 2
        while name in taken_names:
            name, serial = f"{base}_{serial}", serial + 1
        taken_names.add(name)
        op = _Op(
            name=name,
            method=method.upper(),
            path=path,
            doc=str(operation.get("summary") or f"{method.upper()} {path}"),
        )
        taken: set[str] = set()
        declared = {
            (param.get("in"), param.get("name")): param
            for param in [*item.get("parameters", ()), *operation.get("parameters", ())]
        }  # an operation's own parameter replaces a path-level one of the same name
        for param in declared.values():
            if param.get("in") not in ("path", "query", "header", "cookie"):
                continue
            if param.get("x-lauren-version"):
                fixed = str(param["schema"]["const"])
                op.params.append(_Param("", param["name"], param["in"], _ANY, True, repr(fixed)))
                continue
            py = _ident(param["name"])
            while py in taken:
                py += "_"
            taken.add(py)
            tp = types.of(param.get("schema"))
            op.params.append(_Param(py, param["name"], param["in"], tp, bool(param.get("required"))))
        _request_body(op, operation.get("requestBody"), types, taken)
        _responses(op, operation.get("responses", {}), types)
        if operation.get("x-streaming") or op.stream:
            op.stream = op.stream or "ndjson"
        if operation.get("x-lauren-accept"):
            op.accept = versioned_accept(op.accept, str(operation["x-lauren-accept"]))
        ops.append(op)
    return ops


def _guess_controller(operation: Mapping[str, Any]) -> str | None:
    op_id = str(operation.get("operationId") or "")
    head = op_id.split("_", 1)[0]
    return head if "_" in op_id and head[:1].isupper() else None


#: RFC 7396's media type.
_MERGE_PATCH = "application/merge-patch+json"


def _request_body(op: _Op, body: Mapping[str, Any] | None, types: _Types, taken: set[str]) -> None:
    if not body:
        return
    content = body.get("content", {})
    op.body_required = bool(body.get("required", False))
    if _MERGE_PATCH in content:
        # Not the generated model: it leaves out ``None``, and in a merge patch null removes a member.
        op.body_kind, op.body_type, op.body_media = "json", _Prim("dict[str, Any]"), _MERGE_PATCH
        return
    json_media = next((m for m in content if m == "application/json" or m.endswith("+json")), None)
    if json_media is not None:
        op.body_kind, op.body_type = "json", types.of(content[json_media].get("schema"))
        return
    urlencoded = "application/x-www-form-urlencoded" in content
    if urlencoded or "multipart/form-data" in content:
        schema = content["application/x-www-form-urlencoded" if urlencoded else "multipart/form-data"].get(
            "schema"
        )
        properties = _form_properties(schema, types)
        required = set(schema.get("required", ())) if isinstance(schema, Mapping) else set()
        op.body_kind = "multipart" if any(file for _, _, file, _ in properties) or not urlencoded else "form"
        for wire, tp, is_file, many in properties:
            py = _ident(wire)
            while py in taken:
                py += "_"
            taken.add(py)
            op.fields.append(_Field(py, wire, tp, wire in required, is_file, many))
        return
    for media, entry in content.items():
        schema = entry.get("schema", {})
        if isinstance(schema, Mapping) and (
            schema.get("contentMediaType") or schema.get("format") == "binary"
        ):
            op.body_kind, op.body_type, op.body_name, op.body_media = "bytes", _Prim("bytes"), "data", media
        elif media.startswith("text/") and (not schema or schema.get("type") == "string"):
            op.body_kind, op.body_type, op.body_name, op.body_media = "text", _Prim("str"), "body", media
        else:
            op.body_kind, op.body_type, op.body_name = "json", types.of(schema), "body"
        return


def _form_properties(schema: Any, types: _Types) -> list[tuple[str, _T, bool, bool]]:
    out: list[tuple[str, _T, bool, bool]] = []
    if isinstance(schema, Mapping) and "$ref" in schema:
        name = str(schema["$ref"]).rsplit("/", 1)[-1]
        schema = types.schemas.get(name, {})
    properties: Mapping[str, Any] = schema.get("properties", {}) if isinstance(schema, Mapping) else {}
    for wire, prop in properties.items():
        many = isinstance(prop, Mapping) and prop.get("type") == "array"
        target: Any = prop.get("items", {}) if many else prop
        if isinstance(target, Mapping) and "anyOf" in target:
            target = next((p for p in target["anyOf"] if p.get("type") != "null"), {})
            if target.get("type") == "array":
                many, target = True, target.get("items", {})
        is_file = isinstance(target, Mapping) and bool(target.get("contentMediaType"))
        out.append((wire, types.of(prop), is_file, many))
    return out


def _responses(op: _Op, responses: Mapping[str, Any], types: _Types) -> None:
    for status, response in responses.items():
        if not status.isdigit():
            continue
        code = int(status)
        content = response.get("content", {})
        if code >= 400:
            codes = list(response.get("x-lauren-error-codes", ()))
            if codes:
                op.errors.append((code, codes))
            continue
        if not 200 <= code < 300:
            continue
        stream = [m for m in content if m in _NDJSON or m == "text/event-stream"]
        if stream:
            media = next((m for m in stream if m in _NDJSON), "text/event-stream")
            op.stream = "ndjson" if media in _NDJSON else "sse"
            op.accept = media
            schema = content[media].get("schema", {})
            op.item = types.of(schema) if op.stream == "ndjson" else _ANY
            op.success.append((code, None))
            continue
        json_media = next((m for m in content if m == "application/json" or m.endswith("+json")), None)
        if json_media is not None:
            op.success.append((code, types.of(content[json_media].get("schema"))))
        elif content:
            media, entry = next(iter(content.items()))
            schema = entry.get("schema", {})
            if media.startswith("text/") or schema == {"type": "string"}:
                op.success.append((code, _Prim("str", None)))
                op.accept = media
            else:
                op.success.append((code, _Prim("bytes", None)))
                op.accept = media
        else:
            op.success.append((code, None))


# ---------------------------------------------------------------------------
# rendering
# ---------------------------------------------------------------------------


class _Render:
    def __init__(self, doc: dict[str, Any], package: str, style: str, client_name: str | None) -> None:
        self.doc, self.package, self.style = doc, package, style
        self.types = _Types(doc.get("components", {}).get("schemas", {}), style)
        self.ops = _build_ops(doc, self.types)
        base = client_name or camel(re.sub(r"(?i)[_-]?client$", "", package) or "Api")
        self.client = f"{base}Client"
        self.error_codes = self._error_codes()

    # -- errors -----------------------------------------------------------------

    def _error_codes(self) -> dict[str, tuple[str, int | None]]:
        found: dict[str, tuple[str, int | None]] = {}
        for op in self.ops:
            for status, codes in op.errors:
                for code in codes:
                    found.setdefault(code, (self._error_class(code), status))
        return dict(sorted(found.items()))

    @staticmethod
    def _error_class(code: str) -> str:
        name = camel(code)
        return name if name.endswith("Error") else name + "Error"

    def errors_py(self) -> str:
        out = [ERRORS_HEAD]
        for code, (cls, status) in self.error_codes.items():
            doc = (
                f"The service answered ``{status}`` with code ``{code}``." if status else f"Code ``{code}``."
            )
            out.append(f'\nclass {cls}(ApiError):\n    """{doc}"""\n')
        out.append(
            '\nclass ValidationError(ApiError):\n    """A ``422`` answer: read :attr:`issues` for the failing fields."""\n'
        )
        entries = [f'    "{code}": {cls},' for code, (cls, _) in self.error_codes.items()]
        entries += [
            '    "extractor_error": ValidationError,',
            '    "extractor_field_error": ValidationError,',
        ]
        out.append("\nERRORS_BY_CODE: dict[str, type[ApiError]] = {\n" + "\n".join(entries) + "\n}\n")
        out.append(ERRORS_TAIL)
        return "".join(out)

    # -- models -----------------------------------------------------------------

    def models_py(self) -> str:
        head = [
            '"""Models of the generated client (generated; do not edit)."""',
            "",
            "from __future__ import annotations",
            "",
            "import dataclasses",
            "import datetime",
            "import decimal",
            "import enum",
            "import uuid",
            "from collections.abc import Mapping",
            "from typing import Any, Literal",
            "",
        ]
        if self.style == "pydantic":
            head.append("from pydantic import BaseModel, ConfigDict, Field")
        head.append("")
        head.append("from . import _runtime as _rt")
        head.append("")
        body: list[str] = []
        enums = [n for n in self.types.schemas if self.types.kind(n) == "enum"]
        models = [n for n in self.types.schemas if self.types.kind(n) == "model"]
        for name in enums:
            body.append(self._enum(name))
        for name in models:
            body.append(self._model(name))
        names = [self.types.names[n] for n in (*enums, *models)]
        if self.style == "pydantic":  # older pydantic needs forward references resolved explicitly
            body.extend(f"{self.types.names[n]}.model_rebuild()\n" for n in models)
        body.append("__all__ = [" + ", ".join(f'"{n}"' for n in names) + "]\n")
        return "\n".join(head) + "\n\n" + "\n\n".join(body)

    def _enum(self, name: str) -> str:
        schema = self.types.schemas[name]
        values = [v for v in schema["enum"] if v is not None]
        base = "str, enum.Enum" if all(isinstance(v, str) for v in values) else "enum.Enum"
        lines = [f"class {self.types.names[name]}({base}):", f'    """{_doc(schema, name)}"""', ""]
        used: set[str] = set()
        for index, value in enumerate(values):
            member = re.sub(r"\W+", "_", str(value)).upper().strip("_") or f"V{index}"
            if member[0].isdigit() or keyword.iskeyword(member) or member in used:
                member = f"V_{member}"
            used.add(member)
            lines.append(f"    {member} = {value!r}")
        return "\n".join(lines) + "\n"

    def _model(self, name: str) -> str:
        schema = self.types.schemas[name]
        cls = self.types.names[name]
        required = set(schema.get("required", ()))
        fields: list[tuple[str, str, _T, bool, Any]] = []
        used: set[str] = set()
        for wire, prop in schema.get("properties", {}).items():
            py = _ident(wire)
            while py in used:
                py += "_"
            used.add(py)
            fields.append((py, wire, self.types.of(prop), wire in required, prop))
        if self.style == "pydantic":
            return self._pydantic_model(cls, schema, name, fields)
        lines = [
            "@dataclasses.dataclass(kw_only=True)",
            f"class {cls}:",
            f'    """{_doc(schema, name)}"""',
            "",
        ]
        for py, wire, tp, req, prop in fields:
            expr, mutable = _default(tp, prop)
            ann = tp.ann if req or tp.is_optional or expr not in (None, "None") else _nullable(tp.ann)
            if req:
                lines.append(f"    {py}: {ann}")
            elif mutable:
                lines.append(f"    {py}: {ann} = dataclasses.field(default_factory=lambda: {expr})")
            else:
                lines.append(f"    {py}: {ann} = {expr or 'None'}")
        if not fields:
            lines.append("    pass")
        lines += [
            "",
            "    @classmethod",
            f'    def from_json(cls, data: Mapping[str, Any]) -> "{cls}":',
            "        return cls(",
        ]
        for py, wire, tp, req, prop in fields:
            read = tp.dec(f"data[{wire!r}]")
            if req:
                lines.append(f"            {py}={read},")
            else:
                absent = _default(tp, prop)[0] or "None"
                lines.append(f"            {py}=({read} if {wire!r} in data else {absent}),")
        lines += [
            "        )",
            "",
            "    def to_json(self) -> dict[str, Any]:",
            "        out: dict[str, Any] = {}",
        ]
        for py, wire, tp, req, prop in fields:
            write = tp.enc(f"self.{py}")
            if req:
                lines.append(f"        out[{wire!r}] = {write}")
            else:
                lines += [f"        if self.{py} is not None:", f"            out[{wire!r}] = {write}"]
        lines.append("        return out")
        return "\n".join(lines) + "\n"

    def _pydantic_model(
        self, cls: str, schema: Mapping[str, Any], name: str, fields: list[tuple[str, str, _T, bool, Any]]
    ) -> str:
        lines = [
            f"class {cls}(BaseModel):",
            f'    """{_doc(schema, name)}"""',
            "",
            "    model_config = ConfigDict(populate_by_name=True)",
            "",
        ]
        for py, wire, tp, req, prop in fields:
            expr, mutable = _default(tp, prop)
            ann = tp.ann if req or tp.is_optional or expr not in (None, "None") else _nullable(tp.ann)
            options: list[str] = []
            if not req:
                options.append(f"default_factory=lambda: {expr}" if mutable else f"default={expr or 'None'}")
            if py != wire:
                options.append(f"alias={wire!r}")
            if options:
                lines.append(f"    {py}: {ann} = Field({', '.join(options)})")
            else:
                lines.append(f"    {py}: {ann}")
        if not fields:
            lines.append("    pass")
        return "\n".join(lines) + "\n"

    # -- client -----------------------------------------------------------------

    def client_py(self) -> str:
        head = [
            '"""Typed clients of the generated package (generated; do not edit)."""',
            "",
            "from __future__ import annotations",
            "",
            "import datetime",
            "import decimal",
            "import uuid",
            "from collections.abc import AsyncIterator, Iterator, Mapping",
            "from typing import Any, Literal, cast",
            "",
            "import httpx",
        ]
        if self.style == "pydantic":
            head.append("from pydantic import TypeAdapter")
        head += ["", "from . import _runtime as _rt", "from .models import *  # noqa: F403", ""]
        adapters: list[str] = []
        if self.style == "pydantic":
            for op in self.ops:
                for index, (_, tp) in enumerate(op.success):
                    if tp is not None and op.stream is None:
                        adapters.append(f"_{op.name}_{index}: TypeAdapter[{tp.ann}] = TypeAdapter({tp.ann})")
                if op.stream == "ndjson":
                    adapters.append(
                        f"_{op.name}_item: TypeAdapter[{op.item.ann}] = TypeAdapter({op.item.ann})"
                    )
        parts = [
            "\n".join(head),
            "\n".join(adapters) if adapters else "",
            self._client_class(False),
            self._client_class(True),
        ]
        return "\n\n".join(p for p in parts if p) + "\n"

    def _decode(self, op: _Op, index: int, tp: _T, expr: str) -> str:
        if self.style == "pydantic" and isinstance(tp, _T) and tp.ann not in ("str", "bytes", "Any"):
            return f"_{op.name}_{index}.validate_python({expr})"
        return tp.dec(expr)

    def _client_class(self, is_async: bool) -> str:
        cls = ("Async" if is_async else "") + self.client
        client = "httpx.AsyncClient" if is_async else "httpx.Client"
        a, aw = ("async ", "await ") if is_async else ("", "")
        lines = [
            f"class {cls}:",
            f'    """A typed {"async " if is_async else ""}client for the service (generated; do not edit)."""',
            "",
            "    def __init__(",
            "        self,",
            "        base_url: str,",
            "        *,",
            f"        client: {client} | None = None,",
            "        headers: Mapping[str, str] | None = None,",
            "        timeout: float | None = 30.0,",
            "        **client_options: Any,",
            "    ) -> None:",
            '        self._base_url = base_url.rstrip("/")',
            "        self._headers = dict(headers or {})",
            "        self._owns = client is None",
            f"        self._client = client if client is not None else {client}(timeout=timeout, **client_options)",
            "",
            f"    {a}def __{'a' if is_async else ''}enter__(self) -> {cls}:",
            "        return self",
            "",
            f"    {a}def __{'a' if is_async else ''}exit__(self, *exc_info: Any) -> None:",
            f"        {aw}self.{'aclose' if is_async else 'close'}()",
            "",
            f"    {a}def {'aclose' if is_async else 'close'}(self) -> None:",
            '        """Close the HTTP client when this object created it."""',
            "        if self._owns:",
            f"            {aw}self._client.{'aclose' if is_async else 'close'}()",
            "",
            "    def _request(",
            "        self,",
            "        method: str,",
            "        template: str,",
            "        *,",
            "        path: Mapping[str, Any],",
            "        query: list[tuple[str, Any]],",
            "        headers: Mapping[str, Any],",
            "        cookies: Mapping[str, Any],",
            "        accept: str,",
            "        json: Any = None,",
            "        content: bytes | None = None,",
            "        media: str | None = None,",
            "        data: Mapping[str, Any] | None = None,",
            "        files: list[tuple[str, Any]] | None = None,",
            "    ) -> httpx.Request:",
            "        merged = {**self._headers, **_rt.header_values(headers), 'accept': accept}",
            "        if cookies:",
            "            merged['cookie'] = '; '.join(f'{k}={v}' for k, v in _rt.header_values(cookies).items())",
            "        if media is not None:",
            "            merged['content-type'] = media",
            "        return self._client.build_request(",
            "            method,",
            "            self._base_url + _rt.expand(template, path),",
            "            params=_rt.pairs(query) or None,",
            "            headers=merged,",
            "            json=json,",
            "            content=content,",
            "            data=data,",
            "            files=files,",
            "        )",
            "",
        ]
        for op in self.ops:
            lines.extend(self._method(op, is_async, a, aw))
        return "\n".join(lines)

    def _signature(self, op: _Op) -> str:
        required: list[str] = []
        optional: list[str] = []
        for p in op.params:
            if p.const is not None:
                continue
            (required if p.required else optional).append(
                f"{p.py}: {p.type.ann}" if p.required else f"{p.py}: {_nullable(p.type.ann)} = None"
            )
        if op.body_kind in ("json", "bytes", "text"):
            ann = op.body_type.ann
            (required if op.body_required else optional).append(
                f"{op.body_name}: {ann}" if op.body_required else f"{op.body_name}: {_nullable(ann)} = None"
            )
        for f in op.fields:
            ann = "_rt.FileInput" if f.file else f.type.ann
            if f.many and not f.type.ann.startswith("list["):
                ann = f"list[{ann}]"
            if f.file and f.many:
                ann = "list[_rt.FileInput]"
            (required if f.required else optional).append(
                f"{f.py}: {ann}" if f.required else f"{f.py}: {_nullable(ann)} = None"
            )
        names = [*required, *optional]
        return ("*, " + ", ".join(names)) if names else ""

    def _return(self, op: _Op, is_async: bool) -> str:
        if op.stream == "ndjson":
            return f"{'Async' if is_async else ''}Iterator[{op.item.ann}]"
        if op.stream == "sse":
            return f"{'Async' if is_async else ''}Iterator[_rt.ServerSentEvent]"
        anns = list(dict.fromkeys("None" if tp is None else tp.ann for _, tp in op.success))
        return " | ".join(anns) if anns else "None"

    def _method(self, op: _Op, is_async: bool, a: str, aw: str) -> list[str]:
        sig = self._signature(op)
        ret = self._return(op, is_async)
        streaming = op.stream is not None
        lines = [
            f"    {a}def {op.name}(self{', ' + sig if sig else ''}) -> {ret}:",
            f'        """{op.doc}"""',
        ]
        by = {
            where: ", ".join(f"{p.wire!r}: {p.const or p.py}" for p in op.params if p.where == where)
            for where in ("path", "query", "header", "cookie")
        }
        query = ", ".join(f"({p.wire!r}, {p.const or p.py})" for p in op.params if p.where == "query")
        extra = ""
        if op.body_kind == "json":
            if op.body_required:
                extra = f"            json=_rt.wire({op.body_name}),\n"
            else:
                extra = f"            json=None if {op.body_name} is None else _rt.wire({op.body_name}),\n"
            if op.body_media == _MERGE_PATCH:
                extra += f"            media={op.body_media!r},\n"
        elif op.body_kind == "bytes":
            extra = f"            content={op.body_name},\n            media={op.body_media!r},\n"
        elif op.body_kind == "text":
            encoded = (
                f"{op.body_name}.encode('utf-8')"
                if op.body_required
                else f"None if {op.body_name} is None else {op.body_name}.encode('utf-8')"
            )
            extra = f"            content={encoded},\n            media={op.body_media!r},\n"
        elif op.body_kind in ("form", "multipart"):
            fields = ", ".join(f"({f.wire!r}, {f.py})" for f in op.fields if not f.file)
            files = ", ".join(f"({f.wire!r}, {f.py})" for f in op.fields if f.file)
            if op.body_kind == "multipart":
                lines.append(f"        _data, _files = _rt.files_and_fields([{fields}], [{files}])")
                extra = "            data=_data or None,\n            files=_files or None,\n"
            else:
                lines.append(f"        _data = _rt.form([{fields}])")
                extra = "            data=_data,\n"
        call = (
            f"self._request(\n            {op.method!r},\n            {op.path!r},\n"
            f"            path={{{by['path']}}},\n            query=[{query}],\n"
            f"            headers={{{by['header']}}},\n            cookies={{{by['cookie']}}},\n"
            f"            accept={op.accept!r},\n{extra}        )"
        )
        if streaming:
            lines += self._stream_body(op, is_async, call)
            return [*lines, ""]
        lines.append(f"        response = {aw}self._client.send({call})")
        statuses = tuple(code for code, _ in op.success) or (200,)
        lines.append(f"        status = _rt.check(response, {statuses!r})")
        if not op.success or all(tp is None for _, tp in op.success):
            lines.append("        return None")
            return [*lines, ""]
        branches: list[tuple[list[int], str]] = []
        for index, (code, tp) in enumerate(op.success):
            if tp is None:
                expr = "None"
            elif tp.ann == "str":
                expr = "response.text"
            elif tp.ann == "bytes":
                expr = "response.content"
            else:
                raw = "_rt.parse_json(response)"
                expr = self._decode(op, index, tp, raw)
                if expr == raw and tp.ann != "Any":
                    expr = f"cast({tp.ann!r}, {raw})"
            if branches and branches[-1][1] == expr:
                branches[-1][0].append(code)
            else:
                branches.append(([code], expr))
        for index, (codes, expr) in enumerate(branches):
            if index == len(branches) - 1:
                lines.append(f"        return {expr}")
            else:
                lines += [f"        if status in {tuple(codes)!r}:", f"            return {expr}"]
        return [*lines, ""]

    def _stream_body(self, op: _Op, is_async: bool, call: str) -> list[str]:
        a, aw = ("async ", "await ") if is_async else ("", "")
        loop = (
            "async for line in _rt.aiter_lines(response):"
            if is_async
            else "for line in _rt.iter_lines(response):"
        )
        close = "await response.aclose()" if is_async else "response.close()"
        lines = [
            f"        request = {call}",
            f"        response = {aw}self._client.send(request, stream=True)",
            "        try:",
        ]
        if is_async:
            lines.append(
                "            if response.status_code >= 400:\n                await response.aread()"
            )
        else:
            lines.append("            if response.status_code >= 400:\n                response.read()")
        lines.append("            _rt.check(response, (200,))")
        if op.stream == "ndjson":
            decode = (
                f"_{op.name}_item.validate_python(record)"
                if self.style == "pydantic"
                else op.item.dec("record")
            )
            lines += [
                f"            {loop}",
                "                record = _rt.ndjson_line(line)",
                "                if record is not None:",
                f"                    yield {decode}",
            ]
        else:
            lines += [
                "            parser = _rt.SseParser()",
                f"            {loop}",
                "                event = parser.feed(line)",
                "                if event is not None:",
                "                    yield event",
                "            tail = parser.flush()",
                "            if tail is not None:",
                "                yield tail",
            ]
        lines += ["        finally:", f"            {close}"]
        return lines

    def init_py(self) -> str:
        names = [
            "ApiError",
            "ValidationError",
            "ValidationIssue",
            "ServerSentEvent",
            self.client,
            "Async" + self.client,
        ]
        names += [cls for cls, _ in self.error_codes.values()]
        lines = [
            '"""A typed client for the service (generated by lauren; do not edit)."""',
            "",
            "from __future__ import annotations",
            "",
            "from ._runtime import ServerSentEvent",
            f"from .client import Async{self.client}, {self.client}",
        ]
        error_names = [
            "ApiError",
            "ValidationError",
            "ValidationIssue",
            *(cls for cls, _ in self.error_codes.values()),
        ]
        lines.append("from .errors import " + ", ".join(error_names))
        lines.append("from .models import *  # noqa: F403")
        lines.append("")
        lines.append("__all__ = [" + ", ".join(f'"{n}"' for n in names) + "]")
        return "\n".join(lines) + "\n"


def _doc(schema: Mapping[str, Any], name: str) -> str:
    """One line safe inside a triple-double-quoted docstring."""
    text = str(schema.get("description") or schema.get("title") or name).strip()
    first = text.splitlines()[0] if text else name
    return first.replace("\\", "\\\\").replace('"', "'")


def _default(tp: _T, prop: Any) -> tuple[str | None, bool]:
    """``(expression, mutable)`` of a property's schema default, or ``(None, False)`` without one."""
    if not isinstance(prop, Mapping) or "default" not in prop:
        return None, False
    value = prop["default"]
    if value is None:
        return "None", False
    inner = tp.inner if isinstance(tp, _Opt) else tp
    mutable = isinstance(value, (list, dict))
    return (repr(value) if _plain(inner) else inner.dec(repr(value))), mutable


def _plain(tp: _T) -> bool:
    """The type needs no conversion: its JSON value is already the Python value."""
    if isinstance(tp, _Prim):
        return tp._dec is None
    if isinstance(tp, (_List, _Dict)):
        return _plain(tp.inner)
    return tp is _ANY


# ---------------------------------------------------------------------------
# public
# ---------------------------------------------------------------------------


def canonical_sha256(document: Any) -> str:
    """The SHA-256 (hex) of the document's canonical (sorted-key, compact) JSON."""
    data = json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def _digests(document: Mapping[str, Any]) -> dict[str, dict[str, str]]:
    ops: dict[str, str] = {}
    for path, item in document.get("paths", {}).items():
        for method in _METHODS:
            if method in item:
                key = str(item[method].get("operationId") or f"{method.upper()} {path}")
                ops[key] = canonical_sha256({"path": path, "method": method, "operation": item[method]})
    schemas = {
        name: canonical_sha256(schema)
        for name, schema in document.get("components", {}).get("schemas", {}).items()
    }
    return {"operations": ops, "schemas": schemas}


@dataclass(frozen=True)
class ClientDrift:
    """How a committed client differs from the contract it would be generated from."""

    stale: bool
    missing: tuple[str, ...] = ()
    changed: tuple[str, ...] = ()
    extra: tuple[str, ...] = ()
    operations_added: tuple[str, ...] = ()
    operations_removed: tuple[str, ...] = ()
    operations_changed: tuple[str, ...] = ()
    schemas_changed: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        """The committed client matches the contract."""
        return not self.stale

    def summary(self) -> str:
        """A readable report (``"up to date"`` when :attr:`ok`)."""
        if self.ok:
            return "up to date"
        lines = ["the generated client is stale:"]
        for label, values in (
            ("missing files", self.missing),
            ("changed files", self.changed),
            ("unexpected files", self.extra),
            ("operations added", self.operations_added),
            ("operations removed", self.operations_removed),
            ("operations changed", self.operations_changed),
            ("schemas changed", self.schemas_changed),
        ):
            if values:
                lines.append(f"  {label}: {', '.join(values)}")
        return "\n".join(lines)


@dataclass(frozen=True)
class GeneratedClient:
    """The files of a generated client package and the contract hash they were generated from."""

    package: str
    files: Mapping[str, str]
    """File name → source, relative to the package directory (``__init__.py``, ``client.py`` …)."""

    contract_sha256: str

    def write(self, directory: str | Path) -> list[Path]:
        """Write the package into ``directory`` (created if needed) and return the written paths."""
        root = Path(directory)
        root.mkdir(parents=True, exist_ok=True)
        written: list[Path] = []
        for name, source in self.files.items():
            target = root / name
            target.write_text(source, encoding="utf-8", newline="\n")
            written.append(target)
        return written

    def check(self, directory: str | Path) -> ClientDrift:
        """Compare the package in ``directory`` with this generation (for a CI drift gate)."""
        root = Path(directory)
        missing: list[str] = []
        changed: list[str] = []
        for name, source in self.files.items():
            target = root / name
            if not target.is_file():
                missing.append(name)
            elif target.read_text(encoding="utf-8") != source:
                changed.append(name)
        extra = (
            sorted(p.name for p in root.glob("*.py") if root.is_dir() and p.name not in self.files)
            if root.is_dir()
            else []
        )
        added: list[str] = []
        removed: list[str] = []
        altered: list[str] = []
        schemas: list[str] = []
        stored_path = root / MANIFEST
        if stored_path.is_file():
            try:
                stored = json.loads(stored_path.read_text(encoding="utf-8"))
                fresh = json.loads(self.files[MANIFEST])
            except ValueError:
                stored, fresh = {}, json.loads(self.files[MANIFEST])
            old_ops, new_ops = stored.get("operations", {}), fresh.get("operations", {})
            added = sorted(set(new_ops) - set(old_ops))
            removed = sorted(set(old_ops) - set(new_ops))
            altered = sorted(k for k in set(old_ops) & set(new_ops) if old_ops[k] != new_ops[k])
            old_schemas, new_schemas = stored.get("schemas", {}), fresh.get("schemas", {})
            schemas = sorted(
                k for k in set(old_schemas) | set(new_schemas) if old_schemas.get(k) != new_schemas.get(k)
            )
        stale = bool(missing or changed or extra)
        return ClientDrift(
            stale,
            tuple(missing),
            tuple(changed),
            tuple(extra),
            tuple(added),
            tuple(removed),
            tuple(altered),
            tuple(schemas),
        )


def _document(source: Any) -> dict[str, Any]:
    if isinstance(source, Mapping):
        return copy.deepcopy(dict(source))
    from ..reflect._plan import compiled_app

    opener = getattr(compiled_app(source), "openapi", None)
    if not callable(opener):
        raise TypeError("expected an OpenAPI document (a mapping) or a Lauren app")
    return dict(opener())


def generate_python_client(
    source: Any,
    *,
    package: str = "api_client",
    models: Literal["dataclass", "pydantic"] = "dataclass",
    client_name: str | None = None,
    source_label: str | None = None,
) -> GeneratedClient:
    """Generate a standalone typed Python client package from an OpenAPI 3.x document.

    ``source`` is the document (a mapping) or a Lauren app (its ``openapi()`` document). The
    package contains ``models.py`` (``dataclass`` models by default, ``models="pydantic"`` for
    pydantic ones), ``errors.py`` (``ApiError`` plus one class per ``x-lauren-error-codes`` code,
    ``ValidationError`` with typed ``issues``), ``client.py`` (``<Name>Client`` and
    ``Async<Name>Client`` over ``httpx``, keyword-only typed methods, streams as iterators),
    ``py.typed`` and ``.lauren-client.json`` (``contract_sha256`` for drift checks). The code needs
    ``httpx`` only (and ``pydantic`` with ``models="pydantic"``) — never ``lauren`` — and passes
    ``mypy --strict``. ``lauren_extensions`` in the app's ``OpenAPIConfig(transformers=...)`` adds
    the controller names the generator reads.
    """
    if models not in ("dataclass", "pydantic"):
        raise ValueError(f"models must be 'dataclass' or 'pydantic', got {models!r}")
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", package) or keyword.iskeyword(package):
        raise ValueError(f"package must be a valid Python identifier, got {package!r}")
    doc = _document(source)
    if not str(doc.get("openapi", "")).startswith("3."):
        raise ValueError("expected an OpenAPI 3.x document")
    sha = canonical_sha256(doc)
    render = _Render(doc, package, models, client_name)
    manifest = {
        "contract_sha256": sha,
        "generator_version": GENERATOR_VERSION,
        "source": source_label or "openapi",
        "models": models,
        **_digests(doc),
    }
    files: dict[str, str] = {
        "__init__.py": render.init_py(),
        "_runtime.py": RUNTIME,
        "client.py": render.client_py(),
        "errors.py": render.errors_py(),
        "models.py": render.models_py(),
        "py.typed": "",
        MANIFEST: json.dumps(manifest, sort_keys=True, indent=2) + "\n",
    }
    return GeneratedClient(package, files, sha)

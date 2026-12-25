"""Document-owned F02 schema emission and collision-safe component naming."""

from __future__ import annotations

import dataclasses
import hashlib
import inspect
import json
import logging
import re
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from functools import partial
from itertools import islice
from typing import Any

from .._schema._compiler import TypeCompiler
from .._schema._jsonschema import SchemaContext, rewrite_refs
from .._schema._nodes import Node


class _SchemaFailure(Exception):
    def __init__(self, reason: str, target: Any, message: str) -> None:
        super().__init__(message)
        self.reason = reason
        self.target = target


def _qualified(tp: Any) -> str:
    text = f"{getattr(tp, '__module__', 'model')}__{getattr(tp, '__qualname__', tp.__name__)}"
    return re.sub(r"[^a-zA-Z0-9._-]", "_", text.replace(".", "__"))


def _description(tp: Any) -> str | None:
    doc = getattr(tp, "__dict__", {}).get("__doc__")
    if not isinstance(doc, str) or not doc.strip():
        return None
    if isinstance(tp, type) and dataclasses.is_dataclass(tp):
        generated = tp.__name__ + str(inspect.signature(tp)).replace(" -> None", "")
        if doc == generated:
            return None
    return inspect.cleandoc(doc)


def _normalize(schema: Any) -> Any:
    """Use 3.1 null types, including for backend/custom JSON schema output."""
    if isinstance(schema, list):
        return [_normalize(item) if isinstance(item, (dict, list)) else item for item in schema]
    if not isinstance(schema, dict):
        return schema
    out = {}
    for key, value in schema.items():
        if key in ("default", "examples", "example", "enum", "const"):
            out[key] = value
        elif key in ("properties", "patternProperties", "$defs", "dependentSchemas"):
            out[key] = {name: _normalize(sub) for name, sub in value.items()}
        else:
            out[key] = _normalize(value) if isinstance(value, (dict, list)) else value
    if out.get("format") == "binary":
        out.pop("format")
        out.setdefault("contentMediaType", "application/octet-stream")
    nullable = out.pop("nullable", False)
    if nullable:
        out = {"anyOf": [out, {"type": "null"}]}
    branches = out.get("anyOf")
    if isinstance(branches, list) and len(branches) == 2 and {"type": "null"} in branches:
        inner = branches[1] if branches[0] == {"type": "null"} else branches[0]
        if (
            isinstance(inner, dict)
            and inner.get("type") in ("string", "integer", "number", "boolean")
            and not any(
                key in inner
                for key in ("$ref", "$dynamicRef", "const", "enum", "not", "anyOf", "oneOf", "allOf", "if")
            )
        ):
            out = {**inner, **{key: value for key, value in out.items() if key != "anyOf"}}
            out["type"] = [inner["type"], "null"]
    return out


class _DocumentContext(SchemaContext):
    def define(self, cls: Any, build: Any) -> dict[str, Any]:
        def described() -> dict[str, Any]:
            schema = dict(build() if callable(build) else build)
            doc = _description(cls)
            if doc is not None:
                schema.setdefault("description", doc)
            elif dataclasses.is_dataclass(cls):
                # Pydantic/msgspec may copy dataclasses' generated signature.
                schema.pop("description", None)
            return schema

        return super().define(cls, described)


class _SchemaRegistry:
    """Emit compiled nodes into one document, preserving actual type identities.

    Schema references use private, legal temporary component keys until
    ``finalize(document)``. Finalization qualifies *both* colliding classes,
    compares validation/serialization graphs, and rewrites references (including
    discriminator mappings) before replacing ``components.schemas``. A registry
    has no global state and can be reused for repeated emissions in that build.
    """

    def __init__(
        self,
        compiler: TypeCompiler,
        *,
        component_names: str | Callable[[type], str] = "short",
        on_issue: Callable[[str, Any, Mapping[str, Any], str], None] | None = None,
    ) -> None:
        if not callable(component_names) and component_names not in ("short", "qualified"):
            raise ValueError("component_names must be 'short', 'qualified' or a callable")
        self.compiler = compiler
        self.component_names = component_names
        self.on_issue = on_issue
        self.schemas: dict[str, Any] = {}
        self._definitions: dict[str, Any] = {}
        self._owners: dict[Any, str] = {}
        self._custom_names: dict[str, Any] = {}
        self._tokens: dict[tuple[Any, str], str] = {}
        self._where: dict[Any, Mapping[str, Any]] = {}
        self._current_where: Mapping[str, Any] = {}
        self._roots: list[dict[str, Any]] = []
        generated: dict[int, Any] = {}
        self._contexts = {
            mode: _DocumentContext(
                "#/components/schemas/{model}",
                self._definitions,
                mode=mode,
                name_of=partial(self._token, mode=mode),
                generated=generated,
            )
            for mode in ("validation", "serialization")
        }
        self._logged_collisions: set[str] = set()
        self._published: set[str] = set()
        #: How many definitions ``schemas`` already holds.
        self._exposed = 0

    def _token(self, owner: Any, mode: str) -> str:
        key = (owner, mode)
        if key in self._tokens:
            return self._tokens[key]
        if owner not in self._owners:
            name = getattr(owner, "__name__", None)
            if not isinstance(name, str):
                raise _SchemaFailure("unsupported_type", owner, "backend definition has no named type")
            if callable(self.component_names):
                try:
                    name = self.component_names(owner)
                except Exception as exc:
                    raise _SchemaFailure("component_name_error", owner, str(exc)) from exc
                if not isinstance(name, str) or re.fullmatch(r"[a-zA-Z0-9._-]+", name) is None:
                    raise _SchemaFailure(
                        "invalid_component_name",
                        owner,
                        "component names must match [a-zA-Z0-9._-]+",
                    )
                previous = self._custom_names.get(name)
                if previous is not None and previous is not owner:
                    raise _SchemaFailure(
                        "component_name_conflict",
                        owner,
                        f"component name {name!r} is shared by distinct types",
                    )
                self._custom_names[name] = owner
            self._owners[owner] = name
            self._where[owner] = dict(self._current_where)
        token = f"__lauren_schema_{len(self._tokens)}"
        self._tokens[key] = token
        return token

    def _issue(self, reason: str, target: Any, where: Mapping[str, Any], message: str) -> None:
        if self.on_issue is not None:
            self.on_issue(reason, target, where, message)
            return
        from ..exceptions import OpenAPISchemaError

        raise OpenAPISchemaError(message, detail={"reason": reason, "type": repr(target), **where})

    def reserve(self, types: Iterable[Any]) -> None:
        """Reserve known type graphs, reporting failures through the issue hook."""
        for tp in types:
            self.schema(tp, where={"location": "schema_reservation"})

    def schema(
        self,
        tp: Any,
        *,
        node: Node | None = None,
        mode: str = "validation",
        where: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Describe a type or its already-compiled node using the shared context."""
        if mode not in self._contexts:
            raise ValueError("schema mode must be 'validation' or 'serialization'")
        self._current_where = where or {}
        existing = len(self._definitions)
        try:
            if node is None:
                node = self.compiler.compile(tp).node
            result = _normalize(node.schema(self._contexts[mode]))
            other = "serialization" if mode == "validation" else "validation"
            node.schema(self._contexts[other])
        except Exception as exc:
            for name in self._defined_since(existing):
                del self._definitions[name]
            reason = getattr(exc, "reason", None)
            if reason is None:
                detail = getattr(exc, "detail", None)
                reason = (
                    detail.get("reason", "schema_generation_failed")
                    if isinstance(detail, Mapping)
                    else "schema_generation_failed"
                )
            self._issue(reason, getattr(exc, "target", tp), self._current_where, str(exc))
            return {}
        finally:
            self._current_where = {}
        for name in self._defined_since(self._exposed):
            self.schemas[name] = self._definitions[name]
        self._exposed = len(self._definitions)
        self._roots.append(result)
        return result

    def _defined_since(self, count: int) -> list[str]:
        """Names defined after the first ``count``, without walking those (a dict keeps its order)."""
        return list(islice(reversed(self._definitions), len(self._definitions) - count))[::-1]

    def _names(self) -> dict[Any, str]:
        counts = Counter(self._owners.values())
        names = {}
        for owner, short in self._owners.items():
            qualified = self.component_names == "qualified" or (
                self.component_names == "short" and counts[short] > 1
            )
            names[owner] = (
                _qualified(owner) if qualified else (re.sub(r"[^a-zA-Z0-9._-]", "_", short) or "Model")
            )
            if self.component_names == "short" and counts[short] > 1 and short not in self._logged_collisions:
                logging.getLogger("lauren").info("OpenAPI: qualifying colliding component name %s", short)
                self._logged_collisions.add(short)
        # Qualification can itself collide with a literal short class name.
        collisions = Counter(names.values())
        for owner, name in list(names.items()):
            if collisions[name] > 1:
                names[owner] = _qualified(owner)
        collisions = Counter(names.values())
        neutral = {
            "#/components/schemas/" + token: "#/components/schemas/" + _qualified(owner)
            for (owner, _), token in self._tokens.items()
        }
        for owner, name in list(names.items()):
            if collisions[name] > 1:
                schema = {
                    mode: rewrite_refs(self._definitions.get(token, {}), neutral)
                    for (candidate, mode), token in self._tokens.items()
                    if candidate is owner
                }
                fingerprint = hashlib.sha256(json.dumps(schema, sort_keys=True).encode()).hexdigest()[:8]
                names[owner] = f"{name}_{fingerprint}"
        used: set[str] = set()
        for owner, name in list(names.items()):
            candidate, index = name, 2
            while candidate in used:
                candidate, index = f"{name}_{index}", index + 1
            names[owner] = candidate
            used.add(candidate)
        return names

    def finalize(self, document: dict[str, Any]) -> None:
        """Resolve names and mode splits after every operation has been emitted."""
        prefix = "#/components/schemas/"
        external = {
            name: schema
            for name, schema in document.get("components", {}).get("schemas", {}).items()
            if name not in self._definitions and name not in self._published
        }
        definitions = {name: _normalize(schema) for name, schema in self._definitions.items()}
        names = self._names()
        neutral = {prefix + token: prefix + names[owner] for (owner, _), token in self._tokens.items()}
        pairs = {
            owner: (
                self._tokens.get((owner, "validation")),
                self._tokens.get((owner, "serialization")),
            )
            for owner in self._owners
        }
        different = {
            owner
            for owner, (input_key, output_key) in pairs.items()
            if input_key in definitions
            and output_key in definitions
            and rewrite_refs(definitions[input_key], neutral)
            != rewrite_refs(definitions[output_key], neutral)
        }
        # A parent referring to an input/output-split child must split as well,
        # even if the parent's own fields have otherwise identical schemas.
        while different:
            refs = {
                prefix + token: prefix + names[owner] + ("-" + mode if owner in different else "")
                for (owner, mode), token in self._tokens.items()
            }
            expanded = different | {
                owner
                for owner, (input_key, output_key) in pairs.items()
                if input_key in definitions
                and output_key in definitions
                and rewrite_refs(definitions[input_key], refs) != rewrite_refs(definitions[output_key], refs)
            }
            if expanded == different:
                break
            different = expanded
        destinations: dict[tuple[Any, str], str] = {}
        used: dict[str, tuple[Any, str]] = {}
        unified: dict[Any, str] = {}
        for owner, mode in self._tokens:
            if owner in unified:
                destinations[owner, mode] = unified[owner]
                continue
            suffix = ("-Input" if mode == "validation" else "-Output") if owner in different else ""
            name = names[owner] + suffix
            previous = used.get(name)
            if name in external or (previous is not None and previous[0] is not owner):
                if callable(self.component_names):
                    self._issue(
                        "component_name_conflict",
                        owner,
                        self._where[owner],
                        f"component name {name!r} collides",
                    )
                digest = hashlib.sha256(f"{_qualified(owner)}:{mode}".encode()).hexdigest()[:8]
                name = f"{_qualified(owner)}{suffix}_{digest}"
                while name in used or name in external:
                    name += "_"
            destinations[owner, mode] = name
            used[name] = (owner, mode)
            if owner not in different:
                unified[owner] = name
        refs = {prefix + token: prefix + destinations[key] for key, token in self._tokens.items()}
        schemas = {}
        for key, token in self._tokens.items():
            if token in definitions:
                schemas[destinations[key]] = rewrite_refs(definitions[token], refs)
        # Replace in place so builders holding ``schemas`` keep the same object.
        self._published = set(schemas)
        self.schemas.clear()
        self._exposed = 0
        self.schemas.update(dict(sorted({**external, **schemas}.items())))
        rewritten = rewrite_refs(document, refs)
        document.clear()
        document.update(rewritten)
        for root in self._roots:
            rewritten_root = rewrite_refs(root, refs)
            root.clear()
            root.update(rewritten_root)
        if self.schemas:
            document.setdefault("components", {})["schemas"] = self.schemas

"""JSON Schema 2020-12 / OpenAPI 3.1 emitter for compiled types (private).

Nodes describe themselves through ``schema(ctx)``; named definitions share a
context, including definitions imported from optional validation backends.
``emit`` retains the standalone ``CompiledType.json_schema`` API. Document
builders can keep a context alive and supply their own naming policy instead.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

#: Supported ``dialect`` values.
DIALECTS: tuple[str, ...] = ("2020-12", "openapi-3.1")

#: Keywords whose value maps names to schemas: the names are not keywords.
_NAMED_MAPS = frozenset(
    {
        "properties",
        "patternProperties",
        "$defs",
        "definitions",
        "dependentSchemas",
        "schemas",
        "paths",
        "webhooks",
        "responses",
        "content",
        "headers",
        "requestBodies",
        "callbacks",
        "pathItems",
    }
)


def rewrite_refs(value: Any, refs: Mapping[str, str]) -> Any:
    """Copy a schema, rewriting references and discriminator mapping values.

    Restrict replacement to reference-bearing keywords: a default, example or
    enum value that happens to look like a reference is still application data.
    """
    if isinstance(value, list):
        return [rewrite_refs(item, refs) if isinstance(item, (dict, list)) else item for item in value]
    if not isinstance(value, dict):
        return value
    out: dict[str, Any] = {}
    for key, item in value.items():
        if not isinstance(item, (dict, list)):
            is_ref = key in ("$ref", "$dynamicRef") and isinstance(item, str)
            out[key] = refs.get(item, item) if is_ref else item
        elif key in _NAMED_MAPS and isinstance(item, dict):
            out[key] = {name: rewrite_refs(schema, refs) for name, schema in item.items()}
        elif key == "discriminator" and isinstance(item, dict):
            out[key] = {
                **item,
                **(
                    {"mapping": {tag: refs.get(ref, ref) for tag, ref in item["mapping"].items()}}
                    if isinstance(item.get("mapping"), dict)
                    else {}
                ),
            }
        elif key in ("default", "examples", "example", "enum", "const"):
            out[key] = item
        else:
            out[key] = rewrite_refs(item, refs)
    return out


class SchemaContext:
    """Collect named definitions while a schema is emitted.

    The optional ``name_of`` hook lets a document registry own names across
    many emissions. Without it the historical standalone naming behaviour is
    preserved, including reusing caller-supplied components.
    """

    def __init__(
        self,
        ref_template: str,
        defs: dict[str, Any] | None = None,
        *,
        mode: str = "validation",
        name_of: Callable[[Any], str] | None = None,
        generated: dict[int, Any] | None = None,
    ) -> None:
        self.ref_template = ref_template
        self.defs: dict[str, Any] = defs if defs is not None else {}
        self.mode = mode
        self._name_of = name_of
        #: Shared by the contexts of both modes: what the first one had a backend generate
        #: and the other can use too, by the ``id`` of the backend's schema.
        self.generated = generated
        self._names: dict[Any, str] = {}
        self._owned: dict[str, Any] = {}

    def ref(self, name: str) -> dict[str, Any]:
        return {"$ref": self.ref_template.format(model=name)}

    def name_for(self, cls: Any) -> str:
        """Reserve a definition name without marking its schema as built."""
        if cls in self._names:
            return self._names[cls]
        if self._name_of is not None:
            name = self._name_of(cls)
        else:
            base = getattr(cls, "__name__", "Model")
            name = base
            owner = self._owned.get(base)
            if owner is not None and owner is not cls:
                qualified = f"{getattr(cls, '__module__', 'model').replace('.', '_')}__{base}"
                name, n = qualified, 2
                while name in self.defs or name in self._owned:
                    name, n = f"{qualified}_{n}", n + 1
        self._names[cls] = name
        self._owned[name] = cls
        return name

    def define(self, cls: Any, build: Callable[[], dict[str, Any]] | dict[str, Any]) -> dict[str, Any]:
        """Register ``cls`` once and return a reference, including during recursion."""
        name = self.name_for(cls)
        if name in self.defs:
            return self.ref(name)
        self.defs[name] = {}
        try:
            self.defs[name] = build() if callable(build) else build
        except Exception:
            del self.defs[name]
            raise
        return self.ref(name)

    def import_schema(
        self,
        raw: dict[str, Any],
        owners: Mapping[str, Any],
        *,
        root: Any = None,
    ) -> dict[str, Any]:
        """Import backend definitions with their actual type identities.

        Backends use local ``#/$defs`` references. Reserve every name before
        rewriting, so recursive references and discriminator mappings are
        relocated together, never merged by their incidental backend names.
        """
        raw = dict(raw)
        definitions = raw.pop("$defs", {})
        refs = {f"#/$defs/{name}": self.ref(self.name_for(owners[name]))["$ref"] for name in definitions}
        for name, schema in definitions.items():
            self.define(owners[name], rewrite_refs(schema, refs))
        result = rewrite_refs(raw, refs)
        if root is not None:
            # Recursive roots are already definitions; nonrecursive backends
            # often inline the root, which still needs one named component.
            own_ref = self.ref(self.name_for(root))
            if result == own_ref:
                return own_ref
            return self.define(root, result)
        return result

    def add_raw(self, name: str, schema: dict[str, Any]) -> None:
        """Keep the legacy raw-definition hook for external context consumers.

        Built-in backends use ``import_schema`` with type ownership instead.
        """
        self.defs.setdefault(name, schema)


def emit(node: Any, *, dialect: str = "2020-12", components: dict[str, Any] | None = None) -> dict[str, Any]:
    """Return a standalone schema, or add OpenAPI definitions to ``components``."""
    if dialect not in DIALECTS:
        raise ValueError(f"unknown JSON Schema dialect {dialect!r}; use one of {', '.join(DIALECTS)}")
    if dialect == "openapi-3.1":
        ctx = SchemaContext("#/components/schemas/{model}", components if components is not None else {})
        return node.schema(ctx)
    ctx = SchemaContext("#/$defs/{model}")
    root = dict(node.schema(ctx))
    if ctx.defs:
        root["$defs"] = ctx.defs
    return root


__all__ = ["DIALECTS", "SchemaContext", "emit"]

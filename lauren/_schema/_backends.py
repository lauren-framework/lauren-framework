"""Pydantic and msgspec backends plus their error translation (private).

Backend selection is fixed per type at compile time: a pydantic ``BaseModel``
(or pydantic dataclass, or a pydantic ``Field(discriminator=...)`` union) is
validated by pydantic, a ``msgspec.Struct`` by msgspec, everything else by the
native nodes. Both libraries are imported lazily, only for their own types, so
the engine works with neither installed.

Their errors are translated to :class:`~lauren._schema._issues.ValidationIssue`:
pydantic already uses the same vocabulary (its ``url`` is dropped and ``ctx``
is made JSON-safe); msgspec messages such as ``Expected `int`, got `str` - at
`$.age``` are parsed for the path and the expected type by ``_msgspec_errors``.
Unrecognised msgspec messages become ``value_error`` issues that keep the original text.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from itertools import zip_longest
from typing import Any, Union

from .._json_rules import JsonRulesError, from_json, has_strict_part, is_strict_model, validate_decoded
from ._issues import MISSING, ValidationIssue, _Invalid, jsonable
from ._nodes import WEIGHT, Field, Node

# ---------------------------------------------------------------------------
# pydantic
# ---------------------------------------------------------------------------


def translate_pydantic(exc: Any) -> list[ValidationIssue]:
    """Translate a ``pydantic.ValidationError`` into issues (``url`` dropped)."""
    try:
        errors = exc.errors(include_url=False)
    except TypeError:  # pragma: no cover - very old pydantic 2.x
        errors = exc.errors()
    issues: list[ValidationIssue] = []
    for err in errors:
        loc = tuple(part if isinstance(part, (str, int)) else str(part) for part in err.get("loc", ()))
        ctx = err.get("ctx")
        safe_ctx = {str(k): jsonable(v) for k, v in ctx.items()} if isinstance(ctx, Mapping) and ctx else None
        issues.append(
            ValidationIssue(
                loc=loc,
                type=str(err.get("type", "value_error")),
                msg=str(err.get("msg", "")),
                input=err.get("input", MISSING),
                ctx=safe_ctx,
            )
        )
    return issues


def _exact(node: Any, tp: Any, value: Any) -> bool:
    """Whether Pydantic takes ``value`` as ``tp`` without converting a part of it.

    There is no direct way to ask. In a union it prefers a ``dict`` or ``list`` to a model it had to convert for.
    """
    token = WEIGHT.set(None)
    try:
        if node._exactly is None:
            node._exactly = PydanticAdapterNode(Union[tp, dict, list])
        return type(node._exactly.validate(value)) not in (dict, list)
    except Exception:  # noqa: BLE001 - ``tp`` itself has accepted the value
        return True
    finally:
        WEIGHT.reset(token)


def _fields_set(value: Any, result: Any) -> int | None:
    """How many fields of the models in ``result`` were in ``value``; ``None`` when there is no model."""
    kind = type(result)
    given: Any = value if isinstance(value, Mapping) else {}
    parts: list[tuple[Any, Any]]
    own: int | None
    if hasattr(kind, "__pydantic_fields_set__"):
        names = result.model_fields_set
        if getattr(kind, "__pydantic_root_model__", False):
            own, parts = None, [(value, result.root)]
        else:
            declared = [(name, kind.model_fields[name]) for name in names if name in kind.model_fields]
            own, parts = len(declared), []  # like Pydantic, without the surplus keys of ``extra="allow"``
            for name, field in declared:
                parts.append((given.get(field.alias or name, given.get(name)), getattr(result, name, None)))
    elif hasattr(kind, "__struct_fields__"):
        names = list(zip(kind.__struct_encode_fields__, kind.__struct_fields__))
        if isinstance(value, (list, tuple)):  # ``array_like=True``
            given = dict(zip(kind.__struct_encode_fields__, value))
        parts = [(given[wire], getattr(result, name)) for wire, name in names if wire in given]
        own = len(parts)
    elif hasattr(kind, "__dataclass_fields__"):
        parts = [(given[n], getattr(result, n, None)) for n in kind.__dataclass_fields__ if n in given]
        own = len(parts)
    elif isinstance(result, dict):
        own, parts = None, [(given.get(key), item) for key, item in result.items()]
    elif isinstance(result, (list, tuple)):
        rest = value if isinstance(value, (list, tuple)) else ()
        own, parts = None, list(zip_longest(rest, result))
    else:
        return None
    for given_part, part in parts:
        count = _fields_set(given_part, part)
        if count is not None:
            own = (own or 0) + count
    return own


class PydanticModelNode(Node):
    """A pydantic ``BaseModel``: ``model_validate`` / ``model_dump(mode="json")``."""

    __slots__ = ("model", "strict", "_error", "_exactly")
    KIND = "model"

    def __init__(self, model: type) -> None:
        super().__init__()
        import pydantic

        self.model = model
        #: Has a strict part, so JSON values need the JSON rules (:mod:`lauren._json_rules`).
        self.strict = is_strict_model(model)
        self._error = pydantic.ValidationError
        self._exactly: PydanticAdapterNode | None = None  # made when two members of a union are equally good
        self.exact_types = (model,)

    def validate(self, value: Any) -> Any:
        if isinstance(value, self.model):
            return value
        try:
            if self.strict and from_json.get():
                result = validate_decoded(
                    value,
                    self.model.model_validate,  # type: ignore[attr-defined]
                    self.model.model_validate_json,  # type: ignore[attr-defined]
                )
            else:
                result = self.model.model_validate(value)  # type: ignore[attr-defined]
        except (self._error, JsonRulesError) as exc:
            raise _Invalid(translate_pydantic(exc)) from None
        weight = WEIGHT.get()
        if weight is not None:
            weight.note(self, value, result)
        return result

    def fields_set(self, value: Any, result: Any) -> int | None:
        return _fields_set(value, result)

    def exact(self, value: Any) -> bool:
        return _exact(self, self.model, value)

    def validate_json(self, body: bytes) -> Any:
        """Parse and validate a JSON body in one pass (``model_validate_json``)."""
        try:
            return self.model.model_validate_json(body)  # type: ignore[attr-defined]
        except self._error as exc:
            raise _Invalid(translate_pydantic(exc)) from None

    def project(self, value: Any) -> Any:
        if not isinstance(value, self.model):
            value = self.model.model_validate(value)  # type: ignore[attr-defined]
        # The declared model's serializer, not ``value.model_dump()``: a subclass
        # instance (``UserInDB`` for ``UserOut``) must not emit its extra fields.
        return self.model.__pydantic_serializer__.to_python(  # type: ignore[attr-defined]
            value, mode="json", by_alias=True
        )

    def is_instance(self, value: Any) -> bool:
        return isinstance(value, self.model)

    def schema(self, ctx: Any) -> dict[str, Any]:
        name = ctx.name_for(self.model)
        if name in ctx.defs:
            return ctx.ref(name)
        return _pydantic_schema(
            self.model.__pydantic_core_schema__,  # type: ignore[attr-defined]
            self.model.model_json_schema,  # type: ignore[attr-defined]
            ctx,
            root=self.model,
        )

    @property
    def label(self) -> str:
        return self.model.__name__


class PydanticAdapterNode(Node):
    """Anything pydantic owns that is not a model (tagged unions, pydantic dataclasses)."""

    __slots__ = ("annotation", "strict", "_adapter", "_error", "_cls", "_exactly")
    KIND = "pydantic"

    def __init__(self, annotation: Any) -> None:
        super().__init__()
        import pydantic

        self.annotation = annotation
        self._adapter: pydantic.TypeAdapter[Any] = pydantic.TypeAdapter(annotation)
        self.strict = has_strict_part(self._adapter.core_schema)
        self._error = pydantic.ValidationError
        self._exactly: PydanticAdapterNode | None = None  # made when two members of a union are equally good
        self._cls = annotation if isinstance(annotation, type) else None
        if self._cls is not None:
            self.exact_types = (self._cls,)

    def validate(self, value: Any) -> Any:
        try:
            if self.strict and from_json.get():
                result = validate_decoded(value, self._adapter.validate_python, self._adapter.validate_json)
            else:
                result = self._adapter.validate_python(value)
        except (self._error, JsonRulesError) as exc:
            raise _Invalid(translate_pydantic(exc)) from None
        weight = WEIGHT.get()
        if weight is not None:
            weight.note(self, value, result)
        return result

    def fields_set(self, value: Any, result: Any) -> int | None:
        return _fields_set(value, result)

    def exact(self, value: Any) -> bool:
        return _exact(self, self.annotation, value)

    def validate_json(self, body: bytes) -> Any:
        """Parse and validate a JSON body in one pass (``TypeAdapter.validate_json``)."""
        try:
            return self._adapter.validate_json(body)
        except self._error as exc:
            raise _Invalid(translate_pydantic(exc)) from None

    def project(self, value: Any) -> Any:
        return self._adapter.dump_python(value, mode="json", by_alias=True)

    def is_instance(self, value: Any) -> bool:
        return self._cls is not None and isinstance(value, self._cls)

    def schema(self, ctx: Any) -> dict[str, Any]:
        if self._cls is not None:
            name = ctx.name_for(self._cls)
            if name in ctx.defs:
                return ctx.ref(name)
        return _pydantic_schema(self._adapter.core_schema, self._adapter.json_schema, ctx, root=self._cls)


class _KeepNames:
    """Pydantic's definitions remapping (its interface since 2.0), changing nothing."""

    __slots__ = ()

    def remap_defs_ref(self, ref: str) -> str:
        return ref

    def remap_json_ref(self, ref: str) -> str:
        return ref

    def remap_json_schema(self, schema: Any) -> Any:
        return schema


def _pydantic_schema(
    core_schema: Any,
    generate: Callable[..., dict[str, Any]],
    ctx: Any,
    *,
    root: Any,
) -> dict[str, Any]:
    """Keep backend definition identities through Pydantic's naming hook.

    The default generator simplifies definition names independently for each
    call. That loses the identity needed to import two unrelated ``User``
    definitions into one document. The supported ``get_defs_ref`` hook keeps
    those names unique locally; ``SchemaContext`` owns their document names.
    """
    from pydantic.json_schema import GenerateJsonSchema

    # The default remapping copies every definition to look for shorter names. Here each
    # name has one choice, itself, so there is nothing to look for.
    keep_names: Any = _KeepNames()
    classes: dict[str, Any] = {}
    seen: set[int] = set()

    def collect(value: Any) -> None:
        if not isinstance(value, (dict, list, tuple)) or id(value) in seen:
            return
        seen.add(id(value))
        if isinstance(value, dict):
            if isinstance(value.get("cls"), type) and isinstance(value.get("ref"), str):
                classes[value["ref"]] = value["cls"]
            for item in value.values():
                collect(item)
        else:
            for item in value:
                collect(item)

    collect(core_schema)
    owners: dict[str, Any] = {}

    class _IdentityGenerator(GenerateJsonSchema):
        def get_defs_ref(self, core_mode_ref: Any) -> Any:
            name = super().get_defs_ref(core_mode_ref)
            # Prevent the generator's final simplification from throwing away
            # the identity map (or merging equal schemas of different classes).
            self._prioritized_defsref_choices[name] = [name]
            owner = classes.get(core_mode_ref[0])
            if owner is None:
                raise TypeError(f"cannot identify Pydantic schema definition {core_mode_ref[0]!r}")
            owners[name] = owner
            return name

        def _build_definitions_remapping(self) -> Any:
            return keep_names

        def encode_default(self, dft: Any) -> Any:
            # Pydantic compiles a serializer per default. These values need none.
            if dft is None or type(dft) in (str, bool, int):
                return dft
            if type(dft) in (list, dict) and not dft:
                return type(dft)()
            return super().encode_default(dft)

    raw = generate(ref_template="#/$defs/{model}", schema_generator=_IdentityGenerator, mode=ctx.mode)
    return ctx.import_schema(raw, owners, root=root)


# ---------------------------------------------------------------------------
# msgspec
# ---------------------------------------------------------------------------


def has_strict_model(node: Node) -> bool:
    """Whether ``node`` or a node below it is a Pydantic type with a strict part."""
    seen: set[int] = set()
    todo: list[Any] = [node]
    while todo:
        item = todo.pop()
        if id(item) in seen:
            continue
        seen.add(id(item))
        if isinstance(item, (PydanticModelNode, PydanticAdapterNode)):
            if item.strict:
                return True
        elif isinstance(item, (Node, Field)):
            # Loops, not generators: this runs for every body and result type at startup.
            for cls in type(item).__mro__:
                for name in getattr(cls, "__slots__", ()):
                    todo.append(getattr(item, name, None))
        elif isinstance(item, (list, tuple)):
            todo.extend(item)
        elif isinstance(item, dict):
            todo.extend(item.values())
    return False


class MsgspecDecodeError(Exception):
    """The body is not valid JSON (raised by the msgspec single-decode path)."""


def _upload_dec_hook(tp: type, value: Any) -> Any:
    """Preserve upload objects; never construct a file from decoded JSON values."""
    from ..types import UploadFile

    if issubclass(tp, UploadFile) and isinstance(value, tp):
        return value
    raise TypeError(f"expected an instance of {tp.__name__}")


def _upload_schema_hook(tp: type) -> dict[str, Any]:
    from ..types import UploadFile

    if isinstance(tp, type) and issubclass(tp, UploadFile):
        return {"type": "string", "format": "binary"}
    raise NotImplementedError(f"unsupported schema type {tp!r}")


def _msgspec_schema_types(msgspec: Any, root: type) -> list[Any]:
    """Collect named backend types without translating their schemas."""
    info = msgspec.inspect
    named = (info.StructType, info.DataclassType, info.TypedDictType, info.NamedTupleType, info.EnumType)
    types: dict[Any, None] = {root: None}
    seen: set[int] = set()

    def collect(value: Any) -> None:
        if id(value) in seen:
            return
        seen.add(id(value))
        if isinstance(value, named):
            types[value.cls] = None
            for field in getattr(value, "fields", ()):
                collect(field.type)
        for attr in ("type", "item_type", "key_type", "value_type"):
            child = getattr(value, attr, None)
            if isinstance(child, info.Type):
                collect(child)
        for attr in ("item_types", "types"):
            for child in getattr(value, attr, ()):
                collect(child)

    collect(info.type_info(root))
    return list(types)


class MsgspecStructNode(Node):
    """A ``msgspec.Struct``: ``msgspec.convert`` (or one ``msgspec.json.decode`` for bodies)."""

    __slots__ = ("struct", "strict", "_msgspec", "_translate", "_cls")
    KIND = "model"

    def __init__(self, struct: type, *, strict: bool) -> None:
        super().__init__()
        import msgspec

        from ._msgspec_errors import translate_msgspec

        self.struct = struct
        self.strict = strict
        self._msgspec = msgspec
        self._translate = translate_msgspec
        #: ``struct`` can be ``Page[int]``, which ``isinstance`` does not take.
        self._cls: type = getattr(struct, "__origin__", struct)
        self.exact_types = (self._cls,)

    def validate(self, value: Any) -> Any:
        if isinstance(value, self._cls):
            return value
        msgspec = self._msgspec
        try:
            result = msgspec.convert(value, type=self.struct, strict=self.strict, dec_hook=_upload_dec_hook)
        except msgspec.ValidationError as exc:
            raise _Invalid(self._translate(str(exc)), str(exc)) from None
        weight = WEIGHT.get()
        if weight is not None:
            weight.note(self, value, result)
        return result

    def fields_set(self, value: Any, result: Any) -> int | None:
        return _fields_set(value, result)

    def exact(self, value: Any) -> bool:
        return self.strict

    def decode_json(self, body: bytes) -> Any:
        """Decode and validate a JSON body in one pass (``msgspec.json.decode``)."""
        msgspec = self._msgspec
        try:
            return msgspec.json.decode(body, type=self.struct)
        except msgspec.ValidationError as exc:
            raise _Invalid(self._translate(str(exc)), str(exc)) from None
        except msgspec.DecodeError as exc:
            raise MsgspecDecodeError(str(exc)) from None

    def decode_with(self, decode: Callable[[bytes, type], Any], body: bytes) -> Any:
        """Decode and validate a body with a typed msgspec decoder (MessagePack)."""
        msgspec = self._msgspec
        try:
            return decode(body, self.struct)
        except msgspec.ValidationError as exc:
            raise _Invalid(self._translate(str(exc)), str(exc)) from None
        except msgspec.DecodeError as exc:
            raise MsgspecDecodeError(str(exc)) from None

    def project(self, value: Any) -> Any:
        return self._msgspec.to_builtins(value)

    def is_instance(self, value: Any) -> bool:
        return isinstance(value, self._cls)

    def schema(self, ctx: Any) -> dict[str, Any]:
        name = ctx.name_for(self.struct)
        if name in ctx.defs:
            return ctx.ref(name)
        # Asking for a root schema for every named nested type gives a public
        # mapping from backend definition names back to their actual classes.
        # No dependence on msgspec's private name-map implementation is needed.
        types = _msgspec_schema_types(self._msgspec, self.struct)
        roots, definitions = self._msgspec.json.schema_components(
            types, ref_template="#/$defs/{name}", schema_hook=_upload_schema_hook
        )
        owners = {
            root["$ref"].removeprefix("#/$defs/"): tp for tp, root in zip(types, roots) if "$ref" in root
        }
        return ctx.import_schema({**roots[0], "$defs": definitions}, owners, root=self.struct)

    @property
    def label(self) -> str:
        return self.struct.__name__


__all__ = [
    "MsgspecDecodeError",
    "MsgspecStructNode",
    "PydanticAdapterNode",
    "PydanticModelNode",
    "translate_pydantic",
]

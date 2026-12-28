"""JSON Merge Patch (RFC 7396) behind :class:`lauren.extractors.MergePatch` (private).

:func:`merge_patch` is the RFC's algorithm on plain JSON values. Applying a
patch to a *model instance* does not round-trip that instance through JSON,
because a dump can lose data (``SecretStr``, excluded fields, custom
serializers). Instead :class:`PatchCompiler` turns the model's type graph into
*views* once, at startup. A view opens an instance one level at a time, only
along the members a patch touches; everything else stays the Python value it
was. The merged document then goes through the model's own validator.

Member names are the ones the validator reads, so a patch uses the same keys,
aliases included, as a ``Json[Model]`` body.
"""

from __future__ import annotations

import collections.abc
import dataclasses
import json
import types
import typing
from collections.abc import Callable, Iterator, Mapping
from typing import Any, Union, get_args, get_origin

from ..exceptions import ExtractorError, UnresolvableParameterError
from ._backends import MsgspecStructNode
from ._compiler import LAX, STRICT, CompileError, TypeCompiler, split_annotated, type_name
from ._issues import MISSING, ValidationIssue, _Invalid, make_issue
from ._jsonschema import SchemaContext
from ._nodes import ModelNode, Node, to_builtins
from ._params import NATIVE, JsonPlan, ValidationRuntime

#: Deepest nesting of objects and arrays accepted in a patch.
MAX_PATCH_DEPTH = 64

_NATIVE, _PYDANTIC, _MSGSPEC = "native", "pydantic", "msgspec"
_UNIONS: tuple[Any, ...] = (Union, types.UnionType)
_WRAPPERS: tuple[Any, ...] = (
    typing.Required,
    typing.NotRequired,
    getattr(typing, "ReadOnly", typing.Required),
)
_MAPPINGS: tuple[Any, ...] = (dict, collections.abc.Mapping, collections.abc.MutableMapping)
_SEQUENCES: tuple[Any, ...] = (list, tuple, collections.abc.Sequence, collections.abc.MutableSequence)


def merge_patch(target: Any, patch: Any) -> Any:
    """RFC 7396 ``MergePatch(Target, Patch)`` on JSON values; neither argument is mutated."""
    if not isinstance(patch, Mapping):
        return patch
    out: dict[str, Any] = dict(target) if isinstance(target, Mapping) else {}
    for key, value in patch.items():
        if value is None:
            out.pop(key, None)
        else:
            out[key] = merge_patch(out.get(key), value)
    return out


def exceeds_depth(value: Any, limit: int) -> bool:
    """Whether ``value`` nests objects and arrays deeper than ``limit`` (iterative)."""
    level = [value]
    for _ in range(limit):
        level = [
            child
            for item in level
            if isinstance(item, (dict, list))
            for child in (item.values() if isinstance(item, dict) else item)
            if isinstance(child, (dict, list))
        ]
        if not level:
            return False
    return True


def _wire_key(key: Any) -> str:
    """The JSON member name of a Python mapping key (``UUID``, ``int``, enum …)."""
    if type(key) is str:
        return key
    plain = to_builtins(key)
    return plain if isinstance(plain, str) else json.dumps(plain, default=str)


# ---------------------------------------------------------------------------
# Views
# ---------------------------------------------------------------------------


class _View:
    """How to read a current value of one type as a merge target."""

    __slots__ = ()

    def matches(self, value: Any) -> bool:
        """Whether ``value`` is of this view's type (picks a union member)."""
        raise NotImplementedError

    def keep(self, value: Any) -> Any:
        """An untouched ``value`` in the form its validator accepts."""
        return value

    def merge(self, value: Any, patch: Mapping[str, Any]) -> Any:
        """``value`` with an object patch merged in, ready to validate."""
        return merge_patch(to_builtins(value), patch)


class _Slot:
    """A place that holds a value: a model field or a mapping's values."""

    __slots__ = ("view", "parse")

    def __init__(self, view: _View | None = None, parse: Callable[[Any], Any] | None = None) -> None:
        self.view = view
        #: Reads a JSON value for a *strict* pydantic field, whose Python-mode
        #: validation would refuse the JSON form (``"2026-01-01"`` for a date).
        self.parse = parse

    def keep(self, value: Any) -> Any:
        return value if self.view is None else self.view.keep(value)

    def merge(self, value: Any, patch: Any) -> Any:
        """The member's new value; ``patch`` is not ``None`` (that removes the member)."""
        if isinstance(patch, Mapping) and value is not MISSING and value is not None:
            return (self.view or _UNTYPED).merge(value, patch)
        new = merge_patch(None, patch)
        return new if self.parse is None else self.parse(new)


class _MapView(_View):
    """``dict[K, V]``: keys are compared in their JSON form and kept as they are."""

    __slots__ = ("slot",)

    def __init__(self, slot: _Slot) -> None:
        self.slot = slot

    def matches(self, value: Any) -> bool:
        return isinstance(value, Mapping)

    def keep(self, value: Any) -> Any:
        if self.slot.view is None or not isinstance(value, Mapping):
            return value
        return {key: self.slot.keep(item) for key, item in value.items()}

    def merge(self, value: Any, patch: Mapping[str, Any]) -> Any:
        if not isinstance(value, Mapping):
            return super().merge(value, patch)
        out = dict(self.keep(value))
        known = {_wire_key(key): key for key in value}
        for wire, item in patch.items():
            key = known.get(wire, wire)
            if item is None:
                out.pop(key, None)
            else:
                out[key] = self.slot.merge(value.get(key, MISSING), item)
        return out


#: Members without a declared structure (``Any``, scalars, bare ``dict``).
_UNTYPED = _MapView(_Slot())


class _SequenceView(_View):
    """An array: a patch replaces it whole, so its items only need :meth:`keep`."""

    __slots__ = ("items", "variadic")

    def __init__(self, items: tuple[_View | None, ...], *, variadic: bool) -> None:
        self.items = items
        self.variadic = variadic

    def matches(self, value: Any) -> bool:
        return isinstance(value, (list, tuple))

    def keep(self, value: Any) -> Any:
        if type(value) not in (list, tuple):
            return value
        views = self.items * len(value) if self.variadic else self.items
        if len(views) != len(value):
            return value
        return type(value)(item if view is None else view.keep(item) for view, item in zip(views, value))


class _UnionView(_View):
    """``A | B``: the member the current value belongs to; ``tag`` is a ``Discriminated`` key."""

    __slots__ = ("members", "tag", "tags")

    def __init__(self, members: list[_View], tag: str | None, tags: Mapping[str, type]) -> None:
        self.members = members
        self.tag = tag
        self.tags = tags

    def matches(self, value: Any) -> bool:
        return any(member.matches(value) for member in self.members)

    def _pick(self, value: Any) -> _View | None:
        return next((member for member in self.members if member.matches(value)), None)

    def _tagged(self, value: Any, document: Any) -> Any:
        """Add the discriminator a variant does not declare as a field."""
        if self.tag is None or not isinstance(document, dict) or self.tag in document:
            return document
        for tag, cls in self.tags.items():
            if isinstance(value, cls):
                return {self.tag: tag, **document}
        return document

    def keep(self, value: Any) -> Any:
        member = self._pick(value)
        if member is None:
            return value
        if self.tag is not None and isinstance(member, _ModelView):
            # The tag selects the validator, which therefore reads a mapping only.
            return self._tagged(value, member.open(value))
        return member.keep(value)

    def merge(self, value: Any, patch: Mapping[str, Any]) -> Any:
        merged = (self._pick(value) or _UNTYPED).merge(value, patch)
        return merged if self.tag in patch else self._tagged(value, merged)


@dataclasses.dataclass(slots=True)
class _Field:
    """One model field: attribute ``name``, canonical ``wire`` key and every accepted key."""

    name: str
    wire: str
    accepted: tuple[str, ...]
    slot: _Slot
    required: bool = True


class _ModelView(_View):
    """A model class: its fields read from an instance (from a mapping for a ``TypedDict``)."""

    __slots__ = ("cls", "fields", "by_wire", "constants", "mapping", "extras", "_required")

    def __init__(self, cls: type, *, mapping: bool = False, extras: bool = False) -> None:
        self.cls = cls
        self.mapping = mapping
        #: A pydantic model with ``extra="allow"``: undeclared members are kept.
        self.extras = extras
        #: Members that are not fields (a msgspec struct's tag).
        self.constants: dict[str, Any] = {}
        self.fields: tuple[_Field, ...] = ()
        self.by_wire: dict[str, _Field] = {}
        self._required: frozenset[str] = frozenset()

    def bind(self, fields: list[_Field]) -> None:
        """Set the fields (after construction, so a recursive type can refer to its own view)."""
        self.fields = tuple(fields)
        self.by_wire = {key: field for field in reversed(fields) for key in reversed(field.accepted)}
        self._required = frozenset(field.name for field in fields if field.required)

    def matches(self, value: Any) -> bool:
        if self.mapping:
            return isinstance(value, Mapping) and self._required <= value.keys()
        return isinstance(value, self.cls)

    def _read(self, value: Any, field: _Field) -> Any:
        raw = value.get(field.name, MISSING) if self.mapping else getattr(value, field.name, MISSING)
        return MISSING if type(raw).__name__ == "UnsetType" else raw

    def open(self, value: Any) -> dict[str, Any]:
        """The members of ``value`` under their canonical keys, each kept as a Python value."""
        out = dict(self.constants)
        for field in self.fields:
            raw = self._read(value, field)
            if raw is not MISSING:
                out[field.wire] = field.slot.keep(raw)
        if self.extras:
            out.update(getattr(value, "model_extra", None) or {})
        return out

    def keep(self, value: Any) -> Any:
        return self.open(value) if self.mapping and self.matches(value) else value

    def merge(self, value: Any, patch: Mapping[str, Any]) -> Any:
        if not (isinstance(value, Mapping) if self.mapping else isinstance(value, self.cls)):
            return super().merge(value, patch)
        out = self.open(value)
        for key in patch:  # first, so that one accepted name cannot undo another one's value
            field = self.by_wire.get(key)
            out.pop(key if field is None else field.wire, None)
        for key, item in patch.items():
            if item is None:
                continue
            field = self.by_wire.get(key)
            if field is not None:
                out[key] = field.slot.merge(self._read(value, field), item)
            else:
                extra = (getattr(value, "model_extra", None) or {}) if self.extras else {}
                out[key] = _UNTYPED.slot.merge(extra.get(key, MISSING), item)
        return out


class _RootModelView(_View):
    """A pydantic ``RootModel`` member: its JSON form is the root value's."""

    __slots__ = ("cls", "slot")

    def __init__(self, cls: type) -> None:
        self.cls = cls
        self.slot = _Slot()

    def matches(self, value: Any) -> bool:
        return isinstance(value, self.cls)

    def merge(self, value: Any, patch: Mapping[str, Any]) -> Any:
        return self.slot.merge(value.root if self.matches(value) else MISSING, patch)


# ---------------------------------------------------------------------------
# Compilation
# ---------------------------------------------------------------------------


class PatchTarget:
    """One model compiled as the target of merge patches (shared by an app's routes)."""

    __slots__ = ("cls", "view", "_validate", "_limit")

    def __init__(self, view: _ModelView, validate: Callable[[Any], Any], limit: int) -> None:
        self.cls = view.cls
        self.view = view
        self._validate = validate
        self._limit = limit

    def names(self, keys: Iterator[str]) -> frozenset[str]:
        """The Python names of the fields that ``keys`` address (other keys are skipped)."""
        by_wire = self.view.by_wire
        return frozenset(by_wire[key].name for key in keys if key in by_wire)

    def apply(self, current: Any, document: Mapping[str, Any], *, field: str) -> Any:
        """Validate ``current`` merged with ``document``; a failure is the framework's 422."""
        view = self.view
        if not isinstance(current, Mapping if view.mapping else view.cls):
            raise TypeError(
                f"MergePatch[{self.cls.__name__}].apply() takes a {self.cls.__name__}, "
                f"got {type(current).__name__}"
            )
        try:
            return self._validate(view.merge(current, document))
        except _Invalid as exc:
            issues = [issue.prefixed("body") for issue in exc.issues[: self._limit]]
        # Never echo inputs: the merged document holds stored values the client may not see.
        raise ExtractorError.from_issues(issues, field=field)


class PatchCompiler:
    """Builds and memoizes views, targets and patch schema types for one app."""

    def __init__(self, compiler: TypeCompiler) -> None:
        self._compiler = compiler
        self._flavor = STRICT if compiler.policy.json_mode == "strict" else LAX
        self._views: dict[tuple[str, type], _View] = {}
        self._targets: dict[type, tuple[PatchTarget, Node]] = {}
        self._schema_types: dict[Any, type] = {}

    def target(self, tp: Any) -> tuple[PatchTarget, Node]:
        """The target and schema node of ``tp``; :class:`CompileError` when it cannot be patched."""
        known = self._targets.get(tp) if isinstance(tp, type) else None
        if known is not None:
            return known
        node = self._compiler.node(tp, self._flavor)
        view = self.view(tp, _NATIVE)
        if not isinstance(view, _ModelView) or split_annotated(tp)[0] is not view.cls:
            raise CompileError(
                "unsupported_type",
                f"MergePatch takes one model class (Pydantic, msgspec.Struct, dataclass or TypedDict) "
                f"whose JSON form is an object, not {type_name(tp)}",
            )
        validate = _msgspec_validator(node) if isinstance(node, MsgspecStructNode) else node.validate
        target = PatchTarget(view, validate, self._compiler.max_issues)
        built = (target, _PatchNode(node, target, self))
        if isinstance(tp, type):
            self._targets[tp] = built
        return built

    def schema_type(self, owner: Any) -> type:
        """The stand-in class that names ``owner``'s patch schema in a document."""
        known = self._schema_types.get(owner)
        if known is None:
            name = f"{owner.__name__}Patch"
            known = type(
                name,
                (),
                {
                    "__module__": getattr(owner, "__module__", "model"),
                    "__qualname__": f"{getattr(owner, '__qualname__', owner.__name__)}Patch",
                    "__doc__": f"JSON Merge Patch for {owner.__name__}: a member that is left out "
                    "stays as it is, and null removes it.",
                },
            )
            self._schema_types[owner] = known
        return known

    # -- views ----------------------------------------------------------

    def view(self, tp: Any, owner: str) -> _View | None:
        """The view of an annotation; ``None`` when it holds nothing a view can open."""
        base, metadata = split_annotated(tp)
        if metadata:
            return self._annotated(base, metadata, owner)
        if hasattr(tp, "__supertype__"):  # typing.NewType
            return self.view(tp.__supertype__, owner)
        if type(tp).__name__ == "TypeAliasType":
            return self.view(tp.__value__, owner)
        if isinstance(tp, dataclasses.InitVar):
            return self.view(tp.type, owner)
        origin, args = get_origin(tp), get_args(tp)
        if origin in _WRAPPERS:
            return self.view(args[0], owner)
        if origin in _UNIONS:
            return self._union(args, owner)
        if origin in _MAPPINGS and len(args) == 2:
            view = self.view(args[1], owner)
            return _MapView(_Slot(view)) if view is not None else None
        if origin in _SEQUENCES and args:
            variadic = origin is not tuple or args[-1] is Ellipsis
            items = tuple(self.view(arg, owner) for arg in (args[:1] if variadic else args))
            return _SequenceView(items, variadic=variadic) if any(items) else None
        if isinstance(tp, type) and origin is None:
            return self._class(tp, owner)
        return None

    def _annotated(self, base: Any, metadata: tuple[Any, ...], owner: str) -> _View | None:
        from .._discriminated import _DiscriminatorMarker

        for item in metadata:
            if isinstance(item, _DiscriminatorMarker) and owner == _NATIVE:
                members = [self.view(cls, owner) for cls in item.mapping.values()]
                return _UnionView([m for m in members if m is not None], item.key, item.mapping)
            if type(item).__name__ == "FieldInfo" and isinstance(getattr(item, "discriminator", None), str):
                owner = _PYDANTIC  # pydantic validates the whole union
        return self.view(base, owner)

    def _union(self, args: tuple[Any, ...], owner: str) -> _View | None:
        members = [view for view in (self.view(arg, owner) for arg in args) if view is not None]
        if len(members) < 2:
            return members[0] if members else None
        return _UnionView(members, None, {})

    def _class(self, cls: type, owner: str) -> _View | None:
        from .._validation import is_dataclass, is_msgspec_struct, is_pydantic_model, is_typeddict

        if is_pydantic_model(cls) or hasattr(cls, "__pydantic_validator__"):
            owner = _PYDANTIC
        elif is_msgspec_struct(cls):
            owner = _MSGSPEC
        elif not (is_dataclass(cls) or is_typeddict(cls) or (owner == _NATIVE and _is_named_tuple(cls))):
            return None
        key = (owner, cls)
        if key in self._views:
            return self._views[key]
        if getattr(cls, "__pydantic_root_model__", False):
            root = self._views[key] = _RootModelView(cls)
            root.slot = _Slot(self.view(cls.model_fields["root"].annotation, owner))  # type: ignore[attr-defined]
            return root
        if is_msgspec_struct(cls):
            return self._struct(cls, key)
        config = getattr(cls, "model_config", None) or {}
        view = self._views[key] = _ModelView(
            cls, mapping=is_typeddict(cls), extras=config.get("extra") == "allow"
        )
        if owner == _NATIVE:
            view.bind(self._native_fields(cls))
        elif hasattr(cls, "__pydantic_validator__") or is_pydantic_model(cls):
            view.bind(self._pydantic_fields(cls))
        else:
            view.bind(self._plain_fields(cls, owner))
        return view

    def _struct(self, cls: Any, key: tuple[str, type]) -> _View | None:
        import msgspec

        config = cls.__struct_config__
        if config.array_like:
            return None  # an array on the wire: replaced whole, like any array
        view = self._views[key] = _ModelView(cls)
        if config.tag is not None:
            view.constants = {config.tag_field: config.tag}
        view.bind(
            [
                _Field(f.name, f.encode_name, (f.encode_name,), _Slot(self.view(f.type, _MSGSPEC)))
                for f in msgspec.structs.fields(cls)
            ]
        )
        return view

    def _native_fields(self, cls: type) -> list[_Field]:
        from .._di import _safe_class_hints

        node = self._compiler.node(cls, self._flavor)
        assert isinstance(node, ModelNode)
        hints = _safe_class_hints(cls, include_extras=True)
        for f in node.fields:
            if f.required and isinstance(hints.get(f.name), dataclasses.InitVar):
                raise CompileError(
                    "unsupported_type",
                    "a required InitVar cannot be read back from an instance; give it a default",
                    field=f"{cls.__name__}.{f.name}",
                )
        return [
            _Field(f.name, f.wire, (f.wire,), _Slot(self.view(hints.get(f.name, Any), _NATIVE)), f.required)
            for f in node.fields
        ]

    def _plain_fields(self, cls: type, owner: str) -> list[_Field]:
        """A stdlib dataclass / TypedDict / NamedTuple that pydantic or msgspec validates."""
        from .._di import _safe_class_hints
        from .._validation import is_typeddict, typed_dict_required_keys

        hints = _safe_class_hints(cls, include_extras=True)
        required: Any = typed_dict_required_keys(cls) if is_typeddict(cls) else hints.keys()
        names: Any = hints
        aliased = owner == _PYDANTIC
        if dataclasses.is_dataclass(cls):
            names = [f.name for f in dataclasses.fields(cls) if f.init]
            aliased = aliased and _reads_dataclass_aliases()
        out = []
        for name in names:
            wire = (_pydantic_alias(hints[name]) if aliased else None) or name
            out.append(_Field(name, wire, (wire,), _Slot(self.view(hints[name], owner)), name in required))
        return out

    def _pydantic_fields(self, cls: Any) -> list[_Field]:
        is_model = hasattr(cls, "model_fields")
        infos = cls.model_fields if is_model else cls.__pydantic_fields__
        config = getattr(cls, "model_config" if is_model else "__pydantic_config__", None) or {}
        by_alias = config.get("validate_by_alias") is not False
        by_name = bool(config.get("populate_by_name") or config.get("validate_by_name")) or not by_alias
        out = []
        for name, info in infos.items():
            alias = info.validation_alias or info.alias
            choices = getattr(alias, "choices", [alias])
            names = [choice for choice in choices if isinstance(choice, str)] if by_alias else []
            if by_name or alias is None:
                names.append(name)
            if not names:
                raise CompileError(
                    "unsupported_type",
                    "a field read only through an AliasPath has no member name a merge patch could use; "
                    "add a plain alias with AliasChoices",
                    field=f"{cls.__name__}.{name}",
                )
            strict = bool(config.get("strict")) or any(getattr(m, "strict", None) for m in info.metadata)
            slot = _Slot(
                self.view(info.annotation, _PYDANTIC),
                _strict_parser(info.annotation) if strict else None,
            )
            out.append(_Field(name, names[0], tuple(names), slot))
        return out


def _is_named_tuple(cls: type) -> bool:
    return issubclass(cls, tuple) and hasattr(cls, "_fields")


def _reads_dataclass_aliases() -> bool:
    """Pydantic 2.0 ignores ``Field(alias=...)`` on a stdlib dataclass and reads the Python name."""
    import pydantic

    return not pydantic.VERSION.startswith("2.0.")


def _pydantic_alias(annotation: Any) -> str | None:
    """The alias of a ``TypedDict`` / dataclass field declared as ``Annotated[T, Field(alias=...)]``."""
    base, metadata = split_annotated(annotation)
    if get_origin(base) in _WRAPPERS:
        return _pydantic_alias(get_args(base)[0])
    if get_origin(annotation) in _WRAPPERS:
        return _pydantic_alias(get_args(annotation)[0])
    for item in metadata:
        alias = getattr(item, "validation_alias", None) or getattr(item, "alias", None)
        if isinstance(alias, str):
            return alias
    return None


def _strict_parser(annotation: Any) -> Callable[[Any], Any]:
    """Read a JSON value as ``annotation`` with pydantic's strict *JSON* rules.

    A value it refuses is returned as it is, for the model's validator to report.
    """
    import pydantic

    try:
        adapter: Any = pydantic.TypeAdapter(annotation, config=pydantic.ConfigDict(strict=True))
    except pydantic.PydanticUserError:  # a model brings its own configuration
        adapter = pydantic.TypeAdapter(annotation)

    def parse(value: Any) -> Any:
        try:
            return adapter.validate_json(json.dumps(value))
        except pydantic.ValidationError:
            return value

    return parse


def _msgspec_validator(node: MsgspecStructNode) -> Callable[[Any], Any]:
    """``msgspec.convert`` reading string keys like the JSON decoder (``{"5": 1}`` as ``dict[int, int]``)."""
    import msgspec

    from ._msgspec_errors import translate_msgspec

    def validate(value: Any) -> Any:
        try:
            return msgspec.convert(value, type=node.struct, strict=node.strict, str_keys=True)
        except msgspec.ValidationError as exc:
            raise _Invalid(translate_msgspec(str(exc)), str(exc)) from None

    return validate


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------


class _PatchNode(Node):
    """The patch document itself: checks that it is a bounded object, and describes it."""

    __slots__ = ("inner", "target", "_compiler")
    KIND = "merge_patch"

    def __init__(self, inner: Node, target: PatchTarget, compiler: PatchCompiler) -> None:
        super().__init__()
        self.inner = inner
        self.target = target
        self._compiler = compiler

    def validate(self, value: Any) -> Any:
        if not isinstance(value, Mapping):
            message = f"A merge patch for {self.target.cls.__name__} must be a JSON object"
            raise _Invalid([make_issue("dict_type", value, msg=message)])
        if exceeds_depth(value, MAX_PATCH_DEPTH):
            message = f"The merge patch is nested deeper than {MAX_PATCH_DEPTH} levels"
            raise _Invalid([make_issue("value_error", ctx={"error": message})])
        return value

    def schema(self, ctx: Any) -> dict[str, Any]:
        # A patch is only ever read. Documents also ask for the serialization
        # form; describing the model's there would clash with its real one.
        return {} if ctx.mode == "serialization" else _PatchSchema(self.inner, self._compiler).emit(ctx)


class _PatchSchema:
    """Rewrites a model's schema into its patch's: members optional and nullable, at every level."""

    def __init__(self, node: Node, compiler: PatchCompiler) -> None:
        source = SchemaContext("#/$defs/{model}")
        self._root = node.schema(source)
        self._source = source.defs
        self._classes = {name: cls for cls, name in source._names.items()}
        self._compiler = compiler
        self._defs: dict[str, Any] = {}
        self._owners: dict[str, Any] = {}

    def emit(self, ctx: Any) -> dict[str, Any]:
        root = self._patch(self._root)
        out: dict[str, Any] = ctx.import_schema({**root, "$defs": self._defs}, self._owners)
        return out

    def _is_object(self, schema: Any, seen: frozenset[str] = frozenset()) -> bool:
        """Whether a patch merges into values of ``schema`` instead of replacing them."""
        if not isinstance(schema, Mapping):
            return False
        name = str(schema.get("$ref", "")).removeprefix("#/$defs/")
        if name in self._source and name not in seen:
            return self._is_object(self._source[name], seen | {name})
        if schema.get("type") == "object" or "properties" in schema:
            return True
        return any(
            self._is_object(item, seen) for key in ("anyOf", "oneOf", "allOf") for item in schema.get(key, ())
        )

    def _patch(self, schema: Any) -> Any:
        if not isinstance(schema, Mapping) or not self._is_object(schema):
            return self._whole(schema)
        out = {k: v for k, v in schema.items() if k not in ("default", "required", "minProperties")}
        if "$ref" in schema:
            out["$ref"] = self._reference(schema["$ref"].removeprefix("#/$defs/"))
            return out
        for key in ("properties", "patternProperties"):
            if key in out:
                out[key] = {name: self._member(value) for name, value in out[key].items()}
        if isinstance(out.get("additionalProperties"), Mapping):
            out["additionalProperties"] = self._member(out["additionalProperties"])
        if "allOf" in out:
            out["allOf"] = [self._patch(item) for item in out["allOf"]]
        # A partial object can match several variants and may leave the tag out.
        out.pop("discriminator", None)
        variants = [*out.pop("anyOf", ()), *out.pop("oneOf", ())]
        if variants:
            out["anyOf"] = [self._patch(item) for item in variants]
        return out

    def _member(self, schema: Any) -> Any:
        out = self._patch(schema)
        if isinstance(out, Mapping):
            out = {k: v for k, v in out.items() if k != "default"}
        if not out or not isinstance(out, Mapping):
            return out  # anything goes, null included
        kind = out.get("type")
        if kind == "null" or (isinstance(kind, list) and "null" in kind):
            return out
        if {"type": "null"} in out.get("anyOf", ()):
            return out
        return {"anyOf": [out, {"type": "null"}]}

    def _reference(self, name: str) -> str:
        """Register the patch form of a named definition."""
        local = f"{name}:patch"
        if local not in self._owners:
            cls = self._compiler.schema_type(self._classes[name])
            self._owners[local] = cls
            schema = {k: v for k, v in self._patch(self._source[name]).items() if k != "description"}
            self._defs[local] = {**schema, "title": cls.__name__}
        return f"#/$defs/{local}"

    def _whole(self, schema: Any) -> Any:
        """A value the patch replaces whole: unchanged, with the definitions it needs."""
        if isinstance(schema, list):
            for item in schema:
                self._whole(item)
        elif isinstance(schema, Mapping):
            for value in schema.values():
                name = value.removeprefix("#/$defs/") if isinstance(value, str) else None
                if name is None:
                    self._whole(value)
                elif name != value and name in self._source and name not in self._owners:
                    self._owners[name] = self._classes[name]
                    self._defs[name] = self._source[name]
                    self._whole(self._source[name])
        return schema


# ---------------------------------------------------------------------------
# Parameter plan
# ---------------------------------------------------------------------------


class MergePatchPlan(JsonPlan):
    """``MergePatch[Model]``: decodes the body like ``Json[...]`` and yields the patch object."""

    __slots__ = ("target",)

    def __init__(self, runtime: ValidationRuntime, node: Node, target: PatchTarget, **kwargs: Any) -> None:
        super().__init__(runtime, node, NATIVE, **kwargs)
        self.target = target

    def run(self, raw: Any, legacy: Callable[[Any], Any], native_raw: Any = MISSING) -> Any:
        from ..extractors import MergePatch

        try:
            document = self.native(raw)
        except _Invalid as exc:
            issues: list[ValidationIssue] = self._absolute(exc.issues)
        else:
            return MergePatch(document, self.target, field=self.field)
        raise self._error(None, issues)


def build_merge_patch_plan(
    runtime: ValidationRuntime, tp: Any, where: Mapping[str, Any], common: Mapping[str, Any]
) -> MergePatchPlan:
    """Compile one ``MergePatch[...]`` parameter; an unsupported model fails startup in every mode."""
    if runtime.merge_patches is None:
        runtime.merge_patches = PatchCompiler(runtime.compiler)
    try:
        target, node = runtime.merge_patches.target(tp)
    except CompileError as exc:
        detail = {**{k: v for k, v in where.items() if k != "route"}, "type": type_name(tp)}
        detail["reason"] = exc.reason
        if exc.field:
            detail["field"] = exc.field
        raise UnresolvableParameterError(
            f"cannot compile parameter {where.get('param')!r} of {where.get('class')}.{where.get('handler')}: "
            f"{exc.message}",
            detail=detail,
        ) from None
    return MergePatchPlan(
        runtime,
        node,
        target,
        loc=("body",),
        error_cls=ExtractorError,
        field=common["name"],
        inner=tp,
        **common,
    )


__all__ = [
    "MAX_PATCH_DEPTH",
    "MergePatchPlan",
    "PatchCompiler",
    "PatchTarget",
    "build_merge_patch_plan",
    "exceeds_depth",
    "merge_patch",
]

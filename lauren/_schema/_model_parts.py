"""Pydantic models and ``msgspec.Struct`` types inside other types. (private)

``ValidationPolicy(stdlib_models="warn")`` is for stdlib types. A body with a model anywhere in its type
(``list[Model]``, ``Model | None``, a field of a dataclass) is validated and converted, like a body that is the model
itself; :func:`holds_model` finds these. Unlike ``"enforce"``, that also takes the scalars Pydantic accepts
(:mod:`lauren._schema._lenient`).

A type that lauren cannot compile, such as ``deque[Model]``, is not converted. :func:`compile_model_check` makes a
function that finds the models in it that their library refuses. What counts as a refusal:

* the library refuses the value of a model;
* a list, tuple, dict or tagged union that holds models has something of another shape in its place;
* no member of a union with a model accepts the value.

A wrong scalar beside a model, a missing or surplus field of a dataclass around it and an unconvertible dict key do not
count: they belong to stdlib types.

A WebSocket payload or stream item is different: Pydantic refuses invalid stdlib values there in warn mode too, and
there is nothing left to check. Where it is not installed or does not handle the type, :func:`whole_check` refuses the
same values.

A value can be nested deeper than Python's stack, so the containers are walked with a list of what is left to do. Inside
a union a whole member has to be validated at once. A value too deep for that is refused: nobody could judge it, and
letting it through would allow a client to switch the check off by nesting. Pydantic draws the line at 255 levels.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Mapping
from operator import attrgetter
from typing import Any

from ._backends import MsgspecStructNode, PydanticAdapterNode, PydanticModelNode
from ._issues import ValidationIssue, _Invalid
from ._lenient import lenient, too_deep
from ._nodes import (
    ConstrainedNode,
    DictNode,
    DiscriminatedNode,
    ModelNode,
    NamedTupleNode,
    Node,
    OptionalNode,
    RefNode,
    SequenceNode,
    TupleNode,
    TypedDictNode,
    UnionNode,
    _below,
)

Step = Callable[[Any], Iterable[tuple[Any, Any, Any]]]

_MODELS = (PydanticModelNode, PydanticAdapterNode, MsgspecStructNode)
_CONTAINERS = (
    RefNode,
    OptionalNode,
    ConstrainedNode,
    SequenceNode,
    TupleNode,
    DictNode,
    UnionNode,
    DiscriminatedNode,
    ModelNode,
)


def compile_model_check(node: Node) -> ModelCheck | None:
    """The check of the models in ``node``'s type; ``None`` when it has none."""
    return ModelCheck(_Compiler().step(node)) if holds_model(node) else None


def whole_check(node: Node) -> ModelCheck:
    """Whatever ``node`` refuses is a refusal, unless Pydantic would accept it for a stdlib type."""
    return ModelCheck(_Whole(node))


def holds_model(node: Node) -> bool:
    """Whether a Pydantic model or ``msgspec.Struct`` is ``node``'s type or a part of it."""
    # Runs for every body type at startup: one function, no calls for scalars.
    seen: set[int] = set()
    todo: list[Any] = [node]
    while todo:
        item = todo.pop()
        if isinstance(item, _MODELS):
            return True
        if not isinstance(item, _CONTAINERS) or id(item) in seen:
            continue
        seen.add(id(item))
        if isinstance(item, ModelNode):
            todo.extend(map(attrgetter("node"), item.fields))
        elif isinstance(item, SequenceNode):
            todo.append(item.item)
        elif isinstance(item, (OptionalNode, ConstrainedNode)):
            todo.append(item.inner)
        elif isinstance(item, DictNode):
            todo.append(item.value)
        elif isinstance(item, TupleNode):
            todo.extend(item.items)
        elif isinstance(item, UnionNode):
            todo.extend(item.members)
        elif isinstance(item, DiscriminatedNode):
            todo.extend(item.variants.values())
        else:
            todo.append(item._node())
    return False


class ModelCheck:
    """Finds the first model part of a value that is refused."""

    __slots__ = ("_step",)

    def __init__(self, step: Step) -> None:
        self._step = step

    def __call__(self, value: Any) -> list[ValidationIssue]:
        """The issues of the first refused part; ``[]`` when none is refused."""
        parts: Iterator[tuple[Any, Any, Any]] = iter(((None, self._step, value),))
        loc: list[Any] = []  # begins with the ``None`` of the value itself
        above: list[Iterator[tuple[Any, Any, Any]]] = []
        while True:
            for key, step, element in parts:
                try:
                    inner = step(element)
                except _Invalid as exc:
                    return [issue.prefixed(*[*loc, key][1:]) for issue in exc.issues]
                if inner:
                    above.append(parts)
                    loc.append(key)
                    parts = iter(inner)
                    break
            else:
                if not above:
                    return []
                parts = above.pop()
                loc.pop()


class _Whole:
    """The step for a value that is validated at once: a model, or a union with one."""

    __slots__ = ("_node", "_lenient")

    def __init__(self, node: Node) -> None:
        self._node = node
        self._lenient: Node | None = None

    def __call__(self, value: Any) -> Iterable[tuple[Any, Any, Any]]:
        if self._lenient is None:  # few apps ever get here
            self._lenient = lenient(self._node)
        try:
            self._lenient.validate(value)
        except RecursionError:
            raise too_deep() from None
        return ()


class _Compiler:
    """Builds the steps. A step names the parts of a value to look at next, or raises ``_Invalid``."""

    def __init__(self) -> None:
        self._known: dict[int, Step] = {}

    def step(self, node: Node) -> Step:
        """The step for a node that holds a model."""
        known = self._known.get(id(node))
        if known is None:
            slot: list[Step] = []
            self._known[id(node)] = lambda value: slot[0](value)  # a recursive type refers to itself
            known = self._build(node)
            slot.append(known)
            self._known[id(node)] = known
        return known

    def _build(self, node: Node) -> Step:
        if isinstance(node, RefNode):
            return self.step(node._node())
        if isinstance(node, OptionalNode):
            return self._optional(node)
        if isinstance(node, SequenceNode):
            return self._sequence(node)
        if isinstance(node, TupleNode):
            return self._tuple(node)
        if isinstance(node, DictNode):
            return self._dict(node)
        if isinstance(node, DiscriminatedNode):
            return self._tagged(node)
        if isinstance(node, ModelNode):
            return self._fields(node)
        return _Whole(node)  # a model, a union with one, or a node this module does not know

    def _optional(self, node: OptionalNode) -> Step:
        inner = self.step(node.inner)
        if isinstance(inner, _Whole):
            return _Whole(node)
        return lambda value: () if value is None else inner(value)

    def _sequence(self, node: SequenceNode) -> Step:
        item, whole = self.step(node.item), _Whole(node)

        def step(value: Any) -> Iterable[tuple[Any, Any, Any]]:
            if not isinstance(value, node._accepted):
                return whole(value)
            elements: Any = value
            return ((index, item, element) for index, element in enumerate(elements))

        return step

    def _tuple(self, node: TupleNode) -> Step:
        items = [(i, self.step(item)) for i, item in enumerate(node.items) if holds_model(item)]
        whole = _Whole(node)

        def step(value: Any) -> Iterable[tuple[Any, Any, Any]]:
            if not isinstance(value, (list, tuple)) or len(value) != len(node.items):
                return whole(value)
            return [(index, item, value[index]) for index, item in items]

        return step

    def _dict(self, node: DictNode) -> Step:
        item, whole = self.step(node.value), _Whole(node)

        def step(value: Any) -> Iterable[tuple[Any, Any, Any]]:
            if not isinstance(value, Mapping):
                return whole(value)
            return ((key, item, element) for key, element in value.items())

        return step

    def _tagged(self, node: DiscriminatedNode) -> Step:
        variants = {
            tag: self.step(variant) if holds_model(variant) else None
            for tag, variant in node.variants.items()
        }
        whole = _Whole(node)

        def step(value: Any) -> Iterable[tuple[Any, Any, Any]]:
            tag = str(value.get(node.key)) if isinstance(value, Mapping) else None
            if tag is None or tag not in variants:
                return whole(value)
            variant = variants[tag]
            if variant is None:
                return ()
            payload = {k: v for k, v in value.items() if k != node.key} if tag in node.strip_key else value
            return ((tag, variant, payload),)

        return step

    def _fields(self, node: ModelNode) -> Step:
        fields = [
            (i, field.wire, self.step(field.node))
            for i, field in enumerate(node.fields)
            if holds_model(field.node)
        ]
        positional = isinstance(node, NamedTupleNode)

        def step(value: Any) -> Iterable[tuple[Any, Any, Any]]:
            if isinstance(value, Mapping):
                return [(wire, field, value[wire]) for _, wire, field in fields if wire in value]
            if positional and isinstance(value, (list, tuple)):
                return [(wire, field, value[i]) for i, wire, field in fields if i < len(value)]
            return ()  # not this stdlib type at all

        return step


def makes_tuples(node: Node) -> bool:
    """Whether a tuple can be ``node``'s value or a part of it (not inside a Pydantic model or Struct)."""
    return any(
        isinstance(item, TupleNode) or (isinstance(item, SequenceNode) and item.container is tuple)
        for item in _below(node)
    )


def unhashable_items(node: Node) -> list[str]:
    """The names of the models that stand in a set although their instances have no hash."""
    seen: set[int] = set()
    found: dict[str, None] = {}
    todo: list[tuple[Any, bool]] = [(node, False)]
    while todo:
        item, in_set = todo.pop()
        if isinstance(item, RefNode):
            todo.append((item._node(), in_set))
        elif isinstance(item, (OptionalNode, ConstrainedNode)):
            todo.append((item.inner, in_set))
        elif isinstance(item, UnionNode):
            todo.extend((member, in_set) for member in item.members)
        elif in_set:
            if _unhashable(item):
                found[item.label] = None
            todo.append((item, False))
        elif id(item) not in seen:
            seen.add(id(item))
            if isinstance(item, SequenceNode):
                todo.append((item.item, item.container in (set, frozenset)))
            elif isinstance(item, ModelNode):
                todo.extend((field.node, False) for field in item.fields)
            elif isinstance(item, DictNode):
                todo.append((item.value, False))
            elif isinstance(item, TupleNode):
                todo.extend((part, False) for part in item.items)
            elif isinstance(item, DiscriminatedNode):
                todo.extend((variant, False) for variant in item.variants.values())
    return list(found)


def _unhashable(node: Node) -> bool:
    if isinstance(node, TypedDictNode):
        return True
    if isinstance(node, MsgspecStructNode):  # its ``__hash__`` exists, and raises
        config = getattr(node._cls, "__struct_config__", None)
        return config is not None and config.eq and not config.frozen
    cls: Any = getattr(node, "model", None) or getattr(node, "cls", None)
    return isinstance(cls, type) and cls.__hash__ is None


__all__ = [
    "ModelCheck",
    "compile_model_check",
    "holds_model",
    "makes_tuples",
    "unhashable_items",
    "whole_check",
]

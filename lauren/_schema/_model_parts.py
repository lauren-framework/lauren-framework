"""Warn mode: does a value hold a Pydantic model or ``msgspec.Struct`` that its library refuses? (private)

``ValidationPolicy(stdlib_models="warn")`` only logs what the native validator would refuse. That is for stdlib types;
models of Pydantic and msgspec are validated by their library in every mode, also as ``list[Model]``, ``Model | None``
or a field of a dataclass. :func:`compile_model_check` makes a function that looks at these parts alone. It runs only
after the validator has refused the whole value, so a valid body costs nothing extra.

What counts as a refusal:

* the library refuses the value of a model;
* a list, tuple, dict or tagged union that holds models has something of another shape in its place;
* no member of a union with a model accepts the value.

A wrong scalar beside a model, a missing or surplus field of a dataclass around it and an unconvertible dict key do not
count: they belong to stdlib types. Nor does a value that Pydantic accepts for a stdlib type and the native validator
does not, such as a Unix timestamp for ``Model | datetime`` (:mod:`lauren._schema._lenient`).

A WebSocket payload or stream item is different: Pydantic refuses invalid stdlib values there in warn mode too, and
there is nothing left to check. Where it is not installed or does not handle the type, :func:`whole_check` refuses the
same values.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from operator import attrgetter
from typing import Any

from ._backends import MsgspecStructNode, PydanticAdapterNode, PydanticModelNode
from ._issues import ValidationIssue, _Invalid
from ._lenient import lenient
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
    UnionNode,
)

#: The issues of the first refused model part (``[]``: none is refused).
ModelCheck = Callable[[Any], list[ValidationIssue]]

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
    return _Compiler().check(node) if _holds_model(node) else None


def _holds_model(node: Node) -> bool:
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


def whole_check(node: Node) -> ModelCheck:
    """Whatever ``node`` refuses is a refusal, unless Pydantic would accept it for a stdlib type."""
    made: list[Node] = []

    def check(value: Any) -> list[ValidationIssue]:
        if not made:  # few apps ever get here
            made.append(lenient(node))
        try:
            made[0].validate(value)
        except _Invalid as exc:
            return exc.issues
        return []

    return check


def _at(key: str | int, issues: list[ValidationIssue]) -> list[ValidationIssue]:
    return [issue.prefixed(key) for issue in issues]


class _Compiler:
    def __init__(self) -> None:
        self._known: dict[int, ModelCheck] = {}

    def check(self, node: Node) -> ModelCheck:
        """The check of a node that holds a model."""
        known = self._known.get(id(node))
        if known is None:
            slot: list[ModelCheck] = []
            self._known[id(node)] = lambda value: slot[0](value)  # a recursive type refers to itself
            known = self._build(node)
            slot.append(known)
            self._known[id(node)] = known
        return known

    def _build(self, node: Node) -> ModelCheck:
        if isinstance(node, RefNode):
            return self.check(node._node())
        if isinstance(node, OptionalNode):
            inner = self.check(node.inner)
            return lambda value: [] if value is None else inner(value)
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
        return whole_check(node)  # a model, a union with one, or a node this module does not know

    def _sequence(self, node: SequenceNode) -> ModelCheck:
        item, whole = self.check(node.item), whole_check(node)

        def check(value: Any) -> list[ValidationIssue]:
            if not isinstance(value, node._accepted):
                return whole(value)
            elements: Any = value
            for index, element in enumerate(elements):
                found = item(element)
                if found:
                    return _at(index, found)
            return []

        return check

    def _tuple(self, node: TupleNode) -> ModelCheck:
        items = [(i, self.check(item)) for i, item in enumerate(node.items) if _holds_model(item)]
        whole = whole_check(node)

        def check(value: Any) -> list[ValidationIssue]:
            if not isinstance(value, (list, tuple)) or len(value) != len(node.items):
                return whole(value)
            for index, item in items:
                found = item(value[index])
                if found:
                    return _at(index, found)
            return []

        return check

    def _dict(self, node: DictNode) -> ModelCheck:
        item, whole = self.check(node.value), whole_check(node)

        def check(value: Any) -> list[ValidationIssue]:
            if not isinstance(value, Mapping):
                return whole(value)
            for key, element in value.items():
                found = item(element)
                if found:
                    return _at(key, found)
            return []

        return check

    def _tagged(self, node: DiscriminatedNode) -> ModelCheck:
        variants = {
            tag: self.check(variant) if _holds_model(variant) else None
            for tag, variant in node.variants.items()
        }
        whole = whole_check(node)

        def check(value: Any) -> list[ValidationIssue]:
            tag = str(value.get(node.key)) if isinstance(value, Mapping) else None
            if tag is None or tag not in variants:
                return whole(value)
            variant = variants[tag]
            if variant is None:
                return []
            payload = {k: v for k, v in value.items() if k != node.key} if tag in node.strip_key else value
            return _at(tag, variant(payload))

        return check

    def _fields(self, node: ModelNode) -> ModelCheck:
        fields = [
            (i, field.wire, self.check(field.node))
            for i, field in enumerate(node.fields)
            if _holds_model(field.node)
        ]
        positional = isinstance(node, NamedTupleNode)

        def check(value: Any) -> list[ValidationIssue]:
            if isinstance(value, Mapping):
                present = ((wire, value[wire], field) for _, wire, field in fields if wire in value)
            elif positional and isinstance(value, (list, tuple)):
                present = ((wire, value[i], field) for i, wire, field in fields if i < len(value))
            else:
                return []  # not this stdlib type at all
            for wire, element, field in present:
                found = field(element)
                if found:
                    return _at(wire, found)
            return []

        return check


__all__ = ["ModelCheck", "compile_model_check", "whole_check"]

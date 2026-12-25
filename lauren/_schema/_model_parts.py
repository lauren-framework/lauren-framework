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

A value can be nested deeper than Python's stack, so the containers are walked with a list of what is left to do. Inside
a union a whole member has to be validated at once. A value too deep for that is refused: nobody could judge it, and
letting it through would allow a client to switch the check off by nesting. Pydantic draws the line at 255 levels.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Mapping
from operator import attrgetter
from typing import Any

from ._backends import MsgspecStructNode, PydanticAdapterNode, PydanticModelNode
from ._issues import ValidationIssue, _Invalid, make_issue
from ._lenient import accepts_more, lenient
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

#: What a validator found wrong further down, by the parts of the location. ``None``: not known.
Places = dict[str, Any]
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
    return ModelCheck(_Compiler().step(node)) if _holds_model(node) else None


def whole_check(node: Node) -> ModelCheck:
    """Whatever ``node`` refuses is a refusal, unless Pydantic would accept it for a stdlib type."""
    return ModelCheck(_Whole(node))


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


class ModelCheck:
    """Finds the first model part of a value that is refused."""

    __slots__ = ("_step",)

    def __init__(self, step: Step) -> None:
        self._step = step

    def __call__(
        self, value: Any, known: list[ValidationIssue] | None = None, *, skip: int = 0, complete: bool = False
    ) -> list[ValidationIssue]:
        """The issues of the first refused part; ``[]`` when none is refused.

        ``known`` are the issues of the native validator for the same value, ``skip`` the parts of their location that
        lead to it. It accepts less than this check, so only the places it names can be refused, provided that the
        list is ``complete``. ``known`` itself comes back when it decides the matter.
        """
        if known:
            places: Places = {}
            for issue in known:
                below = places
                for part in issue.loc[skip:]:
                    below = below.setdefault(str(part), {})
            found = self._walk(value, places)
            if found is None:
                return known
            if found or complete:
                return found
        return self._walk(value, None) or []

    def _walk(self, value: Any, places: Places | None) -> list[ValidationIssue] | None:
        """``None``: refused, for the reasons known already."""
        parts: Iterator[tuple[Any, Any, Any]] = iter(((None, self._step, value),))
        loc: list[Any] = []  # begins with the ``None`` of the value itself
        above: list[tuple[Iterator[tuple[Any, Any, Any]], Places | None]] = []
        while True:
            for key, step, element in parts:
                below = places
                if places is not None and above:
                    below = places.get(str(key))
                    if below is None:
                        continue
                if below is not None and isinstance(step, _Whole) and not step.accepts_more():
                    # ``[key]`` can stand for the key of a dict, which says nothing about the model there.
                    if "[key]" not in below:
                        return None
                try:
                    inner = step(element)
                except _Invalid as exc:
                    return [issue.prefixed(*[*loc, key][1:]) for issue in exc.issues]
                if inner:
                    above.append((parts, places))
                    loc.append(key)
                    parts, places = iter(inner), below
                    break
            else:
                if not above:
                    return []
                parts, places = above.pop()
                loc.pop()


class _Whole:
    """The step for a value that is validated at once: a model, or a union with one."""

    __slots__ = ("_node", "_lenient")

    def __init__(self, node: Node) -> None:
        self._node = node
        self._lenient: tuple[Node, bool] | None = None

    def _made(self) -> tuple[Node, bool]:
        made = self._lenient
        if made is None:  # few apps ever get here
            made = self._lenient = (lenient(self._node), accepts_more(self._node))
        return made

    def accepts_more(self) -> bool:
        """Whether Pydantic accepts values here that the native validator refuses."""
        return self._made()[1]

    def __call__(self, value: Any) -> Iterable[tuple[Any, Any, Any]]:
        try:
            self._made()[0].validate(value)
        except RecursionError:
            error = "the value is nested too deeply"
            raise _Invalid([make_issue("value_error", ctx={"error": error})]) from None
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
        items = [(i, self.step(item)) for i, item in enumerate(node.items) if _holds_model(item)]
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
            tag: self.step(variant) if _holds_model(variant) else None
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
            if _holds_model(field.node)
        ]
        positional = isinstance(node, NamedTupleNode)

        def step(value: Any) -> Iterable[tuple[Any, Any, Any]]:
            if isinstance(value, Mapping):
                return [(wire, field, value[wire]) for _, wire, field in fields if wire in value]
            if positional and isinstance(value, (list, tuple)):
                return [(wire, field, value[i]) for i, wire, field in fields if i < len(value)]
            return ()  # not this stdlib type at all

        return step


__all__ = ["ModelCheck", "compile_model_check", "whole_check"]

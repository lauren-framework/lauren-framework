"""A yes/no check for warn mode: does this value pass a validator? (private)

``ValidationPolicy(stdlib_models="warn")`` keeps the pre-engine value and runs the native validator only to log what it
would refuse. Nearly every request passes, and then the validator has built a converted copy of the body for nothing.
:func:`compile_fits` makes a function that builds nothing and answers ``True`` only when the validator has no issue to
report. ``False`` means "not sure": the caller runs the validator, which finds and words the issues. Whatever this
module has no shortcut for is asked of the node itself, so the two cannot disagree on it.
"""

from __future__ import annotations

import dataclasses
import inspect
import types
from collections.abc import Callable
from typing import Any

from ._issues import MISSING, _Invalid
from ._nodes import (
    SHADOW,
    AnyNode,
    BoolNode,
    DataclassNode,
    DictNode,
    FloatNode,
    IntNode,
    ModelNode,
    Node,
    NoneNode,
    OptionalNode,
    RefNode,
    SequenceNode,
    StrNode,
    TypedDictNode,
)

Fits = Callable[[Any], bool]

#: Nodes that return every instance of exactly this type unchanged.
_LEAVES: dict[type, type] = {
    StrNode: str,
    IntNode: int,
    BoolNode: bool,
    FloatNode: float,
    NoneNode: type(None),
}


def compile_fits(node: Node) -> Fits:
    """A function that is ``True`` only for values ``node.validate`` accepts."""
    return _Compiler().fits(node)


def _anything(value: Any) -> bool:
    return True


def _ask(node: Node) -> Fits:
    validate = node.validate

    def fits(value: Any) -> bool:
        token = SHADOW.set(True)
        try:
            validate(value)
        except _Invalid:
            return False
        finally:
            SHADOW.reset(token)
        return True

    return fits


class _Compiler:
    def __init__(self) -> None:
        self._known: dict[int, Fits] = {}

    def fits(self, node: Node) -> Fits:
        known = self._known.get(id(node))
        if known is not None:
            return known
        slot: list[Fits] = []
        self._known[id(node)] = lambda value: slot[0](value)  # a recursive type refers to itself
        built = self._build(node)
        slot.append(built)
        self._known[id(node)] = built
        return built

    def _split(self, node: Node) -> tuple[type | None, Fits]:
        """``(exact type that passes, check for other values)``: the usual leaf costs no call."""
        kind = type(node)
        if kind in _LEAVES:
            return _LEAVES[kind], _ask(node)  # ``"5"`` or ``5`` for a ``float``
        if isinstance(node, OptionalNode) and kind is OptionalNode:
            leaf, other = self._split(node.inner)
            return leaf, lambda value: value is None or other(value)
        return None, self.fits(node)

    def _build(self, node: Node) -> Fits:
        kind = type(node)
        if kind is AnyNode:
            return _anything
        if isinstance(node, RefNode):
            return self.fits(node._node())
        if kind in _LEAVES or kind is OptionalNode:
            leaf, other = self._split(node)
            return lambda value: type(value) is leaf or other(value)
        if isinstance(node, SequenceNode) and node.container in (list, tuple):
            return self._sequence(node)
        if isinstance(node, DictNode):
            return self._dict(node)
        if kind is TypedDictNode or (kind is DataclassNode and _constructor_cannot_fail(node.cls)):  # type: ignore[attr-defined]
            return self._model(node)  # type: ignore[arg-type]
        return _ask(node)

    def _all(self, node: Node) -> Fits:
        """Whether every value of an iterable passes."""
        leaf, other = self._split(node)
        if other is _anything:
            return _anything
        only = {leaf}

        def every(values: Any) -> bool:
            if leaf is not None and only.issuperset(map(type, values)):
                return True
            for value in values:
                if type(value) is not leaf and not other(value):
                    return False
            return True

        return every

    def _sequence(self, node: SequenceNode) -> Fits:
        every = self._all(node.item)
        return lambda value: type(value) is list and every(value)

    def _dict(self, node: DictNode) -> Fits:
        keys, values = self._all(node.key), self._all(node.value)
        return lambda value: type(value) is dict and keys(value) and values(value.values())

    def _model(self, node: ModelNode) -> Fits:
        plan = tuple(
            (field.wire, *self._split(field.node), _may_be_absent(node, field)) for field in node.fields
        )
        known = node._known if node.forbid else None

        def fits(value: Any) -> bool:
            if type(value) is not dict:
                return False
            get = value.get
            for wire, leaf, other, optional in plan:
                raw = get(wire, MISSING)
                if type(raw) is leaf:
                    continue
                if raw is MISSING:
                    if not optional:
                        return False
                elif not other(raw):
                    return False
            return known is None or known.issuperset(value)

        return fits


def _may_be_absent(node: ModelNode, field: Any) -> bool:
    if field.required:
        return False
    if isinstance(node, DataclassNode):
        for declared in dataclasses.fields(node.cls):
            if declared.name == field.name:
                return _cannot_raise(declared.default_factory)
    return True


def _cannot_raise(default_factory: Any) -> bool:
    return default_factory is dataclasses.MISSING or default_factory in (list, dict, set, frozenset, tuple)


def _constructor_cannot_fail(cls: Any) -> bool:
    """Whether calling a dataclass with its fields runs generated code only (no ``__post_init__``, no setters)."""
    own = cls.__dict__
    params = own.get("__dataclass_params__")
    if params is None or not params.init or "__init__" not in own or hasattr(cls, "__post_init__"):
        return False
    if cls.__new__ is not object.__new__ or type(cls).__call__ is not type.__call__:
        return False
    if getattr(cls, "__abstractmethods__", None):
        return False
    if not params.frozen and cls.__setattr__ is not object.__setattr__:
        return False
    if getattr(getattr(own["__init__"], "__code__", None), "co_filename", None) != "<string>":
        return False  # not the ``__init__`` that ``@dataclass`` generated: replaced or wrapped
    for field in dataclasses.fields(cls):
        if not field.init and not _cannot_raise(field.default_factory):
            return False
        attribute = inspect.getattr_static(cls, field.name, None)
        if hasattr(type(attribute), "__set__") and not isinstance(attribute, types.MemberDescriptorType):
            return False
    return True


__all__ = ["Fits", "compile_fits"]

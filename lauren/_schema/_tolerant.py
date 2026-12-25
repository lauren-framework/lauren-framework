"""Validators for types the compiler refuses, to find the invalid models in them. (private)

``ValidationPolicy(stdlib_models="warn")`` starts an app although a body has a type lauren cannot validate, such as
``deque[Model]``, ``Page[Model]`` for a generic dataclass, or a dataclass with one unsupported field. The handler gets
the value the pre-engine code made of it. Models of Pydantic and msgspec are still validated by their library, so
:class:`TolerantCompiler` builds a validator that is only good for refusing (:mod:`lauren._schema._model_parts`). Its
results are never used:

* containers of :mod:`collections` and :mod:`collections.abc` are read as a list or dict;
* the type arguments of generic classes are filled in;
* any other type is judged by Pydantic where that can build a validator for it, and else accepts every value;
* a dataclass is not constructed, since its ``__post_init__`` could meet values nobody converted.
"""

from __future__ import annotations

import collections
import collections.abc
import dataclasses
import inspect
from collections.abc import Callable
from typing import Any, Generic, Protocol, TypeVar, get_args, get_origin

from ._backends import MsgspecStructNode, PydanticAdapterNode, translate_pydantic
from ._compiler import STRING, TypeCompiler
from ._issues import _Invalid
from ._nodes import AnyNode, DataclassNode, Node

_LISTS = (
    collections.deque,
    collections.abc.Iterable,
    collections.abc.Iterator,
    collections.abc.Reversible,
    collections.abc.Container,
    collections.abc.Collection,
)
_DICTS = (collections.OrderedDict, collections.defaultdict)

#: How many generic classes may stand in each other. ``class Node(Generic[T]): next: Node[list[T]]`` never ends.
_MAX_GENERICS = 10


class UnknownNode(Node):
    """A type lauren does not know: Pydantic judges it if it can, otherwise every value passes."""

    __slots__ = ("tp", "_validate")
    KIND = "unknown"

    def __init__(self, tp: Any) -> None:
        super().__init__()
        self.tp = tp
        self._validate: Callable[[Any], Any] | None = None

    def validate(self, value: Any) -> Any:
        if self._validate is None:
            self._validate = _pydantic_validator(self.tp)
        return self._validate(value)

    @property
    def label(self) -> str:
        return getattr(self.tp, "__name__", None) or str(self.tp)


def _pydantic_validator(tp: Any) -> Callable[[Any], Any]:
    from ..streaming import _pydantic_available

    if not _pydantic_available():
        return lambda value: value
    import pydantic

    try:
        adapter: pydantic.TypeAdapter[Any] = pydantic.TypeAdapter(tp)
    except Exception:  # noqa: BLE001 - Pydantic does not know the type either
        return lambda value: value

    def validate(value: Any) -> Any:
        try:
            return adapter.validate_python(value)
        except pydantic.ValidationError as exc:
            raise _Invalid(translate_pydantic(exc)) from None

    return validate


class _FieldsNode(DataclassNode):
    """Validates the fields of a dataclass and leaves it at that."""

    __slots__ = ()

    def validate(self, value: Any) -> Any:
        return value if isinstance(value, self.cls) else self._collect(value)


class TolerantCompiler(TypeCompiler):
    """Compiles every type. Use one per annotation: the nodes depend on where a type stands."""

    _dataclass_node = _FieldsNode
    _generics = 0

    def _build(self, tp: Any, flavor: int) -> Node:
        try:
            return self._build_known(tp, flavor)
        except Exception:  # noqa: BLE001 - whatever is wrong with the type, startup has reported it
            return UnknownNode(tp)

    def _build_known(self, tp: Any, flavor: int) -> Node:
        origin, args = get_origin(tp) or tp, get_args(tp)
        if origin in _LISTS:
            return self.node(list[args[0]] if args else list, flavor)  # type: ignore[valid-type]
        if origin in _DICTS:
            return self.node(dict[args[0], args[1]] if args else dict, flavor)  # type: ignore[valid-type]
        if isinstance(tp, TypeVar):
            return AnyNode() if tp.__bound__ is None else self.node(tp.__bound__, flavor)
        if args and type(origin).__name__ == "TypeAliasType":
            return self._nested(lambda: self.node(_fill(origin.__value__, _bind(origin, args)), flavor))
        if args and isinstance(origin, type) and getattr(origin, "__parameters__", ()):
            return self._nested(lambda: self._build_generic(tp, origin, flavor))
        return super()._build(tp, flavor)

    def _nested(self, build: Callable[[], Node]) -> Node:
        if self._generics >= _MAX_GENERICS:
            raise RecursionError
        self._generics += 1
        try:
            return build()
        finally:
            self._generics -= 1

    def _build_generic(self, tp: Any, origin: type, flavor: int) -> Node:
        from .._validation import is_dataclass, is_msgspec_struct, is_typeddict

        if is_msgspec_struct(origin):
            return MsgspecStructNode(tp, strict=flavor != STRING)
        if hasattr(origin, "__pydantic_validator__"):
            return PydanticAdapterNode(tp)
        if is_dataclass(origin):
            return self._build_model(origin, flavor, "dataclass", tp)
        if is_typeddict(origin):
            return self._build_model(origin, flavor, "typeddict", tp)
        if issubclass(origin, tuple) and hasattr(origin, "_fields"):
            return self._build_model(origin, flavor, "namedtuple", tp)
        return super()._build(tp, flavor)

    def _hints(self, cls: type, tp: Any) -> dict[str, Any]:
        from .._validation import is_typeddict

        found = super()._hints(cls, tp)
        # An annotation that cannot be resolved must not keep the other fields from being checked.
        hints = {name: Any for name in getattr(cls, "__dataclass_fields__", ())} | found
        bound = _bindings(cls, get_args(tp))
        if is_typeddict(cls):  # its annotations contain those of its bases
            owners = list(reversed(bound))
        else:
            owners = [c for c in cls.__mro__ if c in bound]
        annotated = [(owner, _annotated(owner)) for owner in owners]
        for name, hint in hints.items():
            owner = next((owner for owner, names in annotated if name in names), None)
            if owner is not None:
                hints[name] = _fill(hint, bound[owner])
        return hints


def _annotated(cls: type) -> Any:
    try:
        return inspect.get_annotations(cls)
    except Exception:  # noqa: BLE001 - Python 3.14 evaluates the annotations here
        return ()


def _bind(generic: Any, args: tuple[Any, ...]) -> dict[Any, Any]:
    params: Any = getattr(generic, "__parameters__", None) or getattr(generic, "__type_params__", ())
    if args and (len(params) != len(args) or not all(isinstance(p, TypeVar) for p in params)):
        raise TypeError("only plain type variables can be filled in")
    return dict(zip(params, args))


def _bindings(cls: type, args: tuple[Any, ...]) -> dict[type, dict[Any, Any]]:
    """What the type variables of ``cls`` and of its bases stand for in ``cls[args]``."""
    bound: dict[type, dict[Any, Any]] = {cls: _bind(cls, args)}
    todo = [cls]
    while todo:
        owner = todo.pop(0)
        for base in vars(owner).get("__orig_bases__", owner.__bases__):
            origin = get_origin(base) or base
            if origin in (Generic, Protocol) or not isinstance(origin, type) or origin in bound:
                continue
            bound[origin] = _bind(origin, tuple(_fill(arg, bound[owner]) for arg in get_args(base)))
            todo.append(origin)
    return bound


def _fill(tp: Any, values: dict[Any, Any]) -> Any:
    """``tp`` with its type variables replaced."""
    if isinstance(tp, TypeVar):
        return values.get(tp, tp)
    if isinstance(tp, dataclasses.InitVar):
        return dataclasses.InitVar(_fill(tp.type, values))
    params = getattr(tp, "__parameters__", ()) if get_origin(tp) is not None else ()
    if not any(param in values for param in params):
        return tp
    return tp[tuple(values.get(param, param) for param in params)]


__all__ = ["TolerantCompiler", "UnknownNode"]

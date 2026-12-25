"""Does a type hold a Pydantic model or ``msgspec.Struct``? (private)

``ValidationPolicy(stdlib_models="warn")`` is for stdlib types. A body with a model anywhere in its type
(``list[Model]``, ``Model | None``, a field of a dataclass) is validated and converted, like a body that is the model
itself. Unlike ``"enforce"``, it also takes the scalars Pydantic accepts (:mod:`lauren._schema._lenient`).
"""

from __future__ import annotations

from operator import attrgetter
from typing import Any

from ._backends import MsgspecStructNode, PydanticAdapterNode, PydanticModelNode
from ._nodes import (
    ConstrainedNode,
    DictNode,
    DiscriminatedNode,
    ModelNode,
    Node,
    OptionalNode,
    RefNode,
    SequenceNode,
    TupleNode,
    UnionNode,
)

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


__all__ = ["holds_model"]

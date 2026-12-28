"""Internal typing utilities — private to :mod:`lauren`.

This sub-package concentrates every piece of type-hint introspection the
framework performs at startup. It exists so that every other module of
lauren speaks a single, well-tested dialect of
``typing.get_type_hints`` — one that can actually deal with

* PEP 563 / ``from __future__ import annotations`` stringified hints,
* :class:`typing.ForwardRef` instances (e.g. ``"UserRepo"``) that refer to
  names defined in a different module, a function body, a class body, or
  in ``if TYPE_CHECKING`` blocks,
* recursive / self-referential annotations (``"Node"`` inside
  ``class Node``),
* names living behind ``TYPE_CHECKING`` imports that were already
  imported eagerly at runtime by other lauren modules.

The public surface is intentionally tiny — only
:func:`resolve_type_hints`, :func:`resolve_class_annotation` and
:func:`resolve_forwardref` are re-exported.
See :mod:`lauren._typing.forwardref` for the heavy lifting.
"""

from __future__ import annotations

import sys
import typing
from collections.abc import Container
from typing import Any

from .forwardref import (
    ForwardRefError,
    ResolutionStrategy,
    resolve_class_annotation,
    resolve_forwardref,
    resolve_type_hints,
)


def is_read_only(origin: Any) -> bool:
    """Whether ``origin`` is ``ReadOnly``: that of ``typing`` (Python 3.13) or of ``typing_extensions``."""
    if origin is None:
        return False
    if origin is getattr(typing, "ReadOnly", None):
        return True
    # Nobody can have used typing_extensions without importing it.
    return origin is getattr(sys.modules.get("typing_extensions"), "ReadOnly", None)


def is_one_of(tp: Any, types: Container[Any]) -> bool:
    """``tp in types`` for any annotation; ``list[Annotated[int, {"unit": "ms"}]]`` has no hash for a set to use."""
    try:
        return tp in types
    except TypeError:
        return False


def is_typed_dict_qualifier(origin: Any) -> bool:
    """Whether ``origin`` is ``Required``, ``NotRequired`` or ``ReadOnly``."""
    if origin is None:  # most annotations, looked at for every field at startup
        return False
    return origin is typing.Required or origin is typing.NotRequired or is_read_only(origin)


__all__ = [
    "ForwardRefError",
    "ResolutionStrategy",
    "is_one_of",
    "is_read_only",
    "is_typed_dict_qualifier",
    "resolve_class_annotation",
    "resolve_forwardref",
    "resolve_type_hints",
]

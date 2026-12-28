"""Unit tests for reading one annotation of a class (``resolve_class_annotation``), and for strings that are no names."""

import dataclasses
import typing
from typing import Annotated, Optional

from lauren._typing import resolve_class_annotation, resolve_type_hints

# ---------------------------------------------------------------------------
# Strings that are no names
# ---------------------------------------------------------------------------


def test_literal_values_are_not_names() -> None:
    """One name that cannot be resolved must not change the ``Literal`` fields next to it."""

    class Model:
        kind: "typing.Literal['id', 'missing']"
        other: "NotDefined"  # noqa: F821

    assert resolve_type_hints(Model)["kind"] == typing.Literal["id", "missing"]


def test_strings_in_annotated_metadata_are_not_names() -> None:
    class Model:
        kind: "Annotated[Optional['int'], 'id', 'missing']"
        other: "NotDefined"  # noqa: F821

    assert resolve_type_hints(Model)["kind"] == Annotated[Optional[int], "id", "missing"]


# ---------------------------------------------------------------------------
# resolve_class_annotation
# ---------------------------------------------------------------------------


def test_class_annotation_evaluates_only_the_field_asked_for() -> None:
    evaluated = []

    class Probe:
        def __class_getitem__(cls, item: object) -> type:
            evaluated.append(item)
            return int

    class Model:
        kind: "typing.Literal['a']"
        other: "Probe[1]"

    assert resolve_class_annotation(Model, "kind") == typing.Literal["a"]
    assert resolve_class_annotation(Model, "missing") is None
    assert evaluated == []


def test_class_annotation_of_classes_made_in_functions() -> None:
    tag = typing.Literal["a"]

    class Model:
        kind: tag  # type: ignore[valid-type]

    class Child(Model):
        name: str

    made = dataclasses.make_dataclass("made", [("kind", tag)])
    typed = typing.TypedDict("typed", {"kind": typing.Required[tag]})  # type: ignore[misc]
    for cls in (Model, Child, made, typed):
        assert resolve_class_annotation(cls, "kind") == tag

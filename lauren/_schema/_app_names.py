"""Asks Pydantic for a schema from a module without names of its own. (private)

Before 2.10, Pydantic looks up the names in annotations where ``TypeAdapter`` is called, before it looks in the module of
the class. ``child: Node | Leaf`` in an app would get the ``Node`` of lauren in a module that has one.
"""


def core_schema_of(_tp):  # type: ignore[no-untyped-def]
    """Pydantic's core schema for a type."""
    from pydantic import TypeAdapter as _TypeAdapter

    return _TypeAdapter(_tp).core_schema

"""Pydantic names for test modules in which only some tests need Pydantic.

Without Pydantic they are placeholders: the module can be imported, and the tests that need the real ones are skipped by
``@pytest.mark.pydantic``. A module that is about Pydantic starts with ``pytest.importorskip("pydantic")`` instead.
"""

from __future__ import annotations

from typing import Any

try:
    from pydantic import BaseModel, Field
except ImportError:

    class BaseModel:  # type: ignore[no-redef]
        """Not a model."""

    def Field(*args: Any, **kwargs: Any) -> Any:  # type: ignore[no-redef]
        return None


__all__ = ["BaseModel", "Field"]

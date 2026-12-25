"""The base class of page values (private).

The dispatcher tests every handler result against it, so it is the one piece of pagination
every app loads; it depends on nothing.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, ClassVar

if TYPE_CHECKING:
    from ..types import Response
    from ._config import ResolvedPagination


class PageResponse:
    """Private base of the values the dispatcher renders as a page response."""

    __slots__ = ()

    #: Suffix of the OpenAPI component name (``UserOut`` + suffix).
    _schema_suffix: ClassVar[str] = "Page"

    @classmethod
    def __lauren_schema_name__(cls, args: tuple[Any, ...]) -> str:
        """Deterministic OpenAPI component name for ``cls[*args]`` (``UserOutPage``)."""
        from ._page import schema_name

        return schema_name(args[0] if args else None, cls._schema_suffix)

    def _lauren_response(self, encoder: Any, defaults: ResolvedPagination | None) -> Response:
        from ._page import render  # already loaded: it defines every subclass

        return render(self, encoder, defaults)


__all__ = ["PageResponse"]

"""Private pagination runtime.

Public symbols are re-exported through :mod:`lauren.pagination` (and the
top-level ``lauren`` namespace). Layout:

* ``_base`` — :class:`PageResponse`, all an app without pagination loads;
* ``_config`` — :class:`PaginationConfig` and its startup resolution;
* ``_params`` — the per-request paging values and their compiled plans
  (the ``"pagination"`` extraction source);
* ``_cursor`` — the signed, versioned cursor codec (shared signer:
  :mod:`lauren._signing`);
* ``_links`` — request snapshots and RFC 8288 link URLs;
* ``_page`` — ``Page[T]`` / ``CursorPage[T]``, the row helpers and rendering;
* ``_openapi`` — the OpenAPI contribution (parameters, page components).
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

from ._base import PageResponse

if TYPE_CHECKING:
    from ._config import PaginationConfig, ResolvedPagination, resolve_app
    from ._page import CursorPage, Page, paginate_sequence
    from ._params import (
        CursorPagination,
        OffsetPagination,
        PageNumberPagination,
        PaginationPlan,
        build_plan,
        is_paging_annotation,
    )

__all__ = [
    "CursorPage",
    "CursorPagination",
    "OffsetPagination",
    "Page",
    "PageNumberPagination",
    "PageResponse",
    "PaginationConfig",
    "PaginationPlan",
    "ResolvedPagination",
    "build_plan",
    "is_paging_annotation",
    "paginate_sequence",
    "resolve_app",
]

#: Public name -> submodule that defines it, for apps that do paginate.
_LAZY: dict[str, str] = {
    "CursorPage": "_page",
    "CursorPagination": "_params",
    "OffsetPagination": "_params",
    "Page": "_page",
    "PageNumberPagination": "_params",
    "PaginationConfig": "_config",
    "PaginationPlan": "_params",
    "ResolvedPagination": "_config",
    "build_plan": "_params",
    "is_paging_annotation": "_params",
    "paginate_sequence": "_page",
    "resolve_app": "_config",
}


def __getattr__(name: str) -> Any:
    submodule = _LAZY.get(name)
    if submodule is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(importlib.import_module(f"{__name__}.{submodule}"), name)
    globals()[name] = value
    return value

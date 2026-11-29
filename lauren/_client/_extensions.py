"""``x-lauren-*`` OpenAPI vendor extensions for generators (private; public as ``lauren.client.lauren_extensions``)."""

from __future__ import annotations

import re
from typing import Any

from ..openapi import OpenAPIContext

__all__ = ["lauren_extensions"]

_PLACEHOLDER = re.compile(r"\{\*?([^}:]+)(?::[^}]*)?\}")


def lauren_extensions(document: dict[str, Any], context: OpenAPIContext) -> None:
    """An OpenAPI transformer that tags every operation for client generators.

    Adds ``x-lauren-route-name`` (the F10 route name, when the route has one) and
    ``x-lauren-controller`` (the controller class name; imperative ``Lauren`` routes
    carry none) to each operation. Error responses already carry ``x-lauren-error-codes``
    (from ``@raises``) and streaming operations ``x-streaming``. Other tools ignore
    ``x-`` keys; ``lauren.client.generate_python_client`` reads them::

        OpenAPIConfig(transformers=[lauren_extensions])
    """
    paths = document.get("paths", {})
    for info in context.routes:
        template = _PLACEHOLDER.sub(lambda m: "{" + m.group(1) + "}", info.path_template)
        operation = paths.get(template, {}).get(info.method.lower())
        if not isinstance(operation, dict):
            continue
        if info.name:
            operation["x-lauren-route-name"] = info.name
        controller = info.controller
        if controller is not None and not controller.__name__.startswith("_"):
            operation["x-lauren-controller"] = controller.__name__

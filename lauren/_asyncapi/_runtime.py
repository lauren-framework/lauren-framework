"""Per-app AsyncAPI configuration binding and the cached document."""

from __future__ import annotations

import copy
import threading
from typing import Any

from .._openapi._runtime import _CachedDocument, cached_document_response, encode_document
from ..asyncapi import AsyncAPIConfig
from ..exceptions import OpenAPISchemaError
from ..types import Request, Response


def resolve_asyncapi(
    config: AsyncAPIConfig | None, *, url: str | None, docs_url: str | None
) -> AsyncAPIConfig:
    """Combine ``asyncapi=`` with the ``asyncapi_url=`` / ``asyncapi_docs_url=`` shortcuts.

    The shortcuts build a config with those paths (``asyncapi_docs_url`` alone
    serves the document at ``/asyncapi.json``); mixing them with an explicit
    config is ambiguous and rejected.
    """
    supplied = [
        name for name, value in (("asyncapi_url", url), ("asyncapi_docs_url", docs_url)) if value is not None
    ]
    if config is not None:
        if not isinstance(config, AsyncAPIConfig):
            raise OpenAPISchemaError("asyncapi= expects AsyncAPIConfig", detail={"reason": "invalid_config"})
        if supplied:
            raise OpenAPISchemaError(
                "Pass asyncapi= or asyncapi_url= / asyncapi_docs_url=, not both.",
                detail={"reason": "conflicting_config", "options": supplied},
            )
        return config
    if not supplied:
        return AsyncAPIConfig(url=None, docs_url=None)
    return AsyncAPIConfig(url=url or "/asyncapi.json", docs_url=docs_url)


def bind_asyncapi(app: Any, config: AsyncAPIConfig) -> None:
    """Install a cache owned by one app; eagerly build only when a document is served."""
    app._asyncapi_config = config
    app._asyncapi_cached = None
    app._asyncapi_issues = ()
    app._asyncapi_lock = threading.RLock()
    if config.build == "startup" or (config.build is None and (config.url or config.docs_url)):
        _cached(app)


def _cached(app: Any) -> _CachedDocument:
    from ._builder import generate_asyncapi

    with app._asyncapi_lock:
        if app._asyncapi_cached is None:
            document = generate_asyncapi(app, config=app._asyncapi_config)
            app._asyncapi_cached = encode_document(document, kind="AsyncAPI")
        cached: _CachedDocument = app._asyncapi_cached
        return cached


def asyncapi_document(app: Any) -> dict[str, Any]:
    """Return a deep copy, never the mutable document behind the served bytes."""
    return copy.deepcopy(_cached(app).document)


def asyncapi_response(app: Any, request: Request) -> Response:
    """Serve the pre-encoded document with its ``ETag`` (``304`` on a matching ``If-None-Match``)."""
    return cached_document_response(_cached(app), request)

"""Per-app OpenAPI configuration normalization and document caches."""

from __future__ import annotations

import copy
import hashlib
import json
import threading
from dataclasses import dataclass
from typing import Any

from ..exceptions import OpenAPISchemaError
from ..openapi import DocsUI, OpenAPIConfig
from ..types import Request, Response


class _Unset:
    def __repr__(self) -> str:
        return "None"


UNSET = _Unset()


@dataclass(frozen=True)
class _CachedDocument:
    document: dict[str, Any]
    body: bytes
    etag: str


def resolve_openapi(config: Any, legacy: dict[str, Any]) -> OpenAPIConfig:
    """Keep legacy factory kwargs while rejecting ambiguous mixed configuration."""
    supplied = [name for name, value in legacy.items() if value is not UNSET]
    if config is not None:
        if not isinstance(config, OpenAPIConfig):
            raise OpenAPISchemaError("openapi= expects OpenAPIConfig", detail={"reason": "invalid_config"})
        if supplied:
            raise OpenAPISchemaError(
                "Pass openapi= or legacy OpenAPI kwargs, not both.",
                detail={"reason": "conflicting_config", "options": supplied},
            )
        return config
    values = {name: None if value is UNSET else value for name, value in legacy.items()}
    ui = []
    if values["docs_url"]:
        ui.append(DocsUI("swagger", path=values["docs_url"]))
    if values["redoc_url"]:
        ui.append(DocsUI("redoc", path=values["redoc_url"]))
    url = values["openapi_url"] or ("/openapi.json" if ui else None)
    return OpenAPIConfig(
        info=values["openapi_info"],
        servers=values["openapi_servers"] or (),
        security_schemes=values["openapi_security_schemes"],
        url=url,
        ui=ui,
    )


def bind_openapi(app: Any, config: OpenAPIConfig) -> None:
    """Install a cache owned by one app; eagerly build only when configured."""
    app._openapi_config = config
    app._openapi_documents = None
    app._openapi_document = None
    app._openapi_issues = ()
    app._openapi_lock = threading.RLock()
    if config.build == "startup" or (config.build is None and (config.url or config.ui or config.documents)):
        _documents(app)


def _documents(app: Any) -> dict[str | None, _CachedDocument]:
    from .._asgi._openapi import generate_openapi

    with app._openapi_lock:
        if app._openapi_documents is not None:
            return app._openapi_documents
        config = app._openapi_config
        docs: dict[str | None, _CachedDocument] = {}
        for spec in (None, *config.documents):
            document = generate_openapi(app, config=config, document=spec)
            docs[config.url if spec is None else spec.url] = encode_document(document, kind="OpenAPI")
        app._openapi_documents = docs
        app._openapi_document = docs[config.url].document
        return docs


def openapi_document(app: Any, document: str | None = None) -> dict[str, Any]:
    """Return a deep copy, never the mutable document behind served bytes."""
    config = app._openapi_config
    key = config.url if document is None else document
    return copy.deepcopy(_documents(app)[key].document)


def openapi_response(app: Any, request: Request, document: str) -> Response:
    """Serve pre-encoded bytes and perform weak conditional GET comparison."""
    return cached_document_response(_documents(app)[document], request)


def encode_document(document: dict[str, Any], *, kind: str) -> _CachedDocument:
    """Encode a built document once: compact UTF-8 JSON plus its strong ``ETag``.

    ``kind`` names the contract in the :class:`OpenAPISchemaError` raised for a
    value JSON cannot carry (``"OpenAPI"``, ``"AsyncAPI"``).
    """
    try:
        body = json.dumps(document, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode(
            "utf-8"
        )
    except (TypeError, ValueError) as exc:
        raise OpenAPISchemaError(
            f"{kind} document is not JSON serializable: {exc}",
            detail={"reason": "invalid_document"},
        ) from exc
    return _CachedDocument(document, body, '"' + hashlib.sha256(body).hexdigest() + '"')


def cached_document_response(cached: _CachedDocument, request: Request) -> Response:
    """Answer a GET from a cached document: ``304`` when the client's ``If-None-Match`` matches."""
    supplied = request.headers.get("if-none-match", "")
    tags = {value.strip().removeprefix("W/") for value in supplied.split(",")}
    response = (
        Response(b"", status=304)
        if "*" in tags or cached.etag in tags
        else Response(
            cached.body,
            media_type="application/json",
        )
    )
    return response.with_header("etag", cached.etag).with_header("cache-control", "no-cache")

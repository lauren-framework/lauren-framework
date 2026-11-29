"""The AsyncAPI document and its documentation page as per-app synthetic routes.

The page follows the OpenAPI docs pages' CSP-safe shape: no inline script or
style, the bundle loaded from an external URL and the layout stylesheet served
by a route of its own. The AsyncAPI web component reads the document URL from
an element attribute, so no bootstrap script is needed.
"""

from __future__ import annotations

from collections.abc import Callable
from html import escape
from typing import Any

from .._openapi._routes import install_synthetic_routes
from .._openapi._ui import _validate_url
from ..asyncapi import AsyncAPIConfig
from ..exceptions import OpenAPISchemaError
from ..types import Request, Response
from ._runtime import asyncapi_response

_LAYOUT_CSS = "html,body{margin:0;padding:0;}\nasyncapi-component{display:block;min-height:100vh;}\n"


def asyncapi_docs_html(
    *, document_url: str, css_url: str | None, layout_css_url: str, js_url: str, title: str
) -> str:
    """Render the AsyncAPI docs page: a web component element plus external scripts and styles only."""
    for name, value in (
        ("document_url", document_url),
        ("layout_css_url", layout_css_url),
        ("js_url", js_url),
    ):
        _validate_url(value, name)
    css_attribute = ""
    if css_url:
        css_attribute = f' cssImportPath="{escape(_validate_url(css_url, "css_url"), quote=True)}"'
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>{escape(title)}</title>
  <link rel="stylesheet" href="{escape(layout_css_url, quote=True)}" />
</head>
<body data-docs-ui="asyncapi" data-asyncapi-url="{escape(document_url, quote=True)}">
  <asyncapi-component schemaUrl="{escape(document_url, quote=True)}"{css_attribute}></asyncapi-component>
  <script id="docs-ui-bundle" src="{escape(js_url, quote=True)}" defer></script>
</body>
</html>
"""


def register_asyncapi_routes(
    router: Any, handlers: dict[Any, Any], config: AsyncAPIConfig
) -> tuple[type | None, Callable[[Any], None]]:
    """Mount the document (``config.url``) and docs page (``config.docs_url``) routes.

    Returns the synthetic controller class to register with DI (``None`` when
    neither is enabled) and a ``bind(app)`` callback that points the routes at
    the finished app.
    """
    binding: dict[str, Any] = {}
    names: dict[str, str] = {}
    definitions: list[tuple[str, Any]] = []

    def add(path: str, function: Any) -> None:
        if path in names:
            raise OpenAPISchemaError(
                "AsyncAPI routes overlap", detail={"reason": "duplicate_document_url", "path": path}
            )
        names[path] = f"_lauren.asyncapi.route{len(names)}"
        definitions.append((path, function))

    if config.url is not None:

        async def document(self: Any, request: Request) -> Response:
            return asyncapi_response(binding["app"], request)

        add(config.url, document)

    if config.docs_url is not None and config.url is not None:
        docs_url, document_path = config.docs_url, config.url
        style_path = docs_url.rstrip("/") + "/style.css"
        js_url = config.assets.js_url("asyncapi")
        css_url = config.assets.css_url("asyncapi")
        _validate_url(js_url, "js_url")
        title = str((config.info or {}).get("title", "API")) + " — AsyncAPI"

        async def page(self: Any, request: Request) -> Response:
            html = asyncapi_docs_html(
                document_url=request.url_path_for(names[document_path]),
                css_url=css_url,
                layout_css_url=request.url_path_for(names[style_path]),
                js_url=js_url,
                title=title,
            )
            return Response(html.encode(), media_type="text/html; charset=utf-8")

        async def stylesheet(self: Any, request: Request) -> Response:
            return Response(_LAYOUT_CSS.encode(), media_type="text/css; charset=utf-8")

        add(docs_url, page)
        add(style_path, stylesheet)

    def bind(app: Any) -> None:
        binding["app"] = app

    return install_synthetic_routes(router, handlers, definitions, names), bind

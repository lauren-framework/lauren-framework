"""Per-app synthetic document, bootstrap and vendored-asset routes."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from .._di import INJECTABLE_META, InjectableMeta
from ..decorators import CONTROLLER_META, ControllerMeta, RouteMeta
from ..exceptions import OpenAPISchemaError
from ..extractors import Extraction
from ..openapi import OpenAPIConfig
from ..types import Request, Response, Scope
from ._runtime import openapi_response


def register_docs_routes(
    router: Any,
    handlers: dict[Any, Any],
    config: OpenAPIConfig,
    version_pages: Mapping[str, Mapping[str, str]] | None = None,
) -> tuple[type | None, Callable[[Any], None]]:
    """Register the document and docs-UI routes.

    ``version_pages`` maps a UI's path to its version selector (version → page path).
    """
    from .._asgi._docs import (
        docs_init_js,
        docs_ui_css,
        docs_ui_html,
        oauth2_redirect_html,
        oauth2_redirect_js,
    )

    binding: dict[str, Any] = {}
    names: dict[str, str] = {}
    definitions: list[tuple[str, Any]] = []
    urls = ([config.url] if config.url is not None else []) + [document.url for document in config.documents]
    config.assets.validate_for([ui.kind for ui in config.ui])

    def add(path: str, function: Any) -> None:
        if path in names:
            raise OpenAPISchemaError(
                "documentation routes overlap", detail={"reason": "duplicate_document_url", "path": path}
            )
        names[path] = f"_lauren.docs.route{len(names)}"
        definitions.append((path, function))

    def doc_handler(url: str) -> Any:
        async def document(self: Any, request: Request) -> Response:
            return openapi_response(binding["app"], request, url)

        return document

    for url in urls:
        add(url, doc_handler(url))

    asset_name = ""
    assets = config.assets
    if assets.kind == "self_hosted":
        from .._staticfiles import _Options, _serve_file

        assert assets.directory is not None and assets.prefix is not None
        directory, prefix = assets.directory, assets.prefix
        served = _Options(base=Path(directory).resolve(), dotfiles="deny", index=None)

        async def asset(self: Any, request: Request) -> Response:
            return await _serve_file(served, request.path_params["asset_path"], request)

        asset_path = prefix.rstrip("/") + "/{asset_path:path}"
        add(asset_path, asset)
        asset_name = names[asset_path]

    def asset_url(request: Request, url: str) -> str:
        if asset_name and assets.prefix is not None and url.startswith(assets.prefix.rstrip("/") + "/"):
            relative = url[len(assets.prefix.rstrip("/")) + 1 :]
            return request.url_path_for(asset_name, asset_path=relative)
        return url

    def ui_handlers(ui: Any, document: str) -> None:
        base = ui.path.rstrip("/")
        init_path, css_path = base + "/init.js", base + "/style.css"
        oauth_path, oauth_script = base + "/oauth2-redirect.html", base + "/oauth2-redirect.js"
        title = str((config.info or {}).get("title", "API")) + f" — {ui.kind}"
        pages = (version_pages or {}).get(ui.path, {})

        async def page(self: Any, request: Request) -> Response:
            oauth = request.url_path_for(names[oauth_path]) if ui.oauth2_redirect else None
            html = docs_ui_html(
                ui.kind,
                openapi_url=request.url_path_for(names[document]),
                init_url=request.url_path_for(names[init_path]),
                title=title,
                assets=assets,
                options=ui.options,
                oauth2_redirect_url=oauth,
                css_url=request.url_path_for(names[css_path]),
                asset_url=lambda url: asset_url(request, url),
                versions=[
                    (version, request.url_path_for(names[path]), path == ui.path)
                    for version, path in pages.items()
                ],
            )
            return Response(html.encode(), media_type="text/html; charset=utf-8")

        async def initialize(self: Any, request: Request) -> Response:
            oauth = request.url_path_for(names[oauth_path]) if ui.oauth2_redirect else None
            script = docs_init_js(
                ui.kind,
                openapi_url=request.url_path_for(names[document]),
                options=ui.options,
                oauth2_redirect_url=oauth,
            )
            return Response(script.encode(), media_type="text/javascript; charset=utf-8")

        async def stylesheet(self: Any, request: Request) -> Response:
            return Response(docs_ui_css().encode(), media_type="text/css; charset=utf-8")

        add(ui.path, page)
        add(init_path, initialize)
        add(css_path, stylesheet)
        if ui.oauth2_redirect:

            async def oauth_page(self: Any, request: Request) -> Response:
                html = oauth2_redirect_html(init_url=request.url_path_for(names[oauth_script]))
                return Response(html.encode(), media_type="text/html; charset=utf-8")

            async def oauth_js(self: Any, request: Request) -> Response:
                return Response(oauth2_redirect_js().encode(), media_type="text/javascript; charset=utf-8")

            add(oauth_path, oauth_page)
            add(oauth_script, oauth_js)

    for ui in config.ui:
        document = ui.document or config.url
        if document not in urls:
            raise OpenAPISchemaError(
                "docs UI refers to an unknown document",
                detail={"reason": "unknown_document", "document": document},
            )
        ui_handlers(ui, document)

    def bind(app: Any) -> None:
        binding["app"] = app

    return install_synthetic_routes(router, handlers, definitions, names), bind


def install_synthetic_routes(
    router: Any, handlers: dict[Any, Any], definitions: list[tuple[str, Any]], names: dict[str, str]
) -> type | None:
    """Mount ``definitions`` — ``(path, async handler(self, request))`` — as hidden GET routes.

    The handlers belong to one synthetic singleton controller, named ``names[path]``
    for ``url_path_for`` and kept out of the OpenAPI document. Returns the
    controller class (to register with the DI container), or ``None`` when
    there is nothing to mount.
    """
    from .._asgi import CompiledHandler

    if not definitions:
        return None

    class _DocsController:
        def __init__(self) -> None:
            pass

    ctrl = ControllerMeta(prefix="", tags=[])
    setattr(_DocsController, CONTROLLER_META, ctrl)
    setattr(_DocsController, INJECTABLE_META, InjectableMeta(scope=Scope.SINGLETON))
    for index, (path, function) in enumerate(definitions):
        function.__name__ = f"document_route_{index}"
        function.__qualname__ = f"_DocsController.{function.__name__}"
        meta = RouteMeta(
            method="GET",
            path=path,
            name=names[path],
            include_in_schema=False,
            summary="Built-in documentation endpoint",
        )
        entry = router.add_route(
            "GET",
            path,
            function,
            handler_class=_DocsController,
            metadata={"controller_meta": ctrl, "route_meta": meta, "extra": {}},
        )
        handlers[entry.handler_key] = CompiledHandler(
            controller_cls=_DocsController,
            handler_fn=function,
            route_meta=meta,
            path_template=entry.path_template,
            extractions=(
                Extraction(
                    name="request",
                    source="request",
                    inner_type=Request,
                    field_descriptor=None,
                    default=...,
                    has_default=False,
                ),
            ),
            middleware_chain=(),
            guards=(),
            metadata={},
            is_coroutine=True,
        )
    return _DocsController

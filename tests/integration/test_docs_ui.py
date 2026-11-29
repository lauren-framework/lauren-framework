"""Configured docs use app-owned routes and request-aware named URLs."""

from __future__ import annotations

import pytest

from lauren import LaurenFactory, OpenAPIConfig, controller, get, module
from lauren.openapi import DocsAssets, DocsUI, OpenAPIDocument
from lauren.testing import TestClient


@controller("/items")
class Items:
    @get("/")
    async def items(self) -> list[int]:
        return [1]


@module(controllers=[Items])
class Root:
    pass


@pytest.mark.parametrize("kind", ["swagger", "redoc", "scalar", "elements"])
def test_each_ui_has_external_bootstrap_and_layout_styles(kind) -> None:
    app = LaurenFactory.create(Root, openapi=OpenAPIConfig(ui=[DocsUI(kind, path="/reference")]))
    with TestClient(app) as client:
        page = client.get("/reference")
        script = client.get("/reference/init.js")
        style = client.get("/reference/style.css")
    assert page.status_code == script.status_code == style.status_code == 200
    assert "<script>" not in page.text and "<style>" not in page.text
    assert 'src="/reference/init.js"' in page.text
    assert script.headers["content-type"].startswith("text/javascript")
    assert style.headers["content-type"].startswith("text/css")
    assert "<script" not in script.text


@pytest.mark.parametrize("root_path", ["", "/proxy"])
def test_self_hosted_asset_and_document_links_honor_root_path(tmp_path, root_path) -> None:
    (tmp_path / "swagger-ui-bundle.js").write_text("window.SwaggerUIBundle = function() {};")
    (tmp_path / "swagger-ui.css").write_text(".swagger-ui {}")
    config = OpenAPIConfig(
        ui=[DocsUI("swagger", path="/reference", oauth2_redirect=True)],
        assets=DocsAssets.self_hosted("/_assets", tmp_path),
    )
    app = LaurenFactory.create(Root, openapi=config, root_path=root_path)
    with TestClient(app) as client:
        page = client.get(root_path + "/reference")
        script = client.get(root_path + "/reference/init.js")
        asset = client.get(root_path + "/_assets/swagger-ui-bundle.js")
        oauth = client.get(root_path + "/reference/oauth2-redirect.html")
        oauth_js = client.get(root_path + "/reference/oauth2-redirect.js")
        hidden = client.get(root_path + "/_assets/.env")
    assert (
        page.status_code
        == script.status_code
        == asset.status_code
        == oauth.status_code
        == oauth_js.status_code
        == 200
    )
    assert f'src="{root_path}/_assets/swagger-ui-bundle.js"' in page.text
    assert root_path + "/openapi.json" in script.text
    assert root_path + "/reference/oauth2-redirect.html" in script.text
    assert 'src="' + root_path + '/reference/oauth2-redirect.js"' in oauth.text
    assert hidden.status_code == 404


def test_mounted_docs_links_use_the_mount_prefix(tmp_path) -> None:
    (tmp_path / "scalar.js").write_text("window.Scalar = {};")
    child = LaurenFactory.create(
        Root,
        openapi=OpenAPIConfig(
            ui=[DocsUI("scalar", path="/reference")], assets=DocsAssets.self_hosted("/_assets", tmp_path)
        ),
    )

    @module()
    class Parent:
        pass

    parent = LaurenFactory.create(Parent, mounts={"/api": child})
    with TestClient(parent) as client:
        page = client.get("/api/reference")
        script = client.get("/api/reference/init.js")
        asset = client.get("/api/_assets/scalar.js")
    assert page.status_code == script.status_code == asset.status_code == 200
    assert 'src="/api/_assets/scalar.js"' in page.text
    assert "/api/openapi.json" in script.text


def test_ui_can_target_an_additional_document() -> None:
    config = OpenAPIConfig(
        url=None,
        ui=[DocsUI("swagger", path="/reference", document="/public.json")],
        documents=[OpenAPIDocument("/public.json")],
    )
    app = LaurenFactory.create(Root, openapi=config)
    with TestClient(app) as client:
        script = client.get("/reference/init.js")
        document = client.get("/public.json")
        absent = client.get("/openapi.json")
    assert "/public.json" in script.text
    assert document.status_code == 200
    assert absent.status_code == 404

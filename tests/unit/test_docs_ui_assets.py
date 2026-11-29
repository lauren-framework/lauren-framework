"""Immutable docs UI and asset configuration contracts."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from pathlib import Path
from typing import Any

import pytest

from lauren._openapi._ui import DocsAssets, DocsUI
from lauren.exceptions import OpenAPISchemaError

KINDS = ("swagger", "redoc", "scalar", "elements")


@pytest.mark.parametrize("kind", KINDS)
def test_docs_ui_accepts_each_renderer(kind: Any) -> None:
    ui = DocsUI(kind, path="/reference", document="/internal/openapi.json")

    assert ui.kind == kind
    assert ui.path == "/reference"
    assert ui.document == "/internal/openapi.json"
    assert ui.options == {}


def test_docs_ui_defaults_to_swagger() -> None:
    assert DocsUI().kind == "swagger"
    assert DocsUI().path == "/docs"


def test_docs_ui_and_nested_options_are_immutable() -> None:
    original: dict[str, Any] = {"theme": {"colors": ["blue"]}}
    ui = DocsUI(options=original)

    original["theme"]["colors"].append("red")
    original["theme"]["new"] = True

    assert ui.options is not None
    assert ui.options["theme"]["colors"] == ("blue",)
    assert "new" not in ui.options["theme"]
    with pytest.raises(FrozenInstanceError):
        setattr(ui, "path", "/other")
    with pytest.raises(TypeError):
        ui.options["theme"]["new"] = True
    with pytest.raises(TypeError):
        ui.options["theme"]["colors"][0] = "red"


@pytest.mark.parametrize(
    "kwargs,field",
    [
        ({"kind": "rapidoc"}, "kind"),
        ({"kind": []}, "kind"),
        ({"path": "docs"}, "path"),
        ({"path": "//example.com/docs"}, "path"),
        ({"path": "/docs?mode=1"}, "path"),
        ({"path": "/docs#ref"}, "path"),
        ({"path": "/{path}"}, "path"),
        ({"path": "/docs/../assets"}, "path"),
        ({"path": "/docs/%2e%2e/assets"}, "path"),
        ({"path": "/docs/%0aassets"}, "path"),
        ({"path": "/docs\\assets"}, "path"),
        ({"path": "/docs//assets"}, "path"),
        ({"path": "/docs/\x7f"}, "path"),
        ({"document": "https://example.com/openapi.json"}, "document"),
        ({"document": ""}, "document"),
        ({"oauth2_redirect": 1}, "oauth2_redirect"),
        ({"kind": "redoc", "oauth2_redirect": True}, "oauth2_redirect"),
        ({"options": []}, "options"),
        ({"options": {1: "value"}}, "options"),
        ({"options": {"value": object()}}, "options"),
        ({"options": {"callback": lambda: None}}, "options"),
        ({"options": {"value": float("nan")}}, "options"),
        ({"options": {"value": float("inf")}}, "options"),
        ({"kind": "elements", "options": {"onload": "alert(1)"}}, "options"),
        ({"kind": "elements", "options": {"style": "color:red"}}, "options"),
        ({"kind": "elements", "options": {"a b": "bad"}}, "options"),
        ({"kind": "elements", "options": {"": "bad"}}, "options"),
    ],
)
def test_docs_ui_rejects_invalid_configuration(kwargs: dict[str, Any], field: str) -> None:
    with pytest.raises(OpenAPISchemaError) as caught:
        DocsUI(**kwargs)

    assert caught.value.detail["field"] == field
    assert caught.value.detail["reason"] == "invalid_docs_config"


def test_docs_ui_rejects_cyclic_options() -> None:
    cycle: dict[str, Any] = {}
    cycle["cycle"] = cycle

    with pytest.raises(OpenAPISchemaError, match="cycles"):
        DocsUI(options=cycle)


def test_docs_ui_accepts_shared_but_acyclic_options() -> None:
    shared = {"nested": [None, True, 5, 1.5]}
    ui = DocsUI(options={"a": shared, "b": shared})

    assert ui.options is not None
    assert ui.options["a"] == ui.options["b"]


@pytest.mark.parametrize("kind", KINDS)
def test_cdn_assets_are_version_pinned(kind: str) -> None:
    assets = DocsAssets.cdn()

    assert assets.mode == assets.kind == "cdn"
    assert assets.prefix is None
    assert assets.directory is None
    assert assets.js_url(kind).startswith("https://cdn.jsdelivr.net/npm/")
    assert "@latest" not in assets.js_url(kind)
    assert "@next" not in assets.js_url(kind)
    assert any(character.isdigit() for character in assets.js_url(kind))
    assets.validate_for([kind])


@pytest.mark.parametrize("kind", KINDS)
def test_explicit_asset_strings_apply_to_selected_kind(kind: str) -> None:
    assets = DocsAssets.urls(js="/vendor/ui.js?v=1", css="/vendor/ui.css")

    assert assets.mode == assets.kind == "urls"
    assert assets.js_url(kind) == "/vendor/ui.js?v=1"
    assert assets.css_url(kind) == "/vendor/ui.css"


def test_explicit_asset_mappings_are_copied() -> None:
    js = {"swagger": "/swagger.js", "scalar": "https://static.example.com/scalar.js"}
    css = {"swagger": "/swagger.css"}
    assets = DocsAssets.urls(js, css)

    js["swagger"] = "/replaced.js"
    css["swagger"] = "/replaced.css"

    assert assets.js_url("swagger") == "/swagger.js"
    assert assets.css_url("swagger") == "/swagger.css"
    assert assets.js_url("scalar") == "https://static.example.com/scalar.js"
    assert assets.css_url("scalar") is None
    with pytest.raises(FrozenInstanceError):
        setattr(assets, "mode", "cdn")


def test_missing_per_kind_asset_fails_startup_validation() -> None:
    assets = DocsAssets.urls(js={"swagger": "/swagger.js"})

    with pytest.raises(OpenAPISchemaError) as caught:
        assets.validate_for(["swagger", "redoc"])

    assert caught.value.detail == {"reason": "docs_asset_missing", "field": "js"}


@pytest.mark.parametrize(
    "js,css",
    [
        ("", None),
        ("javascript:alert(1)", None),
        ("data:text/javascript,alert(1)", None),
        ("file:///bundle.js", None),
        ("//cdn.example.com/bundle.js", None),
        ("https://", None),
        ("https://[bad/bundle.js", None),
        ("https://example.com:bad/bundle.js", None),
        ("https://user:secret@example.com/bundle.js", None),
        ("/bundle.js\n", None),
        ("/bundle\\evil.js", None),
        ({}, None),
        ({"other": "/bundle.js"}, None),
        ({"swagger": None}, None),
        ([], None),
        (None, None),
        ("/bundle.js", "javascript:alert(1)"),
        ("/bundle.js", {}),
    ],
)
def test_explicit_assets_reject_invalid_urls_and_mappings(js: Any, css: Any) -> None:
    with pytest.raises(OpenAPISchemaError):
        DocsAssets.urls(js=js, css=css)


@pytest.mark.parametrize("kind", KINDS)
def test_self_hosted_assets_have_stable_filenames(tmp_path: Path, kind: str) -> None:
    expected = {
        "swagger": ("swagger-ui-bundle.js", "swagger-ui.css"),
        "redoc": ("redoc.standalone.js", None),
        "scalar": ("scalar.js", None),
        "elements": ("web-components.min.js", "styles.min.css"),
    }
    assets = DocsAssets.self_hosted("/_docs-assets/", tmp_path)

    js, css = expected[kind]
    assert assets.mode == assets.kind == "self_hosted"
    assert assets.prefix == "/_docs-assets"
    assert assets.directory == tmp_path.resolve()
    assert assets.js_url(kind) == f"/_docs-assets/{js}"
    assert assets.css_url(kind) == (f"/_docs-assets/{css}" if css else None)
    assert list(tmp_path.iterdir()) == []  # Configuration never downloads files.


def test_self_hosted_root_prefix_remains_an_absolute_path(tmp_path: Path) -> None:
    assets = DocsAssets.self_hosted("/", tmp_path)

    assert assets.prefix == "/"
    assert assets.js_url("swagger") == "/swagger-ui-bundle.js"
    assert assets.css_url("swagger") == "/swagger-ui.css"


def test_self_hosted_assets_accept_string_directory(tmp_path: Path) -> None:
    assert DocsAssets.self_hosted("/assets", str(tmp_path)).directory == tmp_path


def test_self_hosted_assets_reject_missing_directory(tmp_path: Path) -> None:
    with pytest.raises(OpenAPISchemaError) as caught:
        DocsAssets.self_hosted("/assets", tmp_path / "missing")

    assert caught.value.detail["field"] == "directory"


def test_self_hosted_assets_reject_file_directory(tmp_path: Path) -> None:
    filename = tmp_path / "file.js"
    filename.write_text("not a directory")

    with pytest.raises(OpenAPISchemaError, match="must be a directory"):
        DocsAssets.self_hosted("/assets", filename)


@pytest.mark.parametrize("prefix", ["assets", "//example.com", "/{file}", "/assets/../public", "/assets?x=1"])
def test_self_hosted_assets_reject_invalid_prefix(tmp_path: Path, prefix: str) -> None:
    with pytest.raises(OpenAPISchemaError):
        DocsAssets.self_hosted(prefix, tmp_path)


@pytest.mark.parametrize("directory", ["", " ", None, [], 5])
def test_self_hosted_assets_reject_invalid_directory(directory: Any) -> None:
    with pytest.raises(OpenAPISchemaError):
        DocsAssets.self_hosted("/assets", directory)


@pytest.mark.parametrize("method", ["js_url", "css_url"])
def test_asset_lookup_rejects_unknown_kind(method: str) -> None:
    with pytest.raises(OpenAPISchemaError):
        getattr(DocsAssets.cdn(), method)("unknown")

"""Edge cases of the OpenAPI value objects, route options and compatibility helpers."""

from __future__ import annotations

import dataclasses
import sys
from pathlib import Path
from typing import Any

import pytest

from lauren import DecoratorUsageError, Lauren, LaurenFactory, OpenAPIConfig, controller, get, module
from lauren._asgi._docs import docs_init_js, oauth2_redirect_html
from lauren._asgi._openapi import _ensure_component, _plain_schema, _python_type_to_schema
from lauren._openapi._runtime import UNSET
from lauren._openapi._schema import _SchemaRegistry
from lauren._schema._compiler import TypeCompiler
from lauren._validation import json_schema_for
from lauren.exceptions import OpenAPISchemaError
from lauren.openapi import OpenAPIDocument
from lauren.openapi import DocsAssets, DocsUI


def _field(factory: Any, *args: Any, **kwargs: Any) -> str | None:
    with pytest.raises(OpenAPISchemaError) as caught:
        factory(*args, **kwargs)
    return caught.value.detail.get("field")


# -- DocsAssets / DocsUI -------------------------------------------------------


def test_docs_assets_reject_inconsistent_modes(tmp_path: Path) -> None:
    assert _field(DocsAssets, mode="bogus") == "assets"
    assert _field(DocsAssets, mode="self_hosted") == "assets"
    assert (
        _field(DocsAssets, mode="self_hosted", prefix="/assets", directory=tmp_path / "missing")
        == "directory"
    )
    assert _field(DocsAssets, mode="cdn", prefix="/assets") == "assets"
    assert _field(DocsAssets, mode="urls") == "js"
    assert _field(DocsAssets, mode="cdn", _js="https://cdn.example/x.js") == "assets"


def test_docs_assets_urls_accept_a_per_kind_mapping() -> None:
    assets = DocsAssets.urls(
        js={"swagger": "https://cdn.example/swagger.js"}, css="https://cdn.example/x.css"
    )

    assert assets.mode == "urls"
    assert assets.js_url("swagger") == "https://cdn.example/swagger.js"


def test_docs_ui_options_nested_too_deeply_are_rejected() -> None:
    options: dict[str, Any] = {}
    cursor = options
    for _ in range(5000):
        cursor["x"] = {}
        cursor = cursor["x"]

    assert _field(DocsUI, "swagger", options=options) == "options"


def test_docs_init_js_validates_oauth_redirects_and_encodes_tuples() -> None:
    assert (
        _field(docs_init_js, "redoc", openapi_url="/o.json", oauth2_redirect_url="/cb")
        == "oauth2_redirect_url"
    )

    script = docs_init_js("swagger", openapi_url="/o.json", options={"urls": ({"url": "/a"}, {"url": "/b"})})

    assert "/a" in script and "/b" in script


def test_oauth2_redirect_page_validates_its_title() -> None:
    assert _field(oauth2_redirect_html, init_url="/docs/oauth2-redirect.js", title=1) == "title"
    assert "/docs/oauth2-redirect.js" in oauth2_redirect_html(init_url="/docs/oauth2-redirect.js")


# -- configuration plumbing ------------------------------------------------------


def test_unset_marker_reads_as_none() -> None:
    assert repr(UNSET) == "None"


def test_factory_and_app_reject_a_non_config_openapi_object() -> None:
    @module(controllers=[])
    class Empty:
        pass

    assert OpenAPISchemaError.__name__ == "OpenAPISchemaError"
    with pytest.raises(OpenAPISchemaError) as factory_error:
        LaurenFactory.create(Empty, openapi=object())  # type: ignore[arg-type]
    with pytest.raises(OpenAPISchemaError) as app_error:
        Lauren(openapi=object())  # type: ignore[arg-type]

    assert factory_error.value.detail["reason"] == app_error.value.detail["reason"] == "invalid_config"


def test_a_document_that_is_not_json_serialisable_fails_at_build_time() -> None:
    def poison(document: dict[str, Any], context: Any) -> None:
        document["x-bad"] = float("nan")

    @module(controllers=[])
    class Empty:
        pass

    with pytest.raises(OpenAPISchemaError, match="not JSON serializable"):
        LaurenFactory.create(Empty, openapi=OpenAPIConfig(transformers=[poison]))


def test_documentation_routes_may_not_overlap_and_uis_need_a_known_document() -> None:
    @module(controllers=[])
    class Empty:
        pass

    clash = OpenAPIConfig(documents=[OpenAPIDocument("/docs/init.js")])
    with pytest.raises(OpenAPISchemaError) as overlap:
        LaurenFactory.create(Empty, openapi=clash)
    unknown = OpenAPIConfig(ui=[DocsUI("swagger", path="/docs", document="/missing.json")])
    with pytest.raises(OpenAPISchemaError) as missing:
        LaurenFactory.create(Empty, openapi=unknown)

    assert overlap.value.detail["reason"] == "duplicate_document_url"
    assert missing.value.detail["reason"] == "unknown_document"


# -- route options -----------------------------------------------------------------


def _handler() -> None:
    return None


@pytest.mark.parametrize("option", ["openapi_extra", "examples"])
@pytest.mark.parametrize("bad", [[1], {"": 1}, {"x": object()}, {"x": float("nan")}])
def test_route_openapi_mappings_must_be_json_objects(option: str, bad: Any) -> None:
    decorate = get("/", **{option: bad})

    with pytest.raises(DecoratorUsageError) as caught:
        decorate(_handler)

    assert caught.value.detail["reason"] == f"invalid_{option}"


def test_include_in_schema_must_be_a_bool() -> None:
    decorate = get("/", include_in_schema="yes")  # type: ignore[arg-type]

    with pytest.raises(DecoratorUsageError) as caught:
        decorate(_handler)

    assert caught.value.detail["reason"] == "invalid_include_in_schema"


# -- compatibility helpers -----------------------------------------------------------


@dataclasses.dataclass
class Plain:
    id: int


def test_legacy_schema_helpers_cover_models_and_conflicts() -> None:
    assert _python_type_to_schema(Plain)["$ref"].endswith("/Plain")
    assert _plain_schema(Plain)["$ref"].endswith("/Plain")
    components: dict[str, Any] = {"schemas": {"Plain": {"type": "string"}}}

    with pytest.raises(OpenAPISchemaError) as caught:
        _ensure_component(components, Plain)

    assert caught.value.detail["reason"] == "component_name_conflict"
    clean: dict[str, Any] = {"schemas": {}}
    assert _ensure_component(clean, Plain).endswith("/Plain") and "Plain" in clean["schemas"]


def test_json_schema_for_rejects_non_body_types_and_inlines_the_root() -> None:
    with pytest.raises(TypeError):
        json_schema_for(int)

    schema = json_schema_for(Plain)

    assert schema["type"] == "object" and "$defs" in schema


def test_schema_registry_rejects_unknown_component_name_policies() -> None:
    with pytest.raises(ValueError, match="component_names"):
        _SchemaRegistry(TypeCompiler(), component_names="bogus")  # type: ignore[arg-type]


def _same_name(count: int, *extra: type) -> type:
    def make(index: int) -> type:
        @controller(f"/c{index}")
        class Same:
            @get("/")
            async def read(self) -> int: ...

        return Same

    @module(controllers=[*extra, *map(make, range(count))])
    class App: ...

    return App


def test_duplicate_operation_ids_skip_names_that_are_taken():
    @controller("/taken")
    class Same_read:  # its IDs are the ones a duplicate of ``Same.read`` would get
        @get("/3", operation_id="Same_read_3")
        async def three(self) -> int: ...

    document = LaurenFactory.create(_same_name(4, Same_read), openapi_url="/openapi.json").openapi()
    ids = [path["get"]["operationId"] for path in document["paths"].values()]
    assert ids == ["Same_read_3", "Same_read", "Same_read_2", "Same_read_4", "Same_read_5"]


def test_the_cost_of_duplicate_operation_ids_is_linear():
    def lines(count: int) -> int:
        root, seen = _same_name(count), 0

        def count_line(frame, event, arg):
            nonlocal seen
            seen += event == "line"
            return count_line

        previous = sys.gettrace()
        sys.settrace(
            lambda frame, event, arg: count_line if frame.f_code.co_name == "_operation_id" else None
        )
        try:
            LaurenFactory.create(root, openapi_url="/openapi.json")
        finally:
            sys.settrace(previous)
        return seen

    small, large = lines(20), lines(80)
    assert small > 20
    assert large < small * 4.5

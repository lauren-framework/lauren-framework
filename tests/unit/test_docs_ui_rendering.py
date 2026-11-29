"""CSP-clean docs templates and executable external bootstrap contracts."""

from __future__ import annotations

import json
import shutil
import subprocess
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import pytest

from lauren._asgi._docs import (
    docs_init_js,
    docs_ui_css,
    docs_ui_html,
    oauth2_redirect_html,
    oauth2_redirect_js,
    redoc_html,
    swagger_ui_html,
)
from lauren._openapi._ui import DocsAssets
from lauren.exceptions import OpenAPISchemaError

KINDS = ("swagger", "redoc", "scalar", "elements")


class _Page(HTMLParser):
    def __init__(self, html: str) -> None:
        super().__init__()
        self.tags: list[tuple[str, dict[str, str | None]]] = []
        self.script_bodies: list[str] = []
        self._script = False
        self.feed(html)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append((tag, dict(attrs)))
        self._script = tag == "script"

    def handle_endtag(self, tag: str) -> None:
        if tag == "script":
            self._script = False

    def handle_data(self, data: str) -> None:
        if self._script:
            self.script_bodies.append(data)


def _assert_external_only(html: str) -> _Page:
    page = _Page(html)
    assert not any(text.strip() for text in page.script_bodies)
    assert all(attrs.get("src") for tag, attrs in page.tags if tag == "script")
    assert all(tag != "style" for tag, _ in page.tags)
    assert all("style" not in attrs for _, attrs in page.tags)
    assert all(not any(key.startswith("on") for key in attrs) for _, attrs in page.tags)
    assert "fonts.googleapis.com" not in html
    assert not any(attrs.get("rel") == "icon" for _, attrs in page.tags)
    return page


@pytest.mark.parametrize("kind", KINDS)
def test_each_ui_has_external_bundle_and_bootstrap(kind: str) -> None:
    assets = DocsAssets.cdn()
    html = docs_ui_html(
        kind,
        openapi_url="/mounted/openapi.json",
        init_url=f"/mounted/{kind}/init.js",
        title="Our API",
        assets=assets,
        css_url="/mounted/docs/layout.css",
    )

    page = _assert_external_only(html)
    scripts = [attrs for tag, attrs in page.tags if tag == "script"]
    assert [attrs["src"] for attrs in scripts] == [assets.js_url(kind), f"/mounted/{kind}/init.js"]
    assert any(attrs.get("href") == "/mounted/docs/layout.css" for tag, attrs in page.tags if tag == "link")
    if kind == "redoc":
        assert scripts[0]["type"] == "module"
    assert "Our API" in html
    assert 'data-openapi-url="/mounted/openapi.json"' in html


@pytest.mark.parametrize("kind", KINDS)
def test_html_escapes_title_and_every_url(kind: str) -> None:
    url = "/api.json?value=\"<&other='>"
    bundle = "/bundle.js?value=\"<&other='>"
    stylesheet = "/bundle.css?value=\"<&other='>"
    init = "/init.js?value=\"<&other='>"
    html = docs_ui_html(
        kind,
        openapi_url=url,
        init_url=init,
        title='<img src="x" onerror="alert(1)"> & API',
        assets=DocsAssets.urls(js=bundle, css=stylesheet),
        options={"description": "</script><script>alert(1)</script>"},
    )

    page = _assert_external_only(html)
    assert "&lt;img" in html
    assert "&amp; API" in html
    assert not any(tag == "img" for tag, _ in page.tags)
    assert [attrs["src"] for tag, attrs in page.tags if tag == "script"] == [bundle, init]
    assert [attrs["href"] for tag, attrs in page.tags if tag == "link"] == [stylesheet]
    assert any(attrs.get("data-openapi-url") == url for tag, attrs in page.tags if tag == "body")


@pytest.mark.parametrize("kind", KINDS)
def test_self_hosted_html_references_no_external_origin(tmp_path: Path, kind: str) -> None:
    html = docs_ui_html(
        kind,
        openapi_url="/mounted/openapi.json",
        init_url="/mounted/docs/init.js",
        title="Local docs",
        assets=DocsAssets.self_hosted("/mounted/assets", tmp_path),
        css_url="/mounted/docs/layout.css",
    )

    page = _assert_external_only(html)
    urls = [attrs[key] for _, attrs in page.tags for key in ("src", "href") if key in attrs]
    assert urls
    assert all(url is not None and url.startswith("/mounted/") for url in urls)


@pytest.mark.parametrize("prefix", ["/assets", "/"])
def test_asset_resolver_adds_mount_prefix_only_to_bundle_urls(tmp_path: Path, prefix: str) -> None:
    assets = DocsAssets.self_hosted(prefix, tmp_path)
    resolved: list[str] = []

    def asset_url(url: str) -> str:
        resolved.append(url)
        filename = url.removeprefix(prefix.rstrip("/") + "/")
        return f"/gateway/mounted/assets/{filename}"

    html = docs_ui_html(
        "swagger",
        openapi_url="/gateway/mounted/openapi.json",
        init_url="/gateway/mounted/docs/init.js",
        title="Mounted docs",
        assets=assets,
        css_url="/gateway/mounted/docs/layout.css",
        oauth2_redirect_url="/gateway/mounted/docs/oauth2-redirect.html",
        asset_url=asset_url,
    )

    page = _assert_external_only(html)
    assert resolved == [assets.js_url("swagger"), assets.css_url("swagger")]
    assert [attrs["src"] for tag, attrs in page.tags if tag == "script"] == [
        "/gateway/mounted/assets/swagger-ui-bundle.js",
        "/gateway/mounted/docs/init.js",
    ]
    assert [attrs["href"] for tag, attrs in page.tags if tag == "link"] == [
        "/gateway/mounted/assets/swagger-ui.css",
        "/gateway/mounted/docs/layout.css",
    ]
    body = next(attrs for tag, attrs in page.tags if tag == "body")
    assert body["data-openapi-url"] == "/gateway/mounted/openapi.json"
    assert body["data-oauth2-redirect-url"] == "/gateway/mounted/docs/oauth2-redirect.html"


@pytest.mark.parametrize("helper", [swagger_ui_html, redoc_html])
def test_legacy_helpers_forward_asset_resolver(helper: Any) -> None:
    html = helper(
        openapi_url="/mounted/openapi.json",
        js_url="/custom.js",
        init_url="/mounted/init.js",
        asset_url=lambda url: "/mounted" + url,
    )

    page = _assert_external_only(html)
    assert [attrs["src"] for tag, attrs in page.tags if tag == "script"] == [
        "/mounted/custom.js",
        "/mounted/init.js",
    ]


def test_asset_resolver_output_must_remain_a_legal_url() -> None:
    with pytest.raises(OpenAPISchemaError):
        docs_ui_html(
            "swagger",
            openapi_url="/openapi.json",
            init_url="/docs/init.js",
            title="API",
            assets=DocsAssets.cdn(),
            asset_url=lambda _: "javascript:alert(1)",
        )


@pytest.mark.parametrize("kind", KINDS)
def test_options_are_data_and_never_script_fragments(kind: str) -> None:
    malicious = "</script><script>globalThis.injected=true</script>  <&"
    javascript = docs_init_js(kind, openapi_url='/api.json?x="<&', options={"description": malicious})

    assert "</script>" not in javascript
    assert "<script>" not in javascript
    assert "\\u003c" in javascript
    assert "\\u2028" in javascript
    assert "\\u2029" in javascript
    assert "eval(" not in javascript
    assert "new Function" not in javascript


def _node_json(harness: str, data: dict[str, Any]) -> dict[str, Any]:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is required to execute external JavaScript contract tests")
    result = subprocess.run(
        [node, "--input-type=module", "-e", harness],
        input=json.dumps(data),
        capture_output=True,
        encoding="utf-8",  # the platform default (cp1252 on Windows) mangles U+2028
        check=True,
        timeout=60,  # node start-up can exceed 10 s on a loaded Windows runner
    )
    return json.loads(result.stdout)


_UI_HARNESS = r"""
import fs from "node:fs";
const {kind, script} = JSON.parse(fs.readFileSync(0, "utf8"));
globalThis.result = {};
globalThis.window = {location: {href: "https://api.example.com/root/docs"}};
const element = {setAttribute(key, value) { result[key] = value; }};
const moduleCode = "export function init(url, options, container) {" +
  "globalThis.result = {url, options, container}; }";
globalThis.document = {getElementById(id) {
  if (id === "docs-ui-bundle") return {src: `data:text/javascript,${encodeURIComponent(moduleCode)}`};
  if (id === "elements-api") return element;
  return id;
}};
globalThis.SwaggerUIBundle = (options) => { result = options; return {ready: true}; };
SwaggerUIBundle.presets = {apis: "preset"};
globalThis.Scalar = {createApiReference(selector, options) { result = {selector, options}; }};
(0, eval)(script);
await new Promise((resolve) => setTimeout(resolve, 20));
process.stdout.write(JSON.stringify({result, injected: globalThis.injected ?? false,
  polluted: Object.prototype.polluted ?? false}));
"""


@pytest.mark.parametrize("kind", KINDS)
def test_each_bootstrap_passes_real_options_without_executing_them(kind: str) -> None:
    payload = "</script><script>globalThis.injected=true</script> "
    options = {"description": payload, "layout": "stacked", "__proto__": {"polluted": True}}
    if kind == "elements":
        options.pop("__proto__")  # Elements accepts safe HTML attribute names.
    javascript = docs_init_js(kind, openapi_url="/mount/openapi.json", options=options)

    output = _node_json(_UI_HARNESS, {"kind": kind, "script": javascript})

    assert output["injected"] is False
    assert output["polluted"] is False
    result = output["result"]
    if kind == "elements":
        assert result["apiDescriptionUrl"] == "/mount/openapi.json"
        assert result["description"] == payload
        assert result["layout"] == "stacked"
    else:
        config = result if kind == "swagger" else result["options"]
        assert config["description"] == payload
        if kind == "redoc":
            assert result["url"] == "/mount/openapi.json"
            assert config["disableGoogleFont"] is True
            assert config["disableTelemetry"] is True
        else:
            assert config["url"] == "/mount/openapi.json"
        if kind == "scalar":
            assert config["withDefaultFonts"] is False


def test_swagger_bootstrap_resolves_oauth_url_and_protects_selected_document() -> None:
    javascript = docs_init_js(
        "swagger",
        openapi_url="/mount/openapi.json",
        oauth2_redirect_url="/mount/docs/oauth2-redirect.html",
        options={"persistAuthorization": True, "url": "/wrong.json", "dom_id": "#wrong"},
    )

    result = _node_json(_UI_HARNESS, {"kind": "swagger", "script": javascript})["result"]

    assert result["url"] == "/mount/openapi.json"
    assert result["dom_id"] == "#swagger-ui"
    assert result["persistAuthorization"] is True
    assert result["oauth2RedirectUrl"] == "https://api.example.com/mount/docs/oauth2-redirect.html"
    assert result["presets"] == ["preset"]


@pytest.mark.parametrize("helper", [swagger_ui_html, redoc_html])
def test_legacy_helpers_accept_custom_asset_and_bootstrap_urls(helper: Any) -> None:
    html = helper(openapi_url="/custom.json", js_url="/custom.js", init_url="/custom/init.js")

    page = _assert_external_only(html)
    assert [attrs["src"] for tag, attrs in page.tags if tag == "script"] == ["/custom.js", "/custom/init.js"]
    assert "/custom.json" in html


def test_legacy_swagger_helper_escapes_oauth_url_without_inline_code() -> None:
    html = swagger_ui_html(
        openapi_url="/openapi.json", oauth2_redirect_url='/docs/oauth2-redirect.html?x="<&'
    )

    page = _assert_external_only(html)
    assert any(
        attrs.get("data-oauth2-redirect-url") == '/docs/oauth2-redirect.html?x="<&' for _, attrs in page.tags
    )


def test_layout_css_is_a_separate_small_stylesheet() -> None:
    css = docs_ui_css()

    assert "min-height:100vh" in css
    assert "<style" not in css
    assert "@import" not in css
    assert "url(" not in css


@pytest.mark.parametrize(
    "kwargs",
    [
        {"kind": "unknown"},
        {"openapi_url": "javascript:alert(1)"},
        {"init_url": "data:text/javascript,alert(1)"},
        {"title": 5},
        {"assets": None},
        {"css_url": "javascript:alert(1)"},
        {"kind": "redoc", "oauth2_redirect_url": "/oauth"},
        {"options": {"x": float("nan")}},
    ],
)
def test_html_rejects_invalid_direct_helper_arguments(kwargs: dict[str, Any]) -> None:
    arguments = {
        "kind": "swagger",
        "openapi_url": "/openapi.json",
        "init_url": "/docs/init.js",
        "title": "API",
        "assets": DocsAssets.cdn(),
        **kwargs,
    }

    with pytest.raises(OpenAPISchemaError):
        docs_ui_html(**arguments)


def test_oauth_html_has_only_external_bootstrap_and_safe_title() -> None:
    html = oauth2_redirect_html(init_url='/docs/oauth2-redirect.js?x="<&', title="<OAuth> & Login")

    page = _assert_external_only(html)
    assert [attrs["src"] for tag, attrs in page.tags if tag == "script"] == ['/docs/oauth2-redirect.js?x="<&']
    assert "&lt;OAuth&gt; &amp; Login" in html
    assert 'id="oauth2-message"' in html


_OAUTH_HARNESS = r"""
import fs from "node:fs";
const input = JSON.parse(fs.readFileSync(0, "utf8"));
const message = {textContent: ""};
const result = {calls: [], errors: [], closed: false};
const auth = {name: "oauth", schema: {get() { return input.flow ?? "authorizationCode"; }}};
if (input.existingCode) auth.code = input.existingCode;
const oauth = {
  auth, state: input.expectedState === null ? undefined : (input.expectedState ?? "expected"),
  redirectUrl: "https://api.example.com/docs/oauth2-redirect.html",
  callback(value) { result.calls.push(value); },
  errCb(value) { result.errors.push(value); },
};
globalThis.window = {
  opener: input.missingOpener ? null : {
    location: {origin: input.openerOrigin ?? "https://api.example.com"},
    swaggerUIRedirectOauth2: input.missingOauth ? undefined : oauth,
  },
  location: {origin: "https://api.example.com", search: input.search ?? "", hash: input.hash ?? ""},
  close() { result.closed = true; },
};
if (input.crossOriginError) Object.defineProperty(window.opener, "location", {
  get() { throw new Error("SecurityError"); }
});
globalThis.document = {getElementById() { return message; }};
(0, eval)(input.script);
result.message = message.textContent;
result.stateDeleted = !("state" in oauth);
process.stdout.write(JSON.stringify(result));
"""


@pytest.mark.parametrize("flow", ["authorizationCode", "authorization_code", "accessCode"])
def test_oauth_redirect_completes_code_flow_after_state_check(flow: str) -> None:
    result = _node_json(
        _OAUTH_HARNESS,
        {"script": oauth2_redirect_js(), "flow": flow, "search": "?state=expected&code=code%2Bvalue"},
    )

    assert not result["errors"]
    assert result["calls"][0]["auth"]["code"] == "code+value"
    assert result["calls"][0]["redirectUrl"] == "https://api.example.com/docs/oauth2-redirect.html"
    assert result["closed"] is True
    assert result["stateDeleted"] is True


def test_oauth_redirect_completes_implicit_fragment_flow() -> None:
    result = _node_json(
        _OAUTH_HARNESS,
        {
            "script": oauth2_redirect_js(),
            "flow": "implicit",
            "hash": "#state=expected&access_token=a%2Bb&token_type=bearer",
        },
    )

    assert not result["errors"]
    assert result["calls"][0]["token"]["access_token"] == "a+b"
    assert result["calls"][0]["isValid"] is True
    assert result["closed"] is True


@pytest.mark.parametrize(
    "params",
    [
        {"search": "?state=wrong&code=secret"},
        {"search": "?code=secret"},
        {"search": "?state=expected&code=secret", "expectedState": None},
        {"search": "?state=expected&code=secret", "expectedState": ""},
        {"search": "?state=expected&state=expected&code=secret"},
        {"search": "?state=expected&code=secret&code=other"},
        {"search": "?state=expected&code=secret", "hash": "#state=expected"},
        {"search": "?state=expected&error=denied&error_description=%3Cscript%3Esecret%3C/script%3E"},
        {"search": "?state=expected"},
        {"search": "?state=expected&code=secret", "existingCode": "old"},
        {"flow": "implicit", "hash": "#state=wrong&access_token=secret"},
        {"flow": "implicit", "hash": "#state=expected"},
        {"search": "?state=expected&code=secret", "missingOpener": True},
        {"search": "?state=expected&code=secret", "missingOauth": True},
        {"search": "?state=expected&code=secret", "openerOrigin": "https://untrusted.example.com"},
        {"search": "?state=expected&code=secret", "crossOriginError": True},
    ],
)
def test_oauth_rejection_never_passes_secrets_or_provider_messages(params: dict[str, Any]) -> None:
    result = _node_json(_OAUTH_HARNESS, {"script": oauth2_redirect_js(), **params})

    assert not result["calls"]
    assert result["closed"] is False
    assert "try again" in result["message"]
    assert "secret" not in json.dumps(result)
    assert "<script>" not in json.dumps(result)

"""Pure documentation HTML and external JavaScript bootstrap renderers.

No template emits inline scripts, inline styles, Google fonts, or a favicon.
The application registers separate bootstrap/stylesheet routes and supplies
request-aware URLs; these helpers do not serve, bundle, or download assets.
Third-party bundles may have their own runtime stylesheet requirements.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from html import escape
from typing import Any

from .._openapi._ui import (
    DocsAssets,
    _config_error,
    _plain_json,
    _validate_kind,
    _validate_url,
    _validated_options,
)
from ..types import Response

DEFAULT_SWAGGER_JS = DocsAssets.cdn().js_url("swagger")
DEFAULT_SWAGGER_CSS = DocsAssets.cdn().css_url("swagger")
DEFAULT_REDOC_JS = DocsAssets.cdn().js_url("redoc")


def _js_json(value: Any) -> str:
    """Encode JavaScript data without executable HTML delimiters."""
    return (
        json.dumps(value, ensure_ascii=True, allow_nan=False, separators=(",", ":"))
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
    )


def _options(kind: str, options: Mapping[str, Any] | None) -> dict[str, Any]:
    value: dict[str, Any] = _plain_json(_validated_options(kind, options))
    return value


def docs_ui_html(
    kind: str,
    *,
    openapi_url: str,
    init_url: str,
    title: str,
    assets: DocsAssets,
    options: Mapping[str, Any] | None = None,
    oauth2_redirect_url: str | None = None,
    css_url: str | None = None,
    asset_url: Callable[[str], str] | None = None,
    versions: Sequence[tuple[str, str, bool]] = (),
) -> str:
    """Render a docs page whose only executable content is external scripts.

    Serve ``docs_init_js`` at ``init_url`` using the same options. ``css_url``
    optionally points at the small stylesheet from ``docs_ui_css``. ReDoc's
    current standalone bundle is an ES module; the bootstrap also supports
    older UMD bundles supplied through explicit URLs. ``asset_url`` optionally
    resolves only bundle JS/CSS URLs through the application's named routes;
    document, bootstrap, OAuth and layout stylesheet URLs are already resolved.
    ``versions`` — ``(version, page URL, is this page)`` — adds links to the other
    API versions' pages above the UI.
    """
    _validate_kind(kind)
    _validate_url(openapi_url, "openapi_url")
    _validate_url(init_url, "init_url")
    _options(kind, options)
    if not isinstance(title, str):
        raise _config_error("title", "Documentation title must be a string.")
    if not isinstance(assets, DocsAssets):
        raise _config_error("assets", "Documentation assets must be a DocsAssets instance.")
    if oauth2_redirect_url is not None:
        _validate_url(oauth2_redirect_url, "oauth2_redirect_url")
        if kind != "swagger":
            raise _config_error("oauth2_redirect_url", "OAuth2 redirect is supported only by Swagger UI.")
    bundle_js = assets.js_url(kind)
    bundle_css = assets.css_url(kind)
    if asset_url is not None:
        bundle_js = asset_url(bundle_js)
        if bundle_css is not None:
            bundle_css = asset_url(bundle_css)
    _validate_url(bundle_js, "js_url")
    styles = []
    for url in (bundle_css, css_url):
        if url is not None and url not in styles:
            styles.append(_validate_url(url, "css_url"))
    styles_html = "\n".join(f'  <link rel="stylesheet" href="{escape(url, quote=True)}" />' for url in styles)
    containers = {
        "swagger": '<div id="swagger-ui"></div>',
        "redoc": '<div id="redoc"></div>',
        "scalar": '<div id="scalar-api-reference"></div>',
        "elements": '<elements-api id="elements-api"></elements-api>',
    }
    oauth_attribute = (
        f' data-oauth2-redirect-url="{escape(oauth2_redirect_url, quote=True)}"'
        if oauth2_redirect_url is not None
        else ""
    )
    links = "".join(
        f'<a href="{escape(_validate_url(url, "version_url"), quote=True)}"'
        f"{' aria-current=' + chr(34) + 'page' + chr(34) if current else ''}>{escape(version)}</a>"
        for version, url, current in versions
    )
    selector = f'  <nav id="docs-versions" aria-label="API version">{links}</nav>\n' if links else ""
    bundle_type = ' type="module"' if kind == "redoc" else " defer"
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>{escape(title)}</title>
{styles_html}
</head>
<body data-docs-ui="{kind}" data-openapi-url="{escape(openapi_url, quote=True)}"{oauth_attribute}>
{selector}  {containers[kind]}
  <script id="docs-ui-bundle" src="{escape(bundle_js, quote=True)}"{bundle_type}></script>
  <script src="{escape(init_url, quote=True)}" defer></script>
</body>
</html>
"""


def docs_init_js(
    kind: str,
    *,
    openapi_url: str,
    options: Mapping[str, Any] | None = None,
    oauth2_redirect_url: str | None = None,
) -> str:
    """Build an external UI initializer with data-only, safely encoded options."""
    _validate_kind(kind)
    _validate_url(openapi_url, "openapi_url")
    if oauth2_redirect_url is not None:
        _validate_url(oauth2_redirect_url, "oauth2_redirect_url")
        if kind != "swagger":
            raise _config_error("oauth2_redirect_url", "OAuth2 redirect is supported only by Swagger UI.")
    # JSON.parse, rather than a JavaScript object literal, keeps __proto__ a
    # data property. Object spread likewise avoids Object.assign's setter.
    settings = _js_json(_js_json(_options(kind, options)))
    preamble = f'(() => {{\n  "use strict";\n  const options = JSON.parse({settings});\n'
    url = _js_json(openapi_url)
    if kind == "swagger":
        oauth = (
            f"    oauth2RedirectUrl: new URL({_js_json(oauth2_redirect_url)}, window.location.href).href,\n"
            if oauth2_redirect_url is not None
            else ""
        )
        body = (
            "  window.ui = SwaggerUIBundle({\n"
            '    deepLinking: true, layout: "BaseLayout", validatorUrl: null,\n'
            "    presets: [SwaggerUIBundle.presets.apis],\n"
            "    ...options,\n"
            f'    url: {url}, dom_id: "#swagger-ui",\n'
            f"{oauth}"
            "  });\n"
        )
    elif kind == "redoc":
        body = (
            '  const bundle = document.getElementById("docs-ui-bundle");\n'
            "  import(bundle.src).then((module) => {\n"
            "    const init = module.init || window.Redoc?.init;\n"
            f"    init({url}, {{...options, disableGoogleFont: true, disableTelemetry: true}},\n"
            '      document.getElementById("redoc"));\n'
            "  });\n"
        )
    elif kind == "scalar":
        body = (
            '  Scalar.createApiReference("#scalar-api-reference", {\n'
            f"    ...options, url: {url}, withDefaultFonts: false,\n"
            "  });\n"
        )
    else:
        body = (
            '  const element = document.getElementById("elements-api");\n'
            '  const settings = {router: "hash", layout: "sidebar", ...options};\n'
            "  for (const [key, value] of Object.entries(settings)) {\n"
            "    if (value !== null) {\n"
            '      const attribute = typeof value === "object" ? JSON.stringify(value) : String(value);\n'
            "      element.setAttribute(key, attribute);\n"
            "    }\n"
            "  }\n"
            f'  element.setAttribute("apiDescriptionUrl", {url});\n'
        )
    return preamble + body + "})();\n"


def docs_ui_css() -> str:
    """Return optional layout CSS to serve from a separate application route."""
    return (
        "html,body{margin:0;padding:0;}\n"
        "#swagger-ui,#redoc,#scalar-api-reference,elements-api{display:block;min-height:100vh;}\n"
        "#docs-versions{display:flex;gap:1rem;padding:.75rem 1.25rem;font:1rem system-ui,sans-serif;}\n"
        "#docs-versions a{color:inherit;}#docs-versions a[aria-current]{font-weight:700;}\n"
    )


def oauth2_redirect_html(*, init_url: str, title: str = "OAuth2 redirect") -> str:
    """Render Swagger's OAuth2 callback page with an external bootstrap."""
    _validate_url(init_url, "init_url")
    if not isinstance(title, str):
        raise _config_error("title", "Documentation title must be a string.")
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>{escape(title)}</title>
</head>
<body>
  <p id="oauth2-message" role="status">Completing authorization.</p>
  <script src="{escape(init_url, quote=True)}" defer></script>
</body>
</html>
"""


def oauth2_redirect_js() -> str:
    """Implement Swagger's redirect handshake, rejecting missing or wrong state.

    Never display provider-controlled errors or pass a token/code to Swagger
    after a state mismatch. The opener must be same-origin. Both authorization
    code (including PKCE) and implicit flows use Swagger's standard callback
    objects; its opener performs the token exchange.
    """
    return """(() => {
  "use strict";
  const message = document.getElementById("oauth2-message");
  const showError = () => {
    message.textContent = "Authorization could not be completed. Close this window and try again.";
  };
  let oauth2;
  try {
    if (!window.opener || window.opener.location.origin !== window.location.origin) {
      showError();
      return;
    }
    oauth2 = window.opener.swaggerUIRedirectOauth2;
  } catch (_) {
    showError();
    return;
  }
  if (!oauth2 || !oauth2.auth || typeof oauth2.callback !== "function") {
    showError();
    return;
  }
  const fail = () => {
    showError();
    if (typeof oauth2.errCb === "function") {
      oauth2.errCb({authId: oauth2.auth.name, source: "auth", level: "error",
        message: "OAuth2 authorization failed. State was missing, invalid, or authorization was denied."});
    }
  };
  const params = new URLSearchParams(window.location.search);
  for (const [key, value] of new URLSearchParams(window.location.hash.replace(/^#/, ""))) {
    params.append(key, value);
  }
  for (const key of ["state", "code", "access_token", "error"]) {
    if (params.getAll(key).length > 1) {
      fail();
      return;
    }
  }
  if (typeof oauth2.state !== "string" || !oauth2.state ||
      params.get("state") !== oauth2.state || params.has("error")) {
    fail();
    return;
  }
  const schema = oauth2.auth.schema;
  const flow = schema && typeof schema.get === "function" ? schema.get("flow") : schema?.flow;
  const codeFlow = ["accessCode", "authorizationCode", "authorization_code"].includes(flow);
  if (codeFlow) {
    if (!params.get("code") || oauth2.auth.code) {
      fail();
      return;
    }
    oauth2.auth.code = params.get("code");
    delete oauth2.state;
    oauth2.callback({auth: oauth2.auth, redirectUrl: oauth2.redirectUrl});
  } else {
    if (!params.get("access_token")) {
      fail();
      return;
    }
    const token = Object.fromEntries(params);
    delete oauth2.state;
    oauth2.callback({auth: oauth2.auth, token, isValid: true, redirectUrl: oauth2.redirectUrl});
  }
  message.textContent = "Authorization completed. You may close this window.";
  window.close();
})();
"""


def swagger_ui_html(
    *,
    openapi_url: str,
    title: str = "API — Swagger UI",
    js_url: str = DEFAULT_SWAGGER_JS,
    css_url: str | None = DEFAULT_SWAGGER_CSS,
    oauth2_redirect_url: str | None = None,
    init_url: str = "/docs/init.js",
    asset_url: Callable[[str], str] | None = None,
) -> str:
    """Render the legacy Swagger page with a separately served initializer.

    Serve ``docs_init_js('swagger', ...)`` at ``init_url``. The former inline
    initializer is intentionally no longer emitted, even with legacy kwargs.
    """
    return docs_ui_html(
        "swagger",
        openapi_url=openapi_url,
        init_url=init_url,
        title=title,
        assets=DocsAssets.urls(js=js_url, css=css_url),
        oauth2_redirect_url=oauth2_redirect_url,
        asset_url=asset_url,
    )


def redoc_html(
    *,
    openapi_url: str,
    title: str = "API — ReDoc",
    js_url: str = DEFAULT_REDOC_JS,
    init_url: str = "/redoc/init.js",
    asset_url: Callable[[str], str] | None = None,
) -> str:
    """Render the legacy ReDoc page without inline bootstrap, CSS, or fonts.

    Serve ``docs_init_js('redoc', ...)`` at ``init_url``.
    """
    return docs_ui_html(
        "redoc",
        openapi_url=openapi_url,
        init_url=init_url,
        title=title,
        assets=DocsAssets.urls(js=js_url),
        asset_url=asset_url,
    )


def html_response(body: str) -> Response:
    return Response.text(body).with_header("content-type", "text/html; charset=utf-8")


def json_response(data: Any) -> Response:
    return Response.json(data)

"""Immutable documentation UI and user-supplied asset configuration."""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from os import PathLike
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal
from urllib.parse import unquote, urlsplit

from ..exceptions import OpenAPISchemaError

DocsKind = Literal["swagger", "redoc", "scalar", "elements"]

_KINDS = ("swagger", "redoc", "scalar", "elements")
#: Bundles ``DocsAssets`` can locate: the OpenAPI renderers plus the AsyncAPI web component.
_ASSET_KINDS = (*_KINDS, "asyncapi")
_CDN_ASSETS = MappingProxyType(
    {
        "swagger": (
            "https://cdn.jsdelivr.net/npm/swagger-ui-dist@5.35.0/swagger-ui-bundle.js",
            "https://cdn.jsdelivr.net/npm/swagger-ui-dist@5.35.0/swagger-ui.css",
        ),
        "redoc": (
            "https://cdn.jsdelivr.net/npm/redoc@3.1.0/bundles/redoc.standalone.js",
            None,
        ),
        "scalar": (
            "https://cdn.jsdelivr.net/npm/@scalar/api-reference@1.78.1/dist/browser/standalone.js",
            None,
        ),
        "elements": (
            "https://cdn.jsdelivr.net/npm/@stoplight/elements@9.0.29/web-components.min.js",
            "https://cdn.jsdelivr.net/npm/@stoplight/elements@9.0.29/styles.min.css",
        ),
        "asyncapi": (
            "https://cdn.jsdelivr.net/npm/@asyncapi/web-component@2.6.5/lib/asyncapi-web-component.js",
            "https://cdn.jsdelivr.net/npm/@asyncapi/react-component@2.6.5/styles/default.min.css",
        ),
    }
)
_SELF_HOSTED_FILES = MappingProxyType(
    {
        "swagger": ("swagger-ui-bundle.js", "swagger-ui.css"),
        "redoc": ("redoc.standalone.js", None),
        "scalar": ("scalar.js", None),
        "elements": ("web-components.min.js", "styles.min.css"),
        "asyncapi": ("asyncapi-web-component.js", "default.min.css"),
    }
)


def _config_error(field: str, message: str, *, reason: str = "invalid_docs_config") -> OpenAPISchemaError:
    return OpenAPISchemaError(message, detail={"reason": reason, "field": field})


def _validate_kind(kind: str) -> None:
    if not isinstance(kind, str) or kind not in _KINDS:
        raise _config_error("kind", "DocsUI kind must be swagger, redoc, scalar, or elements.")


def _validate_asset_kind(kind: str) -> None:
    if not isinstance(kind, str) or kind not in _ASSET_KINDS:
        raise _config_error(
            "kind", "Documentation asset kind must be swagger, redoc, scalar, elements or asyncapi."
        )


def _validate_path(value: str, field: str) -> str:
    if not isinstance(value, str) or not value.startswith("/") or value.startswith("//"):
        raise _config_error(field, f"{field} must be an absolute application path starting with '/'.")
    decoded = unquote(value)
    if (
        any(character.isspace() or ord(character) < 32 or ord(character) == 127 for character in decoded)
        or any(character in decoded for character in "?#{}\\<>\"'")
        or decoded.startswith("//")
        or any(part in (".", "..") for part in decoded.split("/"))
        or "//" in decoded
    ):
        raise _config_error(
            field, f"{field} must be a literal application path without query, fragment, or traversal."
        )
    return value


def _validate_url(value: str, field: str) -> str:
    if not isinstance(value, str) or not value or value.startswith("//"):
        raise _config_error(field, f"{field} must be a non-empty HTTP(S) or relative URL.")
    if (
        any(character.isspace() or ord(character) < 32 or ord(character) == 127 for character in value)
        or "\\" in value
    ):
        raise _config_error(
            field, f"{field} must not contain whitespace, control characters, or backslashes."
        )
    try:
        parsed = urlsplit(value)
        valid_origin = parsed.hostname and parsed.username is None and parsed.password is None
        # Accessing port rejects malformed authorities rather than deferring to the browser.
        parsed.port
    except ValueError as exc:
        raise _config_error(field, f"{field} is not a valid URL.") from exc
    if (
        parsed.scheme not in ("", "http", "https")
        or (parsed.scheme and not valid_origin)
        or (not parsed.scheme and (parsed.netloc or not parsed.path or ":" in parsed.path.split("/")[0]))
    ):
        raise _config_error(field, f"{field} must be an HTTP(S) or relative URL, without credentials.")
    return value


def _freeze_json(value: Any, ancestors: set[int]) -> Any:
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float) and math.isfinite(value):
        return value
    if isinstance(value, (Mapping, list, tuple)):
        if id(value) in ancestors:
            raise _config_error("options", "DocsUI options must not contain cycles.")
        ancestors.add(id(value))
        try:
            if isinstance(value, Mapping):
                if any(not isinstance(key, str) for key in value):
                    raise _config_error("options", "DocsUI option keys must be strings.")
                return MappingProxyType({key: _freeze_json(item, ancestors) for key, item in value.items()})
            return tuple(_freeze_json(item, ancestors) for item in value)
        finally:
            ancestors.remove(id(value))
    raise _config_error(
        "options", "DocsUI options must contain only finite JSON values, not functions or objects."
    )


def _freeze_options(options: Mapping[str, Any] | None) -> Mapping[str, Any]:
    if options is None:
        return MappingProxyType({})
    if not isinstance(options, Mapping):
        raise _config_error("options", "DocsUI options must be a mapping of string keys to JSON values.")
    try:
        frozen: Mapping[str, Any] = _freeze_json(options, set())
        return frozen
    except RecursionError as exc:
        raise _config_error("options", "DocsUI options are nested too deeply.") from exc


def _validated_options(kind: str, options: Mapping[str, Any] | None) -> Mapping[str, Any]:
    frozen = _freeze_options(options)
    if kind == "elements":
        for name in frozen:
            if (
                not name.isascii()
                or not name
                or not name[0].isalpha()
                or not all(character.isalnum() or character in "-_" for character in name)
                or name.lower().startswith("on")
                or name.lower() in ("style", "srcdoc")
            ):
                raise _config_error(
                    "options", "Elements option names must be non-executable HTML attribute names."
                )
    return frozen


def _plain_json(value: Any) -> Any:
    """Copy frozen options into JSON containers without sharing caller state."""
    if isinstance(value, Mapping):
        return {key: _plain_json(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_plain_json(item) for item in value]
    return value


@dataclass(frozen=True)
class DocsUI:
    """Select a documentation renderer, endpoint, and JSON-compatible options.

    Options are recursively copied and frozen; changing the input mapping later
    cannot change another app's documentation page. OAuth2 redirects are a
    Swagger-only feature. ``document`` names an application OpenAPI endpoint.
    """

    kind: DocsKind = "swagger"
    path: str = field(default="/docs", kw_only=True)
    document: str | None = field(default=None, kw_only=True)
    options: Mapping[str, Any] | None = field(default=None, kw_only=True)
    oauth2_redirect: bool = field(default=False, kw_only=True)

    def __post_init__(self) -> None:
        _validate_kind(self.kind)
        _validate_path(self.path, "path")
        if self.document is not None:
            _validate_path(self.document, "document")
        if not isinstance(self.oauth2_redirect, bool) or (self.oauth2_redirect and self.kind != "swagger"):
            raise _config_error(
                "oauth2_redirect", "oauth2_redirect must be a bool and is supported only by Swagger UI."
            )
        object.__setattr__(self, "options", _validated_options(self.kind, self.options))


def _asset_urls(value: str | Mapping[str, str] | None, field: str) -> str | Mapping[str, str] | None:
    if value is None:
        return None
    if isinstance(value, str):
        return _validate_url(value, field)
    if not isinstance(value, Mapping) or not value:
        raise _config_error(field, f"{field} must be a URL or a non-empty mapping from UI kind to URL.")
    copied = {}
    for kind, url in value.items():
        _validate_asset_kind(kind)
        copied[kind] = _validate_url(url, f"{field}.{kind}")
    return MappingProxyType(copied)


@dataclass(frozen=True)
class DocsAssets:
    """Locate documentation bundles without downloading or packaging them.

    Use ``cdn()``, ``urls(...)`` or ``self_hosted(prefix, directory)``. For
    explicit URLs a string applies to any selected UI; a mapping selects each
    UI's bundle independently. Self-hosted directories contain the fixed
    filenames returned by ``js_url`` and ``css_url`` at their root.
    """

    mode: Literal["cdn", "urls", "self_hosted"] = "cdn"
    prefix: str | None = None
    directory: Path | None = None
    _js: str | Mapping[str, str] | None = field(default=None, repr=False)
    _css: str | Mapping[str, str] | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if self.mode not in ("cdn", "urls", "self_hosted"):
            raise _config_error("assets", "DocsAssets mode must be cdn, urls, or self_hosted.")
        if self.mode == "self_hosted":
            if self.prefix is None or self.directory is None:
                raise _config_error("assets", "Self-hosted docs assets require prefix and directory.")
            _validate_path(self.prefix, "prefix")
            try:
                directory = Path(self.directory).resolve(strict=True)
            except (TypeError, ValueError, OSError, RuntimeError) as exc:
                raise _config_error(
                    "directory", "Self-hosted docs assets directory must already exist."
                ) from exc
            if not directory.is_dir():
                raise _config_error("directory", "Self-hosted docs assets directory must be a directory.")
            object.__setattr__(self, "directory", directory)
            object.__setattr__(self, "prefix", self.prefix.rstrip("/") or "/")
        elif self.prefix is not None or self.directory is not None:
            raise _config_error("assets", "prefix and directory are valid only for self-hosted docs assets.")
        if self.mode == "urls":
            if self._js is None:
                raise _config_error("js", "DocsAssets.urls requires a JavaScript URL or per-kind mapping.")
            object.__setattr__(self, "_js", _asset_urls(self._js, "js"))
            object.__setattr__(self, "_css", _asset_urls(self._css, "css"))
        elif self._js is not None or self._css is not None:
            raise _config_error("assets", "Explicit js/css URLs require DocsAssets.urls(...).")

    @property
    def kind(self) -> str:
        """Return the asset mode (an alias of ``mode``)."""
        return self.mode

    @classmethod
    def cdn(cls) -> DocsAssets:
        """Use version-pinned public CDN assets for each supported UI."""
        return cls()

    @classmethod
    def urls(cls, js: str | Mapping[str, str], css: str | Mapping[str, str] | None = None) -> DocsAssets:
        """Use explicit bundle URLs, optionally selected by UI kind."""
        return cls(mode="urls", _js=js, _css=css)

    @classmethod
    def self_hosted(cls, prefix: str, directory: str | PathLike[str]) -> DocsAssets:
        """Locate bundles the application has already vendored in a directory."""
        if not isinstance(directory, (str, PathLike)) or (
            isinstance(directory, str) and not directory.strip()
        ):
            raise _config_error(
                "directory", "Self-hosted docs assets directory must be a non-empty filesystem path."
            )
        return cls(mode="self_hosted", prefix=prefix, directory=Path(directory))

    def js_url(self, kind: str) -> str:
        """Resolve a UI's JavaScript URL, failing if its mapping is absent."""
        _validate_asset_kind(kind)
        if self.mode == "cdn":
            return _CDN_ASSETS[kind][0]
        if self.mode == "self_hosted":
            return f"{(self.prefix or '').rstrip('/')}/{_SELF_HOSTED_FILES[kind][0]}"
        if isinstance(self._js, str):
            return self._js
        if self._js is None or kind not in self._js:
            raise _config_error(
                "js", f"No JavaScript asset URL is configured for {kind}.", reason="docs_asset_missing"
            )
        return self._js[kind]

    def css_url(self, kind: str) -> str | None:
        """Resolve a UI's optional external stylesheet URL."""
        _validate_asset_kind(kind)
        if self.mode == "cdn":
            return _CDN_ASSETS[kind][1]
        if self.mode == "self_hosted":
            filename = _SELF_HOSTED_FILES[kind][1]
            return f"{(self.prefix or '').rstrip('/')}/{filename}" if filename else None
        if isinstance(self._css, str):
            return self._css
        return self._css.get(kind) if self._css is not None else None

    def validate_for(self, kinds: Iterable[str]) -> None:
        """Validate all selected UI bundles during application construction."""
        for kind in kinds:
            self.js_url(kind)
            self.css_url(kind)

"""Startup-built OpenAPI contracts, document groups and documentation UIs."""

from __future__ import annotations

import copy
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Literal, TypeVar

from ._openapi._ui import DocsAssets, DocsUI
from .exceptions import OpenAPISchemaError

_K = TypeVar("_K")


def _invalid(reason: str, message: str, **detail: Any) -> OpenAPISchemaError:
    return OpenAPISchemaError(message, detail={"reason": reason, **detail})


def _path(value: Any, field_name: str, *, optional: bool = False) -> None:
    if optional and value is None:
        return
    if (
        not isinstance(value, str)
        or not value.startswith("/")
        or any(char in value for char in ("?", "#", "{", "}", "\\"))
        or any(ord(char) < 32 or ord(char) == 127 for char in value)
    ):
        raise _invalid("invalid_config", f"{field_name} must be a static absolute URL path", field=field_name)


def _mapping(value: Mapping[_K, Any] | None) -> Mapping[_K, Any] | None:
    return MappingProxyType(copy.deepcopy(dict(value))) if value is not None else None


@dataclass(frozen=True)
class RouteInfo:
    """A compiled HTTP operation supplied to naming, filters and transformers."""

    controller: type | None
    handler: Callable[..., Any]
    method: str
    path_template: str
    name: str | None = None
    versions: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()
    module: type | None = None


@dataclass(frozen=True)
class OpenAPIIssue:
    """An actionable document issue collected before strict-mode validation."""

    route: str
    method: str
    location: str
    reason: str
    type_repr: str = ""
    message: str = ""

    def to_dict(self) -> dict[str, str]:
        return {
            "route": self.route,
            "method": self.method,
            "location": self.location,
            "reason": self.reason,
            "type": self.type_repr,
            "message": self.message,
        }


@dataclass(frozen=True)
class OpenAPIDocument:
    """Describe an additional OpenAPI document filtered over compiled routes.

    ``versions=("2",)`` selects the routes of those API versions plus the version-neutral ones
    (apps with ``versioning=``).
    """

    url: str
    info: Mapping[str, Any] | None = None
    include: Callable[[RouteInfo], bool] | None = None
    tags: Sequence[str] = ()
    modules: Sequence[type] = ()
    versions: Sequence[str] = ()

    def __post_init__(self) -> None:
        _path(self.url, "document.url")
        if self.include is not None and not callable(self.include):
            raise _invalid("invalid_config", "document.include must be callable", field="include")
        if self.info is not None and not isinstance(self.info, Mapping):
            raise _invalid("invalid_config", "document.info must be a mapping", field="info")
        object.__setattr__(self, "info", _mapping(self.info))
        for name in ("tags", "modules", "versions"):
            values = getattr(self, name)
            if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
                raise _invalid("invalid_config", f"document.{name} must be a sequence", field=name)
            expected = type if name == "modules" else str
            if any(not isinstance(value, expected) for value in values):
                raise _invalid("invalid_config", f"document.{name} contains an invalid value", field=name)
            object.__setattr__(self, name, tuple(values))


@dataclass(frozen=True)
class WebhookSpec:
    """Describe an outbound callback payload in the OpenAPI webhooks section."""

    name: str
    payload: Any
    method: str = "POST"
    description: str | None = None
    responses: Mapping[int | str, Any] | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name or any(ord(c) < 32 for c in self.name):
            raise _invalid("invalid_config", "webhook.name must be a nonempty string", field="name")
        if not isinstance(self.method, str) or self.method.upper() not in {
            "GET",
            "PUT",
            "POST",
            "DELETE",
            "OPTIONS",
            "HEAD",
            "PATCH",
            "TRACE",
        }:
            raise _invalid("invalid_config", "webhook.method must be an HTTP operation", field="method")
        if self.responses is not None and not isinstance(self.responses, Mapping):
            raise _invalid("invalid_config", "webhook.responses must be a mapping", field="responses")
        object.__setattr__(self, "method", self.method.upper())
        object.__setattr__(self, "responses", _mapping(self.responses))


@dataclass(frozen=True)
class OpenAPIConfig:
    """Configure cached OpenAPI generation and documentation endpoints.

    Build at factory time whenever a document or UI URL is enabled. Disabled
    docs build lazily on the first explicit ``app.openapi()`` call. A ``{version}``
    placeholder in ``url`` (``"/openapi/{version}.json"``) serves one document per
    API version of an app with ``versioning=``. Strict mode
    is opt-in in 1.x; otherwise document issues are logged and retained on the
    app. Existing factory OpenAPI kwargs remain supported, but cannot be mixed
    with this object.
    """

    info: Mapping[str, Any] | None = None
    url: str | None = "/openapi.json"
    strict: bool = False
    operation_ids: Literal["controller_method", "method"] | Callable[[RouteInfo], str] = "controller_method"
    component_names: Literal["short", "qualified"] | Callable[[type], str] = "short"
    error_responses: Literal["auto", "declared", "none"] = "auto"
    include_500: bool = False
    servers: Sequence[Mapping[str, Any]] = ()
    security_schemes: Mapping[str, Any] | None = None
    tags: Sequence[Mapping[str, Any]] = ()
    ui: Sequence[DocsUI] = field(default_factory=lambda: (DocsUI("swagger", path="/docs"),))
    assets: DocsAssets = field(default_factory=DocsAssets.cdn)
    webhooks: Sequence[WebhookSpec] = ()
    documents: Sequence[OpenAPIDocument] = ()
    transformers: Sequence[Callable[[dict[str, Any], OpenAPIContext], None]] = ()
    build: Literal["startup", "lazy"] | None = None

    def __post_init__(self) -> None:
        # ``"/openapi/{version}.json"`` stands for one document per API version (``versioning=``).
        placeholder = isinstance(self.url, str) and self.url.count("{version}") == 1
        _path(self.url.replace("{version}", "0") if placeholder else self.url, "openapi.url", optional=True)  # type: ignore[union-attr]
        for name in ("strict", "include_500"):
            if type(getattr(self, name)) is not bool:
                raise _invalid("invalid_config", f"openapi.{name} must be bool", field=name)
        for name, options in (
            ("operation_ids", ("controller_method", "method")),
            ("component_names", ("short", "qualified")),
        ):
            value = getattr(self, name)
            if not callable(value) and value not in options:
                raise _invalid("invalid_config", f"openapi.{name} is invalid", field=name)
        if self.error_responses not in ("auto", "declared", "none"):
            raise _invalid(
                "invalid_config",
                "openapi.error_responses must be auto, declared or none",
                field="error_responses",
            )
        if self.build not in (None, "startup", "lazy"):
            raise _invalid("invalid_config", "openapi.build must be startup or lazy", field="build")
        if not isinstance(self.assets, DocsAssets):
            raise _invalid("invalid_config", "openapi.assets must be DocsAssets", field="assets")
        for name in ("info", "security_schemes"):
            value = getattr(self, name)
            if value is not None and not isinstance(value, Mapping):
                raise _invalid("invalid_config", f"openapi.{name} must be a mapping", field=name)
            object.__setattr__(self, name, _mapping(value))
        for name, expected in (
            ("ui", DocsUI),
            ("webhooks", WebhookSpec),
            ("documents", OpenAPIDocument),
            ("transformers", None),
            ("servers", Mapping),
            ("tags", Mapping),
        ):
            values = getattr(self, name)
            if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
                raise _invalid("invalid_config", f"openapi.{name} must be a sequence", field=name)
            if any(
                not (callable(value) if expected is None else isinstance(value, expected)) for value in values
            ):
                raise _invalid("invalid_config", f"openapi.{name} contains an invalid value", field=name)
            snapshot = (
                tuple(_mapping(value) for value in values) if name in ("servers", "tags") else tuple(values)
            )
            object.__setattr__(self, name, snapshot)
        if self.ui and self.url is None and any(item.document is None for item in self.ui):
            raise _invalid(
                "invalid_config", "a docs UI needs an OpenAPI URL or an explicit document", field="url"
            )
        urls = ([self.url] if self.url is not None else []) + [item.url for item in self.documents]
        urls += [item.path for item in self.ui]
        if len(set(urls)) != len(urls):
            raise _invalid("duplicate_document_url", "OpenAPI document and UI paths must be unique")


@dataclass(frozen=True)
class OpenAPIContext:
    """Startup transformer context; contains no live request or global registry."""

    routes: tuple[RouteInfo, ...]
    type_compiler: Any
    config: OpenAPIConfig


__all__ = [
    "OpenAPIConfig",
    "DocsUI",
    "DocsAssets",
    "OpenAPIDocument",
    "WebhookSpec",
    "RouteInfo",
    "OpenAPIContext",
    "OpenAPIIssue",
]

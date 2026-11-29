"""Startup-built AsyncAPI 3.0 contracts for WebSocket gateways.

``LaurenFactory.create(AppModule, asyncapi=AsyncAPIConfig())`` serves the
document ``app.asyncapi()`` returns, built once from the compiled gateways
(``@ws_controller``, ``@on_message``, ``@emits``) with the same schema registry
the OpenAPI document uses, plus an optional documentation page.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from ._openapi._ui import DocsAssets
from .openapi import OpenAPIIssue, _invalid, _mapping, _path

#: An issue collected while building the document (``route`` is the channel address).
AsyncAPIIssue = OpenAPIIssue


@dataclass(frozen=True)
class AsyncAPIConfig:
    """Configure the cached AsyncAPI 3.0 document and its documentation page.

    ``url`` serves the JSON document and ``docs_url`` the AsyncAPI web component
    page that renders it (``None`` disables either; a page needs the document).
    The document is built when the factory runs whenever one of them is set, and
    lazily on the first ``app.asyncapi()`` call otherwise. With ``strict=True``
    a gateway the generator cannot describe fails ``LaurenFactory.create`` with
    :class:`~lauren.exceptions.OpenAPISchemaError`; the 1.x default logs the
    issues and keeps them on ``app.asyncapi_issues``.

    ``info`` falls back to the OpenAPI ``info``; ``servers`` is AsyncAPI's
    ``{name: {"host": ..., "protocol": "ws", ...}}`` map; ``security_schemes``
    falls back to the OpenAPI ``security_schemes`` and is converted to AsyncAPI
    scheme types. ``assets`` locates the web component bundle (CDN or explicit
    URLs; self-hosted directories are not served here). ``transformers`` mutate
    the finished document.
    """

    info: Mapping[str, Any] | None = None
    url: str | None = "/asyncapi.json"
    docs_url: str | None = "/asyncapi"
    strict: bool = False
    servers: Mapping[str, Mapping[str, Any]] | None = None
    security_schemes: Mapping[str, Any] | None = None
    component_names: Literal["short", "qualified"] | Callable[[type], str] = "short"
    assets: DocsAssets = field(default_factory=DocsAssets.cdn)
    transformers: Sequence[Callable[[dict[str, Any], AsyncAPIContext], None]] = ()
    build: Literal["startup", "lazy"] | None = None

    def __post_init__(self) -> None:
        _path(self.url, "asyncapi.url", optional=True)
        _path(self.docs_url, "asyncapi.docs_url", optional=True)
        if type(self.strict) is not bool:
            raise _invalid("invalid_config", "asyncapi.strict must be bool", field="strict")
        if not callable(self.component_names) and self.component_names not in ("short", "qualified"):
            raise _invalid("invalid_config", "asyncapi.component_names is invalid", field="component_names")
        if self.build not in (None, "startup", "lazy"):
            raise _invalid("invalid_config", "asyncapi.build must be startup or lazy", field="build")
        if not isinstance(self.assets, DocsAssets):
            raise _invalid("invalid_config", "asyncapi.assets must be DocsAssets", field="assets")
        if self.assets.mode == "self_hosted":
            raise _invalid(
                "invalid_config",
                "asyncapi.assets supports DocsAssets.cdn() or DocsAssets.urls(...); serve a self-hosted "
                "bundle from a static route and pass its URL with DocsAssets.urls",
                field="assets",
            )
        for name in ("info", "security_schemes"):
            value = getattr(self, name)
            if value is not None and not isinstance(value, Mapping):
                raise _invalid("invalid_config", f"asyncapi.{name} must be a mapping", field=name)
            object.__setattr__(self, name, _mapping(value))
        if self.servers is not None:
            if not isinstance(self.servers, Mapping) or any(
                not isinstance(name, str) or not isinstance(server, Mapping)
                for name, server in self.servers.items()
            ):
                raise _invalid(
                    "invalid_config", "asyncapi.servers must map names to mappings", field="servers"
                )
            object.__setattr__(
                self, "servers", _mapping({name: dict(server) for name, server in self.servers.items()})
            )
        transformers = self.transformers
        if isinstance(transformers, (str, bytes)) or not isinstance(transformers, Sequence):
            raise _invalid("invalid_config", "asyncapi.transformers must be a sequence", field="transformers")
        if any(not callable(item) for item in transformers):
            raise _invalid(
                "invalid_config", "asyncapi.transformers contains a non-callable", field="transformers"
            )
        object.__setattr__(self, "transformers", tuple(transformers))
        if self.docs_url is not None and self.url is None:
            raise _invalid(
                "invalid_config", "an AsyncAPI docs page needs an AsyncAPI document URL", field="url"
            )
        if self.url is not None and self.url == self.docs_url:
            raise _invalid("duplicate_document_url", "AsyncAPI document and docs page paths must differ")


@dataclass(frozen=True)
class AsyncAPIContext:
    """Startup transformer context: the app's gateways and its type compiler."""

    gateways: tuple[Any, ...]
    type_compiler: Any
    config: AsyncAPIConfig


__all__ = ["AsyncAPIConfig", "AsyncAPIContext", "AsyncAPIIssue"]

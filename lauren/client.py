"""Typed API clients: call a Lauren app's handlers by reference, in-process or over HTTP.

* :class:`ApiClient` / :class:`SyncApiClient` — ``await api.call(UserController.get_user, id=42)``
  returns the **declared** return type (models, ``Created`` / ``NoContent`` wrappers, streams of
  items); the server's own error classes are re-raised from error envelopes, ``ApiError`` for
  anything else. Parameters are bound by handler parameter name through the app's compiled
  extraction plans, so list parameters repeat their key, headers use their wire names and uploads
  become multipart — exactly what the server reads back.
* :class:`Transport` — ``send(RawRequest) -> RawResponse``; :class:`InProcessTransport`
  (``lauren.testing`` clients, no sockets) and :class:`HttpxTransport` (``httpx`` is optional,
  ``pip install "lauren[client]"``) ship with it.
* :func:`build_contract` / :class:`ClientContract` — the JSON contract of an app for consumers that
  cannot import it (``ApiClient.from_contract``) and for generators; :func:`generate_python_client`
  writes a standalone typed package from the OpenAPI document and :func:`lauren_extensions` adds the
  ``x-lauren-*`` vendor extensions generators read.

The route plan behind a call is :func:`lauren.reflect.get_route_plan`.
"""

from __future__ import annotations

# The package before the submodules ``_client`` uses: one import-lock order for every thread.
from . import reflect as _reflect  # noqa: F401
from ._client._client import ApiClient, SyncApiClient
from ._client._codegen import ClientDrift, GeneratedClient, generate_python_client
from ._client._contract import ClientContract, build_contract
from ._client._decode import ApiStream, SyncApiStream
from ._client._extensions import lauren_extensions
from ._client._transports import (
    HttpxTransport,
    InProcessTransport,
    SyncHttpxTransport,
    SyncInProcessTransport,
)
from ._client._wire import ApiError, RawRequest, RawResponse, SyncTransport, Transport

__all__ = [
    "ApiClient",
    "ApiError",
    "ApiStream",
    "ClientContract",
    "ClientDrift",
    "GeneratedClient",
    "HttpxTransport",
    "InProcessTransport",
    "RawRequest",
    "RawResponse",
    "SyncApiClient",
    "SyncApiStream",
    "SyncHttpxTransport",
    "SyncInProcessTransport",
    "SyncTransport",
    "Transport",
    "build_contract",
    "generate_python_client",
    "lauren_extensions",
]

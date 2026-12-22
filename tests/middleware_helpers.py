"""Shared test helpers.

Provides a tiny ``build_request`` factory so unit tests can exercise
each middleware's ``dispatch`` method directly without spinning up the
ASGI runtime. For full end-to-end coverage the integration tests use
the framework's :class:`lauren.testing.TestClient`.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from lauren import Request, Response
from lauren.types import ClientInfo, Headers, ServerInfo


def build_request(
    method: str = "GET",
    path: str = "/",
    headers: dict[str, str] | None = None,
    *,
    client_host: str | None = "127.0.0.1",
    raw_query_string: bytes = b"",
    scheme: str = "http",
    body_chunks: list[bytes] | None = None,
) -> Request:
    """Build a Request directly from the framework's constructor."""
    receive = None
    if body_chunks is not None:
        messages = [
            {"type": "http.request", "body": chunk, "more_body": index < len(body_chunks) - 1}
            for index, chunk in enumerate(body_chunks)
        ]

        async def receive() -> dict[str, Any]:
            return messages.pop(0)

    hdr_list = [(k.lower(), v) for k, v in (headers or {}).items()]
    return Request(
        method=method,
        path=path,
        raw_query_string=raw_query_string,
        headers=Headers(hdr_list),
        client=ClientInfo(host=client_host, port=12345),
        server=ServerInfo(host="testserver", port=80),
        scheme=scheme,
        receive=receive,
    )


async def passthrough(request: Request) -> Response:
    """Default ``call_next`` for tests — returns a 200 JSON response."""
    return Response.json({"ok": True})


def call_next_returning(
    response: Response,
) -> Callable[[Request], Awaitable[Response]]:
    """Build a ``call_next`` that returns the given response."""

    async def _cn(request: Request) -> Response:
        return response

    return _cn

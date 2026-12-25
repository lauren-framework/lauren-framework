"""Requests with a path exactly as given: ``TestClient`` normalises it like a browser."""

from __future__ import annotations

import asyncio
from typing import Any
from urllib.parse import unquote


def raw_get(app: Any, path: str, *, root_path: str = "") -> tuple[int, dict[str, str]]:
    """``GET`` the percent-encoded ``path``; returns the status and the headers of the response."""
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": unquote(path),
        "raw_path": path.encode("latin-1"),
        "query_string": b"",
        "root_path": root_path,
        "headers": [(b"host", b"shop.example")],
        "client": ("203.0.113.9", 4000),
        "server": ("127.0.0.1", 80),
        "state": {},
    }
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    asyncio.run(app(scope, receive, send))
    headers = {name.decode(): value.decode("latin-1") for name, value in sent[0]["headers"]}
    return sent[0]["status"], headers

"""The built-in transports: in-process (``lauren.testing`` clients) and HTTP (httpx, imported lazily)."""

from __future__ import annotations

from typing import Any

from ._wire import RawRequest, RawResponse

__all__ = ["HttpxTransport", "InProcessTransport", "SyncHttpxTransport", "SyncInProcessTransport"]

_HTTPX_HINT = (
    "the HTTP transport needs httpx, which lauren does not install by default; "
    'install it with `pip install "lauren[client]"` (or `pip install httpx`)'
)


def _require_httpx() -> Any:
    try:
        import httpx
    except ImportError:
        raise ImportError(_HTTPX_HINT) from None
    return httpx


def _headers(response: Any) -> list[tuple[str, str]]:
    return [(str(name), str(value)) for name, value in response.headers.multi_items()]


def _status(response: Any) -> int:
    return int(response.status_code)


def _request_kwargs(request: RawRequest) -> dict[str, Any]:
    kwargs: dict[str, Any] = {"headers": list(request.headers)}
    if request.body:
        kwargs["content"] = request.body
    if request.timeout is not None:
        kwargs["timeout"] = request.timeout
    return kwargs


# ---------------------------------------------------------------------------
# In-process
# ---------------------------------------------------------------------------


class InProcessTransport:
    """Drives a Lauren app on the **current** event loop through :class:`~lauren.testing.AsyncTestClient`.

    No sockets: requests go through the app's ASGI callable, lifespan included
    (``async with`` starts and stops it). Pass ``client=`` to share an
    ``AsyncTestClient`` that already drives the app (its lifecycle then stays with
    its owner); other keyword options go to a new ``AsyncTestClient``.
    """

    def __init__(self, app: Any = None, *, client: Any = None, **options: Any) -> None:
        from ..testing import AsyncTestClient

        if client is None and app is None:
            raise TypeError("InProcessTransport needs an app or an AsyncTestClient (client=)")
        self._owns = client is None
        self.client: AsyncTestClient = client if client is not None else AsyncTestClient(app, **options)

    async def __aenter__(self) -> InProcessTransport:
        if self._owns:
            await self.client.__aenter__()
        return self

    async def __aexit__(self, *exc_info: Any) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Shut the app down when this transport started it."""
        if self._owns:
            await self.client.aclose()

    async def send(self, request: RawRequest) -> RawResponse:
        kwargs = _request_kwargs(request)
        if request.stream:
            manager = self.client.stream(request.method, request.target, **kwargs)
            opened = await manager.__aenter__()

            async def close() -> None:
                await manager.__aexit__(None, None, None)

            return RawResponse(_status(opened), _headers(opened), aiter=opened.aiter_bytes(), aclose=close)
        response = await self.client.request(request.method, request.target, **kwargs)
        return RawResponse(_status(response), response.headers.multi_items(), response.content)


class SyncInProcessTransport:
    """The blocking in-process transport on :class:`~lauren.testing.TestClient`'s persistent loop."""

    def __init__(self, app: Any = None, *, client: Any = None, **options: Any) -> None:
        from ..testing import TestClient

        if client is None and app is None:
            raise TypeError("SyncInProcessTransport needs an app or a TestClient (client=)")
        self._owns = client is None
        self.client: TestClient = client if client is not None else TestClient(app, **options)
        self._entered = False

    def __enter__(self) -> SyncInProcessTransport:
        if self._owns and not self._entered:
            self.client.__enter__()
            self._entered = True
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.close()

    def close(self) -> None:
        """Shut the app down when this transport started it."""
        if self._owns:
            self.client.close()

    def send(self, request: RawRequest) -> RawResponse:
        kwargs = _request_kwargs(request)
        if request.stream:
            manager = self.client.stream(request.method, request.target, **kwargs)
            opened = manager.__enter__()

            def close() -> None:
                manager.__exit__(None, None, None)

            return RawResponse(_status(opened), _headers(opened), iter=opened.iter_bytes(), close=close)
        response = self.client.request(request.method, request.target, **kwargs)
        return RawResponse(_status(response), response.headers.multi_items(), response.content)


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------


def _url(base_url: str, request: RawRequest) -> str:
    return base_url.rstrip("/") + request.target


class HttpxTransport:
    """Sends requests over HTTP with ``httpx.AsyncClient`` (imported lazily, an optional dependency).

    ``base_url`` may carry a path prefix (``https://api.example.com/v1``). Give your
    own ``client`` for custom auth, proxies, retries or an ``httpx.ASGITransport``;
    it is then yours to close. Transport errors (``httpx.HTTPError``) propagate
    unchanged — they are not API errors.
    """

    def __init__(self, base_url: str, client: Any = None, **options: Any) -> None:
        httpx = _require_httpx()
        self.base_url = base_url
        self._owns = client is None
        self.client: Any = client if client is not None else httpx.AsyncClient(**options)

    async def __aenter__(self) -> HttpxTransport:
        return self

    async def __aexit__(self, *exc_info: Any) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Close the ``httpx`` client when this transport created it."""
        if self._owns:
            await self.client.aclose()

    async def send(self, request: RawRequest) -> RawResponse:
        built = self.client.build_request(
            request.method, _url(self.base_url, request), **_request_kwargs(request)
        )
        response = await self.client.send(built, stream=request.stream)
        if request.stream:
            return RawResponse(
                response.status_code, _headers(response), aiter=response.aiter_bytes(), aclose=response.aclose
            )
        return RawResponse(response.status_code, _headers(response), response.content)


class SyncHttpxTransport:
    """The blocking HTTP transport on ``httpx.Client``."""

    def __init__(self, base_url: str, client: Any = None, **options: Any) -> None:
        httpx = _require_httpx()
        self.base_url = base_url
        self._owns = client is None
        self.client: Any = client if client is not None else httpx.Client(**options)

    def __enter__(self) -> SyncHttpxTransport:
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.close()

    def close(self) -> None:
        """Close the ``httpx`` client when this transport created it."""
        if self._owns:
            self.client.close()

    def send(self, request: RawRequest) -> RawResponse:
        built = self.client.build_request(
            request.method, _url(self.base_url, request), **_request_kwargs(request)
        )
        response = self.client.send(built, stream=request.stream)
        if request.stream:
            return RawResponse(
                response.status_code, _headers(response), iter=response.iter_bytes(), close=response.close
            )
        return RawResponse(response.status_code, _headers(response), response.content)

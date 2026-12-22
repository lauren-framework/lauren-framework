"""Structured request-log (access-log) middleware.

Emits one record per request. By default it is a JSON line at ``INFO`` on the
``lauren.access`` logger; Python shows ``INFO`` records only once logging is configured
(for example with ``logging.basicConfig(level=logging.INFO)``).

Default fields: ``method``, ``path`` (without the query string, which may hold secrets),
``status``, ``duration_ms``, ``client``, ``request_id`` and ``route`` (the template, such
as ``/users/{id}``).

The record is written when the response is ready to be sent, so for a stream
``duration_ms`` does not include the body.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Callable, Iterable
from typing import Any

from ..decorators import middleware
from ..types import CallNext, Request, Response
from ..exceptions import HTTPError

from ._support import as_tuple, reject_async

logger = logging.getLogger("lauren.middlewares.request_log")

_DEFAULT_FIELDS = (
    "method",
    "path",
    "status",
    "duration_ms",
    "client",
    "request_id",
    "route",
)

#: nginx's "client closed request"; never sent, only logged.
_CANCELLED_STATUS = 499


def json_emit(
    *, logger_name: str = "lauren.access", level: int = logging.INFO
) -> Callable[[dict[str, Any]], None]:
    """Build an ``emit`` callable that logs each record as one line of JSON.

    Values JSON cannot represent are converted with ``str()``.
    """
    target = logging.getLogger(logger_name)

    def emit(record: dict[str, Any]) -> None:
        if target.isEnabledFor(level):
            target.log(level, "%s", json.dumps(record, default=str))

    return emit


def request_log(
    *,
    emit: Callable[[dict[str, Any]], None] | None = None,
    request_id_state_attr: str = "request_id",
    fields: str | Iterable[str] = _DEFAULT_FIELDS,
    extra_extractor: Callable[[Request, Response | None, float], dict[str, Any]] | None = None,
) -> type[Any]:
    """Build a configured request-log middleware class.

    Parameters
    ----------
    emit:
        Called with each record, on the event loop, so it must not block. Defaults to
        :func:`json_emit`.
    request_id_state_attr:
        Attribute on ``request.state`` that holds the request ID.
    fields:
        The default fields to keep.
    extra_extractor:
        ``(request, response, duration_seconds) -> dict`` with more fields. The response
        is ``None`` when the request ended with an exception.

    Notes
    -----
    A failing ``emit`` or ``extra_extractor`` is logged and never fails the request.
    """
    sink = json_emit() if emit is None else emit
    reject_async("request_log.emit", sink)
    if extra_extractor is not None:
        reject_async("request_log.extra_extractor", extra_extractor)
    wanted = frozenset(as_tuple(fields))

    def write(
        request: Request,
        response: Response | None,
        started: float,
        outcome: dict[str, Any] | None = None,
    ) -> None:
        duration = time.monotonic() - started
        record = _build_record(request, response, duration, request_id_state_attr, wanted)
        if outcome:
            record.update(outcome)
        if extra_extractor is not None:
            try:
                record.update(extra_extractor(request, response, duration))
            except Exception:
                record["extra_error"] = True
                logger.warning("request_log extra_extractor failed", exc_info=True)
        try:
            sink(record)
        except Exception:
            logger.warning("request_log emit failed", exc_info=True)

    async def dispatch(self: Any, request: Request, call_next: CallNext) -> Response:
        started = time.monotonic()
        try:
            response = await call_next(request)
        except asyncio.CancelledError:
            # The server gave up on the request, usually because the client left.
            write(request, None, started, {"status": _CANCELLED_STATUS, "cancelled": True})
            raise
        except Exception as exc:
            # Lauren renders an HTTPError with its own status and anything else as 500.
            status = exc.status_code if isinstance(exc, HTTPError) else 500
            write(request, None, started, {"status": status, "error": True})
            raise
        write(request, response, started)
        return response

    cls = type(
        "ConfiguredRequestLogMiddleware",
        (),
        {
            "dispatch": dispatch,
            "__doc__": "Request-log middleware configured by lauren.middlewares.request_log().",
        },
    )
    return middleware()(cls)


def _build_record(
    request: Request,
    response: Response | None,
    duration_seconds: float,
    state_attr: str,
    fields: frozenset[str],
) -> dict[str, Any]:
    record: dict[str, Any] = {}
    if "method" in fields:
        record["method"] = request.method
    if "path" in fields:
        record["path"] = request.path
    if "status" in fields and response is not None:
        record["status"] = response.status
    if "duration_ms" in fields:
        record["duration_ms"] = round(duration_seconds * 1000, 2)
    if "client" in fields:
        record["client"] = request.client.host or "anonymous"
    if "request_id" in fields:
        record["request_id"] = request.state.get(state_attr) or "-"
    if "route" in fields:
        record["route"] = request.get_route_template() or "-"
    return record


# Default-configured class.
RequestLogMiddleware = request_log()
RequestLogMiddleware.__name__ = "RequestLogMiddleware"
RequestLogMiddleware.__qualname__ = "RequestLogMiddleware"

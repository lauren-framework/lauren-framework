"""Request-logging middleware for Lauren applications.

1. **Resolve the request id.** The inbound header (``x-request-id`` by default) is
   used when it is a safe value, otherwise an id is generated. The id is echoed on
   the response.
2. **Bind it.** Every line logged for the request carries the id, provided the
   :class:`~lauren.logging.LoggingConfig` includes a
   :class:`~lauren.logging.ContextvarsProcessor`. That covers streamed bodies and
   background tasks, and the id is the framework's own
   ``current_context().request_id``.
3. **Emit one summary line** per request: ``method``, ``path``, ``route``,
   ``status`` and ``duration_ms``, at INFO, WARN (4xx) or ERROR (5xx). For a streamed
   response it is written when the stream ends.

Usage
-----

.. code-block:: python

    from lauren import LaurenFactory, module
    from lauren.logging import (
        ConsoleBackend,
        ContextvarsProcessor,
        LoggingConfig,
        LoggingModule,
        request_logging,
    )

    LogModule = LoggingModule.for_root(
        LoggingConfig(
            backend=ConsoleBackend(),
            processors=[ContextvarsProcessor()],
        )
    )

    @module(imports=[LogModule], controllers=[...])
    class AppModule: ...

    app = LaurenFactory.create(
        AppModule,
        global_middlewares=[request_logging()],
    )

The factory returns a freshly-decorated middleware class. Two
``request_logging(...)`` calls produce independent classes, which is
what Lauren's strict-inheritance rule expects.
"""

from __future__ import annotations

import asyncio
import contextvars
import re
import time
from collections.abc import AsyncIterator, Callable
from contextlib import suppress
from typing import Any

from .._context import assign_request_id, current_context
from ..decorators import middleware
from . import LogLevel
from .context import bind_context, reset_context
from .service import LoggingService

#: The status logged when the request was cancelled before a response existed (nginx's
#: "client closed request"; it never goes on the wire).
_CLIENT_CLOSED = 499

# The rule lauren applies to inbound ids: they end up in log lines and in headers.
_SAFE_ID = re.compile(r"[A-Za-z0-9._:-]{1,128}")

# Parameters of the logger methods that a summary field may not shadow.
_RESERVED = frozenset({"self", "message", "exc"})

_LEVEL_METHODS = {
    LogLevel.DEBUG: "debug",
    LogLevel.VERBOSE: "verbose",
    LogLevel.INFO: "info",
    LogLevel.WARN: "warn",
    LogLevel.ERROR: "error",
    LogLevel.CRITICAL: "critical",
}


class _LoggedStream:
    """A response body that calls ``done(error, completed)`` once, when it is over."""

    def __init__(self, body: Any, done: Callable[[BaseException | None, bool], None]) -> None:
        self._body = body
        self._iterator: Any = None
        self._done: Callable[[BaseException | None, bool], None] | None = done

    def _finish(self, error: BaseException | None, completed: bool) -> None:
        done, self._done = self._done, None
        if done is not None:
            done(error, completed)

    def __aiter__(self) -> AsyncIterator[Any]:
        return self

    async def __anext__(self) -> Any:
        if self._iterator is None:
            self._iterator = aiter(self._body)
        try:
            return await anext(self._iterator)
        except StopAsyncIteration:
            self._finish(None, True)
            raise
        except asyncio.CancelledError:
            self._finish(None, False)
            raise
        except Exception as exc:
            self._finish(exc, False)
            raise

    async def aclose(self) -> None:
        """Close the wrapped body (the client left, or this is a HEAD request)."""
        try:
            body = self._body if self._iterator is None else self._iterator
            close = getattr(body, "aclose", None)
            if close is not None:
                await close()
        finally:
            self._finish(None, False)


def request_logging(
    *,
    header_name: str = "x-request-id",
    state_attr: str = "request_id",
    generator: Callable[[], str] | None = None,
    trust_inbound: bool = True,
    log_summary: bool = True,
    summary_level_2xx: LogLevel = LogLevel.INFO,
    summary_level_4xx: LogLevel = LogLevel.WARN,
    summary_level_5xx: LogLevel = LogLevel.ERROR,
    extra_extractor: Callable[[Any, Any, float], dict[str, Any]] | None = None,
) -> type:
    """Build a configured request-logging middleware class.

    Parameters
    ----------
    header_name:
        HTTP header read from the incoming request and written on
        the outgoing response. Default ``x-request-id``.
    state_attr:
        Attribute name to set on ``request.state``, and the key the id
        is logged under. Default ``request_id``.
    generator:
        Callable returning a fresh request id when there is no usable
        inbound one. By default the framework's request id is used: a
        32-char UUIDv4 hex, unless
        ``ObservabilityConfig(request_id_factory=...)`` says otherwise.
    trust_inbound:
        When ``True`` (default), use the inbound header's value when it is
        1 to 128 characters of ``[A-Za-z0-9._:-]``; anything else is
        replaced. Set ``False`` to never use the client's value. An id that
        a middleware further out (``request_id()``) already chose is kept.
    log_summary:
        When ``True`` (default), emit one log line per request, when the
        response is ready or, for a streamed one, when the stream ends.
    summary_level_2xx / summary_level_4xx / summary_level_5xx:
        Severity used for the summary line based on response status.
        Defaults: INFO / WARN / ERROR.
    extra_extractor:
        Optional callable ``(request, response, duration_seconds) ->
        dict``. The returned mapping is merged into the summary log
        line's extras. Use this for tenant ids, user ids, etc.
        ``response`` is ``None`` when the request failed. An error raised
        here is reported as ``extra_error=True``.
    """
    cfg_header = header_name.lower()
    cfg_state_attr = state_attr
    cfg_trust = bool(trust_inbound)
    cfg_log_summary = bool(log_summary)
    cfg_2xx = summary_level_2xx
    cfg_4xx = summary_level_4xx
    cfg_5xx = summary_level_5xx
    cfg_extra = extra_extractor

    def _level_for_status(status: int) -> LogLevel:
        if status >= 500:
            return cfg_5xx
        if status >= 400:
            return cfg_4xx
        return cfg_2xx

    def _summarise(
        log: Any,
        request: Any,
        response: Any,
        status: int,
        started: float,
        **fields: Any,
    ) -> None:
        if not cfg_log_summary:
            return
        duration = time.monotonic() - started
        summary: dict[str, Any] = {
            "method": getattr(request, "method", "?"),
            "path": getattr(request, "path", "?"),
            "status": status,
            "duration_ms": round(duration * 1000, 2),
        }
        context = current_context()
        if context is not None and context.route is not None:
            summary["route"] = context.route
        summary.update(fields)
        if cfg_extra is not None:
            try:
                summary.update(cfg_extra(request, response, duration))
            except Exception:
                summary["extra_error"] = True
        level = cfg_5xx if fields.get("error") else _level_for_status(status)
        emit = getattr(log, _LEVEL_METHODS.get(level, "info"))
        emit(
            "request",
            **{f"extra_{k}" if k in _RESERVED else str(k): v for k, v in summary.items()},
        )

    async def dispatch(self: Any, request: Any, call_next: Any) -> Any:
        rid = assign_request_id(
            request,
            header=cfg_header,
            state_attr=cfg_state_attr,
            trust=cfg_trust,
            accept=_SAFE_ID,
            generator=generator,
        )
        # A stand-in request in a test may not have ``state.set``.
        try:
            request.state.set(cfg_state_attr, rid)
        except Exception:
            with suppress(Exception):
                setattr(request.state, cfg_state_attr, rid)

        token = bind_context(**{cfg_state_attr: rid})
        started = time.monotonic()
        try:
            try:
                response = await call_next(request)
            except asyncio.CancelledError:
                # The client left, or the server is shutting down.
                _summarise(self._log, request, None, _CLIENT_CLOSED, started, cancelled=True)
                raise
            except Exception as exc:
                # An HTTPError becomes a response with its own status further out.
                status = getattr(exc, "status_code", None)
                _summarise(
                    self._log,
                    request,
                    None,
                    status if isinstance(status, int) else 500,
                    started,
                )
                raise

            # Echo the request id back on the response (don't override).
            with suppress(Exception):
                if not response.headers.get(cfg_header):
                    response = response.with_header(cfg_header, rid)

            status = getattr(response, "status", 0) or 0
            # A file is left alone: the server may send it without us (sendfile).
            body = getattr(response, "stream_body", None)
            if body is None or hasattr(response, "pathsend_path"):
                _summarise(self._log, request, response, status, started)
                return response

            log = self._log
            captured = contextvars.copy_context()

            def finished(error: BaseException | None, completed: bool) -> None:
                fields: dict[str, Any] = {"streamed": True, "completed": completed}
                if error is not None:
                    fields["error"] = type(error).__name__
                # In the request's own context: the body may be closed elsewhere.
                captured.run(lambda: _summarise(log, request, response, status, started, **fields))

            response._stream = _LoggedStream(body, finished)
            return response
        finally:
            # With a request context the binding ends with the request, after the streamed
            # body and the background tasks. Without one (``dispatch`` called directly)
            # nothing else would remove it.
            if current_context() is None:
                reset_context(token)

    def __init__(self, log: LoggingService) -> None:
        # The middleware is auto-marked as injectable by the @middleware
        # decorator, so its __init__ runs through DI. Taking
        # ``LoggingService`` here is exactly the path Lauren resolves
        # for any other middleware that wants to log.
        # Note: the parameter has NO default — Lauren's DI treats
        # parameters with defaults as optional (the default is used
        # if no provider is registered). For this middleware to be
        # useful the user MUST import LoggingModule into their app
        # module, so a missing LoggingService is a configuration bug
        # we want to surface at startup, not silently no-op.
        self._log = log

    cls = type(
        "ConfiguredRequestLoggingMiddleware",
        (),
        {
            "__init__": __init__,
            "dispatch": dispatch,
            "__doc__": "Lauren middleware produced by request_logging(...).",
        },
    )
    return middleware()(cls)


__all__ = ["request_logging"]

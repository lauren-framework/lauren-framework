"""Async-safe contextual logging via :mod:`contextvars`.

``service.bind(...)`` returns a child logger that has to be passed around. This
module covers the other case: a request id set once by a middleware that must appear
on every line logged anywhere in the request, including from helpers that never
received a logger.

* ``bind_context(request_id="abc", user_id=42)`` adds keys to the current task;
* ``clear_context()`` removes every binding;
* ``scope(...)`` binds for the duration of a ``with`` block;
* :class:`~lauren.logging.ContextvarsProcessor` copies the bindings onto each record.

Lifetime
--------

A binding made while serving a request belongs to that request. It is visible for
as long as the framework works on the request (the handler, a streamed body,
background tasks) and disappears when the request ends, so
nothing has to clear it and the next request cannot see it. A binding made outside a
request (at startup, in a script) lasts until it is reset or cleared.

:mod:`contextvars` semantics apply: ``asyncio.create_task`` and worker threads start
from a copy, so what they bind is not visible to the code that started them.
"""

from __future__ import annotations

import contextvars
from collections.abc import Generator
from contextlib import contextmanager
from typing import Any, NamedTuple

from .._context import current_context


class _Layer(NamedTuple):
    """Bindings made on behalf of one request context (or of none)."""

    #: Every visible binding, those inherited from ``below`` included.
    values: dict[str, Any]
    #: The framework context the bindings live and die with; ``None`` outside one.
    owner: Any | None
    #: What is visible again once ``owner`` is no longer current.
    below: _Layer | None


_LOG_CTX: contextvars.ContextVar[_Layer | None] = contextvars.ContextVar(
    "lauren_logging_context", default=None
)


def _is_within(owner: Any) -> bool:
    """Whether the current work is ``owner`` or derives from it.

    A background task or a WebSocket message has its own context, whose ``parent``
    chain leads back to the request or connection that caused it.
    """
    context = current_context()
    while context is not None:
        if context is owner:
            return True
        context = context.parent
    return False


def _visible() -> _Layer | None:
    """The topmost layer whose owner is still being served."""
    layer = _LOG_CTX.get()
    while layer is not None and layer.owner is not None and not _is_within(layer.owner):
        layer = layer.below
    return layer


def bind_context(**kwargs: Any) -> contextvars.Token[Any]:
    """Add ``kwargs`` to the current task's logging context.

    Returns a :class:`contextvars.Token` that callers can pass to
    :func:`reset_context` to undo this single binding while leaving
    earlier bindings in place. For request-scoped middleware the
    simpler :func:`clear_context` (or the :func:`scope` context
    manager) is usually enough.

    Example::

        async def handler(req):
            bind_context(request_id=req.headers["x-request-id"])
            await downstream()        # any log line in here picks it up

    Bindings are *additive*: calling ``bind_context(a=1)`` and then
    ``bind_context(b=2)`` results in ``{a: 1, b: 2}``. Re-binding the
    same key overwrites the previous value.
    """
    layer = _visible()
    owner = current_context()
    if layer is None:
        return _LOG_CTX.set(_Layer(dict(kwargs), owner, None))
    # Same owner: replace the layer. A nested one (a background task, a mounted
    # app): stack it, so the outer bindings survive when the inner work ends.
    below = layer.below if layer.owner is owner else layer
    return _LOG_CTX.set(_Layer({**layer.values, **kwargs}, owner, below))


def reset_context(token: contextvars.Token[Any]) -> None:
    """Roll back the context to the state before ``token`` was created."""
    _LOG_CTX.reset(token)


def clear_context() -> None:
    """Clear *all* bindings on the current task's context.

    Idempotent — calling it on an already-empty context is a no-op.
    """
    _LOG_CTX.set(None)


def get_context() -> dict[str, Any]:
    """Return a copy of the current task's logging context.

    The returned dict is a shallow copy so callers cannot accidentally
    mutate the contextvar's stored value.
    """
    layer = _visible()
    return dict(layer.values) if layer is not None else {}


@contextmanager
def scope(**kwargs: Any) -> Generator[None]:
    """Bind ``kwargs`` for the duration of the ``with`` block.

    Restores the previous context on exit, even if the block raised.
    It is an ordinary (not async) context manager: write ``with``, also inside
    a coroutine. For bindings that should last for the whole request, use
    :func:`bind_context`.

    Example::

        with scope(operation="charge", customer=42):
            log.info("starting")
            do_work()
            log.info("done")
    """
    token = bind_context(**kwargs)
    try:
        yield
    finally:
        reset_context(token)


__all__ = [
    "bind_context",
    "clear_context",
    "get_context",
    "reset_context",
    "scope",
]

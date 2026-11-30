# Request Context

The request context, request ids, trace propagation and the instrumentation events.
See the [Request Context & Observability guide](../guides/observability.md) for the
teaching story; events are also listed in [Signals](signals.md).

## Accessing the context

::: lauren.current_context

::: lauren.require_context

::: lauren.RequestContext

## Configuration

::: lauren.ObservabilityConfig

`LaurenFactory.create(..., observability=ObservabilityConfig(...))` (and the same keyword on
`Lauren(...)`). An invalid value raises `StartupError` with `detail["reason"] == "observability_config"`
and `detail["field"]`.

## Trace context

::: lauren.TraceContext

## Jobs and commands

`LaurenApp.context_scope(kind="job", *, name="", request_id=None, traceparent=None, tracestate=None, route=None, handler=None, baggage=None)`
returns a block usable with `with` and `async with` that makes a `RequestContext` current for work
that is not a request (a job, a command, a queue consumer) and resets the slot on exit.

## Events

::: lauren.RequestRouted

::: lauren.RequestFinished

::: lauren.WebSocketConnected

::: lauren.WebSocketMessageHandled

::: lauren.WebSocketClosed

`RequestReceived`, `RequestComplete` and the `BackgroundTask*` events gained a `context` field
(and `RequestComplete` a `route`); see [Signals](signals.md).

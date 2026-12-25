# Signals

POSIX signal integration and application shutdown hooks.

::: lauren.SignalBus

## Lifecycle events

::: lauren.LifecycleEvent

::: lauren.StartupBegin

::: lauren.StartupComplete

::: lauren.RequestReceived

::: lauren.RequestRouted

::: lauren.RequestComplete

::: lauren.RequestFinished

::: lauren.ShutdownBegin

## WebSocket events

::: lauren.WebSocketConnected

::: lauren.WebSocketMessageHandled

::: lauren.WebSocketClosed

## Background task events

::: lauren.BackgroundTaskStarted

::: lauren.BackgroundTaskComplete

::: lauren.BackgroundTaskFailed

## Event bus events

::: lauren.EventHandlerFailed

## Hosted service and job events

::: lauren.HostedServiceStarted

::: lauren.HostedServiceStopped

::: lauren.HostedServiceFailed

::: lauren.JobStarted

::: lauren.JobCompleted

::: lauren.JobFailed

::: lauren.JobSkipped

## Lifecycle state and health events

::: lauren.AppLifecycleState

::: lauren.LifecycleStateChanged

::: lauren.HealthChanged

## Running under hypercorn

::: lauren.servers.serve_hypercorn

Import it from `lauren.servers`; it is not part of `import lauren`, and hypercorn is only
imported when it is called. See
[Servers that close the connections first](../guides/websockets.md#servers-that-close-the-connections-first).

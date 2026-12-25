# WebSockets

First-class WebSocket support via `@ws_controller` gateways.

## Gateway decorators

::: lauren.ws_controller

::: lauren.on_connect

::: lauren.on_message

::: lauren.on_disconnect

::: lauren.on_error

## Replies, events and limits

::: lauren.WsReply

::: lauren.emits

::: lauren.WsLimits

::: lauren.WsShutdown

::: lauren.WsConcurrency

## Wire protocols

::: lauren.WsProtocol

::: lauren.JsonEnvelopeProtocol

::: lauren.RawTextProtocol

::: lauren.SocketIOProtocol

::: lauren.InboundFrame

## AsyncAPI

::: lauren.AsyncAPIConfig

## WebSocket object

::: lauren.WebSocket

## Broadcast

::: lauren.BroadcastGroup

## Socket.IO

::: lauren.socketio_controller

::: lauren.on_socketio_event

::: lauren.SocketIOConnection

::: lauren.socketio.SocketIORecovery

## Guards & Interceptors

See [Reference → Reflect](reflect.md) for `WsConnectionContext`,
`WsMessageContext`, `WsUpgradeRequest`, and the metadata readers used by the WS
guard/interceptor pipeline.

## Exceptions

::: lauren.WebSocketError

::: lauren.WebSocketDisconnect

::: lauren.WebSocketValidationError

::: lauren.WebSocketRouteNotFoundError

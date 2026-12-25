# Types

Core request/response types and state containers.

## Request & Response

::: lauren.Request

::: lauren.Response

::: lauren.Headers

::: lauren.MutableHeaders

::: lauren.ClientInfo

::: lauren.ServerInfo

::: lauren.URL

## Deadlines

The request's time budget, injected as a handler parameter
(see [Request Deadlines & Client Disconnects](../guides/request-deadlines.md)).

::: lauren.Deadline
## HTTP caching & file delivery

Validators, conditional requests and ranges — see
[Conditional Requests & Cache-Control](../guides/conditional-requests.md) and
[File Responses & XML](../guides/file-responses.md).

::: lauren.FileResponse

::: lauren.http_caching.Preconditions

## Early hints

Guide: [103 Early Hints](../guides/early-hints.md).

::: lauren.Link

## Body types

::: lauren.ByteStream

::: lauren.UploadFile

## Middleware / Guard / Interceptor types

::: lauren.CallNext

::: lauren.CallHandler

::: lauren.MiddlewareProtocol

::: lauren.GuardProtocol

::: lauren.InterceptorProtocol

::: lauren.ExecutionContext

## State

::: lauren.State

::: lauren.AppState

## Configuration

::: lauren.DebugConfig

## Scope

::: lauren.Scope

# Client

Typed API clients: call a Lauren app's route handlers by reference and get the declared types back.
Everything below is importable from `lauren.client`; the teaching story — binding, decoding, errors,
streams, contracts, code generation and drift checks — is in the
[Typed API Clients guide](../guides/typed-clients.md).

## ApiClient

::: lauren.client.ApiClient

::: lauren.client.SyncApiClient

::: lauren.client.ApiStream

::: lauren.client.SyncApiStream

## Errors

::: lauren.client.ApiError

The server's own error classes are rebuilt with `LaurenError.from_payload` (see the
[Error Catalog](errors.md)); `ApiError` carries the codes the client cannot map and the client-side
`undeclared_status` / `response_decode_error` conditions.

## Transports

::: lauren.client.Transport

::: lauren.client.RawRequest

::: lauren.client.RawResponse

::: lauren.client.InProcessTransport

::: lauren.client.HttpxTransport

::: lauren.client.SyncHttpxTransport

::: lauren.client.SyncInProcessTransport

::: lauren.client.SyncTransport

## Contracts and generation

::: lauren.client.build_contract

::: lauren.client.ClientContract

::: lauren.client.generate_python_client

::: lauren.client.GeneratedClient

::: lauren.client.ClientDrift

::: lauren.client.lauren_extensions

## Route plans

The read-only route view the client is built on is documented with the
[reflect API](reflect.md#route-plans-before-startup).

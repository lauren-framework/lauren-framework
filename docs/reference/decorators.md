# Decorators

All user-facing class and method decorators exported by the framework.

## Module system

::: lauren.module

`@module(...)` also owns a URL namespace and a policy stack: `prefix=`, `guards=`,
`interceptors=`, `middlewares=`, `exception_handlers=`, `tags=`, `metadata=`,
`on_disconnect=` and `timeout=` apply to every route of the module's own controllers
and are validated at decoration time like the `use_*` decorators. The path pipeline,
the merge rules and the `RouterModule` / `Route` routing tree are in
[Module Routing & Layered Policies](../guides/module-routing.md).

::: lauren.RouterModule

::: lauren.Route

::: lauren.controller

::: lauren.injectable

## HTTP route decorators

Every verb decorator takes the same options, validated at decoration time
(`DecoratorUsageError` with `detail={"decorator", "target", "option", "reason"}`):
`status_code`, `response_validation`, `response_headers` (see
[Response Contracts](../guides/response-contracts.md)) and `consumes`,
`produces`, `max_body_size` (see
[Content Negotiation & Body Limits](../guides/content-negotiation.md)).
`@controller(..., consumes=..., produces=..., max_body_size=...)` sets the
defaults of its routes.

`on_disconnect="continue" | "cancel"` and `timeout=` (seconds; `None` opts out of
the level above) decide what a client disconnect does to a route and how long it
may run (504 `request_timeout`); a controller sets the defaults of its routes and
`LaurenFactory.create(on_disconnect=..., default_timeout=...)` those of the app. See
[Request Deadlines & Client Disconnects](../guides/request-deadlines.md).

`on_shutdown="end" | "finish"` on a verb decides whether a streaming response is ended
or may finish when the app shuts down. Set `"end"` for an endless feed; without it, only
channel streams end and any other may finish. See
[Server-Sent Events](../guides/server-sent-events.md#when-the-app-shuts-down).

Every verb accepts `name=` for [named-route URL generation](../guides/urls-and-proxies.md#naming-routes).
`@controller(name=...)` and `@module(name=...)` namespace explicit route names;
`@ws_controller(name=...)` names a WebSocket gateway. All names are checked
when the decorator runs; duplicates fail at app startup.

::: lauren.get

::: lauren.post

::: lauren.put

::: lauren.patch

::: lauren.delete

::: lauren.head

::: lauren.options

::: lauren.route

::: lauren.any_method

Method-list routes use `@route("/x", methods=["GET", "POST"])`; `@any_method("/x")` accepts every method (explicit verb handlers win). Typed path syntax and `host=` are covered in [HTTP Routing](../guides/routing.md).

## Versioning & deprecation

`@version` and `@deprecated` apply to a route, a controller or a module; the closest
declaration wins. See [API Versioning & Deprecation](../guides/api-versioning.md).

::: lauren.version

::: lauren.deprecated

::: lauren.Versioning

::: lauren.Deprecation

::: lauren.ApiVersion

## Middleware & Guards

::: lauren.middleware

::: lauren.use_middlewares

::: lauren.use_guards

::: lauren.interceptor

::: lauren.use_interceptors

::: lauren.exception_handler

::: lauren.use_exception_handlers

## Metadata, state keys & composition

See the [Typed Metadata, State Keys & Composition guide](../guides/typed-metadata-and-state.md).

::: lauren.set_metadata

::: lauren.MetadataKey

::: lauren.MetadataSetKey

::: lauren.StateKey

::: lauren.provides_state

::: lauren.compose

::: lauren.reject_bare_usage

::: lauren.propagate_metadata

## HTTP caching & preconditions

Guide: [Conditional Requests & Cache-Control](../guides/conditional-requests.md).

::: lauren.cache_control

::: lauren.etag

::: lauren.require_if_match

::: lauren.IfMatch

## Early hints

Guide: [103 Early Hints](../guides/early-hints.md).

::: lauren.early_hints

## Lifecycle

::: lauren.post_construct

::: lauren.pre_destruct

## Scope

::: lauren.Scope

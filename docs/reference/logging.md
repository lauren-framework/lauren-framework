# Logging

`lauren.logging` holds the framework's logger and the logging pipeline for application
code. See [Logging in Production](../guides/logging.md) and
[Logging Pipeline](../guides/logging-pipeline.md).

## Levels

::: lauren.logging.LogLevel

## Framework loggers

::: lauren.logging.Logger

::: lauren.logging.LogRecord

::: lauren.logging.ConsoleLogger

::: lauren.logging.JsonLogger

::: lauren.logging.NullLogger

::: lauren.logging.InMemoryLogger

::: lauren.logging.default_logger

## Logging pipeline

::: lauren.logging.LoggingModule

::: lauren.logging.LoggingConfig

::: lauren.logging.LoggingService

::: lauren.logging.BoundLogger

::: lauren.logging.request_logging

::: lauren.logging.LogEvent

::: lauren.logging.ExceptionInfo

## Context

::: lauren.logging.bind_context

::: lauren.logging.reset_context

::: lauren.logging.clear_context

::: lauren.logging.get_context

::: lauren.logging.scope

## Backends

::: lauren.logging.Backend

::: lauren.logging.ConsoleBackend

::: lauren.logging.StdlibBackend

::: lauren.logging.StructlogBackend

::: lauren.logging.FileBackend

::: lauren.logging.RotatingFileBackend

::: lauren.logging.FanOutBackend

::: lauren.logging.QueueBackend

::: lauren.logging.InMemoryBackend

::: lauren.logging.NullBackend

## Processors

::: lauren.logging.Processor

::: lauren.logging.ContextvarsProcessor

::: lauren.logging.RedactSecrets

::: lauren.logging.Sampler

::: lauren.logging.RateLimit

::: lauren.logging.TimestampProcessor

::: lauren.logging.OpenTelemetryProcessor

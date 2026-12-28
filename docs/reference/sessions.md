# Sessions

Signed-cookie session management: the `Session` object, configuration,
the pluggable store Protocol, and the built-in backends.

## Configuration

::: lauren.SessionConfig

## The session object

::: lauren.Session

## Stores

::: lauren.SessionStore

::: lauren.InMemorySessionStore

::: lauren.SignedCookieSessionStore

## Serialization

::: lauren.SessionSerializer

## Revocation

::: lauren.RevocationStore

::: lauren.InMemoryRevocationStore

## Contract suites

::: lauren.testing.sessions_contract.run_session_store_contract

::: lauren.testing.sessions_contract.run_revocation_store_contract

## Errors

::: lauren.SessionConfigError

::: lauren.SessionUnavailableError

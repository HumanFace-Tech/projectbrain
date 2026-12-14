# Decisions

This file bundles the project's decision records. Each decision keeps its own
heading, status, and date. Decisions are not renumbered or moved when newer
records are added.

## ADR-001: Validate tokens locally

- Status: Accepted
- Date: 2024-03-11
- Scope: token validation

### Context

The token store is owned by this repository. Every request needs a token
decision before any handler runs, and the request path is latency sensitive.

### Decision

Token validation runs locally, inside this repository, against the local token
store. A remote validation service is not used. A token check must not be
delegated to a remote service, and no request path may call out to one to
obtain a validity decision.

### Consequences

The token check has no network dependency and can run before any handler
loads. Token data does not leave the process. Any component that needs a token
decision reads the local store.

## ADR-002: Keep request logs at debug level

- Status: Accepted
- Date: 2024-04-02
- Scope: observability

### Context

Request logs are written on every call. The full log volume is large enough to
be unhelpful for routine troubleshooting.

### Decision

Request logs are written at debug level. Operators enable debug logging
temporarily when investigating a specific incident, and leave it disabled
otherwise.

### Consequences

Routine deployments keep debug logging off. Access logs stay at info level
and are unaffected by this decision.

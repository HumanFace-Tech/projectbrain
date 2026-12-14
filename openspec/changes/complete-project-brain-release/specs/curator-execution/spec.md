# Curator execution

## Purpose

Separate interactive knowledge work from reconciliation while keeping model selection, permissions, and unattended execution under operator control.

## ADDED Requirements

### Requirement: Explicit curation and distinct roles
Project Brain SHALL retain CLI preview and explicit execution, and separate its interactive OpenCode knowledge and capture agent from the curator worker. Hermes SHALL retain native skill invocation.

#### Scenario: An operator previews a run
- **WHEN** a CLI curation command is invoked without explicit execution
- **THEN** it shows scope and model selection without starting a harness

#### Scenario: An installed asset differs
- **WHEN** an upgrade encounters a different installed agent, command, or skill
- **THEN** the installer preserves it and presents a reviewed migration path instead of silently replacing it

#### Scenario: Model selection differs by route
- **WHEN** a route inherits the native active model rather than pinning the configured curator model
- **THEN** the execution report describes that inheritance and does not claim model parity

### Requirement: Bounded opt-in worker
The worker SHALL dispatch only through a verified asynchronous route, with separate opt-in, a per-project single-flight lock, and bounded admission. Unsupported environments SHALL use the explicit manual fallback.

#### Scenario: Admission blocked
- **WHEN** the worker lacks opt-in, a verified route, sufficient valid receipts, available budget, or the project lock
- **THEN** nothing is launched and pending work remains available to `pb curate inbox`

#### Scenario: Admitted run
- **WHEN** an opted-in project meets its threshold and safety conditions
- **THEN** the worker snapshots eligible receipts within its budgets, exposes running and failure states, and leaves later receipts pending for a subsequent run

#### Scenario: Failure or cancellation
- **WHEN** an active run fails, is cancelled, or exceeds its deadline
- **THEN** unresolved inputs remain intact; no recursive launch, detached shell job, timer, or automatic Git operation is created

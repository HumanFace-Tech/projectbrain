# Curator execution

## Purpose

Keep manual curation, model selection, and permissions under operator control. Automatic worker execution is outside v1.

## ADDED Requirements

### Requirement: Manual curation remains supported
Project Brain SHALL retain `pb curate inbox` as the explicit manual curation route. This v1 change SHALL NOT require or perform automatic worker admission or dispatch. Hermes SHALL retain native skill invocation.

#### Scenario: An operator previews a run
- **WHEN** a CLI curation command is invoked without explicit execution
- **THEN** it shows scope and model selection without starting a harness

#### Scenario: An installed asset differs
- **WHEN** an upgrade encounters a different installed agent, command, or skill
- **THEN** the installer preserves it and presents a reviewed migration path instead of silently replacing it

#### Scenario: Model selection differs by route
- **WHEN** a route inherits the native active model rather than pinning the configured curator model
- **THEN** the execution report describes that inheritance and does not claim model parity

### Requirement: Timestamp new receipts and serialize capture with curation
New receipts SHALL record the host capture timestamp. `pb capture` and `pb curate inbox` SHALL use the shared curation lock so they cannot mutate curation state concurrently. Existing v1 receipt UUIDs and files SHALL remain usable without timestamp migration or backfill.

#### Scenario: Capture a new receipt
- **WHEN** `pb capture` writes a receipt
- **THEN** the new receipt includes the host capture timestamp and retains its generated UUID

#### Scenario: Capture overlaps manual curation
- **WHEN** `pb capture` starts while `pb curate inbox` holds the shared curation lock
- **THEN** capture does not mutate curation state concurrently with that manual curation

#### Scenario: Read a legacy receipt
- **WHEN** manual curation encounters an existing v1 receipt without a capture timestamp
- **THEN** the receipt remains usable with its original UUID and file, without migration or backfill

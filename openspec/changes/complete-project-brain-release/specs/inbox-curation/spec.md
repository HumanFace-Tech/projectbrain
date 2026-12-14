# Inbox curation

## Purpose

Capture useful project evidence cheaply, then convert it into cited, reviewable knowledge without publishing private source material.

## ADDED Requirements

### Requirement: Lightweight receipts
Capture SHALL write a pending receipt with a nonempty summary and kind, without editing canonical pages or running a model. Rationale, actor, references, and evidence SHALL be recorded only when known.

#### Scenario: An opted-in agent records a decision
- **WHEN** a scoped, non-sensitive outcome is covered by the project's explicit receipt opt-in
- **THEN** the agent records it without a per-item prompt, and any worker admission is a separate action under separate policy

#### Scenario: Outside the approved scope
- **WHEN** a receipt is sensitive, uncertain, or not covered by opt-in
- **THEN** the agent asks before writing it and does not scrape or copy transcripts

### Requirement: Private versioned intake
The inbox SHALL distinguish existing receipts from raw drops, identify the exact raw input version reviewed, and block individual unsafe inputs without making other eligible items unusable.

#### Scenario: Mixed inbox
- **WHEN** a batch contains a legacy capture, an eligible text file, and a binary, oversized, malformed or symlinked input
- **THEN** the legacy ID is preserved, eligible items remain pending, and unsafe items are reported with safe reasons

#### Scenario: Input changes during review
- **WHEN** the current contents differ from the selected digest
- **THEN** the old review cannot acknowledge or archive the new contents

### Requirement: Consent before raw access
Raw material SHALL be staged and archived only in contained, verified ignored and untracked storage. Raw model access SHALL require explicit approval for the specific input and destination before reading or transmitting it through the harness.

#### Scenario: Storage or endpoint is unsafe
- **WHEN** the raw file is tracked, privacy checks fail, or the endpoint is unknown or not approved
- **THEN** intake or model access is blocked without untracking, transmitting, or deleting the input

#### Scenario: Reports and transport
- **WHEN** a raw input is selected or refused
- **THEN** Project Brain does not embed raw text in manifests or prompt strings or disclose it in logs, errors, or reports

### Requirement: Cited synthesis and recoverable retention
Curated claims SHALL cite sanitized catalog entries and preserve authoritative sources and unresolved contradictions. A process exit or lint pass alone SHALL NOT acknowledge an input.

#### Scenario: A meeting is reconciled
- **WHEN** an approved meeting input yields useful claims
- **THEN** the catalog records its stable source ID, known date, permitted participants and a sanitized summary; claims cite its anchors without reproducing raw text

#### Scenario: Partial result or conflicting evidence
- **WHEN** evidence conflicts or review is incomplete
- **THEN** the curator records uncertainty, does not overwrite the source of authority, and keeps unresolved input pending

#### Scenario: Crash after acknowledgment
- **WHEN** a validated and semantically reviewed input was acknowledged but not archived
- **THEN** retry completes only the verified non-overwriting archive transition; permanent deletion is not the default

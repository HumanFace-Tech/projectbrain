# Source discovery

## Purpose

Find likely first-party documentation without treating a filesystem inventory or a model judgment as proof of authority.

## ADDED Requirements

### Requirement: Bounded candidate map
Discovery and setup SHALL show a compact source map, its scan coverage, and any unassessed candidates without running a model by default.

#### Scenario: Mixed repository
- **WHEN** a repository contains README, agent guidance, plans, ADRs, specs, source code, and generated or vendored material
- **THEN** normal discovery offers eligible documentation candidates; generated, vendored, ignored and private inputs are excluded, and code is inspected only when explicitly needed

#### Scenario: Folder density is only a hint
- **WHEN** strictly more than 80% of eligible regular files under a root folder are Markdown or plain text
- **THEN** the map can prioritize the folder as a candidate, reports numerator and denominator, and does not infer ownership or grant access to all descendants

#### Scenario: Incomplete scan
- **WHEN** a folder is empty, inaccessible, or truncated
- **THEN** its density is unknown and the CLI does not fall back to listing the whole repository

#### Scenario: Unsafe alias
- **WHEN** a documentation symlink resolves outside the scan root or into excluded, tracked-private, ignored, or otherwise ineligible material
- **THEN** it is not read or sent to a harness and its blocked target is not disclosed

### Requirement: Isolated optional assessment
Model-assisted source assessment SHALL require operator consent and an enforced read boundary restricted to the reviewed inputs.

#### Scenario: Assessment permitted
- **WHEN** the operator approves bounded candidates and a verified isolated route is available
- **THEN** the harness assesses only those inputs; out-of-scope results are rejected, and uncertain ownership remains unassessed

#### Scenario: Assessment unavailable
- **WHEN** isolation, consent, or a supported runner is missing, or assessment fails or is cancelled
- **THEN** discovery leaves the map available for manual review without expanding access or silently launching a model

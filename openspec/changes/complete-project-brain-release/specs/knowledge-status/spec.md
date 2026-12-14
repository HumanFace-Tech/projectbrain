# Knowledge status

## Purpose

Show operators the health of their local inbox and knowledge without consulting a model or exposing private input content.

## ADDED Requirements

### Requirement: Knowledge-first local status
Status SHALL report pending receipts, raw drops, blocked inputs, run state, latest attempt and success, partial outcomes, and defined counts for canonical pages, catalog records and concept folders. Git diagnostics SHALL be secondary.

#### Scenario: Mixed work and prior failure
- **WHEN** a project has waiting receipts, blocked raw drops and a failed run after a successful run
- **THEN** the report distinguishes each input category and both run outcomes without printing raw contents or invoking a harness

#### Scenario: No history or stale lock
- **WHEN** a project has no prior run or only a stale lock
- **THEN** the report says so and does not invent success or an active worker

### Requirement: Calibrated duration estimate
Status SHALL show a rough local historical range with sample count when comparable observations are sufficient, and otherwise say the estimate is unknown.

#### Scenario: Not enough comparable runs
- **WHEN** fewer than five comparable successful runs are available
- **THEN** no numerical estimate is presented

#### Scenario: History retention
- **WHEN** old timing samples are pruned
- **THEN** current inbox state and acknowledgment or archive records remain intact

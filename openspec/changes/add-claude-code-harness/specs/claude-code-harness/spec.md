# Claude Code harness

## Purpose

Enable Claude Code installation and unattended curation while preserving Project Brain's explicit security and review boundaries.

## ADDED Requirements

### Requirement: Install Claude assets
The installer SHALL support Claude Code's selected configuration directory and install the shared skill, thin curate skill and curator subagent without modifying unrelated files or permissions.

#### Scenario: Disposable profile installation
- **WHEN** an operator installs Claude assets into an empty selected profile
- **THEN** the installer places the three assets in their native locations and reports the plan.

#### Scenario: Conflicting assets
- **WHEN** existing managed target files differ and migration is not explicitly approved
- **THEN** the installer refuses to overwrite them.

### Requirement: Explicit migration preserves existing assets
Migration SHALL require explicit approval, preserve backups of replaced files and leave unrelated files untouched. An incomplete or unsafe migration SHALL fail without silently discarding previous content.

#### Scenario: Approved migration
- **WHEN** a reviewed migration is approved for conflicting Claude assets
- **THEN** the installer saves recoverable backups before replacement and reports their location.

### Requirement: Unattended Claude authorization
A Claude run SHALL require a written standing policy that binds the selected model and actual destination before dispatch. A generic confirmation flag SHALL trigger a run but SHALL NOT substitute for policy authorization.

#### Scenario: Missing or mismatched authorization
- **WHEN** the policy is absent, invalid, or does not authorize the actual model and destination
- **THEN** no harness is launched and no interactive prompt is shown.

### Requirement: Preserve guarded execution
An authorized Claude run SHALL use the existing input guard, lock, manifest, post-run lint and history, and SHALL apply a strict tool allowlist. It SHALL not silently fall back to a less restricted route.

#### Scenario: Guard refusal
- **WHEN** raw or private material is accessible and its required authorization or enforced boundary is unavailable
- **THEN** the run is refused before harness launch.

#### Scenario: Failed harness or lint
- **WHEN** the harness fails or post-run lint fails
- **THEN** the result is reported as unsuccessful and inputs are not automatically acknowledged.

### Requirement: No unapproved live access
Verification SHALL use disposable profiles and fake executables unless the operator separately approves a real-profile installation or a live model call.

#### Scenario: Offline verification
- **WHEN** the automated test suite exercises installation or dispatch
- **THEN** it touches no real profile and makes no live model call.

### Requirement: Explain the two execution paths
The README SHALL link generic, accessible SVG diagrams showing the input-to-reviewed-knowledge flow and distinguishing native from Project Brain-driven execution without presenting unimplemented protections as enforced.

#### Scenario: README rendering
- **WHEN** the README is viewed on GitHub
- **THEN** the diagrams are linked as image files rather than inline HTML.

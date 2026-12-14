# Terminal onboarding

## Purpose

Let operators install Project Brain once over SSH and initialize projects repeatedly without changing unrelated harness settings or losing customized assets.

## ADDED Requirements

### Requirement: Accessible setup and scoped defaults
The terminal wizard SHALL provide keyboard navigation, readable choices with and without color, explicit scope, and cancellation without writes. Settings SHALL resolve from CLI flags, project overrides, user defaults, then the harness.

#### Scenario: Operator chooses an OpenCode model
- **WHEN** the user explicitly opens the advertised list in an OpenCode-effective setup
- **THEN** the selected ID is preserved exactly, and unavailable or manually typed IDs are clearly distinguished from advertised IDs

#### Scenario: Operator keeps Hermes
- **WHEN** the next effective harness is Hermes or the operator cancels
- **THEN** the OpenCode catalog is not read for the Hermes flow, and cancellation leaves settings and scaffolding untouched

### Requirement: Reusable guidance without edits
Installation and initialization SHALL provide copyable guidance for project or global agent instructions without changing existing instruction files.

#### Scenario: Guidance is reviewed
- **WHEN** the operator sees the proposed instructions
- **THEN** they distinguish receipt opt-in from worker opt-in and explain manual fallback without modifying `AGENTS.md`, `CLAUDE.md`, or their symlinks

### Requirement: Verified Linux delivery
The project SHALL provide a reproducible no-user-pip delivery path for its tested Linux targets and state its host Python and external executable requirements.

#### Scenario: Fresh disposable setup
- **WHEN** the artifact is used in a supported Linux environment without runtime pip
- **THEN** the operator can preview and install into a fake profile, then initialize multiple temporary repositories without repeating global setup

#### Scenario: Unsupported or unverified host
- **WHEN** the host falls outside the tested matrix
- **THEN** documentation does not claim support and offers a documented alternative where available

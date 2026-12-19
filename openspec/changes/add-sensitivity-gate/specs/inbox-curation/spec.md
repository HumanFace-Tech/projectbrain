# Inbox sensitivity gate

## Purpose

Keep sensitive and uncertain intake private while permitting a human-reviewed, generic consequence to become shared knowledge.

## ADDED Requirements

### Requirement: Sensitive material stays private
The system SHALL hold sensitive or uncertain inputs for human review and SHALL NOT auto-file them onto a shared shelf. Sensitive categories include personnel and performance, compensation, legal, health, credentials and secrets, and customer or personal data.

#### Scenario: Name and evaluation
- **WHEN** an input associates a person's name with evaluation language
- **THEN** it is treated as sensitive and held rather than automatically filed

#### Scenario: Uncertainty
- **WHEN** sensitivity or safe publication cannot be determined
- **THEN** the input remains on hold for a human

#### Scenario: Safe private storage cannot be established
- **WHEN** ignored, untracked, private staging cannot be verified
- **THEN** the system refuses staging and publication without deleting the original

### Requirement: Exact human approval before publication
The curator SHALL propose a generic, name-free and quote-free rewrite for human review. Only explicit approval of the exact wording SHALL permit publication; changed wording or source invalidates the approval.

#### Scenario: Review and publication
- **WHEN** a sensitive input produces a generic proposed consequence for the work
- **THEN** the human sees the exact proposed wording and can approve or reject it before any shelf write

#### Scenario: Proposal changes
- **WHEN** proposed wording or the selected source version changes after approval
- **THEN** the prior approval cannot authorize publication

### Requirement: Retain raw material privately
Sensitive raw input SHALL be retained in verified ignored and untracked `.projectbrain-private/` storage, archived privately after approval and before shelf publication, and never deleted by the workflow.

#### Scenario: Interrupted publication
- **WHEN** publication or archival is interrupted
- **THEN** recovery preserves the raw input, does not overwrite unrelated content, and does not publish an unapproved version

### Requirement: Content-free operational records
Logs, journals, manifests and errors SHALL NOT contain raw sensitive text or proposed rewrite content.

#### Scenario: Sensitive item is held
- **WHEN** a sensitivity check, approval or archive operation fails
- **THEN** its operational record reports only content-free state and reason

### Requirement: Detect obvious shelf disclosures
Shelf lint SHALL fail on a detected name-plus-evaluation pattern or text copied from a private archive, using a bounded digest or long-substring check. A successful lint run SHALL NOT be represented as proof that content is safe.

#### Scenario: Evaluation on a shelf
- **WHEN** a shelf contains a detectable name adjacent to evaluation language
- **THEN** lint fails without echoing the sensitive text

#### Scenario: Private archive copy on a shelf
- **WHEN** a shelf contains a detectable long excerpt from a private archive
- **THEN** lint fails without disclosing the excerpt

#### Scenario: Archive scan is unsafe or incomplete
- **WHEN** required private archive content cannot be safely inspected
- **THEN** the gate holds publication instead of claiming the archive comparison passed

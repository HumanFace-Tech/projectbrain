# Proposal

## Why

Shelves are shared with repository readers, while raw meeting material can contain sensitive personal and business information. Sensitive or uncertain material must not reach a shelf without an explicit review of a safe rewrite.

## What Changes

- Add a fail-closed sensitivity gate for private intake, approval, retention and shared-shelf publication.
- Require human approval of the exact generic, name-free and quote-free wording before publication; preserve the raw input in private archive.
- Add content-free diagnostics and bounded shelf lint checks for name-and-evaluation patterns and private-archive text.
- Document that automated checks cannot establish semantic safety and that uncertainty stays on hold.

## Capabilities

### New Capabilities

- `inbox-curation`: Add sensitivity and publication requirements to the inbox-curation capability currently proposed by `complete-project-brain-release`.

### Modified Capabilities

None. The inbox-curation capability is not yet in the main spec store.

## Impact

Private inbox staging, journal and archive transitions, curation and shelf lint, CLI flows, tests and user-facing security guidance. Existing raw-access and native-harness limitations remain in force. Release worker tasks 6.3–6.5 are not changed by this proposal.

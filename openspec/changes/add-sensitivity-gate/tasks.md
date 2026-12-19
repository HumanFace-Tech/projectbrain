# Tasks

## 1. Sensitivity and private intake

- [x] 1.1 Implement fail-closed sensitivity handling for the specified categories, name-plus-evaluation and uncertainty; verify synthetic sensitive and uncertain cases remain held and never auto-file. Evidence: `projectbrain/sensitivity_gate.py` holds detected categories and uncertain scans on the capture route, `tests/test_sensitivity_gate.py` covers every category, name-plus-evaluation, uncertainty, content-free refusals and the unchanged legacy receipt route; the hold is a bounded heuristic, and legacy receipt admission, curation selection and native routes stay uncovered.
- [x] 1.2 Verify staging and retention require ignored, untracked private storage, preserve source data and fail closed on unsafe paths; document the private boundary and test synthetic failures. Evidence: `tests/test_private_boundary.py` verifies at the CLI surface that staging and archival refuse unignored, tracked and permissive private storage, that the raw source survives staging and archival, and that journal records stay content-free; `docs/security.md` documents the private storage boundary, the retention rule and the fail-closed behavior; the checks are point-in-time and not isolation.

## 2. Reviewed publication

- [x] 2.1 Implement a private generic rewrite proposal and explicit approval binding exact wording, source version, destination and destination state; test rejection, tampering and stale approval without model calls. Evidence: synthetic review tests and security review; generic wording remains a human judgment and no publication is enabled.
- [x] 2.2 Implement non-overwriting private archival and recoverable publication with content-free records; test interrupted operations and ensure raw data is never deleted. Evidence: synthetic publication and recovery tests, Ruff and security review; structural lint does not validate the candidate as a prospective shelf page.

## 3. Shelf safeguards and review

- [x] 3.1 Add bounded name-plus-evaluation and private-archive overlap lint, fail closed for incomplete comparison, and test synthetic disclosures without echoing content. Evidence: synthetic lint and privacy tests, Ruff, targeted review and ignore-invariant regression; checks are heuristic and point-in-time.
- [x] 3.2 Document human review, native harness and isolation limits; verify examples and affected asset contracts. Evidence: asset contracts, relative links and offline wheel lifecycle pass; the end-to-end gate remains unimplemented.
- [ ] 3.3 Review the whole feature for privacy, consent, race and recovery failures, then rerun synthetic tests.
- [ ] 3.4 Run applicable offline integration tests, lint and strict OpenSpec validation against the release snapshot; record limitations.

## Handoff

- The capture route holds sensitive material: `pb capture` scans the prose
  fields of a capture, and detected categories or an uncertain scan fail with
  a content-free reason before any receipt is written. A capture with no
  detected category is written; that is the operator's own summary, not a
  safety finding. Evidence paths are not prose. Legacy receipt admission,
  curation selection and native invocation remain outside this gate.
- Additive offline sensitivity assessment and private byte-intake primitives
  have synthetic coverage and security review. They do not authorize any input
  and do not gate legacy receipts, native invocation, or curation selection.
  No task is complete until its full behavior is implemented and verified.
- An offline approval-binding primitive distinguishes absent and present
  destination states and binds candidate bytes, source and destination. The
  private review workflow stores unauthenticated approval records and verifies
  staged source bytes and the actual shelf path and state; it does not prove
  human review or publish or archive. Legacy version 1 review state is refused.
- A disposable snapshot of `a559bba` plus the destination-binding changes
  passed 1,848 offline tests with one skip, Ruff, strict OpenSpec validation
  and offline wheel lifecycle. The final handoff update was not in that snapshot.
- The private storage boundary is documented in `docs/security.md`: ignored and
  untracked private storage, private modes, fail-closed refusals, explicit
  retention and the point-in-time limit of the checks. The raw source is
  never deleted by staging, archival or publication.
- Unreviewed legacy receipt admission needs a decision: exact-version human
  approval protects default hold but changes legacy zero-step eligibility.
  Until resolved, do not claim universal enforcement or treat a pattern
  nonmatch as approval. Private file checks are point-in-time, not isolation.

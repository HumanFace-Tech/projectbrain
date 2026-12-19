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
- [x] 3.3 Review the whole feature for privacy, consent, race and recovery failures, then rerun synthetic tests. Evidence: two independent review passes over the feature. The first found one High (a present-destination publication replaced the page without rechecking it after the last inspection and could overwrite a concurrent edit), one Medium (the candidate temp was created in the shared knowledge tree with an umask mode and escaped lint) and two Low (an incomplete archive comparison stopped reporting for later files; evidence paths reached the tracked receipt unscanned); all four are fixed with tests in `85eb139`. The re-review approved and noted five follow-ups (evaluation-phrase coverage in the shared pattern, a bare-string evidence path splitting into characters, the published file inheriting the private temp's mode, a missing private-directory fsync, and a cross-filesystem destination failing permanently); all are fixed in `ea18345`. Consent binding, content-free records and lock ordering were checked and held.
- [x] 3.4 Run applicable offline integration tests, lint and strict OpenSpec validation against the release snapshot; record limitations. Evidence: at `ea18345`, `python -m unittest discover -s tests` ran 1,890 tests with 15 failures and 15 skips; the failures are the `tests/test_isolated_opencode_probe.py` cases that fail identically in a clean worktree of the previous HEAD and are environment-related. `ruff check projectbrain tests` and `git diff --check` passed, `openspec validate --all --strict` passed (3 changes), and `python tests/wheel_lifecycle.py` passed for the bundled assets. Limitations recorded: the exact release snapshot cannot be built (task 7.4 is open; 8 of 9 hash-locked wheels are missing locally); the gate covers the capture route only; the checks are bounded, point-in-time heuristics; approval records are unauthenticated; no live model, harness or real-profile check was run.

## Handoff

- All eight tasks are implemented and verified offline. Task 7.4 of
  `complete-project-brain-release` stays open: the exact hash-locked wheels
  are not available locally, so no release artifact or notice audit exists.
- The capture route holds sensitive material: `pb capture` scans the prose
  fields of a capture and its evidence paths, and detected categories or an
  uncertain scan fail with a content-free reason before any receipt is
  written. A capture with no detected category is written; that is the
  operator's own summary, not a safety finding. Legacy receipt admission,
  curation selection and native invocation remain outside this gate, and
  the owner decision recorded in `BLOCKERS.md` is still open.
- Additive offline sensitivity assessment and private byte-intake primitives
  have synthetic coverage and security review. They do not authorize any input
  and do not gate legacy receipts, native invocation, or curation selection.
- An offline approval-binding primitive distinguishes absent and present
  destination states and binds candidate bytes, source and destination. The
  private review workflow stores unauthenticated approval records and verifies
  staged source bytes and the actual shelf path and state; it does not prove
  human review or publish or archive. Legacy version 1 review state is refused.
- Approved publication writes its candidate temp in private review storage
  and links or renames it into the shelf directory; a present destination is
  stat-rechecked immediately before that rename, and the stat and the rename
  are separate system calls, so an edit landing between them is not protected.
  Publication state is version 2; version 1 state is refused.
- A disposable snapshot of `a559bba` plus the destination-binding changes
  passed 1,848 offline tests with one skip, Ruff, strict OpenSpec validation
  and offline wheel lifecycle. The current tree passes 1,890 tests with the 15
  environment-related `test_isolated_opencode_probe.py` failures and 15 skips,
  Ruff, strict OpenSpec validation and the bundled-asset wheel lifecycle.
- Unreviewed legacy receipt admission needs a decision: exact-version human
  approval protects default hold but changes legacy zero-step eligibility.
  Until resolved, do not claim universal enforcement or treat a pattern
  nonmatch as approval. Private file checks are point-in-time, not isolation.

# Tasks

## 1. Verified starting point

- [x] 1.1 Import PB-001–005: model catalog and worker research, manual fallback, settings and lifecycle decisions, Linux packaging prototype, and bounded scanner. Evidence: [research](../../../docs/research.md), [lifecycle contract](../../../docs/next-revision-contracts.md), [scanner tests](../../../tests/test_discovery.py).
- [x] 1.2 Import PB-015–016: shared curator defaults and advertised model selection, with [settings](../../../tests/test_project_config.py) and [prompt coverage](../../../tests/test_prompts.py).
- [x] 1.3 Record the deterministic part of PB-006 as shipped: `pb discover`, init index, and explicit initial curation candidates use the bounded map; see [scanner design](../../../docs/discovery-design.md) and [CLI tests](../../../tests/test_projectbrain.py). This does not close model-assisted assessment.

## 2. Source discovery

- [x] 2.1 Preserve and check the deterministic map against the [source-discovery spec](specs/source-discovery/spec.md); align the packaged discovery instructions and docs with Git ignore rules, strict density, unsafe aliases and the manual fallback (PB-007). Evidence: `tests/test_discovery.py` and `tests/test_asset_contracts.py` pass.
- [x] 2.2 Prototype one isolated, read-scoped assessment route against synthetic repositories only. Prove with fakes that it cannot read private, excluded or unapproved files and that timeout, refusal, cancellation and unsafe result paths fail closed (PB-006). Evidence: `tests/test_isolated_assessment.py` (5 pass); production snapshot races and portability remain unverified.
- [x] 2.3 Integrate only a verified route behind explicit consent; otherwise document and test the unavailable/manual path without exposing a model action. Verify no harness call in preview, no widening of candidates, and no new path authority from model output (PB-006). Evidence: `tests/test_discovery_fallback.py` (5 pass); production assessment remains unavailable.
- [x] 2.4 Close the feature with one `@code-critique` review of the completed discovery diff. Verdict: approve with notes on synthetic timeout cleanup and runtime mounts; both fixed and retested. Scope: discovery fallback, bundled guidance, docs, and synthetic prototype. Linux host had bwrap; absence skips the isolation cases.

## 3. Inbox and evidence catalog

- [x] 3.1 Add bounded input classification and stable ID/digest preflight in the intake layer and `pending_inbox`; verify legacy UUID adoption, mixed valid/blocked items, unsupported encodings and symlinks, and changed content at the same path (PB-008). Evidence: `tests/test_ingestion.py` and `tests/test_projectbrain.py` pass; raw inputs remain withheld.
- [x] 3.2 Extend capture and bundled guidance with feature/decision receipts and scoped opt-in; verify non-sensitive capture needs no extra approval under the policy, sensitive receipts do, and capture alone does not run a model or edit knowledge (PB-012). Evidence: `tests/test_receipts.py`; consent policy is guidance, not an isolation boundary.
- [x] 3.3 Add private staging and archive preflight; verify Git ignore and tracked-path checks, containment, race/failure behavior, endpoint consent, bounded sizes, and content-free logs and manifests on disposable repositories (PB-009). Evidence: `tests/test_private_staging.py`; archive transition is 3.5.
- [x] 3.4 Define the sanitized catalog schema, citations and extraction/reconciliation guidance; test durable anchors, duplicates, unknown participants, stale or conflicting evidence, and that raw text never becomes a catalog entry (PB-010). Evidence: `tests/test_asset_contracts.py`; semantic quality remains unverified without approved model evaluation.
- [x] 3.5 Add atomic journal, exact-digest acknowledgment and restart-safe archive transitions; inject failure before and after each durable transition, and verify partial results, concurrent drops, changed files, collisions, and retries do not lose input (PB-011). Evidence: journal and recovery tests; independent review approved the local durability slice.
- [x] 3.6 Close the feature with one `@code-critique` review of intake, privacy, provenance and durability. Update ingestion docs with verified behavior and rerun affected tests after fixes. Verdict: approve with notes for the CLI-guarded scope; 211 staged-snapshot tests pass. Native OpenCode/Hermes remain operator-managed, not an enforced raw-consent boundary; Nikro's decision on native enforcement remains pending.

## 4. Knowledge status

- [x] 4.1 Persist privacy-minimal per-worktree attempt/success data and bounded timing samples; test malformed state, partial runs, stale locks, retention and calibrated ranges versus unknown (PB-013; depends on 3.5). Evidence: `tests/test_run_history.py` and `tests/test_curation_history.py`; history is best effort and does not establish semantic acceptance.
- [x] 4.2 Render knowledge-first CLI and wizard reports with distinct receipt, raw, blocked, page, catalog and folder counts plus optional Git diagnostics. Verify JSON/plain output, no-secret output, no model invocation, and empty-project behavior; document output definitions (PB-014). Evidence: staged snapshot passed 761 tests with a synthetic Git baseline, Ruff, wheel lifecycle and strict OpenSpec validation.
- [x] 4.3 Close the feature with one `@code-critique` review of the counts, estimation evidence and privacy; rerun affected tests after fixes. Verdict: approve after fixes, including diagnostic descendant teardown; 63 status tests pass. The separate untracked provenance guard is not part of the 761-test staged gate.

## 5. Terminal onboarding and delivery

- [x] 5.1 Exercise the full SSH-style wizard with keyboard navigation, cancel, no-color, non-TTY output, advertised model fallback and current safe project review. Verify in a disposable PTY and update terminal UX and getting-started docs (PB-017; depends on 2.1 and 4.2). Evidence: five PTY cases and 61 related tests pass in the staged snapshot; fake harnesses only.
- [x] 5.2 Package copyable, conditional receipt/worker instruction snippets; verify install/init show correct scope, no instruction files or symlinks change, and the text never promises an unavailable worker (PB-019; depends on 3.2 and 5.1). Evidence: 191 staged-snapshot tests and targeted review; automatic worker dispatch remains unavailable.
- [x] 5.3 Produce a locally reproducible no-user-pip Linux artifact from pinned inputs and document host prerequisites. Evidence: `tests/test_packaging.py` (11 pass), `tests/packaging_lifecycle.py` (two identical builds, checksum, offline no-pip runtime, fake-profile install and rollback, two synthetic repos); only Linux x86_64 CPython 3.11 was exercised.
- [x] 5.4 Close the feature with one `@code-critique` review of onboarding, asset safety and artifact reproducibility, using terminal and packaging evidence. Rerun affected checks after fixes. Verdict: approve after fixes; 191 onboarding tests pass. Artifact reproducibility evidence remains historical and limited to Linux x86_64 CPython 3.11; network isolation is unproven unless the namespace probe succeeds.

## 6. Curator execution

- [x] 6.1 Separate the OpenCode primary Project Brain agent from the worker while preserving manual CLI and Hermes native skill use. Prove upgrade preview, conflict refusal, cancellation, and rollback with fake homes (PB-020; depends on 5.1). Evidence: 162 staged-snapshot tests and wheel lifecycle; backups support operator-controlled restoration, not automatic rollback. OpenCode v2.5.1 isolated discovery verified parsing only, not invocation or model behavior.
- [x] 6.2 Verify route capability and model provenance; test native inheritance versus an explicitly pinned CLI/worker model, then enable only a verified route and report manual fallback on unsupported versions (PB-002/PB-022). Evidence: 94 staged-snapshot tests; no worker adapter or version gate exists, so no worker route is enabled. Native inheritance is documented, not proof of actual model identity or parity.
- [x] 6.3 Implement and test the v1 manual-capture boundary: new receipts record host capture timestamps, `pb capture` and `pb curate inbox` share a curation lock, and existing v1 UUIDs/files remain usable without migration or timestamp backfill. Keep `pb curate inbox` available for manual curation. No admission threshold, budgets, quiet period, cooldown, worker dispatch, worker snapshots, or worker cancellation is part of this task. Evidence: focused lock and compatibility tests, Ruff and independent review.
- [ ] 6.4 Deferred beyond v1: wire an opted-in agent workflow to a separate admission check after receipt capture. This remains future work; no post-capture admission workflow or automatic dispatch is claimed as implemented.
- [ ] 6.5 Deferred beyond v1: review and verify agent migrations, worker permissions and model binding, worker contention, and worker failure handling. This review is not a v1 completion gate because worker admission and dispatch are out of scope.

## 7. Release candidate integration

- [x] 7.1 Extend the offline evaluation suite with synthetic raw drops, duplicates, contradictions, adversarial instructions and generated docs. Evidence: `tests/test_evaluation_scenarios.py` (27 pass) and `tests/test_curator_e2e.py` (33 pass); raw-drop scenario demonstrates guarded refusal, not model synthesis.
- [x] 7.2 Verify approval, budget, cancellation, privacy and report states in the live-evaluation protocol using fakes. Evidence: `tests/test_curator_e2e.py` (33 pass, including cancellation cleanup); live semantic acceptance not run.
- [x] 7.3 Exercise install and upgrade from the current baseline across v1 configs, legacy inbox data, existing knowledge and conflicting installed assets; test rollback and use README commands verbatim in a disposable environment (PB-025). Evidence: `tests/test_upgrade_lifecycle.py` (11 pass); backup/restore is simulated, not a product rollback. The clone placeholder and interactive `pb` menu were not run; the fixed fake-home path was substituted. Offline install reused installed dependencies rather than testing their acquisition.
- [x] 7.4 Verify release docs and artifacts against tested behavior: support matrix, no-pip limits, usable setup, privacy/retention, migration, known gaps, license and bundled assets, and no private data in release inputs. Run end-to-end gates and record commands, results, review verdicts, and what remains unverified (PB-026–027). Evidence: nine exact hash-locked wheels downloaded from public PyPI into an ignored project-local venv, every SHA-256 matched its lock entry, license and notice review plus the release-input scan are in `docs/release-audit.md`, and the release docs were checked against the current tree. Recorded limitations: the PEX artifact build and smoke were not run (CPython 3.11 only; host has 3.12/3.14) and no packed notice file exists.
- [x] 7.5 Keep the private operational blocker log untracked by adding `/BLOCKERS.md` to `.gitignore`; verify the existing file is ignored and not tracked. Evidence: `git check-ignore` succeeds and `git ls-files` confirms it is untracked.

## Execution and handoff

- 2026-12-19: The owner decision supersedes the earlier worker decision recorded
  at `79f984`. V1 supports manual `pb curate inbox`; task 6.3 adds host
  capture timestamps on new receipts and a shared `pb capture` curation lock.
  Existing v1 receipt UUIDs and files remain unchanged and usable. The worker
  admission direction recorded at `87f25a` is deferred beyond v1. No admission
  thresholds, budgets, quiet period, cooldown, or worker dispatch are v1
  deliverables. Tasks 6.4 and 6.5 remain unchecked and deferred.
- 2026-12-19: The committed snapshot at `02ccdc3` passed 1,715 offline tests
  with 18 skips, Ruff, both strict change validations, and wheel lifecycle
  using an offline wheelhouse in a disposable checkout with an identical tree
  and synthetic Git baseline. This does not verify the exact locked-wheel
  release artifact, third-party notices, or the unavailable worker route.
- 2026-12-19: Cross-harness asset tests check the current non-recursion and
  manual-fallback guidance as text only. They do not enforce prompts or verify
  a post-capture admission workflow; task 6.4 remains open.
- 2026-12-19: The committed snapshot at `744875a` passed 1,177 offline tests
  and Ruff in a disposable checkout with a synthetic Git baseline. A source
  review corrected installer guidance and documented that the PEX builder reads
  lock files from the current checkout, not the selected source ref. Packaging
  tests cover that distinction; the exact-wheel artifact and notice audit
  remains open. The source review is not a complete private-data scan or an
  independent provenance audit.
- 2026-12-19: The committed snapshot at `1766686` passed 1,163 offline tests,
  Ruff, wheel lifecycle and strict OpenSpec
  validation in a disposable checkout with a synthetic Git baseline. This does
  not verify the deferred prototypes or the locked-wheel artifact audit.
  `PB_REQUIRE_SANDBOX=1` was set but is not referenced by tracked code and does
  not establish that sandbox checks were required.
- Historical handoff, superseded by the owner decision recorded above:
  the worker admission evaluator, sealed snapshot helpers, and
  durable cooldown reservation are offline preparation primitives only.
  Reservation uses the CLI lock during its transaction, not for a worker run,
  and does not authorize dispatch. An offline batch helper seals explicitly
  approved receipt versions under that lock; it is not an atomic repository
  snapshot or a worker route. Those worker deliverables remain out of v1;
  task 6.3 now tracks only the manual capture timestamp and shared-lock scope.
- 2026-12-18: Task 3.5's journal and archive changes passed independent review
  and a staged-snapshot offline gate (506 tests, Ruff, wheel lifecycle, and
  strict OpenSpec validation). The conservative CLI guard still prevents mixed-inbox model
  curation. Synthetic sealed-input and sandbox probes do not establish a
  production route. One approved synthetic local-model invocation returned a
  structurally valid response; its answer was not retained and semantic
  acceptance remains unverified. A synthetic exact-consent receipt-to-proposal
  lifecycle passed targeted review but does not establish a production
  boundary. On 2026-12-18 Nikro approved a trusted same-UID threat model;
  task 4.1 publication is implemented under that assumption. This does not
  approve model access to raw inputs or private storage.
  Task 7.4 is complete with recorded limitations: exact wheel hashes, notice
  audit and release-input scan are in `docs/release-audit.md`; the PEX
  artifact build and smoke (CPython 3.11 only) and a packed notice file
  remain unverified. The 3.6 review is complete for the CLI-guarded scope;
  native-curation consent enforcement remains unresolved under the
  operator-managed default. Continue independent work and preserve uncommitted work.
- Start with the first unchecked task whose prerequisites are satisfied. Follow
  completion gates within a feature; the inbox and status milestones need not
  wait for model-assisted discovery. Read the spec, relevant code and tests, and
  last handoff before editing. For interruption, record task ID, touched files,
  exact checks and result, next task, and blockers in the working change. Check
  off only completed work with evidence.
- Complete one verifiable slice at a time; before advancing, self-review the
  diff and run relevant tests. For each completed feature run the unit suite
  (`python -m unittest discover -s tests -v`), wheel lifecycle
  (`python tests/wheel_lifecycle.py`), and `git diff --check`. Run the available
  linter on changed Python files and record the invocation. Use disposable
  repos, fake homes and executables, and no real models for these gates.
- Ask `@code-critique` to challenge the entire completed feature once, not
  each edit or checkbox. Require concrete failure cases, a verdict, and
  resolution of high or critical findings before closing the feature. Retest
  touched behavior after fixes; do not loop cosmetic reviews.
- Record real-model, real-profile, destructive, and publication blockers in
  local `BLOCKERS.md`; continue independent offline work. A documented, tested
  fallback is valid where the specs allow it; do not mark the unavailable
  capability as working. Stop at a blocker only when no safe independent task
  remains. Never add emails, credentials, raw transcripts or private project
  data to tasks or release evidence.
- `PLAN.md` and `TASKS.md` are redirects. Historical details are recoverable
  from Git at `da6d714`; preserve `brainstorm.md` and `docs/design.md`. Use
  OpenSpec for active scope, requirements, dependencies and progress.

## Workflow follow-up

- Archive only after implementation and review gates are satisfied; verify the
  resulting specs. This plan does not authorize committing, pushing, publishing,
  a live model call, or changes to a real profile.

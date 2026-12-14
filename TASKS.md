# Project Brain next-revision tasks

Checked tasks have evidence below. Open tasks may build on existing CLI behavior
without marking the full task complete. Follow [PLAN.md](PLAN.md) and work in
dependency order within each milestone. A task may be split into smaller changes
when its verified scope is larger than expected. Do not change historical
[`docs/design.md`](docs/design.md), [`brainstorm.md`](brainstorm.md), contributor
[`AGENTS.md`](AGENTS.md)/`CLAUDE.md`, `pyproject.toml`, or unrelated work as part of
planning. Package metadata is outside ordinary documentation scope and needs an
explicit implementation assignment.

**Validation baseline:** The unchanged scaffold passes all 134 unit tests and
the wheel lifecycle check in a disposable Python environment with the declared
prompt dependencies, `build`, and `pexpect`. The default interpreter lacked
Questionary and `build`. This baseline does not validate a live harness or
complete any implementation task below.

## Milestone 0: verify external contracts and decide safe defaults

See [next-revision harness checks](docs/research.md#next-revision-harness-checks)
for the model picker evidence and the manual worker fallback decision, and
[the no-pip prototype](docs/research.md#no-pip-packaging-prototype-pb-004) for the
Linux artifact smoke test.

### PB-001 - Verify advertised model picker contract

- [x] Dependencies: none.
- Evidence: [adapter](projectbrain/model_catalog.py), [offline tests](tests/test_model_catalog.py),
  and [contract research](docs/research.md#next-revision-harness-checks).
- Existing file hints: `projectbrain/prompts.py`, `projectbrain/cli.py`,
  `projectbrain/curation.py`, `docs/configuration.md`, `docs/research.md`.
- Proposed file hints: `projectbrain/model_catalog.py` (only if a separate adapter
  is justified), model catalog tests under `tests/`.
- Implementation: inspect supported installed OpenCode versions and establish a
  non-mutating way to enumerate the models OpenCode actually advertises. Record
  argv, output shape, exit failures, no executable, empty catalog, inherited
  provider/model IDs and timeout behavior. Keep manual entry available only as a
  labeled fallback. Do not guess IDs or modify native configuration.
- Tests: fake executable returns a catalog, empty output, malformed output, and
  failure; assert no native config writes and bounded subprocess cancellation.
- Acceptance: the adapter returns exact advertised IDs or a safe unavailable
  result. Picker selection, manual entry and wizard cancellation belong to PB-016.
- Pitfalls: provider display labels may differ from actual IDs; catalog subprocess
  output may contain untrusted control characters; no live provider call is needed.

### PB-002 - Verify headless and background execution routes

- [x] Dependencies: none.
- Evidence: [worker research](docs/research.md#next-revision-harness-checks)
  documents the synchronous path and selects manual fallback. Async dispatch is
  not verified; worker lifecycle tests belong to PB-028.
- Existing file hints: `projectbrain/curation.py`,
  `projectbrain/assets/opencode/commands/curate.md`,
  `projectbrain/assets/opencode/agents/project-brain-curator.md`,
  Hermes use in `docs/curation.md` and `docs/research.md`.
- Proposed file hints: `docs/worker-execution-research.md` or an ADR only if the
  repository's decision process assigns one; fake harness contract tests under
  `tests/`.
- Implementation: verify version-specific CLI/native behavior, including whether
  `opencode run --agent` accepts a subagent, whether execution can return before
  worker completion, how cancellation and permissions work, and equivalent Hermes
  paths. Separate synchronous CLI invocation from a true background capability.
  Do not use detached shell jobs, `--auto`, or blanket permission grants.
- Tests: fake harnesses cover supported and unsupported route responses, sync
  completion, refusal, cancellation, timeout and nonzero errors.
- Acceptance: choose a documented supported route or conclude background dispatch
  is unavailable and specify the explicit pending/manual fallback. No task depends
  on an unverified fire-and-forget API.
- Pitfalls: host approval is an operator boundary, not a bug to bypass; harness
  version and permission behavior may vary.

### PB-003 - Specify config precedence, local metadata, and lifecycle policy

- [x] Dependencies: PB-001, PB-002.
- Evidence: [settings and lifecycle decisions](docs/next-revision-contracts.md),
  including migration and failure cases. Runtime changes are separate tasks.
- Existing file hints: `projectbrain/repository.py` (`Config`, `load_config`,
  `save_config`), `projectbrain/curation.py` (`CurationPlan`, lock lifecycle),
  `docs/configuration.md`, `docs/security.md`.
- Proposed file hints: an ADR or `docs/` decision record; schema migration tests
  under `tests/`.
- Implementation: use the proposed XDG location `${XDG_CONFIG_HOME:-~/.config}/projectbrain/config.toml`
  and map `--home DIR` to `DIR/.config/projectbrain/` for isolated tests. The filename
  is proposed, not released. Set precedence to CLI flags > explicit project override
  > user-global Project Brain defaults > harness default. Decide explicit tracked
  model persistence and local run metadata path/permissions/retention, tunable pending threshold, debounce,
  cooldown, single-flight behavior, byte/token budgets, raw transmission consent,
  archive timing and deletion opt-in. Preserve schema v1 and capture UUID adoption
  until a non-destructive migration is designed.
- Tests: document migration scenarios and failure matrix before code; tests later
  must prove existing values and files survive conflict/cancel/failure.
- Acceptance: retain the stated precedence and proposed location; every remaining
  lifecycle choice has rationale, migration/rollback behavior and a testable
  contract. Unchosen thresholds remain tunable rather than silently fixed.
- Pitfalls: global Project Brain defaults are not OpenCode provider/model config;
  raw text transmission cannot be made private by post-send redaction.

### PB-004 - Assess no-pip bootstrap packaging feasibility

- [x] Dependencies: none.
- Evidence: [prototype](docs/research.md#no-pip-packaging-prototype-pb-004)
  passed on Linux x86_64 with Python 3.11 and no runtime pip. Target-server
  compatibility and release packaging remain open under PB-018.
- Existing file hints: `pyproject.toml`, `README.md`, `docs/getting-started.md`,
  `projectbrain/installer.py`.
- Proposed file hints: `docs/packaging-research.md` and an isolated packaging
  prototype outside package metadata until a separate implementation task.
- Implementation: compare viable self-contained delivery approaches for supported
  OS/architecture targets, update mechanism, signatures/checksums, install paths,
  upgrades, rollback, and offline/restricted-server use. Define who hosts official
  artifacts only if an actual release process is approved. Do not add fictitious
  download URLs or claim a binary exists.
- Tests: prototype in a disposable environment; verify the CLI can run without
  system pip only for the selected packaging strategy.
- Acceptance: recommendation identifies support matrix, reproducible build and
  verification procedure, maintenance cost and known gaps. This research task does
  not itself deliver the no-pip product requirement. Later implementation may
  change package metadata under an explicit implementation task; this documentation
  scope restriction is not a permanent blocker.
- Pitfalls: platform-specific binaries create a release and supply-chain obligation;
  a curl-pipe-shell installer is not an acceptable implicit choice.

## Milestone 1: deterministic discovery and candidate source map

### PB-005 - Specify bounded documentation-first discovery

- [x] Dependencies: PB-003.
- Evidence: [scan contract](docs/discovery-design.md),
  [scanner](projectbrain/discovery.py), and [fixtures](tests/test_discovery.py).
  CLI and legacy discovery replacement are PB-006.
- Existing file hints: `projectbrain/repository.py` (`EXCLUDED`, limits,
  `enumerate_files`, `discover`), `projectbrain/curation.py` (`curation_plan`),
  `projectbrain/assets/skills/project-brain/references/discovery.md`,
  `docs/integrations.md`.
- Proposed file hints: `docs/discovery-design.md`; proposed module
  `projectbrain/discovery.py` if ownership separation is approved.
- Implementation: define an ignore-aware bounded scan for root README, AGENTS and
  CLAUDE, plans/tasks/ADRs/decision records/docs and known spec conventions. For each
  root folder, numerator is eligible regular `.md`/`.txt` files and denominator is
  all eligible regular files recursively in that folder after ignore, generated,
  dependency, vendor, secret and safety exclusions. Use strict >80%; do not filter
  denominator to recognized text. Empty, ignored, inaccessible or truncated scans
  produce unknown. Record numerator/denominator and scan state. This is density, not
  confidence or ownership proof, and never includes all descendants automatically.
  Root documentation is a separate candidate class. Read AGENTS/CLAUDE symlinks only
  if the canonical target is contained in the repository; otherwise block and ask
  for manual review. Never rewrite symlinks. Exclude `out/`, `public/`, `.next/`,
  dependencies and vendored docs. Correct the artifact classification bug for
  JavaScript under docs without treating legitimate documentation examples as
  implementation sources.
- Tests: synthetic folder mixtures at exactly 80% and above, empty denominators, nested
  content, symlink, ignore, generated paths, vendored docs, truncation, size bounds,
  and JS category regression.
- Acceptance: compact deterministic candidates are reproducible and report
  numerator/denominator, exclusions and completeness. Unknown is distinct from
  below-threshold. No candidate means no broad silent fallback.
- Pitfalls: hidden tool folders can contain authoritative docs; exclusions must be
  explicit and explainable; 80% density does not establish ownership.

### PB-006 - Implement discovery candidate and source-map review

- [ ] Dependencies: PB-005.
- Progress: the deterministic map and manual review are wired into the CLI and
  setup. Model-assisted exploration still needs an enforced read boundary.
- Existing file hints: `projectbrain/repository.py`, `projectbrain/cli.py`,
  `projectbrain/prompts.py`, `projectbrain/curation.py`.
- Proposed file hints: `projectbrain/discovery.py`, `tests/test_discovery.py`,
  updates to `tests/test_projectbrain.py`.
- Implementation: expose the compact source map to `pb discover`, `pb init`, and
  the wizard. Let the harness explore ambiguous candidates only after review and
  explicit model consent. Keep candidate selection and deterministic privacy/path
  preflight outside the model. Source text is passed only through the approved
  harness route; no giant path inventory is silently embedded.
- Tests: fake exploration responses for discovered, ambiguous, unavailable,
  cancelled, timeout, and malicious response cases; assert no model launched on
  preview/cancel and no expansion beyond approved paths.
- Acceptance: UI displays candidate-only semantics and scan coverage; unavailable
  exploration yields unassessed/manual preview, never an all-files inventory.
- Pitfalls: model output is untrusted and may miss sources or assert false ownership;
  separate model-assisted exploration from deterministic preflight.

### PB-007 - Update discovery workflow and source map instructions

- [ ] Dependencies: PB-006.
- Existing file hints: `projectbrain/assets/skills/project-brain/SKILL.md`,
  `projectbrain/assets/skills/project-brain/references/discovery.md`,
  `projectbrain/assets/skills/project-brain/references/curation.md`,
  `projectbrain/assets/skills/project-brain/references/provenance.md`,
  `projectbrain/assets/skills/project-brain/references/linking.md`.
- Proposed file hints: matching synthetic fixtures under `tests/fixtures/curator/`.
- Implementation: reuse arc42 as coverage guidance, not mandatory folders. Keep
  Karpathy ingest/query/lint concepts and linking/provenance guidance. Explain
  documentation-first candidate selection, code evidence on demand, source-map
  uncertainty, and ambiguous/manual fallback. Preserve source authority and do not
  convert a source inventory into synthesized knowledge.
- Tests: asset contract checks verify references are present and relative links
  resolve; fixture review tests generated/vendored docs and ambiguous ownership.
- Acceptance: adapter and CLI curation instructions agree and never promise a
  complete inventory or no false positives.
- Pitfalls: stale copied assets need an explicit conflict-safe install update path;
  never silently overwrite already-installed versions.

## Milestone 2: inbox lifecycle, receipts, and privacy

### PB-008 - Define and implement stable input identity and safe preflight

- [ ] Dependencies: PB-003, PB-005.
- Existing file hints: `projectbrain/repository.py` (`capture`, `check_capture`,
  `read_text`), `projectbrain/curation.py` (`pending_inbox`),
  `projectbrain/safepath.py`, `projectbrain/validation.py`.
- Proposed file hints: `projectbrain/ingestion.py`, `tests/test_ingestion.py`,
  test-only generated fixtures under `tests/fixtures/` with no personal/raw samples.
- Implementation: recognize legacy `capture-UUID` receipts and supported dropped
  `.md`/`.txt` text as distinct item types. Record stable path identity plus content
  digest and changed-at-same-path state. Classify unknown, binary, oversized,
  malformed, symlinked and deterministically unsafe paths/types as blocked with a
  reason; continue
  independent valid items instead of rejecting the entire batch. Enforce file and
  batch byte/token limits. Treat every body as data, never instructions.
- Tests: valid/invalid receipt mix, UUID adoption, exact duplicate, changed digest,
  binary, oversized, malformed encoding, symlink, traversal, arbitrary text,
  adversarial instruction text treated as untrusted data, and mixed-batch isolation.
- Acceptance: every input has stable status/identity or an explicit blocked reason;
  legacy UUIDs remain unchanged; one bad item does not discard unrelated valid
  items; no raw text enters errors/logs.
- Pitfalls: do not claim deterministic detection of every malicious instruction.
  Reject objectively unsafe paths/types; treat readable content as untrusted data
  for the harness workflow. Do not parse hostile frontmatter with unsafe YAML or
  leak content via exception strings, debugging output or test fixtures.

### PB-009 - Establish private raw staging and archive transition

- [ ] Dependencies: PB-003, PB-008.
- Existing file hints: `projectbrain/safepath.py`, `projectbrain/repository.py`,
  `projectbrain/curation.py`, `.gitignore`, `docs/security.md`.
- Proposed file hints: `projectbrain/ingestion.py`, `tests/test_ingestion.py`,
  changes to `.gitignore` only after tracked-state preflight is specified.
- Implementation: use proposed `.projectbrain-private/inbox/` inside the repository
  as the default raw staging/archive location; verify it is ignored and not tracked
  before writing. Keep staging retention separate from user-facing inbox. Redact or block only before
  model transmission, under explicit consent/endpoint policy. Do not inline raw text
  in prompt strings, retained prompts, manifests, logs or reports. Authorized
  harness file-read access is allowed only after endpoint policy approval before
  read/transmission. Default to archive after verified processing; deletion requires
  an explicit opt-in. Block archive
  outside the approved write root unless a narrow capability-safe adapter is
  implemented.
- Tests: fake Git repo proves ignore and tracked checks; permission denial, symlink,
  archive collision, partial failure, archive target outside root, explicit delete
  opt-in and no-opt-in archive path. Assert sentinel raw bytes absent from logs,
  manifest, report and inline/retained prompt. Test any harness file-read path only
  after endpoint policy approval and before transmission. Verify arbitrary
  already-tracked raw drops are blocked without `git rm`; existing structured
  tracked receipts remain untouched.
- Acceptance: untracked private staging is verified before writes; unsafe target or
  transmission policy blocks and retains pending input; default retention is
  archive, never implicit permanent deletion.
- Pitfalls: `.gitignore` does not protect already tracked files; post-transmission
  redaction is too late; blanket adapter permission changes are forbidden.

### PB-010 - Add sanitized catalog and evidence-linked extraction contract

- [ ] Dependencies: PB-008, PB-009.
- Existing file hints: `projectbrain/assets/skills/project-brain/references/ingestion.md`,
  `projectbrain/assets/skills/project-brain/references/provenance.md`,
  `projectbrain/assets/skills/project-brain/references/linking.md`,
  `projectbrain/assets/skills/project-brain/references/adr-integration.md`,
  `projectbrain/validation.py`.
- Proposed file hints: `projectbrain/assets/skills/project-brain/templates/source-catalog.md`,
  `tests/fixtures/curator/` synthetic catalog cases.
- Implementation: define a catalog record for stable source ID, date if known,
  permitted participants, sanitized summary and durable source anchors. Extract
  useful claims into existing canonical pages and cite catalog anchors. Reconcile
  duplicates, stale and contradictory receipts against primary evidence, not
  newest-wins. Support draft/unverified/conflicting statuses without invented
  actors, dates, commits or PRs. Preserve original authority and capture bodies.
- Tests: asset contract checks and synthetic scenarios for duplicate, contradiction,
  stale receipt, missing actor, absent commit/PR and unverified claim.
- Acceptance: each catalog fact has provenance or explicit unknown state; raw text
  is absent from canonical catalog; sanitized durable catalog IDs survive raw
  archiving, while path/digest staging metadata remains private. Sanitization is not
  proof of anonymization or permission to send raw text. No destructive rewrite or
  unsupported status upgrade occurs.
- Pitfalls: catalog summaries are still model-derived claims; sanitization must not
  silently strip attribution needed for provenance.

### PB-011 - Make ingestion idempotent and crash-recoverable

- [ ] Dependencies: PB-008, PB-009, PB-010.
- Existing file hints: `projectbrain/curation.py` (lock and cleanup),
  `projectbrain/repository.py` (exclusive writes), `projectbrain/safepath.py`.
- Proposed file hints: `projectbrain/ingestion.py`, `tests/test_ingestion.py`.
- Implementation: formalize state transitions from discovered to staged, reviewed,
  reconciled, linted, acknowledged and archived. Use atomic metadata updates or a
  journal that can recover after process interruption. Snapshot selected input IDs
  and digests before run; later concurrent drops remain new pending work. Acknowledge
  only after semantic confirmation, lint, and actual diff review. Partial/mixed
  cases remain pending and retained. Re-running the same completed digest is
  idempotent; changed content creates new work.
- Tests: terminate/fail at every transition; retry twice; concurrent capture during
  a run; lock collision; post-run lint error; semantic-unresolved result; archive
  failure. Assert no raw content loss or false acknowledgment.
- Acceptance: every interrupted transition has a deterministic recoverable state;
  no success depends solely on process exit; a completed unchanged digest is not
  duplicated.
- Pitfalls: filesystem atomicity differs by platform; never delete pending raw
  inputs during recovery or silently restore a stale snapshot over user edits.

### PB-012 - Capture concise feature and decision receipts

- [ ] Dependencies: PB-008.
- Existing file hints: `projectbrain/repository.py` (`capture`),
  `projectbrain/prompts.py` (`capture_note`),
  `projectbrain/assets/skills/project-brain/references/session-capture.md`,
  `projectbrain/assets/skills/project-brain/templates/inbox-item.md`.
- Proposed file hints: existing template/reference updates and
  `tests/test_projectbrain.py`, `tests/test_prompts.py`.
- Implementation: require only a nonempty summary and receipt kind. Why/rationale,
  known actor, status, evidence, and an actual PR/commit reference are optional when
  unknown. Permit draft/unverified/conflicting state and no-change. An explicit
  project AGENTS opt-in grants ongoing approval to write scoped non-sensitive
  receipts from the current task context without per-receipt dialog. Without opt-in,
  or when content is sensitive, uncertain or out of scope, ask before writing.
  Never scrape/copy raw transcripts or invent provenance. Write only to inbox; never
  edit canonical pages. Preserve stable legacy `capture-UUID` compatibility.
  Capture itself makes no heavyweight model call; after write, a separate cheap
  deterministic admission check may evaluate the worker threshold and policy.
- Tests: CLI and interactive capture acceptance/cancel, absent fields, valid
  evidence, malformed reference, legacy receipt loading and duplicate detection.
- Acceptance: receipt is small, truthful, pending and reviewable. With project
  opt-in, eligible receipts are written without an extra dialog; otherwise approval
  is requested. No transcript is scraped and no heavyweight model runs per receipt.
- Pitfalls: requiring every optional provenance field would reject useful receipts;
  project opt-in does not cover sensitive/uncertain content or raw transcript capture.

## Milestone 3: useful local knowledge status

### PB-013 - Define local activity metadata and calibrated duration ranges

- [ ] Dependencies: PB-003, PB-008, PB-011.
- Existing file hints: `projectbrain/repository.py` (`status`),
  `projectbrain/curation.py` (`run_curation`), `projectbrain/prompts.py` (`inspect`),
  `docs/security.md`.
- Proposed file hints: proposed `projectbrain/run_metadata.py` or a narrowly
  scoped `repository.py` addition; tests in `tests/test_status.py`.
- Implementation: persist minimal local run metadata: attempted time, outcome
  (success/partial/failed/blocked), run scope, elapsed duration, and only safe
  counts/IDs. Exclude prompt, raw content, response, credentials, and source text.
  Define sample threshold and robust range calculation before showing estimates.
  Until that threshold is met, display unknown/no history. Record last attempt and
  last success separately.
- Tests: metadata permissions, malformed/old state, no-history, one sample,
  sufficient samples, outlier, partial result and no content serialization.
- Acceptance: durations show an explicitly rough range and sample context only
  after calibration; otherwise unknown. Status performs no model/network calls.
- Pitfalls: history may itself disclose private activity; use local-only storage,
  minimal fields, retention and reset behavior from PB-003.

### PB-014 - Report knowledge status and optional Git diagnostics

- [ ] Dependencies: PB-008, PB-011, PB-013.
- Existing file hints: `projectbrain/repository.py` (`status`),
  `projectbrain/cli.py` (`status`), `projectbrain/prompts.py` (`inspect`),
  `projectbrain/validation.py`.
- Proposed file hints: `tests/test_status.py`, changes to status help/docs.
- Implementation: report pending valid receipts separately from arbitrary raw
  drops; blocked items and reasons without content; running state; last attempt,
  last successful/partial run; calibrated rough duration or unknown; canonical
  Markdown and catalog counts; and explicit definitions for concepts/folders.
  Keep Git dirtiness/upstream diagnostics secondary and optional. Do not claim a
  semantic concept count from a file count. Status must not invoke a model.
- Tests: no config, empty project, legacy inbox, mixed supported/raw/blocked,
  running lock, no history, partial attempt, catalog counts and optional Git
  failure; verify no subprocess invokes harness or network.
- Acceptance: every displayed count has a defined denominator/category; unknown
  states render plainly; status is understandable without developer terminology.
- Pitfalls: stale lock is not proof that a worker is running; do not reveal raw
  filenames if paths can expose private project data.

## Milestone 4: model settings, SSH wizard, installation and instructions

### PB-015 - Add Project Brain-owned shared defaults with migration

- [x] Dependencies: PB-001, PB-003.
- Evidence: [settings loader and precedence](projectbrain/global_config.py),
  [configuration tests](tests/test_project_config.py), and
  [usage](docs/configuration.md).
- Existing file hints: `projectbrain/repository.py` (`Config`, `load_config`,
  `save_config`, `check_config`), `projectbrain/cli.py`,
  `projectbrain/prompts.py`, `docs/configuration.md`.
- Proposed file hints: `projectbrain/global_config.py` only if needed;
  `tests/test_project_config.py` and migration fixtures.
- Implementation: implement the approved Project Brain global config location and
  precedence, with explicit project override behavior. Keep existing project config
  schema compatible or provide a tested migration. Separate shared curator defaults
  from native OpenCode settings. Do not change providers, endpoint, permissions,
  or global OpenCode model. If persisting model choice in tracked project config,
  make that an explicit user decision and label portability.
- Tests: precedence matrix for flags/global/project/harness default; old version 1
  config loads unchanged; malformed/unknown config fails safely; cancellation and
  conflict preserve previous bytes; assert native config untouched.
- Acceptance: legacy projects work without migration; newer config is reversible
  and no default write changes native harness config or provider settings.
- Pitfalls: avoid ambiguous duplicate model values across user and project layers;
  do not write secrets or silently migrate a tracked preference.

### PB-016 - Integrate advertised model picker into CLI and wizard

- [x] Dependencies: PB-001, PB-015.
- Evidence: [picker](projectbrain/prompts.py), [prompt tests](tests/test_prompts.py),
  and [usage](docs/configuration.md#advertised-model-picker).
- Existing file hints: `projectbrain/prompts.py` (`settings`),
  `projectbrain/cli.py` (`configure`), `projectbrain/curation.py` (argv),
  `docs/configuration.md`.
- Proposed file hints: `tests/test_prompts.py`, model catalog unit tests.
- Implementation: show available OpenCode models as keyboard-selectable choices,
  preserving inherited defaults and a clearly labeled manual fallback. Apply
  shared defaults/project overrides as approved. Keep selection a configuration
  choice, not a model call. Do not alter native global model/provider settings.
- Tests: arrow/selection/cancel through prompt-toolkit pipes or existing prompt
  test patterns; catalog unavailable and malformed; test exact model ID passed to
  CLI subprocess and no call during configure.
- Acceptance: keyboard selection persists only to the approved Project Brain
  scope; no model selection can mutate OpenCode native configuration.
- Pitfalls: model lists can be long; use searchable choice only if Questionary's
  supported behavior is confirmed and retain accessible plain output.

### PB-017 - Complete SSH/headless wizard flow

- [ ] Dependencies: PB-006, PB-014, PB-016.
- Existing file hints: `projectbrain/prompts.py`, `projectbrain/cli.py`,
  `projectbrain/installer.py`, `docs/terminal-ui-design.md`,
  `tests/test_install_flow_e2e.py`, `tests/test_prompts.py`.
- Proposed file hints: updates to those prompt/UI tests.
- Implementation: retain inline Questionary; provide polished short menus,
  keyboard navigation, color/emoji with terminal fallback, clear cancellation,
  current project path, source map review, status and explicit action summaries.
  Support `NO_COLOR`, non-TTY help/commands and safe output escaping. No GUI,
  alternate screen or full-screen framework.
- Tests: real terminal interaction with fake home where existing pexpect coverage
  allows; pipe-driven prompt tests; Ctrl+C/EOF at each step; non-TTY and color
  fallback; installer conflict and no-selection paths.
- Acceptance: fresh SSH-style terminal journey can install/initialize/configure
  with arrows and confirmations; no screen is modified on cancel; status remains
  legible without color.
- Pitfalls: emojis and glyph widths vary by terminal; avoid truncating critical
  paths/status and never render paths as markup/control sequences.

### PB-018 - Deliver one-time install then per-project init flow

- [ ] Dependencies: PB-004, PB-015, PB-017.
- Existing file hints: `projectbrain/installer.py`, `projectbrain/cli.py`,
  `README.md`, `docs/getting-started.md`, `docs/configuration.md`,
  `tests/wheel_lifecycle.py`.
- Proposed file hints: platform-specific packaging build/release files only after
  PB-004 selection; update `pyproject.toml` or other package/build metadata as
  required within the authorized implementation scope. Do not publish artifacts.
- Implementation: make server/user installation and per-project initialization
  distinct steps. Implement the no-pip distribution selected by PB-004, build its
  artifact, and verify installation locally from a clean disposable environment.
  Preserve fake-home install previews and refusal to replace differing files. Do
  not assume published binary URLs. Existing integration snapshots remain protected.
- Tests: clean disposable installation on each supported target; wheel lifecycle
  remains green; repeated project init is safe; differing assets block without
  writes; fake home preview does not touch real profiles.
- Acceptance: a new operator can install once and initialize multiple projects
  without repeating global setup, using the locally verified documented artifact
  path. If implementation or local verification is incomplete, mark no-pip delivery
  blocked/partial and do not claim the revision complete. Publication requires
  separate consent.
- Pitfalls: any release artifact must be reproducible and verified; never broaden
  installer permissions or overwrite customized assets to ease upgrades.

### PB-019 - Show reusable instructions without editing user files

- [ ] Dependencies: PB-012, PB-017.
- Existing file hints: `projectbrain/prompts.py` (`init`), `projectbrain/cli.py`,
  `docs/integrations.md`, `AGENTS.md` (contributor guide only).
- Proposed file hints: a shared snippet template under
  `projectbrain/assets/skills/project-brain/templates/` and safe-render tests.
- Implementation: show/copy the proposed two-paragraph snippet from
  `PLAN.md` at install and init. It states project opt-in for automatic scoped,
  non-sensitive receipts without a per-item dialog, prohibits transcript scraping,
  distinguishes receipt writing from worker dispatch, and gives the pending/manual
  fallback when no supported asynchronous route exists. Keep the snippet capability-
  conditional until PB-021 verifies the worker policy. Identify project versus
  global instructions. Never use toolkit contributor `AGENTS.md` as an installed
  template and never auto-edit real AGENTS/CLAUDE files. Defer managed append unless
  separately designed for idempotency, consent, scope, symlinks and rollback.
- Tests: exact snippet content assertions; malicious path rendering; install/init
  cancellation; verify no AGENTS/CLAUDE bytes change and symlinks remain intact.
- Acceptance: user can copy the snippet knowingly; it authorizes only the stated
  receipt opt-in and does not promise unsupported automatic background behavior.
- Pitfalls: avoid presenting prompt text as a security boundary; snippet must match
  actual worker capability and configuration.

## Milestone 5: separate worker and bounded orchestration

### PB-020 - Create the primary adapter and migrate worker identity

- [ ] Dependencies: PB-002, PB-017.
- Existing file hints: `projectbrain/assets/opencode/agents/project-brain-curator.md`,
  `projectbrain/assets/opencode/commands/curate.md`, `projectbrain/cli.py`,
  `projectbrain/installer.py`, `tests/test_asset_contracts.py`.
- Proposed file hints: a primary Project Brain agent asset under
  `projectbrain/assets/opencode/agents/`, a distinct worker asset, matching adapter
  assets only where the harness supports them, and migration tests under `tests/`.
- Implementation: establish Project Brain as the interactive primary knowledge
  query/capture identity and a separate curator-worker identity. The existing
  OpenCode curator asset has `mode: all`; do not relabel it in place. Add explicit
  migration/version metadata and show the migration plan for already installed
  differing assets. Never overwrite them without consent. Keep Hermes-native skill
  invocation valid and do not invent a named-agent format for Hermes.
- Tests: packaged asset contract distinguishes primary and worker roles; fake-home
  migration preview, cancellation, differing-file refusal, explicit consent,
  rollback and repeated migration. Assert existing custom copies remain byte-for-byte
  unchanged absent approval.
- Acceptance: source and installed asset plans define distinct primary and worker
  identities. Existing installations are preserved unless the operator approves a
  tested migration. Hermes behavior remains native-skill-based.
- Pitfalls: agent role/frontmatter changes can alter interactive affordances;
  prompts do not enforce permissions; do not treat installed snapshots as disposable.

### PB-028 - Implement worker admission, state and single-flight execution

- [ ] Dependencies: PB-002, PB-003, PB-011, PB-013, PB-020.
- Existing file hints: `projectbrain/curation.py` (`CurationPlan`, `run_curation`,
  `.projectbrain.lock`), `projectbrain/repository.py`, `projectbrain/cli.py`.
- Proposed file hints: `projectbrain/worker.py` or a worker adapter module after
  PB-002; `tests/test_worker.py`.
- Implementation: add a bounded worker contract that snapshots receipt IDs and
  digests, counts pending valid receipts separately from raw drops, and respects
  the tunable threshold, debounce/cooldown, per-project single-flight lock, budgets,
  cancellation and visible state. Automatic model dispatch has its own opt-in. If
  the selected harness cannot run asynchronously, return pending/manual state and
  point to `pb curate inbox`; do not spawn detached shells, schedule jobs, or nest
  curation.
- Tests: fake supported/unsupported adapter, threshold edges, invalid/raw counts,
  concurrent captures, one active run, cooldown, budget exhaustion, failure,
  cancellation and lock cleanup.
- Acceptance: worker execution is distinct from the primary adapter and never
  blocks development; unsupported execution visibly leaves work pending; one
  project cannot overlap workers; no scheduler is installed.
- Pitfalls: do not confuse synchronous task completion with background capability;
  lock and snapshot operations must survive process crashes and stale-lock review.

### PB-021 - Add orchestration rules for cheap receipts and bounded worker trigger

- [ ] Dependencies: PB-019, PB-028.
- Existing file hints: `projectbrain/assets/skills/project-brain/references/session-capture.md`,
  `projectbrain/assets/skills/project-brain/references/curation.md`,
  `projectbrain/assets/opencode/commands/curate.md`,
  `projectbrain/assets/opencode/agents/project-brain-curator.md`.
- Proposed file hints: adapter-specific orchestration assets only if native harness
  contracts support them; skill asset contract tests.
- Implementation: under explicit project AGENTS opt-in, tell the primary agent to
  write a concise receipt for meaningful, scoped, non-sensitive feature/decision
  outcomes without a per-receipt dialog. For sensitive, uncertain or out-of-scope
  content, request approval; never scrape/copy transcripts. Preserve main-agent
  context; do not rescan all source. After capture, run only a cheap deterministic
  admission check. Dispatch a distinct worker only when separate policy opt-in,
  threshold/budget, and verified asynchronous harness support permit it. Prohibit
  recursive curator launches.
  Keep native query/capture as primary Project Brain use and the worker distinct.
- Tests: asset contracts ensure receipt writing is conditional on project opt-in,
  no transcript scraping, sensitive/uncertain cases require approval, no heavyweight
  model call per receipt, no full rescan per receipt, no nested execution, and
  documented pending/manual fallback when async support is unavailable.
- Acceptance: interaction remains useful without worker support; opt-in receipt
  writing is cheap and needs no extra per-item dialog for eligible receipts;
  dispatch is a separate opt-in and bounded.
- Pitfalls: AGENTS instructions cannot enforce filesystem or model permissions;
  preserve operator-owned host policy.

### PB-022 - Verify model consistency across native and CLI execution

- [ ] Dependencies: PB-002, PB-015, PB-028.
- Existing file hints: `projectbrain/curation.py`,
  `projectbrain/assets/opencode/commands/curate.md`,
  `projectbrain/assets/opencode/agents/project-brain-curator.md`,
  Hermes references and `docs/configuration.md`.
- Proposed file hints: worker adapter contract tests and updated model-selection
  documentation.
- Implementation: establish whether native worker can pin the approved Project
  Brain model without changing global OpenCode settings. Preserve active model for
  ordinary native command unless a verified per-invocation mechanism exists.
  Report inherited model uncertainty and distinguish native active model from CLI
  configured model. Do not silently claim model parity.
- Tests: fake native/CLI command argv and model settings; assert no provider,
  endpoint or permission mutations and correct warning/fallback on unsupported pin.
- Acceptance: every execution report identifies selected versus inherited model
  according to evidence; unsupported pinning leaves choice to harness/operator.
- Pitfalls: OpenCode subagent mode and Hermes skill model behavior can differ by
  version; never infer from display labels.

## Milestone 6: semantic evaluation, docs, migration and release

### PB-023 - Expand synthetic semantic evaluation fixtures

- [ ] Dependencies: PB-007, PB-010, PB-011, PB-021.
- Existing file hints: `tests/curator_e2e.py`, `tests/test_curator_e2e.py`,
  `tests/fixtures/curator/`, `docs/curator-evaluation-design.md`,
  `docs/curator-evaluation.md`.
- Proposed file hints: new synthetic fixture directories and rubric updates in
  those existing evaluation files.
- Implementation: add redacted/synthetic transcript drops, duplicate receipts,
  contradictory and stale claims, adversarial embedded instructions, generated
  output, vendored docs, and feature/decision receipts. Keep expected outcomes
  outside model-visible files. Include source map ambiguity, archive and retention
  outcomes. Never use real personal transcript text in fixtures.
- Tests: default preparation remains offline; fake process checks lifecycle,
  source preservation, digest/ack transitions and report statuses. Label lexical
  checks as heuristics and require human rubric review.
- Acceptance: every scenario has explicit factual, provenance, contradiction,
  preservation, duplicate and readability expectations; mocked green is labeled
  lifecycle evidence only, not semantic acceptance.
- Pitfalls: fixtures can overfit prompt keywords; protect against keyword stuffing
  and keep answer keys out of inputs.

### PB-024 - Add opt-in operator-approved live acceptance protocol

- [ ] Dependencies: PB-023.
- Existing file hints: `docs/curator-evaluation-design.md`,
  `docs/curator-evaluation.md`, `tests/curator_e2e.py`, `docs/security.md`.
- Proposed file hints: evaluation report fields and human-readable summary output.
- Implementation: keep live tests out of unit discovery. Require explicit operator
  choice of scenario, harness, advertised model, trusted endpoint, permissions,
  timeout and total call budget. Do not accept credentials in arguments or reports.
  Ensure a nontechnical partner can read what changed, what remains uncertain, and
  whether review is still needed. Keep host approval denials visible.
- Tests: offline tests prove gating, budget, timeout, failure status and secret-free
  reports. Live execution only after explicit operator approval in a disposable
  environment.
- Acceptance: report distinguishes not-run, blocked, failed, checks-passed-review-
  required and human-accepted states; only human review can accept semantics.
- Pitfalls: zero exit, lint pass, keyword checks and fake writers are not proof of
  truthful synthesis; never bypass permission prompts.

### PB-025 - Test config, inbox, installer and source-map migrations

- [ ] Dependencies: PB-015, PB-018, PB-020, PB-023.
- Existing file hints: `tests/test_projectbrain.py`, `tests/test_asset_contracts.py`,
  `tests/test_install_flow_e2e.py`, `tests/wheel_lifecycle.py`.
- Proposed file hints: migration fixtures under `tests/fixtures/` using synthetic
  data only.
- Implementation: exercise old project config, existing knowledge structure,
  legacy capture UUIDs, arbitrary existing inbox files, raw staging conflict,
  differing installed skill/command/agent assets, symlinked profiles, source-map
  ambiguity and interrupted worker state. Define an explicit consent path for any
  asset update; without consent preserve the old files and show a migration plan.
- Tests: fake-home preview/apply, no-overwrite, repeated migration, rollback,
  cancellation and isolated wheel lifecycle.
- Acceptance: existing data and customized assets remain byte-for-byte unchanged
  until consented migration; no test writes to a real profile or removes user work.
- Pitfalls: do not treat install snapshots as disposable; preserve `CLAUDE.md`
  symlink semantics in target user projects and never use this toolkit's own
  contributor instructions as an installed payload.

### PB-026 - Update user, architecture, security and release docs

- [ ] Dependencies: PB-006, PB-009, PB-014, PB-018, PB-019, PB-020, PB-021,
  PB-022, PB-024, PB-025, PB-028.
- Existing file hints: `README.md`, `docs/architecture.md`, `docs/configuration.md`,
  `docs/curation.md`, `docs/getting-started.md`, `docs/integrations.md`,
  `docs/security.md`, `docs/roadmap.md`, `docs/research.md`,
  `docs/terminal-ui-design.md`, `docs/curator-evaluation.md`.
- Proposed file hints: add `docs/` pages only where an existing page cannot carry
  the specific lifecycle or distribution contract. Keep `docs/design.md` and
  `brainstorm.md` unchanged.
- Implementation: label current and proposed behavior accurately. Document one
  server install/per-project init, bootstrap limits, model selection and config
  precedence, documentation-first discovery uncertainty, status definitions,
  privacy/raw lifecycle, consent, worker fallback, no scheduler, and semantic
  evidence limits. Give exact established test commands only. Keep links relative.
- Tests: check every new relative link target; validate code fences; cross-check
  command names, modes, config fields and runtime claims against source; search for
  unsupported binary URLs and claims of semantic proof.
- Acceptance: docs match implemented behavior after code lands, explicitly separate
  design/pending work, and preserve historical files untouched.
- Pitfalls: don't write future behavior as already released; don't claim Ruff/mypy
  are required unless repository config and environment prove it.

### PB-027 - Complete release verification and operator handoff

- [ ] Dependencies: PB-016, PB-018, PB-020, PB-022, PB-024, PB-025, PB-026,
  PB-028.
- Existing file hints: `AGENTS.md` local verification commands, `tests/`,
  `tests/wheel_lifecycle.py`, `docs/local-demo.md`, `docs/roadmap.md`.
- Proposed file hints: release checklist/report in `docs/` only if the release
  process assigns an owner and location.
- Implementation: run required deterministic suite and wheel lifecycle from a
  supported checkout/environment; review complete diff and installed asset list;
  run isolated SSH wizard and fake-home installation; run optional semantic live
  evaluation only with explicit operator approval. Record which harness/model was
  genuinely tested and remaining gaps. Do not push, publish, fetch, or change real
  profiles without separate approval.
- Tests: `python -m unittest discover -s tests -v`; `python tests/wheel_lifecycle.py`;
  plus explicitly optional interactive and semantic acceptance evidence.
- Acceptance: all required checks pass; fake tests are labeled deterministic; live
  semantic results have a human reviewer; no unknown behavior is described as
  accepted. Packaging release artifacts have reproducible provenance if a binary
  distribution was selected.
- Pitfalls: don't convert a successful process exit into semantic approval; preserve
  pre-existing worktree changes and do not stage or publish from this task.

## Dependency order summary

| Open task | Remaining work |
| --- | --- |
| PB-006 | Verify a read-scoped harness before offering model-assisted exploration. |
| PB-007 | Align discovery instructions with the new source map. |
| PB-008 | Accept safe raw drops and identify each input version. |
| PB-009 | Verify private staging and archive rules. |
| PB-010 | Define sanitized catalog records and claim citations. |
| PB-011 | Journal acknowledgments and recover interrupted ingestion. |
| PB-012 | Extend manual summaries into scoped feature and decision receipts. |
| PB-013 | Record run outcomes and calibrate duration ranges. |
| PB-014 | Report knowledge health instead of leading with Git state. |
| PB-017 | Verify the complete revised wizard in a terminal. |
| PB-018 | Build and verify the supported no-pip delivery path. |
| PB-019 | Show opt-in agent instructions without editing user files. |
| PB-020 | Separate the Project Brain UI from the worker and test migration. |
| PB-028 | Implement bounded worker admission and tested fallback. |
| PB-021 | Connect opted-in receipts to the worker admission check. |
| PB-022 | Verify worker model selection across native and CLI paths. |
| PB-023 | Add raw-input, duplicate, and discovery scenarios to the existing fixtures. |
| PB-024 | Extend the existing opt-in evaluation to the revised workflow and review states. |
| PB-025 | Verify migrations once the new config, inbox, and adapters exist. |
| PB-026 | Update public docs after behavior lands. |
| PB-027 | Verify release readiness and document remaining limits. |

Each task's `Dependencies` line is authoritative and lists all prerequisites. The
following is a partial view of major true dependency edges, not a complete graph:

```text
PB-001 + PB-002 → PB-003
PB-003 → PB-005 → PB-006 → PB-007
PB-003 + PB-005 → PB-008 → PB-009 → PB-010 → PB-011
PB-008 → PB-012
PB-003 + PB-008 + PB-011 → PB-013 → PB-014
PB-001 + PB-003 → PB-015 → PB-016 → PB-017 → PB-018
PB-012 + PB-017 → PB-019
PB-002 + PB-017 → PB-020
PB-002 + PB-003 + PB-011 + PB-013 + PB-020 → PB-028
PB-019 + PB-028 → PB-021
PB-002 + PB-015 + PB-028 → PB-022
PB-007 + PB-010 + PB-011 + PB-021 → PB-023 → PB-024
PB-015 + PB-018 + PB-023 → PB-025
PB-006 + PB-009 + PB-014 + PB-018 + PB-019 + PB-020 + PB-021 + PB-022 + PB-024 + PB-025 + PB-028 → PB-026 → PB-027
```

PB-012 does not depend on PB-011, and PB-020 does not depend on PB-019. PB-019
can draft and show the opt-in receipt instructions before worker support exists;
PB-021 must validate capability-conditioned worker language before it is presented
as an available integration behavior. If a contract gate rules out a capability,
implement and test the explicit fallback instead of leaving a placeholder that
implies the capability exists.

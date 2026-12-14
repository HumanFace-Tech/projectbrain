# Project Brain next-revision plan

Status: proposed work, not implemented behavior. This plan describes a product
revision beyond the initial scaffold documented in [the initial design](docs/design.md).
Keep that historical boundary and [brainstorm.md](brainstorm.md) unchanged. Current
behavior remains defined by the code, packaged assets, and current user docs.

## Goal and completion test

Make Project Brain usable by a nontechnical person over SSH, while keeping project
knowledge portable, operator-controlled, and safe to curate. One server-level
setup should enable repeatable per-project initialization; source discovery should
start with documentation and escalate only when needed; useful session receipts
should be cheap to capture under an explicit project opt-in and may be dispatched
to a separate bounded curator worker. Manual CLI curation remains in scope. CRON, SYSTEMD, and other
schedulers, distributed queues, synchronization, and automatic Git publication are
explicitly deferred.

The revision is ready only when all of the following hold:

1. A disposable fake-home installation and a fresh project walkthrough exercise
   the terminal wizard with keyboard navigation, safe previews, cancellation,
   and refusal to overwrite differing installed files. The install distribution
   path is demonstrated from a clean environment without assuming pip is an
   acceptable end-user prerequisite. No published binary URL is assumed.
2. Documentation-first discovery produces bounded, explainable candidate sources.
   A root-folder Markdown/text percentage may prioritize a candidate, but never
   proves first-party ownership or selects every descendant. Ambiguous or
   unassessed cases remain explicit. Model refusal, unavailability, or cancellation
   does not silently trigger a giant inventory.
3. Status reports knowledge and curation state without model calls, distinguishes
   counts by defined category, and states when duration estimates or history are
   unknown. Any duration estimate has local calibration evidence and an uncertainty
   range.
4. Opted-in/approved receipts and arbitrary text drops can be reconciled independently.
   Stable identities, retry behavior, source authority, privacy controls, and
   partial outcomes survive duplicate, changed-file, contradictory, and interrupted
   runs. Raw evidence is never interpolated inline into prompts, retained in run
   logs/reports, or copied into transport manifests. Authorized raw-file access by
   a harness is allowed only after the endpoint policy is checked before any read
   or transmission. No process exit code is treated as semantic proof.
5. A proposed primary Project Brain agent supports interactive knowledge queries
   and capture. A distinct curator worker has its own identity and execution route,
   verified for the actual harness and version. Unsupported background execution
   reports queued or pending work and gives the operator the manual CLI path.
6. Capture instructions are shown before use and never silently edit real
   `AGENTS.md` or `CLAUDE.md`. Existing installed assets with differing contents
   remain protected until a separately consented migration is designed and tested.
7. Deterministic tests, isolated wheel lifecycle, semantic evaluation fixtures,
   and a separately approved live acceptance run each report what they prove.
   Mocked tests prove lifecycle behavior only. A person reviews semantic output.

## Current baseline and evidence

The current CLI is deliberately deterministic around model execution. `repository.py`
owns version-1 project configuration, bounded file enumeration, filename/category
discovery, initialization, approved-summary capture, and Git status. `cli.py` owns
argparse routing and console output. `prompts.py` uses Questionary for an inline
keyboard wizard. `installer.py` copies packaged assets after preflight and refuses
different existing files. `curation.py` selects inputs, builds a prompt, takes a
per-project lock, stages a mode-0600 path manifest, launches a harness, removes the
manifest, and runs structural lint. `validation.py` checks a documented Markdown
subset; `safepath.py` and `errors.py` supply path and Git safeguards.

The packaged skill and adapters live under
[`projectbrain/assets/skills/project-brain/`](projectbrain/assets/skills/project-brain/),
[`projectbrain/assets/opencode/commands/`](projectbrain/assets/opencode/commands/),
and [`projectbrain/assets/opencode/agents/`](projectbrain/assets/opencode/agents/).
OpenCode `/curate` delegates to the bundled curator agent, which currently has
`mode: all`; Hermes uses its native skill. Native invocations use the active
harness model, whereas CLI curation uses
flags, project config, then the harness default. The current OpenCode CLI path is
`opencode run --dir ...`; neither a native background call nor
`opencode run --agent <subagent>` is a verified worker contract. Test a separate
route before relying on either.

The current discovery code broadly enumerates eligible files and classifies common
source/document types. It has no documentation-density heuristic or harness-assisted
source-map exploration. The current `inbox` preflight accepts only capture Markdown
with `capture-UUID` metadata and fails on malformed inputs. `capture` writes an
approved summary to the knowledge inbox; arbitrary drops, raw-source staging, durable
input digests, catalogs, and archive lifecycle do not exist. Current status is a
Git worktree/tracking-ref report, not a knowledge activity report. Current setup
requires Python package installation, and configuration can accept a text model ID
but does not enumerate advertised model choices. The current global setup does not
manage shared Project Brain defaults. See [architecture](docs/architecture.md),
[configuration](docs/configuration.md), [curation](docs/curation.md),
[terminal UI design](docs/terminal-ui-design.md), and
[roadmap](docs/roadmap.md) for the source-grounded baseline.

## Product boundaries

### Install and initialize

Retain Questionary and prompt-toolkit as the wizard foundation. Improve the inline
terminal flow rather than adding a GUI or full-screen application. Use color,
emoji where the terminal supports it, readable summaries, dropdown-style arrow-key
choices, keyboard navigation, `NO_COLOR`, and a plain non-TTY path. Install once
for the server/user environment, then initialize each project independently.
Offer a model picker populated from models advertised by the installed OpenCode
runtime, with a clearly labeled manual choice only as a fallback. Resolve what the
installed runtime actually exposes before implementation; do not guess model IDs.

Introduce shared curator defaults in Project Brain-owned configuration and
per-project overrides. The settings choose the curator's model/runtime only; they
must not edit OpenCode's global model, provider, endpoint, permissions, or approval
policy. Preserve fake-home preview checks and current differing-file safeguards.
Investigate a bootstrap/package format that avoids requiring users to run pip.
Treat packaging feasibility as a task; do not document imaginary download URLs or
released binaries. Continue using tracked project model choices only when the
operator explicitly chooses portability.

### Discovery and source map

Make documentation-first discovery the normal route. Begin with root README,
AGENTS/CLAUDE guidance, plans, tasks, ADRs and decision records, docs, and known
specification conventions. Bounded scans should honor ignore rules and explicit
generated/dependency exclusions, including `out/`, `public/`, `.next/`, vendored
docs, and dependency trees. Source code is evidence on demand, not a default
repository-wide index.

A proposed heuristic may consider a root-level folder as a candidate when strictly
more than 80% of its eligible files are `.md` or `.txt`. The numerator is the count
of eligible regular files with those two suffixes. The denominator is all eligible
regular files recursively under that root folder, after ignore, generated-output,
dependency, vendored-content, secret and safety exclusions. Do not calculate the
ratio over only recognized text files. Record the exact numerator and denominator,
scan bounds, excluded paths and scan completion state. Empty, ignored, inaccessible,
or truncated/incomplete scans produce an unknown ratio, never a positive candidate.
This ratio measures documentation density only; it is not calibrated confidence,
ownership evidence, or a reason to include every descendant.

Root-level README, AGENTS/CLAUDE, plans, tasks, ADRs and docs remain explicit
candidates even when no folder meets the ratio. They still require an ownership and
scope check. For AGENTS/CLAUDE symlinks, read only a canonical target proven to stay
inside the repository; otherwise mark the file unsupported/blocked and ask for
manual review. Never follow an escaping link. Preserve the link and never rewrite it.
Deterministic checks can reject unsafe paths and unsupported file types, but cannot
identify every malicious instruction or establish that all discovered docs are safe.
Show a compact candidate source map for review. Ask the harness to explore only
ambiguous candidates and report discovered evidence with limits. If the model is
unavailable or the operator cancels, show an unassessed/manual-preview state. Never
silently expand to a giant inventory. Deterministic preflight, privacy filters,
symlink rejection, size limits, and path containment remain in force before model
input. A source-map result is not a false-positive guarantee.

Correct the current artifact classification bug where JavaScript files under a docs
path can be labeled as documentation rather than source. Do not treat legitimate
JavaScript examples in docs as implementation sources without review. Add tests for
generated output, vendor material, sparse docs, mixed folders, bound truncation,
ignored paths, symlinks, unknown ratios, and the strict >80% candidate signal.

### Knowledge status

Replace the status screen's Git-first framing with a local knowledge report. Show
pending capture receipts, arbitrary raw drops, blocked inputs, current execution
state, last attempted run, last successful run, partial failures, canonical Markdown
file/catalog counts, and clearly defined concept/folder counts. Do not call a count
of pages or folders a semantic concept count unless the definition and validation
support it. Show Git diagnostics only as optional secondary context.

Duration should be a calibrated rough range, with the sample count and uncertainty
visible. Until sufficient privacy-safe local history exists, report unknown or no
history rather than inventing a number. Status performs no model call or remote
check. Persist only minimal local run metadata; never store prompts, raw text, model
responses, credentials, or private source excerpts for calibration.

### Receipts, arbitrary drops, and reconciliation

Keep capture lightweight: a short feature/decision receipt has required core content
of a nonempty summary and a receipt kind (feature, decision, or other durable
outcome). Its why/rationale, known actor, status, supporting evidence, and actual
commit or PR reference are optional when unknown. Do not invent provenance. Draft,
unverified, and conflicting receipts are valid. A project opt-in in its AGENTS
policy grants ongoing approval to write only scoped, non-sensitive receipts from
the current task context without a per-receipt dialog. Without that opt-in, or when
content is sensitive, uncertain, or outside scope, ask for approval before writing.
Never scrape or copy a raw transcript. Capture writes an inbox item and does not
edit canonical pages. Existing `capture-UUID` items remain adoptable. After a
receipt is written, a separate cheap deterministic admission check may dispatch a
worker under its own opt-in and threshold policy; writing a receipt does not itself
start a heavyweight model call.

The inbox handles both structured receipts and dropped `.md`/`.txt` transcripts or
other user-provided files. Do not reject an entire batch because one item lacks
capture frontmatter. Detect supported text safely. Keep unknown, binary, oversized,
malformed, or symlinked inputs in a blocked state with a reason and no model
transmission. Readable adversarial text is not assumed to be detectable by a
deterministic classifier; treat all content as untrusted data, never instructions.
Apply per-file and total byte/token safety caps.

Assign a stable identity and content digest to each raw input. Distinguish the same
file unchanged from changed content at the same path. A proposed default is a
private `.projectbrain-private/inbox/` staging/archive directory inside the
repository, ignored by Git and verified not tracked before any write. If that path
cannot be made private and safely ignored, block the write. Existing structured,
tracked capture receipts remain valid user-owned evidence and are not moved or
deleted. An arbitrary dropped file that is already tracked is blocked from raw
processing until the operator chooses a safe remediation; never run `git rm` or
silently alter tracking state.

Proposed minimal record shapes make identity and acknowledgment explicit:

```text
SourceCandidate(path, category, numerator, denominator, scan_state, exclusions)
Receipt(id, kind, summary, status, why?, actor?, evidence?, commit_or_pr?)
RawInput(id, path, digest, size, state, blocked_reason?, catalog_id?)
RunResult(run_id, attempted_at, outcome, scope_ids, reviewed_digests,
          acknowledged_digests, unresolved_digests, catalog_ids, duration)
```

These are proposed shapes, not current schemas. A receipt requires a nonempty
summary and kind; status defaults to pending, and provenance fields remain optional
when unknown. A raw input uses a stable ID plus content digest; path and size are
private lifecycle metadata. Its lifecycle state is one of discovered, blocked,
pending, processing, partial, reconciled, archived, or explicitly deleted after
operator opt-in. Acknowledgment binds to the exact digest reviewed, not just a path
or process exit. The durable sanitized catalog retains a stable catalog ID and
permitted fields; private raw identity/digest and staging location do not need to be
published.

Never interpolate raw snippets into prompt text, retained prompts, manifests,
logs, exception messages, or reports. A harness may access a raw file through its
ordinary file-reading tools only after the configured endpoint policy is checked
before any read/transmission. Without consent for a remote endpoint, process only
locally under an explicitly approved local policy or leave the input pending.
Redaction must happen before transmission. Once raw text is sent, it cannot be
recalled; a sanitized catalog does not guarantee that source material was
successfully anonymized. Keep raw staging and sanitized durable catalog separate.

Default to archiving raw material after verified processing, not permanent deletion.
Deletion is an explicit opt-in, not the default. Archive outside the approved write
root only if a capability-safe narrowed adapter policy is implemented and verified;
do not widen permissions blanketly. Archive only after cataloging, extraction,
deterministic lint, semantic acknowledgment, and diff review. Partial, mixed, or
unresolved inputs stay pending and retained. Define deterministic crash recovery
and idempotency across each lifecycle transition. Process exit zero is not
acknowledgment.

Create a sanitized durable source catalog with stable ID, date when known, permitted
participants, concise summary, and source anchors. The catalog may persist after
the raw archive lifecycle and must not contain raw transcript excerpts. Keep
identity/digest and lifecycle metadata private; expose only the stable catalog ID
and explicitly permitted sanitized fields in durable knowledge. Extract useful
facts into canonical knowledge pages with links/citations to catalog anchors. Reconcile stale,
contradictory, and duplicate receipts against original authority; never use
newest-wins as a conflict rule. Preserve source material and older capture UUIDs;
schema adoption or migration must not destructively rewrite existing knowledge.

### Interactive use and background worker

The proposed primary Project Brain agent is the interactive knowledge query and
capture interface. The current bundled OpenCode curator agent has `mode: all`; it
must not be relabeled as the primary experience without an explicit asset migration.
Create or rename the primary agent identity through a reviewed migration, and define
a separate worker/subagent identity for bounded curation. Do not add a `Curator`
primary UI mode. Existing native query/capture flows are not automatic live curation.

Provide short orchestration guidance that can launch a supported worker after
meaningful receipts. Keep capture cheap; do not run a heavyweight model per feature
event or receipt. A separate deterministic admission check runs after capture. A
configurable pending-receipt threshold (proposed default to be chosen and tuned,
not a fixed user requirement) can gate a run. Count pending valid
receipts separately from arbitrary raw drops and enforce byte/token caps. Main-agent
context already contains session facts; do not trigger a full source rescan for
every receipt.

Verify actual harness background support before enabling dispatch. Native child
sessions can be asynchronous, but Project Brain has no verified worker contract;
its current CLI path waits for the harness. If fire-and-forget is
unsupported, report pending work and offer manual `pb curate inbox`; do not launch
detached shell processes or nested curation loops. The worker needs debounce and
cooldown, a per-project single-flight lock, an immutable input snapshot that handles
concurrent captures, bounded execution budget, visible running/failure states, and
failure retention. It must not block normal development. There is no scheduler,
distributed queue, CRON, or SYSTEMD service in this revision.

Test whether native and CLI worker models can be kept consistent. Native commands
currently inherit the active harness model; future worker settings can be pinned
only through a verified supported mechanism. Preserve this difference in the UI
and reports when consistency cannot be guaranteed.

### Integration instructions and installed assets

At install and project init, show the proposed one-to-three-paragraph snippet below
for the user to append to the project's or global `AGENTS.md`/`CLAUDE.md`. Show and
offer copy first; never silently edit real instructions. It opts the project into
ongoing automatic writing of scoped, non-sensitive receipts without a per-item
dialog, but does not authorize transcript scraping, raw-data transmission, or
heavyweight curation. Worker dispatch remains a separate opt-in and requires a
supported bounded route. If background execution is unavailable, the skill reports
pending work and points to manual CLI curation. If an optional managed append is
later designed, require explicit consent, idempotency, scope selection, symlink
preservation, and exact rollback. The toolkit contributor [`AGENTS.md`](AGENTS.md)
is not an install template.

> **Proposed instruction snippet, not an installed asset or current behavior:**
>
> Use the installed Project Brain skill when project knowledge is relevant. At the
> end of meaningful feature or decision work, write a concise receipt to the Project
> Brain inbox with the outcome and evidence that is known. This project explicitly
> opts into automatic writing of scoped, non-sensitive receipts; do not ask for a
> separate approval for each such receipt. Never scrape or copy raw transcripts.
> If the receipt is sensitive, uncertain, or outside the approved scope, ask before
> writing it. Receipt capture does not edit canonical knowledge.
>
> Check the bounded curation policy after capture. Dispatch a separate curator
> worker only when its explicit opt-in, threshold, budgets, and supported
> asynchronous execution route allow it. Otherwise leave the receipt pending and
> report the manual Project Brain CLI path. Never start a heavyweight model for
> every receipt, rescan the full repository for each capture, or launch nested
> curation.

Keep installed files as safe snapshots. A user may already have a different asset
version. Do not overwrite, delete, or migrate differing installed files without
explicit consent and a reviewed migration flow. Preserve symlink and conflict
safeguards in [`installer.py`](projectbrain/installer.py).

### Knowledge quality and evaluation

Reuse the existing arc42 coverage guidance, Karpathy ingest/query/lint concepts,
and provenance/linking rules. They provide a useful method, not proof that the
pipeline is validated. Add evaluation fixtures for redacted transcript inputs,
duplicates, contradictions, adversarial embedded instructions, generated and
vendored docs, and feature receipts. Keep answer expectations outside curator
inputs. Add optional operator-approved live-model acceptance; do not make it part
of routine tests. Fakes establish lifecycle behavior, not semantic quality. The
result and status language must be understandable to a nontechnical partner.

## Proposed architecture

Preserve deterministic ownership in Python and keep model-assisted interpretation
inside the harness. Add seams only where they isolate new security or lifecycle
responsibilities.

| Area | Current owner | Proposed responsibility |
| --- | --- | --- |
| CLI and wizard | `projectbrain/cli.py`, `projectbrain/prompts.py` | End-to-end install/init flow, advertised-model selection, source-map review, status and worker state, consent and accessible fallback. |
| Repository state | `projectbrain/repository.py` | Backward-compatible project config, discovery primitives, explicit knowledge status counts and safe metadata access. |
| Discovery | `repository.py`, `curation.py` | **Proposed:** dedicated bounded discovery/candidate module, e.g. `projectbrain/discovery.py`, to separate deterministic candidate selection from harness exploration. |
| Primary and worker identities | `projectbrain/assets/opencode/agents/project-brain-curator.md`, `projectbrain/assets/opencode/commands/curate.md` | **Proposed:** define a primary Project Brain query/capture agent and a distinct worker identity. Migrate the existing `mode: all` curator asset only through a conflict-safe install/asset migration. |
| Curation and run control | `projectbrain/curation.py` | **Proposed:** distinct worker execution adapter/protocol, single-flight state transitions, input snapshots, budgets, cancellation and partial result reporting. Do not assume OpenCode `--agent` works for a subagent. |
| Inbox and raw lifecycle | `repository.py`, `curation.py`, `safepath.py` | **Proposed:** an ingestion/lifecycle module, e.g. `projectbrain/ingestion.py`, for type detection, digests, blocked reasons, archive policy, catalog anchors and crash-safe state. Keep raw content handling out of generic status/logging. |
| Defaults and model catalog | `projectbrain/repository.py`, `projectbrain/prompts.py` | **Proposed:** global config at `${XDG_CONFIG_HOME:-~/.config}/projectbrain/config.toml`, fake-home override, and runtime capability adapter for advertised OpenCode models. Precedence: CLI > explicit project override > global Project Brain default > harness default. |
| Local run metadata | `projectbrain/repository.py` | **Proposed:** privacy-minimal local state, distinct from tracked canonical knowledge; specify retention and permissions before implementation. |
| Installer/bootstrap | `projectbrain/installer.py`, `pyproject.toml` | **Proposed:** select, build and locally verify a self-contained distribution while preserving fake-home preview and safe destination preflight. Changing package metadata belongs to implementation, not this documentation task; it is not a permanent blocker once implementation is assigned. |
| Shared workflow | `projectbrain/assets/skills/project-brain/` | Update discovery, ingestion, provenance, linking, curation and session-capture instructions as the implementation contracts land. |
| Harness adapters | `projectbrain/assets/opencode/`, proposed Hermes-specific assets only if valid | Keep adapters thin. Verify API/CLI execution semantics for the installed harness versions before claiming background behavior. |
| Validation and tests | `projectbrain/validation.py`, `tests/` | Extend deterministic structural/lifecycle tests; add a semantic fixture harness whose results remain explicitly human-reviewed. |

Proposed configuration precedence is CLI flags > explicit project override >
user-global Project Brain defaults > harness default. Use a proposed XDG config
location, for example `${XDG_CONFIG_HOME:-~/.config}/projectbrain/config.toml`,
with a `--home` test override mapping to `<fake-home>/.config/projectbrain/`.
The filename and exact schema are proposed, not released. Keep this configuration
separate from native OpenCode provider/model/endpoint/permission settings. Never
mutate native settings or store credentials. If a model choice is written into
tracked project config, disclose that it is portable and require explicit choice.

## Rollout gates

1. **Product and contract gate:** verify model catalog and worker execution
   contracts; resolve default thresholds, privacy/archive transitions and bootstrap
   format. Make no behavior claims before the checks pass.
2. **Deterministic safety gate:** implement bounded discovery, input identity,
   status metadata, config migration, and archive preflight using synthetic repos
   and fake homes. Existing inputs and files remain untouched on cancellation,
   conflict, or failure.
3. **Interactive gate:** validate SSH-compatible wizard behavior, cancellation,
   no-color/non-TTY behavior, model picker, and complete review/consent paths.
4. **Harness gate:** test the supported worker invocation against each harness
   version and host policy. Where background support is absent, show pending/manual
   fallback. Do not solve a permission prompt by broadening access.
5. **Semantic gate:** run offline fixtures and inspect real Markdown against a
   rubric. Only a separately approved live model run can provide live evidence;
   only human review can accept semantic usefulness.
6. **Migration and release gate:** test old config, capture UUID adoption, installed
   asset conflicts, source maps, wheel lifecycle, docs and snippet safety. Publish
   no binary URL or release claim until the selected artifact has been built and
   locally verified. If no-pip delivery is not implemented and verified, mark the
   product requirement/release gate blocked or partial; a feasibility study is not
   delivery. Publication still requires separate consent.

## Verification commands

The repository's established checks are:

```sh
python -m unittest discover -s tests -v
python tests/wheel_lifecycle.py
```

Tests should use temporary Git repositories, synthetic content, fake homes and
fake harness executables. The wheel lifecycle check does not make model calls or
touch real profiles. Keep optional live-model evaluation separate and explicitly
operator-approved. Ruff and mypy are not required checks unless repository config
and the active environment establish that they are available.

## Risks and escape hatches

- If a harness cannot enumerate advertised models, label catalog access unavailable
  and offer safe manual selection; do not fabricate choices.
- If native worker execution is synchronous or undocumented, stop automatic
  dispatch work and retain the explicit CLI fallback. Do not launch detached shells.
- If raw material cannot be kept out of inline prompt interpolation, retained
  prompts, manifests, logs, reports, tracked state, or unauthorized archive paths,
  block ingestion and leave it pending. Tool-based file access is allowed only
  after the endpoint/consent check before read or transmission.
- If first-party ownership cannot be established from a bounded source map, mark
  candidates ambiguous. The percentage heuristic cannot resolve ownership.
- If a migration would overwrite customized config, receipts, knowledge, or installed
  harness assets, stop and request an explicit operator decision. Never clean up
  existing state to make a test pass.
- If semantic fixtures or operator-approved review show unsupported claims,
  contradictory-source overwrite, or false provenance, do not release that
  curation path based on passing unit tests.

## Open design choices

These are implementation decisions to resolve through the listed tasks, not reasons
to pause this documentation plan:

1. Which installed OpenCode interface advertises models reliably, and what is the
   safe manual fallback when it is absent?
2. Which packaging format meets the no-pip UX across supported operating systems,
   and who will host artifacts after release?
3. Which worker execution route is genuinely asynchronous and permission-safe for
   supported OpenCode/Hermes versions?
4. What are the initial tunable pending-receipt threshold, debounce/cooldown, byte
   and token budgets, and local metadata retention period?
5. What exact acknowledgment boundary defines "verified processing" before raw
   archive, and what event/consent authorizes raw transmission?
6. Is any archive location outside the configured project write root necessary?
   If yes, which capability-safe adapter enforces that narrow destination?
7. Does tracked persistence of a model selection provide enough value to outweigh
   disclosing that choice to project collaborators?

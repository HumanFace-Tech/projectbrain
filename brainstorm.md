# Project Brain — Original Direction and Architecture Brainstorm

Status: inspiration, not an implementation contract. Captured October 24, 2026.

This is an edited preservation of the initial **Project Knowledge — Git-Native,
AI-Curated Knowledge for Software Projects**, Draft v0.1, and the accompanying
spoken brief. It consolidates repeated explanations; the examples and component
names below are proposals, not claims of implemented functionality. Accepted
decisions, actual behavior, and deferred work belong in the architecture docs
and README, not retroactively in this record.

## The Actual Need

Projects are distributed across the maintainer's desktop, AI server (roughly ten
projects), laptop, and the maintainer's wife's devices. Each has a Git repository,
often private on GitHub. Documentation conventions vary: OpenSpec, Spec Kit,
plain ADR tables, docs folders, knowledge folders, and project-specific layouts.

Project Brain should provide a consistent knowledge layer without forcing those
projects to abandon their existing documentation. This repository is the reusable,
open-source toolkit, never a collection of the family's private project knowledge.

The immediate request is to scaffold a real, easy-to-install project:

- Preserve this brainstorm before implementation.
- Create README.md and AGENTS.md; CLAUDE.md should be a symlink to AGENTS.md.
- Support OpenCode and Nous Hermes Agent initially.
- Discover installed harnesses, show what was found, ask what to install, and
  install the skills, curation integration, and supporting assets safely.
- Provide configuration for the curation model and a structured curator workflow.
- Provide commands and integration cookbooks for AGENTS.md and orchestration.
- Initialize knowledge in existing projects, discover their current material,
  and support a substantial first curation rather than only an empty template.
- Explain setup steps, including model selection, before starting expensive work.
- Research assumptions, challenge weak ideas, and ask material questions rather
  than mechanically implementing every proposed component.

Clarifications during this session: default knowledge folder is `knowledge/`;
the selected harness should execute curation, with a separate runtime only a
possible fallback if harness integration proves impractical. The user repeated
the brief rather than explicitly choosing a sync-prototype scope.

## 1. Vision

Knowledge belongs to projects, not agents. Every project owns a structured,
interconnected Markdown knowledge base alongside its source, versioned in Git.
Agent memory is temporary; knowledge is durable, reviewable, and shared.

A new person or agent should learn the project's purpose, architecture, domain,
workflows, decision rationale, constraints, risks, open questions, relationships,
and supporting evidence. Knowledge should accumulate without becoming a transcript
dump, duplicate documentation set, or stale implementation inventory.

Humans and AI both edit it. Obsidian is the proposed primary visual client. An
optional synchronization layer aggregates authorized repositories into one vault
across desktop, laptop, and mobile devices. Different harnesses must use the same
knowledge. No database, compiler, vector store, proprietary service, or mandatory
central MCP should be necessary to read a project.

Success means incremental adoption, portable files, shared skills, a pleasant
authorized multi-project interface, edits flowing back to their owning repos,
traceable non-destructive curation, and usefulness during service outages.

## 2. Principles and Non-goals

Git-native, local-first, portable Markdown, minimal YAML, harness-independent,
one authoritative repository per project, evidence-based, incremental,
non-destructive, human-readable, reviewable, self-hosted, replaceable components.

Not a replacement for Git, ADRs, OpenSpec, Spec Kit, Obsidian, or general agent
memory. Not a new graph/vector database or editor. No automatic collection of
entire conversations. No promise of Google Docs-style simultaneous editing.
Prefer proven standards and tools; implement only missing integration logic.

## 3. Inspiration

Karpathy's LLM Wiki supplies the operating model:

- **Ingest:** integrate evidence into existing synthesized pages.
- **Query:** navigate knowledge and evidence; discoveries may become captures.
- **Lint:** detect contradictions, duplication, staleness, orphans, missing links.

Unlike an exclusively LLM-maintained wiki, humans also edit the published files.

arc42 supplies a reference taxonomy: context, constraints, building blocks,
runtime, deployment, decisions, quality requirements, risks, terminology. It is
not a mandatory twelve-section directory template. One effective project schema
should describe actual conventions.

## 4. Repository-local Structure

Suggested vocabulary, created only when useful:

```text
knowledge/
  index.md
  SCHEMA.md
  curation-log.md
  architecture/
    index.md
    overview.md
    components/
    data-flow.md
  domain/
    concepts/
    workflows/
  decisions/index.md
  operations/
  constraints/
  patterns/
  risks/
  inbox/
```

A small project may need only index.md, SCHEMA.md, and architecture/overview.md.
The index should orient readers in seconds using progressive disclosure.
SCHEMA.md describes identity, scope, categories, canonical locations, source
authority, ADR formats, terminology, and justified exceptions. It must not
override security, provenance, or non-destructive rules. The curation log records
meaningful changes and unresolved issues, not every operation already in Git.

The inbox stages concise evidence, not canonical knowledge. Committable approved
summaries are separate from private raw evidence outside Git. Stable input IDs
support durable acknowledgment, retry, and duplicate suppression. Retention is
policy-driven.

Discover existing README, docs, ADRs (including bundled headings), OpenSpec,
Spec Kit, design docs, source, tests, configuration, Git/PR history, and approved
session evidence. Do not move or duplicate them automatically. Link authoritative
ADRs and explain their current relationships. Record design/implementation
disagreement instead of rewriting history to match observed code.

## 5. Schema, Links, and Quality

Small page-type vocabulary: overview, component, concept, workflow, constraint,
pattern, decision-index, risk. Types are not folder names; extend only when useful.

```yaml
---
id: authentication
title: Authentication Architecture
type: component
status: current
---
```

Keep metadata minimal. Optional source IDs/review fields should serve tooling,
not duplicate Git timestamps or revision history. Each page has one canonical
location with meaningful cross-links, preferably relative Markdown rather than
Obsidian-only wikilinks. Heading links into bundled ADRs must work. Paths must
work in the original repo first; aggregated views need a preservation strategy
or explicit source reference.

Trace important claims to paths, symbols, ADR headings, commits, PRs, approved
docs, or archived evidence. Distinguish accepted intent, observed implementation,
history, inference, and unresolved contradiction. Not every sentence needs a
citation, but significant architecture claims do.

Search before creating; update canonical concepts; preserve human contributions;
surface conflicts; omit ephemeral details; keep concise pages and indexes; lint
links/metadata; produce reviewable diffs; report uncertainty. A no-change cycle
is a valid result.

## 6. Portable Agent Skill and Utilities

Original working skill name: `project-knowledge`; current product name: Project
Brain. A short SKILL.md should progressively load discovery, ingestion, curation,
provenance, linking, linting, ADR integration, and session-capture references.
Templates cover index, schema, concept, component, workflow, risk, inbox item.
Deterministic scripts handle discovery, preflight, inspection, validation, status.

At startup, find repo/index/schema, inspect freshness when possible, never pull
destructively into dirty work, load only relevant context, consult authoritative
sources, warn about known staleness or unavailable remote checks. During work,
verify implementation-sensitive claims against code and identify durable facts.
At session end, capture only meaningful new knowledge; optionally enqueue curation.

Proposed portable CLI (`pk` in the draft): init, discover, capture, status,
curate, lint, sync-status. Commands are proposed APIs, not existing tools.
Deterministic tasks should not call an LLM. Semantic synthesis belongs to an
agent, not brittle regex transformations.

One versioned skill source should work with OpenCode, Hermes, and future Agent
Skills harnesses. Shared installation might use ~/.agents/skills; verify real
discovery support rather than assume it. Adapters must be thin and core rules
must remain harness-neutral. Pin installations and protect against accidental
agent modification.

## 7. Curator

A role and bounded workflow, not necessarily a daemon or one model. Operations:
initialize, curate inbox, curate code/docs changes, lint semantics.

Cycle: cheap deterministic preflight → orientation → analysis → reconciliation
→ application → deterministic validation → publication/review → acknowledgment.
No pending work means no model launch. Failed/unresolved inputs remain retryable.

Proposed OpenCode command: /curate [inbox|changes|lint|full]. It loads shared
instructions and uses a configurable model/harness. Hermes should reuse its
native skill mechanisms or the CLI, not an invented OpenCode-compatible runtime.

Proposed standalone config described enabled/provider/model/endpoint/api_key_env,
review mode, and max_concurrent_jobs=1. The desired endpoint is local or explicitly
trusted OpenAI-compatible, possibly routed through LlamaSwap. Secrets come from
environment/secure storage. Model changes must not alter the knowledge schema.
Harness-native execution is preferred following the spoken clarification.

## 8. Capture

Sources: explicit notes, discussion decisions, completed feature summaries,
implementation discoveries, architectural boundary changes, ADR changes,
OpenSpec/Spec Kit outcomes, incident lessons, approved meetings/transcripts.

Ask whether a session produced durable facts, decisions, a significant component
or workflow, a divergence, a resolved question, and whether it is already captured.
No meaningful delta means no item. Session hooks are best-effort/configurable,
must not block work or launch expensive jobs unnecessarily.

Example evidence metadata: id=capture-2026-10-24-auth-cache,
type=implementation-discovery, status=pending, project=authentication-service,
source_commit=abc1234. Body: summary, relevant source paths/ADR, potential impact,
open question such as whether the change still satisfies ADR-002.

Approved captures, private raw material, and canonical knowledge are separate.
Do not put secrets or unrelated personal conversation in Git or shared vaults.

## 9. Global Obsidian Experience

One collection with Home.md and Projects/<project-id>/knowledge/ mirrors, plus
.obsidian/. Attractive indexes, portable formatting, search, backlinks, graphs,
offline use, desktop/mobile, and quick saved-file synchronization. Home.md is
collection navigation, not a replacement for project indexes.

Optional theme, CSS, headings, callouts, recent-change dashboards, Mermaid guidance.
All content must degrade gracefully without proprietary plugins. Personal themes
should not modify shared knowledge.

LiveSync is file synchronization, not guaranteed cursor presence or conflict-free
same-paragraph editing. Preserve conflicts and provide recovery.

## 10. Self-hosted Synchronization Proposal

Git repositories ↔ dedicated Git bridge ↔ server vault ↔ headless LiveSync CLI
↔ CouchDB ↔ authorized desktop/mobile Obsidian clients.

The bridge is deterministic and separate from semantic curation. Pilot headless
LiveSync compatibility, encryption, renames/deletes, conflicts, restarts, offline
recovery before relying on it. Do not require an always-open server Obsidian GUI.

Bridge responsibilities: registry, fetch, selected-file mapping, detect Obsidian
edits, preserve original path identity, compare recorded Git base, validate,
commit/publish, track state/errors, avoid loops. Never mirror whole source trees
by default. Debounce saves into meaningful commits. Recheck upstream before
publication. Only one publisher per repo. Use verified attribution or explicitly
name the service; do not invent a human author.

Concurrent writers include devices, agents, curators, direct Git commits. Use
recorded revisions and three-way merges. Preserve unsafe conflicts and drafts;
never force-push or silently overwrite. Git owns published knowledge, not the
right to destroy unpublished work.

Evaluate Easy Git and similar tools before writing a bridge, but avoid independent
auto-pull/push writers on every device. Optional direct Git plugins may suit a
single-device pilot or manual troubleshooting.

## 11. Registry and Authorization

Proposed project entries: id, repository URL, branch, knowledge_path, bidirectional
mode, protected/automatic review policy. Registry is operational metadata, not
project knowledge.

A vault is not a per-folder security boundary. Use separate authorized collections
for personal/shared/confidential projects, infrastructure-enforced permissions,
scoped Git credentials, and one clearly defined writable publication destination.
Agents must not gain Project B access just because Project A shares a vault.

## 12. Background Scheduling

Interactive curation comes first. Later: cheap preflight → durable queue → atomic
global admission → project lock → curator → validation → review/publication.
Default global concurrent background curators: one. Features: dedupe, retry/backoff,
timeouts, cancellation, priorities favoring interactive usage, processing history,
model capacity. LlamaSwap idle/health observations cannot replace atomic admission.

Record successful source revisions and process only new evidence/relevant deltas,
flagged inconsistencies, explicit topics, and occasional health checks. Full
repository audits should be explicit, not the normal every-session workload.

## 13. Distribution and Adoption

Suggested modules: Python packaging, shared skills, OpenCode/Hermes adapters,
CLI, optional bridge/coordinator services, Obsidian assets, examples, tests, docs.
Modes: skill-only; skill+curator; full synchronized infrastructure. All use the
same files. Installing a skill must not require a server.

Initialization: find Git root; discover docs/ADRs/specs; avoid overwrites; propose
minimal knowledge; generate schema/index; optionally install harness integration
and enroll a registry. Adoption should be reversible. No personal/private
knowledge ships with the toolkit. Choose a permissive license after checking
incorporated dependency/template licenses.

## 14. Security and Reliability

User-controlled residency, no mandatory cloud AI/storage/analytics/subscription.
Trust endpoints explicitly; check TLS/residency if outside local network. Protect
API/Git/CouchDB credentials and encryption material outside tracked/synced docs.
Execution scope and permissions must be infrastructure-enforced, not prompt-only.

Back up unpublished edits, CouchDB state, private staging, queues, configuration,
and encryption recovery; test restores. Tolerate offline devices/Git/LLM, crashes,
restarts, conflicts, partial inbox processing, publication failure. Fail observably,
retryably, and non-destructively.

## 15. Proposed Phases

1. Standard: convention, schema/templates, discovery, skill, OpenCode, validation.
   Acceptance: a new agent can find existing evidence and navigate useful knowledge.
2. Curator: command, model settings, capture, synthesis/reconciliation, validation,
   reviewable diff. Acceptance: real summary/change updates without invented facts,
   duplicate pages, or altered authoritative ADRs.
3. Obsidian: aggregated vault, presentation, LiveSync, desktop/mobile, multi-user
   authorization guidance. Acceptance: two devices sync without losing edits.
4. Bridge: registry, mapping, headless sync, revision tracking, publish, recovery.
   Acceptance: bidirectional round trip with concurrent work preserved.
5. Background: preflight, durable queue, global admission, retries/status.
   Acceptance: simultaneous projects do not overload models or duplicate jobs.
6. Portability/release: Hermes, bootstrap, containers, architecture/examples/tests,
   contributor guide. Acceptance: skill-only adoption without full infrastructure.

The spoken brief moves Hermes support into the initial scaffold, not phase six.

## 16. Acceptance Journeys

A. New agent discovers knowledge/freshness and relevant ADRs without a server.
B. Significant session creates concise evidence, not unrelated wiki rewrites.
C. Obsidian edit reaches correct Git repo under publication policy.
D. Published curator edit reaches the vault.
E. ADR/implementation disagreement is recorded, not rationalized away.
F. Twenty project requests are filtered, deduplicated, queued, capacity-limited.
G. Offline phone sync preserves simultaneous edits or flags unsafe conflicts.
H. New repo joins its authorized collection without creating a second authority.

## 17. Open Decisions

- Direct branch publication vs review branches/PRs; deterministic risk policy.
- Knowledge-only mirrors vs read-only ADR/docs exposure and relative-link fidelity.
- Approved capture transport vs secure private evidence staging and acknowledgment.
- Understandable user-facing conflict recovery without Git/CouchDB expertise.
- Verifiable attribution vs service-only commits.
- Minimal schema enforcement vs future versioned migrations.
- Stable headless harness integration for background jobs.
- Which bridge responsibilities existing plugins can safely satisfy.

## 18. Final Direction

Separate ownership (project Git), organization (schema/method), maintenance
(replaceable curator/skills), and experience (Obsidian/optional infrastructure).
A clone should remain understandable without installation. The complete optional
stack should support people, devices, and agents without surrendering data or Git.
Complexity belongs in adapters and infrastructure, not in knowledge files.

## 19. Original Research References

- https://gist.github.com/karpathy/442a6bf555914893e9891c11519de94f
- https://arc42.org/overview/
- https://agentskills.io/
- https://opencode.ai/docs/skills/
- https://opencode.ai/docs/commands/
- https://hermes-agent.nousresearch.com/docs/user-guide/features/skills
- https://obsidian.md/
- https://obsidian.md/help/links
- https://github.com/vrtmrz/obsidian-livesync
- https://github.com/vrtmrz/obsidian-livesync/blob/main/src/apps/cli/README.md
- https://github.com/Saiki77/Easy-Git

These are inspiration/research inputs, not dependencies automatically installed
or production guarantees. Bidirectional sync, conflict recovery, publication, and
asynchronous curation require prototypes and tests before production claims.

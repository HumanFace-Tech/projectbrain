# Roadmap

This page separates current behavior from possible future work. It is not a promise or schedule. The CLI, packaged assets, and tests are the source of truth for what exists now.

## Available now

- Python 3.11+ CLI with `install`, `init`, `configure`, `discover`, `status`, `capture`, `lint`, and `curate` commands.
- Versioned shared skill and adapters for OpenCode, Hermes, and Claude Code.
- Explicit preview/consent, safe file creation, bounded discovery, lock-based single-project curation, and post-run deterministic lint.
- Manual `pb curate inbox` for pending captures. New captures record a host `captured_at` UTC timestamp and share the curation lock with `pb curate inbox`.
- Test coverage using temporary Git repositories, fake homes/executables, and a wheel lifecycle.

## V1 curation scope

The v1 capture boundary records host timestamps on new receipts and makes `pb capture` share the curation lock with `pb curate inbox`. Existing receipts remain usable without timestamp migration or backfill.

Automatic admission and worker dispatch are outside v1. Admission thresholds, budgets, quiet periods, and cooldowns remain deferred beyond v1. Use manual `pb curate inbox` to review and run curation.

An operator performed a local OpenCode install and a noninteractive CLI agent query, documented in the [local demo record](local-demo.md). The query cited sources and made no edits. Native headless `/curate inbox` was attempted but blocked by a host approval prompt. End-to-end curation, semantic accuracy, and Hermes live behavior have not been accepted. Automated installer tests use fake homes and executables; they remain separate evidence from the local demo. Neither test suite nor a successful process exit proves semantic quality or general harness permission behavior.

## Candidates, not implemented

| Candidate | Current status | Required evidence before relying on it |
| --- | --- | --- |
| Session-end capture hooks or AGENTS orchestration | Manual cookbook only. `pb capture` requires an explicit summary; no automatic hook is shipped. | Approval behavior, failure isolation, duplicate prevention, no transcript scraping, and clean opt-in/opt-out. |
| Durable semantic review cursor for committed changes | Not implemented. `changes` selects uncommitted local worktree changes outside knowledge. | Stable source revision identity, handling of partial reviews and conflicts, explicit acknowledgment semantics. |
| Scheduled/background curation | Not implemented. | Durable queue, deduplication, retries, cancellation, capacity admission, per-project isolation, and operator visibility. |
| Obsidian collection or Git synchronization bridge | Not implemented. | Authorization boundaries, concurrent edit and delete recovery, path mapping, provenance, offline recovery, and tested round trips without lost edits. |
| Existing Git sync tools such as LiveSync or Easy Git | Research candidates only; not verified or deployed as Project Brain integrations. | Version-specific pilot covering trust boundaries, conflicts, publication, recovery, and multi-device behavior. |
| Broader Markdown or semantic validation | Not implemented. `pb lint` checks a documented subset. | Defined supported syntax, authoritative parser behavior, coverage reporting, and evidence that semantic review remains separate. |
| Cross-project index and query over many repositories | Design note only, see [one pb, many projects](multi-project.md). No code. | Per-project privacy boundary, one source per fact, a bounded read scope for any fan-out, and a decision on who owns the index. |

## Design constraints for later work

Future features should preserve one authoritative Git repository per project, ordinary Markdown portability, in-place relationships to existing ADR/spec formats, user review before publication, and non-destructive conflict handling. Do not add a second custom agent runtime, treat model output as authoritative, or use an Obsidian vault as an access-control boundary.

Git is authoritative for published knowledge, not a backup for unpublished edits. A separate sync bridge, if piloted, must preserve drafts and conflicts and must not silently overwrite them. A vault aggregation layer requires infrastructure-enforced project authorization, not folder naming or skill prompts.

## Deferred decisions

Review branches versus direct publication, knowledge-only versus broader source mirrors, capture transport and private staging, agent attribution, schema migrations, and headless background execution remain undecided. Resolve these through separately scoped designs and acceptance tests, not by implying they are part of the existing CLI.

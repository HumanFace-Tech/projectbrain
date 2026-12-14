# Design

## Context

The [proposal](proposal.md) converts the former release plan into one OpenSpec
change. The current CLI already ships deterministic source maps, project and user
settings, the terminal model picker, manual capture, synchronous curation, and
structural lint. `status` still leads with Git state, and inbox preflight expects
legacy capture Markdown. The previous Linux artifact check was a prototype, not
a supported distribution.

## Goals / Non-Goals

**Goals:** preserve the working CLI, isolate private inputs, make progress
recoverable after interruptions, and deliver slices with evidence that a
maintainer can review independently.

**Non-goals:** no second agent runtime, global profile edits, timer, daemon,
distributed queue, automatic deletion or Git publication. Do not treat model
output, a prompt, or structural lint as a security or semantic guarantee.

## Decisions

1. **Keep the deterministic source map, add isolation rather than wider prompts.**
   Reuse `projectbrain/discovery.py` and the existing CLI source map. Count all
   eligible regular files in each immediate root folder recursively, not just
   text files; strictly greater than 80% eligible `.md`/`.txt` is a hint, not
   authority. Exclusions, bounds, and canonical paths are decided before any
   harness runs. For optional assessment, prefer a disposable copy of only
   approved inputs with a verified harness/OS read boundary. The session must not
   be able to read the host worktree or expand scope through tools, symlinks,
   or returned paths. A prompt allowlist or manifest on its own is insufficient.
   When the boundary cannot be demonstrated, keep manual review and report
   assessment as unavailable. Verify failure, timeout, cancellation, and result
   validation offline before requesting any live run.
2. **Separate receipts, raw bytes, catalog records, and execution state.**
   Keep legacy capture UUIDs and files; add summary and kind to new receipts,
   leaving unknown provenance unset. Stable input IDs and content digests identify
   exactly what was reviewed. Use `.projectbrain-private/` for private staging
   and archives only after containment, ignore and tracked-path checks. Do not
   untrack a file automatically. Use the private state, permission, and
   retention defaults in [the lifecycle contract](../../../docs/next-revision-contracts.md).
   No raw data in logs, interpolated prompts, or manifests; approved tool access
   must be scoped before the model can read it. Catalog entries expose only
   approved sanitized fields. Keep arc42 as a coverage checklist and use
   ingest/query/lint and claim-level citations as guidance, not acceptance proof.
3. **Record durable transitions, not process outcomes as truth.** Use an atomic
   local journal for pending, blocked, processing, unresolved, acknowledged,
   and archived input versions. Snapshot identities and digests before running;
   verify them again before acknowledgment and archive. Preserve existing
   canonical pages on failure; retain partial edits for review rather than
   rolling back a dirty worktree. Recovery after acknowledgment must finish
   only the archive transition, never overwrite a target or resynthesize an
   unchanged input. Keeping the original by default is safer than auto-deletion.
4. **Report from local facts rather than asking a model.** Read inbox state,
   canonical Markdown and catalog counts, and per-worktree run records in
   `status` and the wizard. Keep attempts distinct from successes. Use actual
   qualifying durations and show an explicit unknown when history is sparse.
   Do not treat a directory count as a semantic concept count or a lock file
   alone as proof of liveness.
5. **Keep the manual execution route and gate worker admission.** Native
   interactive query/capture and a distinct worker must not be conflated.
   Reuse the current CLI consent and lock behavior and add admission only under
   the separately opted-in policy in the lifecycle contract: start at five
   valid pending receipts, 30 seconds of quiet, five minutes of cooldown, 20
   inputs, 128 KiB, an estimated 32,000 input tokens, and a ten-minute deadline.
   These are tunable limits, not timers or provider billing estimates. Do not
   assume a native subagent identity works in a one-shot launch. Verify model
   binding, cancellation and permission behavior per route; keep fallback when
   unsupported. Existing configuration precedence and schema remain in force.
6. **Ship a narrow distribution we can reproduce.** Use the validated
   [packaging prototype](../../../docs/research.md#no-pip-packaging-prototype-pb-004)
   as the starting point. Pin build inputs and verify checksums, offline runtime,
   usable terminal behavior, fake-profile installs and rollback on the supported
   target. Keep the wheel and support the existing Python workflows. Do not
   weaken asset symlink or conflict protections to make packaging work.
7. **Separate implementation from release claims.** Fakes and disposable repos
   prove mechanics, not semantic quality. Use fixtures with hidden expectations
   for transcripts, injection attempts, stale or contradictory receipts,
   duplicates, and generated docs. Live evaluation is optional, separately
   approved, synthetic, and human-reviewed; an unavailable live path remains
   explicitly unverified rather than holding unrelated safe work.

## Risks / Trade-offs

- **Isolation unavailable** → ship/manual-review the deterministic path; do not
  lower permissions or silently substitute a less isolated runner.
- **Privacy failure or stale digest** → block that input; never send, move,
  delete, or acknowledge it. Ignore rules are not an access boundary.
- **Concurrent or interrupted runs** → single-flight admission, atomic journal,
  exact digest validation, and no inferred acknowledgment.
- **Coverage or estimates are mistaken for guarantees** → show limits and
  unknown states. Record the support matrix and evidence in release docs.

## Migration Plan

1. Adopt the current v1 config and `capture-UUID` files in place; do not
   automatically rewrite project files or existing knowledge.
2. Introduce local state separately from canonical Markdown and private raw
   storage. An existing raw file that is tracked is a blocking preflight
   result, not a migration target.
3. Preview bundled asset changes and require explicit consent for upgrades;
   preserve customized copies and test rollback with fake homes.
4. Keep release artifacts local until separately authorized. Roll back by
   returning to the earlier CLI or wheel and preserving evidence and archive
   files; do not reset user work or discard journal state silently.

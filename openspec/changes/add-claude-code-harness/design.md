# Design

## Context

The existing installer plans writes and refuses conflicts. The CLI curation path owns the guard, lock, manifest, lint and run history; native harness invocation bypasses those controls. The worktree also contains unrelated unfinished release changes that must be preserved.

## Goals / Non-Goals

**Goals:** Add Claude installation before unattended execution, preserve existing harness behavior, and provide verifiable offline safety checks.

**Non-Goals:** Running a model or installing into a real profile without separate approval; claiming tool permissions, prompts or a shared UID are a sandbox; automatic commits or pushes by the toolkit.

## Decisions

- Reuse the installer planning and safety machinery for Claude assets. Migration must be explicit, preflight the complete plan, back up only selected conflicting targets and leave unrelated files alone. Silent overwrite is rejected.
- Use a written, validated standing policy for unattended dispatch. It must bind the actual destination and model, not just labels supplied by the caller. Missing or unverifiable facts refuse before invocation. Continue to withhold raw and private data unless their existing consent and access boundaries are satisfied.
- Prefer Claude's documented bare headless route to avoid automatic project hooks and MCP servers. Bare mode also omits automatically discovered skills and subscription login; supply only reviewed inputs explicitly and use supported environment credentials. A fake executable verifies arguments, not Claude's enforcement or actual provider identity.
- Tool allowlists and `dontAsk` are defense in depth, not isolation. If endpoint identity, configuration isolation or access controls cannot be verified without a live call, keep the production route unavailable rather than infer safety from a fake.
- Present native and CLI-driven routes separately in the diagrams: only the CLI path has its guard, manifest and post-run checks. Neither path guarantees semantic correctness.

## Risks / Trade-offs

- [Different Claude versions or provider configurations change behavior] → Verify current documentation and capabilities; unsupported combinations fail closed.
- [Hooks, tools or inherited environment reach unapproved material or endpoints] → Prefer bare mode, minimize inherited state, retain the guard, and do not claim a sandbox.
- [Migration overwrites hand-made content] → Require explicit approval and recoverable backups, with failure and rollback tests in fake profiles.
- [Existing concurrent release work overlaps shared files] → Stage and commit only coherent task-specific changes and test the staged snapshot.

## Migration Plan

Preview against a disposable profile first. An operator must separately approve any real-profile migration; retain backups and document manual restoration. No real-profile writes or live inference are part of offline verification.

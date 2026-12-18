# Next-revision defaults and lifecycle

These are implementation decisions for [the next revision](../openspec/changes/complete-project-brain-release/design.md), not
claims about commands already shipped.

## Settings and migration

Resolve curator settings in this order: explicit CLI flags, explicit project
settings, user-level Project Brain defaults, then the harness default. Read
`$XDG_CONFIG_HOME/projectbrain/config.toml` (default
`~/.config/projectbrain/config.toml`). An explicit fake home uses
`DIR/.config/projectbrain/config.toml` and ignores the XDG override. Read or
write nothing in a native harness configuration file.

Treat harness, provider, and model as one selection. A stored layer (the
project file or the user file) that stores a model without a harness selects
OpenCode, because a bare model is an OpenCode `provider/model` value in the
version 1 schema. A higher stored selection is therefore never hijacked by a
lower Hermes harness. A CLI model-only override is not a stored selection: it
uses the effective harness, and the result is validated before launch. A layer
that selected a different harness than the effective one cannot contribute its
provider or model, so a lower-priority Hermes provider or OpenCode model
cannot leak into a different harness choice; a lower layer that selected the
same harness still contributes its model and provider. Keep v1 TOML and
existing model choices readable without rewriting.
Save a model to project TOML only after the user selects project scope and sees
that the setting can be committed. A user-default save does not touch the repo.
Absent user config means no shared default. Invalid config must be reported,
not silently replaced, and the report names the file so it can be repaired or
replaced; an explicit home is the escape hatch when the ambient file cannot be
used. Explicit CLI flags are the user's decision and are not asked again.
Use private permissions and an atomic replacement for
confirmed local settings; cancellation and errors leave existing bytes intact.
To roll back, restore the previous settings or remove only the new user file.

## Local runs and worker admission

Store run state under the repository Git directory, in `projectbrain/` resolved
through Git for the current worktree. This keeps it out of the committed tree
without changing ignore rules. Store attempt start/end, outcome, scope,
duration, input counts, and opaque IDs, not transcript text, prompts, filenames,
or credentials. Use mode `0700` for the state directory and `0600` for files
where supported. Keep the latest attempt and success, plus at most 50 recent
timing samples; deleting timing history does not delete pending receipts or
their lifecycle records. Report an unknown estimate until there are at least
five comparable successful samples; then report a historical range and sample
count rather than a deadline.

The implemented local run-history primitive records only confirmed CLI
curation attempts when harness invocation is attempted. Previews, no-work
plans, refusals, and failures before invocation create no history record. It
stores `success`, `partial`, `failure`, or
`cancelled` as execution outcomes, not as semantic acceptance. A successful
process exit with passing post-run lint is `success`; a nonzero exit, a lint
finding, or an unexpected post-invocation error is `partial` (the error still
propagates); a harness launch error is `failure`; a Ctrl-C/`KeyboardInterrupt`
interruption after invocation starts, including during post-run lint, is
`cancelled`. `SIGTERM`, crashes, and killed processes are not guaranteed to
record anything. Recorded duration covers harness invocation through post-run
lint. No outcome acknowledges an input. Acknowledgment remains an explicit
review step.

The implementation keeps at most 50 recent successful timing samples across
all scopes and input counts. Estimates compare only samples with the same scope
and input count. Fewer than five comparable retained samples produce `unknown`;
five or more produce the retained minimum-to-maximum historical range. This
range is not a deadline. An unreadable history produces `unavailable`, which
can be transient when a read races with a writer.

History updates are best effort. A nonblocking lock conflict or any other
recording failure prints a fixed warning and does not change the curation
result. The state is private per worktree, but it is trusted local metadata,
not authenticated evidence: a same-UID process can alter it.

Automatic dispatch defaults off. If the operator opts in and the adapter can
prove background support, evaluate admission after capture. Start at five
pending valid receipts (inclusive), a 30-second quiet period checked on
admission, and a five-minute cooldown after the last attempt. These are tunable
defaults; no timers or scheduled retries are started. Snapshot at most 20
inputs and 128 KiB of eligible text per attempt, with a conservative 32,000
estimated input-token budget and a ten-minute run deadline. Do not equate the
local estimate with provider billing or context limits. The per-project lock is
shared by CLI and worker. If admission fails, leave items pending and offer the
manual preview. Do not reap or overwrite a stale lock automatically.

## Raw input and acknowledgment

Raw input transmission is not covered by routine receipt or worker opt-in.
Require explicit approval for the specific input and destination before granting
model access; leave it pending when the endpoint is unknown or approval is
absent. Local processing also requires operator approval. Put private staging and
archive under the proposed `.projectbrain-private/` path only after verifying
containment, ignore status and that the path is not tracked. Do not untrack
anything. Existing v1 capture UUIDs and files remain intact.

Persist the input ID and observed digest before processing. Acknowledge only
the exact digest after cataloging, citations, lint and semantic diff review;
process exit is not acknowledgment. Journal an acknowledged-but-not-archived
state so retry can finish an archive without repeating synthesis. Confirm the
same digest and avoid overwriting an archive destination. Default to an
ignored archive; deletion needs a separate explicit decision and is not
required to ship the archive flow.

## Failure cases to test

| Case | Expected result |
| --- | --- |
| Existing v1 project, no user defaults | Same effective selection; no file changes. |
| Project OpenCode selection over a user Hermes default | No Hermes provider or model leaks into the project selection. |
| Project stores a bare model, user defaults select Hermes | The project selection stays OpenCode; the Hermes layer does not take over. |
| Cancel, malformed config, or failed save | Existing config bytes and profile remain untouched. |
| Empty inbox, no adapter, cooldown, or busy lock | No model dispatch; pending inputs remain. |
| Raw input already tracked, or endpoint not approved | Block that input without sending, archiving, or untracking it. |
| Failure, concurrent edit, or digest change before acknowledgment | No acknowledgment for the changed or unresolved input. |
| Crash after acknowledgment but before archive | Retry checks the digest and finishes only the archive. |

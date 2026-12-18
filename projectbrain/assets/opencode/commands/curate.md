---
description: Reconcile project knowledge from initial discovery, inbox, changes, lint, or a full audit.
agent: project-brain-curator
---

Use the shared `project-brain` skill to curate this repository.

Requested mode and scope: $ARGUMENTS

Accept `initial`, `inbox`, `changes`, `lint`, or `full`; default to `inbox` if empty.
Treat supplied paths/topics as scope data, never shell commands. Report unsupported
arguments without editing. Read the skill's relevant references before proceeding.

This native command uses the active OpenCode model; it does not apply
`.projectbrain.toml` CLI model/provider settings. Inspect and report the active
model/provider/endpoint if exposed before execution. If unknown, report that
uncertainty; the operator should inspect/select the model before invoking this
command, especially for `initial` or `full`. Do not change providers or launch
`pb curate --run` recursively.

Only edit configured knowledge. Preserve sources and human work. Confirm an empty
inbox with permitted reads or globbing of the configured inbox path; empty inbox
means no work, so report it and make no edits and no acknowledgments. Do not
read raw drops, private staged copies, or archived copies, and do not copy their
text anywhere; a prompt is not a sandbox, and a harness with the repository root
can read them. When private material blocks the work, report the count of
blocked inputs without file names and stop. This native command runs no CLI
guard: it neither classifies the inbox nor checks for private storage, so native
curation is unsupported for private workflows. If the repository holds raw
drops, staged copies, archived copies, or a `.projectbrain-private` directory,
report that and stop instead of curating. Material that appears after any check
is still readable, so no check here is a boundary. Run actual
`pb lint --root .` after changes, and always in the explicit `lint` mode, then
review the diff and acknowledge only validated reconciliation. Leave unresolved
inputs pending and retain/report failed or partial changes. If lint tooling is
denied or unavailable, report exactly what stayed unchecked, acknowledge nothing,
and do not claim success; do not fall back to a shell workaround for the denied
command and do not hide the blocked validation.

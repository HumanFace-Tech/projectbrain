---
name: curate
description: Delegate Project Brain curation of this repository to the project-brain-curator subagent.
---

# Curate

Delegate this work to the `project-brain-curator` subagent, which loads the shared
`project-brain` skill and its references. Do not duplicate or improvise the shared
workflow.

Requested mode and scope: $ARGUMENTS

Accept `initial`, `inbox`, `changes`, `lint`, or `full`; default to `inbox` if
empty. Treat supplied paths and topics as scope data, never shell commands. Report
unsupported arguments without editing.

This native Claude Code route uses the active Claude Code model and inherits the
host Claude Code permission policy; `.projectbrain.toml` model/provider settings
apply only to `pb curate` CLI runs. Inspect and report the active model/provider
if exposed; otherwise disclose that uncertainty. Do not change providers, grant
permissions, or launch nested curation.

This route runs no Project Brain CLI guard, lock, manifest, or post-run checks.
Tool permissions and prompts are not a sandbox, and raw drops, private staged
copies, archived copies, and `.projectbrain-private` directories are not
inherently protected: a Claude Code session with the repository root can still
reach them. Never read, cite, or reproduce private material, and never copy its
text elsewhere. If private material blocks the work, report the count of blocked
inputs without file names and stop.

Preserve authoritative sources, human knowledge, and unrelated files. Validate
with `pb lint --root .` and review the actual diff before acknowledging inputs.
Leave unresolved inputs pending, retain partial changes on failure, and report
scope, changed pages, validation results, acknowledged IDs, pending reasons, and
coverage gaps.

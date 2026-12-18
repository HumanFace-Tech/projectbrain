# Proposal

## Why

Project Brain cannot install its native curator assets for Claude Code or launch Claude Code through its guarded CLI. Supporting both paths enables interactive use and unattended curation without changing the existing OpenCode and Hermes routes.

## What Changes

- Install a shared skill, thin `/curate` skill and curator subagent into the selected Claude configuration directory, with an explicit, backed-up migration for conflicting hand-made copies.
- Add a Claude CLI route with a strict tool allowlist and a checked, written standing authorization policy for unattended runs. Retain the existing guard, lock, input manifest, post-run lint and history.
- Refuse unattended dispatch when authorization, destination binding, runtime safety or required capabilities cannot be established. Tool permissions and prompts are not isolation.
- Add generic SVG explainers to the README for the curation flow and native versus CLI-driven execution.

## Capabilities

### New Capabilities

- `claude-code-harness`: Claude installation, migration and guarded unattended execution.

### Modified Capabilities

None. The active release change's curator-execution specification is not yet a main specification; reconcile its overlapping requirements during implementation.

## Impact

Installer assets, configuration, CLI and curation execution, tests, and user documentation change. Tests use disposable profiles and fake executables; real-profile installation and live model calls require separate operator approval.

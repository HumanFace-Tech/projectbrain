# Harness integrations

Project Brain distributes one shared skill and thin harness adapters. The shared skill contains the curation workflow; the adapters expose it through native harness entry points. Both harnesses run with their own model, permissions, and endpoint configuration.

## Installer behavior

In a terminal, `pb install` detects whether `opencode` and `hermes` executables are on `PATH`, reports the expected profile directory and whether it exists, and offers the detected destinations in an inline checkbox list. Use arrow keys to move, Space to toggle, and Enter to continue. Select one or more harnesses, review the complete file plans, then confirm; the final confirmation defaults to No. Use `--dry-run` to preview and `--home` with a disposable fake home for tests. For automation, `--harness` selects one target per invocation.

The installer copies the skill directory, including templates and references. For OpenCode it also copies the `/curate` command and curator agent. It does not edit native configuration or permissions. Files are installation snapshots. Existing identical files are left alone; files with differing contents cause the installer to stop rather than overwrite. There is no automatic upgrade or rollback operation.

## OpenCode

Run the installer, select OpenCode, review the paths, confirm, then restart OpenCode:

```sh
pb install --harness opencode --dry-run
pb install --harness opencode
```

The skill installs under the OpenCode profile's `skills/project-brain/`. The other assets install under `commands/curate.md` and `agents/project-brain-curator.md`. Invoke the command as `/curate initial`; supported modes are `initial`, `inbox`, `changes`, `lint`, and `full`.

The bundled command delegates to the curator agent and instructs it to use the shared `project-brain` skill. Native execution uses the currently active OpenCode model. The `.projectbrain.toml` model field applies only when the Python CLI launches `opencode run`.

See the [OpenCode skills](https://opencode.ai/docs/skills/), [commands](https://opencode.ai/docs/commands/), [agents](https://opencode.ai/docs/agents/), [CLI](https://opencode.ai/docs/cli/), and [configuration](https://opencode.ai/docs/config/) docs. Confirm current profile and configuration behavior against your installed OpenCode version.

## Hermes

Run the installer and select Hermes, then invoke the installed shared skill natively:

```sh
pb install --harness hermes --dry-run
pb install --harness hermes
```

Use `/project-brain initial`, `/project-brain inbox`, `/project-brain changes`, `/project-brain lint`, or `/project-brain full`. Hermes skill invocation uses the active native model and inherited permissions. CLI model/provider fields do not apply to it.

Project Brain installs a normal `SKILL.md` directory with relative references, templates, and the standard `project-brain` name. It does not install a custom Hermes named agent. Hermes documents skill slash commands and the Agent Skills format in its [skills guide](https://hermes-agent.nousresearch.com/docs/user-guide/features/skills); see its [CLI reference](https://hermes-agent.nousresearch.com/docs/reference/cli-commands) and [configuration guide](https://hermes-agent.nousresearch.com/docs/user-guide/configuration) for model, endpoint, and permission settings.

## Model and endpoint selection

Project Brain does not call an LLM API itself. The CLI shells out to `opencode run` or finite `hermes chat --oneshot -q ...`. The explicit Hermes `--oneshot` flag avoids relying on `-q` behavior that differs between TTY and non-TTY contexts. Check the [Hermes CLI reference](https://hermes-agent.nousresearch.com/docs/reference/cli-commands) for the installed version. Configure provider credentials, custom endpoints, local inference, or a LlamaSwap route in the corresponding harness. Keep keys in the harness's secret store or environment, never in the project configuration or tracked knowledge.

For CLI use, `.projectbrain.toml` and command flags can select the model. OpenCode IDs use `provider/model`; Hermes supports its own provider and model arguments. If not set, the CLI uses the harness default and warns that it cannot identify the inherited provider, endpoint, or cost. Native `/curate` and `/project-brain` always use the active native model.

The shared workflow asks the harness to run `pb lint` after curation. Ensure `pb` is on the harness process's `PATH`; running from a source checkout does not install the CLI command in the harness environment. Install the package into the environment available to the harness or provide a deliberate wrapper.

## Integration setup cookbook

This cookbook is opt-in and does not edit the repository's `AGENTS.md` or harness config. First verify the harness integration and model selection manually. If the team wants session-based capture, propose a small block in the project's own `AGENTS.md` that asks the agent to:

1. At task start, read `knowledge/index.md` and relevant linked pages when they bear on the task.
2. At task end, identify durable decisions, implementation discoveries, or resolved questions that are not already recorded.
3. Draft a short summary with source paths and ask for explicit approval before invoking `pb capture`.
4. Run curation only when separately approved, then review the diff and lint output.

Do not scrape transcripts or make task completion automatically imply approval to retain text. An integration might have the agent suggest the capture rather than write it. The operator should approve the exact summary.

### Bounded OpenCode orchestration

OpenCode's installed `/curate` command already selects the shared curator agent. If you add orchestration around it, constrain the request to one explicit mode and repository, prohibit nested curation, keep runtime permissions at least as narrow as the operator's policy, and require a diff review. Do not create another custom agent runtime or assume the command's frontmatter changes host-level permissions.

### Hermes native invocation

Use the Hermes native `/project-brain MODE` skill. Do not invent a named-agent file or translate OpenCode agent semantics into Hermes. Hermes project skill trust and profile permission behavior are harness-managed and must be checked in the installed Hermes version.

## Import existing project knowledge

During `initial` curation, inventory and link existing material in place instead of moving or rewriting it. Useful sources include:

- README, `docs/`, design files, and architecture notes.
- ADR directories, ADR tables, or individual decision headings embedded in a file.
- OpenSpec current specs and changes, proposals, tasks, and archived changes.
- Spec Kit constitutions, specifications, plans, tasks, and checklists.
- Source, tests, configuration, and deployment entry points that substantiate implementation claims.

For each source, record its actual status and role. Accepted ADRs establish intent; implementation code establishes observed behavior. A spec archive, checkbox, or successful test does not by itself establish deployment or semantic acceptance. Link canonical decisions and relevant headings from knowledge; do not duplicate whole sources, rewrite them to match code, or infer a status from a filename. Mark disagreement explicitly and leave the resolution open.

`pb discover` offers a bounded inventory, not complete format-aware parsing of these systems. Review discovery results and manually inspect relevant sources. Use [research](research.md) for source references and [architecture](architecture.md) for authority rules.

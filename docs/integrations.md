# Harness integrations

Project Brain distributes one shared skill and thin harness adapters. The shared skill contains the curation workflow; the adapters expose it through native harness entry points. OpenCode and Hermes also support CLI-launched curation. Each harness manages its own model, permissions, and endpoint configuration.

## Installer behavior

In a terminal, `pb install` checks whether the `opencode`, `hermes`, and `claude` executables are on `PATH`, reports each expected profile directory and whether it exists, and offers the destinations in an inline checkbox list. Use arrow keys to move, Space to toggle, and Enter to continue. Select one or more harnesses, review the complete file plans, then confirm; the final confirmation defaults to No. Use `--dry-run` to preview and `--home` with a disposable fake home for tests. For automation, `--harness` selects one target per invocation. See [Claude Code installation](#claude-code-install-and-migration).

The installer copies the skill directory, including templates and references. For OpenCode it also copies the `/curate` command, the `project-brain` primary agent, and the `project-brain-curator` subagent. It does not edit native configuration or permissions. Files are installation snapshots. Existing identical files are left alone; files with differing contents cause the installer to stop rather than overwrite. There is no automatic upgrade or rollback operation.

## OpenCode

Run the installer, select OpenCode, review the paths, confirm, then restart OpenCode:

```sh
pb install --harness opencode --dry-run
pb install --harness opencode
```

The skill installs under the OpenCode profile's `skills/project-brain/`. The command installs at `commands/curate.md`; the agents install at `agents/project-brain.md` and `agents/project-brain-curator.md`. Invoke the command as `/curate initial`; supported modes are `initial`, `inbox`, `changes`, `lint`, and `full`.

The installer also installs `agents/project-brain.md` as the `project-brain` primary agent. Use that agent for knowledge queries and explicitly approved session capture. It directs curation requests to `/curate` or the manual `pb curate` CLI; capture does not dispatch a worker or start curation automatically.

The `/curate` command names `project-brain-curator` as its agent; that agent declares `mode: subagent` and uses the shared `project-brain` skill. It accepts `initial`, `inbox`, `changes`, `lint`, and `full`, defaulting to `inbox`. OpenCode v2 defaults a command that targets a `mode: subagent` agent to a child session when the command does not set `subagent`. The v2.5.1 check verified isolated discovery only, not a `/curate` invocation, child-session execution, runtime model, or inherited permissions. The command does not pin a model. `.projectbrain.toml` model settings apply only when the Python CLI launches `opencode run`.

Native `/curate` runs inside OpenCode with inherited host permissions. It does not run the CLI guard or lock, classify the inbox, or check for private storage. Native curation is operator-managed and unsupported for private workflows. Prompts, inherited permissions, and the operator's policy are not a guard or sandbox; a session with repository-root access can still reach raw or private material. Review the model and permissions before invoking it.

An isolated discovery check used OpenCode v2.5.1. It verified discovery only, not invocation of either installed role, model selection or identity, inherited permissions, or migration against a real profile.

### OpenCode asset migration

Ordinary installation refuses to overwrite differing files. To preview an explicit backup-and-replace migration, use:

```sh
pb install --harness opencode --migrate --dry-run
```

Review the listed managed paths and counts. The preview writes nothing. To apply the migration, run the migration command separately and confirm its prompt. For non-interactive use, `--yes` is explicit approval for that invocation:

```sh
pb install --harness opencode --migrate
pb install --harness opencode --migrate --yes
```

Migration backs up differing managed files before replacing them and creates missing managed files. Identical files remain unchanged; files outside the current install plan are left alone. Backups are stored under `.projectbrain-migration-backup-<random>/` in the selected profile, with a manifest recording each replaced path, original mode, size, and SHA-256 digest.

Migration is not transactional and does not roll back automatically if it fails partway through. To recover, inspect the backup and manifest, compare each current destination with the installed version, and restore only the original files that are safe to restore. Use the manifest's `mode_octal` value for original permissions. Do not copy the whole backup tree over the profile. This is the same manual recovery mechanism documented for Claude Code migration; there is no automatic recovery command.

These commands operate on the selected OpenCode profile. A preview or migration is not implied by installation or by this documentation. For isolated checks, use `--home` with a disposable home; do not point it at a real profile without explicit operator approval.

See the [OpenCode skills](https://opencode.ai/docs/skills/), [commands](https://opencode.ai/docs/commands/), [agents](https://opencode.ai/docs/agents/), [CLI](https://opencode.ai/docs/cli/), and [configuration](https://opencode.ai/docs/config/) docs. Confirm current profile and configuration behavior against your installed OpenCode version.

## Hermes

Run the installer and select Hermes, then invoke the installed shared skill natively:

```sh
pb install --harness hermes --dry-run
pb install --harness hermes
```

Use `/project-brain initial`, `/project-brain inbox`, `/project-brain changes`, `/project-brain lint`, or `/project-brain full`. Hermes skill invocation uses the active native model and inherited permissions. CLI model/provider fields do not apply to it.

Project Brain installs a normal `SKILL.md` directory with relative references, templates, and the standard `project-brain` name. It does not install a custom Hermes named agent. Hermes documents skill slash commands and the Agent Skills format in its [skills guide](https://hermes-agent.nousresearch.com/docs/user-guide/features/skills); see its [CLI reference](https://hermes-agent.nousresearch.com/docs/reference/cli-commands) and [configuration guide](https://hermes-agent.nousresearch.com/docs/user-guide/configuration) for model, endpoint, and permission settings.

## Claude Code install and migration

The Claude Code installer places the shared skill in `skills/project-brain/`, the native `/curate` adapter in `skills/curate/SKILL.md`, and the curator agent in `agents/project-brain-curator.md`. Use an explicit harness for both preview and install:

```sh
pb install --harness claude --dry-run
pb install --harness claude
```

The preview inspects the managed destinations and reports missing, identical, and differing files. A dry run writes nothing. A normal install creates missing files only and refuses to overwrite differing files. It does not run Claude Code, invoke a model, or change Claude Code settings or permissions.

To replace differing managed files from an older install, explicitly request migration:

```sh
pb install --harness claude --migrate --dry-run
pb install --harness claude --migrate
```

Review the preview before proceeding. Without `--yes`, migration asks for confirmation in an interactive terminal. In non-interactive use, pass `--yes` explicitly to give consent. `--migrate` requires an explicit supported harness, `--harness claude` or `--harness opencode`. Migration backs up differing managed files, replaces them with the bundled versions, and creates missing managed files. Identical files remain unchanged.

The backup directory is created under the resolved Claude profile as `.projectbrain-migration-backup-<random>/`. Its `files/` tree preserves each replaced file's profile-relative path. `manifest.json` records the harness, relative original path, backup path, original permission mode (decimal and octal), byte size, and SHA-256 digest. The backup directory and its files are private (mode `0700` for directories and `0600` for backup files and manifest). The original permission mode is recorded in the manifest; backup-file mode is `0600`.

Migration is not transactional across files. If it fails after publishing some files, the error reports the known number created or replaced and warns when an in-flight publication may also have completed. Inspect the destinations rather than relying on that count alone. Completed backups remain in place. If backup creation itself fails, an incomplete backup may remain. Migration does not automatically roll back either case.

To recover, inspect the reported backup and manifest and restore files individually. Before restoring a replaced file, compare the current destination with the version migration installed and preserve any edits made since migration. Restore only when you have confirmed that doing so will not discard later work; use the manifest's `mode_octal` value when restoring the original permissions. Missing files have no backup entry, and migration does not remove them during recovery. Do not copy the whole backup tree over the profile.

Migration only manages the paths in the current bundled install plan. It does not delete extra legacy commands, unknown files, or other profile content. It leaves them for manual review.

The migration uses a non-blocking exclusive advisory lock at `.projectbrain-install.lock` in the profile. The lock file persists after a migration; the OS releases the lock when the process exits, so an existing unlocked file is not a stale lock to delete. A concurrent migration that holds the lock causes the new migration to stop with a busy-lock error. This lock does not stop Claude Code or other programs from editing files. Stop concurrent profile edits during preview and migration, and use only a trusted profile writable by the same user running `pb`. These checks and the lock are not a sandbox or protection against a hostile same-user process.

By default, Claude Code uses `CLAUDE_CONFIG_DIR` when set, otherwise `~/.claude`. Set `CLAUDE_CONFIG_DIR` to an absolute path to select another profile. `pb install --harness claude --home PATH` instead selects `PATH/.claude` and ignores profile environment overrides. For a test or isolated preview, use `--home` with a disposable directory; without it, the command can inspect or change the selected real profile.

The installed `/curate` entry point runs inside Claude Code and uses its active model and inherited permissions. Invoke it from Claude Code after the operator has selected and reviewed the model and permissions. This native invocation does not run the Project Brain CLI guard, lock, manifest, or post-run checks. Claude Code permissions and prompts are not a sandbox; a session with the repository root can still reach raw or private material. Installation does not configure Claude Code or add a CLI sandbox.

The CLI accepts `claude` as a harness selection in `pb init`, `pb configure`, and `pb curate`. Claude model values must be bare model names without a provider prefix; provider selection is Hermes-only. Selection alone does not launch anything: a Claude run also needs an approved standing policy binding, given on the command line.

### Claude CLI dispatch

For a Claude curation run, `pb curate` accepts `--claude-policy`, `--claude-provider`, and `--claude-endpoint`, and the selected model must be explicit rather than inherited. The policy path must name an operator-selected JSON or TOML file. Each record binds an exact model, provider and canonical endpoint, and can restrict the tuple to one exact project path. A record uses the `https` transport unless it sets `"transport": "local-http"`, which allows a plaintext `http://` endpoint only for a loopback, private or link-local IP literal with an explicit port. A plaintext peer is not authenticated.

The CLI pins the policy file's bytes and identity, checks the exact record against the requested tuple and the current project, and revalidates the file again immediately before dispatch. A preview without `--run` writes nothing and launches nothing; the interactive menu cannot supply these options, so it refuses a Claude run.

With `--run --yes` (or after the interactive confirmation) dispatch starts a CLI-owned route on `127.0.0.1` with a fresh per-run token. Claude Code receives that loopback URL and token, never the approved endpoint. The route accepts only `POST /v1/messages` (optionally with `beta=true`) carrying the per-run token and the approved model, and forwards it to the approved endpoint plus `/messages`. Any other method, path, model or missing token is refused without forwarding. After the harness exits, the run fails unless at least one approved request reached the upstream, every upstream status was a 2xx, and the upstream reported a model name; the reported name and the forwarded/refused counts are printed, and the run outcome is recorded in run history.

The child runs with `claude --bare -p <prompt> --model <model> --allowedTools "Bash,Read,Edit" --permission-mode dontAsk --output-format json`, a disposable `HOME` and `CLAUDE_CONFIG_DIR`, and a minimal environment that carries no ambient credential variable. The allowlist is the set of tools the installed Claude Code build exposes and curation needs: `Bash` can run commands and create new pages, so this is the same trust assumption as the OpenCode and Hermes harnesses, not a sandbox. The guard, curation lock, input manifest, post-run lint and run history are the same as for the other harnesses.

For example, replace every placeholder with the operator's intended values and prepare a matching policy record first. For a private HTTP gateway, set `CLAUDE_ENDPOINT` to its actual IP address, port and base path and use `local-http` in the policy:

```sh
pb curate --harness claude --model "$CLAUDE_MODEL" \
  --claude-policy "$CLAUDE_POLICY" \
  --claude-provider "$CLAUDE_PROVIDER" \
  --claude-endpoint "$CLAUDE_ENDPOINT" \
  --run --yes
```

`--yes` applies only to that invocation. It is not standing approval for a model, endpoint, project, inbox input, receipt, snapshot, context file, or digest. The binding and the loopback route are cooperating-process safeguards under the trusted same-UID assumption. They are not a firewall: Claude Code is not confined, a process can still open other sockets, and a prompt rule is not an access-control policy. Native `/curate` remains an operator-managed invocation, not a CLI-mediated run.

The [headless verification record](claude-headless-verification.md) records the live check against the local Qwen4 gateway and its limits.

## Model and endpoint selection

CLI-launched curation shells out to `opencode run`, finite `hermes chat --oneshot -q ...`, or headless `claude` through the loopback route described above. Only the Claude route makes the HTTP request from the CLI; the CLI holds no credentials and passes a fresh per-run token to the child. The explicit Hermes `--oneshot` flag avoids relying on `-q` behavior that differs between TTY and non-TTY contexts. Check the [Hermes CLI reference](https://hermes-agent.nousresearch.com/docs/reference/cli-commands) for the installed version. Configure provider credentials, custom endpoints, local inference, or a LlamaSwap route in the corresponding harness. Keep keys in the harness's secret store or environment, never in the project configuration or tracked knowledge.

For supported CLI curation, `.projectbrain.toml` and command flags can select the model. OpenCode IDs use `provider/model`; Hermes supports its own provider and model arguments. If not set, the CLI uses the harness default and warns that it cannot identify the inherited provider, endpoint, or cost. Claude selection accepts a bare model name; `pb curate` launches Claude only with an approved standing-policy binding (`--claude-policy`, `--claude-provider`, `--claude-endpoint`). Native `/curate` and `/project-brain` do not use CLI model/provider settings. The v2.5.1 OpenCode check did not verify the runtime model.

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

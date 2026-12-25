# Getting started

This guide takes a project from clone to a reviewed first knowledge synthesis. It uses the current CLI; installation of a harness integration is optional.

## Requirements

Use Python 3.11 or later and Git. Installing Project Brain installs Questionary 2.1.1 for its inline terminal prompts. OpenCode, Hermes, or Claude Code is needed only for curation through a harness. CLI-launched curation supports OpenCode and Hermes directly; [Claude CLI dispatch](integrations.md#claude-cli-dispatch) requires an explicit approved standing-policy binding.

## Install and open the menu

```sh
git clone https://github.com/HumanFace-Tech/projectbrain.git
cd projectbrain
python -m venv .venv
. .venv/bin/activate
python -m pip install .
cd /path/to/project
pb
```

Replace `/path/to/project` with an existing Git repository. Running `pb` in a terminal opens an inline action menu that stays in terminal scrollback. Choose with the arrow keys. Normal interactive use does not require command flags.

The menu offers integration installation, initialization, configuration, curation, approved-note capture, status inspection, and exit. Use the arrow keys to move through choices and Enter to select one; status inspection is available directly from the menu. Project actions ask for a path inside an existing Git repository. An empty Git repository is enough to initialize; source code is not required. Evidence paths for captures are optional.

`pb install` uses an inline checkbox list with one status row per harness. The long profile path appears in the row description, not its label. `✅` marks an installation already up to date; `📦` marks `ready to install (N files)`; `⚠️` marks `N files differ from this version`; and `⬜` means not found and needs manual installation. A profile that cannot be inspected also gets a warning row. Use the arrow keys to move, Space to toggle selections, and Enter to continue. Review the grouped destination lines before confirming; the final confirmation defaults to No when there are files to install. Configure and setup use guided arrow-key choices, while paths and manually typed model IDs are ordinary text inputs. The model step can list models advertised by the installed OpenCode. If that catalog is unavailable, you can type an ID instead; Project Brain warns that it cannot verify the ID. Saving that value does not verify that the model exists or can run. Ctrl+C or Ctrl+D cancels with exit status 130. With no TTY, `pb` prints help instead of starting prompts. `NO_COLOR` disables prompt styling.

The terminal UI has been exercised in a PTY against temporary project and profile directories. The status flow navigated by arrow keys and inspected repository state without calling a harness or changing project/profile files. The model fallback test used a fake `opencode` executable whose `models` command failed; it made no model call and does not establish production harness behavior.

To try Project Brain without an existing project or a model, follow the
[five-minute start](../README.md#five-minute-start). The [hands-on test](hands-on-test.md)
shows what to expect from the preview and the installed-wheel mock.

Explicit command flags remain available for automation. From the toolkit checkout, `python -m projectbrain` can target another Git repository by using `--root`:

```sh
python -m projectbrain --root /path/to/project init
python -m projectbrain --root /path/to/project configure --harness opencode --model provider/model
python -m projectbrain --root /path/to/project curate initial
```

The module is not automatically importable after changing into an unrelated target repository. For commands without installing the package, run from the toolkit checkout and specify `--root`. Install the package dependencies first if you want to use interactive prompts from the module.

To make the `pb` command available from the target repository, install the package into the Python environment used for CLI work. This also installs Questionary for interactive prompts:

```sh
python -m pip install .
pb --help
```

With the package installed, run `pb` from the target project's Git checkout. `--root` can point to a directory or file inside that checkout, and works before or after the subcommand. For example:

```sh
python -m projectbrain --root /work/sample init
python -m projectbrain status --root /work/sample
```

Use `python -m projectbrain <command> --help` for command-specific options. Native curation runs `pb lint`, so the `pb` executable must be on the harness process's `PATH`. A source-only checkout does not add a command to that environment. Install the package into the environment available to the harness, or provide a deliberate wrapper that invokes the CLI with the correct Python and working tree.

## Install a harness integration

The installer checks for the `opencode`, `hermes`, and `claude` executables and profile directories. In a terminal, select one or more harness rows. A fresh install preview shows one line per destination directory, such as `skills/project-brain/`, `commands/`, or `agents/`, with the destination path and file count. It does not print every file. After the preview, the installer asks for confirmation with No as the default. See [Claude Code installation](integrations.md#claude-code-install-and-migration).

An up-to-date selection prints `✅ <harness> is already installed and up to date — nothing to do.` It asks no confirmation and writes nothing. The explicit command `pb install --harness X` has the same no-op behavior, exits 0, and does not require `--yes` when the target is up to date. When files differ from the packaged version, the installer lists those files and refuses to write to that harness. In an interactive multi-harness install, other selected harnesses can still install. `--dry-run` previews grouped status without writing.

If a selected profile path or one of its parent directories is a symlink, the installer resolves it to the physical directory and prints a `🔗` notice with the requested and resolved paths before the plan. The resolved target is pinned in the plan and rechecked before writes. For automation, `--harness` selects one target per invocation. Run a preview first:

```sh
python -m projectbrain install --harness opencode --dry-run
```

To verify installer behavior without changing a real profile, point it at a disposable home:

```sh
python -m projectbrain install --harness opencode --home /tmp/pb-test-home --dry-run
python -m projectbrain install --harness opencode --home /tmp/pb-test-home
```

After reviewing the plan, run `install` without `--dry-run` and confirm. `--yes` skips the confirmation for a plan with files to install and should only be used after reviewing the destination plan. The installer copies skill files into the selected harness profile. It still rejects symlinks inside the profile path below the selected root, symlinks in packaged source assets, and differing existing files. OpenCode also receives `commands/curate.md`, `agents/project-brain.md`, and `agents/project-brain-curator.md`. It does not change native permissions, providers, models, or any harness configuration file.

There is no uninstaller. For manual removal, identify and remove only the Project Brain-owned paths from the install plan: `skills/project-brain/`, `commands/curate.md`, `agents/project-brain.md`, and `agents/project-brain-curator.md` for OpenCode. Review each path before removing it; do not delete the whole profile or its `commands/` or `agents/` directories.

OpenCode defaults to `$XDG_CONFIG_HOME/opencode` or `~/.config/opencode`; `OPENCODE_CONFIG_DIR` overrides it. Hermes defaults to `~/.hermes`; `HERMES_HOME` overrides it. An explicit `--home` uses `.config/opencode` and `.hermes` under that home and ignores those profile environment overrides.

Restart OpenCode after installing the skill, command, and both agents so the runtime reloads them. Hermes discovers skills from its profile, so restart an existing process if it does not show the new skill.

After `pb init` succeeds, or after `pb install` succeeds and writes files, the CLI prints optional guidance you can copy into project or global agent instructions. An up-to-date or dry-run install does not print it. Project Brain does not read or modify instruction files such as `AGENTS.md` or `CLAUDE.md`, and does not follow their symlinks. Copy the text only if it fits your workflow:

```text
- Receipts (only with this project's documented operator opt-in): write
  scoped, non-sensitive receipts with `pb capture` from the current task;
  ask before sensitive, uncertain, or out-of-scope content. Receipt opt-in
  is not curation or worker opt-in;
  capture alone neither dispatches nor authorizes curation.
- Worker: automatic worker dispatch is unavailable in this release.
  Manual fallback for supported CLI harnesses: preview `pb curate inbox`
  (global `--root`: `pb --root . curate inbox`); a run needs separate
  approval and `--run`.
```

Receipt capture requires documented operator opt-in for this project and should stay scoped to the current task. `pb capture` records an approved summary as a pending inbox item; it does not start curation. It scans the prose fields of the capture first and refuses to write material that matches a sensitive category or whose sensitivity cannot be determined. The refusal names the category and never repeats the captured text. `pb curate inbox` is the manual curation route. Automatic admission and worker dispatch are outside v1.

New receipts record a host `captured_at` UTC timestamp, and `pb capture` shares the curation lock with `pb curate inbox` so capture cannot run concurrently with manual curation. Existing receipts remain usable with their original UUIDs and files without timestamp migration or backfill. For supported CLI harnesses, `pb curate inbox` previews pending items; `pb curate inbox --run` requests separate confirmation before running. In non-interactive use, `--yes` supplies that confirmation and should only be used after reviewing the plan.

## Initialize knowledge

With the package installed, from the target repository:

```sh
python -m projectbrain init
python -m projectbrain discover
```

Without installation, run these from the toolkit checkout with `--root /path/to/project` added to each command.

The target must be inside a Git worktree. `init` creates `.projectbrain.toml` and the minimal knowledge controls if missing. Its default knowledge path is `knowledge/`. It never replaces existing files. It is scaffolding, not a semantic first curation. The generated index links explicit eligible documents selected from candidate locations; untrusted path text is control-escaped.

`discover` and `init` use a deterministic documentation-first candidate map: root guidance and documentation files, known documentation/specification folders, and root folders whose eligible files are strictly more than 80% Markdown or text. Density compares eligible regular `.md`/`.txt` files with all eligible regular files; exactly 80% does not qualify. Empty, inaccessible, or truncated folder scans have unknown density.

The scan is bounded to 5,000 entries, depth 12, and 1 MB per file. It honors Git ignore rules, including nested `.gitignore` files and `.git/info/exclude`; tracked files remain eligible even when an ignore pattern matches them. It excludes generated, dependency, vendor, secret, private-staging, and configured knowledge/inbox paths. Symlinks are not followed except for validated root-level documentation aliases whose canonical targets pass containment, ignore, eligibility, and size checks. Candidate folders expand only to explicit eligible `.md`/`.txt` files, never as an implicit recursive folder grant; folder paths are not passed to curation.

Review `discover` output, scan coverage, exclusions, and unassessed candidates. An empty, blocked, or incomplete map requires manual review and never widens to a broad file inventory. `discover` reads directory entries and filesystem metadata, but not file contents, and starts no model. Assessment of ambiguous candidates with a harness model remains unavailable because the current runner cannot enforce an approved read-path allowlist. Paths are emitted so control characters are escaped.

`initial` curation previews only those explicit candidate documents. `full` is a separate explicit deeper audit of bounded eligible documents, source, and configuration files with the same privacy, ignore, knowledge, private-staging, and symlink exclusions; it is not the default. Passing `--run` for an empty initial plan does not launch a harness. Resolution of ambiguous candidates with a harness model is still pending: the current runner cannot enforce an approved read-path allowlist, so no extra exploration launch is made.

## Configure the CLI curation model

For OpenCode, use a model name that OpenCode lists. Run `opencode models` in the harness environment, then:

```sh
python -m projectbrain --root /path/to/project configure --harness opencode --model provider/model
```

Replace `provider/model` with the exact listed ID. Do not copy the placeholder literally. For Hermes, set the optional provider and model values instead:

```sh
python -m projectbrain --root /path/to/project configure --harness hermes --provider PROVIDER --model MODEL
```

The CLI stores these settings in the project and passes them to CLI-launched curation. The interactive Configure curator flow asks first where the settings belong: the project file, which is committed with the repository, or the user-level defaults in `${XDG_CONFIG_HOME:-~/.config}/projectbrain/config.toml`, which are shared by your projects and not committed. It then asks for the harness of that scope, then the model: inherited, advertised by the installed OpenCode, or typed by hand. The harness entry keeps the harness the scope already selects, and a separate entry clears that override and names the harness that would be inherited instead. Choosing the advertised list runs `opencode models` once, after you ask for it; it is a read-only listing and not a model call. It is offered only when OpenCode is the effective harness, so a Hermes selection and a non-interactive `pb configure --model ...` never read a catalog. The picker lists the exact advertised IDs as plain-text choices and the console prints only how many are available. If the catalog is unavailable, Project Brain prints the reason and keeps the typed entry, which is never verified. Under an inherited Hermes, an explicit model or provider pins Hermes in that scope instead of silently switching the scope to OpenCode; switching a scope away from Hermes warns before it removes the Hermes provider and asks for confirmation. The CLI does not provision keys or configure an endpoint. Native `/curate` and `/project-brain` do not apply these CLI model/provider values. The v2.5.1 OpenCode check verified isolated discovery only; it did not verify a runtime model. See [configuration](configuration.md).

Settings resolve in one order: explicit CLI flags, then the project file, then the user-level defaults, then the harness default. A stored model without a harness means OpenCode, so a project selection is never replaced by a lower user default for the other harness. `pb curate` prints the effective selection and where each value came from. If the user-level file is malformed, the CLI reports its path and stops; repair or remove that file, or pass `--home DIR` to use a different user file location meanwhile.

## Preview, then run the first curation

Inspect existing changes before invoking any model:

```sh
python -m projectbrain --root /path/to/project status
git diff
python -m projectbrain --root /path/to/project curate initial
```

`curate initial` prints a short, emoji-labelled preview (with colour on an interactive terminal unless `NO_COLOR` is set) showing the effective harness and model, the mode, the count of explicit eligible Markdown/text candidate files and source-map coverage, and the `pb` command that would run it, without writing a manifest or other curation file. Add `--show-prompt` to print the full harness command and prompt with real line breaks. After a run, the CLI ends with a mini-report of files updated, an estimated facts-extracted count based on new substantive lines, and suggested next steps. The manifest lists those explicit files only after confirmed execution and never passes candidate folder paths. Choose a model and endpoint you trust. After consent and lock acquisition, execution creates a mode-0600 temporary JSON input manifest in the repository root. It passes a bounded prompt referring to that manifest and the bundled workflow, then removes the manifest on exit or error. The first audit can read project evidence and can make model-backed edits inside the configured knowledge directory. If you need enforced isolation, use a disposable Git worktree or a container with deliberately scoped mounts and permissions. A prompt alone cannot enforce file or network access.

After reviewing the preview, run:

```sh
python -m projectbrain --root /path/to/project curate initial --run
```

The CLI asks for confirmation. After it finishes, inspect `git diff`, verify citations and claims against original sources, and run `python -m projectbrain --root /path/to/project lint`. A successful harness exit or clean lint does not prove the synthesis is correct. Temporary manifest files use the `.projectbrain-curation-` prefix and are excluded from discovery and `changes` input selection.

For native operation, use `/curate initial` in OpenCode or `/project-brain initial` in Hermes. OpenCode's command targets the `project-brain-curator` subagent; OpenCode v2's default subagent behavior uses a child session. The v2.5.1 check verified isolated discovery only, not invocation, child-session execution, runtime model, or inherited permissions. The earlier local demo did not complete curation. Restart an already-running OpenCode TUI after installation or asset updates. See the [local demo record](local-demo.md) and read [curation](curation.md) before a first run.

## Continue with captures

After an approved session summary is ready, record it explicitly:

```sh
python -m projectbrain capture \
  --summary 'The service now rejects expired sessions before reading the cache.' \
  --source src/session.py
python -m projectbrain curate inbox
```

The capture command writes a pending inbox item with a host `captured_at` UTC timestamp. It takes the shared curation lock so it cannot run concurrently with `pb curate inbox`. It does not scrape conversations, verify semantic accuracy, or start curation. Existing receipts without a timestamp remain usable without migration or backfill. The inbox curation command previews by default.

After you finish reconciling captures, the journal can record and acknowledge them manually. Before using it, add this exact line to `.gitignore` or `.git/info/exclude`:

```gitignore
.projectbrain-private/
```

The private directory must be ignored and untracked before a journal transition. Project Brain does not edit ignore rules. Its appearance also blocks future model-backed CLI curation; do not remove or weaken the guard to resume model runs. Finish any approved model-assisted curation before starting this local journal workflow.

For each reconciled capture, use the path printed by `pb capture`:

```sh
pb journal record knowledge/inbox/capture-<uuid>.md
pb journal list
pb journal begin <input-id> <digest>
pb journal acknowledge <input-id> <digest> \
  --reviewed-cataloged --reviewed-citations --reviewed-semantic \
  --reviewed-lint --reviewed-diff
pb status
```

Get the exact `<input-id>` and `<digest>` from `pb journal list`. Acknowledge only after you have checked the knowledge page, citations, meaning, lint, and diff. `pb status` should report zero pending receipts once each pending receipt has been reconciled and acknowledged. Do not archive capture receipts. See [curation](curation.md#inbox-journal-transitions) for states and failure handling.

Search tracked and untracked shelf Markdown with Git, excluding inbox receipts and the curation log:

```sh
git grep --untracked -n -F 'one JSON object per line' -- \
  knowledge ':!knowledge/inbox/**' ':!knowledge/curation-log.md'
```

There is no `pb query` command. Check that the match is on the page you reviewed, not just in an index link. A capture receipt alone is not a shelf page. For an end-to-end example, continue with the [hands-on test](hands-on-test.md).

## Learn the CLI

```sh
python -m projectbrain install --help
python -m projectbrain init --help
python -m projectbrain configure --help
python -m projectbrain discover --help
python -m projectbrain status --help
python -m projectbrain capture --help
python -m projectbrain lint --help
python -m projectbrain curate --help
```

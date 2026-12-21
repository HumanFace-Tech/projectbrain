# Project Brain

Project Brain creates a small, Git-owned Markdown knowledge base for a software project, including writing-only projects and empty Git repositories, and provides shared instructions for maintaining it with OpenCode, Hermes, or Claude Code. Existing documentation, ADRs, OpenSpec, and Spec Kit stay where they are and remain authoritative.

The CLI initializes the knowledge directory, records explicitly approved summaries, checks a documented subset of Markdown, and can ask the selected harness to curate project evidence. It does not manage provider credentials, modify native harness settings, commit or push changes, or synchronize repositories.

## Curation at a glance

![Project Brain curation flow. The CLI guard blocks raw or private inputs; eligible evidence passes through consent and checks before the curator drafts knowledge for human review.](docs/project-brain-flow.svg)

![Native invocation uses harness permissions without the Project Brain guard, lock, or manifest. The pb-driven route adds those checks and post-run lint; its model output still needs human review.](docs/curation-routes.svg)

## Requirements

- Python 3.11 or later
- Git
- OpenCode, Hermes, or Claude Code if you want to install a native harness integration. CLI-launched curation supports only OpenCode and Hermes; Claude Code CLI dispatch is unavailable.

Installing the package also installs Questionary 2.1.1, which provides the inline terminal prompts.

The no-`pip` PEX artifact has a narrower verified target: Linux x86_64 with
CPython 3.11. Other platforms, Python versions, and OpenCode or Hermes versions
are unverified. See [packaging](docs/packaging.md) before using the artifact.
The installer refuses differing files but has no updater or uninstaller.
Replacement and removal are manual operator actions, not a rollback guarantee.
For OpenCode installs, inspect and remove only the Project Brain-owned paths:
`skills/project-brain/`, `commands/curate.md`, and both OpenCode agent files.
Do not delete the whole profile or its `commands/` or `agents/` directories.

## Install and start

Install Project Brain into the Python environment you will use, then run `pb` from the target project's Git repository:

```sh
git clone <repository-url>
cd <cloned-directory>
python -m pip install .
cd /path/to/project
pb
```

Replace `<repository-url>`, `<cloned-directory>`, and `/path/to/project` with the toolkit URL, its cloned directory, and an existing Git repository. The default terminal interface presents an inline action menu. Use the arrow keys to choose an action; prompts stay in terminal scrollback and do not open a full-screen interface. Normal interactive use needs no command flags.

The `pb` menu includes integration installation, project initialization, curator configuration, curation, approved-note capture, status inspection, and exit. It asks for a project path inside an existing Git repository for project actions. Initialization can set up an empty repository; it does not require existing source code. Capture evidence paths are optional.

In a terminal, `pb install` opens a checkbox list with one status row per harness. The profile path and executable detection appear in the row description, not its label. Statuses distinguish integrations already up to date, ready to install, containing differing files, and not found. Use arrow keys to move, Space to toggle selections, and Enter to continue. The final install confirmation defaults to No when there are files to install. Setup and configuration choices use arrow-key menus, while paths and custom model IDs remain text fields. Ctrl+C or Ctrl+D cancels and exits with status 130. Without a TTY, running `pb` with no command prints help instead of opening prompts.

### Install a harness integration (optional)

```sh
pb install
```

The installer reports one checkbox row per harness. `✅` marks an installation already up to date; `📦` marks a ready install with `(N files)`; `⚠️` marks `N files differ from this version`; and `⬜` means not found (manual install). A profile that cannot be inspected also gets a warning row. A fresh plan shows one grouped line per destination directory (`skills/project-brain/`, `commands/`, and `agents/`) instead of listing every file, then asks for confirmation with No as the default. An up-to-date selection prints a one-line no-op message, asks no confirmation, and writes nothing. Differing files are listed and refused without writes to that harness; other selected harnesses can still install. The installer copies the shared skill to each selected profile; OpenCode also gets `/curate`, the `project-brain` primary agent, and the `project-brain-curator` subagent, while Claude Code gets its native `/curate` skill and curator agent. It never edits native harness configuration, providers, or permissions.

Use `--harness opencode`, `--harness hermes`, or `--harness claude` for non-interactive selection. Preview without writing:

```sh
pb install --harness opencode --dry-run
```

`--dry-run` previews the grouped status without writing. `pb install --harness opencode` also exits successfully without `--yes` when that profile is already up to date.

An isolated fake home is useful for testing without touching your profile:

```sh
pb install --harness opencode --home /tmp/pb-fake-home --dry-run
```

See [getting started](docs/getting-started.md) for profile paths, restart steps, and safe first-run practice.

### Initialize the project

```sh
pb init
```

Initialization creates `.projectbrain.toml`, `knowledge/index.md`, `knowledge/SCHEMA.md`, and `knowledge/inbox/SCHEMA.md` only when absent. It discovers existing evidence and links to it from the index. It does not synthesize knowledge or replace existing files. To use a different repository, pass `--root /path/to/project` before or after the subcommand.

### Configure and preview curation

Use the menu's Configure curator and Curate knowledge actions for guided setup and preview. You can also use explicit flags for scripted or repeatable commands:

```sh
pb configure --harness opencode --model provider/model
pb curate initial
```

For OpenCode, configure the exact provider/model identifier from `opencode models`. The interactive configuration menu can keep or clear the harness of the scope it edits, and can inherit the active model, list the models the installed OpenCode advertises, or take a custom model ID. Listing the advertised models runs `opencode models` once, after you ask for it; it is a read-only listing, not a model call, and it is offered only when OpenCode is the effective harness. A typed model ID is never verified. Replace `provider/model` with the exact identifier when using the CLI flag.

The last command prints a preview and does not write a manifest or other curation file. Review the repository's current diff and choose a trusted endpoint/model in the harness before an expensive first curation. After consent and lock acquisition, execution creates a mode-0600 temporary JSON input manifest at the repository root. It launches the harness with a bounded prompt that refers to the manifest and bundled workflow, then removes the manifest on exit or error. Then run:

```sh
pb curate initial --run
```

The CLI asks for confirmation. `--yes` skips that prompt and is intended only when you have reviewed the command and deliberately want unattended execution. Curation edits are limited by instructions to the configured knowledge directory, but prompts are not a security sandbox. Use a disposable worktree or container when hard isolation matters.

For native harness use, restart OpenCode after installation and invoke `/curate initial`. Hermes loads the shared skill as `/project-brain initial`; Claude Code provides `/curate`. These native routes use the active harness model and permissions, not `.projectbrain.toml` model settings. Claude Code is available only through native invocation: `pb curate` refuses Claude Code dispatch because endpoint and model enforcement are unverified.

## Typical commands

```sh
pb discover       # documentation candidates and scan coverage
pb status         # local worktree and tracking-ref status
pb lint           # deterministic Markdown/schema subset
pb capture --summary 'Approved durable finding' --source docs/design.md
pb curate inbox   # preview pending capture reconciliation
```

These commands assume the package is installed in the active environment and run from the target repository. From a source checkout, install it with `python -m pip install .` first, or run `python -m projectbrain --root /path/to/project COMMAND` from the checkout after installing the package dependencies.

`pb status` now reports knowledge and inbox counts first, followed by local run
history and privacy-limited Git diagnostics. The JSON schema intentionally
breaks from the earlier Git-only report: Git path fields were removed. Pending
counts, the blocked count, and the estimate input basis have explicit
exactness flags; blocked-count exactness depends on inbox enumeration, not
journal availability. Truncated inbox scans report enumeration-order partial
counts. Git diagnostics expose no paths, branch names, or upstream names.
Status does not invoke a model or print raw inbox or knowledge content. The
terminal menu's **Inspect / status** action displays the same status as
readable rows. See
[curation](docs/curation.md#knowledge-first-status) for field definitions and
incomplete-scan behavior.

Use `python -m projectbrain <command> --help` for command-specific options. CLI modes are `initial`, `inbox`, `changes`, `lint`, and `full`. `changes` means current local uncommitted, staged, and untracked changes outside the knowledge directory. It is not a commit cursor or a complete history review. Temporary curation manifests are excluded from discovery and `changes`. Scheduling, a durable queue, and background curation are not implemented.

## Exit codes

- `0`: Success. This includes `--help` and `--version`, previews and `--dry-run`, installs that are already up to date or otherwise write nothing, curation with no pending work, declined confirmations, recovery with no failed entries, and clean `pb lint`.
- `1`: Command failure. This includes `ProjectBrainError` or `OSError` reported on stderr as `pb: ...`, differing files refused by install, lint findings, any failed result in `journal recover` or `review recover`, harness launch failure, a signal-terminated harness, failed Claude dispatch, or failed post-run lint.
- `2`: Command-line usage error from argparse, such as an unknown option or command or an invalid choice.
- `130`: Cancellation by Ctrl+C or EOF, including an interrupted `install --migrate`.

`pb curate --run` returns a positive harness exit code unchanged, so the result can be any positive value, including `2`. A signal-terminated harness or a failed post-run lint maps to `1`.

## Knowledge ownership

Project knowledge lives in the project's Git repository, by default under `knowledge/`. It should synthesize and link to existing sources rather than duplicate them. Cite source paths and relevant headings. Keep proposals, accepted decisions, observed code behavior, inference, history, and unresolved conflicts distinct. A model's output is a draft to review, not an authority.

Read [architecture](docs/architecture.md), [curation](docs/curation.md), [configuration](docs/configuration.md), and [security](docs/security.md) before enabling unattended workflows. [Roadmap](docs/roadmap.md) and [research](docs/research.md) separate shipped behavior from future work. A design note on serving many projects from one `pb` is in [one pb, many projects](docs/multi-project.md); it is a proposal, not shipped behavior.

For an opt-in synthetic evaluation of curator output, see [curator evaluation](docs/curator-evaluation.md). Its default mode prepares offline workspaces only; live runs require explicit opt-in and operator-controlled credentials and permissions.

## Status

The terminal wizard supports shared curator defaults, project overrides, and an
advertised OpenCode model picker. Setup and `discover` show bounded documentation
candidates for manual review. The Linux no-`pip` PEX build workflow is
implemented. Its target and limits, including unverified release-artifact
checks, are documented in [packaging](docs/packaging.md).

V1 keeps inbox curation manual. `pb curate inbox` previews pending receipts, and a run requires explicit execution and consent. Automatic admission and worker dispatch are not part of v1.

The v1 capture boundary records a host `captured_at` UTC timestamp on each new receipt and makes `pb capture` share the curation lock with `pb curate inbox`, so capture and manual curation cannot mutate curation state concurrently. `pb capture` also scans the prose fields of the capture and refuses to write material that matches a sensitive category or whose sensitivity cannot be determined. Existing receipts keep their original UUIDs and files without timestamp migration or backfill. Admission thresholds, budgets, quiet periods, and cooldowns remain deferred beyond v1.

Model-assisted raw inbox ingestion remains unavailable. `pb journal stage --approve-local` copies one explicitly approved raw input into private local staging and journals it; this does not authorize model access. The CLI curation guard refuses model runs while raw or blocked inbox inputs or private storage are present; native harness invocation bypasses that guard. Model-assisted discovery and background curation are also open. Cron remains deferred. Model-assisted discovery first needs
an enforced read boundary; Nikro's approval is needed before any live acceptance
test. No real profile or project is needed to try the deterministic workflow.

From this checkout, with project dependencies installed:

```sh
demo=$(mktemp -d)
git -C "$demo" init -q
printf '# Demo project\n' > "$demo/README.md"
python -m projectbrain --root "$demo" discover
```

## License

MIT. See [LICENSE](LICENSE).

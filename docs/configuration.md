# Configuration

Project Brain configuration controls the Python CLI's curation invocation and knowledge path. It does not own native OpenCode, Hermes, or Claude Code configuration. Claude Code can be selected for native use; CLI-launched Claude Code curation runs only with an approved standing-policy binding and the `--claude-policy`, `--claude-provider` and `--claude-endpoint` options.

## Project configuration file

`pb init` creates `.projectbrain.toml` with version 1 and the default knowledge path. A complete default file is:

```toml
version = 1
knowledge_path = "knowledge"
```

The supported fields are:

| Field | Type | Meaning |
| --- | --- | --- |
| `version` | integer | Required schema version. Only `1` is accepted. |
| `knowledge_path` | string | Relative path to the project knowledge directory. Defaults to `knowledge`. |
| `harness` | string | Optional CLI target: `opencode` or `hermes`. |
| `model` | string | Optional model identifier passed to the selected harness for CLI curation. |
| `provider` | string | Optional Hermes provider. OpenCode uses `provider/model` in `model` instead. |

An OpenCode CLI configuration can look like:

```toml
version = 1
knowledge_path = "knowledge"
harness = "opencode"
model = "provider/model"
```

Replace `provider/model` with the exact identifier listed by `opencode models`. The value above is a placeholder, not a working model name.

A Hermes CLI configuration can look like:

```toml
version = 1
knowledge_path = "knowledge"
harness = "hermes"
model = "MODEL"
provider = "PROVIDER"
```

Replace both uppercase values with supported Hermes values. The provider setting is rejected unless `harness = "hermes"`. The model and provider are optional; when absent, the CLI uses the harness default and warns that its provider, endpoint, and cost are unknown to Project Brain.

Use `pb configure` to update settings. With no flags in a terminal, it opens guided inline choices: first where the settings belong (the project file or the user-level defaults), then the harness for that scope, then the model. The model step offers an inherited model, the models advertised by the installed OpenCode, and a custom model ID. A custom model ID and an optional Hermes provider are text fields. Ctrl+C or Ctrl+D cancels with exit status 130, and a cancelled selection writes nothing. Declining a confirmation writes nothing and exits with status 0. Supply options for non-interactive updates:

```sh
pb configure --harness opencode --model provider/model
pb configure --clear-model
pb configure --harness hermes --provider PROVIDER --model MODEL
pb configure --scope user --harness opencode --model provider/model
```

`--scope project` (the default) writes `.projectbrain.toml` in the repository;
`--scope user` writes the user-level defaults and leaves the repository
untouched.

### Harness scope semantics

Every scope states its own harness explicitly, so a scope never changes the
harness of another scope by accident.

- The scope's current harness is kept by default. The entry names the harness
  the scope already selects, or states that the scope stores no harness.
- `Clear this scope's harness override; inherit <harness>` is a separate,
  deliberate choice. It removes the harness this scope stores and falls back to
  the harness of the layer below, or to the harness default (OpenCode). The
  entry names that inherited harness.
- `OpenCode` and `Hermes` pin the harness in this scope.

The model and provider questions follow the harness that is effective next, not
the one stored in the file:

- The advertised OpenCode list is offered only when the effective harness next
  is OpenCode. A Hermes selection never reads a catalog.
- Under an inherited Hermes, an explicit model or provider pins `hermes` in
  that scope. A stored model without a harness means OpenCode in version 1, so
  without that pin the scope would silently rebind Hermes to OpenCode.
- An inherited model without a provider leaves the scope unset: the scope
  stores no model and no provider, so the inherited values stay effective.
- A Hermes provider that the scope already stores is kept unless the field is
  cleared. A provider inherited from a lower layer stays inherited.
- Switching a scope away from Hermes removes its Hermes provider, because a
  provider is Hermes-only. Project Brain warns about the removal and asks for
  confirmation before it happens. Declining the removal changes nothing.

### Advertised model picker

The interactive model step can list the models that OpenCode advertises. Project
Brain runs `opencode models` for that: a read-only listing, never a model call.
The catalog is read only after you pick the advertised-list option, so an
unrelated choice never starts the harness. A Hermes selection never reads a
catalog, and a non-interactive `pb configure --model ...` never reads one either.

The picker lists the exact advertised IDs as plain-text choices and stores the
selected ID unchanged. The console prints only how many models are available,
so a catalog with thousands of entries does not flood the scrollback.

The catalog can be unavailable: OpenCode may not be installed, may exit with an
error, may time out, or may print nothing usable. Project Brain then prints the
reason and keeps the manual entry, which is clearly labeled as unverified.
Advertised lines that are not valid model identifiers are counted, reported as
ignored, and the manual entry stays available in that case too. A manually typed
model ID is never checked against a catalog or a provider.

The picker never changes native OpenCode configuration. It stores a Project
Brain choice in the project file or in the user defaults, exactly like a typed
model ID does.

Use `pb init --knowledge-path docs/knowledge` to select a different knowledge directory before initialization. Paths must be relative, remain inside the Git repository, and cannot use reserved or hidden path components. Initialization refuses a differing existing config; use `pb configure` to change it deliberately.

## User-level defaults

`pb configure --scope user` stores shared curator defaults in
`${XDG_CONFIG_HOME:-~/.config}/projectbrain/config.toml`. The file uses the
same version 1 schema and holds only `harness`, `model`, and `provider`. It is
a Project Brain file: no OpenCode or Hermes provider, endpoint, credential,
permission, or global model is read or written there. When `--home DIR` is
set, the user file is `DIR/.config/projectbrain/config.toml` and the XDG
override is ignored; point it at a disposable directory.

Absent user config means no shared default. An invalid user file is reported
with its path and left untouched; it is never silently replaced. Repair or
remove that file, or run the command with `--home DIR` to use a different,
empty user file location while the ambient file is being fixed. The same
symlink preflight as the project configuration applies to the user file and
its directory. The file is written with mode `0600` inside a mode `0700`
directory, replaced atomically, and only after confirmation. Cancelling or a
failed write leaves the previous bytes unchanged. To roll back, remove the user
file or restore its previous contents; the repository is never involved.

The user file is not copied into a project. `pb init` and `pb configure`
without `--scope user` write only what you selected for the project, so a
shared default never becomes a tracked project preference. The interactive
`pb configure` asks where the settings belong before it asks for their
values, and labels the project file as committed with the repository. The user
file is the lowest layer, so it has no harness to inherit: clearing its
harness override falls back to the harness default (OpenCode).

## Settings precedence

Curator settings resolve in this order:

1. explicit CLI flags (`--harness`, `--model`, `--provider`),
2. explicit project settings in `.projectbrain.toml`,
3. user-level Project Brain defaults,
4. the harness default.

Explicit CLI flags are the user's decision. The CLI applies them without
asking again, and `--scope` decides only where a saved value is stored.

Harness, provider, and model travel together:

- A stored layer (the project file or the user file) that stores a model
  without a harness selects OpenCode, because a bare model is an OpenCode
  `provider/model` value in the version 1 schema. A higher stored selection is
  never hijacked by a lower Hermes harness. The interactive flow does not
  produce that state under Hermes: it pins `harness = "hermes"` in the scope
  it edits, so an inherited Hermes is never silently rebound to OpenCode.
- A CLI `--model` on its own is not a stored selection. It uses the effective
  harness, and the result is validated before the harness is launched: an
  OpenCode model must have the form `provider/model`, and `provider` is
  Hermes-only.
- A layer that selected a different harness than the effective one cannot
  contribute its provider or model, so a project that selects OpenCode never
  inherits a Hermes provider or model from the user defaults. A lower layer
  that selected the same harness still contributes its model and provider.

`pb curate` prints the effective selection and the layer each value came
from. The same line is printed after a save, computed from the file that was
written.

The CLI sends the selected prompt and model choice to `opencode run --dir <repository root>` or finite `hermes chat --oneshot -q ...`. The OpenCode `--dir` argument and the inherited `PWD` both point at the repository root so the harness operates on the selected project regardless of the caller's working directory. Hermes's `--oneshot` mode is explicit because `-q` behavior can differ between TTY and non-TTY invocation. Check the current Hermes [CLI reference](https://hermes-agent.nousresearch.com/docs/reference/cli-commands) for the installed version. Project Brain does not hold API keys, make model requests directly, inspect billing, or change native provider configuration. Configure credentials, custom endpoints, and local/LlamaSwap routing in the harness itself. Do not put credentials in `.projectbrain.toml` or committed docs.

`pb install` has separate options. In a terminal without `--harness`, it shows detected destinations in an inline checkbox list; arrows move, Space toggles, and Enter continues. That menu can select multiple harnesses. Its final confirmation defaults to No. For automation, `--harness` selects one install target, `--home` sets an isolated synthetic home for testing, `--dry-run` previews without creating files, and `--yes` skips the install confirmation after selection. Keep `--home` pointed at a disposable home for installer checks. For curation, the preview itself writes no manifest. After consent and lock acquisition, the CLI creates a mode-0600 temporary JSON manifest of input paths under the repository root and removes it after the harness exits or errors. Files with the `.projectbrain-curation-` prefix are excluded from discovery and `changes`.

Running `pb` with no arguments opens the inline action menu only when stdin and stdout are TTYs. Otherwise it prints help. Existing explicit commands and flags remain available for scripts; they do not require the interactive interface.

## Native harness settings

The OpenCode `/curate` command, Hermes `/project-brain` skill, and Claude Code `/curate` skill use the active harness model. They do not read `.projectbrain.toml` model/provider choices. Select the active model in the native harness and review its endpoint before native curation.

Project Brain installation does not modify OpenCode, Hermes, or Claude Code permissions. Native invocations inherit permissions from their harness runtime. Configure any approval policy, sandbox, filesystem boundary, network policy, or provider connection using the harness and operating environment's supported configuration. Prompts and harness permissions are not a sandbox; native Claude Code `/curate` does not run the CLI guard, lock, manifest, or post-run checks. Restart the harness as needed to load installed assets.

## Model provenance by route

Two routes reach a model, and they do not share one.

The native route uses the active model in the harness. OpenCode `/curate` invokes the curator agent, while the Project Brain primary agent directs curation requests to that command or to the manual CLI; neither agent reads the CLI's TOML model/provider settings. Hermes `/project-brain` runs as a native skill and also inherits the active harness model. Project Brain does not pin a model for these native routes or read the native harness configuration. The run reports model, provider, and endpoint details only when the runtime exposes them; otherwise it discloses that they are unknown.

The CLI route is `pb curate`. It resolves one selection across the precedence layers above and pins the model in the harness argument list when a CLI flag or configuration layer supplies one. It prints the layer each value came from:

```
Effective: harness=opencode (project), model=provider/model (project), provider=none (default)
```

The `provider/model` value above is a placeholder, not a working model name.

The source is `cli` for an explicit flag, `project` for `.projectbrain.toml`, `user` for the user-level defaults, and `default` when no layer selects a value. When no layer selects a model, the CLI runs the harness with the harness's own model and prints:

```
Warning: model inherited from harness; provider, cost and endpoint are unknown to Project Brain.
```

That warning is the limit of the CLI route: an inherited model is not a model Project Brain chose, and its provider, endpoint, and cost stay unknown. The routes are not interchangeable, and no report claims that they run the same model.

Claude Code native `/curate` and its curator agent also inherit the active Claude Code model. However, `pb curate` refuses Claude Code dispatch because endpoint and model enforcement are unverified; selecting Claude Code in configuration does not make CLI curation available.

### No background worker route

This release ships no background curator worker or worker adapter. The CLI has no worker command. `pb curate` runs the supported harness in the foreground and waits for it; Claude Code CLI dispatch is refused.

Because no worker adapter exists, no worker route is enabled, and there is no route capability or harness version gate to evaluate. When the harness cannot be launched, Project Brain reports the failure and leaves inbox items pending. `pb curate inbox` is the manual fallback, not an automatic or unguarded path: it is subject to the CLI's model-run guard, which refuses curation when raw or blocked inbox inputs, an incomplete inbox scan, or private storage is present.

Worker admission, opt-in, budgets, and the version handling of a future route are separate work. See [the research notes](research.md) and [the next-revision contract](next-revision-contracts.md).

## Installation locations and snapshots

`pb install` detects the OpenCode, Hermes, and Claude Code executables and their default profile locations. The interactive menu can install one or more targets per run; the `--harness` CLI option selects a single target:

- OpenCode: `$XDG_CONFIG_HOME/opencode`, or `~/.config/opencode`; `OPENCODE_CONFIG_DIR` overrides this location.
- Hermes: `~/.hermes`; `HERMES_HOME` overrides this location.
- Claude Code: `~/.claude`; `CLAUDE_CONFIG_DIR` overrides this location and must be an absolute path.

When `--home DIR` is set, the installer uses `DIR/.config/opencode`, `DIR/.hermes`, or `DIR/.claude`, ignoring the profile environment overrides. Use this only with a disposable test directory unless you intentionally want a custom home layout.

Installed files are copies, not links to the source checkout. Identical files are no-ops. If a destination already exists with different contents, install refuses to overwrite it. There is no automatic asset updater, merge, or uninstall command. Compare and back up files before doing a manual update or rollback; never remove customized files without review.

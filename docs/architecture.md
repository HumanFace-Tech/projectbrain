# Architecture

Project Brain separates repository-owned knowledge, deterministic CLI operations, harness execution, and a small inline terminal interface. The current implementation is a Python CLI plus packaged skill assets. Synchronization and background services are not part of this release.

## Ownership and flow

```text
Project Git repository
  .projectbrain.toml
  knowledge/                 canonical project knowledge and pending captures
  existing docs, ADRs, specs, source, tests

Project Brain CLI
  repository.py               config, discovery, init, capture, status
  validation.py               bounded local structural checks
  installer.py                safe copies of packaged assets
  curation.py                 prompt, input selection, harness subprocess, lock, lint
  sensitivity.py / sensitivity_gate.py   bounded classification and the capture hold
  safepath.py / errors.py      Git root and path safety

Selected harness (OpenCode, Hermes, or Claude Code)
  active native runtime, permissions, credentials, provider, endpoint
  shared Project Brain skill + harness-specific invocation
```

Claude Code is a supported native integration and can be selected in project or user-level CLI configuration. CLI dispatch of Claude Code runs headless through a CLI-owned loopback route (`projectbrain/claude_dispatch.py`) after an exact standing-policy binding, so the child receives the loopback URL and a per-run token instead of the approved endpoint. The interactive menu cannot supply the policy options and refuses a Claude run.

## Inline terminal interface

When `pb` runs with no command and stdin and stdout are TTYs, it loads `projectbrain.prompts` and displays an inline action menu using Questionary 2.1.1. Prompt output remains in terminal scrollback. Arrow keys choose menu options; the install checkbox also uses Space to toggle choices. Paths, approved summaries, and custom model IDs are text inputs. The prompt layer calls the same repository, installer, and curation operations as the CLI rather than launching a nested CLI process.

The menu asks for project paths inside existing Git repositories, but initialization does not require existing source files. Captured evidence paths are optional. Installation presents one checkbox row per harness. Status markers distinguish up-to-date, ready-to-install, differing-file, and not-found states; the profile path is a row description rather than its label. Fresh plans show one grouped line per destination directory and ask for final consent with No as the default. An up-to-date selection prints one line and skips confirmation and writes. Differing files are listed and refused for that harness, while other selected harnesses may still proceed. Ctrl+C and EOF cancel with exit status 130. If no TTY is present, no-argument `pb` prints help. Explicit CLI commands and flags remain the interface for automation.

Questionary is a runtime dependency declared in `pyproject.toml`; `python -m pip install .` installs it. A source checkout can run `python -m projectbrain` after its dependencies are installed. The prompt layer does not discover model IDs or change native harness model and permission settings. Native curation continues to use the active harness model and runtime policy.

The CLI discovers the Git root and loads project settings. It performs deterministic checks and builds a bounded curation prompt from selected paths. Preview does not write a curation manifest. After explicit consent and lock acquisition, execution writes a mode-0600 JSON array of selected paths to a temporary repository-root manifest, passes its path and the bundled workflow to the harness, then removes the manifest after exit or error. The CLI runs deterministic lint after the harness returns. The selected harness performs semantic synthesis. The CLI does not call an LLM API directly or maintain a separate agent runtime.

## Source authority

No single file is authoritative for every kind of statement. Accepted ADRs and specs establish documented intent. Code and configuration show observed implementation at the inspected revision. Tests show behavior that was exercised, not universal correctness. Proposals and archived specifications retain their stated status. When these sources disagree, knowledge should cite both and record the unresolved question instead of rewriting history.

The knowledge directory is a navigation and synthesis layer, not a replacement for original documentation. Keep existing ADRs, OpenSpec, Spec Kit, design docs, source, and tests in place. Prefer relative links to canonical sources and heading anchors. arc42 may help identify missing topics, but does not require a fixed set of folders or empty pages.

## Repository configuration and knowledge

`.projectbrain.toml` has schema version 1, a relative knowledge path, and optional harness/model/provider selection. `knowledge/` is the default. `pb init` creates only missing configuration and control files, including an index of discovered evidence and schema notes. It is not a first curation.

Canonical pages use flat metadata with stable IDs, titles, types, and statuses. Inbox entries have generated `capture-UUID` identities, record a host `captured_at` UTC timestamp on new receipts, and remain pending until actually reconciled. Legacy receipts without a timestamp remain readable without backfill. Captures are explicit summaries and untrusted evidence; the tool does not capture entire conversations or raw session history.

## Multiple projects

One installed `pb` CLI or package can target multiple separate Git repositories. Each repository owns its `.projectbrain.toml`, configured knowledge directory, inbox and acknowledgment state, and Git history. Project commands discover and operate on the selected repository; invalid configuration or an unsafe or incomplete curation preflight fails rather than falling back to another repository's data.

User-level curator defaults and installed harness assets may be shared across projects. Defaults select CLI curation settings only, and copied harness assets do not combine project knowledge or grant access to it. Project Brain has no global cross-project knowledge store, synchronization mechanism, or service. Any cross-project aggregation is future work and requires explicit authorization and isolation appropriate to the participating projects. See [configuration](configuration.md) for user-level defaults and [security](security.md) for access and curation safeguards.

## Deterministic and semantic work

Deterministic code owns path checks, bounded file discovery, config validation, safe file creation, installer plans, capture IDs and timestamps, local status reporting, curation input selection, temporary input manifests, shared capture/curation mutual exclusion, and the supported lint subset. Project-wide discovery skips dependency/build trees and secret-looking files. Lint and pending-inbox inspection disable those filename/path filters within the configured knowledge directory, so Markdown stored there is checked even when a path resembles a dependency folder or secret filename. Symlinks remain rejected, and file/depth/size limits still apply. The CLI does not decide whether a claim is true or whether a model reconciled a source semantically.

The shared skill owns the curation method. It directs the active harness to search before creating, cite evidence, preserve human edits, separate intent from implementation, report uncertainty, and edit only the configured knowledge directory. That instruction is not a filesystem sandbox. Runtime permissions come from the selected harness and operator environment.

CLI curation settings are resolved from explicit CLI flags, project settings, then the harness default. Native OpenCode, Hermes, and Claude Code commands or skills use the active harness model and ignore CLI model/provider settings. Claude Code is native-only in this release; `pb curate` does not dispatch to it. The toolkit never installs or configures model credentials.

## Installation model

Packaged assets are copied as snapshots into selected harness profiles. The interactive installer can select multiple detected profiles in one invocation; the explicit `--harness` option selects one profile. The installer detects executables/profile directories and resolves a selected profile root, including symlinked parent directories, to its physical directory. When resolution changes the path, it prints a `🔗` notice showing requested and resolved paths before the plan. The resolved root is pinned in the install plan and rechecked before writes. A plan compares each destination with its packaged source and groups output by destination directory. Up-to-date profiles are no-ops; differing files are listed and refused without writes for that harness. Symlinks nested below the selected root and in packaged source assets remain rejected. Broken, cyclic, and non-directory root links error. The installer does not change host permissions or native configuration, providers, or models. `--dry-run` previews grouped status without writing. Updating copied assets requires a reviewed manual process. The source checkout is not a live link to installed assets.

## Explicit non-goals for this release

Project Brain does not automatically commit, push, fetch, pull, publish, schedule curation, or synchronize a vault. Status and freshness use local Git state and local tracking refs; the CLI does not check remote state. There is no distributed registry, queue, lock coordinator, CouchDB deployment, Obsidian projection, or bidirectional bridge.

These boundaries keep knowledge readable as ordinary files and keep publication under operator control. Any future sync or scheduler needs separate losslessness, authorization, conflict, recovery, and publication acceptance tests. See [roadmap](roadmap.md).

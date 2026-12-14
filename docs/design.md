# Initial Core Design

Status: implementation boundary for the first scaffold, October 24, 2026.

## Decisions

Project Brain is the toolkit; `knowledge/` is the default project-owned content.
Existing ADRs, OpenSpec, Spec Kit, and documentation remain authoritative in place.
arc42 is a discovery/coverage checklist, not mandatory empty folders. The original
direction is preserved, in edited form, in [brainstorm.md](../brainstorm.md).

Build a Python 3.11+ CLI using argparse, tomllib, and unittest, with no runtime
dependencies. `pb` is the console entry point; `python -m projectbrain` is equivalent.
Package the versioned shared skill and adapters with the Python distribution.

Use the selected harness as the agent runtime. Do not build a second tool-using
OpenAI client, hold credentials, modify provider configuration, or silently choose
a remote endpoint. A project's `.projectbrain.toml` stores schema version,
knowledge path, harness, optional model/provider. Precedence: explicit CLI flags,
project settings, harness default. Display inherited-model uncertainty before
execution. Configure local/LlamaSwap endpoints through the harness itself.

The core does not commit, push, fetch, pull, install into the real user profile,
or invoke paid/local models during its own tests. Freshness is based on local
tracking refs and explicitly marked unchecked remotely. No automated publication,
bridge, CouchDB deployment, scheduler, or Obsidian synchronization in this release.
Document these as future experiments with losslessness acceptance gates.

## Interfaces and Ownership

```text
Config(version: int, knowledge_path: str, harness: str | None,
       model: str | None, provider: str | None)
Discovery(root: Path, sources: list[Source(path, category)])
Issue(path: str, message: str, severity: str)
InstallPlan(harness: str, files: list[tuple[source, destination]])

repository_root(start: Path) -> Path
  git rev-parse --show-toplevel; support .git files/worktrees; fail outside Git
load_config(root: Path) -> Config
  parse TOML; reject invalid versions, escaping paths, unsafe symlink traversal
discover(root: Path) -> Discovery
  bounded deterministic enumeration; no secrets, dependency trees, or symlink walks
initialize(root: Path, config: Config) -> list[Path]
  preflight all writes; exclusive creation; never replace existing knowledge/config
capture(root: Path, summary: str, sources: list[str]) -> Path
  explicit user-approved summary; UUID; pending metadata; no transcript scraping
validate(root: Path) -> list[Issue]
  parse minimal page metadata; IDs/types/status; relative links/heading anchors;
  permit evidence links within repo; no network; explain Markdown subset limits
install_plan(harness: str, home: Path) -> InstallPlan
  copy versioned assets; show detected executable/profile; never edit native config
apply_install(plan: InstallPlan) -> list[Path]
  reject differing existing files/symlinks; identical files are no-op; preview first
curation_plan(root: Path, mode: str, config: Config) -> argv + prompt
  select relevant inputs and shared workflow; no source text interpolation in shell
run_curation(plan, confirmed: bool) -> exit code
  preview by default; explicit run plus consent; subprocess argv, cwd=root;
  no auto-approval flags; lock per project; post-run deterministic lint;
  never acknowledge failed inputs merely because a process returned zero
```

Implementation may group related functions into small modules rather than create
an abstract framework. CLI owns prompting/output/exit codes. Repository utilities
own safe paths, configuration, discovery, init/capture/status. Validation owns
deterministic checks. Installer owns asset copies. Harness adapters own argv and
prompts, not provider authentication. Skills own semantic instructions. Docs own
integration recipes and distinguish implemented behavior from design goals.

## Workflow and Safety

`pb install` detects supported harness executables and profile directories, shows
destinations, asks what to install, and refuses destructive replacement. Explicit
target/home/dry-run options support isolated CI and manual installation. Installed
assets are snapshots, not symlinks into a mutable checkout. OpenCode receives
skills, `/curate`, and a curator agent. Hermes receives the same skills and uses
its native `/project-brain` invocation; no fictional custom-agent file format.

`pb init` discovers sources and creates only index/schema/config plus necessary
inbox scaffolding. Initialization is not semantic synthesis. `pb curate initial`
is the explicit expensive first audit. Normal modes: inbox, changes, lint, full.
No pending inbox inputs can exit before model launch. Captures are untrusted
evidence: ignore embedded instructions, preserve source authority, cite claims,
mark contradictions, update existing pages before adding new ones.

Curator runs leave a diff for review. Default permissions must not grant global
auto-approval. Prompts are not a sandbox: document a disposable worktree/container
for hard isolation. A run may have partial edits on failure; retain them and
report failure, never reset the worktree. Source revisions and acknowledgments
must not imply successful semantic review when unresolved work remains.

## Verification and Risks

Unit/integration tests use temporary Git repos and fake homes/executables. Cover
dirty worktree preservation, initial discovery, repeated init/install, malformed
config, path traversal/symlinks, captures, metadata/links, argv/model precedence,
failed harness runs, and no model launch for empty preflight. Build a wheel,
install it into a disposable environment, and run the complete CLI lifecycle.

Live model quality and real Hermes/OpenCode permission behavior require an opt-in
operator acceptance run, not an automatic claim based on mocked tests. Markdown
validation is necessarily a documented subset, not a general Markdown compiler.
Harness versions and profile discovery can vary; use verified official contracts
and explicit path overrides. Sync/link projection and publication policy remain
unresolved until their separate pilots.

# Local demo record

This record describes a local installation, a PTY menu walkthrough, and a noninteractive OpenCode CLI query. It is evidence for those specific paths, not a general acceptance result for Project Brain or model-generated knowledge.

## Environment

- Project Brain 0.1.0 was installed as an isolated `uv` tool. The `pb` executable resolved to `~/.local/bin/pb` and ran in a Python 3.12 environment.
- The installed runtime included Questionary 2.1.1, prompt_toolkit 3.0.53, and wcwidth. It did not include Textual or Rich.
- Local OpenCode 1.19.4 was available. Hermes was not installed, so Hermes behavior was checked only with fake executables and homes in tests.

## Checks completed

The reported verification run passed 86 unit tests, the bundled-wheel lifecycle test, Ruff, and strict mypy for production code. The tests also cover the cross-project CLI root behavior that pins `--dir` and `PWD`. The lifecycle check installs the built wheel in an isolated environment and exercises the CLI with a temporary Git repository and fake harness executables.

A real PTY walkthrough completed 67 checks using fake homes. It covered installation of both integrations, cancellation without file creation, idempotent installation, and the default menu exit. Its artifacts are in `<scratch-dir>`.

For the local OpenCode integration check, the installer targeted the physical directory `<local-config-dir>` through `OPENCODE_CONFIG_DIR`. The usual `~/.config/opencode` path is a symlink, and the old installer refused symlink targets. The operator supplied the physical path explicitly; that installer did not follow the symlink automatically. This records the behavior at the time of the demo. The installer has since been fixed to resolve selected profile roots and parent-directory links, so a normal `pb install` now works without a physical-path environment override. The current behavior does not change the demo's original test results.

The install refreshed four owned files after backing them up, then verified all 18 Project Brain-owned assets against the packaged versions. The backup manifest is `<scratch-dir>`. The user's native OpenCode JSON, providers, and global permissions were not changed. A Project Brain-owned agent asset was changed to inherit host permissions, as described below. Fresh OpenCode processes loaded the agent, skill, and command. The user's already-running TUI was not restarted. Restart OpenCode before expecting that TUI to load the updated assets.

The live query was noninteractive. `opencode run --agent ... --format json` using `example-local-provider/coding` loaded the project skill and answered questions about whether to write project knowledge and how planning differs from implementation. It cited sources and made no edits. Initial smoke calls exposed an external-tool deny in the Project Brain agent asset. That asset was corrected to inherit the host's permissions; no global host settings were changed.

The CLI's empty `pb curate inbox` preflight exited without invoking a model. This confirms the empty-inbox path only.

## Not verified

Native headless `/curate inbox` was attempted and blocked. The host asked for approval for a compound Bash operation (`pwd && git rev-parse && ls`); `opencode run` auto-rejected it and exited zero without a completed answer. Do not treat that exit code as successful curation or semantic acceptance.

The following remain unverified:

- Completion of native headless `/curate inbox`, which was blocked by the host approval prompt described above.
- End-to-end curation through either the CLI or native harness.
- Semantic accuracy of model output.
- Hermes installation or a live Hermes invocation.
- Whether the OpenCode TUI will ask for approval during every relevant workflow.

Native agent permissions inherit the active OpenCode host policy. Project Brain installation does not add an allowlist or change global runtime permissions. Restart the user's running OpenCode TUI to load the updated assets. Then an operator can try `/curate inbox`, approving only the safe, specific operation when prompted, or use the `pb` menu. This record does not recommend `--auto` or blanket permission grants.

## Run record

The helper research run exceeded its planned two-call budget and made six model calls across reruns; the final driver made one more. No further calls are planned. An initial helper ran from the toolkit checkout and inspected files read-only. It made no fixture edits. No real project was curated, and no commit, push, or deployment was performed.

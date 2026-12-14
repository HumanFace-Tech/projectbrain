# Contributing

Project Brain is a Python CLI with bundled, versioned agent instructions. Keep deterministic behavior in the CLI and semantic synthesis in the selected harness. Do not add a second custom agent runtime.

Use [OpenSpec](openspec/changes/complete-project-brain-release/proposal.md) for the active release proposal and [task stack](openspec/changes/complete-project-brain-release/tasks.md). `PLAN.md` and `TASKS.md` point to OpenSpec; do not keep a second backlog there.

## Before changing files

Read the relevant source and tests. For changes to behavior, inspect `docs/design.md` and `brainstorm.md` to understand the intended boundary and historical proposals. The design file is protected from routine edits; update implementation or public docs to reflect the current code instead.

Keep the change narrow. Do not reformat unrelated code or rewrite authoritative project documentation as a curation side effect. Do not add personal or private project knowledge to the toolkit.

## Run tests

```sh
python -m unittest discover -s tests -v
python tests/wheel_lifecycle.py
```

These checks use temporary repositories, homes, and fake harness executables. They do not validate semantic output from a real model or real OpenCode/Hermes permissions. The wheel test requires the test-only `build` package and network access to download Questionary 2.1.1 and its wheels into a temporary wheelhouse. It then installs the built wheel from that wheelhouse without network access and checks that Questionary is available while Textual and Rich are absent. If `python -m build` is unavailable, install the test-only dependency with `python -m pip install build`, then rerun `python tests/wheel_lifecycle.py`. These test tools do not add further runtime dependencies.

The test suite currently contains 134 tests. `tests/test_install_flow_e2e.py` drives the real terminal with pexpect against disposable profiles and is skipped when pexpect is unavailable. The opt-in [curator evaluation](docs/curator-evaluation.md) adds offline preparation and fake-process checks to the test suite. Its default command makes no model call. A live run uses the native harness and inherited credentials, and it still requires human review; do not use it as a test substitute or semantic acceptance claim.

Project Brain requires Questionary 2.1.1 at runtime for the inline terminal prompts. `python -m pip install .` installs the declared dependency. The module can also run from a source checkout when the package dependencies are installed. The lifecycle check uses a temporary virtual environment, fake Git repository, fake harness executables, and isolated profiles; it does not call models or touch real profiles.

No Ruff or mypy configuration is declared in `pyproject.toml`. Run either only if the project later adopts it and document the configured invocation.

## Changes to bundled assets

Assets under `projectbrain/assets/` ship inside the wheel and are copied into harness profiles by `pb install`. Treat them as versioned release snapshots. Keep references and templates aligned with the actual CLI. Do not write asset instructions that imply the harness permission policy is sandboxing or that a model response is verified truth.

Installer behavior is deliberately conservative. It creates missing files and treats byte-identical destinations as no-ops. It refuses differing existing files. Do not weaken this into overwrite behavior without an explicit design and migration path.

## Security and tests

Use temporary fake homes for install tests. Never run actual user-profile installs, model calls, or provider configuration changes without explicit operator consent. Add tests for safe paths, symlinks, existing user files, cancellation, and failure handling when those boundaries change. Tests must not depend on network access or credentials.

## Documentation

Update public docs when command behavior or safety boundaries change. Name the relevant command and its actual limits. Preserve the distinction between:

- CLI options and `.projectbrain.toml` settings.
- Native harness model/provider settings.
- Prompt guidance and enforcement by the harness/OS.
- Deterministic structural lint and semantic review.
- Proposed integrations and implemented features.

Use the [AGENTS.md contributor guide](AGENTS.md) for file ownership and local safety practices.

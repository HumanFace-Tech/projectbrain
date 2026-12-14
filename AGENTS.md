# Project Brain contributor guide

This file applies to contributions to the Project Brain toolkit repository. It describes this repository's ownership and safety practices. It is not intended to be installed into or to change a user's OpenCode or Hermes configuration.

`CLAUDE.md` is a symlink to this file. Keep contributor instructions in `AGENTS.md` and preserve that symlink.

## Project boundaries

- `projectbrain/` owns the Python CLI and deterministic behavior.
- `projectbrain/assets/` owns the versioned shared skill, templates, references, and harness adapters packaged with the distribution.
- `tests/` owns automated tests and isolated lifecycle fixtures.
- `docs/` owns public user, contributor, architecture, security, and roadmap documentation. `docs/design.md` records the initial implementation boundary; keep it unchanged unless specifically assigned.
- `brainstorm.md` preserves the initial direction and is historical input, not an implementation contract. Do not rewrite it to make it match current behavior.
- `pyproject.toml` owns package metadata and entry points. Changes to it are outside the scope of ordinary documentation-only work.

## Safety rules

- Never add real API keys, access tokens, private keys, personal conversation, or private project knowledge to source, examples, tests, documentation, or Git.
- Do not run `pb install` against a real profile without explicit operator approval. For installer checks, use `--home` with a disposable fake home and `--dry-run` first.
- Do not make paid or local model calls, run semantic curation on a real project, or change a user's provider/permission settings without explicit approval.
- Do not add automatic commits, pushes, fetches, pulls, or publication to the toolkit.
- Do not treat prompts or agent skills as an isolation boundary. Security boundaries must come from the harness, OS, container, and operator configuration.
- Preserve pre-existing worktree changes. Never reset or discard changes to get a clean test result.

## Documentation and implementation claims

Read implementation before documenting it. Keep implemented behavior, design decisions, proposals, and future work clearly separated. Avoid claiming that a successful process exit proves semantic correctness. The CLI's `lint` checks a subset of flat frontmatter and inline links; it is not a complete Markdown or YAML validator.

When documenting curation, distinguish CLI configuration from native harness configuration. `.projectbrain.toml` settings apply to CLI-launched curation. Native `/curate` and `/project-brain` use the active harness model. Harness permissions are inherited from the user's runtime and are not changed by installation.

## Local verification

Run the repository's tests from the checkout:

```sh
python -m unittest discover -s tests -v
python tests/wheel_lifecycle.py
```

The wheel lifecycle test builds a wheel, installs it into a temporary virtual environment, and runs the CLI against a temporary Git repository and fake harness executables. It uses isolated assets as needed and does not make model calls or touch real profiles. Do not describe Ruff or mypy as required checks unless repository configuration and the current environment actually provide them.

## Documentation maintenance

Use relative links for repository documentation. Check links after moving files. Keep examples runnable and mark placeholders such as `provider/model` as placeholders. User-facing docs should explain what the CLI does now, what remains manual, and which source has authority.

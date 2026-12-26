# Notes for the agent

- `projectbrain/` is the Python CLI; `projectbrain/assets/` holds the versioned bundled skill, templates, and harness adapters shipped in the package. `tests/` contains the `unittest` suite and isolated fixtures. `tools/` holds the PEX packaging script and hash-pinned lock files. Active proposals and tasks live under `openspec/`.
- The check installs the project into `.venv` and runs `.venv/bin/python -m unittest discover -s tests -v`. CI also runs `ruff check projectbrain tests` with Ruff 0.17.8. Run `.venv/bin/ruff check projectbrain tests` before finishing.
- Tests use temporary Git repositories, fake homes, and fake harness executables; they must not depend on network access, credentials, or real profiles or make model calls. `tests/wheel_lifecycle.py` is not part of CI; run it locally before a release.
- Do not rewrite `docs/design.md` or `brainstorm.md`. Keep `CLAUDE.md` as a symlink to `AGENTS.md`. Do not treat prompts or agent skills as an isolation boundary.
- Never add secrets, tokens, private keys, personal conversations, or private project knowledge. Do not add automatic commits, pushes, fetches, pulls, or publication. Do not run `pb install` against a real profile or make paid/local model calls without explicit operator approval.
- `README.md`, `CONTRIBUTING.md`, and `HANDOVER.md` document current behavior and known open work; keep any claims about them accurate and separate implemented behavior from proposals.

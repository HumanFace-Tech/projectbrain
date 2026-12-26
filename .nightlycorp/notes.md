# Notes for the agent

- The Python CLI lives in `projectbrain/`; tests live in `tests/` and use `unittest`, not pytest. `pyproject.toml` requires Python 3.11 or later and has no lock file.
- The `tests` check creates `.venv/` and installs the package plus `pexpect==4.9.0`. Run tests with `.venv/bin/python -m unittest discover -s tests -v`.
- Assets under `projectbrain/assets/` are versioned release snapshots copied into harness profiles by `pb install`; keep them aligned with CLI behavior and preserve the installer's conservative no-overwrite behavior.
- `AGENTS.md` is the contributor guide. `CLAUDE.md` is a symlink to `AGENTS.md` and must stay a symlink. `docs/design.md` is protected from routine edits, and `brainstorm.md` is historical input, not an implementation contract.
- Never add secrets, tokens, or private project knowledge. Do not run `pb install` against a real profile, make live model calls, or change provider or permission settings.
- CI also runs `ruff check projectbrain tests`; the factory check runs the offline unit suite without Ruff.
- `python tests/wheel_lifecycle.py` is a local release check, not part of CI; it needs the `build` package and downloads Questionary 2.1.1 into a temporary wheelhouse, so the factory check leaves it out.

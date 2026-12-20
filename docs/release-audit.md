# Release audit (task 7.4)

Status: offline audit of the exact hash-locked wheels, done 2026-12-20. It does not build or smoke the PEX artifact.

## Exact wheels

All nine wheel files were downloaded from public PyPI into a project-local virtualenv (`.venv-lock/wheels`, ignored by Git) with `pip download --require-hashes --only-binary=:all: -r tools/build-requirements.lock -r tools/runtime-requirements.lock`, and each file's SHA-256 was recomputed and compared with its lock entry. All nine match.

| Wheel | Lock | SHA-256 | License (wheel metadata) | License files in wheel |
| --- | --- | --- | --- | --- |
| build 1.2.2.post1 | build | `1d61c088...fc5b5` | MIT | LICENSE |
| packaging 24.2 | build | `09abb1bc...a759` | Apache-2.0 OR BSD-2-Clause | LICENSE, LICENSE.APACHE, LICENSE.BSD |
| pex 2.108.1 | build | `2e8f8536...f4ab` | ISC (MIT in LICENSE) | LICENSE, LICENSE.APACHE, LICENSE.BSD, LICENSE.txt |
| pyproject_hooks 1.2.0 | build | `9e5c6bfa...1913` | MIT | LICENSE |
| setuptools 75.6.0 | build | `ce74b49e...aaf7d` | MIT | LICENSE, LICENSE.APACHE, LICENSE.BSD, LICENSE.txt |
| wheel 0.45.1 | build | `708e7481...7248` | MIT | LICENSE, LICENSE.APACHE, LICENSE.BSD, LICENSE.txt |
| prompt_toolkit 3.0.51 | runtime | `52742911...7b07` | BSD-3-Clause | LICENSE, AUTHORS.rst |
| questionary 2.1.1 | runtime | `a51af13f...4a59` | MIT | LICENSE, NOTICE |
| wcwidth 0.2.13 | runtime | `3da69048...f6859` | MIT | LICENSE |

## Notice findings

- Runtime wheels (embedded in the PEX artifact): prompt_toolkit (BSD-3-Clause), questionary (MIT, ships a NOTICE), wcwidth (MIT). Each ships its LICENSE (and questionary a NOTICE) inside the wheel; the runtime dependencies carry no copyleft and no additional attribution file outside the wheel.
- Build-only wheels (used to build, not embedded): MIT (build, setuptools, wheel, pyproject_hooks), Apache-2.0 OR BSD-2-Clause (packaging), ISC/MIT (pex). They ship LICENSE files in the wheels; no obligation beyond the license text they already carry.
- Project Brain itself: LICENSE in the repository root. Bundled assets under `projectbrain/assets` are part of this repository and covered by that license.

## What remains unverified

- The PEX artifact was not built or smoked: `tools/build_pex.py` refuses any interpreter other than CPython 3.11, and this host has only CPython 3.12 and 3.14. The pex pin is the CPython <= 3.11 wheel.
- Whether the built artifact contains private data was not checked against a built artifact; the repository tracks no private data and `.projectbrain-private/` is ignored.
- The packed license texts were not copied into the artifact or an accompanying notice file; only the wheel contents were inspected.

## Release inputs and docs

- Tracked inputs: 229 tracked files; no tracked path under `.projectbrain-private/`, no `secrets`/`.env`/`auth.json` path, and a scan of tracked files for common key patterns (`sk-...`, `AKIA...`, `BEGIN ... PRIVATE KEY`) found nothing.
- Docs checked against the current tree: support matrix and no-pip limits in [packaging](packaging.md), setup in [getting-started](getting-started.md), privacy and retention in [security](security.md), migration and known gaps in [roadmap](roadmap.md) and the OpenSpec tasks. Documentation-only claims rest on the tests listed in the tasks files, not on a built PEX artifact.

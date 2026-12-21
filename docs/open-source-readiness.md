# Open-source readiness

The public source at `029d328` is available under the MIT license. This check
covers the tracked files and commits reachable from public `main`, not ignored
files, local backups, or every GitHub setting.

| Check | Result | Evidence or next step |
| --- | --- | --- |
| License | Pass | The repository includes the [MIT license](../LICENSE). A fresh install from `029d328` also contained that license in the installed distribution. This check does not cover notices in a built PEX. |
| Contributing | Pass | [Contributing guide](../CONTRIBUTING.md) explains how to propose and test changes. [AGENTS.md](../AGENTS.md) gives the repository's safety rules. |
| Hard-coded private values | Needs follow-up | `git grep -lIiE` scanned the tip and all 112 commits from `git rev-list main` for hosts, IPs, usernames, credential patterns and private paths. The previous gateway and machine paths did not match; no real key was confirmed. Public URLs, loopback endpoints, and synthetic test values are expected. The audit still found a maintainer handle in prose and reachable history. This change generalizes it in user-facing docs, but does not rewrite published history or edit the release task log. Git attribution is separate from application settings. |
| CI | Missing | No tracked GitHub Actions workflow. The [local contributor checks](../CONTRIBUTING.md#run-tests) are not a hosted CI run. A CI workflow is outside this CLI and docs change. |
| Version | Pass | [Package metadata](../pyproject.toml) and the installed `pb --version` both report `0.1.0`. No version tag or package publication was verified. |
| Install from a clean environment | Pass on Linux | A new public checkout, disposable home, and Python 3.14.4 virtual environment installed with `python -m pip install .`. See the [hands-on test](hands-on-test.md). This does not verify other platforms or Python versions. |
| Issue templates | Missing | No tracked GitHub issue templates. If added, ask for the version, command, expected result and redacted output. Do not ask for raw captures, keys or profile files. Templates are outside this CLI and docs change. |

`git ls-files` and `git log main -- BLOCKERS.md .projectbrain-private/`
found no tracked blocker file or private inbox storage in the scanned history.

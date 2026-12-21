# Open-source readiness

The public source at `029d328` is available under the MIT license. This check
covers the tracked files and commits reachable from public `main`, not ignored
files, local backups, or every GitHub setting.

| Check | Result | Evidence or next step |
| --- | --- | --- |
| License | Pass | The repository includes the [MIT license](../LICENSE). A fresh install from `029d328` also contained that license in the installed distribution. This check does not cover notices in a built PEX. |
| Contributing | Pass | [Contributing guide](../CONTRIBUTING.md) explains how to propose and test changes. [AGENTS.md](../AGENTS.md) gives the repository's safety rules. |
| History cleanup | Done | The public history was rewritten to remove the private gateway and machine-specific paths. `git grep -lIiE` scanned the published tip and all 112 reachable commits for hosts, IPs, usernames, keys and private paths. The redacted values did not match and no real key was confirmed. Public URLs, loopback addresses, synthetic test values, and historical maintainer references remain. This was a pattern audit, not a guarantee. |
| CI | Added | The [GitHub Actions workflow](../.github/workflows/ci.yml) runs tests and Ruff on pushes and pull requests with Python 3.11 through 3.15 on Linux. No hosted run has been verified. |
| Version | Pass | [Package metadata](../pyproject.toml) and the installed `pb --version` both report `0.1.0`. See the [changelog](../CHANGELOG.md) for unreleased changes. No version tag or package publication was verified. |
| Install from a clean environment | Pass on Linux | A new public checkout, disposable home, and Python 3.14.4 virtual environment installed with `python -m pip install .`. See the [hands-on test](hands-on-test.md). This does not verify other platforms or Python versions. |
| Issue templates | Done | [`bug_report.yml`](../.github/ISSUE_TEMPLATE/bug_report.yml), [`feature_request.yml`](../.github/ISSUE_TEMPLATE/feature_request.yml), and [`curation_question.yml`](../.github/ISSUE_TEMPLATE/curation_question.yml) provide the forms. [`config.yml`](../.github/ISSUE_TEMPLATE/config.yml) disables blank issues and links to setup help. [`pull_request_template.md`](../.github/pull_request_template.md) asks for commands, tests, and a privacy check. |

`git ls-files` and `git log main -- BLOCKERS.md .projectbrain-private/`
found no tracked blocker file or private inbox storage in the scanned history.

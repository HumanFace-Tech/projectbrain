# Handover

## State

- Release: 27/30 tasks complete. Tasks 6.4 and 6.5 are deferred beyond v1; 7.4 remains open.
- Sensitivity gate: 4/8 tasks complete. Private intake, exact-wording review, approved publication and bounded sensitivity lint exist. The gate does not yet cover legacy receipt admission or native harness invocation.
- Claude harness: 8/12 tasks complete. Actual model/destination binding and guarded Claude dispatch remain unavailable.
- Last implementation commit: `5ab6f59`. The handover commit follows it.
- Next open tasks in order: sensitivity gate 1.1, 1.2 and 3.3. Follow with the gate integration task, release 7.4 and the open Claude harness tasks.
- V1 uses manual `pb curate inbox`; automated admission and worker dispatch are deferred.

## Processes

No Project Brain service, timer or scheduled job was started for this work. Stop: no command is needed. Resume from the checkout with `git status --short` and `openspec list --json`; continue the first open task only after reading its change artifacts.

## Data to move

- `.projectbrain-private/`: absent in this checkout; size 0. If present in another checkout, transfer it only through an operator-approved private channel, not Git.
- `BLOCKERS.md`: ignored and untracked, 32 KiB. It contains private operational details; preserve it separately through an operator-approved private channel. Never commit it.
- The exact locked wheelhouse is not in Git: only 1 of 9 locked wheels was found locally. Preserve any separately obtained exact wheels and verify their hashes against the lock files; other wheels are not substitutes.
- Rebuildable ignored output: `build/` 212 KiB, `projectbrain.egg-info/` 28 KiB, `.mypy_cache/` 13 MiB, `.ruff_cache/` 236 KiB, `.playwright-mcp/` 20 KiB, `.coverage` 52 KiB, `projectbrain/__pycache__/` 1.5 MiB and `tests/__pycache__/` 2.5 MiB. Two ignored wheels total approximately 80 KiB; they are not proof of the locked-wheel set.
- No application database was identified.

## Linux setup

Requirements are Git and Python 3.11 or newer. From a checkout, use an isolated virtual environment and `python -m pip install .`; this installs the `pb` entry point. Runtime dependencies are declared in `pyproject.toml`. Docker and DDEV are not required for this Python CLI. Node and OpenSpec are needed only for OpenSpec validation; Ruff is needed for the recorded lint checks.

For offline wheel lifecycle verification, provide a local wheelhouse containing the needed build and runtime wheels and run `PIP_NO_INDEX=1 PIP_FIND_LINKS=<wheelhouse> python tests/wheel_lifecycle.py`. The locked PEX build has narrower Linux x86_64/CPython 3.11 support; see `docs/packaging.md`. No release artifact or notice audit is complete without the exact locked wheels.

No fixed model endpoint or port is required by this repository. No model call is authorized by this handover. Tools used for this work include Python, Git, Ruff, OpenSpec, Node, pip, and standard shell utilities. Docker and DDEV were not used.

## Smoke test

In an isolated virtual environment and disposable checkout, with dependencies already installed:

```sh
python -m projectbrain --version
python -m unittest discover -s tests -p 'test_capture_lock.py' -v
python -m unittest discover -s tests -p 'test_sensitivity_lint.py' -v
openspec validate --all --strict
```

These are offline checks; they do not prove semantic privacy, live harness behavior, or release-artifact reproducibility. Do not install into a real profile or call a model without separate approval.

## Blockers and defaults

- Sensitivity and legacy admission: exact-version human approval conflicts with unchanged legacy zero-step eligibility. Default: keep universal gate unclaimed and hold uncertain material for human review.
- Exact locked wheels and third-party notice audit: 8 of 9 exact wheels were not found locally. Default: leave 7.4 open.
- Claude actual model/destination and runtime boundary: default refuse dispatch; keep 2.2 and 2.3 open.
- Background worker execution and route verification: deferred beyond v1; do not enable dispatch.

## Gotchas

- The sensitivity checks are bounded heuristics, not proof of anonymity. Human review remains necessary; native harness invocation bypasses CLI guards.
- Approved publication checks structural lint on the existing repository, not the prospective candidate page. Review the resulting page and run `pb lint` afterward.
- Private ignore rules and modes are not isolation against same-user processes.
- `.projectbrain.lock` may remain after an unclean termination. Inspect the owner and confirm it is stale before any manual removal; never remove a live lock automatically.
- The wheel lifecycle uses disposable homes and repositories, not real profiles. A passing process exit or lint does not prove semantic correctness.
- Do not push, publish, deploy, invoke models or access production without separate approval.

# Curator evaluation

`tests/curator_e2e.py` is an opt-in check of model-assisted curation against two small synthetic projects. It uses the normal Project Brain CLI and native OpenCode or Hermes process. It does not use a second agent runtime, a semantic judge, or real project data.

The default run prepares private workspaces and a JSON report. It does not launch a model or probe a harness. The automated checks and keyword signals help inspect output; only a human can judge whether the synthesis is useful and faithful to the evidence.

## Scenarios

Each scenario starts from three synthetic input files. Preparation adds `.projectbrain.toml`, the knowledge index and schemas, and the fresh Git repository. The writing scenario also gets a generated inbox capture from its approved conversation summary. Preparation does not create a curation log.

| Scenario | Three input files | Curation task |
| --- | --- | --- |
| `writing` | `README.md`, `knowledge/editorial-plan.md`, and `approved-session.txt` | Reconcile a captured conversation into the existing human page. Preserve the human-authored audience line, summarize a weekly English newsletter planned for Sunday, and do not claim that publishing automation exists. |
| `contradiction` | `README.md`, `docs/decisions.md` with bundled ADR-001, and `src/auth.py` | Curate initial knowledge that distinguishes the accepted local-validation decision from code that delegates a remote-validation request to an injected transport. The default transport raises before network I/O, so delegation does not prove a real HTTP request occurred. Cite the ADR heading and implementation, and leave the conflict unresolved without inventing a rationale. |

Expectations and the human rubric live in `tests/curator_e2e.py`, not in the synthetic workspaces. The runner checks source preservation, canonical Markdown, lint, provenance links, and scenario-specific lexical signals. It checks that canonical pages are reachable from the knowledge index through links among knowledge Markdown files; it does not require every page to be linked directly from the index. It does not award semantic correctness. Keyword matches can miss paraphrases and accept keyword stuffing.

## Prepare offline

Run from the repository checkout in a Python environment where Project Brain is installed:

```sh
python tests/curator_e2e.py
```

To prepare only one workspace, use `--scenario writing` or `--scenario contradiction`. The default scenario is `writing`. Use `--scenario all` to prepare both; this still makes no harness or model calls.

The runner creates a new mode-0700 directory named `pb-curator-*` and a fresh Git repository for each run. It never adopts or overwrites an existing workspace. It retains the workspace and `report.json` (mode 0600) for review. Raw subprocess output is discarded.

The verified offline run prepared both scenarios at `<scratch-dir>`. Its `report.json` records `not_run` and zero invocations, so it verifies preparation only. The driver also passed 112 unit tests (86 existing tests and 26 evaluation tests), the wheel lifecycle test, Ruff checks for `projectbrain` and `tests`, and strict mypy for production code. Run these checks from the project test environment with the package dependencies installed. A bare Python environment without runtime dependencies such as Questionary cannot run the full suite. These results do not include a live model evaluation or semantic assessment.

## Verify the protocol with fakes

`tests/test_curator_e2e.py` checks the protocol states below without a harness, model or profile call. It uses the real preparation, command construction and report code with fake processes.

| State | What the fake check proves |
| --- | --- |
| Approval | A missing `--run`, harness or model, an invalid model ID, or a budget below the selected scenario count is rejected with exit code 2 before any workspace, directory or process exists. |
| Budget | `--call-budget` is a total cap across the selected scenarios. A scenario without a slot is reported as `call_budget_exhausted` and is never launched. A failed or cancelled launch still consumes its slot, and nothing is retried. |
| Cancellation | `SIGINT`, `SIGTERM` and `SIGHUP` stop the run, kill the whole child process group and reap it. The report is still written. |
| Privacy | No report status carries credentials, captured content or exception text. |
| Report states | `not_run`, `blocked`, `failed` and `checks_passed_review_required` are each reachable, the saved `report.json` stays mode 0600, and the exit code matches the report status. |

These checks prove protocol mechanics, not curator quality. The live acceptance run for this protocol is **not run**: no operator approval for a live model call is recorded for it, so it stays unverified rather than approximated by fakes.

The offline evidence for this state is `python -m unittest discover -s tests -p 'test_curator_e2e.py' -v` (33 tests), `python -m unittest discover -s tests -v` (375 tests in the same tree), `ruff check projectbrain tests` and `git diff --check`. No harness, model, profile or network call is part of them.

## Run one or both live scenarios

Only run this when the operator is ready to make a model call through a trusted endpoint and an already configured native harness. Review `tests/fixtures/curator/writing/` first; each live invocation creates a new workspace and cannot reuse a prepared one. Then choose the model. An existing OpenCode profile can supply its configured credentials; no new key is needed if that profile already has access. If the testing tool supplies credentials through the native provider environment instead, configure them there. Never paste credentials into CLI arguments, chat, Git, or configuration templates.

For the recommended first live run, invoke only the writing scenario:

```sh
python tests/curator_e2e.py --run --harness opencode --model provider/model --call-budget 1 --scenario writing --timeout 180
```

Replace `provider/model` with the exact model ID. It is a placeholder, not a key. The command needs the OpenCode executable on `PATH`; native credentials and provider settings must already be available to that process. For Hermes, use `--harness hermes` and a model ID accepted by the installed Hermes setup.

After reviewing the writing report and Markdown, the operator can choose to run both scenarios in a later invocation:

```sh
python tests/curator_e2e.py --run --harness opencode --model provider/model --call-budget 2 --scenario all --timeout 180
```

`--call-budget 2` caps this runner at two curation invocations total, one per scenario. It is not a provider API-turn, token, or cost cap. The 180-second timeout applies separately to each invocation. The runner does not retry. It passes the native harness environment through, apart from removing ambient `GIT_*` variables.

The live runner needs a Python environment with the project installed and the native harness available separately on `PATH`. From a checkout, a disposable virtual environment can be prepared with:

```sh
python -m venv .venv
. .venv/bin/activate
python -m pip install -e .
python tests/curator_e2e.py
```

This installs the CLI and its runtime dependencies into the Python environment; it does not install OpenCode or Hermes. Confirm the intended harness executable and credential context separately before adding `--run`.

## Read the report

The runner returns these scenario statuses:

| Status | Meaning |
| --- | --- |
| `not_run` | Workspace was prepared, but `--run` was not supplied. |
| `blocked` | Launch, preparation, or another bounded execution step could not proceed. A generic nonzero harness exit is also `blocked`; because raw logs are discarded, the runner cannot identify its cause. |
| `failed` | Execution timed out or the output failed a preservation, structural, or lexical check. |
| `checks_passed_review_required` | The process completed and all implemented checks passed. A person still needs to inspect the actual Markdown against the rubric. |

A blocked scenario carries an `error` key with one fixed value: `call_budget_exhausted`, `operator_cancelled` or `preparation_or_execution_failed`. The report itself adds `operator_cancelled` when the operator stopped the run, and `report_write_failed` when the report could not be written. These values describe the protocol state only; they never contain subprocess output, exception text or credentials.

After the writing-only run, open the report and the actual Markdown in its workspace. Compare every claim with the fixtures. Check that the newsletter cadence remains a plan, not implemented automation; that the human-authored audience line and capture meaning remain intact; and that citations point to supporting evidence. Check for duplicate pages and index reachability, readable synthesis, unsupported claims, and keyword stuffing. For a later contradiction run, verify the distinction between the accepted local-validation ADR and the code's injected remote-validation transport, without claiming that a real network request happened. A zero exit code or clean lint does not prove semantic quality.

Reports do not contain subprocess logs or exception text. Generic failures may leave the cause unknown. Workspaces are retained and are not sandboxes; model-created edits are not automatically cleaned up.

## Safety and evidence limits

The script passes credentials and native permissions through from its parent environment. It does not accept keys as arguments, install or modify profiles, inspect provider configuration, or grant permissions. Do not use `--auto` or silently widen host permissions to make a headless run succeed. If approval is needed, the operator must separately review the required operations and authorize a narrowly scoped test environment; the runner does not configure that environment. The prior native headless OpenCode `/curate inbox` attempt was auto-rejected after a host approval request; see [local demo](local-demo.md) and [BLOCKERS.md](../BLOCKERS.md). The evaluation runner does not resolve that permission boundary.

The recorded baseline has Project Brain available through its local `uv` installation and OpenCode assets discovered; Hermes was not installed. Host permissions remain operator-owned. A previous headless OpenCode curation attempt was rejected after a host approval request. This evaluation does not widen permissions or bypass that approval; see [local demo](local-demo.md) and [BLOCKERS.md](../BLOCKERS.md). No live evaluation has been run for this feature. Fake-process unit tests verify runner behavior, not curator quality.

For the first live check, start `pb` and use the inline menu. Restart OpenCode if it has not been restarted since its Project Brain assets were installed. Review `tests/fixtures/curator/writing/`, choose a model on a trusted endpoint, and use credentials already available to the configured OpenCode profile or testing environment. When ready, run only the writing scenario with the command above. Inspect the resulting report and actual Markdown against the rubric before considering the contradiction scenario or a broader run.

This feature adds no runtime service, background worker, or synchronization behavior.

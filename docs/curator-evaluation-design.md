# Curator evaluation boundary

The existing tests prove deterministic CLI behavior, not the quality of generated
knowledge. Add a small, opt-in end-to-end evaluation rather than another curator
runtime or a mandatory LLM judge.

## Scenarios

Each scenario uses three small synthetic input files, plus normal generated
Project Brain control files. Keep the expected outcomes outside the curator's
input so the run cannot simply copy an answer key.

- **Writing project:** no implementation code. A README, a human-authored knowledge
  page, and an approved conversation summary establish an editorial plan. Capture
  the summary into the inbox, reconcile it, preserve the human statement, and
  represent the plan as a decision rather than invented implemented behavior.
- **Contradictory project:** a README, bundled ADR, and tiny implementation disagree
  about local versus remote validation. Curate initial knowledge, preserve original
  sources byte-for-byte, cite the ADR heading and implementation, and flag the
  contradiction rather than inventing an architectural justification.

## Runner shape

```text
prepare_scenario(name, destination) -> workspace + source hashes
  create a NEW private evaluation directory and disposable Git repository;
  initialize through the real toolkit; prepare an approved capture when applicable
evaluate_outputs(workspace, expectations) -> mechanical checks + human rubric
  inspect actual Markdown, lint, source hashes, navigation, and expected facts;
  lexical signals are heuristics, not a semantic correctness verdict
run(argv) -> report + process exit code
  default: prepare and preview only, no model or harness process;
  explicit --run + harness + model: one bounded live invocation per scenario;
  inherited harness credentials only, no keys in arguments/files/reports;
  no auto-approval flags, permissions/config/profile changes, or silent retries
```

Use the existing CLI/harness curation path, not a fake writer, for the opt-in live
run. Offline tests exercise preparation, gating, failure, timeout, and result
checks with fake subprocesses; label that evidence separately. Bound the entire
process tree on timeout and enforce a total call budget, not a per-retry budget.
Retain the workspace and a JSON report for a testing tool and human reviewer.
Avoid recording raw harness output or environment values that may contain secrets.

The report distinguishes not-run, blocked execution, failed checks, and checks
passed pending human review. Process exit zero or a clean structural lint is not
proof of useful knowledge. Include a rubric for factual accuracy, intent versus
implementation, provenance, preservation, duplicate avoidance, and readability.

No live models run in normal unittest discovery. No real projects or live profiles
are modified by evaluation preparation. A disposable directory is not a sandbox;
execution isolation remains the operator's responsibility. A host permission denial
must be reported, not bypassed. Existing local credentials can be used only when
the operator explicitly requests the live test.

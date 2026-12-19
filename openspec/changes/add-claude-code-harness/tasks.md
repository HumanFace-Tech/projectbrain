# Tasks

## 1. Claude native installation

- [x] 1.1 Add Claude skill and subagent assets; verify their packaging and frontmatter with asset contract tests. Evidence: 20 asset tests and wheel lifecycle pass; no live Claude invocation.
- [x] 1.2 Install those assets to the selected Claude configuration directory; verify dry-run, fake-home install, idempotency, symlinks, conflicts, and existing harness compatibility. Evidence: staged-snapshot installer, CLI and asset suites (100 tests) and Ruff pass.
- [x] 1.3 Add explicit backed-up migration for conflicting Claude assets; verify approval, backup integrity, failure recovery, and unrelated-file preservation in disposable profiles. Document preview and manual restoration. Evidence: staged-snapshot suites (131 tests) and Ruff pass.
- [x] 1.4 Review installer and migration security as one feature and rerun affected tests. Verdict: approve after fixes; a failed early manifest snapshot can leave an empty temporary file in an incomplete backup, without changing targets.

## 2. Unattended Claude execution

- [x] 2.1 Verify documented Claude headless flags and safety limitations without a model call; test fake executable behavior and record any capabilities that cannot be established offline. Evidence: six synthetic probe tests and `docs/claude-headless-verification.md`; real enforcement remains unverified.
- [ ] 2.2 Implement checked standing policy for model and actual destination authorization; verify missing, malformed, mismatched and changed policy fail before dispatch without interaction.
- [ ] 2.3 Add Claude dispatch with strict allowlist, isolated configuration and existing guard, lock, manifest, post-lint and run history; verify fake harness invocation and all refusal and cleanup paths. If actual endpoint or capability cannot be established, leave dispatch unavailable.
- [x] 2.4 Update selection validation, CLI and wizard for Claude without changing OpenCode or Hermes behavior; verify configuration precedence and unknown-harness rejection. Evidence: staged-snapshot suites (209 tests), Ruff and targeted review; Claude dispatch remains refused.
- [x] 2.5 Document native and CLI boundaries, policy, environment credentials, support and limitations; verify examples without model calls. Evidence: `docs/integrations.md`, headless verification record and selection tests; the requested-binding policy preflight does not authorize Claude dispatch.
- [ ] 2.6 Review consent, permissions and execution as one feature and rerun affected tests.

## 3. Generic explainer

- [x] 3.1 Add generic SVG diagrams and README image links for the flow and native versus CLI-driven execution; verify accessibility, legibility and claims against implemented behavior. Evidence: XML and staged-link checks; visual review at 896px and 343px.

## 4. Integration

- [ ] 4.1 Run applicable offline tests, wheel lifecycle, lint, diff checks and strict OpenSpec validation against the exact release snapshot; record remaining unverified behavior.

## Execution and handoff

- Exact committed snapshot `3e128d3` (tree `dcf14665dcc31a82215a37772cc87ac83c75dc53`)
  passed 1,723 offline tests with 7 skips, Ruff, both strict change validations,
  diff checks and offline wheel lifecycle. Six skipped permission tests passed
  separately as a non-root user; the offline README install test remained
  skipped because the local wheelhouse lacked `wheel`. This is not a gate for
  later documentation changes or the final release snapshot; 4.1 remains open.
  Actual Claude model/destination binding, guarded execution and real-runtime
  enforcement remain unverified; dispatch is unavailable.
- Offline policy refusals and the consent/permissions review were rerun with
  136 affected tests. The review found and fixed rejection of project paths
  containing spaces and unsafe fallback when required filesystem capabilities
  are unavailable. This is partial evidence for 2.2 and 2.6; actual
  model/destination binding and guarded Claude execution remain unverified.
- A disposable snapshot of `d496f89` plus the four policy-fix files passed
  1,723 tests with 18 skips, Ruff, both strict change validations, and offline
  wheel lifecycle. The handoff update itself was not in that snapshot.
- The committed snapshot at `02ccdc3` passed 1,715 offline tests with 18 skips, Ruff, offline wheel lifecycle and strict OpenSpec validation in a disposable checkout with an identical tree and synthetic Git baseline. This does not verify actual Claude routing or complete the integration gate.
- Tasks 2.2–2.3 remain blocked: a written policy and fake executable do not establish that the actual Claude request uses the approved endpoint and model. The required runtime/egress decision is recorded in `BLOCKERS.md`; no production Claude dispatch is enabled.
- Claude `--run --yes` can check an explicitly requested policy binding offline,
  including policy revalidation, but a match still refuses dispatch. This does
  not establish the actual runtime model or destination; task 2.2 remains open.
  Preserve the unrelated release work. No real-profile installation or live
  model call was made.

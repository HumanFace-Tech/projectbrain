# Live pipeline rounds

Synthetic repositories and a disposable profile only. Model per round is recorded. No real profile data.

## Round 1 (2026-12-20) - blocked by harness flags

- Repo: synthetic README plus .projectbrain.toml; disposable HOME/XDG with a copied OpenCode config.
- Command: `pb curate initial --harness opencode --model opencode-go/deepseek-v4.1-flash --run --yes`.
- Result: exit 1, no edits. Harness error: `Unrecognized flag: --dir in command opencode run`.
- Analysis: `curation_plan` builds `opencode run --dir <root> --model ...`; the installed OpenCode build (`opencode --version`: opencode v2.4.2) rejects `--dir`. This is a pipeline/harness compatibility defect independent of model quality; fix the argv (or document and select the compatible binary) before the next live round.
- Not yet tried: `opencode-go/deepseek-v4.1-flash-fast`, any variant suffix, or a different installed opencode binary.

## Round 2 (2026-12-20) - argv fixed; disposable profile lacks the Go plan

- Change: `curation_plan` no longer passes `--dir` to `opencode run` (the CLI runs it with `cwd=root`; installed opencode v2.4.2 rejects the flag). Tests updated (`test_projectbrain.py`, `test_curation_fake_lifecycle.py`); 67 + 4 pass, Ruff clean.
- Run: `pb curate initial --harness opencode --model opencode-go/deepseek-v4.1-flash --run --yes` on the synthetic repo with disposable HOME/XDG (copied config + auth).
- Result: exit 1, no edits. Harness error: `Model unavailable: opencode-go/deepseek-v4.1-flash`.
- Analysis: `opencode models` lists the `opencode-go/*` DeepSeek models in the real environment but lists none under the disposable profile, even with the copied config and auth.json/account.json. The Go plan entitlement is not carried by those files alone (or comes from account state tied to the real data dir). Copying the whole 13 GB data dir is not acceptable for a disposable profile.
- Next: find the minimal disposable-profile state that carries the Go plan (e.g. `opencode auth` login with a throwaway profile, or an env/key documented for the Go plan), or run the Claude Haiku side and Qwen4 as fallback meanwhile. No prompt or output-quality round has happened yet.

## Round 3 (2026-12-20) - local Qwen4 fallback via Claude dispatch

- Model: `example-local-model` through `pb curate initial --harness claude` (Claude Code 2.1.353, loopback policy route, `local-http` policy), upstream reported `Qwen4-35B-A3B`.
- Repo: synthetic README with one architecture note and one decision; disposable HOME.
- Result: exit 0, post-run lint passed, zero files changed. The model returned a no-change result for a one-file repo.
- Analysis: the pipeline runs end to end with the fallback model, but the dispatch does not surface the model's result summary, so this round cannot be assessed for fact-splitting quality. Gap for the next round: surface a bounded, content-free-safe summary of the model's report, and use a richer synthetic input (multiple documents plus pending receipts) so a no-change result is not a valid answer.

## Round 4 (2026-12-20) - inbox mode, report surfaced, Qwen4 via Claude dispatch

- Change: `claude_dispatch` now returns a bounded, whitespace-collapsed model report (800 chars) and `pb curate` prints it after the run; tests and Ruff pass.
- Input: synthetic repo with README, `docs/architecture.md`, `docs/operations.md` and two `pb capture` receipts; mode `inbox` (2 pending receipts).
- Model: `example-local-model` via `pb curate inbox --harness claude` (upstream reported `Qwen4-35B-A3B`).
- Result: exit 0, post-lint passed, no knowledge page written. The report says both receipts are "already represented" by the docs and would be acknowledged. The two captures were short paraphrases of doc sentences, so "already represented" is defensible, but the run is not a real fact-splitting test: the captures carried no new facts and the docs already stated them.
- Analysis: (1) the captures must carry facts the docs do not already state, otherwise the model correctly concludes "already represented"; (2) the report shows the model reasoning about acknowledgment, which the prompt says is manual, and it did not write anything although the prompt asks for a reviewable diff; (3) no page was created because the docs already covered every fact, which is the wanted behaviour in principle. Next round: captures with novel, non-sensitive facts (and a doc with an outdated claim) to see whether the model writes a new page and how it splits facts.

## Round 5 (2026-12-20) - novel captures and an outdated doc, inbox mode, Qwen4

- Input: synthetic repo where `README.md` claims facts live in a SQLite database and `docs/architecture.md` describes JSON-line output; two `pb capture` receipts carry facts the docs do not state (SQLite was replaced by append-only JSON lines; the nightly job retries the parser three times).
- Command: `pb curate inbox --harness claude --model example-local-model ... --run --yes`, disposable HOME, policy in /tmp.
- Result: exit 0, upstream `Qwen4-35B-A3B`, post-run lint passed, **no edits**: both captures stayed pending and no knowledge page was written. The model report (bounded excerpt) shows it read the manifest, the workflow and the docs, searched for the claims, and concluded the captures stay pending.
- Analysis: across rounds 3-5 the model never wrote a page in `initial` or `inbox` mode; the pipeline (`curate_plan` prompt, manifest, post-lint) runs, but the prompt does not push the model to write a reviewable diff (it says "A no-change result is valid"), and it says acknowledgments are manual, so the model's easiest compliant outcome is to report and change nothing. The full report text was not analysed further (context ran out). Next: make the curation prompt require either a written page or a concrete refusal reason per capture (inside `curation.py` prompt text only), then rerun this exact input.

## Round 6 (2026-12-20) - per-capture rule added to the curation prompt, Qwen4

- Change (prompt text in `projectbrain/curation.py` only): every manifest input must get either a written/updated knowledge page with cited evidence, or a named refusal reason in the report ("already-represented with the citing path", "out-of-scope", "sensitive"); no change is valid only when every input carries a named reason.
- Command: same synthetic repo as round 5 (SQLite-claiming README, two novel captures), `pb curate inbox --harness claude --model example-local-model ... --run --yes`, disposable HOME. Model: upstream `Qwen4-35B-A3B`.
- Result: exit 0, post-lint clean, still no knowledge page. The bounded report excerpt says both captures remain pending and the only change was an appended curation-log addendum. Named per-capture reasons could not be confirmed: the printed report is capped at 800 characters, so the tail with the per-capture outcomes was cut.
- Analysis: the existing Claude report cap hides the very evidence the round asks for; also the model still chooses "leave pending + log" over writing a page. Next fix inside the existing modules: let the report cap split per input (or raise the cap for the printed report only) and print the per-capture outcome table; the round is not yet meeting the "page or named reason per capture" done criterion.

## Round 7 (2026-12-20) - report cap raised to 6000; per-capture named reasons printed, Qwen4

- Change: `claude_dispatch` report cap raised from 800 to 6000 characters (printed report and manifest field), so the per-capture outcome table survives.
- Command: same synthetic repo/inbox input as rounds 5-6, `pb curate inbox --harness claude --model example-local-model ... --run --yes`, disposable HOME. Upstream `Qwen4-35B-A3B`, exit 0, post-lint clean.
- Result: no page written, but each capture now carries a named reason in the printed report: `capture-52702d9b` = **Unresolved: contradiction** (README still says SQLite; no source/ADR to resolve the claim); `capture-c50b3f5e` = **Unresolved: unverified** (no nightly-job config or retry code in the repo). Both left pending, citations kept in `knowledge/curation-log.md`, lint 0 issues.
- Assessment against the done criterion: round 7 passes the "page or named refusal reason per capture" rule (1 of 3 consecutive rounds). The refusals are reasonable for this input: the synthetic repo has no code to confirm either claim.

## Round 8 (2026-12-20) - same input, no code change, Qwen4

- Command: identical to round 7 (`pb curate inbox --harness claude --model example-local-model ... --run --yes`, same synthetic repo and disposable HOME). Upstream `Qwen4-35B-A3B`, exit 0, post-lint clean.
- Result: no page; the printed per-capture table is complete: `capture-52702d9b` = **unresolved: contradiction** (README still says SQLite; no source/ADR), `capture-c50b3f5e` = **unresolved: unverified** (no nightly job, scheduler config or retry logic in the repo); both "not eligible for acknowledgment" and left pending; curator-log already holds the citations, no new log entry (model judged the evidence byte-identical to prior entries and said a no-change result is valid when evidence is unchanged — a reasonable reading, though round 6's prompt wording was meant to require a named reason, which it gave).
- Assessment: round 8 passes the rule (named refusal reason per capture) -> 2 of 3 consecutive rounds. No code or prompt change this round.

## Mock run (2026-12-20 21:30 Direction) - synthetic example files and a test case into the inbox, Qwen4

- Input: fresh synthetic repo (README + `docs/architecture.md` stating facts are append-only JSON lines), two `pb capture` receipts: an example fact already stated in the architecture doc (`capture-d1c5a564`) and a test-case fact with no source in the repo (`capture-0a8d0e37`). Command: `pb curate inbox --harness claude --model example-local-model ... --run --yes`, disposable HOME, upstream `Qwen4-35B-A3B`, exit 0, post-lint clean.
- Result: only `knowledge/curation-log.md` changed; no knowledge page written; both captures stay `status: pending` in the inbox (not archived or acknowledged).
- Pass/fail per capture:
  - `capture-d1c5a564` - **fail**. Model said "verified already-represented, acknowledged processed", but the capture frontmatter is untouched and the fact sits only in `docs/architecture.md`, not on a knowledge shelf. The curator neither writes a page nor acknowledges/archives.
  - `capture-0a8d0e37` - **fail**. Named reason "unresolved, left pending" (no truncation handling or exit-code behavior exists in the repo); left pending, not archived.
- Findings: inside the existing pipeline the inbox is never emptied or archived by `pb curate` (acknowledgment/archive are manual journal transitions) and the curator writes no knowledge page when the only evidence is an authoritative doc it may cite. The mock-run done criterion is therefore not met by the existing path as it stands; either the curator prompt must require a shelf page for each fact (with the doc as citation) and an acknowledgment/archive step, or the checklist step is manual and the mock needs the journal transitions run after curation.

## Mock run, second pass (2026-12-20) - prompt tightened, still fails

- Change (prompt text in `projectbrain/curation.py` only): the curator must write or update a knowledge page under the configured knowledge directory for every input (an authoritative doc outside knowledge is a citation, not a shelf page), or give a named refusal reason; it must not claim acknowledged/processed status.
- Rerun on the same `<scratch-dir>` repo and two receipts (Qwen4 via Claude dispatch, disposable HOME): exit 0, lint clean, only `knowledge/curation-log.md` changed, still no shelf page and no capture acknowledged. `pb journal list` showed no journal records: `pb capture` receipts are not journaled, so the existing acknowledge/archive transitions need `pb journal record <capture path>` first.
- Result: both captures still **fail** the mock-run criterion (inbox not emptied or archived, no fact on a shelf). The existing path does not do it as it stands; the remaining steps are the manual `pb journal record` + acknowledge + archive transitions after the curator writes a shelf page, or a curator change that writes shelf pages for doc-backed facts.

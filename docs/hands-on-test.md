# Hands-on test

Imagine you maintain a small parser. In ten minutes, you can install `pb`,
make a knowledge folder, and save a note about how the parser stores facts.
With a configured curator, you can ask for a draft, check it against the
original file, and mark the note reviewed. Next time you need that fact,
search the Markdown shelf instead of looking through old conversations.

```mermaid
flowchart LR
    A["Capture an approved note"] --> B["Preview and run the curator"]
    B --> C["Check the draft against its source"]
    C --> D["Find the fact on the shelf"]
    C --> E["Acknowledge the inbox receipt"]
```

## 1. Install

```sh
git clone --branch main https://github.com/HumanFace-Tech/projectbrain.git
cd projectbrain
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
pb --version
pb install --harness opencode --home "$HOME" --dry-run
```

Expected: `pb` is available from the fresh environment. The optional profile
preview lists the files without writing them.

Observed: a public clone at `029d328` installed on Linux with Python 3.14.4.
`pb --version` printed `0.1.0`. In a disposable home, the preview listed 21
OpenCode integration files and ended with `Dry run; no files created.`
The [five-minute quickstart](../README.md#five-minute-start) also ran as written
in a second disposable checkout, ending at the read-only preview.

## 2. Initialize the sample project

```sh
sample=$(mktemp -d)
cd "$sample"
git init -q
printf '# Demo parser\n\nFacts are written as one JSON object per line.\n' > README.md
printf '.projectbrain-private/\n' > .gitignore
git add README.md .gitignore
git -c user.name='Sample User' -c user.email=sample@example.invalid commit -qm 'Add sample parser facts'
pb init
```

Expected: `pb` creates the project settings and default knowledge folders
without changing the original README.

Observed: `Initialized/adopted knowledge; created 4 files. Existing content
preserved.` The source map found the one sample document.

## 3. Capture a note

```sh
pb capture --summary 'Facts are written as one JSON object per line.' --source README.md
```

Expected: a pending inbox receipt with a link to the original source. No model
runs at this point.

Observed: `pb` printed a `knowledge/inbox/capture-….md` path. The note was
pending and the journal was empty.

## 4. Preview and try curation

```sh
pb configure --harness opencode --model test/model
pb curate initial
pb curate inbox
pb curate inbox --run --yes
```

Expected: both previews are read-only. Running the inbox curator requires the
external harness and a real, operator-approved model selection. `test/model`
was a test value, not a model to use on a real project. No live call or profile
change was approved for this check.

Observed: both previews ended in `Preview only.` The run exited 1 because
OpenCode was not installed in the disposable environment. It created no shelf
page and left the receipt pending. The separate installed-wheel mock below
exercises this step with a fake OpenCode process, not a live model.

## 5. Query the shelf

```sh
git grep --untracked -n -F 'one JSON object per line' -- \
  knowledge ':!knowledge/inbox/**' ':!knowledge/curation-log.md'
```

Expected: a hit on a shelf page if curation wrote one. There is no `pb query`
command; this is a text search of the knowledge files, not a model call.

Observed: no match, exit 1, in the fresh checkout attempt without a harness.

## 6. Check the inbox and lint

```sh
pb journal list
pb status
pb lint
```

Expected: status and the journal tell you what remains to review. Lint checks
the structure it knows about, not whether a claim is true.

Observed: the journal contained no records. Status showed one pending receipt
and zero shelf pages. Lint reported `0 issue(s)`, even though the shelf was
empty. The disposable checkout, home, and sample project were removed.

## What completion means

The curator drafts pages. You check the draft and decide which receipts are
complete. After reviewing the shelf diff and checking each fact against its
source, use the existing journal commands on the exact receipt version:

```sh
pb journal record "$receipt"
pb journal begin "$input_id" "$digest"
pb journal acknowledge "$input_id" "$digest" \
  --reviewed-cataloged --reviewed-citations --reviewed-semantic \
  --reviewed-lint --reviewed-diff
pb status
```

Set `receipt` to the path printed by `pb capture`. Take `input_id` and `digest`
from `pb journal record`. The sample's `.gitignore` keeps this local journal
out of Git. The review flags are assertions: only use them after doing the
named checks.

An acknowledged receipt stops counting as pending, but its file stays in
the inbox directory. `pb journal archive` is for staged raw inputs, not
capture receipts. Creating the journal also activates the [private-storage
guard](curation.md#inbox-journal-transitions), so a later model-backed run
will refuse while that storage remains in the project.

## Installed-wheel mock

```sh
python tests/wheel_lifecycle.py
```

This is the checkout's existing install test. It builds and installs a wheel,
then runs the real `pb` commands against a disposable Git repository. The
external OpenCode process is a test stand-in. It can show that a curated page
reaches the shelf and that explicit review completes the inbox. It cannot
show that a real model will produce the right page.

The published version's wheel test passed, but only checked that the fake
harness was called and the receipt remained pending. Passing that test did
not show that the shelf or the reviewed inbox state was usable. The updated
test checks the cited shelf content and the exact journal state as separate
results.

The mock used two captures backed by the sample `parser.md`. The stand-in
read the actual input list and checked the two statements against that file.
Both appeared in `knowledge/concepts/parser.md`, with references to their
evidence. Searching for each fact returned the shelf page. Lint found zero
issues.

| Mock capture | Shelf and review result | Verdict |
| --- | --- | --- |
| Facts are written as one JSON object per line. | Found on the parser shelf with a source citation; the exact receipt was acknowledged. | Pass |
| A truncated line is skipped and the run exits with code 2. | Found on the same parser shelf with its documented test case; the exact receipt was acknowledged. | Pass |

There were two pending receipts after the mock harness and zero after explicit
journal acknowledgment. Both receipt files remained in place, as designed.
The test removed its disposable Git repository and test home on exit.

A separate regression test made the fake harness mark an input processed.
Before the fix, the CLI returned success. The updated CLI reports failure
when a selected receipt changes. It leaves the edit visible for review; it
does not make the external harness a sandbox.

In a clean local checkout at `be4af3b`, the offline unit suite ran 1,905 tests
with no failures and 22 skips. The test environment had a disposable home
and no real harness on `PATH`.

## Verdict

| Step | Public checkout without a harness | Installed-wheel mock |
| --- | --- | --- |
| Install | Pass. `pb` ran from the fresh virtual environment. | Pass. The wheel installed into a new environment. |
| Initialize | Pass. Four files were created. | Pass. A fresh project initialized. |
| Capture | Pass. The cited note appeared in the inbox. | Pass. Receipts were pending before review. |
| Curate | Preview passed. Execution failed because OpenCode was absent. | Pass. The stand-in wrote a cited shelf page. |
| Query | No shelf match. The failed run wrote no page. | Pass. Git found the shelf page. |
| Complete the inbox | Not applicable after the failed run. One receipt stayed pending. | Pass. Explicit acknowledgment left zero pending receipts. |
| Lint | Pass. Zero issues did not mean the shelf was populated. | Pass. `pb lint` reported zero issues. |

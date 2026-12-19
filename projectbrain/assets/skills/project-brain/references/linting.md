# Linting

## Deterministic checks

Run `pb lint --root .` using the actual CLI. Use `python -m projectbrain lint
--root .` only when the `pb` executable is missing from the environment, never to
bypass a denied command or a denied shell tool. If `pb lint` is denied, treat it
as blocked validation: report exactly what stayed unchecked, acknowledge nothing,
and do not claim success. Record exit status and findings. Do not substitute a
promise to lint, or mark a failed command as passed.

Canonical pages need flat scalar frontmatter with `id`, `title`, `type`, `status`.
IDs are unique lowercase hyphenated slugs. Types are `overview`, `component`,
`concept`, `workflow`, `constraint`, `pattern`, `decision-index`, `risk`.
Statuses are `current`, `draft`, `deprecated`, `superseded`. No new type is
supported merely because the local schema suggests one.

Root `index.md`, `SCHEMA.md`, `curation-log.md`, and `inbox/SCHEMA.md` are exempt
from page metadata, but their links are still checked. Other nested index/schema
files are not exempt. Inbox pages use `type: capture`, `status: pending` or
`processed`, and `id: capture-UUID` (lowercase hexadecimal UUID).

The validator checks inline Markdown links, local paths, and ATX/setext heading
anchors. Fenced code is excluded only from link and heading checks; sensitivity
and private-archive scans inspect the full file text, including fenced code.
Reference-style links, HTML, and wikilinks are not checked; this is not a full
YAML or CommonMark parser. Enumeration is bounded to 5000 files, depth 12,
1 MB/text. External URLs are not fetched. Incomplete coverage and unavailable
commands must be reported.

Shelf lint also flags bounded name-plus-evaluation patterns and shared text of
at least 64 normalized characters from `.projectbrain-private/inbox/archive`
when that archive exists. The archive check uses the safe Git privacy preflight
requiring ignored, untracked storage, bounds entries, depth, bytes,
fingerprints, and fingerprint occurrence comparisons, verifies directory
snapshots and opened files, and fails closed with fixed content-free reasons
when traversal is unsafe or incomplete. Diagnostics never echo matched text.
These pattern and overlap heuristics cannot establish anonymity or semantic
safety; passing lint is not approval to share content.

## Semantic checks

- Do citations actually support important claims? Are inferred or proposed facts
  mislabeled as accepted or implemented?
- Do decisions and observed code disagree? Are archives being presented as current?
- Are two pages competing for canonical ownership? Preserve unique human content.
- Are pages reachable and related concepts linked? Are indexes useful to newcomers?
- Are terms consistent? Are stale source paths, unsupported assertions, or missing
  decision relationships hiding uncertainty?
- Did a capture remain pending if any claim was unresolved? Does any claimed
  source revision overstate the scope reviewed?

Repair supported knowledge errors within scope. Report unresolved findings with
path, evidence, consequence, and next question. Do not remove claims or sources
solely to silence lint. A clean structural result does not establish semantic truth.

## Final gate

Inspect the actual worktree diff and newly created files, comparing baseline user
changes. Check source authority, metadata, links, navigation, preservation, and
acknowledgments. Re-run lint after fixes and after acknowledgment/log edits.
Retain and report partial work on failure; affected new acknowledgments must stay
pending. No Git commit, push, fetch, reset, or publication is part of validation.

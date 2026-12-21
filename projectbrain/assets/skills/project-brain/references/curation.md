# Curation

## Reconciliation loop

1. Record the requested mode, selected inputs, baseline status/diff, and gaps.
   Read the index/schema and mode-specific references before editing.
   For `initial` and `lint`, use only the explicit eligible documents selected
   from the deterministic candidate map. A candidate folder is not a recursive
   read grant. If discovery is empty, incomplete, blocked, or leaves candidates
   unassessed, keep that limitation visible and use manual review; do not broaden
   the input set or launch a model to resolve ambiguity.
2. Build a claim-to-page map. Search titles, stable IDs, synonyms, citations,
   and decision relationships before proposing pages. Check the original evidence.
3. Separate accepted intent, proposals, observed implementation, inference,
   history, and unresolved contradictions using the provenance reference.
4. Apply the smallest useful synthesis inside the configured knowledge directory.
   Preserve human explanations, useful caveats, and source authority. When a
   statement is outdated, explain its replacement and evidence rather than erase
   its rationale. Do not mechanically normalize unrelated pages.
5. Update index navigation and affected cross-links. Update the schema's source
   map/conventions only when reality changed; it cannot grant tool permissions.
6. Run deterministic and semantic lint, then inspect the actual diff. Verify
   each changed claim against evidence and distinguish your edits from baseline
   user changes. In `pb curate`, report reconciled captures without changing
   receipts or the journal. For native curation, follow the ingestion rules.

## Mode completion

- `initial`: deliver a small orienting index, usable schema/source map, and
  evidence-backed synthesis of the project's principal architecture or domain.
  Do not mistake `pb init` scaffolding for completed semantic curation.
- `inbox`: report every selected ID and outcome. Preserve unresolved inputs.
- `changes`: update affected knowledge and source links; state the precise local
  change scope. Do not imply a full audit or review of unrelated captures.
- `lint`: validate all knowledge and inspect semantic gaps. Repair supported
  errors; report unresolved duplication, stale claims, or conflicting authority.
- `full`: audit discovery coverage, all canonical pages, relevant source evidence,
  pending captures, navigation, and decisions. Record bounded/unavailable areas.
  Broad scope does not justify rewriting authoritative sources.

## Page decisions

Prefer a paragraph in a canonical page over a new page for a minor fact. Split
only when readers need a separate topic with its own evidence and navigation.
IDs remain stable when titles change. Use the validator's existing types and
statuses; category names do not mandate directory names. Never create placeholder
pages merely to make a checklist look complete.

For example, a new cache implementation belongs on the existing service component
page unless it introduces an independently useful domain or operational concept.
Link the original ADR for intent and code for behavior. If they disagree, add an
explicit divergence and open question rather than declaring the ADR superseded.

For a duplicate page, preserve distinct human contributions, propose a canonical
home, and repair navigation. Do not silently delete the duplicate. Get an explicit
decision for destructive consolidation; otherwise leave a reported finding.

## Completion report

Report reviewed inputs and source scope, changed pages and rationale, validation
command/results, actual diff review, reconciled and unresolved capture IDs,
reasons, contradictions, and coverage limits. Add a concise `curation-log.md`
entry for meaningful reconciliation or unresolved findings, not an operation dump.
Do not store model conversation transcripts.

No-change is a successful outcome when evidence is already represented or no
relevant work exists. On failure, retain partial edits and report what needs
review/retry. Never reset, stash away, or discard user work. Only claim a source
revision was semantically reviewed for the exact scope actually checked; no global
checkpoint may hide unresolved work.

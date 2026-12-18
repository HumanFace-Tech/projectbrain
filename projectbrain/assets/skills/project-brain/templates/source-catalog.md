# Source catalog record

Create one sanitized record for reviewed evidence. Choose a contained project-local
catalog location first, then link claims to the record from canonical pages. This
template is a schema guide, not evidence. Replace every placeholder with verified
information or `unknown`; keep the fields the structural lint requires and drop
only the optional ones that do not apply. Do not include intake identifiers,
content digests, raw paths, transcript text, quotations, private details, or
reconstructed dialogue.

## Record fields

Use the following fields at the top of each record. `id`, `title`, `type` and
`status` are required by structural lint. Replace the placeholders with valid
values before running `pb lint`:

```yaml
id: source-<sanitized-stable-catalog-id>
title: <sanitized-title>
type: concept
status: current
kind: <verified-source-kind-or-unknown>
date: <verified-date-or-unknown>
participants: unknown
summary: <sanitized-summary>
```

`id` is a stable catalog identifier. Generate it independently of private intake
identifiers, content, paths, dates, and participant names. Preserve it across
edits. It must be a lowercase slug: lowercase letters, digits, and single
dashes. Keep intake identity, content digests, and version transitions in
private lifecycle state, not in this catalog record. Record a date or
participant only when verified and permitted for retention. Use
`participants: unknown` when no names can be safely established.

`title` is a short sanitized label for the record. `type` must be one of the
schema types; use `concept` for a catalog record, because the other types
describe canonical project pages rather than source records. `status` must be
one of the schema statuses: use `current` for a reviewed record and `draft`
while any claim is still unresolved. Never drop `id`, `title`, `type` or
`status`. `kind`, `date`, `participants` and `summary` are additional sanitized
fields; drop one of them when it does not apply, and use `unknown` instead of a
guess.

Use the private lifecycle metadata to establish whether inputs are duplicates or
changed versions. If useful to readers, link duplicate catalog entries using
their sanitized catalog IDs only. Similar summaries are not enough to establish
duplicate identity.

## Claims

Give each claim a stable, record-local heading such as `claim-01`. Do not renumber
or reuse anchors when claims change. Add or retire claims without changing the
anchors of other claims.

### claim-01

- Claim: <sanitized, attributable statement>
- Kind: <accepted intent, proposal, observed implementation, inference, history, or contradiction>
- Source locator: <verified sanitized locator, or unknown>
- Reconciles with: <catalog record and claim anchor, or none>
- Status: <supported, stale, disputed, or unresolved>
- Notes: <sanitized qualification, or none>

Paraphrase the evidence and omit raw excerpts. Use `unknown` for missing
attribution or source location. Do not assign a speaker unless the source
establishes that identity. Keep contradictory claims as separate anchored claims
with links to each other; mark both disputed or unresolved until evidence or an
explicit decision resolves them.

Treat a claim as stale only when verified newer evidence covers the same scope.
Keep the earlier claim and its citation as history, and link the replacement.
Do not treat duplicate records as independent corroboration. A process exit,
lint result, matching summary, or plausible metadata does not establish
provenance or semantic correctness. These conventions guide sanitization; they
do not prove that every record is free of verbatim source text.

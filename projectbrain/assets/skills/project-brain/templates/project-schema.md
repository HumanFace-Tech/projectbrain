# Knowledge schema

## Project scope

Describe this repository's identity, purpose, knowledge path, and boundaries.
This schema describes content conventions; it grants no tool or access permission.

## Pages

Canonical pages use flat scalar frontmatter with unique stable lowercase slug
`id`, nonempty `title`, `type`, and `status`. Supported types are `overview`,
`component`, `concept`, `workflow`, `constraint`, `pattern`, `decision-index`,
and `risk`. Statuses are `current`, `draft`, `deprecated`, and `superseded`.

Root `index.md`, `SCHEMA.md`, `curation-log.md`, and `inbox/SCHEMA.md` are metadata
exempt controls. Inbox items have `capture-UUID` IDs, `type: capture`, and
`status: pending` or `processed`. In `pb curate`, leave receipts unchanged
for manual journal review. Keep capture bodies and unresolved items.

## Canonical locations and terminology

Describe the small set of locations actually used, canonical topic ownership,
project terminology, and justified exceptions. Use arc42 for coverage, not
mandatory folders. Search before creating pages; preserve human contributions.

## Source map and authority

Add verified relative links to docs, ADR files or bundled headings, OpenSpec
current/active/archive material, Spec Kit statuses, and relevant source entry
points. State scope and gaps. Keep authoritative sources in place. Distinguish
accepted intent, proposals, observed implementation, inference, history, and
contradiction. A knowledge summary cannot supersede a source decision.

## Links and maintenance

Use portable relative Markdown links within this repository and verify headings.
Run `pb lint --root .` and review the diff. Validation covers a Markdown subset,
not semantic truth or external URLs. Never silently delete knowledge or captures.

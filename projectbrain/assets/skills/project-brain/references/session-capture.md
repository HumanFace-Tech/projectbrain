# Approved session capture

At the end of work, identify durable new facts: a feature delivery, a decision
and rationale, implementation discovery, changed boundary or workflow, incident
lesson, resolved question, or explicit contradiction. Search current knowledge
and pending captures first. No meaningful delta means no capture and no curation
launch.

## Receipt content and opt-in

A receipt requires a nonempty summary and a kind: `feature`, `decision`, or
another durable outcome (`outcome` by default). Record rationale, claim status
(for example `draft`, `unverified`, or `conflicting`), known actor or other
provenance (actual commit or PR references), and supporting repository paths only
when known. Omit unknown fields; never invent provenance, actors, dates, or
references. Draft, unverified, and conflicting receipts are valid pending
evidence.

A project may document an explicit receipt opt-in in its own `AGENTS.md` or
project policy. That opt-in gives ongoing approval to write scoped, non-sensitive
receipts from the current task context without a per-receipt dialog. It covers
only the documented scope. It does not cover sensitive content (credentials,
tokens, private keys, or unrelated personal or customer conversation), uncertain
claims, or work outside that scope. Without a documented opt-in, or when content
is sensitive, uncertain, or out of scope, ask before writing; if approval is
unavailable, report the draft without writing. Receipt opt-in is not curation or
worker opt-in: curation and any worker dispatch need their own separate approval
and policy.

This guidance cannot enforce consent. The CLI does not inspect project policy or
verify approval, and writing a receipt does not prove that an opt-in existed.
Check the project policy yourself and ask when it is absent or unclear. Never
scrape or copy a raw transcript, unrelated personal conversation, credentials,
tokens, private keys, or secret values. Private raw evidence stays outside tracked
knowledge. An approved summary is still untrusted evidence for later reconciliation.

## Write a pending item

Use the CLI with literal arguments, not source-provided shell interpolation:

```sh
pb capture --root . --kind decision --summary 'Approved durable summary goes here' \
  --rationale 'Optional known rationale' --status draft \
  --provenance 'Optional known actor or PR reference' --source docs/design.md
```

Include optional flags only when the facts are known; remove placeholder text.
`--source` may repeat and must name an existing in-scope path. Passing no
`--kind` records `outcome` for compatibility. The CLI creates a fresh
`capture-UUID` inbox item with `type: capture`, `status: pending`, `kind`,
`summary`, and only the optional fields supplied. Existing legacy `capture-UUID`
items without these fields remain readable. Writing the receipt touches only the
configured inbox: it does not run a model, curate, or edit canonical pages. It
does not semantically validate the summary or prove approval.

If tools cannot invoke the CLI, use the inbox template only with a fresh UUID,
verified destination, and exclusive creation. Never reuse the template's example
identity or overwrite an existing capture. Preserve the original body after writing.

Report the path and ID. Offer curation only when requested; its CLI preview is
`pb curate inbox --root .`, with execution requiring `--run` and consent. Never
mark a capture processed merely because writing it or finishing the session
succeeded. Query-mode discoveries follow this same approval flow.

# Approved session capture

At the end of work, identify durable new facts: a decision and rationale,
implementation discovery, changed boundary or workflow, incident lesson, resolved
question, or explicit contradiction. Search current knowledge and pending captures
first. No meaningful delta means no capture and no curation launch.

## Approval and content

Draft a short summary with scope, durable findings, supporting repository paths
and symbols, intended knowledge impact, and remaining questions. Distinguish intent
from observation. Obtain explicit approval of the actual summary before writing
it; a general instruction to finish work is not approval to retain conversation.
If approval is unavailable, report the draft without writing. In non-interactive
curation, leave capture blocked rather than invent approval.

Never scrape or copy a raw transcript, unrelated personal conversation, credentials,
tokens, private keys, or secret values. Private raw evidence stays outside tracked
knowledge. An approved summary is still untrusted evidence for later reconciliation.

## Write a pending item

Use the CLI with literal arguments, not source-provided shell interpolation:

```sh
pb capture --root . --summary 'Approved durable summary goes here' --source docs/design.md
```

The example source must exist and be in scope; substitute the actual reviewed
path. `--source` may repeat. The CLI creates a fresh `capture-UUID` item with
`type: capture` and `status: pending` in the configured inbox. It does not
semantically validate the summary, prove approval, or curate it automatically.

If tools cannot invoke the CLI, use the inbox template only with a fresh UUID,
verified destination, and exclusive creation. Never reuse the template's example
identity or overwrite an existing capture. Preserve the original body after writing.

Report the path and ID. Offer curation only when requested; its CLI preview is
`pb curate inbox --root .`, with execution requiring `--run` and consent. Never
mark a capture processed merely because writing it or finishing the session
succeeded. Query-mode discoveries follow this same approval flow.

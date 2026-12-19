# Proposal

## Why

Project Brain already has a working terminal wizard, shared curator defaults, a model picker, and deterministic documentation discovery. The remaining work is to make the receipt-to-knowledge workflow reliable, understandable, and safe enough for an open-source release.

## What Changes

- Finish documentation-first discovery with manual review as the always-available path. Offer model exploration only behind a verified, read-scoped boundary.
- Add lightweight receipts, private raw drops, sanitized source catalogs, and recoverable acknowledgment and archiving.
- Report inbox health, previous runs, knowledge counts, and evidence-based duration estimates without calling a model.
- Keep `pb curate inbox` as the supported manual curation route. New receipts record host capture timestamps, and `pb capture` shares the curation lock to prevent concurrent manual curation. Automatic worker admission and dispatch are outside v1.
- Complete SSH onboarding, copyable agent guidance, migration checks, and a tested Linux no-pip delivery path. Prepare release evidence without publishing.
- Defer cron, scheduling, synchronization, and automatic Git publication.

## Capabilities

### New Capabilities

- `source-discovery`: Bounded documentation candidates and optional isolated model assessment.
- `inbox-curation`: Receipt capture, private raw ingestion, evidence-linked curation, and recoverable retention.
- `knowledge-status`: Local reporting on knowledge, inbox, and curation runs.
- `curator-execution`: Explicit manual curation, receipt timestamps, and shared locking between capture and curation. Worker admission and dispatch remain future work.
- `terminal-onboarding`: SSH setup, model selection, instruction snippets, and no-pip delivery.

### Modified Capabilities

None. This is the first OpenSpec change; existing behavior is the compatibility baseline, not a second implementation.

## Impact

The change affects the Python CLI, local state, bundled harness assets, package artifacts, tests, and public docs. It preserves v1 project settings, existing captures, native profiles, and authoritative project sources. It does not choose providers, widen permissions, inspect real projects with a model, or publish a release.

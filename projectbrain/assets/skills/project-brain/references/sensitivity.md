# Sensitive material

## Current status

The proposed sensitivity gate is not implemented. Do not treat this reference as
an available Project Brain approval workflow. The `sensitivity` module contains
bounded offline classification primitives, but `assess_text` and `assess_fields`
are not wired into capture, curation, or publication. `pb lint` currently checks
a limited name-plus-evaluation pattern and compares knowledge text with the
private archive. Neither check proves that content is anonymous or safe to share.

Native `/curate` and `/project-brain` bypass the CLI raw/private guard and do not
run a sensitivity approval flow. Do not use native curation to inspect or process
raw meeting material. Prompts, ignored paths, and file permissions are not a
sandbox or OS isolation.

## Manual handling boundary

Treat meeting recordings, transcripts, and raw notes as never-commit material.
Keep originals outside the repository. Do not copy raw text or excerpts into
knowledge pages, prompts, manifests, logs, or citations. If an operator uses
private local staging, its directory must be ignored and untracked by Git, with
directories mode `0700` and files mode `0600`. These controls reduce accidental
exposure but do not protect against same-user processes or privileged tools.

Hold content by default, whether a scan reports a category, reports uncertainty,
or finds no pattern. Review source material locally. A human must approve the
exact final wording before it is written. The approved wording must be generic,
name-free, and quote-free. Reapproval is required if the wording changes. If
approval is absent or unclear, do not write the summary.

## Classification names and limits

The isolated classifier uses these category names:

- `personnel_performance`
- `compensation`
- `legal`
- `health`
- `credentials_secrets`
- `customer_personal_data`
- `confidentiality`
- `name_evaluation`

These are heuristic categories, not an exhaustive taxonomy or permission to
disclose. The name-plus-evaluation heuristic flags a detected name near
evaluative language. No match remains unreviewed and held; scan errors and
uncertainty also remain held. Never infer that a person or subject is safe to
identify because the scanner found no pattern.

The current deterministic lint diagnostics do not include matched text. CLI
curation manifests contain selected input paths, not file bodies. Run-history
records contain fixed scope/outcome metadata and counts, not paths or content.
Manifests are therefore not free of identifying metadata. Keep participant names
and meeting details out of repository paths, and keep raw meeting material out of
CLI and native model-backed workflows.

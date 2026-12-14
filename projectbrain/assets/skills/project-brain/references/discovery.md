# Discovery

## Establish the map

Run `pb discover --root .` and use its deterministic candidate map to guide
review. It reads metadata, not file content, and starts no model. Treat the map
as a bounded starting point, not proof that every source was found. Check
coverage, exclusions, unreadable inputs, truncation, and unassessed candidates.
Do not widen an empty or incomplete map into a repository-wide inventory.

The scanner honors Git ignore rules, including nested `.gitignore` files and
`.git/info/exclude`; tracked files remain eligible even if an ignore pattern
matches them. It also excludes known generated, dependency, vendor, secret,
private-staging, and configured-knowledge paths. Scan bounds are 5,000 entries,
depth 12, and 1 MB per file. A root-level documentation symlink can appear as a
candidate only when its canonical target passes the scanner's containment,
ignore, eligibility, and size checks. Other symlinks are not followed. Never
treat a folder candidate as permission to read all descendants.

Read the project index/schema and relevant README, design, architecture, operations,
and domain docs. Search filenames AND headings for decisions. ADRs may live in a
single Markdown file or table, not a dedicated directory. Follow relevant local
links after checking they remain in scope.

Inventory these separately, recording repository paths, relevant headings, stated
status, authority, scope reviewed, and gaps:

- Existing canonical knowledge and human-authored notes.
- ADR files, bundled decision headings, indexes, accepted/rejected/superseded links.
- OpenSpec's current specs, active changes/proposals/tasks, and archived changes.
- Spec Kit specifications, plans, tasks, checklists, and governing constitution.
  Inspect the actual current statuses; filenames and checked tasks do not prove
  acceptance, deployment, or completed implementation.
- Source, tests, configuration, and build/deployment entry points relevant to
  architectural claims. Tests show tested behavior, not universal guarantees.
- Explicitly approved captures and relevant local Git history when available.

Do not copy whole inventories into canonical pages. Put a concise source map in
the schema or index, with links and known coverage limits. Keep detailed findings
only when they aid navigation or explain uncertainty.

Folder density is only a candidate hint. The scanner compares eligible regular
`.md`/`.txt` files with all eligible regular files under each root folder and
selects density candidates only when the ratio is strictly greater than 80%.
Exactly 80% does not qualify. Empty, inaccessible, or truncated scans have
unknown density; do not infer that a folder is non-documentation or compensate
by listing the whole repository. Inspect candidate files individually and
review ownership and authority before relying on them.

Model-assisted assessment of ambiguous candidates is unavailable unless a
verified isolated route and explicit operator consent exist. Do not launch a
harness to resolve ambiguity or let model output expand the approved paths.
When assessment is unavailable, failed, or cancelled, keep the deterministic
map and use manual review. Report candidates that remain unassessed.

## Initial synthesis

Use arc42 as a coverage checklist: purpose/context, constraints, building blocks,
runtime flows, deployment, decisions, quality requirements, risks, and terminology.
It does not prescribe folders or require an empty page for every category.

Choose the few topics a newcomer needs first. Usually enrich the index/schema
and create one architecture overview plus a concept, workflow, or risk only if
the evidence supports it. Explain purpose, principal boundaries, one important
flow, key constraints, and unresolved questions. Cite original sources. Initial
curation must produce useful synthesized knowledge, not only a list of files.
If evidence is sparse, make a smaller map and state the missing facts.

## Changes scope

For CLI `changes`, inspect the supplied paths and local staged/unstaged/untracked
changes. The current CLI selects non-knowledge worktree changes, not all commits
since a durable semantic checkpoint. Do not claim historical coverage from it.
For native execution, derive the same bounded scope from local status and diffs.
Record renamed/deleted source paths and affected citations without restoring or
rewriting source files. Search existing knowledge for affected concepts and paths.
Expand only enough to resolve consequences; report excluded or unavailable evidence.
No relevant delta means a valid no-change result.

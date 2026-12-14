# Discovery

## Establish the map

Run `pb discover --root .`; treat its bounded inventory as a starting point, not
proof that every source was found. Note truncation and unreadable inputs. Stay
inside the current repository, avoid symlink traversal, dependency/build trees,
credentials, private raw evidence, and unrelated projects.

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

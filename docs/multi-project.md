# One pb, many projects

Status: design note. Nothing here is implemented. The CLI is project-scoped today, and this note describes a shape that would need its own change with its own tests before any of it is relied on.

## The shape

One installed `pb` serves many projects. A project stays a Git repository with its own `.projectbrain.toml` and its own `knowledge/` directory, and `pb --root <path>` keeps working exactly as it does now. The shared part is the tool and the packaged skill. The knowledge stays where it belongs: in the repository that owns it.

The cross-project layer is a pointer layer. It knows which projects exist, where they live, and what they are about at the level of titles and paths. It does not hold a copy of any project's knowledge, and it never points at private storage.

## What is shared and what is not

| Shared | Not shared |
| --- | --- |
| The installed CLI and the packaged skill | Project knowledge files |
| A machine-level index of projects, paths and titles | `.projectbrain.toml` settings |
| Nothing else | The inbox, the journal, the curation lock, private staging and the archive |

A project keeps its own inbox, journal and lock. Two projects curated at the same time never contend, because the lock is per worktree and the index is read-only.

## Per-project privacy

The index holds metadata: project name, path, knowledge path, title list, and last commit. It holds no content. A reader of the index learns which projects exist, not what they say.

The index is not an access-control layer. A file that lists every project path is a description of someone's whole working set, so it belongs in a private location such as the user configuration directory, not in a shared repository. Projects with different readers keep different knowledge locations and different collections; an index that spans them needs infrastructure-enforced authorization, not folder naming.

Private storage stays inside the project repository, ignored and untracked, exactly as described in the [private storage boundary](security.md#private-storage-boundary). The index never references `.projectbrain-private`, and a query that reaches a project must not read its private storage.

## One source per fact

A fact is written down once, in the project that owns it. Other projects link to it: path plus revision, or a URL, plus enough context to be useful without copying the content. Links are ordinary Markdown links, so they keep working in a plain editor and in Git.

When two projects hold the same fact, the owning project keeps the authoritative version and the other project links to it. Conflicts are resolved where the fact lives, not in the index. Copying a fact into a second project creates two versions that drift, and the index cannot repair that.

## How an agent in another project asks

Three options, in the order I would take them.

1. Read the index. The index maps a question to candidate projects and their knowledge paths. The agent reads the candidate files in those repositories directly. No new runtime, no service, no code change beyond generating and reading the index.
2. Per-project pointer lists. Each project keeps a small file listing the facts it wants to be findable from elsewhere, with titles and paths only. An agent greps those lists across repositories. The lists live in each project, so they are reviewed and versioned like the rest of that project's knowledge.
3. A `pb query` command. It fans out to a bounded set of repositories, reads a bounded number of bytes per repository, and returns matched paths with snippets. It needs an explicit read scope, a per-run byte budget, and a rule for what happens when one repository in the fan-out is missing or unreadable.

Option 1 is the smallest useful step and needs no CLI change. Option 3 is the one that eventually wants code, and it is also the one that needs the most care: it is the first route in the toolkit that reads repositories it was not pointed at.

The packaged skill would eventually carry the lookup step, so an agent working in project A knows that project B may hold the answer. That change touches the shipped assets, so it needs its own task and its own acceptance test. It does not belong in a design note.

## Open questions for the maintainer

- Where should the index live: the user configuration directory, a separate private repository, or a directory of directories?
- Should the index ever be committed anywhere, or stay local only?
- Is one global index acceptable given that it enumerates every project, or should indexes be grouped into collections with different readers?
- When an agent in project A asks about project B, should the answer be a pointer into B, or may B's content be quoted into A's knowledge?
- Does a fact need explicit permission to be quotable outside its owning project, or is the repository boundary enough?
- Does a project need a stable identifier that survives a clone or a move, so links between projects do not break?
- Is there a need for a curated, sanitized export of one project's knowledge for a shared collection, or is a pointer enough?
- Who owns the index: the operator, or the tool? If the tool regenerates it, a stale or wrong index is a silent failure mode.

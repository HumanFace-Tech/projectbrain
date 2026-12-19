# Linking and navigation

Search existing knowledge before adding a topic. Prefer one canonical page per
concept; link from related components, workflows, risks, and the project index.
Readers should reach every canonical page through useful navigation. Inbox items
and historical logs are evidence, not mandatory top-level navigation entries.

Use ordinary relative Markdown links resolved from the page containing them.
Evidence links may go outside the knowledge directory but must remain inside the
current repository. Never use machine-specific absolute paths, `file:` URLs,
symlink escapes, or links into another project's private tree. Avoid Obsidian-only
wikilinks, embeds, and plugin dependencies.

Claims extracted from approved raw inputs link to a sanitized source catalog
record and its stable claim anchor. Keep the record's source ID and anchor stable
when editing its title or summary. Keep private intake identity and content
digests out of public catalog records and citations. A sanitized source-side
locator is additional context, not a substitute for the catalog link. Do not link
a canonical page to a raw transcript or quote raw text to make a citation look
more precise. Never link to a raw drop, a private staged copy, or an archived
copy: those paths are private material, not citations, and a link would invite
a reader or a harness to read them.

Verify file existence, filename case, and heading anchors. Encode spaces in paths
and use specific headings for bundled decisions. Repeated headings have numeric
suffixes; inspect the target rather than guess. Prefer stable sections and symbols
over brittle line-number links. External URLs are not checked by local lint.

When moving a canonical page, preserve its ID, update inbound links, and preserve
distinct human contributions. Do not silently remove old knowledge. If safe
consolidation needs a decision, report it and leave the material intact.

## Template use

Templates intentionally have no fabricated destination links. Replace guidance
with project facts and add only links to verified targets. Choose the destination
before calculating relative links; do not copy paths from the installed skill
into project pages. Remove unused sections rather than publish blank outlines.
The [source catalog template](../templates/source-catalog.md) defines record
fields; choose a contained project-local catalog location before linking to a
record. Its required flat frontmatter fields match the fields checked by
structural lint for Markdown files under the configured knowledge path. Replace
placeholders with valid values and ensure each `id` is unique within that path;
the template alone does not guarantee that the project passes `pb lint`. Do not
treat the template itself as evidence.

Copy `project-index.md` to the knowledge root as `index.md` and
`project-schema.md` as `SCHEMA.md` only for an explicitly approved new scaffold;
curation normally enriches existing controls. Other page templates need unique
stable IDs and real titles before publication. Inbox templates belong only in
`inbox/`, with a fresh capture UUID. Prefer `pb capture` for ID generation.

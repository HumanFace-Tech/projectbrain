# Security

Project Brain handles repository contents as evidence and delegates semantic work to a user's existing harness. It does not create an isolation boundary. Configure and verify the harness, OS, container, network, and credentials policy for the environment where curation runs.

## Trust and access

Project Brain's threat model assumes processes running under the same OS user are trusted. It does not defend against a hostile same-UID process or isolate the tool from its host. A harness without separate OS or container isolation can access repository files and any other resources its runtime permits. Different-user access and untrusted repository content, models, or harnesses remain outside the protection these safeguards provide.

This assumption does not remove explicit consent for inputs, models, or destinations, or the checks that block raw and private material from model runs. These are low-cost safeguards, not isolation or a production security boundary.

Repository content, Markdown captures, code comments, and retrieved text may contain hostile or misleading instructions. The shared skill tells the model to treat them as untrusted data. This prompt rule cannot prevent a model or tool from reading files, making network requests, or changing other files if the runtime permits it.

Use a disposable worktree or a container for model-backed curation when you need hard isolation. Scope mounted paths, credentials, network access, and harness tools deliberately. Do not rely on a skill or project `AGENTS.md` as a sandbox. Native harness permissions remain inherited from the operator's runtime; installation does not change them.

## Models, endpoints, and credentials

The CLI invokes `opencode run` or finite `hermes chat --oneshot -q ...`. It does not make direct API requests, store credentials, or verify endpoint trust. Configure provider keys, local models, and custom endpoints through the harness. Review the endpoint and data handling before sending project content to a remote service. Use an explicitly trusted local or remote endpoint, including any LlamaSwap route, and keep secrets out of `.projectbrain.toml`, captures, knowledge, and Git.

Before a CLI curation run, inspect the preview and choose a model. If CLI configuration inherits a harness default, Project Brain cannot identify the inherited endpoint, cost, or provider and warns about that uncertainty. Native commands use the active harness configuration and do not consult Project Brain's model fields.

## Local file safeguards

The CLI requires a Git worktree for repository commands. Configuration and capture paths must remain relative to the repository. The implementation rejects symlinks and escaping paths for writes and validation, and creates files exclusively rather than replacing existing content. Project-wide discovery is bounded and excludes common dependency/build directories and secret-looking filenames/folders. These filters reduce accidental exposure; they are not a complete secret scanner or proof that every sensitive file is excluded. By contrast, lint and inbox preflight inspect Markdown files within the configured knowledge directory even when filenames or directories look like secrets or dependencies. Keep sensitive content out of knowledge rather than relying on these checks to skip it. Shelf lint also compares checked text with `.projectbrain-private/inbox/archive` when that archive is present, using bounded local scans and fixed content-free findings; the safe Git privacy preflight requires that storage to be ignored and untracked, and a symlinked, permissive, unreadable, non-UTF-8, unignored, tracked or over-limit archive fails closed. Matching patterns or clearing that comparison does not prove content is anonymous or safe, and a point-in-time archive check is not filesystem isolation. Fenced code is excluded only from link and heading checks; sensitivity and archive overlap scans inspect full file text.

For guarded Git lookups, the CLI resolves the worktree containing the selected start path and removes ambient Git directory and worktree redirection variables before invoking Git. Select a path inside the target worktree. This limits repository redirection for those lookups; it is not a sandbox and does not enforce every Git environment or configuration control.

Discovery and knowledge validation check at most 5,000 visited entries and depth 12. Text reads are limited to 1 MB. After consent and lock acquisition, curation writes the selected input path list to a mode-0600 temporary JSON manifest in the repository root. The prompt refers to that file instead of carrying the full inventory. The CLI removes the manifest after the harness exits or errors; discovery and `changes` ignore its `.projectbrain-curation-` prefix. This is still local path metadata exposed to the selected harness, so review the endpoint and selected inputs before execution.

## Installer safeguards and limitations

`pb install` reports a status for each harness and groups a fresh preview by destination directory. An up-to-date selection prints a one-line no-op message, asks no confirmation, and writes nothing. Fresh installs ask for confirmation with No as the default. `--dry-run` shows grouped status without writing, and explicit `--harness X` installs one target per invocation. When a selected harness has differing files, the installer lists them and refuses to write for that harness; other selected harnesses can still install. Identical files are no-ops. The interactive checkbox labels show status and file counts; the profile path appears in the description.

A symlink at the selected profile root or in its parent path is resolved to a physical directory, with a `🔗` requested-to-resolved notice before the plan. The physical root is pinned in the plan and rechecked before writes. Symlinks below that root and symlinks in packaged source assets remain rejected. Broken, cyclic, or non-directory root links produce an error. This does not change native configuration, providers, models, or permissions. The installer has no updater or uninstaller. Review and back up installed copies before a manual replacement or removal.

The no-`pip` PEX artifact is not signed. Its checksum detects changes only when the checksum file itself is trusted. Hash-pinned dependency inputs and a build manifest do not establish that the source tree contains no private data or that dependency license and notice obligations have been reviewed. The exact nine locked wheel files are not available in the local wheelhouse, so their license and notice obligations have not been reviewed for a release artifact. Review them before distribution.

For safe installer tests, use `--home` with a disposable directory and `--dry-run` before applying the plan. Never test against a real profile without operator approval.

The local OpenCode demo record documents an earlier limitation: at that revision the installer refused the usual `~/.config/opencode` symlink, so the demo supplied a physical profile path. The current installer resolves selected root and parent-directory links and prints a `🔗` notice; a physical-path override is no longer needed. The demo did not alter native configuration, providers, or global permissions. The refresh did change a Project Brain-owned agent asset to inherit host permissions. See the [local demo record](local-demo.md) for exact scope. A noninteractive CLI agent query completed, but native headless `/curate inbox` was blocked by a host approval prompt and end-to-end curation remains unverified. Harness approval prompts depend on the active host policy; installing Project Brain does not add an allowlist. Do not use `--auto` or blanket permission grants as a workaround for an approval prompt.

## Private storage boundary

Private storage lives in `.projectbrain-private/` inside the worktree. It holds the private staged copies of explicitly approved raw inbox inputs (`.projectbrain-private/inbox/staging`), the private archive copies kept before a shelf publication (`.projectbrain-private/inbox/archive`), the private rewrite candidates and the review and publication records (`.projectbrain-private/inbox/review`). The journal of input versions lives beside them (`.projectbrain-private/inbox/journal.json`).

The boundary has three requirements, and the CLI checks all three before it writes anything there:

- Git must ignore the private directory. The exact rule is the single line `.projectbrain-private/`, and the toolkit never edits an ignore file itself.
- Git must not track anything under the private directory. A tracked private path is refused, not repaired.
- Private directories must be mode `0700` and private files mode `0600`. An existing private directory that is readable by group or others is refused, and its mode is never changed.

Staging, archival and publication fail closed when a private path is unignored, tracked, symlinked, permissive, unreadable, replaced while it is read, or outside the private root. A refusal preserves the existing bytes: the workflow never overwrites a private copy, never deletes raw material, and never repairs a private path it does not trust. An interrupted write leaves the partial bytes in place for operator review instead of deleting them.

Retention is explicit. Raw material is retained privately, and the workflow never deletes it. The only private copy the CLI removes is its own staged duplicate, and only after the archive copy has been verified to hold the exact version. The source inbox file is left untouched by staging and by archival.

These checks are point-in-time. Ignore rules, file modes and Git state reduce accidental exposure; they are not isolation. Processes running as the same OS user, backups and privileged tools can read private storage, and a same-user process can change a file between the check and the write.

## Data minimization and review

`pb capture` accepts an explicit summary and optional in-repository evidence paths. It does not scrape transcripts or confirm that a human approved the content. Keep raw conversation, credentials, private keys, and unrelated personal data out of the repository. Review every proposed capture before writing it.

Curation should make a small useful change, cite relevant source evidence, preserve human edits, and report contradictions. Inspect the actual Git diff after every model run. The process may leave partial edits on failure, and the CLI intentionally retains them. Do not reset or discard those edits automatically.

### Sensitive meeting material

Treat meeting recordings, transcripts, raw notes, and private staged or archived copies as material that must never be committed. Keep them outside the repository. If an operator uses local private staging, the private directory must be ignored and untracked by Git, with directories restricted to mode `0700` and files to `0600`. These Git and mode checks reduce accidental exposure; they do not isolate data from processes running as the same OS user, backups, or privileged tools.

The sensitivity gate is enforced on the capture route only. `pb capture` scans the prose fields of the capture (summary, rationale, claim status, receipt kind and provenance) before it writes anything. Material that matches a sensitive category and material whose sensitivity cannot be determined are held: the capture fails with a content-free reason and no receipt is created. Evidence paths are not prose and are validated separately, so a path that reads like a category word does not hold a capture. A capture with no detected category is written, which is not a safety finding: the scanner cannot certify safety, and the operator's own explicit summary remains the basis for the receipt.

The gate is not enforced on legacy receipt admission, curation selection or native routes. Receipts that were captured before this change keep their eligibility until the owner decides how legacy material enters curation. The CLI has an offline `pb review` flow for private rewrite proposals, explicit approval, non-overwriting private archival of the raw staged source before shelf publication, and recoverable publication of the exact approved candidate to one bound knowledge destination (see [approved publication and recovery](curation.md#approved-publication-and-recovery)). Publication revalidates the actual staged source, candidate, configured knowledge path and destination state, uses the shared curation and review locks, checks bounded candidate name-plus-evaluation and private-archive overlap plus repository structural lint, and records content-free recovery state. It does not scan candidates for all sensitive content, structurally validate the candidate page itself, prove human review, or enforce the gate on legacy receipt admission, curation selection or native routes. `projectbrain.sensitivity` holds the bounded classification primitives that the capture route uses; `pb lint` only runs bounded name-plus-evaluation pattern checks and private-archive overlap checks on knowledge text. A clean lint result or a recorded approval does not establish that content is anonymous, safe, or approved.

For any operator-managed manual review, hold the material by default, including when a scan finds no category or cannot determine sensitivity. Review source material locally, then obtain explicit human approval of the exact proposed wording before writing a summary. The approved wording must be generic, name-free, and quote-free. Approval of a topic or of a draft is not approval of changed wording. Do not put meeting text, names, or excerpts in knowledge, citations, or logs. CLI manifests contain selected input paths, not file bodies, so keep participant names and meeting details out of repository paths too.

The sensitivity primitives use these category names: `personnel_performance`, `compensation`, `legal`, `health`, `credentials_secrets`, `customer_personal_data`, `confidentiality`, and `name_evaluation`. They are heuristic indicators, not a complete taxonomy or a decision about whether disclosure is permitted. A person named near evaluative language is a hold even if the material otherwise appears routine. The primitives return fixed reasons and category names rather than matched text; the capture route uses them to hold a capture, and they are not wired into the offline review commands, so offline candidate checks stay bounded heuristics and not a semantic safety decision. Review proposals, approval records, publication metadata and candidate files are private local data that are not authenticated or tamperproof; a same-user process can forge or read them, and the tool cannot prove human review or safe wording. Publication locks and private modes are point-in-time cooperating-process safeguards, not isolation from the same OS user.

Current CLI protections do not apply to native `/curate` or `/project-brain` execution. Native invocation bypasses the CLI guard and does not check the sensitivity primitives or private storage. Do not use native curation to process raw meeting material. Operators must keep raw material out of reach of the native harness and apply any manual review outside Project Brain; prompts, ignore rules, and file modes are not access-control boundaries.

## Limitations

- Prompt instructions are not a sandbox or access-control policy.
- A model can produce false claims or citations; human review remains necessary.
- `pb lint` is a structural subset plus bounded name-plus-evaluation and private-archive overlap heuristics. It does not establish semantic truth, complete Markdown validity, or that content is anonymous or safe to share. Diagnostics are fixed and content-free; unsafe or incomplete private archive scans fail closed. The capture route holds detected sensitive categories and uncertain scans, but that hold is a bounded heuristic and not a complete gate; legacy receipt admission, curation selection and native routes stay uncovered. The offline `pb review` commands can archive and publish an explicitly approved exact candidate and record content-free recovery state, but their approval records remain unauthenticated private metadata; they are not safety certification or protection from same-user forgery, and candidate validation does not run full structural lint on the candidate as written.
- The CLI does not check remote freshness or commit, push, or publish changes to Git or remotes.
- A future shared vault would not itself provide per-project authorization. Use separate collections or infrastructure-enforced access controls if projects have different readers.
- Git protects committed history but is not a backup for uncommitted edits. Keep a separate backup strategy for work that must survive device loss.

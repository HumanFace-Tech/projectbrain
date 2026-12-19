# Discovery design

Status: **implemented deterministic source-map slice with explicit unavailable
assessment and manual fallback**. This page specifies PB-005 and describes the
scanner in [`projectbrain/discovery.py`](../projectbrain/discovery.py) together
with the deterministic CLI, initialization, wizard, and curation integration.
Model-assisted exploration of ambiguous candidates is not integrated: no
production-verified isolated route exists, so discovery reports assessment as
unavailable and keeps manual review; see
[remaining integration gate](#remaining-pb-006-gate).

## Purpose

Documentation-first discovery needs a bounded, reproducible way to propose a
short list of places worth reading, and enough evidence to explain each
proposal. The scanner provides that evidence deterministically. It reads no
file content, starts no model, and writes nothing. It requires a Git
repository, because the ignore rules come from Git.

Documentation density is not confidence, not ownership evidence, and never a
reason to include every descendant of a candidate folder. Every candidate still
needs an ownership and scope check.

## Candidate classes

The scanner returns candidates in three classes.

| Class | Source | Meaning |
| --- | --- | --- |
| `root-document` | Root-level `.md`/`.txt` files | Canonical root guidance: `README`, `AGENTS`, `CLAUDE`, plans, tasks, ADR and decision files. |
| `convention` | Root folders named `docs`, `doc`, `documentation`, `adr`, `adrs`, `decisions`, `decision-records`, `plans`, `tasks`, `spec`, `specs`, `openspec`, `.specify` | Known documentation and specification conventions. |
| `density` | Root folders whose eligible files are strictly more than 80% Markdown or text | Folders whose shape matches a documentation-first source. |

A folder can carry more than one class. A convention folder that fails the
density test stays a candidate with the reason recorded; a density folder that
is not a convention is a candidate because of its density alone. The
repository root itself is not evaluated as a density folder; root documents are
reported separately.

There is no fallback. When no candidate qualifies, the map is empty and stays
empty. The scanner never widens to a full file inventory.

## Density

For each root folder:

- **Numerator**: eligible regular `.md` or `.txt` files.
- **Denominator**: all eligible regular files recursively in that folder.

Eligibility is applied to both sides: ignore rules, generated output,
dependency and vendor trees, secret paths, private staging, symlinks, and
safety exclusions are removed first. The denominator is never filtered to
recognized text, so one source file can lower a folder's density.

A folder qualifies strictly above 80%: `numerator / denominator > 4 / 5`.
Exactly 80% does not qualify. The comparison is exact, not floating point.

The ratio is documentation density only. It does not establish that the
folder's documentation is authoritative, current, or owned by the project.

## Unknown is not below threshold

A folder scan reports one of two states.

- `complete`: the scan finished and the numerator and denominator are final.
- `unknown`: the scan was empty, ignored, inaccessible, or truncated.

Unknown reasons are `no eligible files`, `inaccessible`, and `scan truncated`.
An unknown scan never produces a density candidate, and its ratio is reported
as absent rather than as a number. A truncated scan marks every folder
unknown, because the missing entries cannot be attributed to one folder.

The map also carries one summary `reason`. It is empty when the scan is
complete, and otherwise one of `root inaccessible`, `scan truncated`, or
`inaccessible entries`. An inaccessible scan root returns an empty map with
`reason: "root inaccessible"`, `complete: false`, and `.` in `unreadable`.

All paths in the map, including candidate paths, folder scans, unreadable
paths, and resolved symlink targets, are relative to the scan root.

## Exclusions

Exclusions are explicit and counted. The map reports the count for each
reason.

| Reason | Rule |
| --- | --- |
| `ignored` | Git ignore rules apply, including nested `.gitignore` files and `.git/info/exclude`. |
| `generated` | `build`, `dist`, `out`, `public`, `.next`, `.cache`, `target`, `coverage`, `__pycache__`, and temporary `.projectbrain-curation-` transport files. |
| `dependency` | `node_modules`, `dependencies`, `deps`, `.venv`, `venv`, `env`, `.tox`. |
| `vendor` | `vendor`, `third_party`. |
| `secret` | `secrets`, `.secrets`, `credentials`, `.ssh`, `.aws`, `.gnupg`, plus secret file names such as `.env`, `id_rsa`, `*.pem`, `*.key`. |
| `private` | `.projectbrain-private`, the proposed raw staging and archive location. |
| `knowledge` | The configured knowledge directory, including its inbox, as passed by the CLI/init/curation caller. Symlink aliases into it are also rejected. |
| `vcs` | `.git`. |
| `symlink` | Symlinked directories and files are never followed. |
| `oversized` | Files larger than the file-size bound are excluded from the numerator and still counted in the denominator. |

Hidden directories are not excluded in general. A hidden tool folder can hold
authoritative documentation, so only the named rules above are applied.

Ignore rules are resolved with `git check-ignore`, which respects the index: a
tracked file stays eligible even when a later ignore pattern would match it.
Nested `.gitignore` files and `.git/info/exclude` apply.

The scanner does not treat an ignore pattern as a privacy boundary for tracked
files. Keep private material untracked and outside discovery paths; the explicit
secret, private-staging, and configured-knowledge exclusions still apply.

The walk is breadth-first by directory level, and ignore checks are batched
per level and chunked at 256 paths per Git call, so a repository with many
directories does not spawn one process per directory. Each level is pruned
before the next is read: ignored directories are dropped before descending, so
ignored, generated, dependency, and vendor trees do not consume the scan entry
budget ahead of valid documentation. Every Git call has a 15-second timeout;
a missing Git executable, a Git failure, or a timeout raises
`ProjectBrainError`.

## Symlink policy

Symlinks are never followed and never rewritten. A symlinked directory is
excluded and its contents are not scanned. A non-root symlink is excluded and
counted; its target is never resolved or reported, so an alias to a private or
nonpublic file stays invisible.

A root-level documentation symlink (`AGENTS.md`, `CLAUDE.md`, or another root
`.md`/`.txt` link) is validated as an alias. The canonical target is resolved
strictly, and the link is reported as a `candidate` with the root-relative
canonical target only when every check passes:

- the link exists and is not ignored;
- the canonical target is a regular file contained in the scan root;
- no component of the target path is generated, dependency, vendor, secret,
  private, or VCS;
- the target name is not a secret name and has an eligible `.md`/`.txt` suffix;
- the target is not ignored;
- the target is readable and within the file-size bound.

Any failure reports the link as `blocked` with one generic reason and no
target path. No content is read in either case. A contained chain, such as
`CLAUDE.md -> AGENTS.md -> notes/guidance.md`, reports the final canonical
target `notes/guidance.md`.

## Bounds and permissions

| Bound | Value | Effect when hit |
| --- | --- | --- |
| Scan entries | 5000 | The walk stops; the scan is truncated and every folder is unknown. |
| Scan depth | 12 | Deeper directories are not descended; the scan is truncated. |
| File size | 1,000,000 bytes | The file is excluded from the numerator, counted in the denominator, and reported as `oversized`. |
| Ignore batch | 256 paths | Split into multiple Git calls at the same level. |
| Git timeout | 15 seconds | Raises `ProjectBrainError`; the map is not returned. |

A path that cannot be read because of permissions is recorded as inaccessible.
The folder that contains it is reported as unknown, and the map reports
`complete: false` with the unreadable paths. A file is unreadable when its
metadata cannot be read or it cannot be opened for reading; the scanner never
reads its content.

## Performance

Measured on the projectbrain repository (about 70 eligible files across 14
directories): one scan takes about 15 ms and makes 7 batched `git check-ignore`
calls. On a synthetic repository with 130 directories and 1,200 files: about
49 ms and 7 batched calls, against about 180 ms for a one-call-per-directory
baseline on the same tree.

## CLI, init, wizard, and curation integration

The normal discovery surfaces use the candidate map rather than a broad file
inventory:

- `pb discover` loads the project configuration to prune its configured
  knowledge path and returns the candidate map, explicit document paths, scan
  bounds, exclusions, folder density evidence, completion state, and
  unassessed candidates. It reports `model_assessment: "unavailable"` with the
  manual-review reason and exposes no model-assessment flag or action. JSON
  output keeps paths ASCII-escaped.
- `pb init` and the wizard initialize index links only from explicit eligible
  documents selected from candidates. Text output escapes control characters
  in untrusted paths, and the index notes bounded/incomplete coverage or
  unassessed candidates.
- `pb curate initial` (and `lint`) pass only explicit eligible `.md`/`.txt`
  files expanded from candidates. A folder path is never passed as an implicit
  recursive read grant. Folder candidates are expanded only when the folder
  scan is complete; ineligible files, oversized files, ignored paths, secrets,
  private staging, configured knowledge, and symlink aliases are excluded.
  Root document symlinks use the validated canonical target and are deduplicated.
- The wizard and CLI previews display candidate-only semantics, scan coverage,
  and an explicit unassessed/manual-review fallback. When no eligible documents
  exist or a candidate is blocked or unknown, no broad inventory is used and no
  harness is launched for an empty initial/lint plan.
- `full` remains an explicit deeper audit, not a default. It uses one bounded
  scan and passes explicit eligible regular files classified as documents,
  source, or configuration, with the same ignore, generated, dependency,
  vendor, secret, private-staging, configured-knowledge, manifest, and symlink
  exclusions. It is documented in [getting started](getting-started.md) and
  never expands to raw staging or configured knowledge/inbox content.

The configured knowledge path is computed by the caller from
`.projectbrain.toml`, so custom paths such as `docs/brain` are pruned before
folder density, candidate selection, expansion, or full-audit selection. A
root symlink whose canonical target falls inside the knowledge tree, private
staging, a generated/vendor/dependency tree, or a secret path is reported as
`blocked` with the generic alias reason and is listed as unassessed.

## Remaining PB-006 gate

Model-assisted exploration of ambiguous candidates is not enabled in the
product. The current `opencode run --dir ...` and finite
`hermes chat --oneshot -q ...` runner interfaces do not accept or enforce an
approved read-path allowlist, timeout, or cancellation contract that limits the
harness to the reviewed candidate paths. Launching a model for ambiguous
exploration would therefore grant repository-wide read access beyond the
reviewed candidates.

The synthetic-only prototype in
[`tests/isolated_assessment.py`](../tests/isolated_assessment.py) experiments
with a bubblewrap read-only workspace for explicit fake inputs. It is test code,
not product integration. It does not prove that an approved staged snapshot is
race-safe against concurrent host filesystem changes, and its minimal runtime
mount set is verified only on the host that runs those tests, not for production
portability or production harness boundaries. Host runtime directories such as
`/usr`, `/bin`, and `/lib` are visible read-only inside the sandbox, so this is
not a fully host-private guarantee. Production modules do not import or expose
the prototype, and nothing in this page claims production readiness for it.

### Synthetic Bee test evidence (2026-12-17)

With operator approval, one synthetic invocation used a pinned LAN endpoint
over plaintext HTTP. The request asked for `example-local-model`; the broker reserved
one attempt and the harness observed one request. The endpoint returned HTTP
200, the response passed structural-completion checks, and the process exited
with status 0. The upstream response reported `Qwen4-35B-A3B`.

This test retained no answer. It did not verify semantic quality, whether the
reported model executed the request, cost, or server identity. The connection
used plain HTTP. No real profile or data was used. The tested prototype is not
a product route; this result does not verify production isolation.

Because no production-verified isolated route exists, discovery keeps the
deterministic candidate map and reports explicit unavailable/manual state:
`pb discover` emits `model_assessment: "unavailable"`, a manual-review reason,
and manual-review guidance; setup and wizard source maps keep the
unassessed/manual-review fallback. No CLI command or argument launches model
assessment, preview surfaces make no harness call for discovery, and a model
response cannot add candidates or path authority because the product consumes
no model assessment output. If a verified route is added later, it must require
explicit operator consent and enforce a read boundary restricted to reviewed
inputs, reject out-of-scope paths, and fall back to manual review when
assessment is unavailable, failed, cancelled, or timed out.

Until then the UI reports the deterministic candidate map or the
unassessed/manual-review preview state, leaves assessment to manual review, and
never falls back to a full inventory.

## What the scanner does not do

- It does not read file content. ADR and decision detection is based on paths
  and names only. The explicit `full` audit also classifies by path and suffix,
  not headings.
- It does not classify files by location. `docs/example.js` is not
  documentation; `artifact_category()` classifies by suffix alone. A
  documentation example under `docs/` is still only a suffix heuristic and
  needs review before it is treated as an implementation source.
- It does not follow links, reach outside the repository, or read private raw
  staging.
- It does not claim ownership, authority, currency, or completeness of any
  candidate.

## Verification

```sh
python -m unittest discover -s tests -v
python tests/wheel_lifecycle.py
```

The scanner tests live in [`tests/test_discovery.py`](../tests/test_discovery.py)
and use temporary Git repositories. They cover the strict threshold at exactly
80% and above, empty denominators, nested content, ignore rules including
nested `.gitignore`, `.git/info/exclude`, tracked files and batched calls,
generated, vendor, dependency, secret and private paths, configured knowledge
and inbox pruning including a nested custom path, ignored bulk against the
scan budget, symlink aliases inside and outside the scan root (secret, private,
knowledge, generated, dependency, vendor, ignored, unreadable, oversized,
non-document, dangling, loop and directory targets), the inaccessible root and
directory reasons, the Git timeout, truncation, depth and size bounds, bounded
eligible document expansion, the JavaScript classification regression, and
reproducibility. CLI, initialization, curation manifest, preview, and wizard
tests live in [`tests/test_projectbrain.py`](../tests/test_projectbrain.py) and
[`tests/test_prompts.py`](../tests/test_prompts.py) and make no model calls. The
unavailable/manual fallback contract is tested in
[`tests/test_discovery_fallback.py`](../tests/test_discovery_fallback.py): it
checks the explicit unavailable/manual `discover` state, absence of a discovery
model action or harness call during discovery and preview, no candidate
widening, and that an unreferenced synthetic assessment fixture neither grants
new input paths nor leaks its sentinels into output or prompts. The synthetic
prototype's offline checks live in
[`tests/test_isolated_assessment.py`](../tests/test_isolated_assessment.py) and
do not establish production boundaries.

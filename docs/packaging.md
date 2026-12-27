# Packaging the no-user-pip Linux artifact

Project Brain can build a single-file [PEX](https://docs.pex-tool.org/) artifact
locally for Linux servers that have Python but no `pip`. It has not been
published. Model-backed curation still requires an explicitly selected harness.

The verified target is **Linux x86_64 with CPython 3.11**. Every other host,
architecture, and interpreter version is **unverified**: the checks below were
run on one host, and a successful build does not make the artifact portable.
This is narrower than the Python package requirement of Python 3.11 or later.
The lifecycle check uses synthetic profiles and does not verify compatibility
with any OpenCode or Hermes release. Harness versions are unverified.

## What the artifact is

`dist/pb.pex` is a single executable file that contains the Project Brain
package and its runtime dependencies (Questionary, Prompt Toolkit, wcwidth).
The target host runs it directly:

```sh
./pb.pex --version
./pb.pex install --harness opencode --home /path/to/disposable-home --dry-run
```

The installer does not change harness provider or permission configuration.
Without `--home`, installation targets the detected real profile. A model runs
only when an operator explicitly invokes model-backed curation.

## Host prerequisites

Build host:

| Requirement | Why |
| --- | --- |
| Linux x86_64, CPython 3.11 with `venv` and `ensurepip` | The build creates an isolated build environment; the artifact is pinned to CPython 3.11 and the script refuses any other interpreter. |
| Git | The source is exported with `git archive` from a pinned ref. |
| Network access to PyPI, once | The build downloads the hash-pinned wheels listed in the lock files. A populated wheelhouse removes this need. |
| Write access to the build and output directories | The build environment and the wheelhouse are disposable. |

Target host:

| Requirement | Why |
| --- | --- |
| CPython 3.11 on `PATH` as `python3` | The artifact starts with `#!/usr/bin/env python3`. No interpreter is bundled; newer versions are unverified. |
| Git | `pb init` and `pb status` read the repository. |
| A writable `PEX_ROOT` | PEX extracts the artifact into its cache. The default is `~/.cache/pex`; set `PEX_ROOT` to move it. |
| No `pip`, no `virtualenv`, no network | The artifact runs its own environment. The checks run without a `pip` import; network isolation is verified only when the host supports `unshare -rn`. |
| OpenCode or Hermes, only for model-backed curation | The CLI itself works without a harness. |

## Pinned inputs

| Input | Where |
| --- | --- |
| Source tree | The Git ref given to `--ref` (default `HEAD`), exported with `git archive`, so uncommitted source files are not part of the artifact. |
| Build tools | [`tools/build-requirements.lock`](../tools/build-requirements.lock) in the current checkout running `tools/build_pex.py`, not the selected ref. It pins PEX, `build`, `setuptools`, `wheel`, and their build-time dependencies by version and wheel hash. |
| Runtime dependencies | [`tools/runtime-requirements.lock`](../tools/runtime-requirements.lock) in the current checkout running `tools/build_pex.py`, not the selected ref. It pins the embedded versions by version and wheel hash. |
| Timestamps | `SOURCE_DATE_EPOCH` is the commit timestamp of the exported ref. |

The lock files carry `--hash=sha256:` values, so a wheel that does not match the
recorded hash fails the build instead of being installed.

The source ref alone does not pin the dependency selection. Building the same
ref from checkouts with different lock-file contents can use different pinned
inputs; review and retain the current checkout's lock files with the build
records.

`git archive` selects committed files; it does not audit the source tree for
private data or review dependency licenses. Review the resolved commit, bundled
assets, third-party license and notice obligations, and the exact wheel
artifacts selected from the lock-file hashes before building or releasing an
artifact. Those reviews have not been verified for this artifact. The generated
manifest and checksum record inputs and bytes; they do not replace that review.

## Build

```sh
python3 tools/build_pex.py --out-dir dist --work-dir build/pex
```

The build produces three files:

| File | Content |
| --- | --- |
| `dist/pb.pex` | The artifact. |
| `dist/pb.pex.sha256` | The SHA-256 of the artifact, in `sha256sum` format. |
| `dist/pb.pex.manifest.json` | The source commit, the build tool versions, the embedded runtime versions with their hashes, the artifact hash, and the verified target. |

The script refuses to overwrite existing outputs:

```sh
python3 tools/build_pex.py --out-dir dist --work-dir build/pex
# build_pex: refusing to overwrite existing output: /…/dist/pb.pex, …
```

`--force` replaces them. The artifact is written to a temporary name in the
output directory and renamed into place, so a failed build does not leave a
half-written artifact behind.

The work directory must not exist yet or must be an empty directory. The build
never deletes a pre-existing directory: it refuses a non-empty work directory, a
symbolic link anywhere in the work directory path (including an ancestor
directory), and sensitive paths such as `/`, the home directory, the repository
root, or the current working directory. The work and output directories must not
overlap: they cannot be the same directory, and neither can be nested inside the
other. The work directory is for a single build. Use a fresh `--work-dir` for
each build; do not share a work or output directory between concurrent builds.

Other options:

| Option | Effect |
| --- | --- |
| `--ref <ref>` | Select the source commit or tag to export. The manifest records the resolved commit; this does not select lock files from that ref. Locks are read from the current checkout, including uncommitted lock-file changes. |
| `--wheelhouse <dir>` | Reuse or populate a specific wheelhouse directory. |
| `--offline` | Build without network. The wheelhouse must already contain every pinned wheel; the script verifies the hashes and fails when one is missing. |

### Reproducibility

The build sets `SOURCE_DATE_EPOCH` to the commit timestamp, and PEX writes each
zip entry with a fixed timestamp. The
[verification script](../tests/packaging_lifecycle.py) checks reproducibility
by building twice and comparing hashes. Release-artifact reproducibility has
not been verified: the exact nine wheel files pinned by the lock files are not
available in the local wheelhouse.

## Verify

```sh
python3 tests/packaging_lifecycle.py
```

The script builds the artifact twice and then exercises the artifact in
disposable directories. It checks that:

- the artifact hash matches `pb.pex.sha256` and the manifest,
- a second build produces the same hash,
- the artifact runs with an interpreter that has no `pip`; when the host permits
  `unshare -rn`, it also runs with network interfaces removed,
- `pb install --dry-run` writes nothing,
- `pb install --yes` writes the 20 bundled asset files into a synthetic profile
  and is idempotent on a second run,
- a customized installed file is refused without any partial write, the
  original can be restored, then the synthetic profile is deleted and the
  install is repeated,
- two synthetic repositories are initialized independently and lint clean.

Options:

| Option | Effect |
| --- | --- |
| `--artifact <path>` | Verify an artifact that was built elsewhere. The checksum and manifest files must sit next to it. |
| `--wheelhouse <dir>` | Build from an existing wheelhouse. |
| `--skip-rebuild` | Skip the second build that proves reproducibility. |

The check needs network access for the build unless `--wheelhouse` is given.
It uses temporary repositories, a temporary home, and a temporary `PEX_ROOT`; it
never touches a real profile and never calls a model.

The offline claim depends on the host: it is proven only when the
`unshare -rn true` probe succeeds and the script runs the artifact inside that
network namespace. If `unshare -rn` is missing or the probe fails, the script
prints that the network was not excluded, and the offline result is not proven.

## Install on the target host

Copy the artifact and its checksum file, then verify and install:

```sh
cp dist/pb.pex dist/pb.pex.sha256 /opt/projectbrain/
cd /opt/projectbrain
sha256sum --check pb.pex.sha256
chmod +x pb.pex
./pb.pex install --harness opencode --dry-run
./pb.pex install --harness opencode --yes
```

The install writes only the bundled skill, command, and agent files into the
selected profile. It creates missing files, treats byte-identical files as
no-ops, and refuses to overwrite a file that differs. See
[the contributing guide](../CONTRIBUTING.md) for the installer contract.
For OpenCode, the managed paths include `skills/project-brain/`,
`commands/curate.md`, `agents/project-brain.md`, and
`agents/project-brain-curator.md`.
The `pb update` command updates only installations created with
`uv tool install`, using the `uv-receipt.toml` in the active environment. It
refuses the PEX artifact and source checkouts, previews the exact
`uv tool install --force --reinstall` command, and requires confirmation or
`--yes`. It does not change installed harness profile assets; rerun `pb install`
to refresh those. There is no uninstaller. The refusal behavior is tested with a
synthetic profile; replacement and removal instructions below are manual
operator procedures, not a product rollback guarantee.

## Rollback

| Situation | Rollback |
| --- | --- |
| The install refused a conflicting file | Nothing was written. Keep or remove the customized file, then run the install again. |
| The installed assets should be gone | Manually remove only the `skills/project-brain`, `commands/curate.md`, `agents/project-brain.md`, and `agents/project-brain-curator.md` entries that belong to this install. Review each path first; do not delete the whole profile or its `commands/` or `agents/` directories. The lifecycle test deletes its synthetic profile with `shutil.rmtree`; it does not test a product uninstaller or removal procedure. |
| The artifact itself should be replaced | Manually copy back a separately retained `pb.pex` and matching `pb.pex.sha256`. This is an operator procedure, not a tested product rollback. |
| A project was initialized by mistake | `pb init` creates `.projectbrain.toml` and missing knowledge control files, and preserves existing content. Compare the project with its pre-init state (for example, inspect `git diff` and any pre-init inventory) to identify files that this invocation created. Remove only files confirmed to have been created by it, after checking that no one has changed or added content since. Never delete the whole knowledge directory, which may have existed before initialization or contain later human work. This is manual cleanup, not a product rollback. |

## Limits

- The artifact is not signed. `pb.pex.sha256` is the only integrity record, and
  it only helps when the checksum file itself is trusted.
- The artifact is not published. It stays local until it is released
  separately, and nothing in this workflow uploads it.
- The runtime cache in `PEX_ROOT` holds extracted copies of the artifact. It is
  a cache, not a source of truth; deleting it forces a re-extraction.
- Reproducibility is claimed for the pinned inputs on the verified target. A
  different wheel, a different PEX version, or a different interpreter
  produces a different artifact hash, and the manifest records what was used.
  Reproducibility for a release artifact remains unverified until the build
  check runs with the exact nine locked wheel files.
- The exact locked wheel artifacts and their third-party license and notice
  obligations have not been reviewed for a release artifact. Review them
  before distribution.
- A clean `pb lint` result is a structural check, not a semantic or security
  guarantee, and the artifact does not sandbox anything. Permissions come from
  the selected harness and the host operating system.

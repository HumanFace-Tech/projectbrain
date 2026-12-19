# Packaging the no-user-pip Linux artifact

Project Brain can build a single-file [PEX](https://docs.pex-tool.org/) artifact
locally for Linux servers that have Python but no `pip`. It has not been
published. Model-backed curation still requires an explicitly selected harness.

The verified target is **Linux x86_64 with CPython 3.11**. Every other host,
architecture, and interpreter version is **unverified**: the checks below were
run on one host, and a successful build does not make the artifact portable.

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
| Source tree | The Git ref given to `--ref` (default `HEAD`), exported with `git archive`, so uncommitted files are not part of the artifact. |
| Build tools | [`tools/build-requirements.lock`](../tools/build-requirements.lock): PEX, `build`, `setuptools`, `wheel`, and their build-time dependencies, each pinned to a version and a wheel hash. |
| Runtime dependencies | [`tools/runtime-requirements.lock`](../tools/runtime-requirements.lock): the versions embedded in the artifact, each pinned to a version and a wheel hash. |
| Timestamps | `SOURCE_DATE_EPOCH` is the commit timestamp of the exported ref. |

The lock files carry `--hash=sha256:` values, so a wheel that does not match the
recorded hash fails the build instead of being installed.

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
| `--ref <ref>` | Build another commit or tag. The manifest records the resolved commit. |
| `--wheelhouse <dir>` | Reuse or populate a specific wheelhouse directory. |
| `--offline` | Build without network. The wheelhouse must already contain every pinned wheel; the script verifies the hashes and fails when one is missing. |

### Reproducibility

Two builds from the same inputs produce the same artifact hash. The wheel is
built with `SOURCE_DATE_EPOCH` set to the commit timestamp, and PEX writes every
zip entry with a fixed timestamp, so the artifact bytes depend on the pinned
inputs and not on the build time or the machine clock. The
[verification script](../tests/packaging_lifecycle.py) proves this by building
twice and comparing the hashes.

## Verify

```sh
python3 tests/packaging_lifecycle.py
```

The script builds the artifact twice and then exercises the artifact in
disposable directories. It checks that:

- the artifact hash matches `pb.pex.sha256` and the manifest,
- a second build produces the same hash,
- the artifact runs with no network interface and with an interpreter that has
  no `pip`,
- `pb install --dry-run` writes nothing,
- `pb install --yes` writes the 19 bundled asset files into a synthetic profile
  and is idempotent on a second run,
- a customized installed file is refused without any partial write, the
  original can be restored, and the install can be rolled back and repeated,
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

## Rollback

| Situation | Rollback |
| --- | --- |
| The install refused a conflicting file | Nothing was written. Keep or remove the customized file, then run the install again. |
| The installed assets should be gone | Manually remove only the `skills/project-brain`, `commands/curate.md`, `agents/project-brain.md`, and `agents/project-brain-curator.md` entries that belong to this install. Review each path first; do not delete the whole profile or its `commands/` or `agents/` directories. The lifecycle test verifies removal and reinstall only in its synthetic profile. |
| The artifact itself should be replaced | Keep the earlier `pb.pex` and its `pb.pex.sha256` and copy them back over the current ones. |
| A project was initialized by mistake | `pb init` creates `.projectbrain.toml` and missing knowledge control files, and preserves existing content. Compare the project with its pre-init state (for example, inspect `git diff` and any pre-init inventory) to identify files that this invocation created. Remove only files confirmed to have been created by it, after checking that no one has changed or added content since. Never delete the whole knowledge directory, which may have existed before initialization or contain later human work. This is manual cleanup, not a product rollback. |

For OpenCode, the managed paths include `skills/project-brain/`,
`commands/curate.md`, `agents/project-brain.md`, and
`agents/project-brain-curator.md`.
There is no updater or uninstaller. The refusal behavior is tested with a
synthetic profile; replacement and removal instructions below are manual
operator procedures, not a product rollback guarantee.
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
- A clean `pb lint` result is a structural check, not a semantic or security
  guarantee, and the artifact does not sandbox anything. Permissions come from
  the selected harness and the host operating system.

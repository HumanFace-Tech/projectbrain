#!/usr/bin/env python3
"""Build the reproducible no-user-pip Linux PEX artifact for Project Brain.

The artifact is built from pinned inputs only:

* a Git ref (default ``HEAD``) exported with ``git archive``,
* hash-pinned build tools (``tools/build-requirements.lock``),
* hash-pinned runtime dependencies (``tools/runtime-requirements.lock``).

The build never touches a user profile, never calls a model, never publishes
anything, and refuses to overwrite existing outputs. ``docs/packaging.md``
describes the host prerequisites and the verification sequence.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import subprocess
import sys
import tarfile
import venv
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "tools"
BUILD_LOCK = TOOLS / "build-requirements.lock"
RUNTIME_LOCK = TOOLS / "runtime-requirements.lock"

ARTIFACT_NAME = "pb.pex"
CHECKSUM_NAME = "pb.pex.sha256"
MANIFEST_NAME = "pb.pex.manifest.json"

BUILD_PYTHON = (3, 11)
PEX_SHEBANG = "/usr/bin/env python3"
SUPPORTED_TARGET = "linux-x86_64-cpython-3.11"

LOCK_PATTERN = re.compile(
    r"^(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)==(?P<version>[^\s;]+)"
    r"(?P<hashes>(?:\s+--hash=sha256:[0-9a-f]{64})+)\s*$"
)


class BuildError(Exception):
    """A packaging step failed or a precondition was not met."""


@dataclass(frozen=True)
class Pinned:
    name: str
    version: str
    hashes: tuple[str, ...]

    @property
    def requirement(self) -> str:
        return f"{self.name}=={self.version}"


def parse_lock(path: Path) -> list[Pinned]:
    """Read a lock file of `name==version --hash=sha256:<hex>` lines."""
    pins: list[Pinned] = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        text = line.strip()
        if not text or text.startswith("#"):
            continue
        match = LOCK_PATTERN.match(text)
        if not match:
            raise BuildError(f"{path}:{number}: unsupported lock line: {text!r}")
        hashes = tuple(part.split(":", 1)[1] for part in match.group("hashes").split())
        pins.append(Pinned(match.group("name"), match.group("version"), hashes))
    if not pins:
        raise BuildError(f"{path}: no pinned requirements")
    return pins


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def write_checksum(path: Path, digest: str, name: str) -> None:
    path.write_text(f"{digest}  {name}\n", encoding="utf-8")


def read_checksum(path: Path) -> tuple[str, str]:
    parts = path.read_text(encoding="utf-8").split()
    if len(parts) != 2 or not re.fullmatch(r"[0-9a-f]{64}", parts[0]):
        raise BuildError(f"{path}: unsupported checksum file")
    return parts[0], parts[1]


def git(root: Path, arguments: list[str]) -> str:
    result = subprocess.run(["git", "-C", str(root), *arguments], text=True,
                            capture_output=True, check=False)
    if result.returncode:
        raise BuildError(f"git {' '.join(arguments)} failed:\n{result.stderr.strip()}")
    return result.stdout


def resolve_commit(root: Path, ref: str) -> str:
    return git(root, ["rev-parse", "--verify", f"{ref}^{{commit}}"]).strip()


def source_date_epoch(root: Path, commit: str) -> int:
    value = git(root, ["show", "-s", "--format=%ct", commit]).strip()
    if not value.isdigit():
        raise BuildError(f"cannot read the commit timestamp of {commit}")
    return int(value)


def export_source(root: Path, commit: str, destination: Path) -> None:
    """Export the pinned commit into `destination` with `git archive`."""
    archive = destination.parent / "source.tar"
    git(root, ["archive", "--format=tar", "-o", str(archive), commit])
    destination.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive) as tar:
        try:
            tar.extractall(destination, filter="data")
        except TypeError:  # Python < 3.11.4 has no extraction filter.
            tar.extractall(destination)
    archive.unlink()


def require_build_python(version: tuple[int, int] | None = None) -> tuple[int, int]:
    current = version or (sys.version_info[0], sys.version_info[1])
    if current != BUILD_PYTHON:
        raise BuildError(
            f"the artifact is pinned to CPython {BUILD_PYTHON[0]}.{BUILD_PYTHON[1]}; "
            f"this interpreter is {current[0]}.{current[1]}")
    return current


def refuse_overwrite(paths: list[Path], force: bool) -> None:
    """Refuse to replace existing outputs unless `force` is set.

    Nothing is deleted here. With `force`, the existing outputs stay in place
    until the new artifact is renamed over them.
    """
    if force:
        return
    existing = [path for path in paths if path.exists()]
    if existing:
        listed = ", ".join(str(path) for path in existing)
        raise BuildError(f"refusing to overwrite existing output: {listed}")


def prepare_work_dir(path: Path) -> Path:
    """Return a fresh or empty work directory without deleting anything."""
    try:
        absolute = Path(os.path.abspath(path))
        current = Path(absolute.anchor)
        for part in absolute.parts[1:]:
            current = current / part
            if current.is_symlink():
                raise BuildError(f"refusing symlink in work directory path: {current}")
        resolved = absolute.resolve()
        protected = {Path(resolved.anchor), Path.home().resolve(), ROOT.resolve(),
                     Path.cwd().resolve()}
        if resolved in protected:
            raise BuildError(f"refusing dangerous work directory: {resolved}")
        if resolved.exists():
            if not resolved.is_dir():
                raise BuildError(f"refusing work directory that is not a directory: {resolved}")
            if any(resolved.iterdir()):
                raise BuildError(f"refusing non-empty work directory: {resolved}")
        else:
            resolved.mkdir(parents=True)
    except (OSError, RuntimeError) as exc:
        raise BuildError(f"cannot prepare work directory {path}: {exc}") from exc
    return resolved


def requirement_file(path: Path, pins: list[Pinned]) -> Path:
    """Write a hashed requirement file for pip."""
    lines = [f"{pin.requirement} " + " ".join(f"--hash=sha256:{value}" for value in pin.hashes)
             for pin in pins]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def download_wheels(python: Path, wheelhouse: Path, pins: list[Pinned], offline: bool,
                    requirements: Path) -> None:
    """Fetch the pinned wheels into `wheelhouse` and verify their hashes."""
    wheelhouse.mkdir(parents=True, exist_ok=True)
    if offline:
        missing = [pin for pin in pins if not any(
            sha256_file(candidate) in pin.hashes for candidate in wheelhouse.glob("*.whl"))]
        if missing:
            raise BuildError(
                "offline build needs a populated wheelhouse; missing: "
                + ", ".join(pin.requirement for pin in missing))
        return
    run([str(python), "-m", "pip", "download", "--require-hashes", "--only-binary=:all:",
         "--dest", str(wheelhouse), "--requirement", str(requirements)])


def run(argv: list[str], *, cwd: Path | None = None, env: dict[str, str] | None = None,
        input_text: str | None = None, check: bool = True) -> subprocess.CompletedProcess:
    result = subprocess.run(argv, cwd=str(cwd) if cwd else None, env=env, text=True,
                            input=input_text, capture_output=True, check=False)
    if check and result.returncode:
        raise BuildError(f"command failed: {' '.join(argv)}\n{result.stdout}\n{result.stderr}")
    return result


def build_manifest(*, artifact: Path, digest: str, commit: str, ref: str, epoch: int,
                   wheel_digest: str, tools: dict[str, str],
                   runtime: list[Pinned], python_version: str) -> dict:
    return {
        "artifact": artifact.name,
        "sha256": digest,
        "size": artifact.stat().st_size,
        "source": {"ref": ref, "commit": commit, "source_date_epoch": epoch},
        "build": {
            "python": python_version,
            "tools": dict(sorted(tools.items())),
            "wheel_sha256": wheel_digest,
            "pex_shebang": PEX_SHEBANG,
        },
        "runtime": [{"name": pin.name, "version": pin.version, "sha256": pin.hashes[0]}
                    for pin in sorted(runtime, key=lambda item: item.name)],
        "target": {
            "verified": SUPPORTED_TARGET,
            "build_platform": f"{platform.system().lower()}-{platform.machine().lower()}",
            "other_hosts": "unverified",
        },
    }


def build(options: argparse.Namespace) -> dict:
    require_build_python()
    out_dir_option = Path(options.out_dir)
    work_dir_option = Path(options.work_dir)
    try:
        out_dir = out_dir_option.resolve()
        work_dir = work_dir_option.resolve()
    except (OSError, RuntimeError) as exc:
        raise BuildError(f"cannot resolve build directories: {exc}") from exc
    if (work_dir == out_dir or work_dir.is_relative_to(out_dir)
            or out_dir.is_relative_to(work_dir)):
        raise BuildError(
            f"refusing overlapping work and output directories: {work_dir} and {out_dir}")
    artifact = out_dir / ARTIFACT_NAME
    checksum = out_dir / CHECKSUM_NAME
    manifest_path = out_dir / MANIFEST_NAME
    refuse_overwrite([artifact, checksum, manifest_path], options.force)
    work_dir = prepare_work_dir(work_dir_option)

    build_pins = parse_lock(BUILD_LOCK)
    runtime_pins = parse_lock(RUNTIME_LOCK)

    commit = resolve_commit(ROOT, options.ref)
    epoch = source_date_epoch(ROOT, commit)

    source = work_dir / "source"
    export_source(ROOT, commit, source)

    wheelhouse = Path(options.wheelhouse).resolve() if options.wheelhouse else work_dir / "wheelhouse"
    environment = work_dir / "build-venv"
    venv.EnvBuilder(with_pip=True, clear=True).create(environment)
    python = environment / "bin" / "python"
    build_requirements = requirement_file(work_dir / "build-requirements.txt", build_pins)
    all_requirements = requirement_file(work_dir / "all-requirements.txt", build_pins + runtime_pins)
    download_wheels(python, wheelhouse, build_pins + runtime_pins, options.offline,
                    all_requirements)

    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    env["SOURCE_DATE_EPOCH"] = str(epoch)
    env["PEX_ROOT"] = str(work_dir / "pex-root")
    env["PEX_NO_UPDATE_CHECK"] = "1"
    run([str(python), "-m", "pip", "install", "--no-index", "--find-links", str(wheelhouse),
         "--require-hashes", "--only-binary=:all:",
         "--requirement", str(build_requirements)])
    run([str(python), "-m", "build", "--wheel", "--no-isolation",
         "--outdir", str(work_dir / "wheels"), str(source)], env=env)
    wheels = sorted((work_dir / "wheels").glob("*.whl"))
    if len(wheels) != 1:
        raise BuildError(f"expected exactly one built wheel, found {len(wheels)}")
    wheel = wheels[0]
    wheel_digest = sha256_file(wheel)

    runtime_wheels = []
    for pin in runtime_pins:
        matches = [candidate for candidate in sorted(wheelhouse.glob("*.whl"))
                   if sha256_file(candidate) in pin.hashes]
        if not matches:
            raise BuildError(f"pinned wheel missing from the wheelhouse: {pin.requirement}")
        runtime_wheels.append(matches[0])

    try:
        out_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise BuildError(f"cannot create output directory {out_dir}: {exc}") from exc
    staging = out_dir / f".{ARTIFACT_NAME}.tmp"
    try:
        run([str(python), "-m", "pex", "--no-index", "--find-links", str(wheelhouse),
             "--python-shebang", PEX_SHEBANG, "-c", "pb",
             "--output", str(staging), str(wheel), *[str(item) for item in runtime_wheels]],
            env=env)
        os.replace(staging, artifact)
    finally:
        if staging.exists():
            staging.unlink()
    artifact.chmod(0o755)
    digest = sha256_file(artifact)
    write_checksum(checksum, digest, artifact.name)

    installed = {}
    for pin in build_pins:
        result = run([str(python), "-m", "pip", "show", pin.name], check=False)
        installed[pin.name] = pin.version if result.returncode == 0 else "unknown"
    manifest = build_manifest(
        artifact=artifact, digest=digest, commit=commit, ref=options.ref, epoch=epoch,
        wheel_digest=wheel_digest, tools=installed, runtime=runtime_pins,
        python_version=platform.python_version())
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n",
                             encoding="utf-8")
    return manifest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--ref", default="HEAD", help="Git ref to build (default: HEAD)")
    parser.add_argument("--out-dir", default="dist", help="output directory (default: dist)")
    parser.add_argument("--work-dir", default="build/pex",
                        help="disposable build directory (default: build/pex)")
    parser.add_argument("--wheelhouse", help="existing wheelhouse to reuse or populate")
    parser.add_argument("--offline", action="store_true",
                        help="build without network; the wheelhouse must already be populated")
    parser.add_argument("--force", action="store_true",
                        help="replace existing outputs instead of refusing")
    options = parser.parse_args(argv)
    try:
        manifest = build(options)
    except BuildError as exc:
        print(f"build_pex: {exc}", file=sys.stderr)
        return 1
    print(f"{manifest['artifact']} sha256={manifest['sha256']}")
    print(f"source commit {manifest['source']['commit']} (ref {manifest['source']['ref']})")
    print(f"verified target {manifest['target']['verified']}; other hosts unverified")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

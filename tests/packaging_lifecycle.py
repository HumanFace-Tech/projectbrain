"""End-to-end verification of the no-user-pip PEX artifact.

The check builds the artifact from pinned inputs, verifies its checksum and
reproducibility, and then exercises it in disposable synthetic homes and
synthetic repositories:

* the artifact runs offline with an interpreter that has no pip,
* a dry run writes nothing, the following install writes the bundled assets,
* two synthetic repositories are initialized independently,
* a conflicting file is refused without partial writes, and the install can
  be rolled back and repeated.

No real profile, harness, or model is used. The build needs network access
once to fetch the hash-pinned wheels unless a populated wheelhouse is given.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import venv
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
BUILD_SCRIPT = PROJECT / "tools" / "build_pex.py"
ARTIFACT_NAME = "pb.pex"
CHECKSUM_NAME = "pb.pex.sha256"
MANIFEST_NAME = "pb.pex.manifest.json"


class VerificationError(Exception):
    """A packaging check failed."""


def run(argv: list[str], cwd: Path | None = None, env: dict[str, str] | None = None,
        check: bool = True) -> subprocess.CompletedProcess:
    result = subprocess.run(argv, cwd=str(cwd) if cwd else None, env=env, text=True,
                            capture_output=True, check=False)
    if check and result.returncode:
        raise VerificationError(f"command failed: {' '.join(argv)}\n{result.stdout}\n{result.stderr}")
    return result


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def build(out_dir: Path, work_dir: Path, wheelhouse: Path | None = None,
          offline: bool = False) -> Path:
    argv = [sys.executable, str(BUILD_SCRIPT), "--out-dir", str(out_dir),
            "--work-dir", str(work_dir)]
    if wheelhouse is not None:
        argv += ["--wheelhouse", str(wheelhouse)]
    if offline:
        argv += ["--offline"]
    result = run(argv, cwd=PROJECT)
    print(result.stdout.strip())
    artifact = out_dir / ARTIFACT_NAME
    if not artifact.is_file():
        raise VerificationError(f"the build did not produce {artifact}")
    return artifact


def verify_checksums(out_dir: Path) -> tuple[str, dict]:
    artifact = out_dir / ARTIFACT_NAME
    checksum = out_dir / CHECKSUM_NAME
    manifest_path = out_dir / MANIFEST_NAME
    recorded = checksum.read_text(encoding="utf-8").split()
    if len(recorded) != 2:
        raise VerificationError(f"unsupported checksum file: {checksum}")
    digest = sha256_file(artifact)
    if digest != recorded[0]:
        raise VerificationError(f"checksum mismatch: {digest} != {recorded[0]}")
    if recorded[1] != ARTIFACT_NAME:
        raise VerificationError(f"checksum file names {recorded[1]}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest["sha256"] != digest:
        raise VerificationError("manifest checksum does not match the artifact")
    print(f"checksum verified: {digest}")
    return digest, manifest


def network_isolation() -> tuple[list[str] | None, str]:
    """Return a command prefix that removes network access, if possible."""
    if shutil.which("unshare"):
        probe = subprocess.run(["unshare", "-rn", "true"], capture_output=True, check=False)
        if probe.returncode == 0:
            return ["unshare", "-rn"], "network namespace without an interface"
    return None, "unavailable"


def sanitized_bin(directory: Path, interpreter: Path) -> Path:
    """A PATH that contains the interpreter and Git, but no pip."""
    directory.mkdir(parents=True, exist_ok=True)
    for name in ("python3", "python3.11"):
        source = interpreter.parent / name
        if source.exists():
            (directory / name).symlink_to(source)
    for name in ("git", "sh"):
        found = shutil.which(name)
        if found:
            (directory / name).symlink_to(found)
    return directory


def artifact_env(home: Path, pex_root: Path, path: Path) -> dict[str, str]:
    return {
        "PATH": str(path),
        "HOME": str(home),
        "PEX_ROOT": str(pex_root),
        "PEX_NO_UPDATE_CHECK": "1",
        "LC_ALL": "C",
    }


def run_artifact(artifact: Path, arguments: list[str], cwd: Path, env: dict[str, str],
                 isolation: list[str] | None, check: bool = True) -> subprocess.CompletedProcess:
    if isolation:
        # The namespace keeps the caller's environment for `unshare` itself; the
        # artifact only sees the explicit variables below.
        argv = [*isolation, "env", "-i", *(f"{key}={value}" for key, value in env.items()),
                str(artifact), *arguments]
        result = subprocess.run(argv, cwd=str(cwd), text=True, capture_output=True, check=False)
    else:
        result = subprocess.run([str(artifact), *arguments], cwd=str(cwd), env=env, text=True,
                                capture_output=True, check=False)
    if check and result.returncode:
        raise VerificationError(f"artifact command failed: {' '.join(arguments)}\n"
                                f"{result.stdout}\n{result.stderr}")
    return result


def synthetic_repository(path: Path, marker: str) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    run(["git", "init", "-q", "-b", "main", str(path)])
    (path / "README.md").write_text(f"# {marker}\n\nSynthetic fixture for the packaging check.\n",
                                    encoding="utf-8")
    (path / "src").mkdir(exist_ok=True)
    (path / "src" / "main.py").write_text("VALUE = 1\n", encoding="utf-8")
    return path


def profile_snapshot(profile: Path) -> dict[str, bytes]:
    return {str(path.relative_to(profile)): path.read_bytes()
            for path in sorted(profile.rglob("*")) if path.is_file()}


def verify(artifact_option: str | None, wheelhouse_option: str | None,
           skip_rebuild: bool) -> None:
    wheelhouse = Path(wheelhouse_option).resolve() if wheelhouse_option else None
    with tempfile.TemporaryDirectory(prefix="pb-packaging-") as temp:
        base = Path(temp)
        first = base / "build-1"
        second = base / "build-2"
        if artifact_option:
            artifact = Path(artifact_option).resolve()
            out_dir = artifact.parent
        else:
            out_dir = first / "dist"
            artifact = build(out_dir, first / "work", wheelhouse)
        digest, manifest = verify_checksums(out_dir)

        if not skip_rebuild and artifact_option is None:
            build(second / "dist", second / "work", wheelhouse)
            repeated = sha256_file(second / "dist" / ARTIFACT_NAME)
            if repeated != digest:
                raise VerificationError(
                    f"the build is not reproducible: {repeated} != {digest}")
            print(f"reproducible build: {repeated}")

        interpreter_env = base / "interpreter"
        venv.EnvBuilder(with_pip=False, clear=True).create(interpreter_env)
        python = interpreter_env / "bin" / "python3"
        probe = subprocess.run([str(python), "-c", "import pip"], capture_output=True, check=False)
        if probe.returncode == 0:
            raise VerificationError("the runtime interpreter unexpectedly provides pip")
        path = sanitized_bin(base / "bin", python)
        if (path / "pip").exists() or (path / "pip3").exists():
            raise VerificationError("the sanitized PATH unexpectedly provides pip")

        isolation, isolation_kind = network_isolation()
        home = base / "home"
        pex_root = base / "pex-root"
        home.mkdir()
        env = artifact_env(home, pex_root, path)
        label = isolation_kind if isolation else "no namespace; network use is not excluded"
        print(f"runtime isolation: {label}")

        version = run_artifact(artifact, ["--version"], base, env, isolation)
        if version.stdout.strip() != "0.1.0":
            raise VerificationError(f"unexpected version output: {version.stdout!r}")
        print("artifact runs without pip and reports version 0.1.0")

        profile_home = home / "isolated"
        dry = run_artifact(artifact, ["install", "--harness", "opencode", "--home",
                                      str(profile_home), "--dry-run"], base, env, isolation)
        if "Dry run; no files created." not in dry.stdout:
            raise VerificationError("the dry run did not report that nothing was written")
        if profile_home.exists() and any(profile_home.rglob("*")):
            raise VerificationError("the dry run wrote files")
        print("dry run wrote nothing")

        installed = run_artifact(artifact, ["install", "--harness", "opencode", "--home",
                                            str(profile_home), "--yes"], base, env, isolation)
        if "Installed 19 files." not in installed.stdout:
            raise VerificationError(f"unexpected install output: {installed.stdout!r}")
        profile = profile_home / ".config" / "opencode"
        files = [path for path in profile.rglob("*") if path.is_file()]
        if len(files) != 19:
            raise VerificationError(f"expected 19 installed files, found {len(files)}")
        repeat = run_artifact(artifact, ["install", "--harness", "opencode", "--home",
                                         str(profile_home), "--yes"], base, env, isolation)
        if "already installed and up to date" not in repeat.stdout:
            raise VerificationError("a repeated install was not reported as up to date")
        print("fake-profile install wrote 19 files and is idempotent")

        customized = profile / "skills" / "project-brain" / "SKILL.md"
        original = customized.read_bytes()
        before = profile_snapshot(profile)
        customized.write_bytes(b"# locally customized\n")
        conflict = run_artifact(artifact, ["install", "--harness", "opencode", "--home",
                                           str(profile_home), "--yes"], base, env, isolation,
                                check=False)
        if conflict.returncode == 0:
            raise VerificationError("a conflicting install was accepted")
        if "differ" not in (conflict.stdout + conflict.stderr):
            raise VerificationError("a conflicting install did not report the conflict")
        after = profile_snapshot(profile)
        if after != {**before, str(customized.relative_to(profile)): b"# locally customized\n"}:
            raise VerificationError("a refused install changed other files")
        customized.write_bytes(original)
        restored = run_artifact(artifact, ["install", "--harness", "opencode", "--home",
                                           str(profile_home), "--yes"], base, env, isolation)
        if "already installed and up to date" not in restored.stdout:
            raise VerificationError("the restored profile was not reported as up to date")
        shutil.rmtree(profile)
        rollback = run_artifact(artifact, ["install", "--harness", "opencode", "--home",
                                           str(profile_home), "--yes"], base, env, isolation)
        if "Installed 19 files." not in rollback.stdout:
            raise VerificationError("the rolled back install did not reinstall the assets")
        print("conflicting install refused without partial writes; rollback and repeat verified")

        for marker in ("alpha", "beta"):
            repository = synthetic_repository(base / f"repo-{marker}", marker)
            result = run_artifact(artifact, ["init"], repository, env, isolation)
            if "Initialized/adopted" not in result.stdout:
                raise VerificationError(f"init failed in {repository}: {result.stdout}")
            if not (repository / ".projectbrain.toml").is_file():
                raise VerificationError(f"init did not write a project file in {repository}")
            if not (repository / "knowledge").is_dir():
                raise VerificationError(f"init did not create the knowledge directory in {repository}")
            lint = run_artifact(artifact, ["lint"], repository, env, isolation)
            if "0 issue(s)" not in lint.stdout:
                raise VerificationError(f"lint reported issues in {repository}: {lint.stdout}")
        other = run_artifact(artifact, ["status"], base / "repo-alpha", env, isolation)
        if "repo-beta" in other.stdout:
            raise VerificationError("the first repository contains data from the second")
        print("two synthetic repositories initialized independently")

        print(f"artifact {artifact} sha256={digest}")
        print(f"verified target {manifest['target']['verified']}; other hosts unverified")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--artifact", help="verify an existing artifact instead of building one")
    parser.add_argument("--wheelhouse", help="wheelhouse to reuse for the build")
    parser.add_argument("--skip-rebuild", action="store_true",
                        help="skip the second build that proves reproducibility")
    options = parser.parse_args()
    try:
        verify(options.artifact, options.wheelhouse, options.skip_rebuild)
    except VerificationError as exc:
        print(f"packaging_lifecycle: {exc}", file=sys.stderr)
        return 1
    print("Packaging lifecycle passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

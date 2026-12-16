"""Unit checks for the no-user-pip packaging script.

These checks are offline: they read the pinned lock files and the Git history,
and they never build an artifact. The end-to-end artifact check lives in
`tests/packaging_lifecycle.py`.
"""

from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
BUILD_SCRIPT = PROJECT / "tools" / "build_pex.py"


def load_build_script():
    spec = importlib.util.spec_from_file_location("build_pex", BUILD_SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules["build_pex"] = module
    spec.loader.exec_module(module)
    return module


build_pex = load_build_script()


def version_tuple(value: str) -> tuple[int, ...]:
    parts = []
    for item in value.split("."):
        digits = "".join(character for character in item if character.isdigit())
        parts.append(int(digits) if digits else 0)
    return tuple(parts)


def satisfies(version: str, specifier: str) -> bool:
    """Check the simple specifier forms used by this project's dependencies."""
    for part in specifier.split(","):
        part = part.strip()
        if not part:
            continue
        operator = part[:2] if part[:2] in {">=", "<=", "==", "!="} else part[0]
        wanted = part[len(operator):]
        if operator == "==":
            if version_tuple(version) != version_tuple(wanted):
                return False
        elif operator == ">=":
            if version_tuple(version) < version_tuple(wanted):
                return False
        elif operator == "<=":
            if version_tuple(version) > version_tuple(wanted):
                return False
        elif operator == ">":
            if version_tuple(version) <= version_tuple(wanted):
                return False
        elif operator == "<":
            if version_tuple(version) >= version_tuple(wanted):
                return False
        else:
            raise AssertionError(f"unsupported specifier in tests: {part}")
    return True


class LockFileTests(unittest.TestCase):
    def test_runtime_lock_pins_the_declared_dependencies(self) -> None:
        pins = {pin.name: pin for pin in build_pex.parse_lock(build_pex.RUNTIME_LOCK)}
        declared = tomllib.loads((PROJECT / "pyproject.toml").read_text(encoding="utf-8"))
        for requirement in declared["project"]["dependencies"]:
            match = re.fullmatch(r"\s*(?P<name>[A-Za-z0-9._-]+)(?P<specifier>[<>=!~].*)?\s*",
                                 requirement)
            assert match is not None, f"cannot read the requirement {requirement!r}"
            name = match.group("name")
            self.assertIn(name, pins, f"{name} is not pinned in the runtime lock")
            self.assertTrue(satisfies(pins[name].version, match.group("specifier") or ""),
                            f"{pins[name].version} does not satisfy {requirement}")
        self.assertEqual(pins["questionary"].version, "2.1.1")

    def test_every_pin_has_a_sha256_hash(self) -> None:
        for lock in (build_pex.BUILD_LOCK, build_pex.RUNTIME_LOCK):
            for pin in build_pex.parse_lock(lock):
                self.assertTrue(pin.hashes, f"{pin.requirement} has no hash")
                for value in pin.hashes:
                    self.assertEqual(len(value), 64)
                    self.assertTrue(all(character in "0123456789abcdef" for character in value))

    def test_build_lock_pins_pex_and_the_build_backend(self) -> None:
        pins = {pin.name: pin for pin in build_pex.parse_lock(build_pex.BUILD_LOCK)}
        self.assertEqual(pins["pex"].version, "2.108.1")
        self.assertIn("setuptools", pins)
        self.assertIn("build", pins)

    def test_unsupported_lock_line_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "broken.lock"
            path.write_text("questionary>=2\n", encoding="utf-8")
            with self.assertRaises(build_pex.BuildError):
                build_pex.parse_lock(path)


class ChecksumTests(unittest.TestCase):
    def test_checksum_file_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "pb.pex"
            path.write_bytes(b"artifact")
            digest = build_pex.sha256_file(path)
            checksum = Path(temp) / "pb.pex.sha256"
            build_pex.write_checksum(checksum, digest, path.name)
            self.assertEqual(build_pex.read_checksum(checksum), (digest, path.name))

    def test_refuse_overwrite_keeps_existing_outputs(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            existing = Path(temp) / "pb.pex"
            existing.write_bytes(b"artifact")
            with self.assertRaises(build_pex.BuildError):
                build_pex.refuse_overwrite([existing], force=False)
            self.assertEqual(existing.read_bytes(), b"artifact")
            build_pex.refuse_overwrite([existing], force=True)
            self.assertEqual(existing.read_bytes(), b"artifact")


class WorkDirTests(unittest.TestCase):
    def test_existing_empty_work_dir_is_reused(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            work = Path(temp) / "work"
            work.mkdir()
            self.assertEqual(build_pex.prepare_work_dir(work), work.resolve())
            self.assertTrue(work.is_dir())

    def test_nonempty_work_dir_is_refused_and_untouched(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            work = Path(temp) / "work"
            work.mkdir()
            marker = work / "keep.txt"
            marker.write_text("user data\n", encoding="utf-8")
            with self.assertRaises(build_pex.BuildError):
                build_pex.prepare_work_dir(work)
            self.assertEqual(marker.read_text(encoding="utf-8"), "user data\n")

    def test_symlink_work_dir_is_refused_and_untouched(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "target"
            target.mkdir()
            marker = target / "keep.txt"
            marker.write_text("user data\n", encoding="utf-8")
            link = Path(temp) / "work-link"
            link.symlink_to(target, target_is_directory=True)
            with self.assertRaises(build_pex.BuildError):
                build_pex.prepare_work_dir(link)
            self.assertTrue(link.is_symlink())
            self.assertEqual(marker.read_text(encoding="utf-8"), "user data\n")

    def test_symlink_parent_work_dir_is_refused_and_untouched(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "target"
            target.mkdir()
            link = Path(temp) / "parent-link"
            link.symlink_to(target, target_is_directory=True)
            work = link / "work"
            with self.assertRaises(build_pex.BuildError):
                build_pex.prepare_work_dir(work)
            self.assertTrue(link.is_symlink())
            self.assertFalse((target / "work").exists())

    def test_file_work_dir_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            work = Path(temp) / "work"
            work.write_text("user data\n", encoding="utf-8")
            with self.assertRaises(build_pex.BuildError):
                build_pex.prepare_work_dir(work)
            self.assertEqual(work.read_text(encoding="utf-8"), "user data\n")

    def test_filesystem_setup_error_is_a_build_error(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            parent = Path(temp) / "parent"
            parent.write_text("user data\n", encoding="utf-8")
            with self.assertRaises(build_pex.BuildError):
                build_pex.prepare_work_dir(parent / "work")
            self.assertEqual(parent.read_text(encoding="utf-8"), "user data\n")

    def test_dangerous_work_dirs_are_refused(self) -> None:
        for path in (Path("/"), Path.home(), PROJECT):
            with self.subTest(path=path), self.assertRaises(build_pex.BuildError):
                build_pex.prepare_work_dir(path)


class SourceTests(unittest.TestCase):
    def test_export_matches_the_committed_tree(self) -> None:
        commit = build_pex.resolve_commit(PROJECT, "HEAD")
        listed = subprocess.run(["git", "-C", str(PROJECT), "ls-tree", "-r", "--name-only", commit],
                                text=True, capture_output=True, check=True).stdout.splitlines()
        with tempfile.TemporaryDirectory() as temp:
            destination = Path(temp) / "source"
            build_pex.export_source(PROJECT, commit, destination)
            exported = sorted(str(path.relative_to(destination))
                              for path in destination.rglob("*") if path.is_file())
            self.assertEqual(exported, sorted(listed))

    def test_source_date_epoch_is_the_commit_timestamp(self) -> None:
        commit = build_pex.resolve_commit(PROJECT, "HEAD")
        expected = subprocess.run(["git", "-C", str(PROJECT), "show", "-s", "--format=%ct", commit],
                                   text=True, capture_output=True, check=True).stdout.strip()
        self.assertEqual(build_pex.source_date_epoch(PROJECT, commit), int(expected))

    def test_build_python_is_pinned(self) -> None:
        self.assertEqual(build_pex.require_build_python((3, 11)), (3, 11))
        with self.assertRaises(build_pex.BuildError):
            build_pex.require_build_python((3, 12))

    def test_manifest_is_deterministic(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            artifact = Path(temp) / "pb.pex"
            artifact.write_bytes(b"artifact")
            arguments = {
                "artifact": artifact,
                "digest": build_pex.sha256_file(artifact),
                "commit": "0" * 40,
                "ref": "HEAD",
                "epoch": 1,
                "wheel_digest": "1" * 64,
                "tools": {"pex": "2.108.1"},
                "runtime": build_pex.parse_lock(build_pex.RUNTIME_LOCK),
                "python_version": "3.11.10",
            }
            first = json.dumps(build_pex.build_manifest(**arguments), sort_keys=True)
            second = json.dumps(build_pex.build_manifest(**arguments), sort_keys=True)
            self.assertEqual(first, second)
            self.assertEqual(build_pex.build_manifest(**arguments)["target"]["other_hosts"],
                             "unverified")


@unittest.skipUnless(sys.version_info[:2] == (3, 11), "the artifact is pinned to CPython 3.11")
class BuildCommandTests(unittest.TestCase):
    def test_existing_output_is_not_overwritten(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            out_dir = Path(temp) / "dist"
            out_dir.mkdir()
            artifact = out_dir / "pb.pex"
            artifact.write_bytes(b"previous artifact")
            result = subprocess.run(
                [sys.executable, str(BUILD_SCRIPT), "--out-dir", str(out_dir),
                 "--work-dir", str(Path(temp) / "work")],
                text=True, capture_output=True, check=False)
            self.assertEqual(result.returncode, 1)
            self.assertIn("refusing to overwrite", result.stderr)
            self.assertEqual(artifact.read_bytes(), b"previous artifact")

    def test_nonempty_work_dir_is_refused_and_untouched(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            work_dir = Path(temp) / "work"
            work_dir.mkdir()
            marker = work_dir / "keep.txt"
            marker.write_text("user data\n", encoding="utf-8")
            result = subprocess.run(
                [sys.executable, str(BUILD_SCRIPT), "--out-dir", str(Path(temp) / "dist"),
                 "--work-dir", str(work_dir)],
                text=True, capture_output=True, check=False)
            self.assertEqual(result.returncode, 1)
            self.assertIn("refusing non-empty work directory", result.stderr)
            self.assertEqual(marker.read_text(encoding="utf-8"), "user data\n")
            self.assertFalse((Path(temp) / "dist").exists())

    def test_overlapping_output_and_work_dirs_are_refused_without_changes(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            cases = {
                "equal": (base / "same", base / "same"),
                "work-inside-output": (base / "dist", base / "dist" / "work"),
                "output-inside-work": (base / "work" / "dist", base / "work"),
            }
            for name, (out_dir, work_dir) in cases.items():
                with self.subTest(case=name):
                    before = sorted(str(path.relative_to(base)) for path in base.rglob("*"))
                    result = subprocess.run(
                        [sys.executable, str(BUILD_SCRIPT), "--out-dir", str(out_dir),
                         "--work-dir", str(work_dir)],
                        text=True, capture_output=True, check=False)
                    self.assertEqual(result.returncode, 1)
                    self.assertIn("overlap", result.stderr)
                    after = sorted(str(path.relative_to(base)) for path in base.rglob("*"))
                    self.assertEqual(after, before)
                    self.assertFalse(out_dir.exists())
                    self.assertFalse(work_dir.exists())

    def test_current_working_directory_is_refused_in_distinct_cwd(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            cwd = base / "cwd"
            cwd.mkdir()
            out_dir = base / "dist"
            result = subprocess.run(
                [sys.executable, str(BUILD_SCRIPT), "--out-dir", str(out_dir),
                 "--work-dir", str(cwd)],
                cwd=str(cwd), text=True, capture_output=True, check=False)
            self.assertEqual(result.returncode, 1)
            self.assertIn("refusing dangerous work directory", result.stderr)
            self.assertEqual(list(cwd.iterdir()), [])
            self.assertFalse(out_dir.exists())


if __name__ == "__main__":
    unittest.main()

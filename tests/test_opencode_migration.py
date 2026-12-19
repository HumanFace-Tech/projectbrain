"""Explicit OpenCode asset migration in disposable fake homes only."""

from __future__ import annotations

import contextlib
import errno
import hashlib
import io
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from projectbrain.cli import main
from projectbrain.errors import ProjectBrainError
from projectbrain.install_migration import (
    BACKUP_MANIFEST,
    BACKUP_PREFIX,
    LOCK_NAME,
    MigrationError,
    apply_migration,
    migration_plan,
)
from projectbrain.installer import ASSETS, install_plan

SENTINEL = "OLD-OPENCODE-SENTINEL-CONTENT"


class OpenCodeMigrationCase(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(prefix="pb-opencode-migration-")
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.home = self.base / "home"
        self.home.mkdir()
        self.profile = self.home / ".config/opencode"
        self.environment = patch.dict(os.environ, {
            "HOME": str(self.home),
            "CLAUDE_CONFIG_DIR": "",
            "XDG_CONFIG_HOME": str(self.base / "xdg"),
            "OPENCODE_CONFIG_DIR": "",
        })
        self.environment.start()
        self.addCleanup(self.environment.stop)

    def cli(self, *args: str) -> tuple[int, str]:
        stream = io.StringIO()
        with contextlib.redirect_stdout(stream), contextlib.redirect_stderr(stream):
            code = main(list(args))
        return code, stream.getvalue()

    def install_args(self, *extra: str) -> list[str]:
        return [
            "install",
            "--harness",
            "opencode",
            "--home",
            str(self.home),
            *extra,
        ]

    def write_profile(self, relative: Path | str, text: str, mode: int | None = None) -> Path:
        target = self.profile / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        if mode is not None:
            os.chmod(target, mode)
        return target

    def seed_all_managed(
        self, overrides: dict[Path, str | None] | None = None
    ) -> dict[Path, Path]:
        overrides = overrides or {}
        sources: dict[Path, Path] = {}
        for source, destination in install_plan("opencode", self.home).files:
            relative = destination.relative_to(self.profile)
            value = overrides.get(relative)
            if value is None and relative in overrides:
                continue
            destination.parent.mkdir(parents=True, exist_ok=True)
            if value is None:
                destination.write_bytes(source.read_bytes())
            else:
                destination.write_text(value, encoding="utf-8")
            sources[relative] = source
        return sources

    def tree_snapshot(self, root: Path) -> dict[str, tuple[object, ...]]:
        if not root.exists() and not root.is_symlink():
            return {}
        result: dict[str, tuple[object, ...]] = {}
        for item in sorted(root.rglob("*")):
            relative = item.relative_to(root).as_posix()
            info = item.lstat()
            if stat.S_ISLNK(info.st_mode):
                result[relative] = ("symlink", os.readlink(item))
            elif stat.S_ISDIR(info.st_mode):
                result[relative] = ("dir", stat.S_IMODE(info.st_mode))
            else:
                result[relative] = (
                    "file",
                    item.read_bytes(),
                    stat.S_IMODE(info.st_mode),
                    info.st_mtime_ns,
                )
        return result

    def backup_dirs(self) -> list[Path]:
        return sorted(self.profile.glob(f"{BACKUP_PREFIX}*"))

    def assert_no_temps(self) -> None:
        if not self.profile.exists():
            return
        self.assertEqual(list(self.profile.rglob(".projectbrain-*.tmp")), [])

    def test_dry_run_reports_migration_and_creates_nothing(self) -> None:
        self.write_profile("commands/curate.md", SENTINEL + "-command\n", 0o600)
        self.write_profile("agents/project-brain-curator.md", SENTINEL + "-curator\n")
        self.write_profile("opencode.json", '{"keep": true}\n', 0o600)
        before = self.tree_snapshot(self.profile)

        code, output = self.cli(*self.install_args("--migrate", "--dry-run"))
        self.assertEqual(code, 0, output)
        self.assertIn("2 installed files differ from this version.", output)
        self.assertIn(str(self.profile / "commands/curate.md"), output)
        self.assertIn(str(self.profile / "agents/project-brain-curator.md"), output)
        self.assertIn("Migration will back up 2 differing files before replacement.", output)
        self.assertIn("Dry run; no files created.", output)
        self.assertNotIn("Refusing to overwrite", output)
        self.assertNotIn(SENTINEL, output)
        self.assertEqual(self.tree_snapshot(self.profile), before)
        self.assertEqual(self.backup_dirs(), [])
        self.assertFalse((self.profile / LOCK_NAME).exists())
        self.assertFalse((self.profile / "agents/project-brain.md").exists())

    def test_migrate_requires_explicit_supported_harness(self) -> None:
        code, output = self.cli(
            "install", "--migrate", "--home", str(self.home), "--yes"
        )
        self.assertEqual(code, 1)
        self.assertIn("--migrate requires an explicit --harness", output)
        self.assertEqual(list(self.home.iterdir()), [])

        code, output = self.cli(
            "install", "--harness", "hermes", "--migrate",
            "--home", str(self.home), "--yes",
        )
        self.assertEqual(code, 1)
        self.assertIn("only supported for --harness", output)
        self.assertEqual(list(self.home.iterdir()), [])

    def test_normal_yes_still_refuses_conflicts(self) -> None:
        conflict = self.write_profile("commands/curate.md", SENTINEL + "\n")
        before = self.tree_snapshot(self.profile)
        code, output = self.cli(*self.install_args("--yes"))
        self.assertEqual(code, 1)
        self.assertIn("Refusing to overwrite differing files", output)
        self.assertNotIn(SENTINEL, output)
        self.assertEqual(conflict.read_text(encoding="utf-8"), SENTINEL + "\n")
        self.assertEqual(self.tree_snapshot(self.profile), before)
        self.assertEqual(self.backup_dirs(), [])

    def test_confirmation_is_specific_and_noninteractive_requires_yes(self) -> None:
        conflict = self.write_profile("agents/project-brain-curator.md", SENTINEL + "\n")
        before = self.tree_snapshot(self.profile)
        code, output = self.cli(*self.install_args("--migrate"))
        self.assertEqual(code, 1)
        self.assertIn("confirmation requires an interactive terminal", output)
        self.assertEqual(self.tree_snapshot(self.profile), before)
        self.assertEqual(self.backup_dirs(), [])

        questions: list[str] = []

        def decline(question: str) -> bool:
            questions.append(question)
            return False

        with patch("projectbrain.cli.confirm", side_effect=decline):
            code, output = self.cli(*self.install_args("--migrate"))
        self.assertEqual(code, 0, output)
        self.assertIn("Cancelled.", output)
        self.assertEqual(len(questions), 1)
        self.assertIn("Back up and replace 1 differing OpenCode asset", questions[0])
        self.assertNotIn(SENTINEL, questions[0])
        self.assertEqual(conflict.read_text(encoding="utf-8"), SENTINEL + "\n")
        self.assertEqual(self.backup_dirs(), [])

    def test_yes_missing_only_installs_files_without_backup(self) -> None:
        self.assertFalse(self.profile.exists())
        expected = {
            destination.relative_to(self.profile): source.read_bytes()
            for source, destination in install_plan("opencode", self.home).files
        }

        code, output = self.cli(*self.install_args("--migrate", "--yes"))
        self.assertEqual(code, 0, output)
        self.assertIn(
            "Migration plan: 0 differing file(s) backed up and replaced; "
            f"{len(expected)} missing file(s) installed.",
            output,
        )
        self.assertIn(
            f"Migrated {len(expected)} files (0 replaced, {len(expected)} created).",
            output,
        )
        self.assertNotIn("Backups saved to:", output)
        for relative, content in expected.items():
            destination = self.profile / relative
            self.assertTrue(destination.is_file(), relative)
            self.assertEqual(destination.read_bytes(), content, relative)
            self.assertFalse(destination.is_symlink())
        self.assertEqual(stat.S_IMODE(self.profile.stat().st_mode), 0o700)
        self.assertEqual(self.backup_dirs(), [])
        self.assert_no_temps()

    def test_yes_migrates_legacy_assets_with_recoverable_backups(self) -> None:
        command = Path("commands/curate.md")
        curator = Path("agents/project-brain-curator.md")
        new_agent = Path("agents/project-brain.md")
        self.seed_all_managed({
            command: SENTINEL + "-command\n",
            curator: SENTINEL + "-curator\n",
            new_agent: None,
        })
        command_path = self.profile / command
        curator_path = self.profile / curator
        os.chmod(command_path, 0o640)
        os.chmod(curator_path, 0o600)
        identical_path = self.profile / "skills/project-brain/SKILL.md"
        identical_before = (
            identical_path.read_bytes(),
            stat.S_IMODE(identical_path.stat().st_mode),
            identical_path.stat().st_mtime_ns,
        )
        unrelated = [
            self.write_profile("opencode.json", '{"theme": "operator-owned"}\n', 0o600),
            self.write_profile("notes.md", "human notes\n", 0o640),
            self.write_profile("commands/legacy.md", "legacy command\n"),
            self.write_profile("agents/other.md", "other agent\n"),
            self.write_profile("skills/other/SKILL.md", "unknown skill\n"),
        ]
        unrelated_before = {
            path: (path.read_bytes(), stat.S_IMODE(path.stat().st_mode),
                   path.stat().st_mtime_ns)
            for path in unrelated
        }

        code, output = self.cli(*self.install_args("--migrate", "--yes"))
        self.assertEqual(code, 0, output)
        self.assertIn("Migrated 3 files (2 replaced, 1 created).", output)
        self.assertIn("Backups saved to:", output)
        self.assertNotIn(SENTINEL, output)

        expected = {
            destination.relative_to(self.profile): source.read_bytes()
            for source, destination in install_plan("opencode", self.home).files
        }
        for relative, content in expected.items():
            destination = self.profile / relative
            self.assertTrue(destination.is_file(), relative)
            self.assertEqual(destination.read_bytes(), content, relative)
            self.assertFalse(destination.is_symlink())
        self.assertEqual(stat.S_IMODE(command_path.stat().st_mode), 0o640)
        self.assertEqual(stat.S_IMODE(curator_path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE((self.profile / new_agent).stat().st_mode), 0o600)
        self.assertEqual(
            (identical_path.read_bytes(), stat.S_IMODE(identical_path.stat().st_mode),
             identical_path.stat().st_mtime_ns),
            identical_before,
        )
        for path in unrelated:
            self.assertEqual(
                (path.read_bytes(), stat.S_IMODE(path.stat().st_mode),
                 path.stat().st_mtime_ns),
                unrelated_before[path],
            )

        backups = self.backup_dirs()
        self.assertEqual(len(backups), 1)
        backup = backups[0]
        self.assertIn(str(backup), output)
        self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o700)
        manifest_path = backup / BACKUP_MANIFEST
        self.assertEqual(stat.S_IMODE(manifest_path.stat().st_mode), 0o600)
        manifest_text = manifest_path.read_text(encoding="utf-8")
        self.assertNotIn(SENTINEL, manifest_text)
        manifest = json.loads(manifest_text)
        self.assertEqual(manifest["version"], 1)
        self.assertEqual(manifest["harness"], "opencode")
        entries = {entry["path"]: entry for entry in manifest["files"]}
        self.assertEqual(set(entries), {command.as_posix(), curator.as_posix()})
        for relative, mode, original in (
            (command, 0o640, SENTINEL + "-command\n"),
            (curator, 0o600, SENTINEL + "-curator\n"),
        ):
            entry = entries[relative.as_posix()]
            self.assertEqual(entry["mode"], mode)
            self.assertEqual(entry["mode_octal"], f"{mode:04o}")
            self.assertEqual(entry["size"], len(original.encode()))
            self.assertEqual(
                entry["sha256"], hashlib.sha256(original.encode()).hexdigest()
            )
            backup_file = backup / entry["backup"]
            self.assertEqual(stat.S_IMODE(backup_file.stat().st_mode), 0o600)
            self.assertEqual(backup_file.read_text(encoding="utf-8"), original)
            restored = self.base / f"restored-{relative.name}"
            restored.write_bytes(backup_file.read_bytes())
            os.chmod(restored, int(entry["mode_octal"], 8))
            self.assertEqual(restored.read_text(encoding="utf-8"), original)
            self.assertEqual(stat.S_IMODE(restored.stat().st_mode), mode)
        self.assert_no_temps()
        if (self.profile / LOCK_NAME).exists():
            self.assertEqual(
                stat.S_IMODE((self.profile / LOCK_NAME).stat().st_mode), 0o600
            )

        code, output = self.cli(*self.install_args("--migrate", "--yes"))
        self.assertEqual(code, 0, output)
        self.assertIn("already installed and up to date", output)
        self.assertEqual(self.backup_dirs(), [backups[0]])

    def test_partial_failure_retains_integrity_backups_without_rollback(self) -> None:
        command = Path("commands/curate.md")
        curator = Path("agents/project-brain-curator.md")
        self.seed_all_managed({
            command: SENTINEL + "-command\n",
            curator: SENTINEL + "-curator\n",
        })
        command_path = self.profile / command
        curator_path = self.profile / curator
        migration = migration_plan(install_plan("opencode", self.home))
        real_replace = os.replace
        calls = {"count": 0}

        def fail_second(src: object, dst: object) -> None:
            if Path(str(dst)).name == BACKUP_MANIFEST:
                real_replace(src, dst)
                return
            calls["count"] += 1
            if calls["count"] == 1:
                real_replace(src, dst)
                return
            raise OSError(errno.EIO, "simulated replace failure")

        with (
            patch("projectbrain.install_migration.os.replace", side_effect=fail_second),
            self.assertRaises(MigrationError) as raised,
        ):
            apply_migration(migration, confirmed=True)
        message = str(raised.exception)
        self.assertIn("Backups retained at", message)
        self.assertIn("manifest:", message)
        self.assertIn("partial status: 1 of 2 files published", message)
        self.assertIn("no automatic rollback", message)
        self.assertNotIn(SENTINEL, message)

        backups = self.backup_dirs()
        self.assertEqual(len(backups), 1)
        backup = backups[0]
        manifest = json.loads((backup / BACKUP_MANIFEST).read_text(encoding="utf-8"))
        entries = {entry["path"]: entry for entry in manifest["files"]}
        self.assertEqual(set(entries), {command.as_posix(), curator.as_posix()})
        for relative, original in (
            (command, SENTINEL + "-command\n"),
            (curator, SENTINEL + "-curator\n"),
        ):
            backup_file = backup / entries[relative.as_posix()]["backup"]
            payload = backup_file.read_bytes()
            self.assertEqual(payload, original.encode())
            self.assertEqual(
                hashlib.sha256(payload).hexdigest(),
                entries[relative.as_posix()]["sha256"],
            )
        self.assertEqual(
            command_path.read_bytes(),
            (ASSETS / "opencode/commands/curate.md").read_bytes(),
        )
        self.assertEqual(curator_path.read_text(encoding="utf-8"), SENTINEL + "-curator\n")
        self.assertNotEqual(
            curator_path.read_bytes(),
            (ASSETS / "opencode/agents/project-brain-curator.md").read_bytes(),
        )
        self.assert_no_temps()

    def test_backup_failure_changes_no_target_and_retains_incomplete_backup(self) -> None:
        command = Path("commands/curate.md")
        self.seed_all_managed({command: SENTINEL + "-command\n"})
        target = self.profile / command
        migration = migration_plan(install_plan("opencode", self.home))
        with (
            patch(
                "projectbrain.install_migration.os.fsync",
                side_effect=OSError(errno.EIO, "simulated fsync failure"),
            ),
            self.assertRaises(MigrationError) as raised,
        ):
            apply_migration(migration, confirmed=True)
        message = str(raised.exception)
        self.assertIn("migration failed during backup", message)
        self.assertIn("Incomplete backups retained at", message)
        self.assertIn("partial status: backup incomplete, 0 of 1 files published", message)
        self.assertNotIn(SENTINEL, message)
        backups = self.backup_dirs()
        self.assertEqual(len(backups), 1)
        self.assertIn(str(backups[0]), message)
        self.assertFalse((backups[0] / BACKUP_MANIFEST).exists())
        self.assertEqual(target.read_text(encoding="utf-8"), SENTINEL + "-command\n")
        self.assert_no_temps()

    def test_interrupt_reports_backup_and_partial_status_with_exit_130(self) -> None:
        command = Path("commands/curate.md")
        curator = Path("agents/project-brain-curator.md")
        self.seed_all_managed({
            command: SENTINEL + "-command\n",
            curator: SENTINEL + "-curator\n",
        })
        real_replace = os.replace
        calls = {"count": 0}

        def interrupt_second(src: object, dst: object) -> None:
            if Path(str(dst)).name == BACKUP_MANIFEST:
                real_replace(src, dst)
                return
            calls["count"] += 1
            if calls["count"] == 1:
                real_replace(src, dst)
                return
            raise KeyboardInterrupt()

        with patch(
            "projectbrain.install_migration.os.replace",
            side_effect=interrupt_second,
        ):
            code, output = self.cli(*self.install_args("--migrate", "--yes"))
        self.assertEqual(code, 130, output)
        self.assertIn("pb: migration failed", output)
        self.assertIn("Backups retained at", output)
        self.assertIn("partial status: 1 of 2 files published", output)
        self.assertIn("no automatic rollback", output)
        self.assertNotIn(SENTINEL, output)
        backups = self.backup_dirs()
        self.assertEqual(len(backups), 1)
        self.assertIn(str(backups[0]), output)
        self.assertTrue((backups[0] / BACKUP_MANIFEST).is_file())
        self.assert_no_temps()

    def test_preflight_rejects_unsafe_target_and_changed_preview(self) -> None:
        outside = self.base / "outside.md"
        outside.write_text("outside\n", encoding="utf-8")
        target = self.profile / "commands/curate.md"
        target.parent.mkdir(parents=True)
        target.symlink_to(outside)
        with self.assertRaisesRegex(ProjectBrainError, "symlink"):
            migration_plan(install_plan("opencode", self.home))
        self.assertEqual(outside.read_text(encoding="utf-8"), "outside\n")
        target.unlink()

        target.write_text(SENTINEL + "\n", encoding="utf-8")
        migration = migration_plan(install_plan("opencode", self.home))
        target.write_text(SENTINEL + "-changed\n", encoding="utf-8")
        with self.assertRaisesRegex(MigrationError, "managed destination changed since preview"):
            apply_migration(migration, confirmed=True)
        self.assertEqual(target.read_text(encoding="utf-8"), SENTINEL + "-changed\n")
        self.assertEqual(self.backup_dirs(), [])
        self.assertFalse((self.profile / LOCK_NAME).exists())


if __name__ == "__main__":
    unittest.main()

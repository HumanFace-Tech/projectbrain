"""Explicit Claude asset migration in disposable fake homes only."""

from __future__ import annotations

import contextlib
import errno
import fcntl
import hashlib
import io
import json
import os
import shutil
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from projectbrain import install_migration
from projectbrain.cli import main
from projectbrain.errors import ProjectBrainError
from projectbrain.install_migration import (
    BACKUP_MANIFEST,
    BACKUP_PREFIX,
    LOCK_NAME,
    MAX_SNAPSHOT_BYTES,
    MigrationError,
    MigrationInterrupted,
    apply_migration,
    migration_confirmation,
    migration_plan,
)
from projectbrain.installer import ASSETS, install_plan, literal_text

SENTINEL = "OLD-HAND-MADE-SENTINEL-CONTENT"


def claude_relative_files() -> list[Path]:
    shared = ASSETS / "skills" / "project-brain"
    files = [
        Path("skills/project-brain") / path.relative_to(shared)
        for path in sorted(shared.rglob("*"))
        if path.is_file()
    ]
    files.extend([
        Path("skills/curate/SKILL.md"),
        Path("agents/project-brain-curator.md"),
    ])
    return files


class ClaudeMigrationCase(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(prefix="pb-claude-migration-")
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.home = self.base / "home"
        self.home.mkdir()
        self.profile = self.home / ".claude"
        self.environment = patch.dict(os.environ, {
            "HOME": str(self.home),
            "CLAUDE_CONFIG_DIR": "",
            "XDG_CONFIG_HOME": str(self.base / "xdg"),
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
            "claude",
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
        for source, destination in install_plan("claude", self.home).files:
            relative = destination.relative_to(self.home / ".claude")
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
        self.write_profile("skills/curate/SKILL.md", SENTINEL + "\n", 0o600)
        self.write_profile("settings.json", '{"keep": true}\n', 0o600)
        self.write_profile("commands/curate.md", "old command\n")
        before = self.tree_snapshot(self.profile)

        code, output = self.cli(*self.install_args("--migrate", "--dry-run"))
        self.assertEqual(code, 0, output)
        self.assertIn("1 installed files differ from this version.", output)
        self.assertIn(str(self.profile / "skills/curate/SKILL.md"), output)
        self.assertIn("Migration will back up 1 differing files before replacement.", output)
        self.assertIn("Dry run; no files created.", output)
        self.assertNotIn("Refusing to overwrite", output)
        self.assertNotIn(SENTINEL, output)
        self.assertEqual(self.tree_snapshot(self.profile), before)
        self.assertEqual(self.backup_dirs(), [])
        self.assertFalse((self.profile / LOCK_NAME).exists())
        self.assertFalse((self.profile / "agents/project-brain-curator.md").exists())

    def test_migrate_requires_explicit_claude_harness(self) -> None:
        code, output = self.cli(
            "install", "--migrate", "--home", str(self.home), "--yes"
        )
        self.assertEqual(code, 1)
        self.assertIn("--migrate requires an explicit --harness claude", output)
        self.assertEqual(list(self.home.iterdir()), [])

        code, output = self.cli(
            "install", "--harness", "opencode", "--migrate",
            "--home", str(self.home), "--yes",
        )
        self.assertEqual(code, 1)
        self.assertIn("only supported for --harness claude", output)
        self.assertEqual(list(self.home.iterdir()), [])

    def test_normal_yes_still_refuses_conflicts(self) -> None:
        conflict = self.write_profile("skills/curate/SKILL.md", SENTINEL + "\n")
        before = self.tree_snapshot(self.profile)
        code, output = self.cli(*self.install_args("--yes"))
        self.assertEqual(code, 1)
        self.assertIn("Refusing to overwrite differing files", output)
        self.assertNotIn(SENTINEL, output)
        self.assertEqual(conflict.read_text(encoding="utf-8"), SENTINEL + "\n")
        self.assertEqual(self.tree_snapshot(self.profile), before)
        self.assertEqual(self.backup_dirs(), [])

    def test_confirmation_is_specific_and_noninteractive_requires_yes(self) -> None:
        conflict = self.write_profile("skills/curate/SKILL.md", SENTINEL + "\n")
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
        self.assertIn("Back up and replace 1 differing", questions[0])
        self.assertNotIn(SENTINEL, questions[0])
        self.assertEqual(conflict.read_text(encoding="utf-8"), SENTINEL + "\n")
        self.assertEqual(self.backup_dirs(), [])

    def test_yes_migrates_with_private_recoverable_backups_and_preserves_other_files(self) -> None:
        relative = claude_relative_files()
        differing = Path("skills/curate/SKILL.md")
        identical = Path("skills/project-brain/SKILL.md")
        conflict = self.write_profile(differing, SENTINEL + "\n", 0o640)
        identical_path = self.write_profile(
            identical,
            (ASSETS / "skills/project-brain/SKILL.md").read_text(encoding="utf-8"),
            0o600,
        )
        unrelated = [
            self.write_profile("settings.json", '{"keep": true}\n', 0o600),
            self.write_profile("notes.md", "human notes\n", 0o640),
            self.write_profile("commands/curate.md", "old claude command\n"),
            self.write_profile("skills/other/SKILL.md", "unknown skill\n"),
            self.write_profile("skills/project-brain/extra.md", "unknown extra\n"),
        ]
        identical_before = (
            identical_path.read_bytes(),
            stat.S_IMODE(identical_path.stat().st_mode),
            identical_path.stat().st_mtime_ns,
        )
        unrelated_before = {
            path: (path.read_bytes(), stat.S_IMODE(path.stat().st_mode),
                   path.stat().st_mtime_ns)
            for path in unrelated
        }

        code, output = self.cli(*self.install_args("--migrate", "--yes"))
        self.assertEqual(code, 0, output)
        self.assertIn("Migrated", output)
        self.assertIn("Backups saved to:", output)
        self.assertNotIn(SENTINEL, output)

        plan = install_plan("claude", self.home)
        expected_sources = {
            destination.relative_to(self.profile): source
            for source, destination in plan.files
        }
        for item in relative:
            destination = self.profile / item
            self.assertTrue(destination.is_file(), item)
            self.assertEqual(destination.read_bytes(), expected_sources[item].read_bytes())
            self.assertFalse(destination.is_symlink())
        self.assertEqual(conflict.read_bytes(), expected_sources[differing].read_bytes())
        self.assertEqual(stat.S_IMODE(conflict.stat().st_mode), 0o640)
        self.assertEqual((conflict.stat().st_mode & 0o777), 0o640)
        new_missing = self.profile / "agents/project-brain-curator.md"
        self.assertEqual(stat.S_IMODE(new_missing.stat().st_mode), 0o600)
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
        self.assertEqual(manifest["harness"], "claude")
        self.assertEqual(len(manifest["files"]), 1)
        entry = manifest["files"][0]
        self.assertEqual(entry["path"], differing.as_posix())
        self.assertEqual(entry["mode"], 0o640)
        self.assertEqual(entry["mode_octal"], "0640")
        self.assertEqual(entry["size"], len((SENTINEL + "\n").encode()))
        self.assertEqual(
            entry["sha256"], hashlib.sha256((SENTINEL + "\n").encode()).hexdigest()
        )
        backup_file = backup / entry["backup"]
        self.assertEqual(stat.S_IMODE(backup_file.stat().st_mode), 0o600)
        self.assertEqual(backup_file.read_text(encoding="utf-8"), SENTINEL + "\n")
        # Manual recovery from the manifest restores content and mode.
        restored = self.base / "restored-skill.md"
        restored.write_bytes(backup_file.read_bytes())
        os.chmod(restored, int(entry["mode_octal"], 8))
        self.assertEqual(restored.read_text(encoding="utf-8"), SENTINEL + "\n")
        self.assertEqual(stat.S_IMODE(restored.stat().st_mode), 0o640)
        self.assert_no_temps()
        if (self.profile / LOCK_NAME).exists():
            self.assertEqual(
                stat.S_IMODE((self.profile / LOCK_NAME).stat().st_mode), 0o600
            )

    def test_repeated_migrations_use_unique_backup_dirs_and_idempotent_up_to_date(self) -> None:
        self.seed_all_managed({Path("skills/curate/SKILL.md"): SENTINEL + "-one\n"})
        code, output = self.cli(*self.install_args("--migrate", "--yes"))
        self.assertEqual(code, 0, output)
        first = self.backup_dirs()
        self.assertEqual(len(first), 1)

        conflict = self.profile / "skills/curate/SKILL.md"
        conflict.write_text(SENTINEL + "-two\n", encoding="utf-8")
        code, output = self.cli(*self.install_args("--migrate", "--yes"))
        self.assertEqual(code, 0, output)
        backups = self.backup_dirs()
        self.assertEqual(len(backups), 2)
        second = next(path for path in backups if path != first[0])
        self.assertNotEqual(first[0], second)
        self.assertEqual(
            (second / "files/skills/curate/SKILL.md").read_text(encoding="utf-8"),
            SENTINEL + "-two\n",
        )

        code, output = self.cli(*self.install_args("--migrate", "--yes"))
        self.assertEqual(code, 0, output)
        self.assertIn("already installed and up to date", output)
        self.assertEqual(self.backup_dirs(), sorted([first[0], second]))

    def test_missing_only_migration_installs_without_backups(self) -> None:
        code, output = self.cli(*self.install_args("--migrate", "--yes"))
        self.assertEqual(code, 0, output)
        self.assertNotIn("Backups saved to:", output)
        for source, destination in install_plan("claude", self.home).files:
            self.assertEqual(destination.read_bytes(), source.read_bytes())
            self.assertEqual(stat.S_IMODE(destination.stat().st_mode), 0o600)
        self.assertEqual(self.backup_dirs(), [])
        self.assert_no_temps()

    def test_alias_retarget_fails_before_any_write(self) -> None:
        original = self.base / "claude-a"
        replacement = self.base / "claude-b"
        original.mkdir()
        replacement.mkdir()
        (self.home / ".claude").symlink_to(original, target_is_directory=True)
        conflict = original / "skills/curate/SKILL.md"
        conflict.parent.mkdir(parents=True)
        conflict.write_text(SENTINEL + "\n", encoding="utf-8")
        conflict_before = conflict.read_bytes()
        replacement_before = self.tree_snapshot(replacement)

        plan = install_plan("claude", self.home)
        migration = migration_plan(plan)
        link = self.home / ".claude"
        link.unlink()
        link.symlink_to(replacement, target_is_directory=True)
        with self.assertRaisesRegex(MigrationError, "profile target changed since preview"):
            apply_migration(migration, confirmed=True)
        self.assertEqual(conflict.read_bytes(), conflict_before)
        self.assertEqual(self.tree_snapshot(replacement), replacement_before)
        self.assertEqual(list(original.glob(f"{BACKUP_PREFIX}*")), [])
        self.assertFalse((original / LOCK_NAME).exists())
        self.assertEqual(list(replacement.glob(f"{BACKUP_PREFIX}*")), [])

        link.unlink()
        link.symlink_to(original, target_is_directory=True)
        questions: list[str] = []

        def retarget(question: str) -> bool:
            questions.append(question)
            link.unlink()
            link.symlink_to(replacement, target_is_directory=True)
            return True

        with patch("projectbrain.cli.confirm", side_effect=retarget):
            code, output = self.cli(*self.install_args("--migrate"))
        self.assertEqual(code, 1)
        self.assertIn("profile target changed since preview", output)
        self.assertEqual(conflict.read_bytes(), conflict_before)
        self.assertEqual(self.tree_snapshot(replacement), replacement_before)
        self.assertEqual(len(questions), 1)

    def test_target_symlink_hardlink_special_and_parent_symlink_fail_closed(self) -> None:
        outside = self.base / "outside"
        outside.mkdir()
        outside_file = outside / "outside.md"
        outside_file.write_text("outside\n", encoding="utf-8")
        conflict = self.profile / "skills/curate/SKILL.md"
        conflict.parent.mkdir(parents=True)

        def assert_rejected(pattern: str) -> None:
            before = self.tree_snapshot(outside)
            with self.assertRaisesRegex(ProjectBrainError, pattern):
                migration_plan(install_plan("claude", self.home))
            self.assertEqual(self.tree_snapshot(outside), before)
            self.assertEqual(self.backup_dirs(), [])
            self.assertFalse((self.profile / LOCK_NAME).exists())

        conflict.symlink_to(outside_file)
        assert_rejected("symlink")
        conflict.unlink()

        os.link(outside_file, conflict)
        assert_rejected("hard links")
        conflict.unlink()

        os.mkfifo(conflict)
        assert_rejected("regular file")
        conflict.unlink()

        conflict.parent.rmdir()
        (self.profile / "skills").rmdir()
        (self.profile / "skills").symlink_to(outside, target_is_directory=True)
        assert_rejected("symlink")
        (self.profile / "skills").unlink()
        self.assertFalse((self.profile / "skills/curate/SKILL.md").exists())

    def test_source_hardlink_fails_closed(self) -> None:
        assets = self.base / "assets-copy"
        shutil.copytree(ASSETS, assets)
        first = assets / "skills/project-brain/SKILL.md"
        second = assets / "skills/project-brain/templates/component.md"
        second.unlink()
        os.link(first, second)
        with (
            patch("projectbrain.installer.ASSETS", assets),
            self.assertRaisesRegex(ProjectBrainError, "hard links"),
        ):
            migration_plan(install_plan("claude", self.home))
        self.assertEqual(list(self.home.iterdir()), [])

    def test_target_content_mode_and_source_changes_are_revalidated(self) -> None:
        conflict = self.write_profile("skills/curate/SKILL.md", SENTINEL + "\n", 0o600)

        migration = migration_plan(install_plan("claude", self.home))
        conflict.write_text(SENTINEL + "-changed\n", encoding="utf-8")
        with self.assertRaisesRegex(MigrationError, "managed destination changed since preview"):
            apply_migration(migration, confirmed=True)
        self.assertEqual(conflict.read_text(encoding="utf-8"), SENTINEL + "-changed\n")
        self.assertEqual(self.backup_dirs(), [])
        self.assertFalse((self.profile / LOCK_NAME).exists())

        conflict.write_text(SENTINEL + "\n", encoding="utf-8")
        os.chmod(conflict, 0o600)
        migration = migration_plan(install_plan("claude", self.home))
        os.chmod(conflict, 0o640)
        with self.assertRaisesRegex(MigrationError, "managed destination changed since preview"):
            apply_migration(migration, confirmed=True)
        self.assertEqual(stat.S_IMODE(conflict.stat().st_mode), 0o640)
        self.assertEqual(self.backup_dirs(), [])

        assets = self.base / "assets-copy"
        shutil.copytree(ASSETS, assets)
        with patch("projectbrain.installer.ASSETS", assets):
            migration = migration_plan(install_plan("claude", self.home))
        source = assets / "skills/project-brain/SKILL.md"
        source.write_text("changed bundled asset\n", encoding="utf-8")
        with self.assertRaisesRegex(MigrationError, "bundled asset changed since preview"):
            apply_migration(migration, confirmed=True)
        self.assertEqual(conflict.read_text(encoding="utf-8"), SENTINEL + "\n")
        self.assertEqual(self.backup_dirs(), [])

    def test_previous_missing_target_appearing_fails_without_clobber(self) -> None:
        conflict = self.write_profile("skills/curate/SKILL.md", SENTINEL + "\n")
        missing = self.profile / "agents/project-brain-curator.md"
        migration = migration_plan(install_plan("claude", self.home))
        missing.parent.mkdir(parents=True)
        missing.write_text("appeared\n", encoding="utf-8")
        with self.assertRaisesRegex(MigrationError, "appeared since preview"):
            apply_migration(migration, confirmed=True)
        self.assertEqual(conflict.read_text(encoding="utf-8"), SENTINEL + "\n")
        self.assertEqual(missing.read_text(encoding="utf-8"), "appeared\n")
        self.assertEqual(self.backup_dirs(), [])
        self.assertFalse((self.profile / LOCK_NAME).exists())

        missing.unlink()
        migration = migration_plan(install_plan("claude", self.home))
        original_backup = install_migration._write_backup

        def backup_then_appear(*args: object, **kwargs: object) -> Path:
            manifest = original_backup(*args, **kwargs)
            missing.parent.mkdir(parents=True, exist_ok=True)
            missing.write_text("appeared during migration\n", encoding="utf-8")
            return manifest

        with (
            patch(
                "projectbrain.install_migration._write_backup",
                side_effect=backup_then_appear,
            ),
            self.assertRaises(MigrationError) as raised,
        ):
            apply_migration(migration, confirmed=True)
        message = str(raised.exception)
        self.assertIn("Backups retained at", message)
        self.assertIn("partial status: 0 of", message)
        self.assertNotIn(SENTINEL, message)
        self.assertEqual(conflict.read_text(encoding="utf-8"), SENTINEL + "\n")
        self.assertEqual(missing.read_text(encoding="utf-8"), "appeared during migration\n")
        backups = self.backup_dirs()
        self.assertEqual(len(backups), 1)
        self.assertIn(str(backups[0]), message)
        self.assertTrue((backups[0] / BACKUP_MANIFEST).is_file())
        self.assert_no_temps()

    def test_concurrent_profile_lock_fails_closed_without_writes(self) -> None:
        conflict = self.write_profile("skills/curate/SKILL.md", SENTINEL + "\n")
        lock = self.profile / LOCK_NAME
        lock.write_bytes(b"")
        os.chmod(lock, 0o600)
        before = self.tree_snapshot(self.profile)
        fd = os.open(lock, os.O_RDWR)
        held: list[int | None] = [fd]
        self.addCleanup(held.clear)

        def cleanup_lock() -> None:
            if held:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
                try:
                    os.close(fd)
                except OSError:
                    pass

        self.addCleanup(cleanup_lock)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

        code, output = self.cli(*self.install_args("--migrate", "--yes"))
        self.assertEqual(code, 1)
        self.assertIn("profile install lock is busy", output)
        self.assertIn(str(lock), output)
        self.assertNotIn(SENTINEL, output)
        after = self.tree_snapshot(self.profile)
        self.assertEqual(after, before)
        self.assertEqual(lock.read_bytes(), b"")
        self.assertEqual(self.backup_dirs(), [])

        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
        held.clear()
        code, output = self.cli(*self.install_args("--migrate", "--yes"))
        self.assertEqual(code, 0, output)
        self.assertNotEqual(conflict.read_text(encoding="utf-8"), SENTINEL + "\n")
        self.assertEqual(len(self.backup_dirs()), 1)

    def test_lock_symlink_fails_closed(self) -> None:
        self.write_profile("skills/curate/SKILL.md", SENTINEL + "\n")
        outside = self.base / "lock-target"
        outside.write_text("outside\n", encoding="utf-8")
        lock = self.profile / LOCK_NAME
        lock.symlink_to(outside)
        code, output = self.cli(*self.install_args("--migrate", "--yes"))
        self.assertEqual(code, 1)
        self.assertIn("symlink", output)
        self.assertEqual(outside.read_text(encoding="utf-8"), "outside\n")
        self.assertEqual(self.backup_dirs(), [])

    def test_partial_replacement_failure_retains_complete_backups_and_reports_status(self) -> None:
        self.seed_all_managed({
            Path("skills/curate/SKILL.md"): SENTINEL + "-one\n",
            Path("agents/project-brain-curator.md"): SENTINEL + "-two\n",
        })
        first = self.profile / "skills/curate/SKILL.md"
        second = self.profile / "agents/project-brain-curator.md"
        migration = migration_plan(install_plan("claude", self.home))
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
        self.assertIn(str(backup), message)
        manifest = json.loads((backup / BACKUP_MANIFEST).read_text(encoding="utf-8"))
        self.assertEqual(
            {entry["path"] for entry in manifest["files"]},
            {"skills/curate/SKILL.md", "agents/project-brain-curator.md"},
        )
        self.assertEqual(
            (backup / "files/skills/curate/SKILL.md").read_text(encoding="utf-8"),
            SENTINEL + "-one\n",
        )
        self.assertEqual(
            (backup / "files/agents/project-brain-curator.md").read_text(encoding="utf-8"),
            SENTINEL + "-two\n",
        )
        expected_first = (ASSETS / "claude/skills/curate/SKILL.md").read_bytes()
        expected_second = (ASSETS / "claude/agents/project-brain-curator.md").read_bytes()
        self.assertEqual(first.read_bytes(), expected_first)
        self.assertEqual(second.read_text(encoding="utf-8"), SENTINEL + "-two\n")
        self.assertNotEqual(second.read_bytes(), expected_second)
        self.assert_no_temps()

    def test_interrupt_reports_backup_and_partial_status_with_exit_130(self) -> None:
        self.seed_all_managed({
            Path("skills/curate/SKILL.md"): SENTINEL + "-one\n",
            Path("agents/project-brain-curator.md"): SENTINEL + "-two\n",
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
        self.assertNotIn(SENTINEL, output)
        backups = self.backup_dirs()
        self.assertEqual(len(backups), 1)
        self.assertIn(str(backups[0]), output)
        self.assertTrue((backups[0] / BACKUP_MANIFEST).is_file())
        self.assertEqual(
            (self.profile / "skills/curate/SKILL.md").read_bytes(),
            (ASSETS / "claude/skills/curate/SKILL.md").read_bytes(),
        )
        self.assertEqual(
            (self.profile / "agents/project-brain-curator.md").read_text(encoding="utf-8"),
            SENTINEL + "-two\n",
        )
        self.assert_no_temps()

    def test_backup_fsync_failure_retains_partial_backup_and_changes_no_target(self) -> None:
        self.seed_all_managed({
            Path("skills/curate/SKILL.md"): SENTINEL + "-one\n",
        })
        conflict = self.profile / "skills/curate/SKILL.md"
        migration = migration_plan(install_plan("claude", self.home))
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
        self.assertEqual(conflict.read_text(encoding="utf-8"), SENTINEL + "-one\n")
        self.assertEqual(
            (self.profile / "agents/project-brain-curator.md").read_text(encoding="utf-8"),
            (ASSETS / "claude/agents/project-brain-curator.md").read_text(encoding="utf-8"),
        )
        self.assert_no_temps()

    def test_confirmation_text_mentions_actual_counts(self) -> None:
        self.seed_all_managed({
            Path("skills/curate/SKILL.md"): SENTINEL + "-one\n",
            Path("agents/project-brain-curator.md"): None,
        })
        migration = migration_plan(install_plan("claude", self.home))
        text = migration_confirmation(migration)
        self.assertIn("Back up and replace 1 differing", text)
        self.assertIn("install 1 missing", text)
        self.assertNotIn(SENTINEL, text)

    def test_interrupt_after_replace_side_effect_reports_uncounted_publish(self) -> None:
        self.seed_all_managed({
            Path("skills/curate/SKILL.md"): SENTINEL + "\n",
        })
        target = self.profile / "skills/curate/SKILL.md"
        real_replace = os.replace

        def replace_then_interrupt(src: object, dst: object) -> None:
            if Path(str(dst)).name == BACKUP_MANIFEST:
                real_replace(src, dst)
                return
            real_replace(src, dst)
            raise KeyboardInterrupt()

        with patch(
            "projectbrain.install_migration.os.replace",
            side_effect=replace_then_interrupt,
        ):
            code, output = self.cli(*self.install_args("--migrate", "--yes"))
        self.assertEqual(code, 130, output)
        self.assertIn("partial status: 0 of 1 files published", output)
        self.assertIn(
            f"publication of {literal_text(target)} was in flight and may have "
            "completed without being counted in this partial status",
            output,
        )
        self.assertEqual(
            target.read_bytes(),
            (ASSETS / "claude/skills/curate/SKILL.md").read_bytes(),
        )
        self.assertEqual(len(self.backup_dirs()), 1)
        self.assert_no_temps()

    def test_interrupt_after_link_side_effect_reports_uncounted_publish(self) -> None:
        self.seed_all_managed()
        target = self.profile / "agents/project-brain-curator.md"
        target.unlink()
        real_link = os.link

        def link_then_interrupt(src: object, dst: object, *args: object, **kwargs: object) -> None:
            real_link(src, dst, *args, **kwargs)
            raise KeyboardInterrupt()

        with patch(
            "projectbrain.install_migration.os.link",
            side_effect=link_then_interrupt,
        ):
            code, output = self.cli(*self.install_args("--migrate", "--yes"))
        self.assertEqual(code, 130, output)
        self.assertIn("No backups were needed", output)
        self.assertIn("partial status: 0 of 1 files published", output)
        self.assertIn(
            f"publication of {literal_text(target)} was in flight and may have "
            "completed without being counted in this partial status",
            output,
        )
        self.assertEqual(
            target.read_bytes(),
            (ASSETS / "claude/agents/project-brain-curator.md").read_bytes(),
        )
        self.assert_no_temps()

    def test_noncooperating_writer_race_is_an_accepted_limitation(self) -> None:
        self.seed_all_managed({
            Path("skills/curate/SKILL.md"): SENTINEL + "\n",
        })
        target = self.profile / "skills/curate/SKILL.md"
        migration = migration_plan(install_plan("claude", self.home))
        real_replace = os.replace
        wrote = {"value": False}

        def noncooperating_writer(src: object, dst: object) -> None:
            if Path(str(dst)).name == BACKUP_MANIFEST:
                real_replace(src, dst)
                return
            if Path(str(dst)) == target and not wrote["value"]:
                target.write_text("noncooperating writer\n", encoding="utf-8")
                wrote["value"] = True
            real_replace(src, dst)

        with patch(
            "projectbrain.install_migration.os.replace",
            side_effect=noncooperating_writer,
        ):
            apply_migration(migration, confirmed=True)
        self.assertTrue(wrote["value"])
        self.assertEqual(
            target.read_bytes(),
            (ASSETS / "claude/skills/curate/SKILL.md").read_bytes(),
        )

    def test_oversized_target_and_source_snapshots_are_rejected(self) -> None:
        big = "x" * (MAX_SNAPSHOT_BYTES + 1)
        target = self.write_profile("skills/curate/SKILL.md", big)
        with self.assertRaisesRegex(MigrationError, "size limit"):
            migration_plan(install_plan("claude", self.home))
        self.assertEqual(target.stat().st_size, MAX_SNAPSHOT_BYTES + 1)
        self.assertEqual(self.backup_dirs(), [])
        self.assertFalse((self.profile / LOCK_NAME).exists())

        target.write_text(SENTINEL + "\n", encoding="utf-8")
        assets = self.base / "assets-copy"
        shutil.copytree(ASSETS, assets)
        (assets / "skills/project-brain/SKILL.md").write_text(big, encoding="utf-8")
        with (
            patch("projectbrain.installer.ASSETS", assets),
            self.assertRaisesRegex(MigrationError, "size limit"),
        ):
            migration_plan(install_plan("claude", self.home))
        self.assertEqual(target.read_text(encoding="utf-8"), SENTINEL + "\n")
        self.assertFalse((self.profile / LOCK_NAME).exists())

    def test_restrictive_umask_new_profile_and_files_are_private(self) -> None:
        migration = migration_plan(install_plan("claude", self.home))
        previous = os.umask(0o777)
        try:
            apply_migration(migration, confirmed=True)
            observed = os.umask(0o777)
        finally:
            os.umask(previous)
        self.assertEqual(observed, 0o777)
        self.assertEqual(stat.S_IMODE(self.profile.stat().st_mode), 0o700)
        for item in self.profile.rglob("*"):
            mode = stat.S_IMODE(item.lstat().st_mode)
            if item.is_dir():
                self.assertEqual(mode, 0o700, item)
            else:
                self.assertEqual(mode, 0o600, item)
        self.assert_no_temps()

    def test_restrictive_umask_preserves_preexisting_modes(self) -> None:
        self.profile.mkdir(mode=0o755)
        os.chmod(self.profile, 0o755)
        skills = self.profile / "skills"
        skills.mkdir(mode=0o755)
        os.chmod(skills, 0o755)
        conflict = self.write_profile("skills/curate/SKILL.md", SENTINEL + "\n", 0o640)
        curate = conflict.parent
        os.chmod(curate, 0o755)
        migration = migration_plan(install_plan("claude", self.home))
        previous = os.umask(0o777)
        try:
            apply_migration(migration, confirmed=True)
            observed = os.umask(0o777)
        finally:
            os.umask(previous)
        self.assertEqual(observed, 0o777)
        self.assertEqual(stat.S_IMODE(self.profile.stat().st_mode), 0o755)
        self.assertEqual(stat.S_IMODE(skills.stat().st_mode), 0o755)
        self.assertEqual(stat.S_IMODE(curate.stat().st_mode), 0o755)
        self.assertEqual(stat.S_IMODE(conflict.stat().st_mode), 0o640)
        self.assertEqual(
            conflict.read_bytes(),
            (ASSETS / "claude/skills/curate/SKILL.md").read_bytes(),
        )
        new_dir = self.profile / "agents"
        self.assertEqual(stat.S_IMODE(new_dir.stat().st_mode), 0o700)
        for item in self.profile.rglob("*"):
            if item.is_file() and item != conflict:
                self.assertEqual(stat.S_IMODE(item.lstat().st_mode), 0o600, item)
        backups = self.backup_dirs()
        self.assertEqual(len(backups), 1)
        self.assertEqual(stat.S_IMODE(backups[0].stat().st_mode), 0o700)
        self.assert_no_temps()

    def test_backup_manifest_is_published_atomically_after_fsync(self) -> None:
        self.seed_all_managed({
            Path("skills/curate/SKILL.md"): SENTINEL + "\n",
        })
        migration = migration_plan(install_plan("claude", self.home))
        real_replace = os.replace
        real_fsync = os.fsync
        events: list[str] = []

        def track_fsync(fd: int) -> None:
            events.append("fsync")
            real_fsync(fd)

        def track_replace(src: object, dst: object) -> None:
            if Path(str(dst)).name == BACKUP_MANIFEST:
                self.assertFalse(Path(str(dst)).exists())
                self.assertTrue(Path(str(src)).is_file())
                self.assertIn(b'"version": 1', Path(str(src)).read_bytes())
                events.append("publish-manifest")
            real_replace(src, dst)

        with (
            patch("projectbrain.install_migration.os.fsync", side_effect=track_fsync),
            patch("projectbrain.install_migration.os.replace", side_effect=track_replace),
        ):
            apply_migration(migration, confirmed=True)
        unpublished = events.index("publish-manifest")
        self.assertIn("fsync", events[:unpublished])
        backups = self.backup_dirs()
        self.assertEqual(len(backups), 1)
        self.assertTrue((backups[0] / BACKUP_MANIFEST).is_file())
        self.assertEqual(list(backups[0].rglob("*.tmp")), [])

    def test_backup_manifest_interruption_before_publish_leaves_no_manifest(self) -> None:
        self.seed_all_managed({
            Path("skills/curate/SKILL.md"): SENTINEL + "\n",
        })
        conflict = self.profile / "skills/curate/SKILL.md"
        migration = migration_plan(install_plan("claude", self.home))
        real_replace = os.replace

        def interrupt_manifest(src: object, dst: object) -> None:
            if Path(str(dst)).name == BACKUP_MANIFEST:
                raise KeyboardInterrupt()
            real_replace(src, dst)

        with (
            patch(
                "projectbrain.install_migration.os.replace",
                side_effect=interrupt_manifest,
            ),
            self.assertRaises(MigrationInterrupted) as raised,
        ):
            apply_migration(migration, confirmed=True)
        message = str(raised.exception)
        self.assertIn("migration failed during backup", message)
        self.assertIn("Incomplete backups retained at", message)
        backups = self.backup_dirs()
        self.assertEqual(len(backups), 1)
        self.assertFalse((backups[0] / BACKUP_MANIFEST).exists())
        self.assertEqual(list(backups[0].rglob("*.tmp")), [])
        self.assertEqual(conflict.read_text(encoding="utf-8"), SENTINEL + "\n")
        self.assert_no_temps()

    def test_success_backup_paths_escape_control_characters(self) -> None:
        home = self.base / "home-\x1b[31m"
        profile = home / ".claude"
        conflict = profile / "skills/curate/SKILL.md"
        conflict.parent.mkdir(parents=True)
        conflict.write_text(SENTINEL + "\n", encoding="utf-8")
        code, output = self.cli(
            "install",
            "--harness",
            "claude",
            "--home",
            str(home),
            "--migrate",
            "--yes",
        )
        self.assertEqual(code, 0, output)
        self.assertNotIn("\x1b", output)
        backups = sorted(profile.glob(f"{BACKUP_PREFIX}*"))
        self.assertEqual(len(backups), 1)
        escaped = literal_text(backups[0])
        self.assertIn(f"Backups saved to: {escaped}", output)
        self.assertIn(f"Backup manifest: {literal_text(backups[0] / BACKUP_MANIFEST)}", output)

from __future__ import annotations

import contextlib
import io
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from projectbrain import sensitivity, sensitivity_lint
from projectbrain.cli import main
from projectbrain.repository import Config, initialize
from projectbrain.validation import validate

SENTINEL = "SYNTHETIC-SENSITIVITY-LINT-SENTINEL"


class SensitivityLintCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.root = self.base / "repo"
        self.root.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        self.write(".gitignore", ".projectbrain-private/\n")
        initialize(self.root, Config())

    def write(self, relative: str, text: str) -> Path:
        target = self.root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        return target

    def page(
        self,
        body: str,
        relative: str = "knowledge/shelf.md",
        identity: str = "shelf",
        title: str = "Shelf",
    ) -> Path:
        return self.write(
            relative,
            "---\n"
            f"id: {identity}\n"
            f"title: {title}\n"
            "type: overview\n"
            "status: current\n"
            "---\n\n"
            f"{body}\n",
        )

    def private_dir(self, relative: str) -> Path:
        target = self.root / relative
        target.mkdir(parents=True, exist_ok=True)
        for path in (target, *target.parents):
            if path == self.root:
                break
            os.chmod(path, 0o700)
        return target

    def archive_file(self, name: str, data: bytes) -> Path:
        relative = Path(sensitivity_lint.ARCHIVE_PATH) / name
        directory = self.private_dir(relative.parent.as_posix())
        target = directory / relative.name
        target.write_bytes(data)
        os.chmod(target, 0o600)
        return target

    def cli(self, *args: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(["--root", str(self.root), *args])
        return code, out.getvalue(), err.getvalue()

    def assert_content_free(
        self, issues: list[object], sentinels: tuple[str, ...]
    ) -> None:
        rendered = repr(issues)
        for sentinel in sentinels:
            self.assertNotIn(sentinel, rendered)


class ArchiveAbsentTests(SensitivityLintCase):
    def test_absent_archive_preserves_existing_lint_behavior(self) -> None:
        self.page("# Shelf\n\nAlice Johnson shipped the parser update.\n")
        self.assertEqual(validate(self.root), [])

        staging = self.root / ".projectbrain-private/inbox/staging"
        staging.mkdir(parents=True)
        (staging / "copy.md").write_text("SYNTHETIC-STAGING\n", encoding="utf-8")
        self.assertEqual(validate(self.root), [])

    def test_short_archive_text_below_overlap_threshold_is_not_reported(
        self,
    ) -> None:
        text = (
            "synthetic archive sentence alpha bravo charlie delta echo "
            "foxtrot golf hotel india juliet"
        )
        self.archive_file("source.txt", text.encode("utf-8"))
        short = text[: sensitivity_lint.MIN_OVERLAP_CHARS - 1]
        self.page(f"# Shelf\n\n{short}\n")
        self.assertEqual(validate(self.root), [])


class NameEvaluationLintTests(SensitivityLintCase):
    def test_name_evaluation_pattern_is_content_free(self) -> None:
        self.page(
            "# Shelf\n\n"
            f"{SENTINEL} Jordan Smith received a poor performance review.\n"
        )
        issues = validate(self.root)
        self.assertTrue(
            any("name-plus-evaluation" in issue.message for issue in issues)
        )
        self.assert_content_free(
            issues,
            (SENTINEL, "Jordan", "Smith", "performance review"),
        )

    def test_name_without_evaluation_is_not_flagged(self) -> None:
        self.page("# Shelf\n\nAlice Johnson shipped the parser update.\n")
        self.assertEqual(validate(self.root), [])

    def test_bounded_name_evaluation_scan_fails_closed(self) -> None:
        self.page("# Shelf\n\nAlice Johnson and Bob Smith shipped updates.\n")
        with patch.object(sensitivity, "MAX_NAME_MATCHES", 1):
            issues = validate(self.root)
        self.assertTrue(
            any(
                "name-plus-evaluation scan incomplete" in issue.message
                for issue in issues
            )
        )
        self.assert_content_free(issues, ("Alice", "Bob", "Smith"))


class PrivateArchiveOverlapTests(SensitivityLintCase):
    def test_long_private_archive_excerpt_fails_without_echo(self) -> None:
        excerpt = (
            f"{SENTINEL} synthetic archive planning detail that must not "
            "be copied onto a shared shelf again"
        )
        self.assertGreaterEqual(
            len(excerpt), sensitivity_lint.MIN_OVERLAP_CHARS
        )
        self.archive_file("synthetic-input.txt", excerpt.encode("utf-8"))
        self.page(f"# Shelf\n\nIntro.\n\n{excerpt}\n")
        issues = validate(self.root)
        overlaps = [
            issue
            for issue in issues
            if "overlaps private archive" in issue.message
        ]
        self.assertEqual(len(overlaps), 1)
        self.assertEqual(overlaps[0].path, "knowledge/shelf.md")
        self.assert_content_free(
            issues,
            (SENTINEL, "synthetic archive planning detail"),
        )
        self.assertEqual(validate(self.root), issues)

    def test_incomplete_comparison_stays_reported_for_later_files(self) -> None:
        self.archive_file(
            "synthetic-input.txt",
            (SENTINEL + " archive planning detail " * 4000).encode("utf-8"),
        )
        scanner = sensitivity_lint.scan_private_archive(self.root)
        self.assertEqual(scanner.issue, "")
        first = scanner.overlap_issue("x" * (sensitivity.MAX_SCAN_CHARS + 1))
        self.assertEqual(
            first, sensitivity_lint.PRIVATE_COMPARISON_INCOMPLETE_REASON
        )
        later = scanner.overlap_issue("# Shelf\n\nOrdinary shelf text.\n")
        self.assertEqual(
            later, sensitivity_lint.PRIVATE_COMPARISON_INCOMPLETE_REASON
        )

    def test_nested_archive_and_reflowed_case_changed_copy_are_detected(
        self,
    ) -> None:
        archive_text = (
            "SYNTHETIC ARCHIVE Excerpt Alpha Bravo Charlie Delta Echo "
            "Foxtrot Golf Hotel India Juliet"
        )
        self.archive_file(
            "nested/source.md", archive_text.encode("utf-8")
        )
        lower = archive_text.lower()
        wrapped = lower.replace("archive", "archive   \n\t", 1)
        self.page(f"# Shelf\n\n{wrapped}\n")
        issues = validate(self.root)
        self.assertTrue(
            any("overlaps private archive" in issue.message for issue in issues)
        )
        self.assert_content_free(
            issues, ("SYNTHETIC ARCHIVE", "Excerpt Alpha")
        )

    def test_cli_lint_fails_without_echoing_matched_text(self) -> None:
        excerpt = (
            f"{SENTINEL} synthetic private archive long text about "
            "planning decisions for the shelf"
        )
        self.archive_file("source.txt", excerpt.encode("utf-8"))
        self.page(f"# Shelf\n\n{excerpt}\n")
        code, out, err = self.cli("lint")
        self.assertEqual(code, 1)
        combined = out + err
        self.assertIn("overlaps private archive", combined)
        self.assertNotIn(SENTINEL, combined)
        self.assertNotIn("synthetic private archive long text", combined)

    def test_repeated_fingerprint_occurrences_fail_closed_at_limit(
        self,
    ) -> None:
        unit = "synthetic repeated archive sample unit"
        archive_text = (unit + "0" * 20) * 300
        shelf_text = (unit + "1" * 20) * 150
        self.archive_file("repeat.txt", archive_text.encode("utf-8"))
        self.page(f"# Shelf\n\n{shelf_text}\n")
        issues = validate(self.root)
        self.assertTrue(
            any(
                "comparison incomplete" in issue.message
                for issue in issues
            )
        )
        self.assertFalse(
            any(
                "overlaps private archive" in issue.message
                for issue in issues
            )
        )
        self.assert_content_free(issues, (unit, "synthetic repeated"))


class ArchiveGitPrivacyTests(SensitivityLintCase):
    def test_unignored_archive_fails_closed_without_echo(self) -> None:
        self.archive_file(
            "source.txt",
            (SENTINEL + " synthetic archive text\n").encode("utf-8"),
        )
        self.write(".gitignore", "unrelated-pattern\n")
        self.page("# Shelf\n\nRoutine shelf page.\n")
        issues = validate(self.root)
        self.assertTrue(
            any(
                "not ignored by Git" in issue.message
                and "incomplete" in issue.message
                for issue in issues
            )
        )
        self.assert_content_free(issues, (SENTINEL,))

    def test_force_tracked_archive_fails_closed_without_echo(self) -> None:
        archive = self.archive_file(
            "source.txt",
            (SENTINEL + " synthetic archive text\n").encode("utf-8"),
        )
        subprocess.run(
            ["git", "add", "-f", archive.relative_to(self.root).as_posix()],
            cwd=self.root,
            check=True,
        )
        self.page("# Shelf\n\nRoutine shelf page.\n")
        issues = validate(self.root)
        self.assertTrue(
            any(
                "tracked by Git" in issue.message
                and "incomplete" in issue.message
                for issue in issues
            )
        )
        self.assert_content_free(issues, (SENTINEL,))

    def test_nested_archive_negation_stays_ignored_until_force_added(
        self,
    ) -> None:
        excerpt = (
            f"{SENTINEL} synthetic nested archive excerpt long enough "
            "to trigger a bounded overlap comparison on the shelf"
        )
        nested = self.archive_file(
            "nested/source.txt", excerpt.encode("utf-8")
        )
        nested_ignore = nested.parent / ".gitignore"
        nested_ignore.write_text("!source.txt\n", encoding="utf-8")
        os.chmod(nested_ignore, 0o600)
        nested_rel = nested.relative_to(self.root).as_posix()
        check = subprocess.run(
            ["git", "check-ignore", "--no-index", "-q", "--", nested_rel],
            cwd=self.root,
            check=False,
        )
        self.assertEqual(check.returncode, 0)

        self.page(f"# Shelf\n\n{excerpt}\n")
        issues = validate(self.root)
        self.assertTrue(
            any(
                "overlaps private archive" in issue.message
                for issue in issues
            )
        )
        self.assert_content_free(issues, (SENTINEL, "nested archive excerpt"))

        subprocess.run(
            ["git", "add", "-f", nested_rel], cwd=self.root, check=True
        )
        issues = validate(self.root)
        self.assertTrue(
            any(
                "tracked by Git" in issue.message
                and "comparison incomplete" in issue.message
                for issue in issues
            )
        )
        self.assertFalse(
            any(
                "overlaps private archive" in issue.message
                for issue in issues
            )
        )
        self.assert_content_free(issues, (SENTINEL, "nested archive excerpt"))


class UnsafeArchiveTraversalTests(SensitivityLintCase):
    def test_permissive_and_symlinked_archive_entries_fail_closed(self) -> None:
        self.page("# Shelf\n\nRoutine shelf page.\n")
        archive_dir = self.private_dir(sensitivity_lint.ARCHIVE_PATH)
        source = archive_dir / "source.txt"
        data = b"benign archive text\n"
        source.write_bytes(data)
        os.chmod(source, 0o600)

        os.chmod(archive_dir, 0o755)
        directory_issues = validate(self.root)
        self.assertTrue(
            any(
                "private archive" in issue.message
                and "incomplete" in issue.message
                for issue in directory_issues
            )
        )
        self.assertEqual(stat.S_IMODE(archive_dir.stat().st_mode), 0o755)
        os.chmod(archive_dir, 0o700)

        os.chmod(source, 0o644)
        file_issues = validate(self.root)
        self.assertTrue(
            any(
                "private archive" in issue.message
                and "incomplete" in issue.message
                for issue in file_issues
            )
        )
        self.assertEqual(stat.S_IMODE(source.stat().st_mode), 0o644)
        os.chmod(source, 0o600)

        outside = self.base / "outside.txt"
        outside.write_text(SENTINEL + "\n", encoding="utf-8")
        source.unlink()
        source.symlink_to(outside)
        symlink_issues = validate(self.root)
        self.assertTrue(
            any(
                "symlink" in issue.message and "incomplete" in issue.message
                for issue in symlink_issues
            )
        )
        self.assert_content_free(symlink_issues, (SENTINEL,))
        self.assertEqual(outside.read_text(encoding="utf-8"), SENTINEL + "\n")

    def test_symlinked_archive_directory_fails_closed(self) -> None:
        self.page("# Shelf\n\nRoutine shelf page.\n")
        inbox = self.private_dir(".projectbrain-private/inbox")
        outside = self.base / "outside-archive"
        outside.mkdir()
        (outside / "copy.txt").write_text(SENTINEL + "\n", encoding="utf-8")
        archive = inbox / "archive"
        archive.symlink_to(outside, target_is_directory=True)

        issues = validate(self.root)
        self.assertTrue(
            any(
                "symlink" in issue.message and "incomplete" in issue.message
                for issue in issues
            )
        )
        self.assert_content_free(issues, (SENTINEL,))
        self.assertTrue(archive.is_symlink())
        self.assertEqual(
            (outside / "copy.txt").read_text(encoding="utf-8"),
            SENTINEL + "\n",
        )

    def test_uninspectable_text_and_scan_limits_fail_closed(self) -> None:
        self.page("# Shelf\n\nRoutine shelf page.\n")
        binary = self.archive_file(
            "binary.txt", b"\xff\xfe" + SENTINEL.encode("utf-8")
        )
        binary_issues = validate(self.root)
        self.assertTrue(
            any(
                "could not be inspected as text" in issue.message
                and "incomplete" in issue.message
                for issue in binary_issues
            )
        )
        self.assert_content_free(binary_issues, (SENTINEL,))

        binary.unlink()
        self.archive_file("first.txt", b"synthetic first private text\n")
        self.archive_file("second.txt", b"synthetic second private text\n")
        with patch.object(sensitivity_lint, "MAX_ARCHIVE_ENTRIES", 1):
            entry_issues = validate(self.root)
        self.assertTrue(
            any("scan limit reached" in issue.message for issue in entry_issues)
        )
        with patch.object(sensitivity_lint, "MAX_ARCHIVE_TOTAL_BYTES", 10):
            total_issues = validate(self.root)
        self.assertTrue(
            any("scan limit reached" in issue.message for issue in total_issues)
        )

    def test_archive_read_failure_is_fixed_and_content_free(self) -> None:
        self.page("# Shelf\n\nRoutine shelf page.\n")
        self.archive_file("source.txt", b"synthetic archive text\n")
        with patch.object(
            sensitivity_lint,
            "_read_private_file",
            side_effect=OSError(SENTINEL),
        ):
            issues = validate(self.root)
        self.assertTrue(
            any(
                "private archive" in issue.message
                and "incomplete" in issue.message
                for issue in issues
            )
        )
        self.assert_content_free(issues, (SENTINEL,))

    def test_fingerprint_limit_fails_closed(self) -> None:
        self.page("# Shelf\n\nRoutine shelf page.\n")
        long_text = (
            "synthetic archive text long enough for a fingerprint "
            "and another independent phrase for bounded winnowing"
        )
        self.archive_file("source.txt", long_text.encode("utf-8"))
        with patch.object(sensitivity_lint, "MAX_ARCHIVE_FINGERPRINTS", 0):
            issues = validate(self.root)
        self.assertTrue(
            any("scan limit reached" in issue.message for issue in issues)
        )

    def test_file_swap_between_directory_stat_and_open_fails_closed(
        self,
    ) -> None:
        self.page("# Shelf\n\nRoutine shelf page.\n")
        archive = self.archive_file(
            "source.txt", b"synthetic original archive text\n"
        )
        real_read = sensitivity_lint._read_private_file
        swapped = False

        def swap_before_open(
            parent_fd: int,
            name: str,
            max_bytes: int,
            expected: os.stat_result,
        ) -> tuple[bytes | None, str]:
            nonlocal swapped
            if not swapped:
                swapped = True
                os.rename(archive, archive.with_name("old.txt"))
                archive.write_bytes(
                    (SENTINEL + " replacement archive text\n").encode("utf-8")
                )
                os.chmod(archive, 0o600)
            return real_read(parent_fd, name, max_bytes, expected)

        with patch.object(
            sensitivity_lint,
            "_read_private_file",
            side_effect=swap_before_open,
        ):
            issues = validate(self.root)
        self.assertTrue(swapped)
        self.assertTrue(
            any(
                "changed during scan" in issue.message
                for issue in issues
            )
        )
        self.assert_content_free(issues, (SENTINEL,))

    def _mutation_issues(self, mutate) -> list[object]:
        self.page("# Shelf\n\nRoutine shelf page.\n")
        target = self.archive_file(
            "nested/source.txt", b"synthetic archive text\n"
        )
        real_read = sensitivity_lint._read_private_file
        mutated = False

        def mutate_after_read(
            parent_fd: int,
            name: str,
            max_bytes: int,
            expected: os.stat_result,
        ) -> tuple[bytes | None, str]:
            nonlocal mutated
            result = real_read(parent_fd, name, max_bytes, expected)
            if not mutated and name == target.name:
                mutated = True
                mutate(target)
            return result

        with patch.object(
            sensitivity_lint,
            "_read_private_file",
            side_effect=mutate_after_read,
        ):
            issues = validate(self.root)
        self.assertTrue(mutated)
        return issues

    def test_directory_added_entry_fails_closed(self) -> None:
        def add_entry(target: Path) -> None:
            added = target.parent / "added.txt"
            added.write_bytes(b"synthetic added archive text\n")
            os.chmod(added, 0o600)

        issues = self._mutation_issues(add_entry)
        self.assertTrue(
            any("changed during scan" in issue.message for issue in issues)
        )

    def test_directory_removed_entry_fails_closed(self) -> None:
        def remove_entry(target: Path) -> None:
            target.unlink()

        issues = self._mutation_issues(remove_entry)
        self.assertTrue(
            any("changed during scan" in issue.message for issue in issues)
        )

    def test_directory_metadata_change_fails_closed(self) -> None:
        def change_mode(target: Path) -> None:
            os.chmod(target, 0o400)

        issues = self._mutation_issues(change_mode)
        self.assertTrue(
            any("changed during scan" in issue.message for issue in issues)
        )


if __name__ == "__main__":
    unittest.main()

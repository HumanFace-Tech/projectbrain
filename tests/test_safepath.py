"""Tests for the path safety helpers in projectbrain.safepath."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from projectbrain.errors import ProjectBrainError
from projectbrain.safepath import (
    is_symlink,
    path_is_escaping,
    resolve_within,
    safe_relative,
)


class SafePathCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.root = self.base / "root"
        self.root.mkdir()

    def link(self, source: Path, target: Path) -> Path:
        source.symlink_to(target)
        return source


class PathIsEscapingTests(SafePathCase):
    def test_normal_relative_paths_are_allowed(self) -> None:
        for candidate in ("docs/note.md", "docs/..hidden", "./docs/note.md"):
            with self.subTest(candidate=candidate):
                self.assertFalse(path_is_escaping(candidate))

    def test_empty_input_escapes(self) -> None:
        self.assertTrue(path_is_escaping(""))

    def test_traversal_components_escape(self) -> None:
        for candidate in (
            "..",
            "../secret.txt",
            "docs/../../secret.txt",
            "docs\\..\\secret.txt",
        ):
            with self.subTest(candidate=candidate):
                self.assertTrue(path_is_escaping(candidate))

    def test_absolute_and_unc_paths_escape(self) -> None:
        for candidate in ("/etc/passwd", "\\\\server\\share"):
            with self.subTest(candidate=candidate):
                self.assertTrue(path_is_escaping(candidate))

    def test_drive_qualified_paths_escape(self) -> None:
        self.assertTrue(path_is_escaping("C:secret.txt"))

    def test_control_characters_escape(self) -> None:
        for candidate in ("docs/bad\nname.md", "docs/bad\x7fname.md"):
            with self.subTest(candidate=candidate):
                self.assertTrue(path_is_escaping(candidate))


class SafeRelativeTests(SafePathCase):
    def test_normal_paths_return_paths(self) -> None:
        cases = (
            ("docs/note.md", Path("docs/note.md")),
            ("docs\\sub\\note.md", Path("docs/sub/note.md")),
            ("docs/note.md/", Path("docs/note.md")),
        )
        for candidate, expected in cases:
            with self.subTest(candidate=candidate):
                result = safe_relative(candidate)
                self.assertIsInstance(result, Path)
                self.assertEqual(result, expected)

    def test_traversal_and_absolute_paths_are_rejected(self) -> None:
        for candidate in ("../secret.txt", "/etc/passwd"):
            with (
                self.subTest(candidate=candidate),
                self.assertRaises(ProjectBrainError),
            ):
                safe_relative(candidate)

    def test_error_includes_field_and_candidate(self) -> None:
        with self.assertRaises(ProjectBrainError) as context:
            safe_relative("../secret.txt", field="source")
        message = str(context.exception)
        self.assertIn("source", message)
        self.assertIn("'../secret.txt'", message)

    def test_empty_input_is_rejected(self) -> None:
        with self.assertRaises(ProjectBrainError):
            safe_relative("")


class IsSymlinkTests(SafePathCase):
    def test_regular_file_and_directory_are_not_symlinks(self) -> None:
        file_path = self.root / "file.txt"
        file_path.write_text("data\n", encoding="utf-8")
        directory = self.root / "docs"
        directory.mkdir()
        self.assertFalse(is_symlink(file_path))
        self.assertFalse(is_symlink(directory))

    def test_missing_path_is_not_a_symlink(self) -> None:
        self.assertFalse(is_symlink(self.root / "missing.txt"))

    def test_symlinks_to_file_and_directory_are_detected(self) -> None:
        file_path = self.root / "file.txt"
        file_path.write_text("data\n", encoding="utf-8")
        directory = self.root / "docs"
        directory.mkdir()
        file_link = self.link(self.root / "file-link", file_path)
        dir_link = self.link(self.root / "dir-link", directory)
        self.assertTrue(is_symlink(file_link))
        self.assertTrue(is_symlink(dir_link))

    def test_broken_symlink_is_detected(self) -> None:
        broken = self.link(self.root / "broken-link", self.root / "missing.txt")
        self.assertTrue(is_symlink(broken))


class ResolveWithinTests(SafePathCase):
    def test_existing_candidate_inside_root_resolves(self) -> None:
        docs = self.root / "docs"
        docs.mkdir()
        note = docs / "note.md"
        note.write_text("note\n", encoding="utf-8")
        self.assertEqual(
            resolve_within(self.root, note),
            Path(os.path.realpath(note)),
        )

    def test_root_itself_resolves(self) -> None:
        self.assertEqual(
            resolve_within(self.root, self.root),
            Path(os.path.realpath(self.root)),
        )

    def test_dotdot_path_staying_inside_root_succeeds(self) -> None:
        docs = self.root / "docs"
        docs.mkdir()
        (self.root / "note.md").write_text("note\n", encoding="utf-8")
        self.assertEqual(
            resolve_within(self.root, docs / ".." / "note.md"),
            Path(os.path.realpath(self.root / "note.md")),
        )

    def test_outside_sibling_and_escape_paths_are_rejected(self) -> None:
        outside = self.base / "outside"
        outside.mkdir()
        sibling = self.base / "root-other"
        sibling.mkdir()
        self.assertRaises(
            ProjectBrainError,
            resolve_within,
            self.root,
            outside / "note.txt",
        )
        self.assertRaises(
            ProjectBrainError,
            resolve_within,
            self.root,
            sibling / "note.txt",
        )
        self.assertRaises(
            ProjectBrainError,
            resolve_within,
            self.root,
            self.root / ".." / "outside" / "note.txt",
        )

    def test_symlink_escaping_root_is_rejected(self) -> None:
        outside = self.base / "outside"
        outside.mkdir()
        target = outside / "note.txt"
        target.write_text("secret\n", encoding="utf-8")
        escape = self.link(self.root / "escape", target)
        with self.assertRaises(ProjectBrainError):
            resolve_within(self.root, escape)

        outside_dir_link = self.link(self.root / "escape-dir", outside)
        with self.assertRaises(ProjectBrainError):
            resolve_within(self.root, outside_dir_link)

    def test_symlink_remaining_inside_root_resolves_to_target(self) -> None:
        target = self.root / "target.txt"
        target.write_text("data\n", encoding="utf-8")
        inside_link = self.link(self.root / "inside-link", target)
        self.assertEqual(
            resolve_within(self.root, inside_link),
            Path(os.path.realpath(target)),
        )

    def test_nonexistent_candidate_inside_root_resolves(self) -> None:
        candidate = self.root / "new-dir" / "new.txt"
        self.assertEqual(
            resolve_within(self.root, candidate),
            Path(os.path.realpath(candidate)),
        )


if __name__ == "__main__":
    unittest.main()

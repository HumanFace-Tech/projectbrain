"""Synthetic tests for the immutable approved-file snapshot primitive.

Every test uses a disposable temporary repository. No harness, model, profile,
network, or real project is involved.
"""

from __future__ import annotations

import ast
import contextlib
import errno
import hashlib
import io
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from projectbrain import approved_snapshot
from projectbrain.approved_snapshot import capture_approved_snapshot
from projectbrain.errors import ProjectBrainError

APPROVED = "# Notes\n\nApproved body for the reviewer.\n"
APPROVED_BYTES = APPROVED.encode("utf-8")
APPROVED_DIGEST = hashlib.sha256(APPROVED_BYTES).hexdigest()
APPROVED_SIZE = len(APPROVED_BYTES)
TAMPERED = "# Notes\n\nReplaced body for the reviewer.\n"
TAMPERED_BYTES = TAMPERED.encode("utf-8")
TAMPERED_DIGEST = hashlib.sha256(TAMPERED_BYTES).hexdigest()
REPLACED = "REPLACED-SENTINEL\n"
REPLACED_BYTES = REPLACED.encode("utf-8")
REPLACED_DIGEST = hashlib.sha256(REPLACED_BYTES).hexdigest()


def descriptor_count() -> int:
    try:
        return len(os.listdir("/proc/self/fd"))
    except OSError:
        return -1


class SnapshotTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.base = Path(tempfile.mkdtemp(prefix="pb-approved-snapshot-"))
        self.addCleanup(shutil.rmtree, self.base, ignore_errors=True)
        self.root = self.base / "repo"
        (self.root / "docs").mkdir(parents=True)

    def write(self, relative: str, content: str) -> Path:
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    def write_bytes(self, relative: str, content: bytes) -> Path:
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path

    def pin_time(self, path: Path) -> None:
        """Move the modification time clearly into the past.

        Filesystem timestamps are coarse, so a change made in the same tick as
        the file creation can look unchanged. Pinning the modification time
        makes every later change visible regardless of the tick length.
        """
        info = path.stat()
        past = info.st_mtime_ns - 10_000_000_000
        os.utime(path, ns=(past, past))

    def capture(self, relative: str, **kwargs: object):
        """Capture with the approved digest and size of the reviewed file."""
        kwargs.setdefault("expected_digest", APPROVED_DIGEST)
        kwargs.setdefault("expected_size", APPROVED_SIZE)
        return capture_approved_snapshot(self.root, relative, **kwargs)

    def capture_within(self, seconds: float, relative: str, **kwargs: object):
        box: dict[str, object] = {}

        def run() -> None:
            box["outcome"] = capture_approved_snapshot(self.root, relative, **kwargs)

        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        worker.join(seconds)
        self.assertFalse(worker.is_alive(), "the capture did not finish in time")
        return box["outcome"]


class CaptureContentTests(SnapshotTestCase):
    def test_capture_returns_a_sealed_snapshot_of_the_exact_bytes(self) -> None:
        self.write("docs/notes.md", APPROVED)
        outcome = self.capture("docs/notes.md")
        self.assertTrue(outcome.ok)
        self.assertEqual(outcome.status, "captured")
        self.assertEqual(outcome.digest, hashlib.sha256(APPROVED_BYTES).hexdigest())
        self.assertEqual(outcome.size, len(APPROVED_BYTES))
        self.assertEqual(outcome.reason, "")
        self.assertIsNotNone(outcome.snapshot)
        assert outcome.snapshot is not None
        self.assertTrue(outcome.snapshot.sealed)
        self.assertEqual(outcome.snapshot.path, "docs/notes.md")
        self.assertEqual(outcome.snapshot.read(), APPROVED_BYTES)
        outcome.snapshot.close()

    def test_snapshot_keeps_the_approved_bytes_after_the_source_changes(self) -> None:
        self.write("docs/notes.md", APPROVED)
        outcome = self.capture("docs/notes.md")
        assert outcome.snapshot is not None
        self.write("docs/notes.md", TAMPERED)
        self.assertEqual(outcome.snapshot.read(), APPROVED_BYTES)
        self.assertEqual(
            outcome.digest, hashlib.sha256(APPROVED_BYTES).hexdigest()
        )
        outcome.snapshot.close()

    def test_empty_approved_file_is_captured(self) -> None:
        self.write("docs/empty.md", "")
        outcome = self.capture(
            "docs/empty.md",
            expected_digest=hashlib.sha256(b"").hexdigest(),
            expected_size=0,
        )
        self.assertTrue(outcome.ok)
        assert outcome.snapshot is not None
        self.assertEqual(outcome.size, 0)
        self.assertEqual(outcome.snapshot.read(), b"")
        outcome.snapshot.close()

    def test_approved_digest_and_size_must_match(self) -> None:
        self.write("docs/notes.md", APPROVED)
        digest = hashlib.sha256(APPROVED_BYTES).hexdigest()
        accepted = self.capture(
            "docs/notes.md", expected_digest=digest, expected_size=len(APPROVED_BYTES)
        )
        self.assertTrue(accepted.ok)
        assert accepted.snapshot is not None
        accepted.snapshot.close()

        changed = self.capture(
            "docs/notes.md", expected_digest="0" * 64, expected_size=len(APPROVED_BYTES)
        )
        self.assertFalse(changed.ok)
        self.assertEqual(
            changed.reason, "the approved file no longer matches the approved digest"
        )
        self.assertIsNone(changed.snapshot)

        resized = self.capture(
            "docs/notes.md", expected_digest=digest, expected_size=len(APPROVED_BYTES) + 1
        )
        self.assertFalse(resized.ok)
        self.assertEqual(
            resized.reason, "the approved file no longer matches the approved size"
        )
        self.assertIsNone(resized.snapshot)

    def test_a_read_error_is_refused_without_leaking_path_or_payload(self) -> None:
        self.write("docs/notes.md", APPROVED)
        with patch(
            "projectbrain.approved_snapshot.os.read",
            side_effect=OSError(
                errno.EIO, "EIO-SENTINEL /private/secret/path"
            ),
        ):
            outcome = self.capture("docs/notes.md")
        self.assertFalse(outcome.ok)
        self.assertIsNone(outcome.snapshot)
        self.assertIsNone(outcome.digest)
        self.assertEqual(outcome.reason, "the approved file is inaccessible")
        self.assertNotIn("EIO-SENTINEL", outcome.reason)
        self.assertNotIn("/private/secret/path", outcome.reason)
        self.assertNotIn("EIO-SENTINEL", str(outcome.manifest()))

    def test_capture_without_an_approval_is_refused_before_the_file_is_opened(
        self,
    ) -> None:
        self.write("docs/notes.md", APPROVED)
        with patch(
            "projectbrain.approved_snapshot._read_approved",
            side_effect=AssertionError("the repository was opened"),
        ):
            with self.assertRaises(TypeError):
                capture_approved_snapshot(self.root, "docs/notes.md")
            with self.assertRaises(TypeError):
                capture_approved_snapshot(
                    self.root, "docs/notes.md", expected_digest=APPROVED_DIGEST
                )
            with self.assertRaises(TypeError):
                capture_approved_snapshot(
                    self.root, "docs/notes.md", expected_size=APPROVED_SIZE
                )

    def test_an_absent_approval_value_is_refused(self) -> None:
        self.write("docs/notes.md", APPROVED)
        without_digest = self.capture("docs/notes.md", expected_digest=None)
        self.assertFalse(without_digest.ok)
        self.assertEqual(without_digest.reason, "the approved digest is invalid")
        self.assertIsNone(without_digest.snapshot)

        without_size = self.capture("docs/notes.md", expected_size=None)
        self.assertFalse(without_size.ok)
        self.assertEqual(without_size.reason, "the approved size is invalid")
        self.assertIsNone(without_size.snapshot)

    def test_invalid_expected_values_are_refused(self) -> None:
        self.write("docs/notes.md", APPROVED)
        bad_digest = self.capture("docs/notes.md", expected_digest="not-a-digest")
        self.assertFalse(bad_digest.ok)
        self.assertEqual(bad_digest.reason, "the approved digest is invalid")
        bad_size = self.capture("docs/notes.md", expected_size=-1)
        self.assertFalse(bad_size.ok)
        self.assertEqual(bad_size.reason, "the approved size is invalid")

    def test_manifest_carries_no_content(self) -> None:
        self.write("docs/notes.md", APPROVED)
        outcome = self.capture("docs/notes.md")
        assert outcome.snapshot is not None
        manifest = outcome.manifest()
        self.assertEqual(manifest["status"], "captured")
        self.assertTrue(manifest["sealed"])
        self.assertNotIn("Approved body", str(manifest))
        outcome.snapshot.close()


class PathPolicyTests(SnapshotTestCase):
    def test_traversal_and_absolute_paths_are_refused(self) -> None:
        self.write("docs/notes.md", APPROVED)
        outside = self.base / "outside.md"
        outside.write_text("OUTSIDE-SENTINEL\n", encoding="utf-8")
        for relative in (
            "../outside.md",
            "docs/../../outside.md",
            "/etc/hosts",
            "C:/notes.md",
            "docs//notes.md",
            "./docs/notes.md",
            "docs/./notes.md",
            "docs\\notes.md",
            " docs/notes.md",
            "",
        ):
            with self.subTest(relative=relative):
                outcome = self.capture(relative)
                self.assertFalse(outcome.ok)
                self.assertIsNone(outcome.snapshot)
                self.assertIsNone(outcome.digest)
                self.assertTrue(outcome.reason)
                self.assertNotIn("OUTSIDE-SENTINEL", outcome.reason)

    def test_an_unpaired_surrogate_in_the_approved_path_is_refused(self) -> None:
        self.write("docs/notes.md", APPROVED)
        outcome = self.capture("docs/notes-\ud800.md")
        self.assertFalse(outcome.ok)
        self.assertIsNone(outcome.snapshot)
        self.assertEqual(
            outcome.reason, "the approved path contains invalid characters"
        )
        self.assertNotIn("notes-", outcome.reason)

    def test_malformed_path_values_are_refused(self) -> None:
        self.write("docs/notes.md", APPROVED)
        for relative in (None, 42, b"docs/notes.md", ["docs/notes.md"]):
            with self.subTest(relative=relative):
                outcome = capture_approved_snapshot(
                    self.root,
                    relative,  # type: ignore[arg-type]
                    expected_digest=APPROVED_DIGEST,
                    expected_size=APPROVED_SIZE,
                )
                self.assertFalse(outcome.ok)
                self.assertIsNone(outcome.snapshot)
                self.assertEqual(outcome.reason, "the approved path is empty")

    def test_excluded_private_and_generated_paths_are_refused(self) -> None:
        self.write("docs/notes.md", APPROVED)
        for relative in (
            "node_modules/pkg/notes.md",
            ".git/notes.md",
            ".projectbrain-private/inbox/raw.md",
            "vendor/lib/notes.md",
            "build/output.md",
            "secrets/notes.md",
            "credentials.md",
            "id_rsa.md",
            ".projectbrain-curation-abc/notes.md",
            ".PROJECTBRAIN-CURATION-abc/notes.md",
            "docs/.ProjectBrain-Curation-x/notes.md",
            "docs/node_modules/notes.md",
        ):
            with self.subTest(relative=relative):
                outcome = self.capture(relative)
                self.assertFalse(outcome.ok)
                self.assertIsNone(outcome.snapshot)
                self.assertEqual(outcome.reason, "the approved path is excluded")

    def test_a_supplied_knowledge_path_must_obey_the_configuration_rules(self) -> None:
        self.write("docs/notes.md", APPROVED)
        for knowledge_path in (
            "",
            "..",
            "knowledge/../secrets",
            "/absolute",
            ".hidden",
            "node_modules",
            "assets",
            "LICENSE",
            ".projectbrain-curation-abc",
            ".PROJECTBRAIN-CURATION-abc",
            "know\ud800ledge",
            42,
        ):
            with self.subTest(knowledge_path=knowledge_path):
                outcome = capture_approved_snapshot(
                    self.root,
                    "docs/notes.md",
                    expected_digest=APPROVED_DIGEST,
                    expected_size=APPROVED_SIZE,
                    knowledge_path=knowledge_path,  # type: ignore[arg-type]
                )
                self.assertFalse(outcome.ok)
                self.assertIsNone(outcome.snapshot)
                self.assertEqual(outcome.reason, "the knowledge path is invalid")

    def test_a_valid_supplied_knowledge_path_is_still_honored(self) -> None:
        self.write("docs/notes.md", APPROVED)
        self.write("notes/page.md", APPROVED)
        allowed = self.capture("docs/notes.md", knowledge_path="notes")
        self.assertTrue(allowed.ok)
        assert allowed.snapshot is not None
        allowed.snapshot.close()
        refused = self.capture("notes/page.md", knowledge_path="notes")
        self.assertFalse(refused.ok)
        self.assertEqual(
            refused.reason, "the approved path is inside the knowledge directory"
        )

    def test_knowledge_paths_are_refused_by_default(self) -> None:
        self.write("knowledge/inbox/capture-1.md", APPROVED)
        outcome = self.capture("knowledge/inbox/capture-1.md")
        self.assertFalse(outcome.ok)
        self.assertEqual(
            outcome.reason, "the approved path is inside the knowledge directory"
        )
        allowed = self.capture("knowledge/inbox/capture-1.md", knowledge_path=None)
        self.assertTrue(allowed.ok)
        assert allowed.snapshot is not None
        allowed.snapshot.close()

    def test_unknown_file_types_are_refused(self) -> None:
        self.write_bytes("docs/diagram.png", b"\x89PNG\r\n")
        self.write_bytes("docs/archive.zip", b"PK\x03\x04")
        self.write_bytes("docs/notes", b"plain")
        for relative in ("docs/diagram.png", "docs/archive.zip", "docs/notes"):
            with self.subTest(relative=relative):
                outcome = self.capture(relative)
                self.assertFalse(outcome.ok)
                self.assertEqual(outcome.reason, "the approved file type is unknown")

    def test_binary_and_non_utf8_content_is_refused(self) -> None:
        self.write_bytes("docs/binary.md", b"text\x00more")
        self.write_bytes("docs/latin.md", "café".encode("latin-1"))
        self.write_bytes("docs/utf16.md", "﻿hello".encode("utf-16"))
        binary = self.capture("docs/binary.md")
        self.assertFalse(binary.ok)
        self.assertEqual(binary.reason, "the approved file is binary")
        latin = self.capture("docs/latin.md")
        self.assertFalse(latin.ok)
        self.assertEqual(latin.reason, "the approved file is not UTF-8 text")
        utf16 = self.capture("docs/utf16.md")
        self.assertFalse(utf16.ok)
        self.assertEqual(utf16.reason, "the approved file is not UTF-8 text")

    def test_oversized_files_are_refused(self) -> None:
        limit = approved_snapshot.MAX_SNAPSHOT_BYTES
        self.write_bytes("docs/big.md", b"a" * (limit + 1))
        oversized = self.capture("docs/big.md")
        self.assertFalse(oversized.ok)
        self.assertEqual(oversized.reason, "the approved file exceeds the size limit")
        edge_bytes = b"a" * limit
        self.write_bytes("docs/edge.md", edge_bytes)
        edge = self.capture(
            "docs/edge.md",
            expected_digest=hashlib.sha256(edge_bytes).hexdigest(),
            expected_size=limit,
        )
        self.assertTrue(edge.ok)
        assert edge.snapshot is not None
        edge.snapshot.close()

    def test_default_capture_keeps_existing_hard_link_behaviour(self) -> None:
        target = self.write("docs/notes.md", APPROVED)
        os.link(target, self.base / "second-link.md")
        outcome = self.capture("docs/notes.md")
        self.assertTrue(outcome.ok)
        assert outcome.snapshot is not None
        self.assertEqual(outcome.snapshot.read(), APPROVED_BYTES)
        outcome.snapshot.close()

    def test_configured_size_limit_is_enforced(self) -> None:
        self.write("docs/notes.md", APPROVED)
        outcome = self.capture("docs/notes.md", max_bytes=len(APPROVED_BYTES) - 1)
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.reason, "the approved file exceeds the size limit")
        invalid = self.capture("docs/notes.md", max_bytes=-5)
        self.assertFalse(invalid.ok)
        self.assertEqual(invalid.reason, "the size limit is invalid")

    def test_the_caller_cannot_raise_the_size_limit(self) -> None:
        limit = approved_snapshot.MAX_SNAPSHOT_BYTES
        data = b"a" * (limit + 1)
        self.write_bytes("docs/big.md", data)
        outcome = self.capture(
            "docs/big.md",
            expected_digest=hashlib.sha256(data).hexdigest(),
            expected_size=len(data),
            max_bytes=len(data) * 2,
        )
        self.assertFalse(outcome.ok)
        self.assertIsNone(outcome.snapshot)
        self.assertEqual(outcome.reason, "the approved file exceeds the size limit")

    def test_malformed_roots_are_refused_without_leaking(self) -> None:
        self.write("docs/notes.md", APPROVED)
        for root in (None, 42, b"/tmp", self.root / "a\0b", self.root / "a\ud800b"):
            with self.subTest(root=root):
                outcome = capture_approved_snapshot(
                    root,  # type: ignore[arg-type]
                    "docs/notes.md",
                    expected_digest=APPROVED_DIGEST,
                    expected_size=APPROVED_SIZE,
                )
                self.assertFalse(outcome.ok)
                self.assertIsNone(outcome.snapshot)
                self.assertEqual(outcome.reason, "the repository root is invalid")
                self.assertNotIn("\0", outcome.reason)

    def test_missing_root_and_missing_file_are_refused(self) -> None:
        missing_root = capture_approved_snapshot(
            self.base / "absent",
            "docs/notes.md",
            expected_digest=APPROVED_DIGEST,
            expected_size=APPROVED_SIZE,
        )
        self.assertFalse(missing_root.ok)
        self.assertEqual(missing_root.reason, "the repository root is inaccessible")
        missing_file = self.capture("docs/absent.md")
        self.assertFalse(missing_file.ok)
        self.assertEqual(missing_file.reason, "the approved file is missing")

    def test_a_symlinked_root_is_resolved_to_its_target(self) -> None:
        self.write("docs/notes.md", APPROVED)
        link = self.base / "repo-link"
        link.symlink_to(self.root, target_is_directory=True)
        outcome = capture_approved_snapshot(
            link,
            "docs/notes.md",
            expected_digest=APPROVED_DIGEST,
            expected_size=APPROVED_SIZE,
        )
        self.assertTrue(outcome.ok)
        assert outcome.snapshot is not None
        outcome.snapshot.close()


class SymlinkAndTypeTests(SnapshotTestCase):
    def test_symlinked_final_component_is_refused(self) -> None:
        outside = self.base / "outside.md"
        outside.write_text("OUTSIDE-SENTINEL\n", encoding="utf-8")
        (self.root / "docs/link.md").symlink_to(outside)
        outcome = self.capture("docs/link.md")
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.reason, "the approved file is a symlink")
        self.assertIsNone(outcome.digest)
        self.assertNotIn("OUTSIDE-SENTINEL", outcome.reason)

    def test_symlinked_parent_component_is_refused(self) -> None:
        outside = self.base / "outside"
        outside.mkdir()
        (outside / "leak.md").write_text("OUTSIDE-PARENT-SENTINEL\n", encoding="utf-8")
        (self.root / "linked").symlink_to(outside, target_is_directory=True)
        outcome = self.capture("linked/leak.md")
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.reason, "the approved path contains a symlink")
        self.assertNotIn("OUTSIDE-PARENT-SENTINEL", outcome.reason)

    def test_fifo_is_refused_without_blocking(self) -> None:
        os.mkfifo(self.root / "docs/pipe.md")
        outcome = self.capture_within(
            10.0,
            "docs/pipe.md",
            expected_digest=APPROVED_DIGEST,
            expected_size=APPROVED_SIZE,
        )
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.reason, "the approved file is not a regular file")
        self.assertIsNone(outcome.snapshot)

    def test_directory_target_is_refused(self) -> None:
        (self.root / "docs/folder.md").mkdir()
        outcome = self.capture("docs/folder.md")
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.reason, "the approved file is not a regular file")


class RaceTests(SnapshotTestCase):
    def test_parent_replacement_between_stat_and_open_is_refused(self) -> None:
        self.write("docs/notes.md", APPROVED)
        (self.root / "docs-new").mkdir()
        (self.root / "docs-new/notes.md").write_text("REPLACED-SENTINEL\n", encoding="utf-8")
        real_open_child = approved_snapshot._open_child
        swapped = {"done": False}

        def swap(parent_fd: int, name: str, flags: int) -> int:
            if name == "docs" and not swapped["done"]:
                swapped["done"] = True
                (self.root / "docs").rename(self.root / "docs-original")
                (self.root / "docs-new").rename(self.root / "docs")
            return real_open_child(parent_fd, name, flags)

        with patch(
            "projectbrain.approved_snapshot._open_child", side_effect=swap
        ):
            outcome = self.capture("docs/notes.md")
        self.assertTrue(swapped["done"])
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.reason, "the approved path changed during capture")
        self.assertIsNone(outcome.digest)
        self.assertNotIn("REPLACED-SENTINEL", str(outcome.manifest()))

    def test_final_component_replaced_by_a_symlink_between_stat_and_open_is_refused(
        self,
    ) -> None:
        self.write("docs/notes.md", APPROVED)
        outside = self.base / "outside.md"
        outside.write_text("OUTSIDE-SENTINEL\n", encoding="utf-8")
        real_open_child = approved_snapshot._open_child
        swapped = {"done": False}

        def swap(parent_fd: int, name: str, flags: int) -> int:
            if name == "notes.md" and not swapped["done"]:
                swapped["done"] = True
                target = self.root / "docs/notes.md"
                target.unlink()
                target.symlink_to(outside)
            return real_open_child(parent_fd, name, flags)

        with patch(
            "projectbrain.approved_snapshot._open_child", side_effect=swap
        ):
            outcome = self.capture("docs/notes.md")
        self.assertTrue(swapped["done"])
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.reason, "the approved file is a symlink")
        self.assertNotIn("OUTSIDE-SENTINEL", str(outcome.manifest()))

    def test_final_component_replaced_by_other_content_between_stat_and_open_is_refused(
        self,
    ) -> None:
        target = self.write("docs/notes.md", APPROVED)
        self.pin_time(target)
        real_open_child = approved_snapshot._open_child
        swapped = {"done": False}

        def swap(parent_fd: int, name: str, flags: int) -> int:
            if name == "notes.md" and not swapped["done"]:
                swapped["done"] = True
                target.unlink()
                target.write_text("REPLACED-SENTINEL\n", encoding="utf-8")
            return real_open_child(parent_fd, name, flags)

        with patch(
            "projectbrain.approved_snapshot._open_child", side_effect=swap
        ):
            outcome = self.capture("docs/notes.md")
        self.assertTrue(swapped["done"])
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.reason, "the approved file changed during capture")
        self.assertNotIn("REPLACED-SENTINEL", str(outcome.manifest()))

    def test_parent_replacement_before_the_capture_is_only_caught_by_the_digest(
        self,
    ) -> None:
        self.write("docs/notes.md", APPROVED)
        (self.root / "docs-new").mkdir()
        (self.root / "docs-new/notes.md").write_text(REPLACED, encoding="utf-8")
        (self.root / "docs").rename(self.root / "docs-original")
        (self.root / "docs-new").rename(self.root / "docs")

        observed = self.capture(
            "docs/notes.md",
            expected_digest=REPLACED_DIGEST,
            expected_size=len(REPLACED_BYTES),
        )
        self.assertTrue(observed.ok)
        assert observed.snapshot is not None
        self.assertNotEqual(observed.digest, APPROVED_DIGEST)
        self.assertEqual(
            observed.snapshot.read(),
            (self.root / "docs/notes.md").read_bytes(),
        )
        observed.snapshot.close()

        guarded = self.capture(
            "docs/notes.md",
            expected_digest=APPROVED_DIGEST,
            expected_size=APPROVED_SIZE,
        )
        self.assertFalse(guarded.ok)
        self.assertEqual(
            guarded.reason, "the approved file no longer matches the approved digest"
        )

    def test_parent_replacement_after_the_traversal_keeps_the_original_bytes(
        self,
    ) -> None:
        self.write("docs/notes.md", APPROVED)
        real_open_child = approved_snapshot._open_child
        swapped = {"done": False}

        def swap(parent_fd: int, name: str, flags: int) -> int:
            if name == "notes.md" and not swapped["done"]:
                swapped["done"] = True
                (self.root / "docs").rename(self.root / "docs-original")
                (self.root / "docs-new").mkdir()
                (self.root / "docs-new/notes.md").write_text(
                    "REPLACED-SENTINEL\n", encoding="utf-8"
                )
                (self.root / "docs-new").rename(self.root / "docs")
            return real_open_child(parent_fd, name, flags)

        with patch(
            "projectbrain.approved_snapshot._open_child", side_effect=swap
        ):
            outcome = self.capture("docs/notes.md")
        self.assertTrue(swapped["done"])
        self.assertTrue(outcome.ok)
        assert outcome.snapshot is not None
        self.assertEqual(outcome.snapshot.read(), APPROVED_BYTES)
        self.assertEqual(outcome.digest, hashlib.sha256(APPROVED_BYTES).hexdigest())
        outcome.snapshot.close()

    def test_change_during_the_read_is_refused(self) -> None:
        target = self.write("docs/notes.md", APPROVED)
        self.pin_time(target)
        real_read = approved_snapshot._read_bounded

        def tamper(fd: int, limit: int) -> bytes:
            data = real_read(fd, limit)
            target.write_text(
                "CHANGED-DURING-READ with a different length\n", encoding="utf-8"
            )
            return data

        with patch("projectbrain.approved_snapshot._read_bounded", side_effect=tamper):
            outcome = self.capture("docs/notes.md")
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.reason, "the approved file changed during capture")
        self.assertIsNone(outcome.digest)

    def test_same_size_change_is_refused(self) -> None:
        target = self.write("docs/notes.md", APPROVED)
        self.pin_time(target)
        real_read = approved_snapshot._read_bounded

        def tamper(fd: int, limit: int) -> bytes:
            target.write_text(TAMPERED, encoding="utf-8")
            return real_read(fd, limit)

        with patch("projectbrain.approved_snapshot._read_bounded", side_effect=tamper):
            outcome = self.capture("docs/notes.md")
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.reason, "the approved file changed during capture")
        self.assertIsNone(outcome.digest)

    def test_restored_timestamp_change_is_reported_by_the_approved_digest(self) -> None:
        target = self.write("docs/notes.md", APPROVED)
        original = target.stat()
        real_read = approved_snapshot._read_bounded

        def tamper(fd: int, limit: int) -> bytes:
            target.write_text(TAMPERED, encoding="utf-8")
            os.utime(target, ns=(original.st_atime_ns, original.st_mtime_ns))
            return real_read(fd, limit)

        with patch("projectbrain.approved_snapshot._read_bounded", side_effect=tamper):
            guarded = self.capture(
                "docs/notes.md",
                expected_digest=APPROVED_DIGEST,
                expected_size=APPROVED_SIZE,
            )
        self.assertFalse(guarded.ok)
        self.assertIn(
            guarded.reason,
            {
                "the approved file changed during capture",
                "the approved file no longer matches the approved digest",
            },
        )

        with patch("projectbrain.approved_snapshot._read_bounded", side_effect=tamper):
            observed = self.capture(
                "docs/notes.md",
                expected_digest=TAMPERED_DIGEST,
                expected_size=APPROVED_SIZE,
            )
        if observed.ok:
            assert observed.snapshot is not None
            self.assertEqual(observed.digest, TAMPERED_DIGEST)
            self.assertEqual(observed.snapshot.read(), TAMPERED_BYTES)
            observed.snapshot.close()
        else:
            self.assertEqual(
                observed.reason, "the approved file changed during capture"
            )

    def test_concurrent_rewriting_never_yields_an_approved_digest_mismatch(
        self,
    ) -> None:
        path = self.write("docs/notes.md", APPROVED)
        stop = threading.Event()

        def writer() -> None:
            while not stop.is_set():
                for body in ("A" * APPROVED_SIZE, "B" * APPROVED_SIZE, "C" * APPROVED_SIZE):
                    path.write_text(body, encoding="utf-8")

        worker = threading.Thread(target=writer, daemon=True)
        worker.start()
        try:
            for _ in range(40):
                outcome = self.capture(
                    "docs/notes.md",
                    expected_digest=APPROVED_DIGEST,
                    expected_size=APPROVED_SIZE,
                )
                if outcome.ok:
                    self.assertEqual(outcome.digest, APPROVED_DIGEST)
                    assert outcome.snapshot is not None
                    self.assertEqual(
                        hashlib.sha256(outcome.snapshot.read()).hexdigest(),
                        APPROVED_DIGEST,
                    )
                    outcome.snapshot.close()
                else:
                    self.assertTrue(outcome.blocked)
                    self.assertIsNone(outcome.snapshot)
        finally:
            stop.set()
            worker.join(5.0)
        self.assertFalse(worker.is_alive())


class PlatformTests(SnapshotTestCase):
    def test_unsupported_platform_fails_closed(self) -> None:
        self.write("docs/notes.md", APPROVED)
        with patch(
            "projectbrain.approved_snapshot.memfd_supported", return_value=False
        ):
            outcome = self.capture("docs/notes.md")
        self.assertEqual(outcome.status, "unsupported")
        self.assertFalse(outcome.ok)
        self.assertTrue(outcome.blocked)
        self.assertIsNone(outcome.snapshot)
        self.assertIsNone(outcome.digest)

    def test_unavailable_memfd_fails_closed(self) -> None:
        self.write("docs/notes.md", APPROVED)
        with patch(
            "projectbrain.approved_snapshot.os.memfd_create",
            side_effect=OSError(errno.ENOSYS, "memfd_create is not supported"),
        ):
            outcome = self.capture("docs/notes.md")
        self.assertEqual(outcome.status, "unsupported")
        self.assertFalse(outcome.ok)
        self.assertIsNone(outcome.snapshot)

    def test_sealing_failure_fails_closed(self) -> None:
        self.write("docs/notes.md", APPROVED)
        with patch(
            "projectbrain.approved_snapshot.fcntl.fcntl",
            side_effect=OSError(errno.EPERM, "sealing is not permitted"),
        ):
            outcome = self.capture("docs/notes.md")
        self.assertEqual(outcome.status, "unsupported")
        self.assertFalse(outcome.ok)
        self.assertIsNone(outcome.snapshot)

    def test_memfd_support_matches_the_running_platform(self) -> None:
        supported = approved_snapshot.memfd_supported()
        self.assertEqual(supported, os.name == "posix" and hasattr(os, "memfd_create")
                         and approved_snapshot.memfd_supported())
        if not supported:
            outcome = self.capture("docs/notes.md")
            self.assertEqual(outcome.status, "unsupported")


class SealedSnapshotTests(SnapshotTestCase):
    def test_sealed_snapshot_refuses_writes_and_resizes(self) -> None:
        self.write("docs/notes.md", APPROVED)
        outcome = self.capture("docs/notes.md")
        assert outcome.snapshot is not None
        snapshot = outcome.snapshot
        fd = snapshot.fileno()
        with self.assertRaises(OSError) as refused:
            os.write(fd, b"TAMPERED")
        self.assertIn(refused.exception.errno, {errno.EPERM, errno.EBUSY})
        with self.assertRaises(OSError):
            os.ftruncate(fd, 0)
        with self.assertRaises(OSError):
            os.pwrite(fd, b"TAMPERED", 0)
        self.assertEqual(snapshot.read(), APPROVED_BYTES)
        snapshot.close()

    def test_closed_snapshot_releases_its_descriptor(self) -> None:
        self.write("docs/notes.md", APPROVED)
        outcome = self.capture("docs/notes.md")
        assert outcome.snapshot is not None
        fd = outcome.snapshot.fileno()
        outcome.snapshot.close()
        with self.assertRaises(OSError):
            os.fstat(fd)
        with self.assertRaises(ProjectBrainError):
            outcome.snapshot.fileno()

    def test_context_manager_closes_the_snapshot(self) -> None:
        self.write("docs/notes.md", APPROVED)
        outcome = self.capture("docs/notes.md")
        assert outcome.snapshot is not None
        with outcome.snapshot as snapshot:
            fd = snapshot.fileno()
            self.assertEqual(snapshot.read(), APPROVED_BYTES)
        with self.assertRaises(OSError):
            os.fstat(fd)


class TransferTests(SnapshotTestCase):
    """The approved bytes can leave the process without an argument."""

    def test_the_approved_bytes_reach_a_child_on_a_descriptor(self) -> None:
        """A child reads the approved bytes, not an argument or a variable."""
        self.write("docs/notes.md", APPROVED)
        outcome = self.capture("docs/notes.md")
        assert outcome.snapshot is not None
        snapshot = outcome.snapshot
        descriptor = snapshot.fileno()
        argv = [
            sys.executable,
            "-c",
            f"import os,sys; sys.stdout.buffer.write(os.read({descriptor}, 65536))",
        ]
        environment = {"PATH": os.environ.get("PATH", "")}
        child = subprocess.run(
            argv,
            env=environment,
            pass_fds=(descriptor,),
            capture_output=True,
            check=False,
        )
        snapshot.close()
        self.assertEqual(child.returncode, 0)
        self.assertEqual(child.stdout, APPROVED_BYTES)
        self.assertNotIn("Approved body", " ".join(argv))
        self.assertNotIn("Approved body", " ".join(environment.values()))

    def test_sealed_bytes_fd_returns_a_readable_sealed_descriptor(self) -> None:
        """The shared primitive hands out a sealed, rewound descriptor."""
        fd = approved_snapshot.sealed_bytes_fd(APPROVED_BYTES)
        try:
            self.assertEqual(os.pread(fd, len(APPROVED_BYTES), 0), APPROVED_BYTES)
            self.assertEqual(os.read(fd, len(APPROVED_BYTES)), APPROVED_BYTES)
            with self.assertRaises(OSError):
                os.write(fd, b"TAMPERED")
        finally:
            os.close(fd)


class IsolationTests(SnapshotTestCase):
    def test_no_descriptors_are_leaked_by_success_or_failure(self) -> None:
        self.write("docs/notes.md", APPROVED)
        self.write_bytes("docs/binary.md", b"text\x00more")
        baseline = descriptor_count()
        for _ in range(20):
            outcome = self.capture("docs/notes.md")
            assert outcome.snapshot is not None
            outcome.snapshot.close()
        for relative in ("docs/binary.md", "docs/absent.md", "../outside.md"):
            self.capture(relative)
        self.assertEqual(descriptor_count(), baseline)

    def test_capture_prints_nothing_and_writes_nothing(self) -> None:
        self.write("docs/notes.md", APPROVED)
        before = sorted(path.relative_to(self.root).as_posix()
                        for path in self.root.rglob("*"))
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            outcome = self.capture("docs/notes.md")
        assert outcome.snapshot is not None
        outcome.snapshot.close()
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(err.getvalue(), "")
        after = sorted(path.relative_to(self.root).as_posix()
                       for path in self.root.rglob("*"))
        self.assertEqual(after, before)

    def test_module_imports_no_harness_model_or_profile_dependency(self) -> None:
        source = Path(approved_snapshot.__file__).read_text(encoding="utf-8")
        tree = ast.parse(source)
        absolute: set[str] = set()
        relative: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                absolute.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                name = node.module.split(".")[0] if node.module else ""
                if node.level:
                    relative.add(name)
                else:
                    absolute.add(name)
        self.assertLessEqual(
            absolute,
            {
                "__future__",
                "errno",
                "hashlib",
                "os",
                "re",
                "stat",
                "sys",
                "dataclasses",
                "pathlib",
                "fcntl",
                "typing",
            },
        )
        self.assertLessEqual(
            relative, {"discovery", "errors", "repository", "safepath"}
        )


if __name__ == "__main__":
    unittest.main()

"""Synthetic tests for the approved canonical knowledge context snapshot.

Every test uses a disposable temporary repository. No harness, model, profile,
network, or real project is involved.
"""

from __future__ import annotations

import ast
import contextlib
import errno
import hashlib
import inspect
import io
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from projectbrain import approved_snapshot, context_snapshot, repository
from projectbrain.approved_snapshot import capture_approved_snapshot
from projectbrain.context_snapshot import (
    MAX_CONTEXT_BYTES,
    MAX_CONTEXT_DEPTH,
    ApprovedContextFile,
    capture_approved_context,
)
from projectbrain.repository import Config, initialize

PAGE = (
    "---\n"
    "id: context-page\n"
    'title: "Reviewed context page"\n'
    "type: concept\n"
    "status: current\n"
    "---\n\n"
    "Approved context body for the reviewer.\n"
)
PAGE_BYTES = PAGE.encode("utf-8")
PAGE_DIGEST = hashlib.sha256(PAGE_BYTES).hexdigest()
PAGE_SIZE = len(PAGE_BYTES)
OTHER_PAGE = PAGE.replace("Approved", "Reviewed")
OTHER_PAGE_BYTES = OTHER_PAGE.encode("utf-8")
OTHER_PAGE_DIGEST = hashlib.sha256(OTHER_PAGE_BYTES).hexdigest()
REPLACED = "# Notes\n\nReplaced context body.\n"
CONTEXT_PAGE = "knowledge/context-page.md"


def descriptor_count() -> int:
    try:
        return len(os.listdir("/proc/self/fd"))
    except OSError:
        return -1


class ContextCase(unittest.TestCase):
    def setUp(self) -> None:
        self.base = Path(tempfile.mkdtemp(prefix="pb-context-snapshot-"))
        self.addCleanup(shutil.rmtree, self.base, ignore_errors=True)
        self.root = self.base / "repo"
        self.root.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        initialize(self.root, Config())

    def write(self, relative: str, text: str) -> Path:
        target = self.root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        return target

    def write_bytes(self, relative: str, data: bytes) -> Path:
        target = self.root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        return target

    def approve(
        self, relative: str, data: bytes | None = None
    ) -> ApprovedContextFile:
        if data is None:
            data = (self.root / relative).read_bytes()
        return ApprovedContextFile(
            relative, hashlib.sha256(data).hexdigest(), len(data)
        )

    def capture(self, approval: ApprovedContextFile, **kwargs: object):
        return capture_approved_context(self.root, approval, **kwargs)

    def pin_time(self, path: Path) -> None:
        """Move the modification time clearly into the past.

        Filesystem timestamps are coarse, so a change made in the same tick
        as the file creation can look unchanged. Pinning the modification time
        makes every later change visible regardless of the tick length.
        """
        info = path.stat()
        past = info.st_mtime_ns - 10_000_000_000
        os.utime(path, ns=(past, past))

    def opened_names(self) -> tuple[list[str], object]:
        """Record every child entry the capture opens."""
        names: list[str] = []
        real = approved_snapshot._open_child

        def spy(parent_fd: int, name: str, flags: int) -> int:
            names.append(name)
            return real(parent_fd, name, flags)

        return names, patch(
            "projectbrain.approved_snapshot._open_child", side_effect=spy
        )


class ApprovalTests(ContextCase):
    def test_capture_requires_an_explicit_approval(self) -> None:
        self.write(CONTEXT_PAGE, PAGE)
        with patch(
            "projectbrain.approved_snapshot._read_approved",
            side_effect=AssertionError("the repository was opened"),
        ):
            with self.assertRaises(TypeError):
                capture_approved_context(self.root, "knowledge/context-page.md")
            with self.assertRaises(TypeError):
                capture_approved_context(self.root, object())

    def test_invalid_approval_values_are_refused(self) -> None:
        self.write(CONTEXT_PAGE, PAGE)
        bad_digest = self.capture(
            ApprovedContextFile(CONTEXT_PAGE, "not-a-digest", PAGE_SIZE)
        )
        self.assertFalse(bad_digest.sealed)
        self.assertEqual(bad_digest.reason, "the approved digest is invalid")
        self.assertIsNone(bad_digest.snapshot)

        bad_size = self.capture(
            ApprovedContextFile(CONTEXT_PAGE, PAGE_DIGEST, -1)
        )
        self.assertFalse(bad_size.sealed)
        self.assertEqual(bad_size.reason, "the approved size is invalid")
        self.assertIsNone(bad_size.snapshot)

        oversized = self.capture(
            ApprovedContextFile(
                CONTEXT_PAGE, PAGE_DIGEST, MAX_CONTEXT_BYTES + 1
            )
        )
        self.assertFalse(oversized.sealed)
        self.assertEqual(
            oversized.reason, "the approved file exceeds the size limit"
        )
        self.assertIsNone(oversized.snapshot)

        resized = self.capture(
            ApprovedContextFile(CONTEXT_PAGE, PAGE_DIGEST, PAGE_SIZE + 1)
        )
        self.assertFalse(resized.sealed)
        self.assertEqual(
            resized.reason, "the approved file no longer matches the approved size"
        )
        self.assertIsNone(resized.snapshot)

    def test_an_invalid_size_limit_is_refused(self) -> None:
        self.write(CONTEXT_PAGE, PAGE)
        outcome = self.capture(self.approve(CONTEXT_PAGE), max_bytes=-5)
        self.assertFalse(outcome.sealed)
        self.assertEqual(outcome.reason, "the size limit is invalid")
        self.assertIsNone(outcome.snapshot)


class CaptureTests(ContextCase):
    def test_capture_returns_a_sealed_snapshot_of_the_approved_bytes(self) -> None:
        self.write(CONTEXT_PAGE, PAGE)
        outcome = self.capture(self.approve(CONTEXT_PAGE))
        self.assertTrue(outcome.sealed)
        self.assertEqual(outcome.status, "sealed")
        self.assertEqual(outcome.digest, PAGE_DIGEST)
        self.assertEqual(outcome.size, PAGE_SIZE)
        self.assertEqual(outcome.reason, "")
        assert outcome.snapshot is not None
        self.assertTrue(outcome.snapshot.sealed)
        self.assertEqual(outcome.snapshot.path, CONTEXT_PAGE)
        self.assertEqual(outcome.snapshot.read(), PAGE_BYTES)
        outcome.snapshot.close()

    def test_the_snapshot_keeps_the_approved_bytes_after_the_source_changes(
        self,
    ) -> None:
        self.write(CONTEXT_PAGE, PAGE)
        outcome = self.capture(self.approve(CONTEXT_PAGE))
        assert outcome.snapshot is not None
        self.write(CONTEXT_PAGE, OTHER_PAGE)
        self.assertEqual(outcome.snapshot.read(), PAGE_BYTES)
        self.assertEqual(outcome.digest, PAGE_DIGEST)
        outcome.snapshot.close()

    def test_the_manifest_carries_no_content_and_no_dispatch_signal(self) -> None:
        self.write(CONTEXT_PAGE, PAGE)
        outcome = self.capture(self.approve(CONTEXT_PAGE))
        assert outcome.snapshot is not None
        manifest = outcome.manifest()
        self.assertEqual(manifest["status"], "sealed")
        self.assertTrue(manifest["sealed"])
        self.assertFalse(manifest["dispatch_ready"])
        self.assertFalse(manifest["atomic_repository_snapshot"])
        self.assertNotIn("Approved context body", str(manifest))
        outcome.snapshot.close()

    def test_a_refused_capture_reports_no_content(self) -> None:
        self.write(CONTEXT_PAGE, PAGE)
        outcome = self.capture(
            ApprovedContextFile(CONTEXT_PAGE, "0" * 64, PAGE_SIZE)
        )
        self.assertFalse(outcome.sealed)
        self.assertIsNone(outcome.snapshot)
        self.assertIsNone(outcome.digest)
        self.assertEqual(
            outcome.reason,
            "the approved file no longer matches the approved digest",
        )
        self.assertNotIn("Approved context body", outcome.reason)


class PathPolicyTests(ContextCase):
    def test_traversal_and_absolute_paths_are_refused(self) -> None:
        self.write(CONTEXT_PAGE, PAGE)
        outside = self.base / "outside.md"
        outside.write_text("OUTSIDE-SENTINEL\n", encoding="utf-8")
        for relative in (
            "../outside.md",
            "knowledge/../../outside.md",
            "/etc/hosts",
            "C:/notes.md",
            "knowledge//context-page.md",
            "./knowledge/context-page.md",
            "knowledge/./context-page.md",
            "knowledge\\context-page.md",
            " knowledge/context-page.md",
            "",
        ):
            with self.subTest(relative=relative):
                blocked = self.capture(
                    ApprovedContextFile(relative, PAGE_DIGEST, PAGE_SIZE)
                )
                self.assertFalse(blocked.sealed)
                self.assertIsNone(blocked.snapshot)
                self.assertIsNone(blocked.digest)
                self.assertTrue(blocked.reason)
                self.assertNotIn("OUTSIDE-SENTINEL", blocked.reason)

    def test_an_approved_path_with_an_unpaired_surrogate_is_refused(self) -> None:
        self.write(CONTEXT_PAGE, PAGE)
        approval = ApprovedContextFile(
            "knowledge/context-\ud800page.md", PAGE_DIGEST, PAGE_SIZE
        )
        outcome = self.capture(approval)
        self.assertFalse(outcome.sealed)
        self.assertIsNone(outcome.snapshot)
        self.assertIsNone(outcome.digest)
        self.assertEqual(
            outcome.reason, "the approved path contains invalid characters"
        )

    def test_paths_outside_the_knowledge_directory_are_refused(self) -> None:
        self.write(CONTEXT_PAGE, PAGE)
        self.write("docs/context-page.md", PAGE)
        for relative in (
            "docs/context-page.md",
            "context-page.md",
            "knowledge",
        ):
            with self.subTest(relative=relative):
                outcome = self.capture(
                    ApprovedContextFile(relative, PAGE_DIGEST, PAGE_SIZE)
                )
                self.assertFalse(outcome.sealed)
                self.assertIsNone(outcome.snapshot)
                self.assertEqual(
                    outcome.reason,
                    "the approved path is outside the configured knowledge directory",
                )

    def test_excluded_private_and_generated_paths_are_refused(self) -> None:
        self.write(CONTEXT_PAGE, PAGE)
        for relative in (
            "knowledge/node_modules/context-page.md",
            "knowledge/Node_Modules/context-page.md",
            "knowledge/.git/context-page.md",
            "knowledge/.projectbrain-private/context-page.md",
            "knowledge/vendor/context-page.md",
            "knowledge/build/context-page.md",
            "knowledge/secrets/context-page.md",
            "knowledge/credentials/context-page.md",
            "knowledge/id_rsa.md",
            "knowledge/.projectbrain-curation-abc/context-page.md",
            "knowledge/.PROJECTBRAIN-CURATION-abc/context-page.md",
        ):
            with self.subTest(relative=relative):
                outcome = self.capture(
                    ApprovedContextFile(relative, PAGE_DIGEST, PAGE_SIZE)
                )
                self.assertFalse(outcome.sealed)
                self.assertIsNone(outcome.snapshot)
                self.assertEqual(outcome.reason, "the approved path is excluded")

    def test_the_inbox_is_refused(self) -> None:
        for relative in (
            "knowledge/inbox/capture-deadbeef-0000-4000-8000-000000000000.md",
            "knowledge/Inbox/notes.md",
            "knowledge/inbox/SCHEMA.md",
        ):
            with self.subTest(relative=relative):
                outcome = self.capture(
                    ApprovedContextFile(relative, PAGE_DIGEST, PAGE_SIZE)
                )
                self.assertFalse(outcome.sealed)
                self.assertIsNone(outcome.snapshot)
                self.assertEqual(
                    outcome.reason, "the approved path is inside the inbox"
                )

    def test_unknown_file_types_are_refused(self) -> None:
        for relative in ("knowledge/notes.txt", "knowledge/diagram.png"):
            with self.subTest(relative=relative):
                outcome = self.capture(
                    ApprovedContextFile(relative, PAGE_DIGEST, PAGE_SIZE)
                )
                self.assertFalse(outcome.sealed)
                self.assertEqual(outcome.reason, "the approved file type is unknown")

    def test_the_depth_limit_is_enforced(self) -> None:
        deep = "knowledge/" + "/".join(f"level{index}" for index in range(13))
        deep_page = f"{deep}/context-page.md"
        self.write(deep_page, PAGE)
        refused = self.capture(
            ApprovedContextFile(deep_page, PAGE_DIGEST, PAGE_SIZE)
        )
        self.assertFalse(refused.sealed)
        self.assertEqual(
            refused.reason, "the approved path exceeds the knowledge depth limit"
        )
        allowed = "knowledge/" + "/".join(
            f"level{index}" for index in range(MAX_CONTEXT_DEPTH)
        )
        allowed_page = f"{allowed}/context-page.md"
        self.write(allowed_page, PAGE)
        outcome = self.capture(self.approve(allowed_page))
        self.assertTrue(outcome.sealed)
        assert outcome.snapshot is not None
        outcome.snapshot.close()

    def test_the_knowledge_directory_cannot_be_overridden_by_the_caller(self) -> None:
        """The configuration is the only source of the knowledge directory."""
        parameters = inspect.signature(capture_approved_context).parameters
        self.assertNotIn("knowledge_path", parameters)
        self.write(CONTEXT_PAGE, PAGE)
        self.write("docs/context-page.md", PAGE)
        outside = self.capture(self.approve("docs/context-page.md"))
        self.assertFalse(outside.sealed)
        self.assertEqual(
            outside.reason,
            "the approved path is outside the configured knowledge directory",
        )

    def test_a_missing_file_and_a_missing_root_are_refused(self) -> None:
        self.write(CONTEXT_PAGE, PAGE)
        missing_file = self.capture(
            ApprovedContextFile("knowledge/absent.md", PAGE_DIGEST, PAGE_SIZE)
        )
        self.assertFalse(missing_file.sealed)
        self.assertEqual(missing_file.reason, "the approved file is missing")
        missing_root = capture_approved_context(
            self.base / "absent", self.approve(CONTEXT_PAGE)
        )
        self.assertFalse(missing_root.sealed)
        self.assertEqual(
            missing_root.reason, "the repository root is inaccessible"
        )

    def test_a_malformed_root_is_refused_without_leaking(self) -> None:
        self.write(CONTEXT_PAGE, PAGE)
        for root in (None, 42, b"/tmp"):
            with self.subTest(root=root):
                outcome = capture_approved_context(
                    root, self.approve(CONTEXT_PAGE)
                )
                self.assertFalse(outcome.sealed)
                self.assertEqual(outcome.reason, "the repository root is invalid")
                self.assertIsNone(outcome.snapshot)
        embedded = capture_approved_context(
            self.root / "a\0b", self.approve(CONTEXT_PAGE)
        )
        self.assertFalse(embedded.sealed)
        self.assertEqual(embedded.reason, "the repository root is invalid")
        self.assertNotIn("\0", embedded.reason)
        surrogate = capture_approved_context(
            self.root / "a\ud800b", self.approve(CONTEXT_PAGE)
        )
        self.assertFalse(surrogate.sealed)
        self.assertEqual(surrogate.reason, "the repository root is invalid")
        self.assertNotIn("\ud800", surrogate.reason)

    def test_an_invalid_project_configuration_is_refused(self) -> None:
        self.write(CONTEXT_PAGE, PAGE)
        (self.root / ".projectbrain.toml").write_text(
            "version = 99\n", encoding="utf-8"
        )
        outcome = self.capture(self.approve(CONTEXT_PAGE))
        self.assertFalse(outcome.sealed)
        self.assertEqual(outcome.reason, "invalid project configuration")

    def test_the_configured_knowledge_path_is_used(self) -> None:
        (self.root / ".projectbrain.toml").write_text(
            'version = 1\nknowledge_path = "notes"\n', encoding="utf-8"
        )
        self.write("notes/context-page.md", PAGE)
        self.write(CONTEXT_PAGE, PAGE)
        configured = self.capture(self.approve("notes/context-page.md"))
        self.assertTrue(configured.sealed)
        assert configured.snapshot is not None
        configured.snapshot.close()
        other = self.capture(self.approve(CONTEXT_PAGE))
        self.assertFalse(other.sealed)
        self.assertEqual(
            other.reason,
            "the approved path is outside the configured knowledge directory",
        )


class ConfigurationPolicyTests(ContextCase):
    """The knowledge directory comes from the configuration, and only from it."""

    def write_config(self, text: str) -> None:
        (self.root / ".projectbrain.toml").write_text(text, encoding="utf-8")

    def test_a_configuration_that_breaks_the_repository_rules_is_refused(self) -> None:
        self.write(CONTEXT_PAGE, PAGE)
        for knowledge_path in (
            "",
            "..",
            "knowledge/../secrets",
            "/absolute",
            ".hidden",
            "node_modules",
            "assets",
            "knowledge/.projectbrain-curation-abc",
        ):
            with self.subTest(knowledge_path=knowledge_path):
                self.write_config(
                    f'version = 1\nknowledge_path = "{knowledge_path}"\n'
                )
                outcome = self.capture(self.approve(CONTEXT_PAGE))
                self.assertFalse(outcome.sealed)
                self.assertIsNone(outcome.snapshot)
                self.assertEqual(outcome.reason, "invalid project configuration")

    def test_a_configuration_that_is_not_a_regular_file_is_refused(self) -> None:
        self.write(CONTEXT_PAGE, PAGE)
        config = self.root / ".projectbrain.toml"
        config.unlink()
        config.mkdir()
        outcome = self.capture(self.approve(CONTEXT_PAGE))
        self.assertFalse(outcome.sealed)
        self.assertEqual(outcome.reason, "invalid project configuration")

    def test_a_configuration_with_an_unpaired_surrogate_is_refused(self) -> None:
        self.write(CONTEXT_PAGE, PAGE)
        (self.root / ".projectbrain.toml").write_bytes(
            'version = 1\nknowledge_path = "know\ud800ledge"\n'.encode(
                "utf-8", "surrogatepass"
            )
        )
        outcome = self.capture(self.approve(CONTEXT_PAGE))
        self.assertFalse(outcome.sealed)
        self.assertIsNone(outcome.snapshot)
        self.assertEqual(outcome.reason, "invalid project configuration")

    def test_a_knowledge_path_that_breaks_the_repository_rules_is_refused(self) -> None:
        self.write(CONTEXT_PAGE, PAGE)
        for knowledge_path in (
            "know\ud800ledge",
            "node_modules",
            ".hidden",
            "assets",
            "knowledge/../secrets",
            "../outside",
            "knowledge/inbox",
            "knowledge/InBox",
            "inbox",
            "INBOX",
        ):
            with self.subTest(knowledge_path=knowledge_path):
                broken = Config(knowledge_path=knowledge_path)
                with patch(
                    "projectbrain.context_snapshot.load_config", return_value=broken
                ):
                    outcome = self.capture(self.approve(CONTEXT_PAGE))
                self.assertFalse(outcome.sealed)
                self.assertIsNone(outcome.snapshot)
                self.assertEqual(outcome.reason, "the knowledge path is invalid")

    def test_a_configured_knowledge_path_inside_an_inbox_is_refused(self) -> None:
        cases = (
            ("knowledge/inbox", "knowledge/inbox/capture.md"),
            ("knowledge/Inbox", "knowledge/Inbox/nested/capture.md"),
            ("inbox", "inbox/capture.md"),
            ("INBOX/raw", "INBOX/raw/capture.md"),
        )
        for knowledge_path, relative in cases:
            with self.subTest(knowledge_path=knowledge_path):
                self.write(relative, PAGE)
                self.write_config(
                    f'version = 1\nknowledge_path = "{knowledge_path}"\n'
                )
                outcome = self.capture(self.approve(relative))
                self.assertFalse(outcome.sealed)
                self.assertIsNone(outcome.snapshot)
                self.assertEqual(outcome.reason, "the knowledge path is invalid")

    def test_a_missing_knowledge_directory_reports_the_approved_path_missing(
        self,
    ) -> None:
        self.write_config('version = 1\nknowledge_path = "notes"\n')
        outcome = self.capture(
            ApprovedContextFile("notes/context-page.md", PAGE_DIGEST, PAGE_SIZE)
        )
        self.assertFalse(outcome.sealed)
        self.assertIsNone(outcome.snapshot)
        self.assertEqual(outcome.reason, "the approved path is missing")
        self.assertNotIn(str(self.root), outcome.reason)

    @unittest.skipIf(os.geteuid() == 0, "root bypasses file permissions")
    def test_a_configuration_that_cannot_be_read_is_refused(self) -> None:
        self.write(CONTEXT_PAGE, PAGE)
        config = self.root / ".projectbrain.toml"
        os.chmod(config, 0o000)
        self.addCleanup(os.chmod, config, 0o644)
        outcome = self.capture(self.approve(CONTEXT_PAGE))
        self.assertFalse(outcome.sealed)
        self.assertIsNone(outcome.snapshot)
        self.assertEqual(outcome.reason, "invalid project configuration")
        self.assertNotIn(str(self.root), outcome.reason)


class ContentPolicyTests(ContextCase):
    def test_binary_and_non_utf8_content_is_refused(self) -> None:
        self.write_bytes("knowledge/binary.md", b"text\x00more")
        self.write_bytes("knowledge/latin.md", "café".encode("latin-1"))
        self.write_bytes("knowledge/utf16.md", "﻿hello".encode("utf-16"))
        for relative, reason in (
            ("knowledge/binary.md", "the approved file is binary"),
            ("knowledge/latin.md", "the approved file is not UTF-8 text"),
            ("knowledge/utf16.md", "the approved file is not UTF-8 text"),
        ):
            with self.subTest(relative=relative):
                outcome = self.capture(self.approve(relative))
                self.assertFalse(outcome.sealed)
                self.assertEqual(outcome.reason, reason)
                self.assertIsNone(outcome.snapshot)

    def test_a_markdown_file_without_canonical_frontmatter_is_refused(self) -> None:
        self.write("knowledge/notes.md", "# Notes\n\nPlain notes.\n")
        outcome = self.capture(self.approve("knowledge/notes.md"))
        self.assertFalse(outcome.sealed)
        self.assertEqual(
            outcome.reason, "the approved file is not a canonical knowledge page"
        )
        self.assertIsNone(outcome.snapshot)

    def test_an_incomplete_or_invalid_canonical_page_is_refused(self) -> None:
        cases = (
            PAGE.replace("title: \"Reviewed context page\"\n", ""),
            PAGE.replace("type: concept", "type: unknown"),
            PAGE.replace("status: current", "status: unknown"),
            PAGE.replace("id: context-page", "id: Not A Slug"),
            PAGE.replace("---\n\n", ""),
        )
        for index, text in enumerate(cases):
            relative = f"knowledge/case{index}.md"
            with self.subTest(case=index):
                self.write(relative, text)
                outcome = self.capture(self.approve(relative))
                self.assertFalse(outcome.sealed)
                self.assertEqual(
                    outcome.reason,
                    "the approved file is not a canonical knowledge page",
                )

    def test_a_knowledge_control_file_is_captured(self) -> None:
        outcome = self.capture(self.approve("knowledge/index.md"))
        self.assertTrue(outcome.sealed)
        assert outcome.snapshot is not None
        self.assertEqual(
            outcome.snapshot.read(),
            (self.root / "knowledge/index.md").read_bytes(),
        )
        outcome.snapshot.close()


class SymlinkAndTypeTests(ContextCase):
    def test_symlinked_final_component_is_refused(self) -> None:
        outside = self.base / "outside.md"
        outside.write_text("OUTSIDE-SENTINEL\n", encoding="utf-8")
        (self.root / "knowledge/link.md").symlink_to(outside)
        outcome = self.capture(self.approve("knowledge/link.md"))
        self.assertFalse(outcome.sealed)
        self.assertEqual(outcome.reason, "the approved file is a symlink")
        self.assertIsNone(outcome.digest)
        self.assertNotIn("OUTSIDE-SENTINEL", outcome.reason)

    def test_symlinked_parent_component_is_refused(self) -> None:
        outside = self.base / "outside"
        outside.mkdir()
        (outside / "leak.md").write_text("OUTSIDE-PARENT-SENTINEL\n", encoding="utf-8")
        (self.root / "knowledge/linked").symlink_to(outside, target_is_directory=True)
        outcome = self.capture(self.approve("knowledge/linked/leak.md"))
        self.assertFalse(outcome.sealed)
        self.assertEqual(outcome.reason, "the approved path contains a symlink")
        self.assertNotIn("OUTSIDE-PARENT-SENTINEL", outcome.reason)

    def test_fifo_is_refused_without_blocking(self) -> None:
        os.mkfifo(self.root / "knowledge/pipe.md")
        box: dict[str, object] = {}

        def run() -> None:
            box["outcome"] = self.capture(
                ApprovedContextFile("knowledge/pipe.md", PAGE_DIGEST, PAGE_SIZE)
            )

        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        worker.join(10.0)
        self.assertFalse(worker.is_alive(), "the capture did not finish in time")
        outcome = box["outcome"]
        self.assertFalse(outcome.sealed)
        self.assertEqual(outcome.reason, "the approved file is not a regular file")
        self.assertIsNone(outcome.snapshot)

    def test_a_directory_is_refused(self) -> None:
        (self.root / "knowledge/folder.md").mkdir()
        outcome = self.capture(
            ApprovedContextFile("knowledge/folder.md", PAGE_DIGEST, PAGE_SIZE)
        )
        self.assertFalse(outcome.sealed)
        self.assertEqual(outcome.reason, "the approved file is not a regular file")


class HardlinkTests(ContextCase):
    def test_a_file_with_more_than_one_link_is_refused(self) -> None:
        self.write(CONTEXT_PAGE, PAGE)
        os.link(self.root / CONTEXT_PAGE, self.base / "second-link.md")
        outcome = self.capture(self.approve(CONTEXT_PAGE))
        self.assertFalse(outcome.sealed)
        self.assertEqual(outcome.reason, "the approved file has multiple links")
        self.assertIsNone(outcome.snapshot)
        self.assertIsNone(outcome.digest)

    def test_a_single_link_file_is_captured(self) -> None:
        self.write(CONTEXT_PAGE, PAGE)
        outcome = self.capture(self.approve(CONTEXT_PAGE))
        self.assertTrue(outcome.sealed)
        assert outcome.snapshot is not None
        outcome.snapshot.close()


class RaceTests(ContextCase):
    def test_parent_replacement_between_stat_and_open_is_refused(self) -> None:
        self.write(CONTEXT_PAGE, PAGE)
        (self.root / "knowledge-new").mkdir()
        (self.root / "knowledge-new/context-page.md").write_text(
            REPLACED, encoding="utf-8"
        )
        real_open_child = approved_snapshot._open_child
        swapped = {"done": False}

        def swap(parent_fd: int, name: str, flags: int) -> int:
            if name == "knowledge" and not swapped["done"]:
                swapped["done"] = True
                (self.root / "knowledge").rename(self.root / "knowledge-original")
                (self.root / "knowledge-new").rename(self.root / "knowledge")
            return real_open_child(parent_fd, name, flags)

        with patch(
            "projectbrain.approved_snapshot._open_child", side_effect=swap
        ):
            outcome = self.capture(self.approve(CONTEXT_PAGE))
        self.assertTrue(swapped["done"])
        self.assertFalse(outcome.sealed)
        self.assertEqual(outcome.reason, "the approved path changed during capture")
        self.assertIsNone(outcome.digest)
        self.assertNotIn("Replaced context body", str(outcome.manifest()))

    def test_final_component_replaced_by_a_symlink_is_refused(self) -> None:
        self.write(CONTEXT_PAGE, PAGE)
        outside = self.base / "outside.md"
        outside.write_text("OUTSIDE-SENTINEL\n", encoding="utf-8")
        real_open_child = approved_snapshot._open_child
        swapped = {"done": False}

        def swap(parent_fd: int, name: str, flags: int) -> int:
            if name == "context-page.md" and not swapped["done"]:
                swapped["done"] = True
                target = self.root / CONTEXT_PAGE
                target.unlink()
                target.symlink_to(outside)
            return real_open_child(parent_fd, name, flags)

        with patch(
            "projectbrain.approved_snapshot._open_child", side_effect=swap
        ):
            outcome = self.capture(self.approve(CONTEXT_PAGE))
        self.assertTrue(swapped["done"])
        self.assertFalse(outcome.sealed)
        self.assertEqual(outcome.reason, "the approved file is a symlink")
        self.assertNotIn("OUTSIDE-SENTINEL", str(outcome.manifest()))

    def test_final_component_replaced_by_other_content_is_refused(self) -> None:
        target = self.write(CONTEXT_PAGE, PAGE)
        self.pin_time(target)
        real_open_child = approved_snapshot._open_child
        swapped = {"done": False}

        def swap(parent_fd: int, name: str, flags: int) -> int:
            if name == "context-page.md" and not swapped["done"]:
                swapped["done"] = True
                target.unlink()
                target.write_text(REPLACED, encoding="utf-8")
            return real_open_child(parent_fd, name, flags)

        with patch(
            "projectbrain.approved_snapshot._open_child", side_effect=swap
        ):
            outcome = self.capture(self.approve(CONTEXT_PAGE))
        self.assertTrue(swapped["done"])
        self.assertFalse(outcome.sealed)
        self.assertEqual(outcome.reason, "the approved file changed during capture")
        self.assertNotIn("Replaced context body", str(outcome.manifest()))

    def test_a_change_during_the_read_is_refused(self) -> None:
        target = self.write(CONTEXT_PAGE, PAGE)
        self.pin_time(target)
        real_read = approved_snapshot._read_bounded

        def tamper(fd: int, limit: int) -> bytes:
            data = real_read(fd, limit)
            target.write_text(
                "CHANGED-DURING-READ with a different length\n", encoding="utf-8"
            )
            return data

        with patch(
            "projectbrain.approved_snapshot._read_bounded", side_effect=tamper
        ):
            outcome = self.capture(self.approve(CONTEXT_PAGE))
        self.assertFalse(outcome.sealed)
        self.assertEqual(outcome.reason, "the approved file changed during capture")
        self.assertIsNone(outcome.digest)

    def test_a_file_replaced_after_the_open_keeps_the_reviewed_bytes(self) -> None:
        target = self.write(CONTEXT_PAGE, PAGE)
        self.pin_time(target)
        real_open_child = approved_snapshot._open_child
        swapped = {"done": False}

        def swap(parent_fd: int, name: str, flags: int) -> int:
            if name == "context-page.md" and not swapped["done"]:
                swapped["done"] = True
                fd = real_open_child(parent_fd, name, flags)
                target.unlink()
                target.write_text(REPLACED, encoding="utf-8")
                return fd
            return real_open_child(parent_fd, name, flags)

        with patch(
            "projectbrain.approved_snapshot._open_child", side_effect=swap
        ):
            outcome = self.capture(self.approve(CONTEXT_PAGE))
        self.assertTrue(swapped["done"])
        self.assertFalse(outcome.sealed)
        self.assertEqual(outcome.reason, "the approved file changed during capture")

    def test_a_concurrent_rewrite_never_yields_a_different_digest(self) -> None:
        path = self.write(CONTEXT_PAGE, PAGE)
        approval = self.approve(CONTEXT_PAGE)
        stop = threading.Event()

        def writer() -> None:
            while not stop.is_set():
                path.write_text(OTHER_PAGE, encoding="utf-8")
                path.write_text(PAGE, encoding="utf-8")

        worker = threading.Thread(target=writer, daemon=True)
        worker.start()
        try:
            for _ in range(40):
                outcome = self.capture(approval)
                if outcome.sealed:
                    self.assertEqual(outcome.digest, PAGE_DIGEST)
                    assert outcome.snapshot is not None
                    self.assertEqual(
                        hashlib.sha256(outcome.snapshot.read()).hexdigest(),
                        PAGE_DIGEST,
                    )
                    outcome.snapshot.close()
                else:
                    self.assertTrue(outcome.blocked)
                    self.assertIsNone(outcome.snapshot)
        finally:
            stop.set()
            worker.join(5.0)
        self.assertFalse(worker.is_alive())


class BoundsTests(ContextCase):
    def test_oversized_files_are_refused(self) -> None:
        body = b"a" * (MAX_CONTEXT_BYTES + 1)
        self.write_bytes("knowledge/big.md", body)
        outcome = self.capture(self.approve("knowledge/big.md"))
        self.assertFalse(outcome.sealed)
        self.assertEqual(outcome.reason, "the approved file exceeds the size limit")
        self.assertIsNone(outcome.snapshot)

    def test_the_caller_cannot_raise_the_size_limit(self) -> None:
        body = b"a" * (MAX_CONTEXT_BYTES + 1)
        self.write_bytes("knowledge/big.md", body)
        outcome = self.capture(
            self.approve("knowledge/big.md"), max_bytes=MAX_CONTEXT_BYTES * 10
        )
        self.assertFalse(outcome.sealed)
        self.assertEqual(outcome.reason, "the approved file exceeds the size limit")

    def test_a_file_at_the_limit_is_captured(self) -> None:
        body = PAGE_BYTES + b"a" * (MAX_CONTEXT_BYTES - len(PAGE_BYTES))
        self.write_bytes("knowledge/edge.md", body)
        outcome = self.capture(self.approve("knowledge/edge.md"))
        self.assertTrue(outcome.sealed)
        assert outcome.snapshot is not None
        self.assertEqual(outcome.size, MAX_CONTEXT_BYTES)
        outcome.snapshot.close()


class IsolationTests(ContextCase):
    def test_only_the_approved_path_is_opened(self) -> None:
        self.write(CONTEXT_PAGE, PAGE)
        self.write("knowledge/other.md", OTHER_PAGE)
        self.write(
            "knowledge/inbox/capture-deadbeef-0000-4000-8000-000000000000.md",
            PAGE,
        )
        names, spy = self.opened_names()
        reads: list[str] = []
        real_read = repository.read_text

        def spy_read(path: Path) -> str:
            reads.append(str(path))
            return real_read(path)

        with spy, patch(
            "projectbrain.repository.read_text", side_effect=spy_read
        ):
            outcome = self.capture(self.approve(CONTEXT_PAGE))
        self.assertTrue(outcome.sealed)
        assert outcome.snapshot is not None
        outcome.snapshot.close()
        self.assertEqual(names, ["knowledge", "context-page.md"])
        # The project configuration is the only file read outside the path.
        self.assertEqual([Path(item).name for item in reads], [".projectbrain.toml"])

    def test_no_directory_is_enumerated(self) -> None:
        self.write(CONTEXT_PAGE, PAGE)
        with patch(
            "os.scandir", side_effect=AssertionError("a directory was enumerated")
        ), patch(
            "os.listdir", side_effect=AssertionError("a directory was enumerated")
        ):
            outcome = self.capture(self.approve(CONTEXT_PAGE))
        self.assertTrue(outcome.sealed)
        assert outcome.snapshot is not None
        outcome.snapshot.close()

    def test_a_refused_path_opens_nothing(self) -> None:
        self.write(CONTEXT_PAGE, PAGE)
        names, spy = self.opened_names()
        with spy:
            for relative in (
                "../outside.md",
                "knowledge/inbox/capture-deadbeef-0000-4000-8000-000000000000.md",
                "knowledge/node_modules/context-page.md",
                "knowledge/notes.txt",
            ):
                with self.subTest(relative=relative):
                    outcome = self.capture(
                        ApprovedContextFile(relative, PAGE_DIGEST, PAGE_SIZE)
                    )
                    self.assertFalse(outcome.sealed)
        self.assertEqual(names, [])

    def test_the_configuration_is_the_only_file_read_outside_the_path(self) -> None:
        self.write(CONTEXT_PAGE, PAGE)
        reads: list[str] = []
        real_read = repository.read_text

        def spy_read(path: Path) -> str:
            reads.append(str(path))
            return real_read(path)

        with patch(
            "projectbrain.repository.read_text", side_effect=spy_read
        ):
            outcome = self.capture(self.approve(CONTEXT_PAGE))
        self.assertTrue(outcome.sealed)
        assert outcome.snapshot is not None
        outcome.snapshot.close()
        self.assertEqual([Path(item).name for item in reads], [".projectbrain.toml"])

    def test_private_storage_and_the_journal_are_not_read(self) -> None:
        self.write(CONTEXT_PAGE, PAGE)
        journal = self.root / ".projectbrain-private" / "inbox" / "journal.json"
        journal.parent.mkdir(parents=True, exist_ok=True)
        journal.write_text('{"version": 1, "records": []}\n', encoding="utf-8")
        names, spy = self.opened_names()
        with spy:
            outcome = self.capture(self.approve(CONTEXT_PAGE))
        self.assertTrue(outcome.sealed)
        assert outcome.snapshot is not None
        outcome.snapshot.close()
        self.assertNotIn(".projectbrain-private", names)
        self.assertNotIn("journal.json", names)
        self.assertEqual(
            journal.read_text(encoding="utf-8"), '{"version": 1, "records": []}\n'
        )

    def test_the_capture_writes_nothing_and_prints_nothing(self) -> None:
        self.write(CONTEXT_PAGE, PAGE)
        before = {
            path.relative_to(self.root).as_posix(): path.read_bytes()
            for path in sorted(self.root.rglob("*"))
            if path.is_file()
        }
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            outcome = self.capture(self.approve(CONTEXT_PAGE))
        assert outcome.snapshot is not None
        outcome.snapshot.close()
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(err.getvalue(), "")
        after = {
            path.relative_to(self.root).as_posix(): path.read_bytes()
            for path in sorted(self.root.rglob("*"))
            if path.is_file()
        }
        self.assertEqual(after, before)

    def test_no_descriptors_are_leaked_by_success_or_failure(self) -> None:
        self.write(CONTEXT_PAGE, PAGE)
        baseline = descriptor_count()
        for _ in range(20):
            outcome = self.capture(self.approve(CONTEXT_PAGE))
            assert outcome.snapshot is not None
            outcome.snapshot.close()
        self.capture(ApprovedContextFile("knowledge/absent.md", "0" * 64, 1))
        self.capture(ApprovedContextFile("../outside.md", "0" * 64, 1))
        self.assertEqual(descriptor_count(), baseline)

    def test_the_module_depends_on_no_harness_journal_or_model(self) -> None:
        source = Path(context_snapshot.__file__).read_text(encoding="utf-8")
        tree = ast.parse(source)
        absolute: set[str] = set()
        relative: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                absolute.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                name = node.module.split(".")[0] if node.module else ""
                if node.level:
                    if name:
                        relative.add(name)
                    else:
                        relative.update(alias.name for alias in node.names)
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
                "dataclasses",
                "pathlib",
            },
        )
        self.assertLessEqual(
            relative,
            {
                "approved_snapshot",
                "discovery",
                "errors",
                "repository",
                "safepath",
                "validation",
            },
        )
        self.assertNotIn("subprocess", absolute)
        self.assertNotIn("inbox_journal", relative)
        self.assertNotIn("curation", relative)
        self.assertNotIn("inference_broker", relative)

    def test_no_outcome_is_ever_dispatch_ready(self) -> None:
        self.write(CONTEXT_PAGE, PAGE)
        sealed = self.capture(self.approve(CONTEXT_PAGE))
        assert sealed.snapshot is not None
        sealed.snapshot.close()
        blocked = self.capture(
            ApprovedContextFile("knowledge/absent.md", "0" * 64, 1)
        )
        for outcome in (sealed, blocked):
            self.assertFalse(outcome.dispatch_ready)
            self.assertFalse(outcome.atomic_repository_snapshot)
            self.assertFalse(outcome.manifest()["dispatch_ready"])
            self.assertFalse(outcome.manifest()["atomic_repository_snapshot"])

    def test_the_capture_never_journals_or_dispatches(self) -> None:
        self.write(CONTEXT_PAGE, PAGE)
        with patch(
            "projectbrain.inbox_journal.journal_input",
            side_effect=AssertionError("the input was journaled"),
        ), patch(
            "projectbrain.inbox_journal.acknowledge_input",
            side_effect=AssertionError("the input was acknowledged"),
        ):
            outcome = self.capture(self.approve(CONTEXT_PAGE))
        self.assertTrue(outcome.sealed)
        assert outcome.snapshot is not None
        outcome.snapshot.close()
        self.assertFalse((self.root / ".projectbrain-private").exists())


class PlatformTests(ContextCase):
    def test_an_unsupported_platform_fails_closed(self) -> None:
        self.write(CONTEXT_PAGE, PAGE)
        with patch(
            "projectbrain.approved_snapshot.memfd_supported", return_value=False
        ):
            outcome = self.capture(self.approve(CONTEXT_PAGE))
        self.assertEqual(outcome.status, "unsupported")
        self.assertFalse(outcome.sealed)
        self.assertTrue(outcome.blocked)
        self.assertIsNone(outcome.snapshot)
        self.assertIsNone(outcome.digest)

    def test_missing_descriptor_traversal_fails_closed(self) -> None:
        self.write(CONTEXT_PAGE, PAGE)
        with patch(
            "projectbrain.context_snapshot._SECURE_IO_SUPPORTED", False
        ):
            outcome = self.capture(self.approve(CONTEXT_PAGE))
        self.assertEqual(outcome.status, "unsupported")
        self.assertFalse(outcome.sealed)
        self.assertIsNone(outcome.snapshot)

    def test_an_unavailable_memfd_fails_closed(self) -> None:
        self.write(CONTEXT_PAGE, PAGE)
        with patch(
            "projectbrain.approved_snapshot.os.memfd_create",
            side_effect=OSError(errno.ENOSYS, "memfd_create is not supported"),
        ):
            outcome = self.capture(self.approve(CONTEXT_PAGE))
        self.assertEqual(outcome.status, "unsupported")
        self.assertFalse(outcome.sealed)
        self.assertIsNone(outcome.snapshot)

    def test_a_sealing_error_does_not_leak_a_path(self) -> None:
        self.write(CONTEXT_PAGE, PAGE)
        with patch(
            "projectbrain.approved_snapshot.sealed_bytes_fd",
            side_effect=OSError(errno.EIO, "/private/secret/path"),
        ):
            outcome = self.capture(self.approve(CONTEXT_PAGE))
        self.assertEqual(outcome.status, "unsupported")
        self.assertFalse(outcome.sealed)
        self.assertIsNone(outcome.snapshot)
        self.assertEqual(outcome.reason, "the snapshot could not be sealed")
        self.assertNotIn("private", outcome.reason)

    def test_a_blocked_seal_fails_closed(self) -> None:
        self.write(CONTEXT_PAGE, PAGE)
        with patch(
            "projectbrain.approved_snapshot.fcntl.fcntl",
            side_effect=OSError(errno.EPERM, "sealing is not permitted"),
        ):
            outcome = self.capture(self.approve(CONTEXT_PAGE))
        self.assertEqual(outcome.status, "unsupported")
        self.assertFalse(outcome.sealed)
        self.assertIsNone(outcome.snapshot)


class SealedHandleTests(ContextCase):
    def test_the_sealed_handle_refuses_writes_and_resizes(self) -> None:
        self.write(CONTEXT_PAGE, PAGE)
        outcome = self.capture(self.approve(CONTEXT_PAGE))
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
        self.assertEqual(snapshot.read(), PAGE_BYTES)
        snapshot.close()

    def test_a_closed_handle_releases_its_descriptor(self) -> None:
        self.write(CONTEXT_PAGE, PAGE)
        outcome = self.capture(self.approve(CONTEXT_PAGE))
        assert outcome.snapshot is not None
        fd = outcome.snapshot.fileno()
        outcome.snapshot.close()
        with self.assertRaises(OSError):
            os.fstat(fd)


class PermissionTests(ContextCase):
    """A refusal never carries the file name or the operating system text."""

    def test_an_unreadable_root_is_refused(self) -> None:
        self.write(CONTEXT_PAGE, PAGE)

        def deny(path: object, flags: int, *args: object, **kwargs: object) -> int:
            raise PermissionError(errno.EACCES, "Permission denied", str(path))

        with patch("projectbrain.approved_snapshot.os.open", side_effect=deny):
            outcome = self.capture(self.approve(CONTEXT_PAGE))
        self.assertFalse(outcome.sealed)
        self.assertIsNone(outcome.snapshot)
        self.assertEqual(outcome.reason, "the repository root is inaccessible")
        self.assertNotIn("Permission denied", outcome.reason)
        self.assertNotIn(str(self.root), outcome.reason)

    def test_an_unreadable_parent_directory_is_refused(self) -> None:
        self.write(CONTEXT_PAGE, PAGE)
        real_open = os.open

        def deny_child(
            path: object, flags: int, *args: object, **kwargs: object
        ) -> int:
            if "dir_fd" in kwargs:
                raise PermissionError(errno.EACCES, "Permission denied", str(path))
            return real_open(path, flags, *args, **kwargs)

        with patch(
            "projectbrain.approved_snapshot.os.open", side_effect=deny_child
        ):
            outcome = self.capture(self.approve(CONTEXT_PAGE))
        self.assertFalse(outcome.sealed)
        self.assertIsNone(outcome.snapshot)
        self.assertEqual(outcome.reason, "the approved path is inaccessible")
        self.assertNotIn("Permission denied", outcome.reason)

    def test_an_unreadable_approved_file_is_refused(self) -> None:
        self.write(CONTEXT_PAGE, PAGE)
        real_open = os.open

        def deny_file(
            path: object, flags: int, *args: object, **kwargs: object
        ) -> int:
            if kwargs.get("dir_fd") is not None and str(path) == "context-page.md":
                raise PermissionError(errno.EACCES, "Permission denied", str(path))
            return real_open(path, flags, *args, **kwargs)

        with patch(
            "projectbrain.approved_snapshot.os.open", side_effect=deny_file
        ):
            outcome = self.capture(self.approve(CONTEXT_PAGE))
        self.assertFalse(outcome.sealed)
        self.assertIsNone(outcome.snapshot)
        self.assertEqual(outcome.reason, "the approved file is inaccessible")
        self.assertNotIn("Permission denied", outcome.reason)

    @unittest.skipIf(os.geteuid() == 0, "root bypasses directory permissions")
    def test_a_directory_without_permission_is_refused(self) -> None:
        locked = self.root / "knowledge" / "locked"
        locked.mkdir()
        (locked / "page.md").write_text(PAGE, encoding="utf-8")
        approval = self.approve("knowledge/locked/page.md")
        os.chmod(locked, 0o000)
        self.addCleanup(os.chmod, locked, 0o755)
        outcome = self.capture(approval)
        self.assertFalse(outcome.sealed)
        self.assertIsNone(outcome.snapshot)
        self.assertEqual(outcome.reason, "the approved path is inaccessible")


class HardlinkRaceTests(ContextCase):
    def test_a_hard_link_that_appears_during_the_read_is_refused(self) -> None:
        target = self.write(CONTEXT_PAGE, PAGE)
        self.pin_time(target)
        real_read = approved_snapshot._read_bounded
        linked = {"done": False}

        def link_during_read(fd: int, limit: int) -> bytes:
            data = real_read(fd, limit)
            if not linked["done"]:
                linked["done"] = True
                os.link(target, self.base / "second-link.md")
            return data

        with patch(
            "projectbrain.approved_snapshot._read_bounded", side_effect=link_during_read
        ):
            outcome = self.capture(self.approve(CONTEXT_PAGE))
        self.assertTrue(linked["done"])
        self.assertFalse(outcome.sealed)
        self.assertIsNone(outcome.snapshot)
        self.assertIsNone(outcome.digest)
        self.assertEqual(outcome.reason, "the approved file has multiple links")

    def test_a_hard_link_that_appears_before_the_entry_recheck_is_refused(self) -> None:
        target = self.write(CONTEXT_PAGE, PAGE)
        self.pin_time(target)
        real_read = approved_snapshot._read_bounded
        real_fstat = os.fstat
        state = {"read": False, "linked": False}

        def mark_read(fd: int, limit: int) -> bytes:
            data = real_read(fd, limit)
            state["read"] = True
            return data

        def fstat_then_link(fd: int) -> os.stat_result:
            info = real_fstat(fd)
            if state["read"] and not state["linked"]:
                state["linked"] = True
                os.link(target, self.base / "second-link.md")
            return info

        with patch(
            "projectbrain.approved_snapshot._read_bounded", side_effect=mark_read
        ), patch("projectbrain.approved_snapshot.os.fstat", side_effect=fstat_then_link):
            outcome = self.capture(self.approve(CONTEXT_PAGE))
        self.assertTrue(state["linked"])
        self.assertFalse(outcome.sealed)
        self.assertIsNone(outcome.snapshot)
        self.assertIsNone(outcome.digest)
        self.assertEqual(
            outcome.reason, "the approved file changed during capture"
        )

    def test_a_hard_link_that_appears_before_the_open_is_refused(self) -> None:
        target = self.write(CONTEXT_PAGE, PAGE)
        os.link(target, self.base / "second-link.md")
        outcome = self.capture(self.approve(CONTEXT_PAGE))
        self.assertFalse(outcome.sealed)
        self.assertEqual(outcome.reason, "the approved file has multiple links")


class SharedTraversalTests(ContextCase):
    def test_the_capture_uses_the_shared_descriptor_reader(self) -> None:
        self.write(CONTEXT_PAGE, PAGE)
        with patch(
            "projectbrain.approved_snapshot._read_approved",
            return_value=(None, None, "the shared reader was used"),
        ) as reader:
            outcome = self.capture(self.approve(CONTEXT_PAGE))
        self.assertTrue(reader.called)
        self.assertEqual(outcome.reason, "the shared reader was used")
        self.assertTrue(reader.call_args.kwargs["require_single_link"])
        self.assertTrue(reader.call_args.kwargs["recheck_entry"])

    def test_the_capture_keeps_no_second_traversal(self) -> None:
        for name in (
            "_directory_flags",
            "_file_flags",
            "_open_child",
            "_open_directory",
            "_read_regular",
            "_read_bounded",
            "_identity",
            "_entry_matches",
            "_read_approved_file",
        ):
            with self.subTest(name=name):
                self.assertFalse(hasattr(context_snapshot, name))

    def test_both_capture_routes_refuse_the_same_ways(self) -> None:
        self.write(CONTEXT_PAGE, PAGE)
        outside = self.base / "outside.md"
        outside.write_text("OUTSIDE-SENTINEL\n", encoding="utf-8")
        (self.root / "knowledge/link.md").symlink_to(outside)
        (self.root / "knowledge/folder.md").mkdir()
        (self.root / "docs").mkdir()
        (self.root / "docs/link.md").symlink_to(outside)
        (self.root / "docs/folder.md").mkdir()
        cases = (
            ("knowledge/absent.md", "docs/absent.md", "the approved file is missing"),
            (
                "knowledge/link.md",
                "docs/link.md",
                "the approved file is a symlink",
            ),
            (
                "knowledge/folder.md",
                "docs/folder.md",
                "the approved file is not a regular file",
            ),
        )
        for context_path, snapshot_path, reason in cases:
            with self.subTest(path=context_path):
                context_outcome = self.capture(
                    ApprovedContextFile(context_path, PAGE_DIGEST, PAGE_SIZE)
                )
                snapshot_outcome = capture_approved_snapshot(
                    self.root,
                    snapshot_path,
                    expected_digest=PAGE_DIGEST,
                    expected_size=PAGE_SIZE,
                    knowledge_path=None,
                )
                self.assertEqual(context_outcome.reason, reason)
                self.assertEqual(snapshot_outcome.reason, reason)
                self.assertNotIn("OUTSIDE-SENTINEL", context_outcome.reason)


class SealedSemanticsTests(ContextCase):
    def test_a_sealed_page_is_not_a_lint_result(self) -> None:
        """A broken link and a reused identifier do not stop a seal."""
        broken = PAGE.replace(
            "Approved context body for the reviewer.",
            "See [missing](nowhere.md).",
        )
        self.write("knowledge/linked-page.md", broken)
        self.write("knowledge/twin.md", PAGE)
        outcome = self.capture(self.approve("knowledge/linked-page.md"))
        self.assertTrue(outcome.sealed)
        assert outcome.snapshot is not None
        self.assertEqual(outcome.snapshot.read(), broken.encode("utf-8"))
        outcome.snapshot.close()


if __name__ == "__main__":
    unittest.main()

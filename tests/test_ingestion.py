from __future__ import annotations

import contextlib
import hashlib
import io
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from projectbrain import ingestion
from projectbrain.cli import main
from projectbrain.curation import curation_plan, pending_inbox, run_curation
from projectbrain.errors import ProjectBrainError
from projectbrain.ingestion import (
    classify_inbox,
    preflight_inbox,
    raw_input_id,
    verify_input_digest,
)
from projectbrain.repository import Config, capture, initialize

HARNESS_COMMANDS = {"opencode", "hermes"}


class _FakeDirEntry:
    def __init__(self, name: str) -> None:
        self.name = name


class _FakeScandir:
    def __init__(self, entries, on_close) -> None:
        self._entries = iter(entries)
        self._on_close = on_close

    def __enter__(self):
        return self

    def __exit__(self, *exc: object) -> bool:
        self._on_close()
        return False

    def __iter__(self):
        return self

    def __next__(self):
        return next(self._entries)


@contextlib.contextmanager
def patched_harness_run(**mock_kwargs: object):
    real_run = subprocess.run
    harness = Mock(**mock_kwargs)

    def dispatch(argv: list[str], *args: object, **kwargs: object):
        if argv and argv[0] in HARNESS_COMMANDS:
            return harness(argv, *args, **kwargs)
        return real_run(argv, *args, **kwargs)

    with patch("projectbrain.curation.subprocess.run", new=dispatch):
        yield harness


class InboxCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.root = self.base / "repo"
        self.root.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        initialize(self.root, Config())

    def write_bytes(self, relative: str, data: bytes) -> Path:
        target = self.root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        return target

    def write_text(self, relative: str, text: str) -> Path:
        return self.write_bytes(relative, text.encode("utf-8"))

    def relative(self, path: Path) -> str:
        return path.relative_to(self.root).as_posix()


class ClassificationTests(InboxCase):
    def test_legacy_receipt_uuid_and_digest_are_preserved(self) -> None:
        receipt = capture(self.root, "Approved summary", [])
        relative = self.relative(receipt)
        scan = classify_inbox(self.root, Config())
        self.assertTrue(scan.complete)
        item = next(item for item in scan.inputs if item.path == relative)
        text = receipt.read_text(encoding="utf-8")
        self.assertIn("id: capture-", text)
        receipt_id = next(
            line.split(": ", 1)[1] for line in text.splitlines()
            if line.startswith("id: ")
        )
        self.assertEqual(item.kind, "receipt")
        self.assertEqual(item.status, "pending")
        self.assertEqual(item.input_id, receipt_id)
        self.assertEqual(item.digest, hashlib.sha256(receipt.read_bytes()).hexdigest())
        self.assertTrue(item.eligible_for_model)
        self.assertEqual(pending_inbox(self.root, Config()), [relative])
        self.assertEqual(preflight_inbox(self.root, Config()).inputs, scan.inputs)

        receipt.write_text(text.replace("status: pending", "status: processed"),
                           encoding="utf-8")
        processed = classify_inbox(self.root, Config()).inputs[0]
        self.assertEqual(processed.input_id, receipt_id)
        self.assertEqual(processed.status, "processed")
        self.assertEqual(pending_inbox(self.root, Config()), [])

    def test_receipt_requires_capture_filename_or_explicit_type(self) -> None:
        unrelated = self.write_text(
            "knowledge/inbox/unrelated.md",
            "---\ntitle: Notes\ntype: note\n---\nbody\n",
        )
        status_only = self.write_text(
            "knowledge/inbox/status.md",
            "---\nstatus: pending\n---\nbody\n",
        )
        capture_named = self.write_text(
            "knowledge/inbox/capture-deadbeef-0000-4000-8000-000000000000.md",
            "no frontmatter\n",
        )
        missing_id = self.write_text(
            "knowledge/inbox/missing.md",
            "---\ntitle: Title\ntype: capture\nstatus: pending\n---\nbody\n",
        )
        malformed_explicit = self.write_text(
            "knowledge/inbox/malformed-explicit.md",
            "---\ntype: capture\ntitle: A\ntitle: B\n---\nbody\n",
        )
        raw_txt = self.write_text(
            "knowledge/inbox/capture-deadbeef-0000-4000-8000-000000000001.txt",
            "---\ntitle: Title\ntype: capture\nstatus: pending\n---\nbody\n",
        )
        unsupported = self.write_text(
            "knowledge/inbox/data.json", '{"a": 1}\n'
        )
        uppercase = self.write_text(
            "knowledge/inbox/NOTES.MD", "# Raw uppercase markdown\n"
        )

        scan = classify_inbox(self.root, Config())
        by_path = {item.path: item for item in scan.inputs}
        for path in (unrelated, status_only, raw_txt, uppercase):
            item = by_path[self.relative(path)]
            self.assertEqual(item.kind, "raw", path)
            self.assertEqual(item.status, "pending", path)
        self.assertFalse(by_path[self.relative(raw_txt)].eligible_for_model)
        malformed = by_path[self.relative(capture_named)]
        self.assertEqual(malformed.kind, "receipt")
        self.assertEqual(malformed.status, "blocked")
        self.assertEqual(malformed.reason, "malformed receipt metadata")
        self.assertEqual(by_path[self.relative(missing_id)].reason,
                         "missing receipt metadata")
        self.assertEqual(by_path[self.relative(malformed_explicit)].reason,
                         "malformed receipt metadata")
        self.assertEqual(by_path[self.relative(unsupported)].reason,
                         "unsupported file type")
        self.assertEqual(pending_inbox(self.root, Config()), [])

    def test_mixed_inbox_blocks_unsafe_items_individually_and_withholds_raw(self) -> None:
        receipt = capture(self.root, "Approved summary", [])
        nested = capture(self.root, "Nested summary", [])
        nested_target = self.root / "knowledge/inbox/nested"
        nested_target.mkdir(parents=True)
        nested = nested.rename(nested_target / nested.name)

        raw_text = self.write_text(
            "knowledge/inbox/meeting.txt", "RAW-SENTINEL meeting notes\n"
        )
        raw_markdown = self.write_text(
            "knowledge/inbox/notes.md", "# Raw notes\nRAW-SENTINEL body\n"
        )
        frontmatter_markdown = self.write_text(
            "knowledge/inbox/frontmatter.md",
            "---\ntitle: Meeting notes\ntype: note\n---\nRAW-SENTINEL body\n",
        )
        malformed = self.write_text(
            "knowledge/inbox/bad.md",
            "---\ntitle: RAW-TITLE-SENTINEL\ntype: capture\n"
            "status: pending\n---\nRAW-SENTINEL body\n",
        )
        invalid_utf8 = self.write_bytes(
            "knowledge/inbox/latin1.txt", b"caf\xe9 RAW-SENTINEL\n"
        )
        binary = self.write_bytes(
            "knowledge/inbox/archive.txt", b"\x00\x01RAW-SENTINEL\x02"
        )
        unsupported = self.write_text(
            "knowledge/inbox/notes.json", '{"note": "RAW-SENTINEL"}\n'
        )
        oversized = self.write_bytes(
            "knowledge/inbox/large.txt", b"a" * 1000
        )
        outside = self.base / "outside"
        outside.mkdir()
        (outside / "secret.txt").write_text("OUTSIDE-SENTINEL\n", encoding="utf-8")
        symlink_file = self.root / "knowledge/inbox/escape.txt"
        symlink_file.symlink_to(outside / "secret.txt")
        symlink_dir = self.root / "knowledge/inbox/linked"
        symlink_dir.symlink_to(outside, target_is_directory=True)

        with patch("projectbrain.ingestion.MAX_INPUT_BYTES", 512):
            scan = classify_inbox(self.root, Config())

        by_path = {item.path: item for item in scan.inputs}
        self.assertEqual(scan.complete, True)
        self.assertEqual(by_path[self.relative(receipt)].status, "pending")
        self.assertEqual(by_path[self.relative(nested)].status, "pending")
        self.assertEqual(by_path[self.relative(raw_text)].kind, "raw")
        self.assertEqual(by_path[self.relative(raw_text)].status, "pending")
        self.assertFalse(by_path[self.relative(raw_text)].eligible_for_model)
        self.assertEqual(by_path[self.relative(raw_markdown)].kind, "raw")
        self.assertEqual(by_path[self.relative(raw_markdown)].status, "pending")
        self.assertEqual(by_path[self.relative(frontmatter_markdown)].kind, "raw")
        self.assertEqual(by_path[self.relative(frontmatter_markdown)].status, "pending")
        self.assertEqual(by_path[self.relative(malformed)].status, "blocked")
        self.assertEqual(by_path[self.relative(malformed)].reason,
                         "missing receipt metadata")
        self.assertEqual(by_path[self.relative(malformed)].input_id, None)
        self.assertEqual(by_path[self.relative(invalid_utf8)].reason,
                         "unsupported encoding")
        self.assertEqual(by_path[self.relative(binary)].reason, "binary input")
        self.assertEqual(by_path[self.relative(unsupported)].reason,
                         "unsupported file type")
        self.assertEqual(by_path[self.relative(oversized)].reason, "oversized input")
        self.assertEqual(by_path[self.relative(symlink_file)].reason, "symlinked input")
        self.assertEqual(by_path[self.relative(symlink_dir)].reason, "symlinked input")
        self.assertIsNone(by_path[self.relative(symlink_file)].digest)
        self.assertEqual(by_path[self.relative(symlink_file)].kind, "raw")
        self.assertFalse(any(item.path.endswith("secret.txt") for item in scan.inputs))
        self.assertNotIn("knowledge/inbox/SCHEMA.md", by_path)

        expected_inputs = sorted([self.relative(receipt), self.relative(nested)])
        self.assertEqual(pending_inbox(self.root, Config()), expected_inputs)

        # Raw material in the inbox stays reachable for a harness launched with
        # the repository root, so inbox curation is refused outright.
        with self.assertRaises(ProjectBrainError) as refusal:
            curation_plan(self.root, "inbox", Config())
        self.assertIn("inbox curation refused", str(refusal.exception))
        for forbidden in (
            "RAW-SENTINEL", "RAW-TITLE-SENTINEL", "OUTSIDE-SENTINEL",
            self.relative(raw_text), self.relative(binary),
            self.relative(symlink_file),
        ):
            self.assertNotIn(forbidden, str(refusal.exception))

        private = self.base / "private"
        private.mkdir()
        for raw in (
            raw_text, raw_markdown, frontmatter_markdown, invalid_utf8,
            binary, unsupported, oversized, symlink_file, symlink_dir,
            malformed,
        ):
            raw.rename(private / raw.name)

        plan = curation_plan(self.root, "inbox", Config())
        self.assertEqual(plan.inputs, expected_inputs)
        self.assertEqual(plan.input_digests, {
            self.relative(receipt): hashlib.sha256(receipt.read_bytes()).hexdigest(),
            self.relative(nested): hashlib.sha256(nested.read_bytes()).hexdigest(),
        })
        self.assertNotIn(self.relative(binary), plan.review)
        self.assertNotIn(self.relative(symlink_file), plan.review)
        self.assertNotIn(self.relative(raw_text), plan.inputs)
        self.assertNotIn(self.relative(raw_markdown), plan.inputs)
        self.assertNotIn(self.relative(frontmatter_markdown), plan.inputs)
        self.assertNotIn(self.relative(unsupported), plan.review)
        for forbidden in ("RAW-SENTINEL", "RAW-TITLE-SENTINEL", "OUTSIDE-SENTINEL"):
            self.assertNotIn(forbidden, plan.review)
            self.assertNotIn(forbidden, plan.prompt)

    def test_changed_content_keeps_id_changes_digest_and_blocks_review(self) -> None:
        receipt = capture(self.root, "Approved summary", [])
        relative = self.relative(receipt)
        first = classify_inbox(self.root, Config()).inputs[0]
        receipt.write_text(receipt.read_text(encoding="utf-8") + "\nAdditional claim.\n",
                           encoding="utf-8")
        second = classify_inbox(self.root, Config()).inputs[0]
        self.assertEqual(second.input_id, first.input_id)
        self.assertNotEqual(second.digest, first.digest)
        changed = classify_inbox(
            self.root, Config(), expected_digests={relative: first.digest}
        ).inputs[0]
        self.assertTrue(changed.blocked)
        self.assertEqual(changed.input_id, first.input_id)
        self.assertEqual(changed.digest, second.digest)
        self.assertEqual(changed.reason, "input digest changed since selection")
        self.assertEqual(pending_inbox(self.root, Config()), [relative])

        with self.assertRaisesRegex(ProjectBrainError, "digest changed"):
            verify_input_digest(self.root, relative, first.digest)
        verify_input_digest(self.root, relative, second.digest)
        plan = curation_plan(self.root, "inbox", Config())
        receipt.write_text(receipt.read_text(encoding="utf-8") + "\nLater edit.\n",
                           encoding="utf-8")
        with patched_harness_run() as run:
            with self.assertRaisesRegex(ProjectBrainError, "digest changed"):
                run_curation(plan, confirmed=True)
            run.assert_not_called()
        self.assertFalse((self.root / ".projectbrain.lock").exists())
        self.assertEqual(list(self.root.glob(".projectbrain-curation-*")), [])

    def test_raw_drop_stable_id_survives_content_change(self) -> None:
        raw = self.write_text("knowledge/inbox/meeting.txt", "first version\n")
        relative = self.relative(raw)
        first = classify_inbox(self.root, Config()).inputs[0]
        self.assertEqual(first.input_id, raw_input_id(relative))
        raw.write_text("second version\n", encoding="utf-8")
        second = classify_inbox(self.root, Config()).inputs[0]
        self.assertEqual(second.input_id, first.input_id)
        self.assertNotEqual(second.digest, first.digest)
        changed = classify_inbox(
            self.root, Config(), expected_digests={first.input_id: first.digest}
        ).inputs[0]
        self.assertTrue(changed.blocked)
        self.assertEqual(changed.reason, "input digest changed since selection")

    def test_raw_only_inbox_never_launches_or_enters_manifest(self) -> None:
        raw = self.write_text(
            "knowledge/inbox/meeting.txt", "RAW-SENTINEL approved minutes\n"
        )
        with self.assertRaises(ProjectBrainError) as refusal:
            curation_plan(self.root, "inbox", Config())
        self.assertIn("inbox curation refused", str(refusal.exception))
        self.assertNotIn("RAW-SENTINEL", str(refusal.exception))
        self.assertNotIn(self.relative(raw), str(refusal.exception))

        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                patch("projectbrain.cli.run_curation") as launch:
            code = main(["--root", str(self.root), "curate", "inbox", "--run", "--yes"])
        self.assertEqual(code, 1)
        self.assertIn("inbox curation refused", err.getvalue())
        self.assertNotIn("RAW-SENTINEL", err.getvalue())
        self.assertNotIn(self.relative(raw), err.getvalue())
        launch.assert_not_called()
        self.assertFalse((self.root / ".projectbrain.lock").exists())
        self.assertEqual(list(self.root.glob(".projectbrain-curation-*")), [])

    def test_parent_symlink_swap_is_blocked_without_reading_outside(self) -> None:
        receipt = capture(self.root, "Approved summary", [])
        nested = self.root / "knowledge/inbox/sub"
        nested.mkdir()
        (nested / "inside.txt").write_text("inside\n", encoding="utf-8")
        outside = self.base / "outside-parent"
        outside.mkdir()
        (outside / "leak.txt").write_text("OUTSIDE-PARENT-SENTINEL\n", encoding="utf-8")
        real_open = ingestion._open_child_directory
        swapped = {"done": False}

        def swap_parent(dir_fd: int, name: str) -> tuple[int | None, str]:
            if name == "sub" and not swapped["done"]:
                swapped["done"] = True
                path = self.root / "knowledge/inbox/sub"
                path.rename(self.root / "knowledge/inbox/sub-real")
                path.symlink_to(outside, target_is_directory=True)
            return real_open(dir_fd, name)

        with patch("projectbrain.ingestion._open_child_directory", side_effect=swap_parent):
            scan = classify_inbox(self.root, Config())
            pending = pending_inbox(self.root, Config())
        self.assertTrue(swapped["done"])
        by_path = {item.path: item for item in scan.inputs}
        self.assertEqual(by_path["knowledge/inbox/sub"].status, "blocked")
        self.assertEqual(by_path["knowledge/inbox/sub"].reason, "symlinked input")
        self.assertFalse(any(path.startswith("knowledge/inbox/sub/") for path in by_path))
        self.assertEqual(pending, [self.relative(receipt)])
        self.assertNotIn("knowledge/inbox/sub-real/inside.txt", by_path)
        self.assertNotIn("OUTSIDE-PARENT-SENTINEL", str(scan))

    def test_final_symlink_and_fifo_swap_block_without_blocking_siblings(self) -> None:
        receipt = capture(self.root, "Approved summary", [])
        target = self.write_text("knowledge/inbox/target.txt", "original\n")
        outside = self.write_text("outside.txt", "OUTSIDE-FILE-SENTINEL\n")
        real_read = ingestion._read_entry_bytes
        swapped = {"done": False}

        def swap_file(parent_fd: int, name: str, max_bytes: int) -> tuple[bytes | None, str]:
            if name == "target.txt" and not swapped["done"]:
                swapped["done"] = True
                target.unlink()
                target.symlink_to(outside)
            return real_read(parent_fd, name, max_bytes)

        with patch("projectbrain.ingestion._read_entry_bytes", side_effect=swap_file):
            scan = classify_inbox(self.root, Config())
            pending = pending_inbox(self.root, Config())
        self.assertTrue(swapped["done"])
        by_path = {item.path: item for item in scan.inputs}
        self.assertEqual(by_path[self.relative(target)].status, "blocked")
        self.assertEqual(by_path[self.relative(target)].reason, "symlinked input")
        self.assertIsNone(by_path[self.relative(target)].digest)
        self.assertEqual(pending, [self.relative(receipt)])

        target.unlink()
        target.write_text("regular again\n", encoding="utf-8")
        swapped_fifo = {"done": False}

        def swap_fifo(parent_fd: int, name: str, max_bytes: int) -> tuple[bytes | None, str]:
            if name == "target.txt" and not swapped_fifo["done"]:
                swapped_fifo["done"] = True
                target.unlink()
                os.mkfifo(target)
            return real_read(parent_fd, name, max_bytes)

        with patch("projectbrain.ingestion._read_entry_bytes", side_effect=swap_fifo):
            scan = classify_inbox(self.root, Config())
            pending = pending_inbox(self.root, Config())
        self.assertTrue(swapped_fifo["done"])
        by_path = {item.path: item for item in scan.inputs}
        self.assertEqual(by_path[self.relative(target)].reason, "unsupported file type")
        self.assertEqual(pending, [self.relative(receipt)])

    def test_unsupported_platform_fails_closed_without_opening_paths(self) -> None:
        receipt = capture(self.root, "Approved summary", [])
        relative = self.relative(receipt)
        with (
            patch("projectbrain.ingestion._secure_io_supported", return_value=False),
            patch("projectbrain.ingestion._open_directory_path",
                  side_effect=AssertionError("must not open")),
        ):
            scan = classify_inbox(self.root, Config())
            self.assertFalse(scan.complete)
            self.assertIn("unsupported", scan.reason)
            with self.assertRaisesRegex(ProjectBrainError, "unsupported"):
                pending_inbox(self.root, Config())
            with self.assertRaisesRegex(ProjectBrainError, "unsupported"):
                verify_input_digest(self.root, relative, "digest")

    def test_duplicate_ids_control_paths_and_bounds_fail_safe(self) -> None:
        first = capture(self.root, "First summary", [])
        duplicate = self.root / "knowledge/inbox/duplicate.md"
        duplicate.write_bytes(first.read_bytes())
        control = capture(self.root, "Control summary", [])
        control_path = control.parent / "bad\x1bname.md"
        control.rename(control_path)

        scan = classify_inbox(self.root, Config())
        by_path = {item.path: item for item in scan.inputs}
        self.assertEqual(by_path[self.relative(first)].reason, "duplicate receipt id")
        self.assertEqual(by_path[self.relative(duplicate)].reason, "duplicate receipt id")
        self.assertEqual(by_path[self.relative(first)].status, "blocked")
        control_record = next(
            item for item in scan.inputs if item.reason == "unsafe input path"
        )
        self.assertNotIn("\x1b", control_record.path)
        self.assertIn("\\u001b", control_record.path)
        self.assertEqual(pending_inbox(self.root, Config()), [])

        nested = capture(self.root, "Nested summary", [])
        nested_dir = self.root / "knowledge/inbox/sub"
        nested_dir.mkdir()
        nested.rename(nested_dir / nested.name)
        with patch("projectbrain.ingestion.MAX_INBOX_DEPTH", 0):
            depth_scan = classify_inbox(self.root, Config())
        self.assertTrue(depth_scan.truncated)
        self.assertFalse(depth_scan.complete)
        with patch("projectbrain.ingestion.MAX_INBOX_DEPTH", 0), \
                self.assertRaisesRegex(ProjectBrainError, "incomplete"):
            pending_inbox(self.root, Config())
        with patch("projectbrain.ingestion.MAX_INBOX_ENTRIES", 1):
            limit_scan = classify_inbox(self.root, Config())
        self.assertTrue(limit_scan.truncated)
        self.assertFalse(limit_scan.complete)
        with patch("projectbrain.ingestion.MAX_INBOX_ENTRIES", 1), \
                self.assertRaisesRegex(ProjectBrainError, "incomplete"):
            pending_inbox(self.root, Config())


class BoundedEnumerationTests(InboxCase):
    def test_large_directory_is_enumerated_only_to_the_budget(self) -> None:
        entry_limit = 3
        consumed = {"count": 0}
        closed = {"done": False}
        real_scandir = os.scandir

        def entries():
            for index in range(1_000_000):
                consumed["count"] += 1
                if consumed["count"] > entry_limit + 2:
                    raise AssertionError("directory enumeration is unbounded")
                yield _FakeDirEntry(f"entry-{index:08d}.txt")

        fake = _FakeScandir(
            entries(), on_close=lambda: closed.__setitem__("done", True)
        )

        def scandir(path: object):
            if isinstance(path, int):
                return fake
            return real_scandir(path)

        with (
            patch("projectbrain.ingestion.MAX_INBOX_ENTRIES", entry_limit),
            patch(
                "projectbrain.ingestion._secure_io_supported", return_value=True
            ),
            patch(
                "projectbrain.ingestion.os.listdir",
                side_effect=AssertionError("unbounded directory listing"),
            ),
            patch("projectbrain.ingestion.os.scandir", side_effect=scandir),
        ):
            scan = classify_inbox(self.root, Config())
        self.assertLessEqual(consumed["count"], entry_limit + 1)
        self.assertTrue(closed["done"])
        self.assertTrue(scan.truncated)
        self.assertFalse(scan.complete)
        self.assertEqual(scan.reason, "inbox entry limit reached")
        self.assertEqual(len(scan.inputs), entry_limit)

    def test_scandir_open_failure_fails_closed(self) -> None:
        self.write_text("knowledge/inbox/note.txt", "note\n")
        real_scandir = os.scandir

        def scandir(path: object):
            if isinstance(path, int):
                raise OSError("directory read failed")
            return real_scandir(path)

        with (
            patch(
                "projectbrain.ingestion._secure_io_supported", return_value=True
            ),
            patch("projectbrain.ingestion.os.scandir", side_effect=scandir),
        ):
            scan = classify_inbox(self.root, Config())
        self.assertTrue(scan.truncated)
        self.assertFalse(scan.complete)
        self.assertEqual(scan.reason, "inbox directory inaccessible")
        self.assertEqual(scan.inputs, ())

    def test_scandir_iteration_failure_fails_closed_and_closes(self) -> None:
        self.write_text("knowledge/inbox/note.txt", "note\n")
        closed = {"done": False}
        real_scandir = os.scandir

        def entries():
            yield _FakeDirEntry("note.txt")
            raise OSError("directory read failed")

        fake = _FakeScandir(
            entries(), on_close=lambda: closed.__setitem__("done", True)
        )

        def scandir(path: object):
            if isinstance(path, int):
                return fake
            return real_scandir(path)

        with (
            patch(
                "projectbrain.ingestion._secure_io_supported", return_value=True
            ),
            patch("projectbrain.ingestion.os.scandir", side_effect=scandir),
        ):
            scan = classify_inbox(self.root, Config())
        self.assertTrue(closed["done"])
        self.assertTrue(scan.truncated)
        self.assertFalse(scan.complete)
        self.assertEqual(scan.reason, "inbox directory inaccessible")
        self.assertEqual(scan.inputs, ())

    def test_scan_is_deterministic_within_budget_and_truncates_over_limit(self) -> None:
        for name in ("c.txt", "a.txt", "b.txt"):
            self.write_text(f"knowledge/inbox/{name}", f"{name}\n")
        real_scandir = os.scandir

        def reversed_scandir(path: object):
            if not isinstance(path, int):
                return real_scandir(path)
            with real_scandir(path) as entries:
                names = [entry.name for entry in entries]
            return _FakeScandir(
                (_FakeDirEntry(name) for name in reversed(names)),
                on_close=lambda: None,
            )

        with (
            patch(
                "projectbrain.ingestion._secure_io_supported", return_value=True
            ),
            patch(
                "projectbrain.ingestion.os.scandir", side_effect=reversed_scandir
            ),
        ):
            with patch("projectbrain.ingestion.MAX_INBOX_ENTRIES", 10):
                complete = classify_inbox(self.root, Config())
            with patch("projectbrain.ingestion.MAX_INBOX_ENTRIES", 3):
                limited = classify_inbox(self.root, Config())
        expected = [
            f"knowledge/inbox/{name}" for name in ("a.txt", "b.txt", "c.txt")
        ]
        self.assertTrue(complete.complete)
        self.assertFalse(complete.truncated)
        self.assertEqual([item.path for item in complete.inputs], expected)
        self.assertFalse(limited.complete)
        self.assertTrue(limited.truncated)
        self.assertEqual(limited.reason, "inbox entry limit reached")
        self.assertEqual(
            [item.path for item in limited.inputs], expected[:2]
        )


class SharedClassificationTests(InboxCase):
    def test_classify_bytes_describes_a_file_like_the_scan_describes_it(self) -> None:
        receipt = capture(self.root, "Approved summary", [])
        relative = self.relative(receipt)
        data = receipt.read_bytes()
        scan = classify_inbox(self.root, Config())
        record = next(item for item in scan.inputs if item.path == relative)
        shared = ingestion.classify_bytes(relative, receipt.name, data)
        self.assertEqual(shared, record)

    def test_classify_bytes_describes_a_raw_drop_like_the_scan_describes_it(self) -> None:
        relative = "knowledge/inbox/notes.md"
        data = b"Plain drop.\n"
        self.write_bytes(relative, data)
        scan = classify_inbox(self.root, Config())
        record = next(item for item in scan.inputs if item.path == relative)
        shared = ingestion.classify_bytes(relative, "notes.md", data)
        self.assertEqual(shared, record)
        self.assertEqual(shared.kind, "raw")
        self.assertEqual(shared.status, "pending")

    def test_the_duplicate_scan_is_not_part_of_the_shared_classifier(self) -> None:
        receipt = capture(self.root, "Approved summary", [])
        duplicate = self.root / "knowledge/inbox/duplicate.md"
        duplicate.write_bytes(receipt.read_bytes())
        data = receipt.read_bytes()
        shared = ingestion.classify_bytes(
            self.relative(receipt), receipt.name, data
        )
        self.assertEqual(shared.status, "pending")
        self.assertEqual(shared.reason, "")
        scan = classify_inbox(self.root, Config())
        record = next(
            item for item in scan.inputs if item.path == self.relative(receipt)
        )
        self.assertEqual(record.status, "blocked")
        self.assertEqual(record.reason, "duplicate receipt id")


class UniquenessEvidenceTests(InboxCase):
    def test_one_receipt_id_is_reported_as_unique(self) -> None:
        receipt = capture(self.root, "Approved summary", [])
        scan = classify_inbox(self.root, Config())
        record = next(item for item in scan.inputs if item.path == self.relative(receipt))
        evidence = ingestion.receipt_uniqueness(scan, record.input_id)
        self.assertEqual(evidence.receipt_id, record.input_id)
        self.assertEqual(evidence.occurrences, 1)
        self.assertEqual(evidence.digest, record.digest)
        self.assertTrue(evidence.complete)

    def test_a_duplicate_receipt_id_is_reported_as_not_unique(self) -> None:
        receipt = capture(self.root, "Approved summary", [])
        duplicate = self.root / "knowledge/inbox/duplicate.md"
        duplicate.write_bytes(receipt.read_bytes())
        scan = classify_inbox(self.root, Config())
        record = next(item for item in scan.inputs if item.path == self.relative(receipt))
        evidence = ingestion.receipt_uniqueness(scan, record.input_id)
        self.assertEqual(evidence.occurrences, 2)
        self.assertIsNone(evidence.digest)

    def test_an_unknown_receipt_id_is_reported_as_not_observed(self) -> None:
        scan = classify_inbox(self.root, Config())
        evidence = ingestion.receipt_uniqueness(
            scan, "capture-deadbeef-0000-4000-8000-000000000000"
        )
        self.assertEqual(evidence.occurrences, 0)
        self.assertIsNone(evidence.digest)

    def test_a_truncated_scan_cannot_attest_uniqueness(self) -> None:
        capture(self.root, "First summary", [])
        capture(self.root, "Second summary", [])
        with patch("projectbrain.ingestion.MAX_INBOX_ENTRIES", 2):
            scan = classify_inbox(self.root, Config())
        self.assertFalse(scan.complete)
        record = next(item for item in scan.inputs if item.input_id)
        evidence = ingestion.receipt_uniqueness(scan, record.input_id)
        self.assertFalse(evidence.complete)

    def test_a_malformed_receipt_candidate_makes_evidence_incomplete(self) -> None:
        receipt = capture(self.root, "Approved summary", [])
        candidate = self.write_text(
            "knowledge/inbox/capture-deadbeef-0000-4000-8000-000000000001.md",
            "no frontmatter\n",
        )
        scan = classify_inbox(self.root, Config())
        record = next(
            item for item in scan.inputs if item.path == self.relative(receipt)
        )
        blocked = next(
            item for item in scan.inputs if item.path == self.relative(candidate)
        )
        self.assertTrue(scan.complete)
        self.assertEqual(blocked.kind, "receipt")
        self.assertIsNone(blocked.input_id)
        evidence = ingestion.receipt_uniqueness(scan, record.input_id)
        self.assertEqual(evidence.occurrences, 1)
        self.assertFalse(evidence.complete)

    def test_an_oversized_receipt_candidate_makes_evidence_incomplete(self) -> None:
        receipt = capture(self.root, "Approved summary", [])
        candidate = self.write_text(
            "knowledge/inbox/capture-deadbeef-0000-4000-8000-000000000002.md",
            "a" * 1000,
        )
        with patch("projectbrain.ingestion.MAX_INPUT_BYTES", 512):
            scan = classify_inbox(self.root, Config())
        record = next(
            item for item in scan.inputs if item.path == self.relative(receipt)
        )
        blocked = next(
            item for item in scan.inputs if item.path == self.relative(candidate)
        )
        self.assertTrue(scan.complete)
        self.assertEqual(blocked.kind, "receipt")
        self.assertEqual(blocked.reason, "oversized input")
        self.assertIsNone(blocked.input_id)
        evidence = ingestion.receipt_uniqueness(scan, record.input_id)
        self.assertEqual(evidence.occurrences, 1)
        self.assertFalse(evidence.complete)

    def test_a_symlinked_receipt_candidate_makes_evidence_incomplete(self) -> None:
        receipt = capture(self.root, "Approved summary", [])
        outside = self.base / "outside.md"
        outside.write_text("outside\n", encoding="utf-8")
        candidate = (
            self.root
            / "knowledge/inbox/capture-deadbeef-0000-4000-8000-000000000003.md"
        )
        candidate.symlink_to(outside)
        scan = classify_inbox(self.root, Config())
        record = next(
            item for item in scan.inputs if item.path == self.relative(receipt)
        )
        blocked = next(
            item for item in scan.inputs if item.path == self.relative(candidate)
        )
        self.assertTrue(scan.complete)
        self.assertEqual(blocked.kind, "receipt")
        self.assertEqual(blocked.reason, "symlinked input")
        self.assertIsNone(blocked.input_id)
        evidence = ingestion.receipt_uniqueness(scan, record.input_id)
        self.assertEqual(evidence.occurrences, 1)
        self.assertFalse(evidence.complete)

    def test_an_invalid_receipt_id_is_a_caller_error(self) -> None:
        scan = classify_inbox(self.root, Config())
        with self.assertRaises(ValueError):
            ingestion.receipt_uniqueness(scan, "not-a-receipt-id")

    def test_a_non_text_receipt_id_is_a_type_error(self) -> None:
        scan = classify_inbox(self.root, Config())
        with self.assertRaises(TypeError):
            ingestion.receipt_uniqueness(scan, None)

    def test_a_scan_is_required(self) -> None:
        with self.assertRaises(TypeError):
            ingestion.receipt_uniqueness(
                object(), "capture-deadbeef-0000-4000-8000-000000000000"
            )

    def test_invalid_evidence_values_are_refused(self) -> None:
        with self.assertRaises(ValueError):
            ingestion.UniquenessEvidence("not-a-receipt-id", 1, None, True)
        with self.assertRaises(ValueError):
            ingestion.UniquenessEvidence(
                "capture-deadbeef-0000-4000-8000-000000000000", -1, None, True
            )
        with self.assertRaises(ValueError):
            ingestion.UniquenessEvidence(
                "capture-deadbeef-0000-4000-8000-000000000000", 1, "nope", True
            )
        with self.assertRaises(TypeError):
            ingestion.UniquenessEvidence(
                "capture-deadbeef-0000-4000-8000-000000000000", 1, None, "yes"
            )
        with self.assertRaises(ValueError):
            ingestion.UniquenessEvidence(
                "capture-deadbeef-0000-4000-8000-000000000000",
                2,
                "0" * 64,
                True,
            )
        with self.assertRaises(ValueError):
            ingestion.UniquenessEvidence(
                "capture-deadbeef-0000-4000-8000-000000000000",
                0,
                "0" * 64,
                True,
            )

    def test_one_occurrence_without_digest_is_incomplete(self) -> None:
        evidence = ingestion.UniquenessEvidence(
            "capture-deadbeef-0000-4000-8000-000000000000", 1, None, True
        )
        self.assertFalse(evidence.complete)


if __name__ == "__main__":
    unittest.main()

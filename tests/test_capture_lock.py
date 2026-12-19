"""Capture timestamps and the shared capture/curation lock.

These tests run against disposable Git repositories only. They exercise the
repository capture operation and manual curation locking with patched harness
launches; no real harness, model, profile, or network is used.
"""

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

from projectbrain.cli import main
from projectbrain.curation import curation_plan, pending_inbox, run_curation
from projectbrain.errors import ProjectBrainError
from projectbrain.ingestion import classify_inbox
from projectbrain.repository import (
    CURATION_LOCK,
    Config,
    capture,
    create_file,
    curation_lock,
    initialize,
)
from projectbrain.validation import metadata, validate

LEGACY_ID = "capture-11111111-1111-4111-8111-111111111111"
LEGACY_PATH = f"knowledge/inbox/{LEGACY_ID}.md"
LEGACY_TEXT = (
    f"---\nid: {LEGACY_ID}\n"
    "title: Legacy capture\ntype: capture\nstatus: pending\n---\n\n"
    "Legacy body.\n"
)


class CaptureLockCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.root = self.base / "repo"
        self.root.mkdir()
        environment = patch.dict(
            os.environ,
            {
                "HOME": str(self.base / "home"),
                "XDG_CONFIG_HOME": str(self.base / "xdg"),
            },
        )
        environment.start()
        self.addCleanup(environment.stop)
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        initialize(self.root, Config())

    def write(self, relative: str, text: str) -> Path:
        target = self.root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        return target

    def cli(self, *args: str) -> tuple[int, str]:
        stream = io.StringIO()
        with contextlib.redirect_stdout(stream), contextlib.redirect_stderr(stream):
            code = main(["--root", str(self.root), *args])
        return code, stream.getvalue()

    def receipt_paths(self) -> list[Path]:
        return sorted((self.root / "knowledge/inbox").glob("capture-*.md"))


class CaptureTimestampTests(CaptureLockCase):
    def test_new_receipt_records_host_timestamp_and_uuid(self) -> None:
        self.write("docs/design.md", "# Design\n")
        timestamp = "2026-12-19T12:34:56Z"
        with patch("projectbrain.repository._capture_timestamp", return_value=timestamp):
            path = capture(self.root, "Approved summary", ["docs/design.md"])

        meta = metadata(path.read_text(encoding="utf-8"))
        self.assertRegex(meta["id"], r"^capture-[0-9a-f-]+$")
        self.assertEqual(path.name, f"{meta['id']}.md")
        self.assertEqual(meta["captured_at"], timestamp)
        self.assertEqual(meta["type"], "capture")
        self.assertEqual(meta["status"], "pending")
        self.assertEqual(validate(self.root), [])
        self.assertFalse((self.root / CURATION_LOCK).exists())

    def test_default_timestamp_is_iso_utc_seconds(self) -> None:
        path = capture(self.root, "Approved summary", [])
        captured_at = metadata(path.read_text(encoding="utf-8"))["captured_at"]
        self.assertRegex(
            captured_at,
            r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$",
        )

    def test_invalid_capture_does_not_leave_or_write_a_locked_receipt(self) -> None:
        self.write(".env", "SECRET=1\n")
        with self.assertRaises(ProjectBrainError):
            capture(self.root, "Summary", [".env"])
        self.assertFalse((self.root / CURATION_LOCK).exists())
        self.assertEqual(self.receipt_paths(), [])

    def test_capture_rejects_the_shared_lock_as_a_source(self) -> None:
        with self.assertRaises(ProjectBrainError) as refusal:
            capture(self.root, "Summary", [CURATION_LOCK])
        self.assertIn("unsafe evidence path", str(refusal.exception))
        self.assertFalse((self.root / CURATION_LOCK).exists())
        self.assertEqual(self.receipt_paths(), [])


class SharedCaptureLockTests(CaptureLockCase):
    def test_capture_holds_lock_during_write_and_blocks_curation(self) -> None:
        self.write("README.md", "# Project\n")
        plan = curation_plan(self.root, "initial", Config(model="test/model"))
        self.assertFalse(plan.no_work)
        observed: dict[str, object] = {}
        real_create = create_file

        def create_while_locked(path: Path, content: bytes) -> bool:
            lock = self.root / CURATION_LOCK
            observed["lock_present"] = lock.is_file()
            if lock.is_file():
                observed["lock_mode"] = stat.S_IMODE(lock.stat().st_mode)
                observed["lock_text"] = lock.read_text(encoding="utf-8")
            with self.assertRaises(ProjectBrainError) as refusal:
                run_curation(plan, confirmed=True)
            observed["refusal"] = str(refusal.exception)
            return real_create(path, content)

        with patch("projectbrain.repository.create_file", side_effect=create_while_locked):
            path = capture(self.root, "Approved summary", [])

        self.assertTrue(path.is_file())
        self.assertTrue(observed["lock_present"])
        self.assertEqual(observed["lock_mode"], 0o600)
        self.assertEqual(observed["lock_text"], f"pid={os.getpid()}\n")
        self.assertIn("curation already locked", str(observed["refusal"]))
        self.assertEqual(list(self.root.glob(".projectbrain-curation-*")), [])
        self.assertFalse((self.root / CURATION_LOCK).exists())

    def test_lock_cleanup_preserves_a_replacement_file(self) -> None:
        lock = self.root / CURATION_LOCK
        replacement = self.write("replacement-lock", "replacement\n")
        with curation_lock(self.root):
            lock.unlink()
            os.replace(replacement, lock)
            replaced_identity = lock.stat()
        current = lock.lstat()
        self.assertEqual(
            (current.st_dev, current.st_ino),
            (replaced_identity.st_dev, replaced_identity.st_ino),
        )
        self.assertEqual(lock.read_text(encoding="utf-8"), "replacement\n")

    def test_capture_refuses_an_existing_curation_lock_without_writing(self) -> None:
        lock = self.write(CURATION_LOCK, "other process\n")
        before = sorted(self.receipt_paths())

        code, output = self.cli("capture", "--summary", "Blocked summary")

        self.assertEqual(code, 1)
        self.assertIn("curation already locked", output)
        self.assertEqual(lock.read_text(encoding="utf-8"), "other process\n")
        self.assertEqual(sorted(self.receipt_paths()), before)

    def test_cli_capture_during_curation_does_not_mutate_inbox(self) -> None:
        existing = capture(self.root, "Approved summary", [])
        existing_bytes = existing.read_bytes()
        plan = curation_plan(self.root, "inbox", Config(model="test/model"))
        self.assertEqual(plan.inputs, [existing.relative_to(self.root).as_posix()])
        observed: dict[str, object] = {}

        real_run = subprocess.run

        def dispatch(argv: list[str], *args: object, **kwargs: object):
            if not argv or argv[0] not in {"opencode", "hermes"}:
                return real_run(argv, *args, **kwargs)
            lock = self.root / CURATION_LOCK
            observed["lock_present"] = lock.is_file()
            code, output = self.cli("capture", "--summary", "Concurrent summary")
            observed["code"] = code
            observed["output"] = output
            return subprocess.CompletedProcess(argv, 0)

        with patch("projectbrain.curation.subprocess.run", new=dispatch), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(run_curation(plan, True), 0)

        self.assertTrue(observed["lock_present"])
        self.assertEqual(observed["code"], 1)
        self.assertIn("curation already locked", str(observed["output"]))
        self.assertEqual(self.receipt_paths(), [existing])
        self.assertEqual(existing.read_bytes(), existing_bytes)
        self.assertFalse((self.root / CURATION_LOCK).exists())


class LegacyReceiptTests(CaptureLockCase):
    def test_legacy_receipt_without_timestamp_remains_usable(self) -> None:
        legacy = self.write(LEGACY_PATH, LEGACY_TEXT)
        before = legacy.read_bytes()
        meta = metadata(LEGACY_TEXT)
        self.assertNotIn("captured_at", meta)
        self.assertEqual(meta["id"], LEGACY_ID)
        self.assertEqual(validate(self.root), [])
        self.assertEqual([item.path for item in classify_inbox(
            self.root, Config()).inputs if item.input_id == LEGACY_ID],
            [LEGACY_PATH])
        self.assertEqual(pending_inbox(self.root, Config()), [LEGACY_PATH])

        plan = curation_plan(self.root, "inbox", Config(model="test/model"))
        self.assertEqual(plan.inputs, [LEGACY_PATH])
        real_run = subprocess.run

        def dispatch(argv: list[str], *args: object, **kwargs: object):
            if argv and argv[0] in {"opencode", "hermes"}:
                return subprocess.CompletedProcess(argv, 0)
            return real_run(argv, *args, **kwargs)

        with patch("projectbrain.curation.subprocess.run", new=dispatch), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(run_curation(plan, True), 0)

        self.assertEqual(legacy.read_bytes(), before)
        self.assertNotIn("captured_at", metadata(legacy.read_text(encoding="utf-8")))
        self.assertEqual(legacy.name, f"{LEGACY_ID}.md")
        self.assertFalse((self.root / CURATION_LOCK).exists())


if __name__ == "__main__":
    unittest.main()

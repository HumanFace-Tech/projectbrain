"""Guards that keep a model-backed run away from raw and private material.

These are the behavioral contracts for the shared guard. Every model-backed
mode refuses to produce a plan while raw or blocked inbox input, an incomplete
inbox scan, or private storage is present in the repository. The same check
runs again after the lock is taken, so material that appears between preview
and run stops the run. A refusal never names raw material, never creates a
manifest, and never launches a harness.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from projectbrain.cli import main
from projectbrain.curation import MODES, curation_plan, pending_inbox, run_curation
from projectbrain.errors import ProjectBrainError
from projectbrain.inbox_journal import (
    PRIVATE_JOURNAL_FILE,
    ReviewEvidence,
    acknowledge_input,
    begin_processing,
    journal_input,
    journal_records_readonly,
)
from projectbrain.ingestion import classify_inbox
from projectbrain.repository import Config, capture, initialize

PRIVATE_DIR = ".projectbrain-private"
SENTINEL = "RAW-CURATED-SENTINEL"
HARNESS_COMMANDS = {"opencode", "hermes"}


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


class GuardCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.root = self.base / "repo"
        self.root.mkdir()
        self.environment = patch.dict(
            os.environ,
            {
                "HOME": str(self.base / "home"),
                "XDG_CONFIG_HOME": str(self.base / "xdg"),
            },
        )
        self.environment.start()
        self.addCleanup(self.environment.stop)
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        self.write(".gitignore", f"{PRIVATE_DIR}/\n")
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

    def cli(self, *args: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(["--root", str(self.root), *args])
        return code, out.getvalue(), err.getvalue()

    def receipt(self, summary: str = "Approved durable finding") -> str:
        path = capture(self.root, summary, [])
        return path.relative_to(self.root).as_posix()

    def inbox_item(self, relative: str):
        return next(
            item for item in classify_inbox(self.root, Config()).inputs
            if item.path == relative
        )

    def acknowledge_receipt(self, relative: str) -> None:
        item = self.inbox_item(relative)
        assert item.input_id is not None and item.digest is not None
        self.assertTrue(journal_input(self.root, item).ok)
        self.assertTrue(begin_processing(
            self.root, item.input_id, item.digest
        ).ok)
        acknowledged = acknowledge_input(
            self.root, item.input_id, item.digest,
            review=ReviewEvidence(True, True, True, True, True),
        )
        self.assertTrue(acknowledged.ok, acknowledged)

    def assert_no_launch(self, *args: str) -> tuple[int, str, str]:
        with patch("projectbrain.cli.run_curation") as launch:
            code, out, err = self.cli(*args)
        launch.assert_not_called()
        self.assertEqual(list(self.root.glob(".projectbrain-curation-*")), [])
        self.assertFalse((self.root / ".projectbrain.lock").exists())
        return code, out, err


class JournalAwareSelectionTests(GuardCase):
    """The journal is private storage, so it blocks model-backed curation."""

    def test_acknowledged_version_is_not_selected_again(self) -> None:
        relative = self.receipt()
        self.acknowledge_receipt(relative)

        self.assertEqual(pending_inbox(self.root, Config()), [])
        with self.assertRaises(ProjectBrainError) as refusal:
            curation_plan(self.root, "inbox", Config())
        self.assertIn("inbox curation refused", str(refusal.exception))

    def test_changed_version_of_the_same_input_is_selected_again(self) -> None:
        relative = self.receipt()
        item = self.inbox_item(relative)
        assert item.input_id is not None and item.digest is not None
        self.acknowledge_receipt(relative)

        target = self.root / relative
        target.write_text(
            target.read_text(encoding="utf-8") + "\nLater edit.\n",
            encoding="utf-8",
        )
        changed = self.inbox_item(relative)
        self.assertEqual(changed.input_id, item.input_id)
        assert changed.digest is not None
        self.assertNotEqual(changed.digest, item.digest)

        self.assertEqual(pending_inbox(self.root, Config()), [relative])

    def test_only_the_acknowledged_version_is_excluded(self) -> None:
        acknowledged = self.receipt("First reviewed finding")
        other = self.receipt("Second reviewed finding")
        self.acknowledge_receipt(acknowledged)

        self.assertEqual(pending_inbox(self.root, Config()), [other])

    def test_private_storage_blocks_every_model_backed_mode(self) -> None:
        self.receipt()
        self.acknowledge_receipt(self.receipt("Second reviewed finding"))
        for mode in MODES:
            with self.subTest(mode=mode):
                with self.assertRaises(ProjectBrainError) as refusal:
                    curation_plan(self.root, mode, Config())
                self.assertIn(f"{mode} curation refused", str(refusal.exception))
                self.assertIn(PRIVATE_DIR, str(refusal.exception))

    def test_preview_reads_the_journal_without_creating_private_storage(self) -> None:
        relative = self.receipt()
        plan = curation_plan(self.root, "inbox", Config())
        self.assertEqual(plan.inputs, [relative])
        self.assertFalse((self.root / PRIVATE_DIR).exists())
        self.assertFalse((self.root / PRIVATE_JOURNAL_FILE).exists())

        self.assertEqual(journal_records_readonly(self.root), ())
        self.assertFalse((self.root / PRIVATE_DIR).exists())
        self.assertFalse((self.root / PRIVATE_JOURNAL_FILE).exists())

    def test_refusal_does_not_change_an_existing_journal(self) -> None:
        relative = self.receipt()
        self.acknowledge_receipt(relative)
        journal = self.root / PRIVATE_JOURNAL_FILE
        before = journal.read_bytes()

        with self.assertRaises(ProjectBrainError):
            curation_plan(self.root, "inbox", Config())
        self.assertEqual(journal.read_bytes(), before)

    def test_unreadable_journal_fails_closed(self) -> None:
        self.receipt()
        journal = self.root / PRIVATE_JOURNAL_FILE
        journal.parent.mkdir(parents=True, exist_ok=True)
        for path in (journal.parent, *journal.parent.parents):
            if path == self.root:
                break
            os.chmod(path, 0o700)
        journal.write_text("{not-json", encoding="utf-8")
        os.chmod(journal, 0o600)

        with self.assertRaises(ProjectBrainError) as failure:
            pending_inbox(self.root, Config())
        self.assertIn(
            "inbox journal unavailable: journal is malformed",
            str(failure.exception),
        )
        self.assertEqual(
            journal.read_text(encoding="utf-8"),
            "{not-json",
        )

        code, _out, err = self.assert_no_launch("curate", "inbox", "--run", "--yes")
        self.assertEqual(code, 1)
        self.assertIn("curation refused", err)
        self.assertNotIn("{not-json", err)


class PrivateRawMaterialTests(GuardCase):
    def test_raw_input_next_to_valid_receipts_stops_the_curation(self) -> None:
        relative = self.receipt()
        raw = self.write("knowledge/inbox/meeting.txt", SENTINEL + " minutes\n")

        with self.assertRaises(ProjectBrainError) as refusal:
            curation_plan(self.root, "inbox", Config())
        message = str(refusal.exception)
        self.assertIn("inbox curation refused", message)
        self.assertIn("1 raw", message)
        self.assertNotIn(SENTINEL, message)
        self.assertNotIn(relative, message)
        self.assertNotIn("meeting.txt", message)

        code, _out, err = self.assert_no_launch("curate", "inbox", "--run", "--yes")
        self.assertEqual(code, 1)
        self.assertIn("inbox curation refused", err)
        self.assertNotIn(SENTINEL, err)
        self.assertTrue(raw.exists())
        self.assertEqual(
            raw.read_text(encoding="utf-8"), SENTINEL + " minutes\n"
        )

    def test_blocked_raw_input_stops_the_curation(self) -> None:
        self.receipt()
        self.write_bytes("knowledge/inbox/binary.txt", b"\x00" + SENTINEL.encode())

        with self.assertRaises(ProjectBrainError) as refusal:
            curation_plan(self.root, "inbox", Config())
        message = str(refusal.exception)
        self.assertIn("inbox curation refused", message)
        self.assertNotIn(SENTINEL, message)
        self.assertNotIn("binary.txt", message)

    def test_blocked_receipt_stops_the_curation(self) -> None:
        self.receipt()
        self.write("knowledge/inbox/bad.md", "---\ntype: capture\nstatus: pending\n---\n")

        with self.assertRaises(ProjectBrainError) as refusal:
            curation_plan(self.root, "inbox", Config())
        message = str(refusal.exception)
        self.assertIn("inbox curation refused", message)
        self.assertIn("1 blocked", message)
        self.assertNotIn("bad.md", message)

    def test_moved_raw_input_lets_the_receipts_curate(self) -> None:
        relative = self.receipt()
        raw = self.write("knowledge/inbox/meeting.txt", SENTINEL + " minutes\n")

        with self.assertRaises(ProjectBrainError):
            curation_plan(self.root, "inbox", Config())

        private = self.base / "private"
        private.mkdir()
        raw.rename(private / raw.name)

        plan = curation_plan(self.root, "inbox", Config())
        self.assertFalse(plan.no_work)
        self.assertEqual(plan.inputs, [relative])
        self.assertNotIn(SENTINEL, plan.prompt)
        self.assertNotIn(SENTINEL, json.dumps(plan.input_digests))


class SharedGuardTests(GuardCase):
    """One guard covers every model-backed mode and both launch points."""

    def private_storage_variants(self) -> list[tuple[str, callable]]:
        def empty_directory() -> None:
            (self.root / PRIVATE_DIR).mkdir()

        def staged_copy() -> None:
            self.write(f"{PRIVATE_DIR}/inbox/staging/copy.md", SENTINEL + "\n")

        def archived_copy() -> None:
            self.write(f"{PRIVATE_DIR}/inbox/archive/copy.md", SENTINEL + "\n")

        def unknown_content() -> None:
            self.write(f"{PRIVATE_DIR}/notes.txt", "unrelated content\n")

        def dangling_symlink() -> None:
            (self.root / PRIVATE_DIR).symlink_to(self.base / "missing")

        return [
            ("empty", empty_directory),
            ("staged", staged_copy),
            ("archived", archived_copy),
            ("unknown", unknown_content),
            ("symlink", dangling_symlink),
        ]

    def test_every_mode_refuses_while_raw_material_is_present(self) -> None:
        self.receipt()
        self.write("knowledge/inbox/meeting.txt", SENTINEL + " minutes\n")
        for mode in MODES:
            with self.subTest(mode=mode):
                with self.assertRaises(ProjectBrainError) as refusal:
                    curation_plan(self.root, mode, Config())
                message = str(refusal.exception)
                self.assertIn(f"{mode} curation refused", message)
                self.assertNotIn(SENTINEL, message)
                self.assertNotIn("meeting.txt", message)

    def remove_private_storage(self) -> None:
        target = self.root / PRIVATE_DIR
        if target.is_symlink() or not target.is_dir():
            if target.exists() or target.is_symlink():
                target.unlink()
            return
        shutil.rmtree(target)

    def test_every_mode_refuses_while_private_storage_is_present(self) -> None:
        self.receipt()
        for name, build in self.private_storage_variants():
            with self.subTest(private=name):
                build()
                try:
                    for mode in MODES:
                        with self.subTest(mode=mode):
                            with self.assertRaises(ProjectBrainError) as refusal:
                                curation_plan(self.root, mode, Config())
                            message = str(refusal.exception)
                            self.assertIn(f"{mode} curation refused", message)
                            self.assertNotIn(SENTINEL, message)
                finally:
                    self.remove_private_storage()

    def test_incomplete_inbox_scan_refuses_every_mode(self) -> None:
        self.receipt()
        for mode in MODES:
            with self.subTest(mode=mode), \
                    patch("projectbrain.repository.MAX_FILES", 1):
                with self.assertRaises(ProjectBrainError) as refusal:
                    curation_plan(self.root, mode, Config())
                message = str(refusal.exception)
                self.assertIn(f"{mode} curation refused", message)
                self.assertIn("incomplete", message)
                self.assertNotIn(SENTINEL, message)

    def test_material_inserted_after_the_preview_stops_the_run(self) -> None:
        relative = self.receipt()
        plan = curation_plan(self.root, "inbox", Config())
        self.assertFalse(plan.no_work)
        self.assertEqual(plan.inputs, [relative])

        self.write("knowledge/inbox/meeting.txt", SENTINEL + " minutes\n")
        with patched_harness_run() as launch:
            with self.assertRaises(ProjectBrainError) as refusal:
                run_curation(plan, confirmed=True)
            launch.assert_not_called()
        message = str(refusal.exception)
        self.assertIn("inbox curation refused", message)
        self.assertNotIn(SENTINEL, message)
        self.assertFalse((self.root / ".projectbrain.lock").exists())
        self.assertEqual(list(self.root.glob(".projectbrain-curation-*")), [])

    def test_private_storage_inserted_after_the_preview_stops_the_run(self) -> None:
        self.write("README.md", "# Project\n")
        plan = curation_plan(self.root, "initial", Config())
        self.assertFalse(plan.no_work)

        (self.root / PRIVATE_DIR).mkdir()
        with patched_harness_run() as launch:
            with self.assertRaises(ProjectBrainError) as refusal:
                run_curation(plan, confirmed=True)
            launch.assert_not_called()
        self.assertIn("initial curation refused", str(refusal.exception))
        self.assertFalse((self.root / ".projectbrain.lock").exists())
        self.assertEqual(list(self.root.glob(".projectbrain-curation-*")), [])

    def test_deterministic_lint_stays_available(self) -> None:
        self.receipt()
        self.write("knowledge/inbox/meeting.txt", SENTINEL + " minutes\n")
        self.write(f"{PRIVATE_DIR}/inbox/staging/copy.md", SENTINEL + "\n")

        code, out, err = self.cli("lint")
        self.assertEqual(code, 0, out + err)
        self.assertNotIn("curation refused", out + err)
        self.assertNotIn(SENTINEL, out + err)
        self.assertFalse((self.root / ".projectbrain.lock").exists())
        self.assertEqual(list(self.root.glob(".projectbrain-curation-*")), [])

    def test_no_work_stays_available_without_a_launch(self) -> None:
        plan = curation_plan(self.root, "initial", Config())
        self.assertTrue(plan.no_work)
        with patched_harness_run() as launch:
            self.assertEqual(run_curation(plan, confirmed=True), 0)
            launch.assert_not_called()
        self.assertFalse((self.root / ".projectbrain.lock").exists())
        self.assertEqual(list(self.root.glob(".projectbrain-curation-*")), [])


if __name__ == "__main__":
    unittest.main()

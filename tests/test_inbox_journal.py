from __future__ import annotations

import contextlib
import errno
import hashlib
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from projectbrain import inbox_journal, ingestion
from projectbrain.errors import ProjectBrainError
from projectbrain.inbox_journal import (
    MAX_JOURNAL_BYTES,
    MAX_JOURNAL_RECORDS,
    MAX_RECORD_BYTES,
    MAX_RECORD_METADATA_BYTES,
    MAX_TRANSITIONS,
    PRIVATE_JOURNAL_FILE,
    PRIVATE_JOURNAL_LOCK,
    JournalResult,
    ReviewEvidence,
    acknowledge_input,
    archive_acknowledged,
    begin_processing,
    journal_input,
    journal_records,
    journal_records_readonly,
    mark_unresolved,
    recover_archives,
)
from projectbrain.ingestion import (
    LOCAL_DESTINATION,
    PRIVATE_ARCHIVE_DIR,
    PRIVATE_DIR,
    PRIVATE_STAGING_DIR,
    InboxInput,
    InputApproval,
    classify_inbox,
    raw_input_id,
    stage_raw_input,
)
from projectbrain.repository import Config, capture, initialize

SENTINEL = "RAW-PRIVATE-SENTINEL"


def _stack_contains(name: str) -> bool:
    """Report whether a named frame is on the current call stack."""
    frame = sys._getframe(1)
    while frame is not None:
        if frame.f_code.co_name == name:
            return True
        frame = frame.f_back
    return False


class JournalCase(unittest.TestCase):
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
        self.write(".gitignore", ".projectbrain-private/\n")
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

    def private_dir(self, relative: str) -> Path:
        """Create a private directory chain with private modes."""
        target = self.root / relative
        target.mkdir(parents=True, exist_ok=True)
        for path in (target, *target.parents):
            if path == self.root:
                break
            os.chmod(path, 0o700)
        return target

    def private_file(self, relative: str, data: bytes) -> Path:
        """Create one private file inside a private directory chain."""
        target = self.private_dir(str(Path(relative).parent))
        file_path = target / Path(relative).name
        file_path.write_bytes(data)
        os.chmod(file_path, 0o600)
        return file_path

    def relative(self, path: Path) -> str:
        return path.relative_to(self.root).as_posix()

    def git(self, *args: str, check: bool = True) -> str:
        result = subprocess.run(
            ["git", *args], check=False, cwd=self.root, text=True, capture_output=True
        )
        if check and result.returncode != 0:
            raise AssertionError(result.stderr)
        return result.stdout.strip()

    def make_item(
        self,
        relative: str = "knowledge/inbox/meeting.txt",
        text: str = SENTINEL + " minutes\n",
    ) -> tuple[Path, InboxInput]:
        path = self.write(relative, text)
        scan = classify_inbox(self.root, Config())
        item = next(record for record in scan.inputs if record.path == relative)
        self.assertEqual(item.kind, "raw")
        self.assertEqual(item.status, "pending")
        return path, item

    def approval(self, item: InboxInput) -> InputApproval:
        assert item.input_id is not None and item.digest is not None
        return InputApproval(item.input_id, item.digest, LOCAL_DESTINATION)

    def stage(self, item: InboxInput) -> ingestion.StagingResult:
        result = stage_raw_input(
            self.root, Config(), item, approvals=[self.approval(item)]
        )
        self.assertTrue(result.ok, result)
        return result

    def staged_item(
        self,
        relative: str = "knowledge/inbox/meeting.txt",
        text: str = SENTINEL + " minutes\n",
    ) -> tuple[Path, InboxInput, ingestion.StagingResult]:
        path, item = self.make_item(relative, text)
        staged = self.stage(item)
        return path, item, staged

    def journal_pending(
        self,
        relative: str = "knowledge/inbox/meeting.txt",
        text: str = SENTINEL + " minutes\n",
    ) -> tuple[Path, InboxInput, ingestion.StagingResult]:
        path, item, staged = self.staged_item(relative, text)
        result = journal_input(self.root, item, staged=staged)
        self.assertTrue(result.ok, result)
        self.assertEqual(result.state, "pending")
        return path, item, staged

    def journal_processing(
        self,
        relative: str = "knowledge/inbox/meeting.txt",
        text: str = SENTINEL + " minutes\n",
    ) -> tuple[Path, InboxInput, ingestion.StagingResult]:
        path, item, staged = self.journal_pending(relative, text)
        result = begin_processing(self.root, item.input_id, item.digest)
        self.assertTrue(result.ok, result)
        self.assertEqual(result.state, "processing")
        return path, item, staged

    def journal_acknowledged(
        self,
        relative: str = "knowledge/inbox/meeting.txt",
        text: str = SENTINEL + " minutes\n",
    ) -> tuple[Path, InboxInput, ingestion.StagingResult]:
        path, item, staged = self.journal_processing(relative, text)
        result = acknowledge_input(
            self.root, item.input_id, item.digest, review=ReviewEvidence(
                cataloged=True,
                citations_reviewed=True,
                semantic_reviewed=True,
                lint_passed=True,
                diff_reviewed=True,
            ),
        )
        self.assertTrue(result.ok, result)
        self.assertEqual(result.state, "acknowledged")
        return path, item, staged

    def record(
        self, input_id: str, digest: str | None
    ) -> inbox_journal.JournalRecord:
        return next(
            record for record in journal_records(self.root)
            if record.input_id == input_id and record.digest == digest
        )

    def journal_bytes(self) -> bytes:
        return (self.root / PRIVATE_JOURNAL_FILE).read_bytes()

    def assert_content_free(self, value: object) -> None:
        text = repr(value)
        self.assertNotIn(SENTINEL, text)
        manifest = getattr(value, "manifest", None)
        if callable(manifest):
            self.assertNotIn(SENTINEL, json.dumps(manifest(), sort_keys=True))


class LifecycleTests(JournalCase):
    def test_raw_markdown_does_not_block_acknowledgment(self) -> None:
        _, item, _ = self.journal_processing("knowledge/inbox/meeting.md")
        result = acknowledge_input(
            self.root, item.input_id, item.digest,
            review=ReviewEvidence(True, True, True, True, True),
        )
        self.assertTrue(result.ok, result)

    def test_acknowledgment_runs_real_lint_before_transition(self) -> None:
        _, item, _ = self.journal_processing()
        self.write("knowledge/broken.md", "missing frontmatter")
        result = acknowledge_input(
            self.root, item.input_id, item.digest,
            review=ReviewEvidence(True, True, True, True, True),
        )
        self.assertFalse(result.ok)
        self.assertEqual(self.record(item.input_id, item.digest).state, "processing")
        self.assertNotIn("missing frontmatter", repr(result))

    def test_full_staged_lifecycle_is_private_atomic_and_content_free(self) -> None:
        path, item, staged = self.journal_pending()
        assert item.input_id is not None and item.digest is not None
        original = path.read_bytes()
        archive_rel = f"{PRIVATE_ARCHIVE_DIR}/{item.input_id}-{item.digest}.txt"

        journal = self.root / PRIVATE_JOURNAL_FILE
        self.assertTrue(journal.is_file())
        self.assertEqual(stat.S_IMODE(journal.stat().st_mode), 0o600)
        self.assertNotIn(SENTINEL, journal.read_text(encoding="utf-8"))
        self.assert_content_free(self.record(item.input_id, item.digest))
        self.assertEqual(
            self.record(item.input_id, item.digest).transitions, ("pending",)
        )

        processing = begin_processing(self.root, item.input_id, item.digest)
        self.assertTrue(processing.ok, processing)
        self.assertEqual(processing.state, "processing")
        self.assert_content_free(processing)
        self.assertEqual(
            self.record(item.input_id, item.digest).transitions,
            ("pending", "processing"),
        )

        unresolved = mark_unresolved(self.root, item.input_id, item.digest)
        self.assertTrue(unresolved.ok, unresolved)
        self.assertEqual(unresolved.state, "unresolved")
        self.assert_content_free(unresolved)
        blocked_archive = archive_acknowledged(
            self.root, item.input_id, item.digest
        )
        self.assertFalse(blocked_archive.ok)
        self.assertIn("not acknowledged", blocked_archive.reason)
        self.assertFalse((self.root / archive_rel).exists())
        self.assertEqual(recover_archives(self.root), ())

        retried = begin_processing(self.root, item.input_id, item.digest)
        self.assertTrue(retried.ok, retried)
        self.assertEqual(retried.state, "processing")
        review = ReviewEvidence(
            cataloged=True,
            citations_reviewed=True,
            semantic_reviewed=True,
            lint_passed=True,
            diff_reviewed=True,
        )
        acknowledged = acknowledge_input(
            self.root, item.input_id, item.digest, review=review
        )
        self.assertTrue(acknowledged.ok, acknowledged)
        self.assertEqual(acknowledged.state, "acknowledged")
        self.assertFalse((self.root / archive_rel).exists())
        self.assertEqual(
            self.record(item.input_id, item.digest).transitions,
            ("pending", "processing", "unresolved", "processing", "acknowledged"),
        )

        archived = archive_acknowledged(self.root, item.input_id, item.digest)
        self.assertTrue(archived.ok, archived)
        self.assertEqual(archived.state, "archived")
        self.assertEqual(archived.archive_path, archive_rel)
        self.assert_content_free(archived)
        archive = self.root / archive_rel
        self.assertEqual(archive.read_bytes(), original)
        self.assertEqual(stat.S_IMODE(archive.stat().st_mode), 0o600)
        self.assertFalse((self.root / staged.staged_path).exists())
        self.assertTrue(path.exists())
        self.assertEqual(path.read_bytes(), original)
        self.assertNotIn(SENTINEL, self.journal_bytes().decode("utf-8"))
        self.assertEqual(
            self.record(item.input_id, item.digest).transitions,
            ("pending", "processing", "unresolved", "processing",
             "acknowledged", "archived"),
        )
        self.assertTrue(self.record(item.input_id, item.digest).archive_path)
        self.assertEqual(self.record(item.input_id, item.digest).state, "archived")

        inode = archive.stat().st_ino
        again = archive_acknowledged(self.root, item.input_id, item.digest)
        self.assertTrue(again.ok, again)
        self.assertEqual(again.state, "archived")
        self.assertFalse(again.changed)
        self.assertEqual(archive.stat().st_ino, inode)
        self.assertEqual(archive.read_bytes(), original)
        self.assertEqual(path.read_bytes(), original)

    def test_pre_versioning_staged_records_still_archive(self) -> None:
        path, item, staged = self.staged_item()
        assert item.input_id is not None and item.digest is not None
        legacy_rel = f"{PRIVATE_STAGING_DIR}/{item.input_id}.txt"
        staged_path = self.root / (staged.staged_path or "")
        staged_path.rename(self.root / legacy_rel)

        legacy = ingestion.StagingResult(
            "staged", item.input_id, item.digest, item.size, item.path,
            legacy_rel, "",
        )
        journaled = journal_input(self.root, item, staged=legacy)
        self.assertTrue(journaled.ok, journaled)
        self.assertEqual(journaled.staged_path, legacy_rel)
        self.assertEqual(
            self.record(item.input_id, item.digest).staged_path, legacy_rel
        )
        self.assertTrue(begin_processing(self.root, item.input_id, item.digest).ok)
        acknowledged = acknowledge_input(
            self.root, item.input_id, item.digest,
            review=ReviewEvidence(True, True, True, True, True),
        )
        self.assertTrue(acknowledged.ok, acknowledged)
        archived = archive_acknowledged(self.root, item.input_id, item.digest)
        self.assertTrue(archived.ok, archived)
        archive = self.root / (archived.archive_path or "")
        self.assertEqual(archive.read_bytes(), path.read_bytes())
        self.assertFalse((self.root / legacy_rel).exists())
        self.assertTrue(path.exists())

    def test_receipt_lifecycle_needs_no_staging_and_cannot_archive(self) -> None:
        receipt = capture(self.root, "Approved summary", [])
        relative = self.relative(receipt)
        item = next(
            record for record in classify_inbox(self.root, Config()).inputs
            if record.path == relative
        )
        self.assertEqual(item.kind, "receipt")
        assert item.input_id is not None and item.digest is not None
        pending = journal_input(self.root, item)
        self.assertTrue(pending.ok, pending)
        self.assertEqual(pending.state, "pending")
        self.assertTrue(begin_processing(self.root, item.input_id, item.digest).ok)
        acknowledged = acknowledge_input(
            self.root, item.input_id, item.digest, review=ReviewEvidence(
                cataloged=True,
                citations_reviewed=True,
                semantic_reviewed=True,
                lint_passed=True,
                diff_reviewed=True,
            ),
        )
        self.assertTrue(acknowledged.ok, acknowledged)
        self.assertFalse(
            archive_acknowledged(self.root, item.input_id, item.digest).ok
        )
        self.assertTrue(receipt.exists())

    def test_operations_emit_no_output_and_touch_no_profile_paths(self) -> None:
        path, item, staged = self.staged_item()
        assert item.input_id and item.digest
        stream = io.StringIO()
        with contextlib.redirect_stdout(stream), contextlib.redirect_stderr(stream):
            self.assertTrue(journal_input(self.root, item, staged=staged).ok)
            self.assertTrue(
                begin_processing(self.root, item.input_id, item.digest).ok
            )
            self.assertTrue(
                acknowledge_input(
                    self.root, item.input_id, item.digest,
                    review=ReviewEvidence(True, True, True, True, True),
                ).ok
            )
            self.assertTrue(
                archive_acknowledged(self.root, item.input_id, item.digest).ok
            )
        self.assertEqual(stream.getvalue(), "")
        self.assertNotIn(SENTINEL, stream.getvalue())
        self.assertTrue(path.exists())
        self.assertFalse((self.base / "home").exists())
        self.assertFalse((self.base / "xdg").exists())

    def test_blocked_input_reason_is_bounded_and_content_free(self) -> None:
        binary = self.write_bytes(
            "knowledge/inbox/binary.txt", b"\x00" + SENTINEL.encode("utf-8")
        )
        item = next(
            record for record in classify_inbox(self.root, Config()).inputs
            if record.path == "knowledge/inbox/binary.txt"
        )
        self.assertEqual(item.status, "blocked")
        result = journal_input(self.root, item)
        self.assertTrue(result.ok, result)
        self.assertEqual(result.state, "blocked")
        self.assertEqual(result.reason, "binary input")
        self.assert_content_free(result)
        self.assertNotIn(SENTINEL, self.journal_bytes().decode("utf-8"))
        self.assertTrue(binary.exists())

        forged = InboxInput(
            "knowledge/inbox/forged.txt",
            "raw",
            "blocked",
            raw_input_id("knowledge/inbox/forged.txt"),
            None,
            SENTINEL + " reason",
        )
        forged_result = journal_input(self.root, forged)
        self.assertTrue(forged_result.ok, forged_result)
        self.assertEqual(forged_result.reason, "blocked input")
        self.assertNotIn(SENTINEL, self.journal_bytes().decode("utf-8"))
        self.assert_content_free(forged_result)

    def test_malformed_receipt_keeps_legacy_filename_identity(self) -> None:
        relative = (
            "knowledge/inbox/capture-deadbeef-0000-4000-8000-000000000000.md"
        )
        expected_id = "capture-deadbeef-0000-4000-8000-000000000000"
        target = self.write(
            relative,
            "---\nid: capture-deadbeef-0000-4000-8000-000000000000\n"
            f"title: {SENTINEL}\ntype: capture\ntype: duplicate\n---\n"
            f"{SENTINEL} body\n",
        )
        item = next(
            record for record in classify_inbox(self.root, Config()).inputs
            if record.path == relative
        )
        self.assertEqual(item.kind, "receipt")
        self.assertEqual(item.status, "blocked")
        self.assertEqual(item.reason, "malformed receipt metadata")
        self.assertIsNone(item.input_id)
        expected_digest = hashlib.sha256(target.read_bytes()).hexdigest()

        result = journal_input(self.root, item)
        self.assertTrue(result.ok, result)
        self.assertEqual(result.state, "blocked")
        self.assertEqual(result.reason, "malformed receipt metadata")
        self.assertEqual(result.input_id, expected_id)
        self.assertEqual(result.digest, expected_digest)
        record = self.record(expected_id, expected_digest)
        self.assertEqual(record.input_id, expected_id)
        self.assertEqual(record.path, relative)
        self.assertEqual(record.kind, "receipt")
        self.assertEqual(record.size, len(target.read_bytes()))
        self.assertEqual(record.transitions, ("blocked",))
        self.assert_content_free(result)
        self.assertNotIn(SENTINEL, self.journal_bytes().decode("utf-8"))

        repeated = journal_input(self.root, item)
        self.assertTrue(repeated.ok, repeated)
        self.assertFalse(repeated.changed)
        self.assertEqual(repeated.input_id, expected_id)
        self.assertEqual(len(journal_records(self.root)), 1)

    def test_blocked_identity_fallback_is_safe_and_kind_specific(self) -> None:
        relative = "knowledge/inbox/malformed.md"
        self.write(
            relative,
            "---\nid: capture-deadbeef-0000-4000-8000-000000000010\n"
            f"title: {SENTINEL}\ntype: capture\ntype: duplicate\n---\n"
            f"{SENTINEL} body\n",
        )
        item = next(
            record for record in classify_inbox(self.root, Config()).inputs
            if record.path == relative
        )
        self.assertEqual(item.kind, "receipt")
        self.assertEqual(item.status, "blocked")
        self.assertIsNone(item.input_id)
        expected_receipt_id = (
            "receipt-"
            + hashlib.sha256(relative.encode("utf-8")).hexdigest()[:32]
        )
        self.assertNotEqual(expected_receipt_id, raw_input_id(relative))
        result = journal_input(self.root, item)
        self.assertTrue(result.ok, result)
        self.assertEqual(result.input_id, expected_receipt_id)
        self.assertFalse(result.input_id.startswith("raw-"))
        self.assertTrue(self.record(expected_receipt_id, item.digest))
        self.assert_content_free(result)

        raw_relative = "knowledge/inbox/raw-fallback.txt"
        raw = InboxInput(
            raw_relative, "raw", "blocked", None, None, "unreadable input"
        )
        raw_result = journal_input(self.root, raw)
        self.assertTrue(raw_result.ok, raw_result)
        self.assertEqual(raw_result.input_id, raw_input_id(raw_relative))
        self.assertTrue(self.record(raw_input_id(raw_relative), None))
        self.assertEqual(len(journal_records(self.root)), 2)

    def test_oversized_and_symlinked_receipts_keep_legacy_identity(self) -> None:
        outside = self.base / "outside-secret.md"
        outside.write_text(SENTINEL + " outside\n", encoding="utf-8")
        symlink_rel = (
            "knowledge/inbox/capture-deadbeef-0000-4000-8000-000000000002.md"
        )
        symlink_path = self.root / symlink_rel
        symlink_path.parent.mkdir(parents=True, exist_ok=True)
        symlink_path.symlink_to(outside)

        oversized_rel = (
            "knowledge/inbox/capture-deadbeef-0000-4000-8000-000000000003.md"
        )
        oversized_size = ingestion.MAX_INPUT_BYTES + 23
        self.write_bytes(oversized_rel, b"a" * oversized_size)

        scan = classify_inbox(self.root, Config())
        items = {record.path: record for record in scan.inputs}
        symlink_item = items[symlink_rel]
        self.assertEqual(symlink_item.kind, "receipt")
        self.assertEqual(symlink_item.status, "blocked")
        self.assertEqual(symlink_item.reason, "symlinked input")
        self.assertIsNone(symlink_item.input_id)
        oversized_item = items[oversized_rel]
        self.assertEqual(oversized_item.kind, "receipt")
        self.assertEqual(oversized_item.status, "blocked")
        self.assertEqual(oversized_item.reason, "oversized input")
        self.assertIsNone(oversized_item.input_id)

        symlink_id = (
            "capture-deadbeef-0000-4000-8000-000000000002"
        )
        symlink_result = journal_input(self.root, symlink_item)
        self.assertTrue(symlink_result.ok, symlink_result)
        self.assertEqual(symlink_result.input_id, symlink_id)
        self.assertEqual(symlink_result.reason, "symlinked input")
        self.assertTrue(self.record(symlink_id, None))
        self.assert_content_free(symlink_result)

        oversized_id = (
            "capture-deadbeef-0000-4000-8000-000000000003"
        )
        oversized_result = journal_input(self.root, oversized_item)
        self.assertTrue(oversized_result.ok, oversized_result)
        self.assertEqual(oversized_result.input_id, oversized_id)
        self.assertEqual(oversized_result.reason, "oversized input")
        oversized_record = self.record(oversized_id, None)
        self.assertEqual(oversized_record.size, oversized_size)
        self.assert_content_free(oversized_result)
        self.assertEqual(outside.read_text(encoding="utf-8"), SENTINEL + " outside\n")
        self.assertTrue(symlink_path.is_symlink())
        self.assertNotIn(SENTINEL, self.journal_bytes().decode("utf-8"))

    def test_oversized_blocked_item_records_truthful_metadata_only(self) -> None:
        relative = "knowledge/inbox/oversized.txt"
        oversized_size = ingestion.MAX_INPUT_BYTES + 17
        target = self.write_bytes(relative, b"a" * oversized_size)
        item = next(
            record for record in classify_inbox(self.root, Config()).inputs
            if record.path == relative
        )
        self.assertEqual(item.status, "blocked")
        self.assertEqual(item.reason, "oversized input")
        self.assertIsNone(item.digest)
        self.assertEqual(item.input_id, raw_input_id(relative))
        assert item.size is not None and item.size > MAX_RECORD_BYTES

        result = journal_input(self.root, item)
        self.assertTrue(result.ok, result)
        self.assertEqual(result.state, "blocked")
        self.assertEqual(result.reason, "oversized input")
        self.assertEqual(result.input_id, raw_input_id(relative))
        record = self.record(raw_input_id(relative), None)
        self.assertEqual(record.size, oversized_size)
        self.assertGreater(record.size, MAX_RECORD_BYTES)
        self.assert_content_free(result)
        journal_data = self.journal_bytes()
        self.assertLess(len(journal_data), 4096)
        self.assertNotIn(b"a" * 32, journal_data)
        self.assertTrue(target.exists())

        repeated = journal_input(self.root, item)
        self.assertTrue(repeated.ok, repeated)
        self.assertFalse(repeated.changed)
        self.assertEqual(len(journal_records(self.root)), 1)

        pending = InboxInput(
            "knowledge/inbox/large-pending.txt", "raw", "pending",
            raw_input_id("knowledge/inbox/large-pending.txt"),
            hashlib.sha256(b"x").hexdigest(), "", MAX_RECORD_BYTES + 1,
        )
        rejected = journal_input(self.root, pending)
        self.assertFalse(rejected.ok)
        self.assertEqual(rejected.reason, "input size is invalid")
        self.assertEqual(len(journal_records(self.root)), 1)

    def test_blocked_size_metadata_accepts_safe_integers_and_rejects_extremes(
        self,
    ) -> None:
        relative = "knowledge/inbox/sized-blocked.txt"
        at_cap = InboxInput(
            relative, "raw", "blocked", raw_input_id(relative), None,
            "blocked input", MAX_RECORD_METADATA_BYTES,
        )
        accepted = journal_input(self.root, at_cap)
        self.assertTrue(accepted.ok, accepted)
        record = self.record(raw_input_id(relative), None)
        self.assertEqual(record.size, MAX_RECORD_METADATA_BYTES)

        for index, size in enumerate((
            MAX_RECORD_METADATA_BYTES + 1,
            10**100,
            -1,
            True,
            "10",
            1.5,
        )):
            invalid = InboxInput(
                f"knowledge/inbox/bad-size-{index}.txt", "raw", "blocked",
                raw_input_id(f"knowledge/inbox/bad-size-{index}.txt"), None,
                "blocked input", size,  # type: ignore[arg-type]
            )
            result = journal_input(self.root, invalid)
            self.assertFalse(result.ok, size)
            self.assertEqual(result.reason, "input size is invalid")
        self.assertEqual(len(journal_records(self.root)), 1)

    def test_invalid_inputs_and_versions_fail_closed_without_side_effects(self) -> None:
        readme = self.write("README.md", SENTINEL + "\n")
        data = readme.read_bytes()
        outside = InboxInput(
            "README.md", "raw", "pending", raw_input_id("README.md"),
            hashlib.sha256(data).hexdigest(), "", len(data),
        )
        blocked = journal_input(self.root, outside)
        self.assertFalse(blocked.ok)
        self.assertIn("outside the configured inbox", blocked.reason)
        self.assertFalse((self.root / PRIVATE_DIR).exists())

        unsupported = self.write("knowledge/inbox/data.json", '{"a": 1}\n')
        unsupported_data = unsupported.read_bytes()
        manual = InboxInput(
            "knowledge/inbox/data.json", "raw", "pending",
            raw_input_id("knowledge/inbox/data.json"),
            hashlib.sha256(unsupported_data).hexdigest(), "", len(unsupported_data),
        )
        result = journal_input(self.root, manual)
        self.assertFalse(result.ok)
        self.assertIn("unsupported file type", result.reason)
        self.assertFalse((self.root / PRIVATE_DIR).exists())

        bad_id = InboxInput(
            "knowledge/inbox/missing.txt", "raw", "blocked", "bad id", None,
            "unreadable input",
        )
        self.assertFalse(journal_input(self.root, bad_id).ok)
        pending_no_id = InboxInput(
            "knowledge/inbox/missing.txt", "raw", "pending", None,
            hashlib.sha256(b"x").hexdigest(), "", 1,
        )
        self.assertFalse(journal_input(self.root, pending_no_id).ok)

        _, item, _ = self.staged_item()
        assert item.input_id is not None and item.digest is not None
        self.assertFalse(begin_processing(self.root, item.input_id, item.digest).ok)
        self.assertFalse(
            acknowledge_input(
                self.root, item.input_id, item.digest,
                review=ReviewEvidence(True, True, True, True, True),
            ).ok
        )
        self.assertFalse(
            archive_acknowledged(self.root, item.input_id, item.digest).ok
        )
        self.assertEqual(journal_records(self.root), ())


class TransitionHistoryValidationTests(JournalCase):
    def write_history(
        self,
        record: inbox_journal.JournalRecord,
        *,
        state: str,
        transitions: tuple[str, ...],
        reason: str = "",
        archive_path: str | None = None,
    ) -> None:
        entry = record.manifest()
        entry["state"] = state
        entry["transitions"] = list(transitions)
        entry["reason"] = reason
        entry["archive_path"] = archive_path
        journal = self.root / PRIVATE_JOURNAL_FILE
        journal.write_text(
            json.dumps({"version": 1, "records": [entry]}) + "\n",
            encoding="utf-8",
        )

    def test_reachable_transition_histories_remain_accepted(self) -> None:
        _, item, _ = self.journal_pending()
        assert item.input_id is not None and item.digest is not None
        record = self.record(item.input_id, item.digest)
        archive_path = (
            f"{PRIVATE_ARCHIVE_DIR}/{item.input_id}-{item.digest}.txt"
        )
        cases = (
            ("pending", "", None, ("pending",)),
            ("blocked", "binary input", None, ("blocked",)),
            ("processing", "", None, ("pending", "processing")),
            ("blocked", "binary input", None, ("pending", "blocked")),
            (
                "blocked", "binary input", None,
                ("pending", "processing", "blocked"),
            ),
            (
                "unresolved", "unresolved result", None,
                ("pending", "processing", "unresolved"),
            ),
            (
                "processing", "", None,
                ("pending", "processing", "unresolved", "processing"),
            ),
            (
                "acknowledged", "", None,
                ("pending", "processing", "acknowledged"),
            ),
            (
                "acknowledged", "", None,
                ("pending", "processing", "unresolved", "acknowledged"),
            ),
            (
                "blocked", "binary input", None,
                ("pending", "processing", "unresolved", "blocked"),
            ),
            (
                "archived", "", archive_path,
                ("pending", "processing", "acknowledged", "archived"),
            ),
            (
                "archived", "", archive_path,
                ("pending", "processing", "unresolved", "processing",
                 "acknowledged", "archived"),
            ),
        )
        for state, reason, archive, transitions in cases:
            with self.subTest(transitions=transitions):
                self.write_history(
                    record,
                    state=state,
                    transitions=transitions,
                    reason=reason,
                    archive_path=archive,
                )
                parsed = journal_records(self.root)[0]
                self.assertEqual(parsed.state, state)
                self.assertEqual(parsed.transitions, transitions)

    def test_impossible_transition_histories_fail_closed(self) -> None:
        _, item, _ = self.journal_pending()
        assert item.input_id is not None and item.digest is not None
        record = self.record(item.input_id, item.digest)
        archive_path = (
            f"{PRIVATE_ARCHIVE_DIR}/{item.input_id}-{item.digest}.txt"
        )
        cases = (
            ("archived", "", archive_path, ("pending", "archived")),
            ("acknowledged", "", None, ("pending", "acknowledged")),
            ("unresolved", "unresolved result", None, ("pending", "unresolved")),
            ("pending", "", None, ("pending", "processing", "pending")),
            ("processing", "", None, ("pending", "blocked", "processing")),
            ("unresolved", "unresolved result", None,
             ("pending", "processing", "unresolved", "unresolved")),
            ("pending", "", None, ("pending", "pending")),
            ("processing", "", None, ("pending", "processing", "processing")),
            ("processing", "", None, ("processing",)),
            ("archived", "", archive_path, ("archived",)),
            ("processing", "", None,
             ("pending", "processing", "acknowledged", "processing")),
            ("acknowledged", "", None,
             ("pending", "processing", "acknowledged", "archived",
              "acknowledged")),
        )
        for state, reason, archive, transitions in cases:
            with self.subTest(transitions=transitions):
                self.write_history(
                    record,
                    state=state,
                    transitions=transitions,
                    reason=reason,
                    archive_path=archive,
                )
                with self.assertRaises(ProjectBrainError) as raised:
                    journal_records(self.root)
                self.assertIn("journal is malformed", str(raised.exception))


class ReviewAndStaleDigestTests(JournalCase):
    def test_acknowledgment_requires_all_review_flags_before_archive(self) -> None:
        path, item, staged = self.journal_processing()
        assert item.input_id is not None and item.digest is not None
        archive_rel = f"{PRIVATE_ARCHIVE_DIR}/{item.input_id}-{item.digest}.txt"
        cases = (
            ("cataloged", "cataloging"),
            ("citations_reviewed", "citation review"),
            ("semantic_reviewed", "semantic review"),
            ("lint_passed", "lint review"),
            ("diff_reviewed", "diff review"),
        )
        for flag, label in cases:
            values = {
                "cataloged": True,
                "citations_reviewed": True,
                "semantic_reviewed": True,
                "lint_passed": True,
                "diff_reviewed": True,
            }
            values[flag] = False
            blocked = acknowledge_input(
                self.root, item.input_id, item.digest,
                review=ReviewEvidence(**values),
            )
            self.assertFalse(blocked.ok, flag)
            self.assertIn(label, blocked.reason)
            self.assertEqual(
                self.record(item.input_id, item.digest).state, "processing"
            )
            self.assert_content_free(blocked)

        wrong_type = acknowledge_input(
            self.root, item.input_id, item.digest,
            review="all reviewed",  # type: ignore[arg-type]
        )
        self.assertFalse(wrong_type.ok)
        self.assertIn("review evidence is required", wrong_type.reason)

        truthy = acknowledge_input(
            self.root, item.input_id, item.digest,
            review=ReviewEvidence(
                cataloged=True,
                citations_reviewed=True,
                semantic_reviewed=1,  # type: ignore[arg-type]
                lint_passed=True,
                diff_reviewed=True,
            ),
        )
        self.assertFalse(truthy.ok)
        self.assertIn("semantic review", truthy.reason)

        not_acknowledged = archive_acknowledged(
            self.root, item.input_id, item.digest
        )
        self.assertFalse(not_acknowledged.ok)
        self.assertIn("not acknowledged", not_acknowledged.reason)
        self.assertFalse((self.root / archive_rel).exists())
        self.assertTrue(path.exists())
        self.assertTrue((self.root / staged.staged_path).exists())

    def test_changed_source_blocks_acknowledgment_but_not_the_acknowledged_archive(self) -> None:
        path, item, staged = self.journal_processing(
            text="first version " + SENTINEL + "\n"
        )
        assert item.input_id is not None and item.digest is not None
        old_digest = item.digest
        archive_rel = f"{PRIVATE_ARCHIVE_DIR}/{item.input_id}-{item.digest}.txt"
        path.write_text("second version " + SENTINEL + "\n", encoding="utf-8")

        stale_ack = acknowledge_input(
            self.root, item.input_id, old_digest,
            review=ReviewEvidence(True, True, True, True, True),
        )
        self.assertFalse(stale_ack.ok)
        self.assertIn("digest changed", stale_ack.reason)
        self.assertEqual(
            self.record(item.input_id, old_digest).state, "processing"
        )
        self.assertFalse((self.root / archive_rel).exists())
        self.assertTrue((self.root / staged.staged_path).exists())

        changed = next(
            record for record in classify_inbox(self.root, Config()).inputs
            if record.path == "knowledge/inbox/meeting.txt"
        )
        assert changed.digest is not None
        self.assertEqual(changed.input_id, item.input_id)
        self.assertNotEqual(changed.digest, old_digest)
        new_pending = journal_input(self.root, changed)
        self.assertTrue(new_pending.ok, new_pending)
        self.assertEqual(new_pending.state, "pending")
        self.assertEqual(self.record(item.input_id, old_digest).state, "processing")
        self.assertEqual(self.record(item.input_id, changed.digest).state, "pending")

        path.write_text("first version " + SENTINEL + "\n", encoding="utf-8")
        acknowledged = acknowledge_input(
            self.root, item.input_id, old_digest,
            review=ReviewEvidence(True, True, True, True, True),
        )
        self.assertTrue(acknowledged.ok, acknowledged)
        path.write_text("second version " + SENTINEL + "\n", encoding="utf-8")

        # The acknowledged digest is the reviewed version. The archive is built
        # from the verified staged copy, so the later edit neither blocks the
        # archive nor overwrites the newer source content.
        archived = archive_acknowledged(self.root, item.input_id, old_digest)
        self.assertTrue(archived.ok, archived)
        self.assertEqual(archived.state, "archived")
        self.assertEqual(archived.archive_path, archive_rel)
        self.assertEqual(
            (self.root / archive_rel).read_text(encoding="utf-8"),
            "first version " + SENTINEL + "\n",
        )
        self.assertEqual(
            path.read_text(encoding="utf-8"), "second version " + SENTINEL + "\n"
        )
        self.assertEqual(
            self.record(item.input_id, old_digest).state, "archived"
        )

    def test_a_changed_version_stages_beside_the_earlier_version(self) -> None:
        path, item, staged = self.journal_pending(
            text="first version " + SENTINEL + "\n"
        )
        assert item.input_id is not None and item.digest is not None
        first_digest = item.digest
        first_staged = self.root / (staged.staged_path or "")
        self.assertTrue(first_staged.is_file())

        path.write_text("second version " + SENTINEL + "\n", encoding="utf-8")
        changed = next(
            record for record in classify_inbox(self.root, Config()).inputs
            if record.path == "knowledge/inbox/meeting.txt"
        )
        assert changed.digest is not None and changed.input_id is not None
        self.assertEqual(changed.input_id, item.input_id)
        self.assertNotEqual(changed.digest, first_digest)

        restaged = self.stage(changed)
        self.assertTrue(restaged.ok, restaged)
        self.assertNotEqual(restaged.staged_path, staged.staged_path)
        self.assertIn(first_digest, str(staged.staged_path))
        self.assertIn(changed.digest, str(restaged.staged_path))
        self.assertEqual(
            first_staged.read_text(encoding="utf-8"),
            "first version " + SENTINEL + "\n",
        )
        self.assertEqual(
            (self.root / (restaged.staged_path or "")).read_text(encoding="utf-8"),
            "second version " + SENTINEL + "\n",
        )
        self.assertEqual(
            self.record(item.input_id, first_digest).state, "pending"
        )

    def test_tampered_staging_blocks_processing_acknowledgment_and_archive(self) -> None:
        path, item, staged = self.staged_item()
        assert item.input_id is not None and item.digest is not None
        staged_path = self.root / staged.staged_path
        staged_path.write_text("TAMPERED-STAGING\n", encoding="utf-8")
        journaled = journal_input(self.root, item, staged=staged)
        self.assertFalse(journaled.ok)
        self.assertIn("digest changed", journaled.reason)
        self.assertFalse((self.root / PRIVATE_JOURNAL_FILE).exists())
        self.assertTrue(path.exists())

        staged_path.write_text(SENTINEL + " minutes\n", encoding="utf-8")
        pending = journal_input(self.root, item, staged=staged)
        self.assertTrue(pending.ok, pending)
        self.assertTrue(begin_processing(self.root, item.input_id, item.digest).ok)
        self.assertTrue(
            acknowledge_input(
                self.root, item.input_id, item.digest,
                review=ReviewEvidence(True, True, True, True, True),
            ).ok
        )
        staged_path.write_text("TAMPERED-AGAIN\n", encoding="utf-8")
        blocked = archive_acknowledged(self.root, item.input_id, item.digest)
        self.assertFalse(blocked.ok)
        self.assertIn("digest changed", blocked.reason)
        self.assertFalse(
            (self.root / f"{PRIVATE_ARCHIVE_DIR}/{item.input_id}-{item.digest}.txt").exists()
        )
        self.assertTrue(path.exists())


class ArchiveSafetyTests(JournalCase):
    def test_archive_collision_never_overwrites_at_preflight_or_race(self) -> None:
        path, item, staged = self.journal_acknowledged()
        assert item.input_id is not None and item.digest is not None
        archive_rel = f"{PRIVATE_ARCHIVE_DIR}/{item.input_id}-{item.digest}.txt"
        collision = self.private_file(
            archive_rel, b"EXISTING-ARCHIVE-SENTINEL\n"
        )
        collision_inode = collision.stat().st_ino

        blocked = archive_acknowledged(self.root, item.input_id, item.digest)
        self.assertFalse(blocked.ok)
        self.assertIn("already exists", blocked.reason)
        self.assertEqual(
            collision.read_text(encoding="utf-8"), "EXISTING-ARCHIVE-SENTINEL\n"
        )
        self.assertEqual(collision.stat().st_ino, collision_inode)
        self.assertTrue(path.exists())
        self.assertTrue((self.root / staged.staged_path).exists())
        self.assertEqual(
            self.record(item.input_id, item.digest).state, "acknowledged"
        )
        recovered = recover_archives(self.root)
        self.assertEqual(len(recovered), 1)
        self.assertFalse(recovered[0].ok)
        self.assertEqual(
            collision.read_text(encoding="utf-8"), "EXISTING-ARCHIVE-SENTINEL\n"
        )
        collision.unlink()

        real_link = inbox_journal._link_no_overwrite
        raced = {"done": False}

        def race_link(parent_fd: int, source: str, target: str) -> None:
            if not raced["done"]:
                raced["done"] = True
                descriptor = os.open(
                    target,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                    0o600,
                    dir_fd=parent_fd,
                )
                os.write(descriptor, b"RACE-ARCHIVE-SENTINEL\n")
                os.close(descriptor)
            real_link(parent_fd, source, target)

        with patch(
            "projectbrain.inbox_journal._link_no_overwrite",
            side_effect=race_link,
        ):
            raced_result = archive_acknowledged(
                self.root, item.input_id, item.digest
            )
        self.assertTrue(raced["done"])
        self.assertFalse(raced_result.ok)
        self.assertIn("already exists", raced_result.reason)
        self.assertEqual(
            collision.read_text(encoding="utf-8"), "RACE-ARCHIVE-SENTINEL\n"
        )
        self.assertTrue(path.exists())
        self.assertTrue((self.root / staged.staged_path).exists())
        self.assertEqual(
            self.record(item.input_id, item.digest).state, "acknowledged"
        )
        archive_dir = self.root / PRIVATE_ARCHIVE_DIR
        self.assertEqual(
            [entry.name for entry in archive_dir.iterdir()
             if entry.name.startswith(".archive-")],
            [],
        )
        collision.unlink()

        archived = archive_acknowledged(self.root, item.input_id, item.digest)
        self.assertTrue(archived.ok, archived)
        self.assertEqual(collision.read_bytes(), path.read_bytes())

    def test_journal_storage_preflight_symlink_and_malformed_fail_closed(self) -> None:
        _path, item, staged = self.staged_item()
        self.write(".gitignore", "unrelated-pattern\n")
        blocked = journal_input(self.root, item, staged=staged)
        self.assertFalse(blocked.ok)
        self.assertIn("not ignored", blocked.reason)
        self.assertFalse((self.root / PRIVATE_JOURNAL_FILE).exists())

        self.write(".gitignore", ".projectbrain-private/\n")
        outside = self.write("outside-journal.json", "OUTSIDE-JOURNAL-SENTINEL\n")
        journal_path = self.root / PRIVATE_JOURNAL_FILE
        self.private_dir(str(Path(PRIVATE_JOURNAL_FILE).parent))
        journal_path.symlink_to(outside)
        symlinked = journal_input(self.root, item, staged=staged)
        self.assertFalse(symlinked.ok)
        self.assertIn("symlink", symlinked.reason)
        self.assertEqual(
            outside.read_text(encoding="utf-8"), "OUTSIDE-JOURNAL-SENTINEL\n"
        )
        journal_path.unlink()

        self.private_file(PRIVATE_JOURNAL_FILE, b"{not-json")
        malformed = journal_input(self.root, item, staged=staged)
        self.assertFalse(malformed.ok)
        self.assertIn("malformed", malformed.reason)
        self.assertEqual(journal_path.read_text(encoding="utf-8"), "{not-json")
        journal_path.unlink()

        ok = journal_input(self.root, item, staged=staged)
        self.assertTrue(ok.ok, ok)
        self.git("add", "-f", PRIVATE_JOURNAL_FILE)
        tracked = journal_input(self.root, item, staged=staged)
        self.assertFalse(tracked.ok)
        self.assertIn("tracked", tracked.reason)
        self.assertIn(
            PRIVATE_JOURNAL_FILE,
            self.git("ls-files", "--", PRIVATE_JOURNAL_FILE),
        )
        self.assertTrue(journal_path.exists())

    def test_archived_record_verifies_archive_and_never_touches_source(self) -> None:
        path, item, _staged = self.journal_acknowledged()
        assert item.input_id is not None and item.digest is not None
        archived = archive_acknowledged(self.root, item.input_id, item.digest)
        self.assertTrue(archived.ok, archived)
        archive_rel = archived.archive_path
        assert archive_rel is not None
        archive = self.root / archive_rel
        archive.write_text("TAMPERED-ARCHIVE\n", encoding="utf-8")
        blocked = archive_acknowledged(self.root, item.input_id, item.digest)
        self.assertFalse(blocked.ok)
        self.assertIn("changed", blocked.reason)
        self.assertEqual(archive.read_text(encoding="utf-8"), "TAMPERED-ARCHIVE\n")
        self.assertTrue(path.exists())
        self.assertEqual(path.read_text(encoding="utf-8"), SENTINEL + " minutes\n")

        archive.unlink()
        missing = archive_acknowledged(self.root, item.input_id, item.digest)
        self.assertFalse(missing.ok)
        self.assertFalse(archive.exists())
        self.assertTrue(path.exists())

    def test_archive_refuses_a_staged_copy_widened_before_the_archive(self) -> None:
        path, item, staged = self.journal_acknowledged()
        assert item.input_id is not None and item.digest is not None
        archive_rel = f"{PRIVATE_ARCHIVE_DIR}/{item.input_id}-{item.digest}.txt"
        staged_path = self.root / staged.staged_path
        original = path.read_bytes()
        os.chmod(staged_path, 0o644)
        inode = staged_path.stat().st_ino

        blocked = archive_acknowledged(self.root, item.input_id, item.digest)
        self.assertFalse(blocked.ok)
        self.assertIn("not private", blocked.reason)
        self.assertFalse((self.root / archive_rel).exists())
        self.assertFalse((self.root / PRIVATE_ARCHIVE_DIR).exists())
        self.assertEqual(
            self.record(item.input_id, item.digest).state, "acknowledged"
        )
        # The untrusted copy is never repaired, overwritten or removed.
        self.assertEqual(stat.S_IMODE(staged_path.stat().st_mode), 0o644)
        self.assertEqual(staged_path.stat().st_ino, inode)
        self.assertEqual(path.read_bytes(), original)
        self.assert_content_free(blocked)

    def test_archive_refuses_a_staged_copy_widened_during_the_archive_read(
        self,
    ) -> None:
        path, item, staged = self.journal_acknowledged()
        assert item.input_id is not None and item.digest is not None
        archive_rel = f"{PRIVATE_ARCHIVE_DIR}/{item.input_id}-{item.digest}.txt"
        staged_path = self.root / staged.staged_path
        original = path.read_bytes()
        identity = (staged_path.stat().st_dev, staged_path.stat().st_ino)
        real_read_fd = ingestion._read_fd

        def widen_during_use(fd: int, max_bytes: int) -> bytes:
            data = real_read_fd(fd, max_bytes)
            if _stack_contains("_perform_archive"):
                info = os.fstat(fd)
                if (info.st_dev, info.st_ino) == identity:
                    os.chmod(staged_path, 0o644)
            return data

        with patch(
            "projectbrain.ingestion._read_fd", side_effect=widen_during_use
        ):
            blocked = archive_acknowledged(self.root, item.input_id, item.digest)
        self.assertFalse(blocked.ok)
        self.assertIn("not private", blocked.reason)
        self.assertFalse((self.root / archive_rel).exists())
        self.assertEqual(
            self.record(item.input_id, item.digest).state, "acknowledged"
        )
        self.assertEqual(stat.S_IMODE(staged_path.stat().st_mode), 0o644)
        self.assertEqual(path.read_bytes(), original)
        self.assert_content_free(blocked)

    def test_archive_refuses_a_same_content_replacement_during_the_read(
        self,
    ) -> None:
        path, item, staged = self.journal_acknowledged()
        assert item.input_id is not None and item.digest is not None
        archive_rel = f"{PRIVATE_ARCHIVE_DIR}/{item.input_id}-{item.digest}.txt"
        staged_path = self.root / staged.staged_path
        original = path.read_bytes()
        identity = (staged_path.stat().st_dev, staged_path.stat().st_ino)
        real_read_fd = ingestion._read_fd

        def replace_during_use(fd: int, max_bytes: int) -> bytes:
            data = real_read_fd(fd, max_bytes)
            if _stack_contains("_perform_archive"):
                info = os.fstat(fd)
                if (info.st_dev, info.st_ino) == identity:
                    replacement = staged_path.with_name(
                        staged_path.name + ".swap"
                    )
                    replacement.write_bytes(original)
                    os.chmod(replacement, 0o600)
                    os.replace(replacement, staged_path)
            return data

        with patch(
            "projectbrain.ingestion._read_fd", side_effect=replace_during_use
        ):
            blocked = archive_acknowledged(self.root, item.input_id, item.digest)
        self.assertFalse(blocked.ok)
        self.assertIn("changed", blocked.reason)
        self.assertFalse((self.root / archive_rel).exists())
        self.assertEqual(
            self.record(item.input_id, item.digest).state, "acknowledged"
        )
        self.assertEqual(staged_path.read_bytes(), original)
        self.assertEqual(path.read_bytes(), original)
        self.assert_content_free(blocked)

    def test_archive_refuses_a_staged_copy_swapped_between_preflight_and_use(
        self,
    ) -> None:
        path, item, staged = self.journal_acknowledged()
        assert item.input_id is not None and item.digest is not None
        archive_rel = f"{PRIVATE_ARCHIVE_DIR}/{item.input_id}-{item.digest}.txt"
        staged_path = self.root / staged.staged_path
        original = path.read_bytes()
        real_preflight = ingestion.preflight_archive

        def swap_after_preflight(root: Path, staging: object, **kwargs: object):
            preflight = real_preflight(root, staging, **kwargs)
            replacement = staged_path.with_name(staged_path.name + ".swap")
            replacement.write_bytes(original)
            os.chmod(replacement, 0o600)
            os.replace(replacement, staged_path)
            return preflight

        with patch(
            "projectbrain.ingestion.preflight_archive",
            side_effect=swap_after_preflight,
        ):
            blocked = archive_acknowledged(self.root, item.input_id, item.digest)
        self.assertFalse(blocked.ok)
        self.assertIn("changed", blocked.reason)
        self.assertFalse((self.root / archive_rel).exists())
        self.assertEqual(
            self.record(item.input_id, item.digest).state, "acknowledged"
        )
        self.assertEqual(path.read_bytes(), original)
        self.assert_content_free(blocked)

    def test_archive_refuses_a_staged_copy_widened_between_preflight_and_use(
        self,
    ) -> None:
        path, item, staged = self.journal_acknowledged()
        assert item.input_id is not None and item.digest is not None
        archive_rel = f"{PRIVATE_ARCHIVE_DIR}/{item.input_id}-{item.digest}.txt"
        staged_path = self.root / staged.staged_path
        original = path.read_bytes()
        real_preflight = ingestion.preflight_archive

        def widen_after_preflight(root: Path, staging: object, **kwargs: object):
            preflight = real_preflight(root, staging, **kwargs)
            os.chmod(staged_path, 0o644)
            return preflight

        with patch(
            "projectbrain.ingestion.preflight_archive",
            side_effect=widen_after_preflight,
        ):
            blocked = archive_acknowledged(self.root, item.input_id, item.digest)
        self.assertFalse(blocked.ok)
        self.assertIn("not private", blocked.reason)
        self.assertFalse((self.root / archive_rel).exists())
        self.assertEqual(
            self.record(item.input_id, item.digest).state, "acknowledged"
        )
        self.assertEqual(stat.S_IMODE(staged_path.stat().st_mode), 0o644)
        self.assertEqual(path.read_bytes(), original)
        self.assert_content_free(blocked)


    def test_archive_refuses_a_group_readable_existing_destination(self) -> None:
        path, item, staged = self.journal_acknowledged()
        assert item.input_id is not None and item.digest is not None
        archive_rel = f"{PRIVATE_ARCHIVE_DIR}/{item.input_id}-{item.digest}.txt"
        original = path.read_bytes()
        archive = self.private_file(archive_rel, original)
        os.chmod(archive, 0o644)
        inode = archive.stat().st_ino

        blocked = archive_acknowledged(self.root, item.input_id, item.digest)
        self.assertFalse(blocked.ok)
        self.assertIn("already exists", blocked.reason)
        self.assertIn("not private", blocked.reason)
        # The existing destination is neither overwritten nor accepted.
        self.assertEqual(stat.S_IMODE(archive.stat().st_mode), 0o644)
        self.assertEqual(archive.stat().st_ino, inode)
        self.assertEqual(archive.read_bytes(), original)
        self.assertEqual(
            self.record(item.input_id, item.digest).state, "acknowledged"
        )
        self.assertTrue((self.root / staged.staged_path).exists())
        self.assertTrue(path.exists())
        self.assert_content_free(blocked)

    def test_archive_refuses_a_group_readable_archive_directory(self) -> None:
        path, item, staged = self.journal_acknowledged()
        assert item.input_id is not None and item.digest is not None
        archive_dir = self.private_dir(PRIVATE_ARCHIVE_DIR)
        os.chmod(archive_dir, 0o755)
        original = path.read_bytes()

        blocked = archive_acknowledged(self.root, item.input_id, item.digest)
        self.assertFalse(blocked.ok)
        self.assertIn("not private", blocked.reason)
        # The mode of an existing private directory is never changed.
        self.assertEqual(stat.S_IMODE(archive_dir.stat().st_mode), 0o755)
        self.assertEqual(list(archive_dir.iterdir()), [])
        self.assertEqual(
            self.record(item.input_id, item.digest).state, "acknowledged"
        )
        self.assertTrue((self.root / staged.staged_path).exists())
        self.assertEqual(path.read_bytes(), original)
        self.assert_content_free(blocked)

    def test_cleanup_failure_is_reported_and_the_removal_can_be_retried(
        self,
    ) -> None:
        path, item, staged = self.journal_acknowledged()
        assert item.input_id is not None and item.digest is not None
        archive_rel = f"{PRIVATE_ARCHIVE_DIR}/{item.input_id}-{item.digest}.txt"
        staged_path = self.root / staged.staged_path
        original = path.read_bytes()

        def fail_unlink(parent_fd: int, name: str) -> None:
            raise OSError(errno.EIO, "injected unlink failure")

        with patch(
            "projectbrain.inbox_journal._unlink_entry", side_effect=fail_unlink
        ):
            archived = archive_acknowledged(self.root, item.input_id, item.digest)
        self.assertTrue(archived.ok, archived)
        self.assertEqual(archived.state, "archived")
        self.assertEqual(archived.archive_path, archive_rel)
        self.assertEqual(archived.reason, "")
        self.assertIn("staged copy", archived.cleanup_error)
        # The archived state is truthful and the staged copy is still there.
        self.assertTrue((self.root / archive_rel).is_file())
        self.assertEqual((self.root / archive_rel).read_bytes(), original)
        self.assertTrue(staged_path.is_file())
        self.assertEqual(
            self.record(item.input_id, item.digest).state, "archived"
        )
        self.assert_content_free(archived)

        retried = archive_acknowledged(self.root, item.input_id, item.digest)
        self.assertTrue(retried.ok, retried)
        self.assertEqual(retried.state, "archived")
        self.assertFalse(retried.changed)
        self.assertEqual(retried.cleanup_error, "")
        self.assertFalse(staged_path.exists())
        self.assertEqual((self.root / archive_rel).read_bytes(), original)
        self.assertTrue(path.exists())

    def test_cleanup_reports_a_directory_sync_failure(self) -> None:
        path, item, staged = self.journal_acknowledged()
        assert item.input_id is not None and item.digest is not None
        staged_path = self.root / staged.staged_path
        staging_inode = (self.root / PRIVATE_STAGING_DIR).stat().st_ino
        original = path.read_bytes()

        def fail_staging_fsync(fd: int) -> None:
            if os.fstat(fd).st_ino == staging_inode:
                raise OSError(errno.EIO, "injected fsync failure")

        with patch(
            "projectbrain.inbox_journal._fsync_dir", side_effect=fail_staging_fsync
        ):
            archived = archive_acknowledged(self.root, item.input_id, item.digest)
        self.assertTrue(archived.ok, archived)
        self.assertEqual(archived.state, "archived")
        self.assertIn("staged copy", archived.cleanup_error)
        self.assertEqual(
            self.record(item.input_id, item.digest).state, "archived"
        )
        self.assertEqual(path.read_bytes(), original)

        retried = archive_acknowledged(self.root, item.input_id, item.digest)
        self.assertTrue(retried.ok, retried)
        self.assertEqual(retried.cleanup_error, "")
        self.assertFalse(staged_path.exists())

    def test_cleanup_never_removes_a_swapped_staged_copy(self) -> None:
        path, item, staged = self.journal_acknowledged()
        assert item.input_id is not None and item.digest is not None
        staged_path = self.root / staged.staged_path
        original = path.read_bytes()
        real_identity = ingestion._private_entry_identity

        def swap_before_unlink(
            parent_fd: int, name: str
        ) -> tuple[tuple[int, int] | None, str]:
            if _stack_contains("_cleanup_staged") and name == staged_path.name:
                replacement = staged_path.with_name(staged_path.name + ".swap")
                replacement.write_bytes(original)
                os.chmod(replacement, 0o600)
                os.replace(replacement, staged_path)
            return real_identity(parent_fd, name)

        with patch(
            "projectbrain.ingestion._private_entry_identity",
            side_effect=swap_before_unlink,
        ):
            archived = archive_acknowledged(self.root, item.input_id, item.digest)
        self.assertTrue(archived.ok, archived)
        self.assertEqual(archived.state, "archived")
        self.assertIn("changed", archived.cleanup_error)
        # The swapped entry is never removed.
        self.assertTrue(staged_path.is_file())
        self.assertEqual(staged_path.read_bytes(), original)
        self.assertEqual(
            self.record(item.input_id, item.digest).state, "archived"
        )
        self.assert_content_free(archived)

    def test_archive_refuses_a_target_widened_after_the_inspection(self) -> None:
        path, item, staged = self.journal_acknowledged()
        assert item.input_id is not None and item.digest is not None
        archive_rel = f"{PRIVATE_ARCHIVE_DIR}/{item.input_id}-{item.digest}.txt"
        original = path.read_bytes()
        real_link = inbox_journal._link_no_overwrite

        def link_then_widen(parent_fd: int, source: str, target: str) -> None:
            real_link(parent_fd, source, target)
            os.chmod(target, 0o644, dir_fd=parent_fd)

        with patch(
            "projectbrain.inbox_journal._link_no_overwrite",
            side_effect=link_then_widen,
        ):
            blocked = archive_acknowledged(self.root, item.input_id, item.digest)
        self.assertFalse(blocked.ok)
        self.assertIn("not private", blocked.reason)
        # The widened destination is left exactly as it was found.
        archive = self.root / archive_rel
        self.assertEqual(stat.S_IMODE(archive.stat().st_mode), 0o644)
        self.assertEqual(archive.read_bytes(), original)
        self.assertEqual(
            self.record(item.input_id, item.digest).state, "acknowledged"
        )
        self.assertTrue((self.root / staged.staged_path).exists())
        self.assertTrue(path.exists())
        self.assertEqual(path.read_bytes(), original)
        self.assert_content_free(blocked)

        # The refusal stays until an operator fixes the mode by hand.
        retried = archive_acknowledged(self.root, item.input_id, item.digest)
        self.assertFalse(retried.ok)
        self.assertIn("not private", retried.reason)
        self.assertEqual(stat.S_IMODE(archive.stat().st_mode), 0o644)
        self.assertEqual(
            self.record(item.input_id, item.digest).state, "acknowledged"
        )
        self.assert_content_free(retried)

    def test_archived_retry_refuses_a_widened_archive_without_cleanup(self) -> None:
        path, item, staged = self.journal_acknowledged()
        assert item.input_id is not None and item.digest is not None
        archive_rel = f"{PRIVATE_ARCHIVE_DIR}/{item.input_id}-{item.digest}.txt"
        staged_path = self.root / staged.staged_path
        original = path.read_bytes()
        real_unlink = inbox_journal._unlink_entry

        def fail_staged_unlink(parent_fd: int, name: str) -> None:
            if name == staged_path.name:
                raise OSError(errno.EIO, "injected unlink failure")
            real_unlink(parent_fd, name)

        with patch(
            "projectbrain.inbox_journal._unlink_entry",
            side_effect=fail_staged_unlink,
        ):
            archived = archive_acknowledged(self.root, item.input_id, item.digest)
        self.assertTrue(archived.ok, archived)
        self.assertEqual(archived.state, "archived")
        self.assertIn("staged copy", archived.cleanup_error)
        self.assertTrue(staged_path.is_file())

        archive = self.root / archive_rel
        self.assertEqual(archive.read_bytes(), original)
        os.chmod(archive, 0o644)
        inode = archive.stat().st_ino

        retried = archive_acknowledged(self.root, item.input_id, item.digest)
        self.assertFalse(retried.ok)
        self.assertIn("not private", retried.reason)
        self.assert_content_free(retried)
        # The widened archive and the retained staged copy are left untouched.
        self.assertEqual(stat.S_IMODE(archive.stat().st_mode), 0o644)
        self.assertEqual(archive.stat().st_ino, inode)
        self.assertEqual(archive.read_bytes(), original)
        self.assertTrue(staged_path.is_file())
        self.assertEqual(stat.S_IMODE(staged_path.stat().st_mode), 0o600)
        self.assertEqual(staged_path.read_bytes(), original)
        self.assertTrue(path.exists())
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(
            self.record(item.input_id, item.digest).state, "archived"
        )

    def test_archived_retry_refuses_a_swapped_archive_without_cleanup(self) -> None:
        path, item, staged = self.journal_acknowledged()
        assert item.input_id is not None and item.digest is not None
        archive_rel = f"{PRIVATE_ARCHIVE_DIR}/{item.input_id}-{item.digest}.txt"
        staged_path = self.root / staged.staged_path
        original = path.read_bytes()
        real_unlink = inbox_journal._unlink_entry

        def fail_staged_unlink(parent_fd: int, name: str) -> None:
            if name == staged_path.name:
                raise OSError(errno.EIO, "injected unlink failure")
            real_unlink(parent_fd, name)

        with patch(
            "projectbrain.inbox_journal._unlink_entry",
            side_effect=fail_staged_unlink,
        ):
            archived = archive_acknowledged(self.root, item.input_id, item.digest)
        self.assertTrue(archived.ok, archived)
        self.assertEqual(archived.state, "archived")
        self.assertIn("staged copy", archived.cleanup_error)
        self.assertTrue(staged_path.is_file())

        archive = self.root / archive_rel
        identity = (archive.stat().st_dev, archive.stat().st_ino)
        real_read_fd = ingestion._read_fd

        def swap_during_verify(fd: int, max_bytes: int) -> bytes:
            data = real_read_fd(fd, max_bytes)
            if _stack_contains("_verify_archive_present"):
                info = os.fstat(fd)
                if (info.st_dev, info.st_ino) == identity:
                    replacement = archive.with_name(archive.name + ".swap")
                    replacement.write_bytes(original)
                    os.chmod(replacement, 0o600)
                    os.replace(replacement, archive)
            return data

        with patch(
            "projectbrain.ingestion._read_fd", side_effect=swap_during_verify
        ):
            retried = archive_acknowledged(self.root, item.input_id, item.digest)
        self.assertFalse(retried.ok)
        self.assertIn("changed", retried.reason)
        self.assert_content_free(retried)
        self.assertEqual(archive.read_bytes(), original)
        self.assertTrue(staged_path.is_file())
        self.assertEqual(staged_path.read_bytes(), original)
        self.assertTrue(path.exists())
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(
            self.record(item.input_id, item.digest).state, "archived"
        )

    def test_archive_refuses_a_destination_replaced_by_an_identical_copy(
        self,
    ) -> None:
        path, item, staged = self.journal_acknowledged()
        assert item.input_id is not None and item.digest is not None
        archive_rel = f"{PRIVATE_ARCHIVE_DIR}/{item.input_id}-{item.digest}.txt"
        original = path.read_bytes()
        real_link = inbox_journal._link_no_overwrite

        def link_then_replace(parent_fd: int, source: str, target: str) -> None:
            real_link(parent_fd, source, target)
            os.unlink(target, dir_fd=parent_fd)
            descriptor = os.open(
                target,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600,
                dir_fd=parent_fd,
            )
            os.write(descriptor, original)
            os.close(descriptor)

        with patch(
            "projectbrain.inbox_journal._link_no_overwrite",
            side_effect=link_then_replace,
        ):
            blocked = archive_acknowledged(self.root, item.input_id, item.digest)
        self.assertFalse(blocked.ok)
        self.assertIn("changed", blocked.reason)
        # The copy holds the same bytes but is not the entry that was written.
        archive = self.root / archive_rel
        self.assertEqual(archive.read_bytes(), original)
        self.assertEqual(stat.S_IMODE(archive.stat().st_mode), 0o600)
        self.assertEqual(
            self.record(item.input_id, item.digest).state, "acknowledged"
        )
        self.assertTrue((self.root / staged.staged_path).exists())
        self.assertTrue(path.exists())
        self.assertEqual(path.read_bytes(), original)
        self.assert_content_free(blocked)

    def test_cleanup_retry_flushes_the_parent_before_reporting_it_done(
        self,
    ) -> None:
        path, item, staged = self.journal_acknowledged()
        assert item.input_id is not None and item.digest is not None
        staged_path = self.root / staged.staged_path
        original = path.read_bytes()
        real_unlink = inbox_journal._unlink_entry

        def refuse_staged_unlink(parent_fd: int, name: str) -> None:
            if name == staged_path.name:
                raise OSError(errno.EIO, "injected unlink failure")
            real_unlink(parent_fd, name)

        with patch(
            "projectbrain.inbox_journal._unlink_entry",
            side_effect=refuse_staged_unlink,
        ):
            archived = archive_acknowledged(self.root, item.input_id, item.digest)
        self.assertTrue(archived.ok, archived)
        self.assertEqual(archived.state, "archived")
        self.assertIn("staged copy", archived.cleanup_error)
        self.assertTrue(staged_path.is_file())
        self.assertEqual(
            self.record(item.input_id, item.digest).state, "archived"
        )

        # The copy is gone, but its removal was never flushed.
        staged_path.unlink()

        def fail_fsync(fd: int) -> None:
            raise OSError(errno.EIO, "injected fsync failure")

        with patch(
            "projectbrain.inbox_journal._fsync_dir", side_effect=fail_fsync
        ):
            unconfirmed = archive_acknowledged(
                self.root, item.input_id, item.digest
            )
        self.assertTrue(unconfirmed.ok, unconfirmed)
        self.assertEqual(unconfirmed.state, "archived")
        self.assertEqual(
            unconfirmed.cleanup_error, "staged copy removal was not confirmed"
        )
        self.assertEqual(
            self.record(item.input_id, item.digest).state, "archived"
        )
        self.assert_content_free(unconfirmed)

        confirmed = archive_acknowledged(self.root, item.input_id, item.digest)
        self.assertTrue(confirmed.ok, confirmed)
        self.assertEqual(confirmed.cleanup_error, "")
        self.assertFalse(staged_path.exists())
        self.assertEqual(path.read_bytes(), original)


class CrashRecoveryAndDurabilityTests(JournalCase):
    def test_recovery_only_archives_acknowledged_records(self) -> None:
        _, ack_item, _ = self.journal_acknowledged(
            "knowledge/inbox/a.txt", "A " + SENTINEL + "\n"
        )
        _, unresolved_item, _ = self.journal_processing(
            "knowledge/inbox/b.txt", "B " + SENTINEL + "\n"
        )
        assert unresolved_item.input_id and unresolved_item.digest
        self.assertTrue(
            mark_unresolved(
                self.root, unresolved_item.input_id, unresolved_item.digest
            ).ok
        )
        _, pending_item, _ = self.journal_pending(
            "knowledge/inbox/c.txt", "C " + SENTINEL + "\n"
        )
        assert ack_item.input_id and ack_item.digest
        assert pending_item.input_id and pending_item.digest

        with (
            patch(
                "projectbrain.inbox_journal.acknowledge_input",
                side_effect=AssertionError("recovery must not acknowledge"),
            ),
            patch(
                "projectbrain.inbox_journal.begin_processing",
                side_effect=AssertionError("recovery must not resynthesize"),
            ),
        ):
            results = recover_archives(self.root)
        self.assertEqual(len(results), 1)
        self.assertTrue(results[0].ok, results)
        self.assertEqual(results[0].input_id, ack_item.input_id)
        self.assertEqual(results[0].state, "archived")
        self.assertTrue(
            (self.root / f"{PRIVATE_ARCHIVE_DIR}/{ack_item.input_id}-{ack_item.digest}.txt").exists()
        )
        self.assertEqual(
            self.record(ack_item.input_id, ack_item.digest).state, "archived"
        )
        self.assertEqual(
            self.record(unresolved_item.input_id, unresolved_item.digest).state,
            "unresolved",
        )
        self.assertEqual(
            self.record(pending_item.input_id, pending_item.digest).state,
            "pending",
        )
        self.assertFalse(
            (self.root / f"{PRIVATE_ARCHIVE_DIR}/{unresolved_item.input_id}-{unresolved_item.digest}.txt").exists()
        )
        self.assertFalse(
            (self.root / f"{PRIVATE_ARCHIVE_DIR}/{pending_item.input_id}-{pending_item.digest}.txt").exists()
        )
        self.assertEqual(recover_archives(self.root), ())

    def test_recovery_completes_existing_same_digest_archive_without_overwrite(self) -> None:
        path, item, staged = self.journal_acknowledged()
        assert item.input_id is not None and item.digest is not None
        assert staged.staged_path is not None
        archive_rel = f"{PRIVATE_ARCHIVE_DIR}/{item.input_id}-{item.digest}.txt"
        archive = self.private_file(
            archive_rel, (self.root / staged.staged_path).read_bytes()
        )
        inode = archive.stat().st_ino
        mtime = archive.stat().st_mtime_ns

        results = recover_archives(self.root)
        self.assertEqual(len(results), 1)
        self.assertTrue(results[0].ok, results)
        self.assertEqual(results[0].state, "archived")
        self.assertEqual(archive.stat().st_ino, inode)
        self.assertEqual(archive.stat().st_mtime_ns, mtime)
        self.assertEqual(archive.read_bytes(), path.read_bytes())
        self.assertFalse((self.root / staged.staged_path).exists())
        self.assertTrue(path.exists())
        self.assertEqual(
            self.record(item.input_id, item.digest).state, "archived"
        )

    def test_journal_replace_failure_before_and_after_each_transition(self) -> None:
        def fail_before(*args: object, **kwargs: object) -> None:
            raise OSError(errno.EIO, "injected before replace")

        real_replace = inbox_journal._replace_durable

        def fail_after(*args: object, **kwargs: object) -> None:
            real_replace(*args, **kwargs)
            raise OSError(errno.EIO, "injected after replace")

        # pending: before
        _, item_pb, staged_pb = self.staged_item(
            "knowledge/inbox/pending-before.txt", "pending before\n"
        )
        with patch(
            "projectbrain.inbox_journal._replace_durable",
            side_effect=fail_before,
        ):
            result = journal_input(self.root, item_pb, staged=staged_pb)
        self.assertFalse(result.ok)
        self.assertEqual(journal_records(self.root), ())
        self.assertTrue(
            journal_input(self.root, item_pb, staged=staged_pb).ok
        )

        # pending: after
        _, item_pa, staged_pa = self.staged_item(
            "knowledge/inbox/pending-after.txt", "pending after\n"
        )
        with patch(
            "projectbrain.inbox_journal._replace_durable",
            side_effect=fail_after,
        ):
            result = journal_input(self.root, item_pa, staged=staged_pa)
        self.assertFalse(result.ok)
        assert item_pa.input_id and item_pa.digest
        self.assertEqual(self.record(item_pa.input_id, item_pa.digest).state, "pending")
        self.assertTrue(
            journal_input(self.root, item_pa, staged=staged_pa).ok
        )

        # processing: before and after
        _, item_prb, _ = self.journal_pending(
            "knowledge/inbox/processing-before.txt", "processing before\n"
        )
        assert item_prb.input_id and item_prb.digest
        with patch(
            "projectbrain.inbox_journal._replace_durable",
            side_effect=fail_before,
        ):
            result = begin_processing(
                self.root, item_prb.input_id, item_prb.digest
            )
        self.assertFalse(result.ok)
        self.assertEqual(
            self.record(item_prb.input_id, item_prb.digest).state, "pending"
        )
        self.assertTrue(
            begin_processing(self.root, item_prb.input_id, item_prb.digest).ok
        )

        _, item_pra, _ = self.journal_pending(
            "knowledge/inbox/processing-after.txt", "processing after\n"
        )
        assert item_pra.input_id and item_pra.digest
        with patch(
            "projectbrain.inbox_journal._replace_durable",
            side_effect=fail_after,
        ):
            result = begin_processing(
                self.root, item_pra.input_id, item_pra.digest
            )
        self.assertFalse(result.ok)
        self.assertEqual(
            self.record(item_pra.input_id, item_pra.digest).state, "processing"
        )
        self.assertTrue(
            begin_processing(self.root, item_pra.input_id, item_pra.digest).ok
        )

        # unresolved: before and after
        _, item_ub, _ = self.journal_processing(
            "knowledge/inbox/unresolved-before.txt", "unresolved before\n"
        )
        assert item_ub.input_id and item_ub.digest
        with patch(
            "projectbrain.inbox_journal._replace_durable",
            side_effect=fail_before,
        ):
            result = mark_unresolved(self.root, item_ub.input_id, item_ub.digest)
        self.assertFalse(result.ok)
        self.assertEqual(
            self.record(item_ub.input_id, item_ub.digest).state, "processing"
        )
        self.assertTrue(
            mark_unresolved(self.root, item_ub.input_id, item_ub.digest).ok
        )

        _, item_ua, _ = self.journal_processing(
            "knowledge/inbox/unresolved-after.txt", "unresolved after\n"
        )
        assert item_ua.input_id and item_ua.digest
        with patch(
            "projectbrain.inbox_journal._replace_durable",
            side_effect=fail_after,
        ):
            result = mark_unresolved(self.root, item_ua.input_id, item_ua.digest)
        self.assertFalse(result.ok)
        self.assertEqual(
            self.record(item_ua.input_id, item_ua.digest).state, "unresolved"
        )
        self.assertTrue(
            mark_unresolved(self.root, item_ua.input_id, item_ua.digest).ok
        )

        # acknowledged: before and after
        review = ReviewEvidence(True, True, True, True, True)
        _, item_ab, _ = self.journal_processing(
            "knowledge/inbox/ack-before.txt", "ack before\n"
        )
        assert item_ab.input_id and item_ab.digest
        with patch(
            "projectbrain.inbox_journal._replace_durable",
            side_effect=fail_before,
        ):
            result = acknowledge_input(
                self.root, item_ab.input_id, item_ab.digest, review=review
            )
        self.assertFalse(result.ok)
        self.assertEqual(
            self.record(item_ab.input_id, item_ab.digest).state, "processing"
        )
        self.assertTrue(
            acknowledge_input(
                self.root, item_ab.input_id, item_ab.digest, review=review
            ).ok
        )

        _, item_aa, _ = self.journal_processing(
            "knowledge/inbox/ack-after.txt", "ack after\n"
        )
        assert item_aa.input_id and item_aa.digest
        with patch(
            "projectbrain.inbox_journal._replace_durable",
            side_effect=fail_after,
        ):
            result = acknowledge_input(
                self.root, item_aa.input_id, item_aa.digest, review=review
            )
        self.assertFalse(result.ok)
        self.assertEqual(
            self.record(item_aa.input_id, item_aa.digest).state, "acknowledged"
        )
        retried = acknowledge_input(
            self.root, item_aa.input_id, item_aa.digest, review=review
        )
        self.assertTrue(retried.ok)
        self.assertEqual(retried.state, "acknowledged")
        self.assertFalse(retried.changed)
        archived = recover_archives(self.root)
        self.assertTrue(any(item.input_id == item_aa.input_id and item.ok
                            for item in archived))

    def test_archive_link_and_journal_failures_before_and_after_recover(self) -> None:
        def fail_before(*args: object, **kwargs: object) -> None:
            raise OSError(errno.EIO, "injected before link")

        real_link = inbox_journal._link_no_overwrite

        def fail_after_link(*args: object, **kwargs: object) -> None:
            real_link(*args, **kwargs)
            raise OSError(errno.EIO, "injected after link")

        # link failure before: no target, journal acknowledged, retry succeeds
        path, item, staged = self.journal_acknowledged(
            "knowledge/inbox/link-before.txt", "link before\n"
        )
        assert item.input_id and item.digest
        archive_rel = f"{PRIVATE_ARCHIVE_DIR}/{item.input_id}-{item.digest}.txt"
        with patch(
            "projectbrain.inbox_journal._link_no_overwrite",
            side_effect=fail_before,
        ):
            result = archive_acknowledged(self.root, item.input_id, item.digest)
        self.assertFalse(result.ok)
        self.assertIn("archive transition failed", result.reason)
        self.assertFalse((self.root / archive_rel).exists())
        self.assertEqual(
            self.record(item.input_id, item.digest).state, "acknowledged"
        )
        self.assertTrue((self.root / staged.staged_path).exists())
        self.assertTrue(path.exists())
        self.assertTrue(
            archive_acknowledged(self.root, item.input_id, item.digest).ok
        )

        # link failure after: target exists, retry completes without overwrite
        path2, item2, staged2 = self.journal_acknowledged(
            "knowledge/inbox/link-after.txt", "link after\n"
        )
        assert item2.input_id and item2.digest
        archive_rel2 = f"{PRIVATE_ARCHIVE_DIR}/{item2.input_id}-{item2.digest}.txt"
        with patch(
            "projectbrain.inbox_journal._link_no_overwrite",
            side_effect=fail_after_link,
        ):
            result = archive_acknowledged(self.root, item2.input_id, item2.digest)
        self.assertFalse(result.ok)
        target = self.root / archive_rel2
        self.assertTrue(target.is_file())
        inode = target.stat().st_ino
        self.assertEqual(target.read_bytes(), path2.read_bytes())
        self.assertEqual(
            self.record(item2.input_id, item2.digest).state, "acknowledged"
        )
        self.assertTrue((self.root / staged2.staged_path).exists())
        retried = archive_acknowledged(self.root, item2.input_id, item2.digest)
        self.assertTrue(retried.ok, retried)
        self.assertEqual(target.stat().st_ino, inode)
        self.assertEqual(target.read_bytes(), path2.read_bytes())
        self.assertFalse((self.root / staged2.staged_path).exists())
        self.assertTrue(path2.exists())

        # journal update before archived: target persists, retry finalizes
        real_replace = inbox_journal._replace_durable

        def replace_before(*args: object, **kwargs: object) -> None:
            raise OSError(errno.EIO, "injected before replace")

        def replace_after(*args: object, **kwargs: object) -> None:
            real_replace(*args, **kwargs)
            raise OSError(errno.EIO, "injected after replace")

        _path3, item3, staged3 = self.journal_acknowledged(
            "knowledge/inbox/journal-before.txt", "journal before\n"
        )
        assert item3.input_id and item3.digest
        archive_rel3 = f"{PRIVATE_ARCHIVE_DIR}/{item3.input_id}-{item3.digest}.txt"
        with patch(
            "projectbrain.inbox_journal._replace_durable",
            side_effect=replace_before,
        ):
            result = archive_acknowledged(self.root, item3.input_id, item3.digest)
        self.assertFalse(result.ok)
        self.assertTrue((self.root / archive_rel3).is_file())
        self.assertEqual(
            self.record(item3.input_id, item3.digest).state, "acknowledged"
        )
        self.assertTrue((self.root / staged3.staged_path).exists())
        retried3 = archive_acknowledged(self.root, item3.input_id, item3.digest)
        self.assertTrue(retried3.ok, retried3)
        self.assertEqual(
            self.record(item3.input_id, item3.digest).state, "archived"
        )
        self.assertFalse((self.root / staged3.staged_path).exists())

        path4, item4, staged4 = self.journal_acknowledged(
            "knowledge/inbox/journal-after.txt", "journal after\n"
        )
        assert item4.input_id and item4.digest
        archive_rel4 = f"{PRIVATE_ARCHIVE_DIR}/{item4.input_id}-{item4.digest}.txt"
        with patch(
            "projectbrain.inbox_journal._replace_durable",
            side_effect=replace_after,
        ):
            result = archive_acknowledged(self.root, item4.input_id, item4.digest)
        self.assertFalse(result.ok)
        self.assertTrue((self.root / archive_rel4).is_file())
        self.assertEqual(
            self.record(item4.input_id, item4.digest).state, "archived"
        )
        self.assertTrue((self.root / staged4.staged_path).exists())
        retried4 = archive_acknowledged(self.root, item4.input_id, item4.digest)
        self.assertTrue(retried4.ok, retried4)
        self.assertFalse(retried4.changed)
        self.assertFalse((self.root / staged4.staged_path).exists())
        self.assertEqual((self.root / archive_rel4).read_bytes(), path4.read_bytes())
        self.assertTrue(path4.exists())


class ConcurrentDropTests(JournalCase):
    def test_interleaved_and_concurrent_drops_preserve_every_record(self) -> None:
        _, a_item, a_staged = self.journal_pending(
            "knowledge/inbox/a.txt", "A drop\n"
        )
        assert a_item.input_id and a_item.digest
        self.assertTrue(
            begin_processing(self.root, a_item.input_id, a_item.digest).ok
        )

        _, b_item, _ = self.journal_pending(
            "knowledge/inbox/b.txt", "B drop\n"
        )
        assert b_item.input_id and b_item.digest
        _, c_item, _ = self.journal_pending(
            "knowledge/inbox/c.txt", "C drop\n"
        )
        assert c_item.input_id and c_item.digest
        self.assertEqual(
            self.record(a_item.input_id, a_item.digest).state, "processing"
        )
        self.assertEqual(
            self.record(b_item.input_id, b_item.digest).state, "pending"
        )
        self.assertEqual(
            self.record(c_item.input_id, c_item.digest).state, "pending"
        )

        acknowledgements = acknowledge_input(
            self.root, a_item.input_id, a_item.digest,
            review=ReviewEvidence(True, True, True, True, True),
        )
        self.assertTrue(acknowledgements.ok, acknowledgements)
        archived = archive_acknowledged(
            self.root, a_item.input_id, a_item.digest
        )
        self.assertTrue(archived.ok, archived)
        self.assertEqual(
            self.record(b_item.input_id, b_item.digest).state, "pending"
        )
        self.assertEqual(
            self.record(c_item.input_id, c_item.digest).state, "pending"
        )
        rescan = journal_input(self.root, a_item, staged=a_staged)
        self.assertTrue(rescan.ok, rescan)
        self.assertEqual(rescan.state, "archived")
        self.assertFalse(rescan.changed)
        self.assertEqual(
            self.record(a_item.input_id, a_item.digest).state, "archived"
        )

        thread_items = []
        for index in range(4):
            relative = f"knowledge/inbox/thread-{index}.txt"
            path, item = self.make_item(relative, f"thread {index}\n")
            thread_items.append((path, item))
        with ThreadPoolExecutor(max_workers=4) as executor:
            concurrent_results = list(
                executor.map(lambda pair: journal_input(self.root, pair[1]),
                             thread_items)
            )
        self.assertTrue(all(result.ok for result in concurrent_results))
        self.assertEqual(len(journal_records(self.root)), 3 + 4)
        for path, item in thread_items:
            assert item.input_id and item.digest
            self.assertEqual(
                self.record(item.input_id, item.digest).state, "pending"
            )
            self.assertTrue(path.exists())

    def test_journal_lock_serializes_writers(self) -> None:
        _, first, _ = self.journal_pending(
            "knowledge/inbox/lock-first.txt", "lock first\n"
        )
        assert first.input_id and first.digest
        _, second = self.make_item(
            "knowledge/inbox/lock-second.txt", "lock second\n"
        )
        assert second.input_id and second.digest
        lock_path = self.root / PRIVATE_JOURNAL_LOCK
        lock_fd = os.open(lock_path, os.O_RDWR)
        self.addCleanup(os.close, lock_fd)
        import fcntl

        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        result: dict[str, JournalResult] = {}
        started = threading.Event()

        def worker() -> None:
            started.set()
            result["value"] = journal_input(self.root, second)

        thread = threading.Thread(target=worker)
        thread.start()
        self.assertTrue(started.wait(timeout=2.0))
        thread.join(timeout=0.2)
        self.assertTrue(thread.is_alive())
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        thread.join(timeout=10.0)
        self.assertFalse(thread.is_alive())
        self.assertTrue(result["value"].ok, result.get("value"))
        self.assertEqual(
            self.record(second.input_id, second.digest).state, "pending"
        )
        self.assertEqual(
            self.record(first.input_id, first.digest).state, "pending"
        )


class JournalLimitTests(JournalCase):
    """The journal caps are exact boundaries, and they fail closed."""

    def journal_payload(self, records: list[dict[str, object]]) -> bytes:
        payload = {"version": 1, "records": records}
        return (
            json.dumps(
                payload, ensure_ascii=True, sort_keys=True, separators=(",", ":")
            )
            + "\n"
        ).encode("utf-8")

    def write_journal(self, data: bytes) -> None:
        self.private_file(PRIVATE_JOURNAL_FILE, data)

    def blocked_record(self, index: int) -> dict[str, object]:
        return {
            "input_id": f"id-{index}",
            "digest": None,
            "path": "a",
            "kind": "raw",
            "size": 0,
            "state": "blocked",
            "reason": "blocked input",
            "staged_path": None,
            "archive_path": None,
            "transitions": ["blocked"],
        }

    def transition_record(self, count: int) -> dict[str, object]:
        chain = ["pending", "processing"]
        while len(chain) < count:
            chain.extend(("unresolved", "processing"))
        chain = chain[:count]
        chain[-1] = "acknowledged"
        return {
            "input_id": "id-history",
            "digest": "0" * 64,
            "path": "a",
            "kind": "raw",
            "size": 0,
            "state": "acknowledged",
            "reason": "",
            "staged_path": None,
            "archive_path": None,
            "transitions": chain,
        }

    def test_record_limit_is_the_exact_boundary(self) -> None:
        records = [
            self.blocked_record(index) for index in range(MAX_JOURNAL_RECORDS)
        ]
        self.write_journal(self.journal_payload(records))
        self.assertEqual(
            len(journal_records_readonly(self.root)), MAX_JOURNAL_RECORDS
        )

        overflow = records + [self.blocked_record(MAX_JOURNAL_RECORDS)]
        self.write_journal(self.journal_payload(overflow))
        with self.assertRaises(ProjectBrainError) as failure:
            journal_records_readonly(self.root)
        self.assertIn("journal record limit reached", str(failure.exception))

    def test_a_record_beyond_the_cap_fails_closed_and_keeps_every_record(
        self,
    ) -> None:
        records = [
            self.blocked_record(index) for index in range(MAX_JOURNAL_RECORDS)
        ]
        self.write_journal(self.journal_payload(records))
        before = self.journal_bytes()

        _path, item, staged = self.staged_item()
        result = journal_input(self.root, item, staged=staged)
        self.assertFalse(result.ok)
        self.assertIn("journal record limit reached", result.reason)
        # The journal keeps every record it had; nothing is compacted away.
        self.assertEqual(self.journal_bytes(), before)
        self.assertEqual(len(journal_records(self.root)), MAX_JOURNAL_RECORDS)

    def test_journal_size_limit_is_the_exact_boundary(self) -> None:
        record = self.blocked_record(0)
        padding = MAX_JOURNAL_BYTES - len(self.journal_payload([record]))
        exact = dict(record, path="a" * (1 + padding))
        self.write_journal(self.journal_payload([exact]))
        self.assertEqual(len(journal_records_readonly(self.root)), 1)

        oversized = dict(record, path="a" * (2 + padding))
        self.write_journal(self.journal_payload([oversized]))
        with self.assertRaises(ProjectBrainError) as failure:
            journal_records_readonly(self.root)
        self.assertIn("journal is too large", str(failure.exception))

    def test_transition_limit_is_the_exact_boundary(self) -> None:
        self.write_journal(self.journal_payload([self.transition_record(MAX_TRANSITIONS)]))
        records = journal_records_readonly(self.root)
        self.assertEqual(len(records[0].transitions), MAX_TRANSITIONS)
        self.assertEqual(records[0].state, "acknowledged")

        self.write_journal(
            self.journal_payload([self.transition_record(MAX_TRANSITIONS + 1)])
        )
        with self.assertRaises(ProjectBrainError) as failure:
            journal_records_readonly(self.root)
        self.assertIn("journal is malformed", str(failure.exception))



    def test_malformed_list_kind_is_a_controlled_content_free_error(self) -> None:
        record = self.blocked_record(0)
        record["kind"] = []
        record["path"] = SENTINEL
        self.write_journal(self.journal_payload([record]))
        for reader in (journal_records_readonly, journal_records):
            with self.subTest(reader=reader.__name__):
                with self.assertRaises(ProjectBrainError) as failure:
                    reader(self.root)
                self.assertEqual(
                    str(failure.exception),
                    "inbox journal unavailable: journal is malformed",
                )
                self.assertNotIn(SENTINEL, str(failure.exception))

    def test_blocked_size_cap_is_exact_and_pending_size_stays_bounded(self) -> None:
        blocked = self.blocked_record(0)
        blocked["size"] = MAX_RECORD_METADATA_BYTES
        self.write_journal(self.journal_payload([blocked]))
        records = journal_records_readonly(self.root)
        self.assertEqual(records[0].size, MAX_RECORD_METADATA_BYTES)

        for index, size in enumerate((
            MAX_RECORD_METADATA_BYTES + 1,
            10**100,
            -1,
            True,
        )):
            invalid = self.blocked_record(index)
            invalid["size"] = size
            self.write_journal(self.journal_payload([invalid]))
            with self.subTest(size=size):
                with self.assertRaises(ProjectBrainError) as failure:
                    journal_records_readonly(self.root)
                self.assertIn("journal is malformed", str(failure.exception))

        pending = self.transition_record(2)
        pending["state"] = "processing"
        pending["transitions"] = ["pending", "processing"]
        pending["reason"] = ""
        pending["size"] = MAX_RECORD_BYTES + 1
        self.write_journal(self.journal_payload([pending]))
        with self.assertRaises(ProjectBrainError) as failure:
            journal_records_readonly(self.root)
        self.assertIn("journal is malformed", str(failure.exception))


class JournalPrivateModeTests(JournalCase):
    def test_journal_refuses_a_non_private_directory_and_leaves_it_unchanged(
        self,
    ) -> None:
        private_root = self.root / PRIVATE_DIR
        private_root.mkdir()
        os.chmod(private_root, 0o755)
        _, item = self.make_item()

        result = journal_input(self.root, item)
        self.assertFalse(result.ok)
        self.assertIn("not private", result.reason)
        self.assertEqual(stat.S_IMODE(private_root.stat().st_mode), 0o755)
        self.assertFalse((self.root / PRIVATE_JOURNAL_FILE).exists())
        self.assertFalse((self.root / PRIVATE_JOURNAL_LOCK).exists())

        with self.assertRaises(ProjectBrainError) as failure:
            journal_records_readonly(self.root)
        self.assertIn("not private", str(failure.exception))
        self.assertEqual(stat.S_IMODE(private_root.stat().st_mode), 0o755)

    def test_journal_refuses_a_non_private_inbox_directory(self) -> None:
        self.private_dir(PRIVATE_DIR)
        inbox = self.root / Path(PRIVATE_JOURNAL_FILE).parent
        inbox.mkdir()
        os.chmod(inbox, 0o755)
        _, item = self.make_item()

        result = journal_input(self.root, item)
        self.assertFalse(result.ok)
        self.assertIn("not private", result.reason)
        self.assertEqual(stat.S_IMODE(inbox.stat().st_mode), 0o755)
        self.assertFalse((self.root / PRIVATE_JOURNAL_FILE).exists())
        self.assertFalse((self.root / PRIVATE_JOURNAL_LOCK).exists())

        with self.assertRaises(ProjectBrainError) as failure:
            journal_records_readonly(self.root)
        self.assertIn("not private", str(failure.exception))
        self.assertEqual(stat.S_IMODE(inbox.stat().st_mode), 0o755)

    def test_journal_file_and_lock_modes_are_enforced_on_read_and_write(
        self,
    ) -> None:
        _path, first, _staged = self.journal_pending(
            "knowledge/inbox/first.txt", "first\n"
        )
        journal = self.root / PRIVATE_JOURNAL_FILE
        lock = self.root / PRIVATE_JOURNAL_LOCK
        before = journal.read_bytes()

        os.chmod(journal, 0o644)
        with self.assertRaises(ProjectBrainError) as failure:
            journal_records_readonly(self.root)
        self.assertIn("not private", str(failure.exception))
        self.assertEqual(stat.S_IMODE(journal.stat().st_mode), 0o644)
        self.assertEqual(journal.read_bytes(), before)

        _, second = self.make_item("knowledge/inbox/second.txt", "second\n")
        blocked = journal_input(self.root, second)
        self.assertFalse(blocked.ok)
        self.assertIn("not private", blocked.reason)
        self.assertEqual(stat.S_IMODE(journal.stat().st_mode), 0o644)
        self.assertEqual(journal.read_bytes(), before)

        os.chmod(journal, 0o600)
        os.chmod(lock, 0o644)
        locked = journal_input(self.root, second)
        self.assertFalse(locked.ok)
        self.assertIn("journal lock is not private", locked.reason)
        self.assertEqual(stat.S_IMODE(lock.stat().st_mode), 0o644)
        self.assertEqual(journal.read_bytes(), before)

        os.chmod(lock, 0o600)
        records = journal_records(self.root)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].input_id, first.input_id)

    def test_journal_read_refuses_a_file_widened_during_the_read(self) -> None:
        _path, _item, _staged = self.journal_pending()
        journal = self.root / PRIVATE_JOURNAL_FILE
        before = journal.read_bytes()
        real_read_fd = ingestion._read_fd

        def widen_during_read(fd: int, max_bytes: int) -> bytes:
            data = real_read_fd(fd, max_bytes)
            if _stack_contains("_read_journal"):
                os.chmod(journal, 0o644)
            return data

        with (
            patch(
                "projectbrain.ingestion._read_fd", side_effect=widen_during_read
            ),
            self.assertRaises(ProjectBrainError) as failure,
        ):
            journal_records_readonly(self.root)
        self.assertIn("not private", str(failure.exception))
        self.assertEqual(stat.S_IMODE(journal.stat().st_mode), 0o644)
        self.assertEqual(journal.read_bytes(), before)


class ReadOnlyReaderTests(JournalCase):
    """The reader checks the worktree root the way the writer does."""

    def test_reader_refuses_a_path_that_is_not_the_worktree_root(self) -> None:
        inside = self.root / "knowledge"
        inside.mkdir(exist_ok=True)
        with self.assertRaises(ProjectBrainError) as failure:
            journal_records_readonly(inside)
        self.assertIn("worktree root", str(failure.exception))
        self.assertFalse((self.root / PRIVATE_DIR).exists())

    def test_reader_refuses_a_path_outside_a_git_worktree(self) -> None:
        outside = self.base / "outside"
        outside.mkdir()
        with self.assertRaises(ProjectBrainError) as failure:
            journal_records_readonly(outside)
        self.assertIn("not a Git worktree", str(failure.exception))

    def test_reader_refuses_a_path_that_does_not_exist(self) -> None:
        with self.assertRaises(ProjectBrainError) as failure:
            journal_records_readonly(self.base / "missing")
        self.assertIn("unavailable", str(failure.exception))
        self.assertFalse((self.root / PRIVATE_DIR).exists())

    def test_reader_reports_an_absent_journal_without_creating_state(
        self,
    ) -> None:
        self.assertEqual(journal_records_readonly(self.root), ())
        self.assertFalse((self.root / PRIVATE_DIR).exists())
        self.assertFalse((self.root / PRIVATE_JOURNAL_FILE).exists())


class GlobalLintTests(JournalCase):
    """Acknowledgment runs the global structural lint, not a scoped one."""

    def test_an_unrelated_malformed_receipt_blocks_acknowledgment(self) -> None:
        _path, item, _staged = self.journal_processing()
        self.write(
            "knowledge/inbox/capture-not-a-uuid.md",
            "---\nid: capture-not-a-uuid\ntitle: Broken receipt\n"
            "type: capture\nstatus: pending\n---\n\nBody.\n",
        )
        blocked = acknowledge_input(
            self.root, item.input_id, item.digest,
            review=ReviewEvidence(True, True, True, True, True),
        )
        self.assertFalse(blocked.ok)
        self.assertIn("structural lint failed", blocked.reason)
        self.assertEqual(
            self.record(item.input_id, item.digest).state, "processing"
        )
        self.assert_content_free(blocked)


if __name__ == "__main__":
    unittest.main()

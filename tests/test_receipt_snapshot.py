"""Synthetic tests for the approved receipt snapshot primitive.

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
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from projectbrain import approved_snapshot, ingestion, receipt_snapshot, repository
from projectbrain.ingestion import UniquenessEvidence
from projectbrain.receipt_snapshot import (
    MAX_INBOX_DEPTH,
    MAX_RECEIPT_BYTES,
    ApprovedReceipt,
    capture_approved_receipt,
)
from projectbrain.repository import Config, capture, initialize

RECEIPT_ID = "capture-deadbeef-0000-4000-8000-000000000000"
OTHER_RECEIPT_ID = "capture-deadbeef-0000-4000-8000-000000000001"
BODY = "Approved summary body.\n"


def receipt_text(
    receipt_id: str = RECEIPT_ID, status: str = "pending", kind: str = "capture"
) -> str:
    return (
        "---\n"
        f"id: {receipt_id}\n"
        'title: "Reviewed receipt"\n'
        f"type: {kind}\n"
        f"status: {status}\n"
        "---\n\n"
        f"{BODY}"
    )


def descriptor_count() -> int:
    try:
        return len(os.listdir("/proc/self/fd"))
    except OSError:
        return -1


class ReceiptCase(unittest.TestCase):
    def setUp(self) -> None:
        self.base = Path(tempfile.mkdtemp(prefix="pb-receipt-snapshot-"))
        self.addCleanup(shutil.rmtree, self.base, ignore_errors=True)
        self.root = self.base / "repo"
        self.root.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        initialize(self.root, Config())
        self.inbox = self.root / "knowledge" / "inbox"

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
        self,
        relative: str,
        receipt_id: str = RECEIPT_ID,
        data: bytes | None = None,
        uniqueness: UniquenessEvidence | None = None,
    ) -> ApprovedReceipt:
        if data is None:
            data = (self.root / relative).read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        if uniqueness is None:
            uniqueness = UniquenessEvidence(receipt_id, 1, digest, True)
        return ApprovedReceipt(
            relative, receipt_id, digest, len(data), uniqueness
        )

    def capture_receipt(self, approval: ApprovedReceipt, **kwargs: object):
        return capture_approved_receipt(self.root, approval, **kwargs)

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


class ApprovalTests(ReceiptCase):
    def test_capture_requires_an_explicit_approval(self) -> None:
        self.write(f"knowledge/inbox/{RECEIPT_ID}.md", receipt_text())
        with patch(
            "projectbrain.approved_snapshot._read_approved",
            side_effect=AssertionError("the repository was opened"),
        ):
            for value in (None, "approved", {"path": "knowledge/inbox"}, 42):
                with self.subTest(value=value), self.assertRaises(TypeError):
                    capture_approved_receipt(self.root, value)

    def test_invalid_approval_values_are_refused(self) -> None:
        relative = f"knowledge/inbox/{RECEIPT_ID}.md"
        self.write(relative, receipt_text())
        data = (self.root / relative).read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        evidence = UniquenessEvidence(RECEIPT_ID, 1, digest, True)
        cases = (
            (ApprovedReceipt(relative, "not-a-receipt-id", digest, len(data), evidence),
             "the approved receipt id is invalid"),
            (ApprovedReceipt(relative, RECEIPT_ID, "not-a-digest", len(data), evidence),
             "the approved digest is invalid"),
            (ApprovedReceipt(relative, RECEIPT_ID, digest, -1, evidence),
             "the approved size is invalid"),
            (ApprovedReceipt(relative, RECEIPT_ID, digest, True, evidence),
             "the approved size is invalid"),
            (ApprovedReceipt(relative, RECEIPT_ID, digest, 10 ** 9, evidence),
             "the approved receipt exceeds the size limit"),
        )
        for approval, reason in cases:
            with self.subTest(approval=approval):
                outcome = self.capture_receipt(approval)
                self.assertFalse(outcome.sealed)
                self.assertEqual(outcome.reason, reason)
                self.assertIsNone(outcome.snapshot)
                self.assertIsNone(outcome.digest)

    def test_an_invalid_size_limit_is_refused(self) -> None:
        relative = f"knowledge/inbox/{RECEIPT_ID}.md"
        self.write(relative, receipt_text())
        approval = self.approve(relative)
        outcome = self.capture_receipt(approval, max_bytes=-1)
        self.assertFalse(outcome.sealed)
        self.assertEqual(outcome.reason, "the size limit is invalid")
        self.assertIsNone(outcome.snapshot)

    def test_malformed_roots_are_refused_without_leaking(self) -> None:
        relative = f"knowledge/inbox/{RECEIPT_ID}.md"
        self.write(relative, receipt_text())
        approval = self.approve(relative)
        for root in (None, 42, b"/tmp", self.root / "a\0b", self.root / "a\ud800b"):
            with self.subTest(root=root):
                outcome = capture_approved_receipt(
                    root,  # type: ignore[arg-type]
                    approval,
                )
                self.assertFalse(outcome.sealed)
                self.assertTrue(outcome.blocked)
                self.assertIsNone(outcome.snapshot)
                self.assertEqual(outcome.reason, "the repository root is invalid")
                self.assertNotIn("\0", outcome.reason)


class CaptureTests(ReceiptCase):
    def test_capture_returns_a_sealed_snapshot_of_the_approved_bytes(self) -> None:
        relative = f"knowledge/inbox/{RECEIPT_ID}.md"
        self.write(relative, receipt_text())
        approval = self.approve(relative)
        outcome = self.capture_receipt(approval)
        self.assertTrue(outcome.sealed)
        self.assertEqual(outcome.status, "sealed")
        self.assertEqual(outcome.receipt_id, RECEIPT_ID)
        self.assertEqual(outcome.digest, approval.digest)
        self.assertEqual(outcome.size, approval.size)
        self.assertEqual(outcome.reason, "")
        self.assertIsNotNone(outcome.snapshot)
        assert outcome.snapshot is not None
        self.assertTrue(outcome.snapshot.sealed)
        self.assertEqual(outcome.snapshot.read(), receipt_text().encode("utf-8"))
        outcome.snapshot.close()

    def test_the_snapshot_keeps_the_approved_bytes_after_the_source_changes(
        self,
    ) -> None:
        relative = f"knowledge/inbox/{RECEIPT_ID}.md"
        self.write(relative, receipt_text())
        approval = self.approve(relative)
        outcome = self.capture_receipt(approval)
        assert outcome.snapshot is not None
        self.write(relative, receipt_text(status="processed"))
        self.assertEqual(outcome.snapshot.read(), receipt_text().encode("utf-8"))
        self.assertEqual(outcome.digest, approval.digest)
        outcome.snapshot.close()

    def test_a_receipt_from_the_capture_flow_is_sealed(self) -> None:
        receipt = capture(self.root, "Approved summary", [])
        relative = receipt.relative_to(self.root).as_posix()
        data = receipt.read_bytes()
        receipt_id = next(
            line.split(": ", 1)[1] for line in receipt.read_text(
                encoding="utf-8"
            ).splitlines()
            if line.startswith("id: ")
        )
        digest = hashlib.sha256(data).hexdigest()
        approval = ApprovedReceipt(
            relative, receipt_id, digest, len(data),
            UniquenessEvidence(receipt_id, 1, digest, True),
        )
        outcome = self.capture_receipt(approval)
        self.assertTrue(outcome.sealed)
        self.assertEqual(outcome.receipt_id, receipt_id)
        assert outcome.snapshot is not None
        self.assertEqual(outcome.snapshot.read(), data)
        outcome.snapshot.close()

    def test_a_receipt_outside_the_name_convention_is_classified_by_content(
        self,
    ) -> None:
        relative = "knowledge/inbox/reviewed-note.md"
        self.write(relative, receipt_text())
        approval = self.approve(relative)
        outcome = self.capture_receipt(approval)
        self.assertTrue(outcome.sealed)
        self.assertEqual(outcome.receipt_id, RECEIPT_ID)
        assert outcome.snapshot is not None
        outcome.snapshot.close()

    def test_the_manifest_carries_no_content(self) -> None:
        relative = f"knowledge/inbox/{RECEIPT_ID}.md"
        self.write(relative, receipt_text())
        outcome = self.capture_receipt(self.approve(relative))
        assert outcome.snapshot is not None
        manifest = outcome.manifest()
        self.assertEqual(manifest["status"], "sealed")
        self.assertTrue(manifest["sealed"])
        self.assertNotIn("Approved summary body", str(manifest))
        outcome.snapshot.close()

    def test_a_refused_capture_reports_no_content(self) -> None:
        relative = f"knowledge/inbox/{RECEIPT_ID}.md"
        self.write(relative, receipt_text())
        approval = ApprovedReceipt(
            relative, RECEIPT_ID, "0" * 64, len(BODY) + 1,
            UniquenessEvidence(RECEIPT_ID, 1, "0" * 64, True),
        )
        outcome = self.capture_receipt(approval)
        self.assertFalse(outcome.sealed)
        self.assertIsNone(outcome.snapshot)
        self.assertIsNone(outcome.digest)
        self.assertNotIn("Approved summary body", str(outcome.manifest()))


class IdentityTests(ReceiptCase):
    def test_a_changed_digest_is_refused(self) -> None:
        relative = f"knowledge/inbox/{RECEIPT_ID}.md"
        self.write(relative, receipt_text())
        approval = self.approve(relative)
        changed = ApprovedReceipt(
            relative, RECEIPT_ID, "0" * 64, approval.size,
            UniquenessEvidence(RECEIPT_ID, 1, "0" * 64, True),
        )
        outcome = self.capture_receipt(changed)
        self.assertFalse(outcome.sealed)
        self.assertEqual(
            outcome.reason,
            "the approved receipt no longer matches the approved digest",
        )
        self.assertIsNone(outcome.snapshot)

    def test_a_changed_size_is_refused(self) -> None:
        relative = f"knowledge/inbox/{RECEIPT_ID}.md"
        self.write(relative, receipt_text())
        approval = self.approve(relative)
        resized = ApprovedReceipt(
            relative, RECEIPT_ID, approval.digest, approval.size + 1,
            UniquenessEvidence(RECEIPT_ID, 1, approval.digest, True),
        )
        outcome = self.capture_receipt(resized)
        self.assertFalse(outcome.sealed)
        self.assertEqual(
            outcome.reason,
            "the approved receipt no longer matches the approved size",
        )
        self.assertIsNone(outcome.snapshot)

    def test_an_unexpected_receipt_id_is_refused(self) -> None:
        relative = f"knowledge/inbox/{RECEIPT_ID}.md"
        self.write(relative, receipt_text())
        approval = self.approve(relative, receipt_id=OTHER_RECEIPT_ID)
        outcome = self.capture_receipt(approval)
        self.assertFalse(outcome.sealed)
        self.assertEqual(
            outcome.reason,
            "the approved receipt id does not match the captured receipt",
        )
        self.assertIsNone(outcome.snapshot)

    def test_a_processed_receipt_is_refused(self) -> None:
        relative = f"knowledge/inbox/{RECEIPT_ID}.md"
        self.write(relative, receipt_text(status="processed"))
        approval = self.approve(relative)
        outcome = self.capture_receipt(approval)
        self.assertFalse(outcome.sealed)
        self.assertEqual(outcome.reason, "the approved receipt is not pending")
        self.assertIsNone(outcome.snapshot)

    def test_a_receipt_name_that_points_at_another_identity_is_refused(self) -> None:
        relative = f"knowledge/inbox/{OTHER_RECEIPT_ID}.md"
        self.write(relative, receipt_text(RECEIPT_ID))
        approval = self.approve(relative)
        outcome = self.capture_receipt(approval)
        self.assertFalse(outcome.sealed)
        self.assertEqual(
            outcome.reason,
            "the approved receipt name does not match the approved receipt id",
        )
        self.assertIsNone(outcome.snapshot)


class ClassificationTests(ReceiptCase):
    def test_a_raw_drop_with_a_receipt_name_is_refused(self) -> None:
        relative = f"knowledge/inbox/{RECEIPT_ID}.md"
        self.write(relative, "Raw drop without any frontmatter.\n")
        approval = self.approve(relative)
        outcome = self.capture_receipt(approval)
        self.assertFalse(outcome.sealed)
        self.assertEqual(outcome.reason, "malformed receipt metadata")
        self.assertIsNone(outcome.snapshot)

    def test_a_raw_drop_without_receipt_metadata_is_refused(self) -> None:
        relative = "knowledge/inbox/notes.md"
        self.write(relative, "# Notes\n\nPlain text.\n")
        approval = self.approve(relative)
        outcome = self.capture_receipt(approval)
        self.assertFalse(outcome.sealed)
        self.assertEqual(outcome.reason, "the approved receipt is not a receipt")
        self.assertIsNone(outcome.snapshot)

    def test_a_receipt_with_the_wrong_type_is_refused(self) -> None:
        relative = f"knowledge/inbox/{RECEIPT_ID}.md"
        self.write(relative, receipt_text(kind="decision"))
        approval = self.approve(relative)
        outcome = self.capture_receipt(approval)
        self.assertFalse(outcome.sealed)
        self.assertEqual(outcome.reason, "invalid receipt type")
        self.assertIsNone(outcome.snapshot)

    def test_a_receipt_with_an_invalid_status_is_refused(self) -> None:
        relative = f"knowledge/inbox/{RECEIPT_ID}.md"
        self.write(
            relative,
            "---\n"
            f"id: {RECEIPT_ID}\n"
            'title: "Reviewed receipt"\n'
            "type: capture\n"
            "status: archived\n"
            "---\n\n"
            f"{BODY}",
        )
        approval = self.approve(relative)
        outcome = self.capture_receipt(approval)
        self.assertFalse(outcome.sealed)
        self.assertEqual(outcome.reason, "invalid receipt status")
        self.assertIsNone(outcome.snapshot)

    def test_a_receipt_without_metadata_is_refused(self) -> None:
        relative = f"knowledge/inbox/{RECEIPT_ID}.md"
        self.write(
            relative,
            "---\n"
            'title: "Reviewed receipt"\n'
            "type: capture\n"
            "status: pending\n"
            "---\n\n"
            f"{BODY}",
        )
        approval = self.approve(relative)
        outcome = self.capture_receipt(approval)
        self.assertFalse(outcome.sealed)
        self.assertEqual(outcome.reason, "missing receipt metadata")
        self.assertIsNone(outcome.snapshot)

    def test_binary_content_is_refused(self) -> None:
        relative = f"knowledge/inbox/{RECEIPT_ID}.md"
        data = receipt_text().encode("utf-8") + b"\x00trailer"
        self.write_bytes(relative, data)
        approval = self.approve(relative, data=data)
        outcome = self.capture_receipt(approval)
        self.assertFalse(outcome.sealed)
        self.assertEqual(outcome.reason, "binary input")
        self.assertIsNone(outcome.snapshot)


class PathPolicyTests(ReceiptCase):
    def test_paths_outside_the_inbox_are_refused(self) -> None:
        outside = self.base / "outside.md"
        outside.write_text("OUTSIDE-SENTINEL\n", encoding="utf-8")
        self.write("knowledge/other/note.md", receipt_text())
        self.write("docs/note.md", receipt_text())
        for relative in (
            "knowledge/other/note.md",
            "docs/note.md",
            "knowledge/inbox",
            "knowledge/inbox/nested/../../other/note.md",
            "../outside.md",
            "/etc/hosts",
            "knowledge/inbox//note.md",
            "./knowledge/inbox/note.md",
            "knowledge/inbox/./note.md",
            "knowledge\\inbox\\note.md",
            " knowledge/inbox/note.md",
            "",
        ):
            with self.subTest(relative=relative):
                approval = ApprovedReceipt(
                    relative, RECEIPT_ID, "0" * 64, 1,
                    UniquenessEvidence(RECEIPT_ID, 1, "0" * 64, True),
                )
                with patch(
                    "projectbrain.approved_snapshot._read_approved",
                    side_effect=AssertionError("the repository was opened"),
                ):
                    outcome = self.capture_receipt(approval)
                self.assertFalse(outcome.sealed)
                self.assertIsNone(outcome.snapshot)
                self.assertTrue(outcome.reason)
                self.assertNotIn("OUTSIDE-SENTINEL", outcome.reason)

    def test_private_and_excluded_paths_are_refused(self) -> None:
        for relative in (
            ".projectbrain-private/inbox/note.md",
            "knowledge/inbox/node_modules/note.md",
            "knowledge/inbox/secrets/note.md",
            "knowledge/inbox/credentials.md",
            "knowledge/inbox/id_rsa.md",
            "knowledge/inbox/.projectbrain-curation-abc/note.md",
        ):
            with self.subTest(relative=relative):
                approval = ApprovedReceipt(
                    relative, RECEIPT_ID, "0" * 64, 1,
                    UniquenessEvidence(RECEIPT_ID, 1, "0" * 64, True),
                )
                outcome = self.capture_receipt(approval)
                self.assertFalse(outcome.sealed)
                self.assertIsNone(outcome.snapshot)
                self.assertEqual(outcome.reason, "the approved path is excluded")

    def test_the_manifest_prefix_exclusion_is_case_folded(self) -> None:
        for relative in (
            "knowledge/inbox/.PROJECTBRAIN-CURATION-abc/note.md",
            "knowledge/inbox/.ProjectBrain-Curation-abc/note.md",
            "knowledge/.PROJECTBRAIN-CURATION-abc/inbox/note.md",
        ):
            with self.subTest(relative=relative):
                approval = ApprovedReceipt(
                    relative, RECEIPT_ID, "0" * 64, 1,
                    UniquenessEvidence(RECEIPT_ID, 1, "0" * 64, True),
                )
                names, spy = self.opened_names()
                with spy:
                    outcome = self.capture_receipt(approval)
                self.assertFalse(outcome.sealed)
                self.assertIsNone(outcome.snapshot)
                self.assertEqual(outcome.reason, "the approved path is excluded")
                self.assertEqual(names, [])

    def test_excluded_directories_are_refused_case_insensitively(self) -> None:
        for relative in (
            "knowledge/inbox/NODE_MODULES/note.md",
            "knowledge/inbox/Node_Modules/note.md",
            "knowledge/inbox/Public/note.md",
            "knowledge/inbox/Third_Party/note.md",
            "knowledge/inbox/Secrets/note.md",
            "knowledge/inbox/OUT/note.md",
        ):
            with self.subTest(relative=relative):
                approval = ApprovedReceipt(
                    relative, RECEIPT_ID, "0" * 64, 1,
                    UniquenessEvidence(RECEIPT_ID, 1, "0" * 64, True),
                )
                outcome = self.capture_receipt(approval)
                self.assertFalse(outcome.sealed)
                self.assertIsNone(outcome.snapshot)
                self.assertEqual(outcome.reason, "the approved path is excluded")

    def test_unknown_file_types_are_refused(self) -> None:
        relative = "knowledge/inbox/note.txt"
        self.write(relative, receipt_text())
        approval = self.approve(relative)
        outcome = self.capture_receipt(approval)
        self.assertFalse(outcome.sealed)
        self.assertEqual(outcome.reason, "the approved receipt type is unknown")
        self.assertIsNone(outcome.snapshot)

    def test_the_configured_inbox_is_used_when_no_inbox_path_is_given(self) -> None:
        self.write("docs/inbox/note.md", receipt_text())
        approval = self.approve("docs/inbox/note.md")
        default = self.capture_receipt(approval)
        self.assertFalse(default.sealed)
        self.assertEqual(
            default.reason, "the approved path is outside the configured inbox"
        )
        configured = self.capture_receipt(approval, inbox_path="docs/inbox")
        self.assertTrue(configured.sealed)
        assert configured.snapshot is not None
        configured.snapshot.close()

    def test_an_invalid_inbox_path_is_refused(self) -> None:
        relative = f"knowledge/inbox/{RECEIPT_ID}.md"
        self.write(relative, receipt_text())
        approval = self.approve(relative)
        outcome = self.capture_receipt(approval, inbox_path="knowledge")
        self.assertFalse(outcome.sealed)
        self.assertEqual(outcome.reason, "the inbox path is invalid")
        self.assertIsNone(outcome.snapshot)

    def test_a_missing_receipt_is_refused(self) -> None:
        relative = f"knowledge/inbox/{RECEIPT_ID}.md"
        approval = ApprovedReceipt(
            relative, RECEIPT_ID, "0" * 64, 1,
            UniquenessEvidence(RECEIPT_ID, 1, "0" * 64, True),
        )
        outcome = self.capture_receipt(approval)
        self.assertFalse(outcome.sealed)
        self.assertEqual(outcome.reason, "the approved file is missing")
        self.assertIsNone(outcome.snapshot)


class SymlinkTests(ReceiptCase):
    def test_a_symlinked_final_component_is_refused(self) -> None:
        outside = self.base / "outside.md"
        outside.write_text("OUTSIDE-SENTINEL\n", encoding="utf-8")
        relative = f"knowledge/inbox/{RECEIPT_ID}.md"
        (self.inbox / f"{RECEIPT_ID}.md").symlink_to(outside)
        approval = ApprovedReceipt(
            relative, RECEIPT_ID, "0" * 64, 1,
            UniquenessEvidence(RECEIPT_ID, 1, "0" * 64, True),
        )
        outcome = self.capture_receipt(approval)
        self.assertFalse(outcome.sealed)
        self.assertEqual(outcome.reason, "the approved file is a symlink")
        self.assertNotIn("OUTSIDE-SENTINEL", outcome.reason)

    def test_a_symlinked_parent_component_is_refused(self) -> None:
        outside = self.base / "outside"
        outside.mkdir()
        (outside / f"{RECEIPT_ID}.md").write_text(
            "OUTSIDE-PARENT-SENTINEL\n", encoding="utf-8"
        )
        (self.inbox / "linked").symlink_to(outside, target_is_directory=True)
        relative = f"knowledge/inbox/linked/{RECEIPT_ID}.md"
        approval = ApprovedReceipt(
            relative, RECEIPT_ID, "0" * 64, 1,
            UniquenessEvidence(RECEIPT_ID, 1, "0" * 64, True),
        )
        outcome = self.capture_receipt(approval)
        self.assertFalse(outcome.sealed)
        self.assertEqual(outcome.reason, "the approved path contains a symlink")
        self.assertNotIn("OUTSIDE-PARENT-SENTINEL", outcome.reason)

    def test_a_fifo_is_refused_without_blocking(self) -> None:
        relative = f"knowledge/inbox/{RECEIPT_ID}.md"
        os.mkfifo(self.inbox / f"{RECEIPT_ID}.md")
        approval = ApprovedReceipt(
            relative, RECEIPT_ID, "0" * 64, 1,
            UniquenessEvidence(RECEIPT_ID, 1, "0" * 64, True),
        )
        outcome = self.capture_receipt(approval)
        self.assertFalse(outcome.sealed)
        self.assertEqual(outcome.reason, "the approved file is not a regular file")
        self.assertIsNone(outcome.snapshot)


class DifferentialClassificationTests(ReceiptCase):
    """The snapshot and the inbox scan describe the same bytes the same way."""

    CASES = (
        (f"{RECEIPT_ID}.md", receipt_text(), "receipt", "pending", ""),
        (
            f"{RECEIPT_ID}.md",
            receipt_text(status="processed"),
            "receipt",
            "processed",
            "",
        ),
        (
            f"{RECEIPT_ID}.md",
            "Raw drop without frontmatter.\n",
            "receipt",
            "blocked",
            "malformed receipt metadata",
        ),
        ("note.md", receipt_text(), "receipt", "pending", ""),
        (
            "note.md",
            receipt_text(kind="decision"),
            "raw",
            "pending",
            "",
        ),
        ("note.md", "# Notes\n\nPlain text.\n", "raw", "pending", ""),
        ("note.md", b"note\x00binary", "raw", "blocked", "binary input"),
        ("note.md", b"\xff\xfe\x00", "raw", "blocked", "unsupported encoding"),
    )

    def clear_inbox(self) -> None:
        for name in (f"{RECEIPT_ID}.md", "note.md"):
            target = self.inbox / name
            if target.exists():
                target.unlink()

    def test_the_snapshot_and_the_scan_agree_on_every_case(self) -> None:
        for name, payload, kind, status, reason in self.CASES:
            with self.subTest(name=name, payload=payload[:24]):
                self.clear_inbox()
                relative = f"knowledge/inbox/{name}"
                data = (
                    payload.encode("utf-8") if isinstance(payload, str) else payload
                )
                self.write_bytes(relative, data)
                scan = ingestion.classify_inbox(self.root, Config())
                record = next(
                    item for item in scan.inputs if item.path == relative
                )
                self.assertEqual(record.kind, kind)
                self.assertEqual(record.status, status)
                self.assertEqual(record.reason, reason)
                outcome = self.capture_receipt(self.approve(relative, data=data))
                if kind == "receipt" and status == "pending":
                    self.assertTrue(outcome.sealed)
                    assert outcome.snapshot is not None
                    self.assertEqual(outcome.snapshot.read(), data)
                    outcome.snapshot.close()
                    continue
                self.assertFalse(outcome.sealed)
                self.assertIsNone(outcome.snapshot)
                if reason:
                    self.assertEqual(outcome.reason, reason)
                elif status == "processed":
                    self.assertEqual(
                        outcome.reason, "the approved receipt is not pending"
                    )
                else:
                    self.assertEqual(
                        outcome.reason, "the approved receipt is not a receipt"
                    )


class SizeLimitTests(ReceiptCase):
    def test_the_caller_cannot_raise_the_size_limit(self) -> None:
        relative = f"knowledge/inbox/{RECEIPT_ID}.md"
        data = receipt_text().encode("utf-8") + b"x" * MAX_RECEIPT_BYTES
        self.write_bytes(relative, data)
        approval = self.approve(relative, data=data)
        outcome = self.capture_receipt(approval, max_bytes=len(data) * 2)
        self.assertFalse(outcome.sealed)
        self.assertEqual(
            outcome.reason, "the approved receipt exceeds the size limit"
        )
        self.assertIsNone(outcome.snapshot)

    def test_the_default_limit_is_the_hard_limit(self) -> None:
        relative = f"knowledge/inbox/{RECEIPT_ID}.md"
        data = receipt_text().encode("utf-8") + b"x" * MAX_RECEIPT_BYTES
        self.write_bytes(relative, data)
        outcome = self.capture_receipt(self.approve(relative, data=data))
        self.assertFalse(outcome.sealed)
        self.assertEqual(
            outcome.reason, "the approved receipt exceeds the size limit"
        )

    def test_a_receipt_at_the_hard_limit_is_sealed(self) -> None:
        relative = f"knowledge/inbox/{RECEIPT_ID}.md"
        body = receipt_text().encode("utf-8")
        data = body + b"x" * (MAX_RECEIPT_BYTES - len(body))
        self.assertEqual(len(data), MAX_RECEIPT_BYTES)
        self.write_bytes(relative, data)
        outcome = self.capture_receipt(self.approve(relative, data=data))
        self.assertTrue(outcome.sealed)
        assert outcome.snapshot is not None
        self.assertEqual(len(outcome.snapshot.read()), MAX_RECEIPT_BYTES)
        outcome.snapshot.close()


class DepthLimitTests(ReceiptCase):
    def test_a_path_deeper_than_the_inbox_scan_is_refused(self) -> None:
        deep = "/".join(f"d{index}" for index in range(MAX_INBOX_DEPTH))
        relative = f"knowledge/inbox/{deep}/{RECEIPT_ID}.md"
        self.write(relative, receipt_text())
        approval = self.approve(relative)
        names, spy = self.opened_names()
        with spy:
            outcome = self.capture_receipt(approval)
        self.assertFalse(outcome.sealed)
        self.assertEqual(
            outcome.reason, "the approved path exceeds the inbox depth limit"
        )
        self.assertIsNone(outcome.snapshot)
        # The refusal happens before the traversal opens anything.
        self.assertEqual(names, [])

    def test_a_path_at_the_inbox_depth_limit_is_sealed(self) -> None:
        deep = "/".join(f"d{index}" for index in range(MAX_INBOX_DEPTH - 1))
        relative = f"knowledge/inbox/{deep}/{RECEIPT_ID}.md"
        self.write(relative, receipt_text())
        outcome = self.capture_receipt(self.approve(relative))
        self.assertTrue(outcome.sealed)
        assert outcome.snapshot is not None
        outcome.snapshot.close()


class UniquenessTests(ReceiptCase):
    """The capture never reports a receipt as eligible on its own."""

    def test_a_capture_without_uniqueness_evidence_is_refused(self) -> None:
        relative = f"knowledge/inbox/{RECEIPT_ID}.md"
        self.write(relative, receipt_text())
        data = (self.root / relative).read_bytes()
        approval = ApprovedReceipt(
            relative, RECEIPT_ID, hashlib.sha256(data).hexdigest(), len(data),
            None,  # type: ignore[arg-type]
        )
        outcome = self.capture_receipt(approval)
        self.assertFalse(outcome.sealed)
        self.assertEqual(outcome.reason, "the uniqueness evidence is missing")
        self.assertIsNone(outcome.snapshot)

    def test_a_duplicate_receipt_id_is_refused(self) -> None:
        relative = f"knowledge/inbox/{RECEIPT_ID}.md"
        self.write(relative, receipt_text())
        # A second inbox entry carries the same receipt identity, so the
        # host evidence reports two occurrences.
        evidence = UniquenessEvidence(RECEIPT_ID, 2, None, True)
        outcome = self.capture_receipt(self.approve(relative, uniqueness=evidence))
        self.assertFalse(outcome.sealed)
        self.assertEqual(
            outcome.reason, "the approved receipt id is not unique in the inbox"
        )
        self.assertIsNone(outcome.snapshot)

    def test_evidence_for_another_receipt_id_is_refused(self) -> None:
        relative = f"knowledge/inbox/{RECEIPT_ID}.md"
        self.write(relative, receipt_text())
        evidence = UniquenessEvidence(OTHER_RECEIPT_ID, 1, None, True)
        outcome = self.capture_receipt(self.approve(relative, uniqueness=evidence))
        self.assertFalse(outcome.sealed)
        self.assertEqual(
            outcome.reason, "the uniqueness evidence names another receipt id"
        )
        self.assertIsNone(outcome.snapshot)

    def test_incomplete_evidence_is_refused(self) -> None:
        relative = f"knowledge/inbox/{RECEIPT_ID}.md"
        self.write(relative, receipt_text())
        data = (self.root / relative).read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        evidence = UniquenessEvidence(RECEIPT_ID, 1, digest, False)
        outcome = self.capture_receipt(self.approve(relative, uniqueness=evidence))
        self.assertFalse(outcome.sealed)
        self.assertEqual(outcome.reason, "the uniqueness evidence is incomplete")
        self.assertIsNone(outcome.snapshot)

    def test_evidence_without_an_occurrence_is_refused(self) -> None:
        relative = f"knowledge/inbox/{RECEIPT_ID}.md"
        self.write(relative, receipt_text())
        evidence = UniquenessEvidence(RECEIPT_ID, 0, None, True)
        outcome = self.capture_receipt(self.approve(relative, uniqueness=evidence))
        self.assertFalse(outcome.sealed)
        self.assertEqual(
            outcome.reason, "the approved receipt id was not observed in the inbox"
        )
        self.assertIsNone(outcome.snapshot)

    def test_evidence_for_another_version_is_refused(self) -> None:
        relative = f"knowledge/inbox/{RECEIPT_ID}.md"
        self.write(relative, receipt_text())
        evidence = UniquenessEvidence(RECEIPT_ID, 1, "0" * 64, True)
        outcome = self.capture_receipt(self.approve(relative, uniqueness=evidence))
        self.assertFalse(outcome.sealed)
        self.assertEqual(
            outcome.reason, "the uniqueness evidence does not match the approved digest"
        )
        self.assertIsNone(outcome.snapshot)

    def test_a_duplicate_in_the_inbox_never_becomes_dispatch_ready(self) -> None:
        relative = f"knowledge/inbox/{RECEIPT_ID}.md"
        self.write(relative, receipt_text())
        # A second entry copies the receipt identity after the host scan.
        self.write(
            f"knowledge/inbox/other/{RECEIPT_ID}.md", receipt_text()
        )
        # The evidence is stale: it still reports a single occurrence.
        outcome = self.capture_receipt(self.approve(relative))
        self.assertTrue(outcome.sealed)
        assert outcome.snapshot is not None
        outcome.snapshot.close()
        self.assertFalse(outcome.dispatch_ready)
        self.assertFalse(outcome.manifest()["dispatch_ready"])

    def test_the_capture_never_scans_the_inbox_for_duplicates(self) -> None:
        relative = f"knowledge/inbox/{RECEIPT_ID}.md"
        self.write(relative, receipt_text())
        self.write(f"knowledge/inbox/other/{RECEIPT_ID}.md", receipt_text())
        names, spy = self.opened_names()
        with spy, patch(
            "projectbrain.ingestion.classify_inbox",
            side_effect=AssertionError("the inbox was scanned"),
        ), patch(
            "projectbrain.ingestion.receipt_uniqueness",
            side_effect=AssertionError("the inbox was scanned"),
        ):
            outcome = self.capture_receipt(self.approve(relative))
        self.assertTrue(outcome.sealed)
        assert outcome.snapshot is not None
        outcome.snapshot.close()
        # Only the approved path was opened; the duplicate was never read.
        self.assertEqual(names, ["knowledge", "inbox", f"{RECEIPT_ID}.md"])

    def test_the_host_can_derive_the_evidence_from_one_scan(self) -> None:
        relative = f"knowledge/inbox/{RECEIPT_ID}.md"
        self.write(relative, receipt_text())
        scan = ingestion.classify_inbox(self.root, Config())
        self.assertTrue(scan.complete)
        evidence = ingestion.receipt_uniqueness(scan, RECEIPT_ID)
        self.assertEqual(evidence.occurrences, 1)
        self.assertTrue(evidence.complete)
        outcome = self.capture_receipt(self.approve(relative, uniqueness=evidence))
        self.assertTrue(outcome.sealed)
        assert outcome.snapshot is not None
        outcome.snapshot.close()

    def test_the_host_evidence_reports_a_duplicate(self) -> None:
        relative = f"knowledge/inbox/{RECEIPT_ID}.md"
        self.write(relative, receipt_text())
        self.write(f"knowledge/inbox/other/{RECEIPT_ID}.md", receipt_text())
        scan = ingestion.classify_inbox(self.root, Config())
        evidence = ingestion.receipt_uniqueness(scan, RECEIPT_ID)
        self.assertEqual(evidence.occurrences, 2)
        self.assertIsNone(evidence.digest)
        outcome = self.capture_receipt(self.approve(relative, uniqueness=evidence))
        self.assertFalse(outcome.sealed)
        self.assertEqual(
            outcome.reason, "the approved receipt id is not unique in the inbox"
        )


class SealedResultTests(ReceiptCase):
    """A positive result is a statement about bytes, nothing more."""

    def test_a_sealed_result_carries_no_eligibility_signal(self) -> None:
        relative = f"knowledge/inbox/{RECEIPT_ID}.md"
        self.write(relative, receipt_text())
        outcome = self.capture_receipt(self.approve(relative))
        self.assertTrue(outcome.sealed)
        self.assertEqual(outcome.status, "sealed")
        self.assertFalse(outcome.dispatch_ready)
        manifest = outcome.manifest()
        self.assertEqual(manifest["status"], "sealed")
        self.assertFalse(manifest["dispatch_ready"])
        self.assertNotIn("eligible", manifest)
        signals = [
            name
            for name in dir(outcome)
            if "eligible" in name or "authoriz" in name
        ]
        self.assertEqual(signals, [])
        assert outcome.snapshot is not None
        outcome.snapshot.close()

    def test_fabricated_evidence_cannot_present_a_dispatch_ready_signal(
        self,
    ) -> None:
        relative = f"knowledge/inbox/{RECEIPT_ID}.md"
        self.write(relative, receipt_text())
        data = (self.root / relative).read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        # The evidence is fabricated: no scan ever produced it. It is
        # indistinguishable from a genuine attestation, so the capture may
        # seal the bytes and may report nothing else.
        evidence = UniquenessEvidence(RECEIPT_ID, 1, digest, True)
        outcome = self.capture_receipt(
            ApprovedReceipt(relative, RECEIPT_ID, digest, len(data), evidence)
        )
        self.assertTrue(outcome.sealed)
        self.assertFalse(outcome.dispatch_ready)
        self.assertFalse(outcome.manifest()["dispatch_ready"])
        assert outcome.snapshot is not None
        outcome.snapshot.close()

    def test_stale_evidence_cannot_present_an_eligible_signal(self) -> None:
        relative = f"knowledge/inbox/{RECEIPT_ID}.md"
        self.write(relative, receipt_text())
        scan = ingestion.classify_inbox(self.root, Config())
        evidence = ingestion.receipt_uniqueness(scan, RECEIPT_ID)
        self.assertTrue(evidence.complete)
        self.assertEqual(evidence.occurrences, 1)
        # A second entry reuses the receipt identity after the scan, so the
        # evidence is stale.
        self.write(f"knowledge/inbox/other/{RECEIPT_ID}.md", receipt_text())
        outcome = self.capture_receipt(self.approve(relative, uniqueness=evidence))
        self.assertTrue(outcome.sealed)
        self.assertFalse(outcome.dispatch_ready)
        self.assertFalse(outcome.manifest()["dispatch_ready"])
        self.assertNotIn("eligible", outcome.manifest())
        assert outcome.snapshot is not None
        outcome.snapshot.close()

    def test_no_outcome_status_is_ever_dispatch_ready(self) -> None:
        relative = f"knowledge/inbox/{RECEIPT_ID}.md"
        self.write(relative, receipt_text())
        blocked = self.capture_receipt(ApprovedReceipt(
            relative, RECEIPT_ID, "0" * 64, 1,
            UniquenessEvidence(RECEIPT_ID, 1, "0" * 64, True),
        ))
        self.assertTrue(blocked.blocked)
        self.assertFalse(blocked.dispatch_ready)
        self.assertFalse(blocked.manifest()["dispatch_ready"])

    def test_the_module_has_only_the_worker_snapshot_consumer(self) -> None:
        """Static tripwire for accidental consumers, not an isolation proof."""
        package = Path(receipt_snapshot.__file__).parent
        consumers = []
        for path in sorted(package.glob("*.py")):
            if path.name == "receipt_snapshot.py":
                continue
            source = path.read_text(encoding="utf-8")
            if "receipt_snapshot" in source or "capture_approved_receipt" in source:
                consumers.append(path.name)
        self.assertEqual(consumers, ["worker_snapshot.py"])


class ExclusionAsymmetryTests(ReceiptCase):
    """The capture refuses more than the inbox scan, and it fails closed."""

    def test_the_capture_refuses_a_path_the_scan_still_lists(self) -> None:
        relative = "knowledge/inbox/node_modules/note.md"
        self.write(relative, receipt_text())
        scan = ingestion.classify_inbox(self.root, Config())
        self.assertIn(relative, [item.path for item in scan.inputs])
        names, spy = self.opened_names()
        with spy:
            outcome = self.capture_receipt(self.approve(relative))
        self.assertFalse(outcome.sealed)
        self.assertEqual(outcome.reason, "the approved path is excluded")
        self.assertIsNone(outcome.snapshot)
        # The refused path is never opened.
        self.assertEqual(names, [])

    def test_the_capture_refuses_a_file_type_the_scan_accepts(self) -> None:
        relative = "knowledge/inbox/note.txt"
        self.write(relative, receipt_text())
        scan = ingestion.classify_inbox(self.root, Config())
        self.assertIn(relative, [item.path for item in scan.inputs])
        outcome = self.capture_receipt(self.approve(relative))
        self.assertFalse(outcome.sealed)
        self.assertEqual(outcome.reason, "the approved receipt type is unknown")
        self.assertIsNone(outcome.snapshot)


class RaceTests(ReceiptCase):
    def test_the_final_component_replaced_before_the_open_is_refused(self) -> None:
        relative = f"knowledge/inbox/{RECEIPT_ID}.md"
        target = self.write(relative, receipt_text())
        real_open_child = approved_snapshot._open_child
        swapped = {"done": False}

        def swap(parent_fd: int, name: str, flags: int) -> int:
            if name == f"{RECEIPT_ID}.md" and not swapped["done"]:
                swapped["done"] = True
                target.unlink()
                target.write_text(
                    "REPLACED-SENTINEL\n", encoding="utf-8"
                )
            return real_open_child(parent_fd, name, flags)

        approval = self.approve(relative)
        with patch(
            "projectbrain.approved_snapshot._open_child", side_effect=swap
        ):
            outcome = self.capture_receipt(approval)
        self.assertTrue(swapped["done"])
        self.assertFalse(outcome.sealed)
        self.assertEqual(outcome.reason, "the approved file changed during capture")
        self.assertIsNone(outcome.snapshot)
        self.assertNotIn("REPLACED-SENTINEL", str(outcome.manifest()))

    def test_the_final_component_replaced_by_a_symlink_is_refused(self) -> None:
        relative = f"knowledge/inbox/{RECEIPT_ID}.md"
        target = self.write(relative, receipt_text())
        outside = self.base / "outside.md"
        outside.write_text("OUTSIDE-SENTINEL\n", encoding="utf-8")
        real_open_child = approved_snapshot._open_child
        swapped = {"done": False}

        def swap(parent_fd: int, name: str, flags: int) -> int:
            if name == f"{RECEIPT_ID}.md" and not swapped["done"]:
                swapped["done"] = True
                target.unlink()
                target.symlink_to(outside)
            return real_open_child(parent_fd, name, flags)

        approval = self.approve(relative)
        with patch(
            "projectbrain.approved_snapshot._open_child", side_effect=swap
        ):
            outcome = self.capture_receipt(approval)
        self.assertTrue(swapped["done"])
        self.assertFalse(outcome.sealed)
        self.assertEqual(outcome.reason, "the approved file is a symlink")
        self.assertNotIn("OUTSIDE-SENTINEL", str(outcome.manifest()))

    def test_a_replaced_parent_component_is_refused(self) -> None:
        relative = f"knowledge/inbox/{RECEIPT_ID}.md"
        self.write(relative, receipt_text())
        (self.root / "knowledge" / "inbox-new").mkdir()
        (self.root / "knowledge" / "inbox-new" / f"{RECEIPT_ID}.md").write_text(
            "REPLACED-SENTINEL\n", encoding="utf-8"
        )
        real_open_child = approved_snapshot._open_child
        swapped = {"done": False}

        def swap(parent_fd: int, name: str, flags: int) -> int:
            if name == "inbox" and not swapped["done"]:
                swapped["done"] = True
                (self.root / "knowledge" / "inbox").rename(
                    self.root / "knowledge" / "inbox-original"
                )
                (self.root / "knowledge" / "inbox-new").rename(
                    self.root / "knowledge" / "inbox"
                )
            return real_open_child(parent_fd, name, flags)

        approval = self.approve(relative)
        with patch(
            "projectbrain.approved_snapshot._open_child", side_effect=swap
        ):
            outcome = self.capture_receipt(approval)
        self.assertTrue(swapped["done"])
        self.assertFalse(outcome.sealed)
        self.assertEqual(
            outcome.reason, "the approved path changed during capture"
        )
        self.assertIsNone(outcome.snapshot)
        self.assertNotIn("REPLACED-SENTINEL", str(outcome.manifest()))

    def test_a_change_during_the_read_is_refused(self) -> None:
        relative = f"knowledge/inbox/{RECEIPT_ID}.md"
        target = self.write(relative, receipt_text())
        real_read = approved_snapshot._read_bounded

        def tamper(fd: int, limit: int) -> bytes:
            data = real_read(fd, limit)
            target.write_text(
                receipt_text(status="processed"), encoding="utf-8"
            )
            return data

        approval = self.approve(relative)
        with patch("projectbrain.approved_snapshot._read_bounded", side_effect=tamper):
            outcome = self.capture_receipt(approval)
        self.assertFalse(outcome.sealed)
        self.assertIn(
            outcome.reason,
            {
                "the approved file changed during capture",
                "the approved receipt no longer matches the approved digest",
                "the approved receipt no longer matches the approved size",
            },
        )
        self.assertIsNone(outcome.snapshot)

    def test_a_concurrent_rewrite_never_yields_a_different_digest(self) -> None:
        relative = f"knowledge/inbox/{RECEIPT_ID}.md"
        target = self.write(relative, receipt_text())
        approval = self.approve(relative)
        stop = threading.Event()

        def writer() -> None:
            while not stop.is_set():
                target.write_text(receipt_text(status="processed"), encoding="utf-8")
                target.write_text(receipt_text(), encoding="utf-8")

        worker = threading.Thread(target=writer, daemon=True)
        worker.start()
        try:
            for _ in range(40):
                outcome = self.capture_receipt(approval)
                if outcome.sealed:
                    assert outcome.snapshot is not None
                    self.assertEqual(outcome.digest, approval.digest)
                    self.assertEqual(
                        hashlib.sha256(outcome.snapshot.read()).hexdigest(),
                        approval.digest,
                    )
                    outcome.snapshot.close()
                else:
                    self.assertTrue(outcome.blocked)
                    self.assertIsNone(outcome.snapshot)
        finally:
            stop.set()
            worker.join(5.0)
        self.assertFalse(worker.is_alive())


class IsolationTests(ReceiptCase):
    def test_only_the_approved_path_is_opened(self) -> None:
        relative = f"knowledge/inbox/{RECEIPT_ID}.md"
        self.write(relative, receipt_text())
        self.write("knowledge/inbox/other.md", receipt_text(OTHER_RECEIPT_ID))
        self.write("knowledge/notes.md", receipt_text())
        names, spy = self.opened_names()
        reads: list[str] = []
        real_read = repository.read_text

        def spy_read(path: Path) -> str:
            reads.append(str(path))
            return real_read(path)

        with spy, patch(
            "projectbrain.repository.read_text", side_effect=spy_read
        ):
            outcome = self.capture_receipt(self.approve(relative))
        self.assertTrue(outcome.sealed)
        assert outcome.snapshot is not None
        outcome.snapshot.close()
        self.assertEqual(names, ["knowledge", "inbox", f"{RECEIPT_ID}.md"])
        # The project configuration is the only file read outside the path.
        self.assertEqual([Path(item).name for item in reads], [".projectbrain.toml"])

    def test_private_storage_and_the_journal_are_not_read(self) -> None:
        relative = f"knowledge/inbox/{RECEIPT_ID}.md"
        self.write(relative, receipt_text())
        journal = self.root / ".projectbrain-private" / "inbox" / "journal.json"
        journal.parent.mkdir(parents=True, exist_ok=True)
        journal.write_text('{"version": 1, "records": []}\n', encoding="utf-8")
        staged = (
            self.root / ".projectbrain-private" / "inbox" / "staging" / "copy.md"
        )
        staged.parent.mkdir(parents=True, exist_ok=True)
        staged.write_text("PRIVATE-SENTINEL\n", encoding="utf-8")
        names, spy = self.opened_names()
        with spy:
            outcome = self.capture_receipt(self.approve(relative))
        self.assertTrue(outcome.sealed)
        assert outcome.snapshot is not None
        outcome.snapshot.close()
        self.assertNotIn("journal.json", names)
        self.assertNotIn("copy.md", names)
        self.assertNotIn(".projectbrain-private", names)
        self.assertEqual(
            journal.read_text(encoding="utf-8"), '{"version": 1, "records": []}\n'
        )
        self.assertEqual(staged.read_text(encoding="utf-8"), "PRIVATE-SENTINEL\n")

    def test_the_capture_writes_nothing_and_prints_nothing(self) -> None:
        relative = f"knowledge/inbox/{RECEIPT_ID}.md"
        self.write(relative, receipt_text())
        before = {
            path.relative_to(self.root).as_posix(): path.read_bytes()
            for path in sorted(self.root.rglob("*"))
            if path.is_file()
        }
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            outcome = self.capture_receipt(self.approve(relative))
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
        relative = f"knowledge/inbox/{RECEIPT_ID}.md"
        self.write(relative, receipt_text())
        baseline = descriptor_count()
        for _ in range(20):
            outcome = self.capture_receipt(self.approve(relative))
            assert outcome.snapshot is not None
            outcome.snapshot.close()
        self.capture_receipt(ApprovedReceipt(
            "knowledge/inbox/absent.md", RECEIPT_ID, "0" * 64, 1,
            UniquenessEvidence(RECEIPT_ID, 1, "0" * 64, True),
        ))
        self.assertEqual(descriptor_count(), baseline)

    def test_the_module_depends_on_no_harness_journal_or_model(self) -> None:
        source = Path(receipt_snapshot.__file__).read_text(encoding="utf-8")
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
            {"__future__", "hashlib", "re", "dataclasses", "pathlib"},
        )
        self.assertLessEqual(
            relative,
            {"approved_snapshot", "discovery", "errors", "ingestion",
             "repository", "safepath", "validation"},
        )
        self.assertNotIn("subprocess", absolute)
        self.assertNotIn("inbox_journal", relative)
        self.assertNotIn("curation", relative)
        self.assertNotIn("inference_broker", relative)

    def test_the_capture_never_journals_or_acknowledges(self) -> None:
        relative = f"knowledge/inbox/{RECEIPT_ID}.md"
        self.write(relative, receipt_text())
        with patch(
            "projectbrain.inbox_journal.journal_input",
            side_effect=AssertionError("the input was journaled"),
        ), patch(
            "projectbrain.inbox_journal.acknowledge_input",
            side_effect=AssertionError("the input was acknowledged"),
        ):
            outcome = self.capture_receipt(self.approve(relative))
        self.assertTrue(outcome.sealed)
        assert outcome.snapshot is not None
        outcome.snapshot.close()
        self.assertFalse(
            (self.root / ".projectbrain-private").exists()
        )


class PlatformTests(ReceiptCase):
    def test_an_unsupported_platform_fails_closed(self) -> None:
        relative = f"knowledge/inbox/{RECEIPT_ID}.md"
        self.write(relative, receipt_text())
        approval = self.approve(relative)
        with patch(
            "projectbrain.approved_snapshot.memfd_supported", return_value=False
        ):
            outcome = self.capture_receipt(approval)
        self.assertEqual(outcome.status, "unsupported")
        self.assertFalse(outcome.sealed)
        self.assertTrue(outcome.blocked)
        self.assertIsNone(outcome.snapshot)

    def test_an_unavailable_memfd_fails_closed(self) -> None:
        relative = f"knowledge/inbox/{RECEIPT_ID}.md"
        self.write(relative, receipt_text())
        approval = self.approve(relative)
        with patch(
            "projectbrain.approved_snapshot.os.memfd_create",
            side_effect=OSError(errno.ENOSYS, "memfd_create is not supported"),
        ):
            outcome = self.capture_receipt(approval)
        self.assertEqual(outcome.status, "unsupported")
        self.assertFalse(outcome.sealed)
        self.assertIsNone(outcome.snapshot)

    def test_a_blocked_seal_fails_closed(self) -> None:
        relative = f"knowledge/inbox/{RECEIPT_ID}.md"
        self.write(relative, receipt_text())
        approval = self.approve(relative)
        with patch(
            "projectbrain.approved_snapshot.fcntl.fcntl",
            side_effect=OSError(errno.EPERM, "sealing is not permitted"),
        ):
            outcome = self.capture_receipt(approval)
        self.assertEqual(outcome.status, "unsupported")
        self.assertFalse(outcome.sealed)
        self.assertIsNone(outcome.snapshot)

    def test_a_sealing_oserror_message_is_never_echoed(self) -> None:
        relative = f"knowledge/inbox/{RECEIPT_ID}.md"
        self.write(relative, receipt_text())
        approval = self.approve(relative)
        sentinel = "SEAL-OSERROR-SENTINEL /private/secret/path"
        with patch(
            "projectbrain.approved_snapshot.sealed_bytes_fd",
            side_effect=OSError(errno.EIO, sentinel),
        ):
            outcome = self.capture_receipt(approval)
        self.assertEqual(outcome.status, "unsupported")
        self.assertTrue(outcome.blocked)
        self.assertFalse(outcome.sealed)
        self.assertIsNone(outcome.snapshot)
        self.assertEqual(outcome.reason, "the snapshot could not be sealed")
        self.assertNotIn("SEAL-OSERROR-SENTINEL", outcome.reason)
        self.assertNotIn("private/secret", outcome.reason)
        self.assertNotIn("SEAL-OSERROR-SENTINEL", str(outcome.manifest()))

    def test_missing_descriptor_traversal_fails_closed(self) -> None:
        relative = f"knowledge/inbox/{RECEIPT_ID}.md"
        self.write(relative, receipt_text())
        approval = self.approve(relative)
        with patch(
            "projectbrain.ingestion._secure_io_supported", return_value=False
        ):
            outcome = self.capture_receipt(approval)
        self.assertEqual(outcome.status, "unsupported")
        self.assertFalse(outcome.sealed)
        self.assertIsNone(outcome.snapshot)

    def test_the_platform_support_matches_the_running_platform(self) -> None:
        relative = f"knowledge/inbox/{RECEIPT_ID}.md"
        self.write(relative, receipt_text())
        approval = self.approve(relative)
        if not approved_snapshot.memfd_supported():
            outcome = self.capture_receipt(approval)
            self.assertEqual(outcome.status, "unsupported")
            self.assertIsNone(outcome.snapshot)
            return
        outcome = self.capture_receipt(approval)
        self.assertTrue(outcome.sealed)
        assert outcome.snapshot is not None
        outcome.snapshot.close()


class SealedHandleTests(ReceiptCase):
    def test_the_sealed_handle_refuses_writes_and_resizes(self) -> None:
        relative = f"knowledge/inbox/{RECEIPT_ID}.md"
        self.write(relative, receipt_text())
        outcome = self.capture_receipt(self.approve(relative))
        assert outcome.snapshot is not None
        snapshot = outcome.snapshot
        fd = snapshot.fileno()
        with self.assertRaises(OSError) as refused:
            os.write(fd, b"TAMPERED")
        self.assertIn(refused.exception.errno, {errno.EPERM, errno.EBUSY})
        with self.assertRaises(OSError):
            os.ftruncate(fd, 0)
        self.assertEqual(snapshot.read(), receipt_text().encode("utf-8"))
        snapshot.close()

    def test_a_closed_handle_releases_its_descriptor(self) -> None:
        relative = f"knowledge/inbox/{RECEIPT_ID}.md"
        self.write(relative, receipt_text())
        outcome = self.capture_receipt(self.approve(relative))
        assert outcome.snapshot is not None
        fd = outcome.snapshot.fileno()
        outcome.snapshot.close()
        with self.assertRaises(OSError):
            os.fstat(fd)

    def test_the_handled_bytes_are_the_captured_bytes(self) -> None:
        relative = f"knowledge/inbox/{RECEIPT_ID}.md"
        self.write(relative, receipt_text())
        approval = self.approve(relative)
        outcome = self.capture_receipt(approval)
        assert outcome.snapshot is not None
        self.assertEqual(
            outcome.snapshot.read(),
            (self.root / relative).read_bytes(),
        )
        self.assertEqual(
            hashlib.sha256(outcome.snapshot.read()).hexdigest(), approval.digest
        )
        outcome.snapshot.close()


if __name__ == "__main__":
    unittest.main()

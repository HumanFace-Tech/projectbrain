"""Synthetic tests for the batch worker receipt snapshot primitive.

Every repository is a disposable temporary Git repository. No harness, model,
profile, network, route or real project is involved. The only child process is
the bounded local ``git`` lookup that resolves the worktree root and Git
directory; the tests distinguish that lookup from any dispatch.
"""

from __future__ import annotations

import ast
import errno
import hashlib
import inspect
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from projectbrain import (
    approved_snapshot,
    ingestion,
    receipt_snapshot,
    worker_reservation,
    worker_snapshot,
)
from projectbrain.errors import ProjectBrainError
from projectbrain.ingestion import InboxPreflight, UniquenessEvidence
from projectbrain.receipt_snapshot import ApprovedReceipt, ReceiptSnapshotOutcome
from projectbrain.repository import Config, initialize
from projectbrain.worker_snapshot import (
    LOCK_NAME,
    MAX_BATCH_BYTES,
    MAX_BATCH_INPUTS,
    REASON_BUDGET,
    REASON_CONFIG,
    REASON_DUPLICATE,
    REASON_INPUTS_BLOCKED,
    REASON_LOCK_BUSY,
    REASON_LOCK_UNAVAILABLE,
    REASON_MALFORMED,
    REASON_PRIVATE_STORAGE,
    REASON_ROOT_INVALID,
    REASON_SCAN_INCOMPLETE,
    REASON_SEAL_UNSUPPORTED,
    REASON_TOO_MANY,
    REASON_TRAVERSAL_UNSUPPORTED,
    capture_approved_batch,
)

BODY = "Approved synthetic receipt body.\n"
SENTINEL = "RAW-PRIVATE-SENTINEL"


def receipt_id(number: int) -> str:
    return f"capture-deadbeef-0000-4000-8000-{number:012x}"


RECEIPT_ID = receipt_id(0)
SECOND_ID = receipt_id(1)


def receipt_text(
    name_id: str = RECEIPT_ID,
    *,
    status: str = "pending",
    body: str = BODY,
) -> str:
    return (
        "---\n"
        f"id: {name_id}\n"
        'title: "Reviewed receipt"\n'
        "type: capture\n"
        f"status: {status}\n"
        "---\n\n"
        f"{body}"
    )


def synthetic_approval(
    index: int,
    *,
    path: str | None = None,
    name_id: str | None = None,
    size: int = 100,
    digest_seed: str | None = None,
) -> ApprovedReceipt:
    rid = name_id if name_id is not None else receipt_id(index)
    relative = path if path is not None else f"knowledge/inbox/{rid}.md"
    seed = digest_seed if digest_seed is not None else f"approved-{index}-{rid}"
    digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()
    return ApprovedReceipt(
        relative,
        rid,
        digest,
        size,
        UniquenessEvidence(rid, 1, digest, True),
    )


def descriptor_count() -> int:
    try:
        return len(os.listdir("/proc/self/fd"))
    except OSError:
        return -1


class InterruptAtLine:
    """Raise KeyboardInterrupt at one traced worker_snapshot line event."""

    def __init__(self, function, needle: str, *, when=None) -> None:
        lines, start = inspect.getsourcelines(function)
        for offset, text in enumerate(lines):
            if needle in text:
                self.line = start + offset
                break
        else:
            raise AssertionError(
                f"no line with {needle!r} in {function.__name__}"
            )
        self.filename = worker_snapshot.__file__
        self.when = when
        self.fired = False
        self._previous = None

    def _local(self, frame, event, arg):
        if (
            event == "line"
            and frame.f_lineno == self.line
            and not self.fired
            and (self.when is None or self.when())
        ):
            self.fired = True
            raise KeyboardInterrupt
        return self._local

    def _global(self, frame, event, arg):
        if event == "call" and frame.f_code.co_filename == self.filename:
            return self._local
        return None

    def __enter__(self):
        self._previous = sys.gettrace()
        sys.settrace(self._global)
        return self

    def __exit__(self, *exc):
        sys.settrace(self._previous)
        return False


def imports_by_kind(tree: ast.AST) -> tuple[set[str], set[str]]:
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
    return absolute, relative


def imports_module(source: str, module: str) -> bool:
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if module in alias.name.split("."):
                    return True
        elif isinstance(node, ast.ImportFrom):
            parts = node.module.split(".") if node.module else []
            if module in parts:
                return True
            for alias in node.names:
                if alias.name == module:
                    return True
    return False


class StaticGuardTests(unittest.TestCase):
    def test_no_other_product_module_imports_worker_snapshot(self) -> None:
        """Static tripwire, not an isolation proof."""
        package = Path(worker_snapshot.__file__).parent
        importers = []
        for path in sorted(package.glob("*.py")):
            if path.name == "worker_snapshot.py":
                continue
            source = path.read_text(encoding="utf-8")
            if imports_module(source, "worker_snapshot"):
                importers.append(path.name)
        self.assertEqual(importers, [])

    def test_worker_snapshot_imports_stay_off_process_network_and_routes(
        self,
    ) -> None:
        """Static tripwire, not an isolation proof."""
        source = Path(worker_snapshot.__file__).read_text(encoding="utf-8")
        absolute, relative = imports_by_kind(ast.parse(source))
        self.assertLessEqual(
            absolute,
            {"__future__", "os", "dataclasses", "pathlib", "typing"},
        )
        self.assertLessEqual(
            relative,
            {
                "approved_snapshot",
                "ingestion",
                "receipt_snapshot",
                "errors",
                "repository",
                "safepath",
                "worker_reservation",
            },
        )
        forbidden = {
            "subprocess",
            "socket",
            "ssl",
            "urllib",
            "http",
            "requests",
            "asyncio",
            "multiprocessing",
            "threading",
            "inference_broker",
            "curation",
            "cli",
            "isolated_curation",
            "receipt_proposal_runner",
            "model_catalog",
            "installer",
            "prompts",
            "worker_admission",
        }
        self.assertEqual((absolute | relative) & forbidden, set())


class WorkerSnapshotCase(unittest.TestCase):
    def setUp(self) -> None:
        self.base = Path(tempfile.mkdtemp(prefix="pb-worker-snapshot-"))
        self.addCleanup(shutil.rmtree, self.base, ignore_errors=True)
        self.root = self.base / "repo"
        self.root.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        initialize(self.root, Config())
        self.inbox = self.root / "knowledge" / "inbox"
        self.lock = self.root / LOCK_NAME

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
        name_id: str = RECEIPT_ID,
        *,
        data: bytes | None = None,
        uniqueness: UniquenessEvidence | None = None,
    ) -> ApprovedReceipt:
        if data is None:
            data = (self.root / relative).read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        if uniqueness is None:
            uniqueness = UniquenessEvidence(name_id, 1, digest, True)
        return ApprovedReceipt(relative, name_id, digest, len(data), uniqueness)

    def receipt_file(
        self, name_id: str = RECEIPT_ID, *, status: str = "pending", body: str = BODY
    ) -> tuple[str, ApprovedReceipt]:
        relative = f"knowledge/inbox/{name_id}.md"
        self.write(relative, receipt_text(name_id, status=status, body=body))
        return relative, self.approve(relative, name_id)

    def batch(self, approvals):
        return capture_approved_batch(self.root, approvals)


class BudgetTests(WorkerSnapshotCase):
    def test_twenty_receipts_are_sealed(self) -> None:
        approvals = []
        for index in range(MAX_BATCH_INPUTS):
            _, approval = self.receipt_file(receipt_id(index))
            approvals.append(approval)
        outcome = self.batch(tuple(approvals))
        self.assertTrue(outcome.sealed, outcome.reason)
        assert outcome.bundle is not None
        self.assertEqual(len(outcome.bundle.entries), MAX_BATCH_INPUTS)
        for entry in outcome.bundle.entries:
            self.assertEqual(
                entry.snapshot.read(),
                (self.root / entry.path).read_bytes(),
            )
        self.assertFalse(self.lock.exists())
        outcome.bundle.close()

    def test_more_than_twenty_receipts_are_refused_before_capture(self) -> None:
        approvals = tuple(
            synthetic_approval(index)
            for index in range(MAX_BATCH_INPUTS + 1)
        )
        with patch.object(
            receipt_snapshot,
            "capture_approved_receipt",
            side_effect=AssertionError("capture started"),
        ):
            outcome = self.batch(approvals)
        self.assertFalse(outcome.sealed)
        self.assertTrue(outcome.blocked)
        self.assertEqual(outcome.reason, REASON_TOO_MANY)
        self.assertIsNone(outcome.bundle)
        self.assertFalse(self.lock.exists())

    def test_aggregate_over_128kib_is_refused_before_capture(self) -> None:
        approvals = (
            synthetic_approval(0, size=MAX_BATCH_BYTES // 2 + 1),
            synthetic_approval(1, size=MAX_BATCH_BYTES // 2 + 1),
        )
        with patch.object(
            receipt_snapshot,
            "capture_approved_receipt",
            side_effect=AssertionError("capture started"),
        ):
            outcome = self.batch(approvals)
        self.assertFalse(outcome.sealed)
        self.assertEqual(outcome.reason, REASON_BUDGET)
        self.assertIsNone(outcome.bundle)
        self.assertFalse(self.lock.exists())

    def test_exact_128kib_batch_is_sealed(self) -> None:
        relative = f"knowledge/inbox/{RECEIPT_ID}.md"
        prefix = receipt_text(RECEIPT_ID, body="").encode("utf-8")
        data = prefix + b"x" * (MAX_BATCH_BYTES - len(prefix))
        self.assertEqual(len(data), MAX_BATCH_BYTES)
        self.write_bytes(relative, data)
        outcome = self.batch((self.approve(relative),))
        self.assertTrue(outcome.sealed, outcome.reason)
        assert outcome.bundle is not None
        self.assertEqual(outcome.bundle.entries[0].size, MAX_BATCH_BYTES)
        self.assertEqual(outcome.bundle.entries[0].snapshot.read(), data)
        self.assertEqual(
            outcome.manifest()["total_bytes"], MAX_BATCH_BYTES
        )
        outcome.bundle.close()


class MalformedApprovalTests(WorkerSnapshotCase):
    def test_non_tuple_empty_and_non_approval_inputs_are_refused(self) -> None:
        _, approval = self.receipt_file()
        values = (
            None,
            [],
            [approval],
            (),
            ("approved",),
            (None,),
            ({"path": approval.path},),
        )
        with patch.object(
            receipt_snapshot,
            "capture_approved_receipt",
            side_effect=AssertionError("capture started"),
        ):
            for value in values:
                with self.subTest(value=type(value).__name__):
                    outcome = capture_approved_batch(self.root, value)
                    self.assertFalse(outcome.sealed)
                    self.assertEqual(outcome.reason, REASON_MALFORMED)
                    self.assertIsNone(outcome.bundle)
                    self.assertFalse(self.lock.exists())

    def test_malformed_fields_are_refused(self) -> None:
        relative, approval = self.receipt_file()
        digest = approval.digest
        size = approval.size
        evidence = approval.uniqueness
        cases = (
            (
                ApprovedReceipt(relative, "bad-id", digest, size, evidence),
                "the approved receipt id is invalid",
            ),
            (
                ApprovedReceipt(relative, RECEIPT_ID, "bad-digest", size, evidence),
                "the approved digest is invalid",
            ),
            (
                ApprovedReceipt(relative, RECEIPT_ID, digest, -1, evidence),
                "the approved size is invalid",
            ),
            (
                ApprovedReceipt(relative, RECEIPT_ID, digest, True, evidence),
                "the approved size is invalid",
            ),
            (
                ApprovedReceipt(
                    relative, RECEIPT_ID, digest, MAX_BATCH_BYTES + 1, evidence
                ),
                "the approved receipt exceeds the size limit",
            ),
            (
                ApprovedReceipt(
                    relative, RECEIPT_ID, digest, size, None  # type: ignore[arg-type]
                ),
                "the uniqueness evidence is missing",
            ),
            (
                ApprovedReceipt(
                    "../outside.md", RECEIPT_ID, digest, size, evidence
                ),
                "the approved path is not normalized",
            ),
            (
                ApprovedReceipt(
                    "knowledge/inbox/note.txt", RECEIPT_ID, digest, size, evidence
                ),
                "the approved receipt type is unknown",
            ),
        )
        with patch.object(
            receipt_snapshot,
            "capture_approved_receipt",
            side_effect=AssertionError("capture started"),
        ):
            for candidate, reason in cases:
                with self.subTest(reason=reason):
                    outcome = self.batch((candidate,))
                    self.assertFalse(outcome.sealed)
                    self.assertEqual(outcome.reason, reason)
                    self.assertFalse(self.lock.exists())

    def test_duplicate_paths_or_receipt_ids_are_refused(self) -> None:
        first = synthetic_approval(0)
        duplicate_path = synthetic_approval(1, path=first.path)
        same_id_other_path = synthetic_approval(
            2, name_id=first.receipt_id, path="knowledge/inbox/nested/other.md"
        )
        for approvals, label in (
            ((first, first), "same approval"),
            ((first, duplicate_path), "same path"),
            ((first, same_id_other_path), "same receipt id"),
        ):
            with self.subTest(label=label), patch.object(
                receipt_snapshot,
                "capture_approved_receipt",
                side_effect=AssertionError("capture started"),
            ):
                outcome = self.batch(approvals)
                self.assertFalse(outcome.sealed)
                self.assertEqual(outcome.reason, REASON_DUPLICATE)
                self.assertIsNone(outcome.bundle)
                self.assertFalse(self.lock.exists())

    def test_malformed_root_is_refused_without_creating_a_lock(self) -> None:
        _, approval = self.receipt_file()
        for root in (None, 42, self.root / "a\0b", self.root / "a\ud800b"):
            with self.subTest(root=root):
                outcome = capture_approved_batch(root, (approval,))  # type: ignore[arg-type]
                self.assertFalse(outcome.sealed)
                self.assertIsNone(outcome.bundle)
                self.assertEqual(outcome.reason, REASON_ROOT_INVALID)
                self.assertFalse(self.lock.exists())


class GuardAndFreshnessTests(WorkerSnapshotCase):
    def test_changed_digest_is_refused(self) -> None:
        relative, approval = self.receipt_file()
        self.write(relative, receipt_text(RECEIPT_ID, body="Changed body now.\n"))
        with patch.object(
            receipt_snapshot,
            "capture_approved_receipt",
            side_effect=AssertionError("capture started"),
        ):
            outcome = self.batch((approval,))
        self.assertFalse(outcome.sealed)
        self.assertEqual(
            outcome.reason, "the approved receipt no longer matches the approved digest"
        )
        self.assertIsNone(outcome.bundle)
        self.assertFalse(self.lock.exists())

    def test_changed_size_is_refused(self) -> None:
        relative, approval = self.receipt_file()
        resized = ApprovedReceipt(
            relative,
            approval.receipt_id,
            approval.digest,
            approval.size + 1,
            approval.uniqueness,
        )
        with patch.object(
            receipt_snapshot,
            "capture_approved_receipt",
            side_effect=AssertionError("capture started"),
        ):
            outcome = self.batch((resized,))
        self.assertFalse(outcome.sealed)
        self.assertEqual(
            outcome.reason, "the approved receipt no longer matches the approved size"
        )
        self.assertIsNone(outcome.bundle)

    def test_processed_receipt_is_refused(self) -> None:
        _, approval = self.receipt_file(status="processed")
        with patch.object(
            receipt_snapshot,
            "capture_approved_receipt",
            side_effect=AssertionError("capture started"),
        ):
            outcome = self.batch((approval,))
        self.assertFalse(outcome.sealed)
        self.assertEqual(outcome.reason, "the approved receipt is not pending")
        self.assertIsNone(outcome.bundle)

    def test_approval_path_must_match_the_fresh_scan(self) -> None:
        _, approval = self.receipt_file()
        moved = ApprovedReceipt(
            f"knowledge/inbox/nested/{RECEIPT_ID}.md",
            approval.receipt_id,
            approval.digest,
            approval.size,
            approval.uniqueness,
        )
        with patch.object(
            receipt_snapshot,
            "capture_approved_receipt",
            side_effect=AssertionError("capture started"),
        ):
            outcome = self.batch((moved,))
        self.assertFalse(outcome.sealed)
        self.assertEqual(
            outcome.reason, "the approved path does not match the fresh inbox scan"
        )
        self.assertIsNone(outcome.bundle)

    def test_duplicate_added_after_approval_is_refused(self) -> None:
        relative, approval = self.receipt_file()
        self.write(
            f"knowledge/inbox/other/{RECEIPT_ID}.md",
            receipt_text(RECEIPT_ID),
        )
        with patch.object(
            receipt_snapshot,
            "capture_approved_receipt",
            side_effect=AssertionError("capture started"),
        ):
            outcome = self.batch((approval,))
        self.assertFalse(outcome.sealed)
        self.assertEqual(outcome.reason, REASON_INPUTS_BLOCKED)
        self.assertIsNone(outcome.bundle)
        self.assertFalse(self.lock.exists())
        self.assertNotIn(SENTINEL, str(outcome.manifest()))
        self.assertTrue((self.root / relative).exists())

    def test_raw_input_refuses_the_batch(self) -> None:
        _, approval = self.receipt_file()
        self.write("knowledge/inbox/raw-drop.md", f"# Raw\n\n{SENTINEL}\n")
        with patch.object(
            receipt_snapshot,
            "capture_approved_receipt",
            side_effect=AssertionError("capture started"),
        ):
            outcome = self.batch((approval,))
        self.assertFalse(outcome.sealed)
        self.assertEqual(outcome.reason, REASON_INPUTS_BLOCKED)
        self.assertIsNone(outcome.bundle)
        self.assertFalse(self.lock.exists())
        self.assertNotIn(SENTINEL, str(outcome.manifest()))

    def test_blocked_input_refuses_the_batch(self) -> None:
        _, approval = self.receipt_file()
        self.write("knowledge/inbox/notes.json", SENTINEL)
        with patch.object(
            receipt_snapshot, "capture_approved_receipt",
            side_effect=AssertionError("capture started"),
        ):
            outcome = self.batch((approval,))
        self.assertFalse(outcome.sealed)
        self.assertEqual(outcome.reason, REASON_INPUTS_BLOCKED)
        self.assertIsNone(outcome.bundle)
        self.assertFalse(self.lock.exists())

    def test_private_storage_refuses_the_batch(self) -> None:
        _, approval = self.receipt_file()
        private = self.root / ingestion.PRIVATE_DIR
        private.mkdir()
        sentinel = private / "staged.bin"
        sentinel.write_text(SENTINEL, encoding="utf-8")
        with patch.object(
            receipt_snapshot,
            "capture_approved_receipt",
            side_effect=AssertionError("capture started"),
        ):
            outcome = self.batch((approval,))
        self.assertFalse(outcome.sealed)
        self.assertEqual(outcome.reason, REASON_PRIVATE_STORAGE)
        self.assertIsNone(outcome.bundle)
        self.assertFalse(self.lock.exists())
        self.assertEqual(sentinel.read_text(encoding="utf-8"), SENTINEL)

    def test_incomplete_scan_refuses_the_batch(self) -> None:
        _, approval = self.receipt_file()
        incomplete = InboxPreflight(
            inputs=(), complete=False, truncated=True, reason="inbox entry limit reached"
        )
        with (
            patch.object(
                worker_snapshot.ingestion,
                "classify_inbox",
                return_value=incomplete,
            ),
            patch.object(
                receipt_snapshot,
                "capture_approved_receipt",
                side_effect=AssertionError("capture started"),
            ),
        ):
            outcome = self.batch((approval,))
        self.assertFalse(outcome.sealed)
        self.assertEqual(outcome.reason, REASON_SCAN_INCOMPLETE)
        self.assertIsNone(outcome.bundle)
        self.assertFalse(self.lock.exists())

    def test_invalid_configuration_refuses_the_batch(self) -> None:
        _, approval = self.receipt_file()
        self.write(".projectbrain.toml", "version = 2\n")
        with patch.object(
            receipt_snapshot,
            "capture_approved_receipt",
            side_effect=AssertionError("capture started"),
        ):
            outcome = self.batch((approval,))
        self.assertFalse(outcome.sealed)
        self.assertEqual(outcome.reason, REASON_CONFIG)
        self.assertIsNone(outcome.bundle)
        self.assertFalse(self.lock.exists())


class RootResolutionTests(WorkerSnapshotCase):
    def test_subdirectory_root_is_refused_without_a_lock(self) -> None:
        subdir = self.root / "knowledge"
        subdir.mkdir(exist_ok=True)
        _, approval = self.receipt_file()
        with patch.object(
            receipt_snapshot,
            "capture_approved_receipt",
            side_effect=AssertionError("capture started"),
        ):
            outcome = capture_approved_batch(subdir, (approval,))
        self.assertFalse(outcome.sealed)
        self.assertTrue(outcome.blocked)
        self.assertEqual(outcome.reason, worker_reservation.REASON_NOT_A_WORKTREE)
        self.assertIsNone(outcome.bundle)
        self.assertNotIn(str(self.root), str(outcome.manifest()))
        self.assertFalse((subdir / LOCK_NAME).exists())
        self.assertFalse(self.lock.exists())

    def test_non_git_root_is_refused_without_a_lock(self) -> None:
        plain = self.base / "plain"
        plain.mkdir()
        _, approval = self.receipt_file()
        with patch.object(
            receipt_snapshot,
            "capture_approved_receipt",
            side_effect=AssertionError("capture started"),
        ):
            outcome = capture_approved_batch(plain, (approval,))
        self.assertFalse(outcome.sealed)
        self.assertTrue(outcome.blocked)
        self.assertEqual(outcome.reason, worker_reservation.REASON_NOT_A_WORKTREE)
        self.assertIsNone(outcome.bundle)
        self.assertNotIn(str(plain), str(outcome.manifest()))
        self.assertFalse((plain / LOCK_NAME).exists())
        self.assertFalse(self.lock.exists())

    def test_symlinked_root_is_refused_without_a_lock(self) -> None:
        link = self.base / "repo-link"
        link.symlink_to(self.root)
        _, approval = self.receipt_file()
        with patch.object(
            receipt_snapshot,
            "capture_approved_receipt",
            side_effect=AssertionError("capture started"),
        ):
            outcome = capture_approved_batch(link, (approval,))
        self.assertFalse(outcome.sealed)
        self.assertTrue(outcome.blocked)
        self.assertEqual(outcome.reason, REASON_LOCK_UNAVAILABLE)
        self.assertIsNone(outcome.bundle)
        self.assertNotIn(str(self.root), str(outcome.manifest()))
        self.assertTrue(link.is_symlink())
        self.assertFalse((link / LOCK_NAME).exists())
        self.assertFalse(self.lock.exists())

    def test_repository_change_under_lock_is_refused(self) -> None:
        _, approval = self.receipt_file()
        real_resolve = worker_reservation._resolve_gitdir
        calls: list[Path] = []
        lock_held: list[bool] = []

        def flaky_resolve(root: Path):
            calls.append(Path(root))
            if len(calls) == 1:
                return real_resolve(root)
            lock_held.append(self.lock.is_file())
            return self.base / "other-git-dir", ""

        with (
            patch.object(
                worker_reservation,
                "_resolve_gitdir",
                side_effect=flaky_resolve,
            ),
            patch.object(
                receipt_snapshot,
                "capture_approved_receipt",
                side_effect=AssertionError("capture started"),
            ),
        ):
            outcome = self.batch((approval,))
        self.assertFalse(outcome.sealed)
        self.assertTrue(outcome.blocked)
        self.assertEqual(outcome.reason, worker_reservation.REASON_STATE_CHANGED)
        self.assertIsNone(outcome.bundle)
        self.assertNotIn(str(self.root), str(outcome.manifest()))
        self.assertEqual(len(calls), 2)
        self.assertEqual(lock_held, [True])
        self.assertFalse(self.lock.exists())


class LockTests(WorkerSnapshotCase):
    def test_busy_lock_is_refused_and_left_untouched(self) -> None:
        _, approval = self.receipt_file()
        self.lock.write_text("pid=999999\n", encoding="utf-8")
        before = self.lock.stat()
        with patch.object(
            receipt_snapshot,
            "capture_approved_receipt",
            side_effect=AssertionError("capture started"),
        ):
            outcome = self.batch((approval,))
        self.assertFalse(outcome.sealed)
        self.assertEqual(outcome.reason, REASON_LOCK_BUSY)
        self.assertIsNone(outcome.bundle)
        self.assertTrue(self.lock.is_file())
        self.assertEqual(self.lock.read_text(encoding="utf-8"), "pid=999999\n")
        after = self.lock.stat()
        self.assertEqual((after.st_dev, after.st_ino), (before.st_dev, before.st_ino))

    def test_lock_symlink_is_refused_without_removing_it(self) -> None:
        _, approval = self.receipt_file()
        outside = self.base / "outside-lock"
        outside.write_text("outside\n", encoding="utf-8")
        self.lock.symlink_to(outside)
        with patch.object(
            receipt_snapshot,
            "capture_approved_receipt",
            side_effect=AssertionError("capture started"),
        ):
            outcome = self.batch((approval,))
        self.assertFalse(outcome.sealed)
        self.assertEqual(outcome.reason, REASON_LOCK_UNAVAILABLE)
        self.assertTrue(self.lock.is_symlink())
        self.assertEqual(outside.read_text(encoding="utf-8"), "outside\n")

    def test_lock_is_held_across_guard_and_captures(self) -> None:
        _, first = self.receipt_file(RECEIPT_ID)
        _, second = self.receipt_file(SECOND_ID)
        events: list[str] = []
        real_scan = ingestion.classify_inbox
        real_capture = receipt_snapshot.capture_approved_receipt

        def scan(root, config, expected_digests=None):
            self.assertTrue(self.lock.is_file())
            self.assertTrue(self.lock.read_text(encoding="utf-8").startswith("pid="))
            events.append("scan")
            return real_scan(root, config, expected_digests)

        def capture(root, approval, **kwargs):
            self.assertTrue(self.lock.is_file())
            events.append(f"capture:{approval.receipt_id}")
            return real_capture(root, approval, **kwargs)

        with (
            patch.object(worker_snapshot.ingestion, "classify_inbox", side_effect=scan),
            patch.object(
                receipt_snapshot,
                "capture_approved_receipt",
                side_effect=capture,
            ),
        ):
            outcome = self.batch((first, second))
        self.assertTrue(outcome.sealed, outcome.reason)
        self.assertEqual(
            events,
            ["scan", f"capture:{first.receipt_id}", f"capture:{second.receipt_id}"],
        )
        self.assertFalse(self.lock.exists())
        assert outcome.bundle is not None
        outcome.bundle.close()

    def test_replaced_lock_is_not_removed_when_later_capture_fails(self) -> None:
        _, first = self.receipt_file(RECEIPT_ID)
        _, second = self.receipt_file(SECOND_ID)
        calls = 0
        first_snapshot = None
        real_capture = receipt_snapshot.capture_approved_receipt

        def capture(root, approval, **kwargs):
            nonlocal calls, first_snapshot
            calls += 1
            if calls == 1:
                outcome = real_capture(root, approval, **kwargs)
                first_snapshot = outcome.snapshot
                return outcome
            self.lock.unlink()
            self.lock.write_text("replacement-lock\n", encoding="utf-8")
            return ReceiptSnapshotOutcome(
                "blocked", approval.path, reason="forced capture refusal"
            )

        with patch.object(
            receipt_snapshot, "capture_approved_receipt", side_effect=capture
        ):
            outcome = self.batch((first, second))
        self.assertFalse(outcome.sealed)
        self.assertEqual(outcome.reason, "forced capture refusal")
        self.assertIsNone(outcome.bundle)
        self.assertIsNotNone(first_snapshot)
        assert first_snapshot is not None
        self.assertFalse(first_snapshot.sealed)
        self.assertTrue(self.lock.is_file())
        self.assertEqual(
            self.lock.read_text(encoding="utf-8"), "replacement-lock\n"
        )


class UnsupportedAndCleanupTests(WorkerSnapshotCase):
    def test_unsupported_platform_is_refused_before_lock(self) -> None:
        _, approval = self.receipt_file()
        with (
            patch.object(approved_snapshot, "memfd_supported", return_value=False),
            patch.object(
                receipt_snapshot,
                "capture_approved_receipt",
                side_effect=AssertionError("capture started"),
            ),
        ):
            outcome = self.batch((approval,))
        self.assertEqual(outcome.status, "unsupported")
        self.assertTrue(outcome.blocked)
        self.assertEqual(outcome.reason, REASON_SEAL_UNSUPPORTED)
        self.assertIsNone(outcome.bundle)
        self.assertFalse(self.lock.exists())

        with (
            patch.object(ingestion, "_secure_io_supported", return_value=False),
            patch.object(
                receipt_snapshot,
                "capture_approved_receipt",
                side_effect=AssertionError("capture started"),
            ),
        ):
            outcome = capture_approved_batch(self.root, (approval,))
        self.assertEqual(outcome.status, "unsupported")
        self.assertEqual(outcome.reason, REASON_TRAVERSAL_UNSUPPORTED)
        self.assertIsNone(outcome.bundle)
        self.assertFalse(self.lock.exists())

    def test_unsupported_seal_after_first_capture_closes_prior_handle(self) -> None:
        _, first = self.receipt_file(RECEIPT_ID)
        _, second = self.receipt_file(SECOND_ID)
        first_snapshot = None
        real_seal = approved_snapshot.sealed_bytes_fd
        real_capture = receipt_snapshot.capture_approved_receipt
        seals = 0

        def seal(data, name=approved_snapshot.SNAPSHOT_MEMFD_NAME):
            nonlocal seals
            seals += 1
            if seals == 2:
                raise OSError(errno.EIO, "sealed snapshots are unavailable")
            return real_seal(data, name)

        def capture(root, approval, **kwargs):
            nonlocal first_snapshot
            outcome = real_capture(root, approval, **kwargs)
            if outcome.snapshot is not None and first_snapshot is None:
                first_snapshot = outcome.snapshot
            return outcome

        with (
            patch.object(approved_snapshot, "sealed_bytes_fd", side_effect=seal),
            patch.object(
                receipt_snapshot, "capture_approved_receipt", side_effect=capture
            ),
        ):
            outcome = self.batch((first, second))
        self.assertEqual(outcome.status, "unsupported")
        self.assertFalse(outcome.sealed)
        self.assertIsNone(outcome.bundle)
        self.assertEqual(outcome.reason, "the snapshot could not be sealed")
        self.assertIsNotNone(first_snapshot)
        assert first_snapshot is not None
        self.assertFalse(first_snapshot.sealed)
        with self.assertRaises(ProjectBrainError):
            first_snapshot.read()
        self.assertFalse(self.lock.exists())

    def test_exception_during_later_capture_closes_prior_handles(self) -> None:
        _, first = self.receipt_file(RECEIPT_ID)
        _, second = self.receipt_file(SECOND_ID)
        first_snapshot = None
        calls = 0
        real_capture = receipt_snapshot.capture_approved_receipt

        def capture(root, approval, **kwargs):
            nonlocal calls, first_snapshot
            calls += 1
            if calls == 2:
                raise RuntimeError("forced capture exception")
            outcome = real_capture(root, approval, **kwargs)
            first_snapshot = outcome.snapshot
            return outcome

        with patch.object(
            receipt_snapshot, "capture_approved_receipt", side_effect=capture
        ), self.assertRaises(RuntimeError):
            self.batch((first, second))
        self.assertIsNotNone(first_snapshot)
        assert first_snapshot is not None
        self.assertFalse(first_snapshot.sealed)
        with self.assertRaises(ProjectBrainError):
            first_snapshot.read()
        self.assertFalse(self.lock.exists())

    def test_blocked_result_after_first_capture_closes_prior_handles(self) -> None:
        _, first = self.receipt_file(RECEIPT_ID)
        _, second = self.receipt_file(SECOND_ID)
        first_snapshot = None
        calls = 0
        real_capture = receipt_snapshot.capture_approved_receipt

        def capture(root, approval, **kwargs):
            nonlocal calls, first_snapshot
            calls += 1
            if calls == 2:
                return ReceiptSnapshotOutcome(
                    "blocked", approval.path, reason="changed before capture"
                )
            outcome = real_capture(root, approval, **kwargs)
            first_snapshot = outcome.snapshot
            return outcome

        with patch.object(
            receipt_snapshot, "capture_approved_receipt", side_effect=capture
        ):
            outcome = self.batch((first, second))
        self.assertFalse(outcome.sealed)
        self.assertEqual(outcome.reason, "changed before capture")
        self.assertIsNone(outcome.bundle)
        self.assertIsNotNone(first_snapshot)
        assert first_snapshot is not None
        self.assertFalse(first_snapshot.sealed)
        self.assertFalse(self.lock.exists())


class SuccessAndOwnershipTests(WorkerSnapshotCase):
    def test_success_returns_an_owned_bundle_with_exact_bytes(self) -> None:
        relative_one, first = self.receipt_file(RECEIPT_ID)
        relative_two, second = self.receipt_file(SECOND_ID)
        outcome = self.batch((first, second))
        self.assertTrue(outcome.sealed, outcome.reason)
        self.assertEqual(outcome.status, "sealed")
        self.assertFalse(outcome.blocked)
        self.assertFalse(self.lock.exists())
        assert outcome.bundle is not None
        bundle = outcome.bundle
        self.assertTrue(bundle.sealed)
        self.assertFalse(bundle.closed)
        self.assertEqual(
            [entry.path for entry in bundle.entries],
            [relative_one, relative_two],
        )
        self.assertEqual(
            [entry.receipt_id for entry in bundle.entries],
            [first.receipt_id, second.receipt_id],
        )
        self.assertEqual(
            bundle.entries[0].snapshot.read(),
            (self.root / relative_one).read_bytes(),
        )
        self.assertEqual(
            bundle.entries[1].snapshot.read(),
            (self.root / relative_two).read_bytes(),
        )
        manifest = outcome.manifest()
        self.assertEqual(manifest["status"], "sealed")
        self.assertTrue(manifest["sealed"])
        self.assertEqual(manifest["count"], 2)
        self.assertEqual(
            manifest["total_bytes"], first.size + second.size
        )
        self.assertNotIn(BODY, str(manifest))
        for flag in (
            "execution_authorization",
            "dispatch_ready",
            "atomic_repository_snapshot",
            "uniqueness_now",
            "read_boundary",
            "worker_run",
            "route_proof",
        ):
            self.assertIs(manifest[flag], False)
            self.assertIs(getattr(outcome, flag), False)
        bundle.close()

    def test_bundle_close_is_owned_and_idempotent(self) -> None:
        _, approval = self.receipt_file()
        outcome = self.batch((approval,))
        self.assertTrue(outcome.sealed, outcome.reason)
        assert outcome.bundle is not None
        bundle = outcome.bundle
        snapshot = bundle.entries[0].snapshot
        self.assertTrue(snapshot.sealed)
        with bundle as owned:
            self.assertIs(owned, bundle)
            self.assertTrue(owned.sealed)
        self.assertTrue(bundle.closed)
        self.assertFalse(bundle.sealed)
        self.assertFalse(outcome.manifest()["sealed"])
        self.assertFalse(snapshot.sealed)
        with self.assertRaises(ProjectBrainError):
            snapshot.read()
        bundle.close()
        self.assertTrue(bundle.closed)
        self.assertTrue(self.lock.exists() is False)

    def test_bundle_close_retries_after_interruption(self) -> None:
        _, first = self.receipt_file(RECEIPT_ID)
        _, second = self.receipt_file(SECOND_ID)
        baseline = descriptor_count()
        outcome = self.batch((first, second))
        self.assertTrue(outcome.sealed, outcome.reason)
        assert outcome.bundle is not None
        bundle = outcome.bundle
        snapshots = [entry.snapshot for entry in bundle.entries]
        real_close = approved_snapshot.ApprovedSnapshot.close
        calls = 0

        def interrupting_close(snapshot) -> None:
            nonlocal calls
            real_close(snapshot)
            calls += 1
            if calls == 1:
                raise KeyboardInterrupt

        with patch.object(
            approved_snapshot.ApprovedSnapshot, "close", interrupting_close
        ):
            with self.assertRaises(KeyboardInterrupt):
                bundle.close()
            self.assertFalse(bundle.closed)
            self.assertFalse(outcome.sealed)
            self.assertFalse(snapshots[0].sealed)
            self.assertTrue(snapshots[1].sealed)
            bundle.close()
        self.assertTrue(bundle.closed)
        self.assertFalse(bundle.sealed)
        self.assertFalse(outcome.sealed)
        for snapshot in snapshots:
            self.assertFalse(snapshot.sealed)
        self.assertEqual(descriptor_count(), baseline)
        bundle.close()
        self.assertTrue(bundle.closed)

    def test_cancellation_after_capture_return_closes_all_handles(self) -> None:
        _, first = self.receipt_file(RECEIPT_ID, body=f"{SENTINEL}\n")
        _, second = self.receipt_file(SECOND_ID, body=f"{SENTINEL}\n")
        snapshots = []
        real_capture = receipt_snapshot.capture_approved_receipt

        def capture(root, approval, **kwargs):
            outcome = real_capture(root, approval, **kwargs)
            if outcome.snapshot is not None:
                snapshots.append(outcome.snapshot)
            return outcome

        baseline = descriptor_count()
        with (
            patch.object(
                receipt_snapshot, "capture_approved_receipt", side_effect=capture
            ),
            InterruptAtLine(
                worker_snapshot._capture_under_lock,
                "snapshot = outcome.snapshot",
                when=lambda: len(snapshots) == 2,
            ),
            self.assertRaises(KeyboardInterrupt) as raised,
        ):
            self.batch((first, second))
        self.assertEqual(raised.exception.args, ())
        self.assertNotIn(SENTINEL, str(raised.exception))
        self.assertNotIn(str(self.root), str(raised.exception))
        self.assertEqual(len(snapshots), 2)
        for snapshot in snapshots:
            self.assertFalse(snapshot.sealed)
            with self.assertRaises(ProjectBrainError):
                snapshot.read()
        self.assertFalse(self.lock.exists())
        self.assertEqual(descriptor_count(), baseline)

    def test_cancellation_cleanup_closes_each_handle_once(self) -> None:
        _, approval = self.receipt_file()
        real_close = approved_snapshot.ApprovedSnapshot.close
        close_counts: dict[int, int] = {}

        def counting_close(snapshot) -> None:
            if snapshot.sealed:
                key = id(snapshot)
                close_counts[key] = close_counts.get(key, 0) + 1
            real_close(snapshot)

        baseline = descriptor_count()
        with (
            patch.object(
                approved_snapshot.ApprovedSnapshot, "close", counting_close
            ),
            InterruptAtLine(
                worker_snapshot._capture_under_lock,
                "if not outcome.sealed or snapshot is None:",
            ),
            self.assertRaises(KeyboardInterrupt),
        ):
            self.batch((approval,))
        self.assertEqual(list(close_counts.values()), [1])
        self.assertFalse(self.lock.exists())
        self.assertEqual(descriptor_count(), baseline)

    def test_closing_a_snapshot_again_does_not_close_a_reused_descriptor(
        self,
    ) -> None:
        _, approval = self.receipt_file()
        outcome = self.batch((approval,))
        self.assertTrue(outcome.sealed, outcome.reason)
        assert outcome.bundle is not None
        bundle = outcome.bundle
        snapshot = bundle.entries[0].snapshot
        fd = snapshot.fileno()
        snapshot.close()
        other_path = self.root / "unrelated.bin"
        opened = []
        try:
            for _ in range(16):
                other_fd = os.open(other_path, os.O_RDWR | os.O_CREAT, 0o600)
                opened.append(other_fd)
                if other_fd == fd:
                    break
            self.assertIn(fd, opened)
            snapshot.close()
            bundle.close()
            for other_fd in opened:
                os.fstat(other_fd)
            os.pwrite(opened[0], b"alive", 0)
            self.assertEqual(other_path.read_bytes(), b"alive")
        finally:
            for other_fd in opened:
                os.close(other_fd)

    def test_success_and_refusal_return_descriptors_to_baseline(self) -> None:
        _, approval = self.receipt_file()
        baseline = descriptor_count()
        success = self.batch((approval,))
        self.assertTrue(success.sealed, success.reason)
        assert success.bundle is not None
        self.assertGreater(descriptor_count(), baseline)
        success.bundle.close()
        self.assertEqual(descriptor_count(), baseline)

        refused = self.batch(())
        self.assertFalse(refused.sealed)
        self.assertIsNone(refused.bundle)
        self.assertEqual(descriptor_count(), baseline)

        self.lock.write_text("pid=999999\n", encoding="utf-8")
        busy = self.batch((approval,))
        self.assertFalse(busy.sealed)
        self.assertEqual(busy.reason, REASON_LOCK_BUSY)
        self.assertEqual(descriptor_count(), baseline)
        self.lock.unlink()

        self.write("knowledge/inbox/raw.md", f"# Raw\n\n{SENTINEL}\n")
        blocked = self.batch((approval,))
        self.assertFalse(blocked.sealed)
        self.assertEqual(blocked.reason, REASON_INPUTS_BLOCKED)
        self.assertEqual(descriptor_count(), baseline)
        self.assertFalse(self.lock.exists())

    def run_with_git_lookup_only(self, approvals):
        real_run = subprocess.run
        real_popen = subprocess.Popen
        calls: list[list[str]] = []
        allowed = (
            ["git", "rev-parse", "--show-toplevel"],
            ["git", "rev-parse", "--absolute-git-dir"],
        )

        def guard(argv):
            command = list(argv)
            if command not in allowed:
                raise AssertionError("unexpected child process")
            return command

        def run(argv, *args, **kwargs):
            calls.append(guard(argv))
            return real_run(argv, *args, **kwargs)

        def popen(argv, *args, **kwargs):
            guard(argv)
            return real_popen(argv, *args, **kwargs)

        with (
            patch("subprocess.run", side_effect=run),
            patch("subprocess.Popen", side_effect=popen),
            patch("os.system", side_effect=AssertionError("child launched")),
            patch("os.fork", side_effect=AssertionError("child launched")),
        ):
            outcome = self.batch(approvals)
        return outcome, calls

    def test_success_invokes_only_bounded_git_lookup_and_no_dispatch(self) -> None:
        _, approval = self.receipt_file()
        outcome, calls = self.run_with_git_lookup_only((approval,))
        self.assertTrue(outcome.sealed, outcome.reason)
        self.assertTrue(calls)
        self.assertTrue(
            all(
                call[1:]
                in (
                    ["rev-parse", "--show-toplevel"],
                    ["rev-parse", "--absolute-git-dir"],
                )
                for call in calls
            )
        )
        assert outcome.bundle is not None
        outcome.bundle.close()

    def test_refusal_invokes_only_bounded_git_lookup_and_no_dispatch(self) -> None:
        _, approval = self.receipt_file()
        self.write("knowledge/inbox/raw.md", f"# Raw\n\n{SENTINEL}\n")
        outcome, calls = self.run_with_git_lookup_only((approval,))
        self.assertFalse(outcome.sealed)
        self.assertIsNone(outcome.bundle)
        self.assertTrue(calls)
        self.assertFalse(self.lock.exists())


if __name__ == "__main__":
    unittest.main()

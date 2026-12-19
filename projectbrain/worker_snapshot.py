"""Bounded batch capture of explicitly approved inbox receipts.

This module is an offline preparation primitive for a future background worker.
It takes an explicit tuple of :class:`~projectbrain.receipt_snapshot.ApprovedReceipt`
approvals, verifies the canonical Git worktree root and Git directory, takes
the same ``O_EXCL`` project lock the CLI uses, re-verifies the Git directory
under that lock, runs a fresh bounded inbox preflight and guard under that
lock, recomputes the uniqueness evidence and exact approval values from the
fresh scan, and seals each approved receipt through
:mod:`projectbrain.receipt_snapshot`.

A successful bundle is only a set of sealed handles for the exact approved
bytes. It is not an atomic snapshot of the repository: files are captured one
at a time under a cooperative lock, and a noncooperating writer can add another
inbox entry or rewrite an unopened file while the batch is in progress. The
fresh scan is point-in-time evidence under that lock, not proof that a receipt
is unique now. Caller approvals are explicit but are not semantic review,
authorization, read isolation, route capability, or proof that a worker ran.
The only child process this module starts is the bounded local Git lookup that
verifies the worktree root and Git directory. No harness, model, provider,
profile, route, journal, acknowledgment, network call or dispatch is started
here.

Refusals are content-free and fail closed. The root must be the real Git
worktree root; it is resolved read only before the project lock is created and
resolved again under that lock, so a non-Git directory, a subdirectory or a
repository that changed in the meantime is refused, and a root reached through
a symlink is refused by the same lock preflight the CLI applies. Captures are
bounded to at most 20 receipts and 128 KiB of declared bytes before any file is
captured. Every sealed handle obtained before a later refusal or exception is
closed, and a bundle is returned only when the whole batch succeeds. An
unsupported platform is reported as ``unsupported``; it never falls back to
writable or on-disk storage. A busy, symlinked, or otherwise unusable lock is
refused without removing a lock file this call did not create.

Cancellation and ownership limits
---------------------------------

A cancellation delivered by a Python line trace or exception after a capture
call returns closes the currently returned handle together with prior handles.
Each returned handle is closed once by identity, and closing an
``ApprovedSnapshot`` is idempotent. This is not an async-signal-safe or absolute
guarantee: an interruption inside another module before it returns a handle,
an asynchronous signal at an arbitrary bytecode, or process death can still
leave cleanup to operating-system process exit. Bundle close is retryable and
does not mark itself closed until every owned handle has been closed.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Self

from . import approved_snapshot, ingestion, receipt_snapshot, worker_reservation
from .approved_snapshot import ApprovedSnapshot
from .errors import ProjectBrainError
from .receipt_snapshot import ApprovedReceipt, ReceiptSnapshotOutcome
from .repository import Config, load_config
from .safepath import preflight_file
from .worker_reservation import (
    LOCK_NAME,
    _close_descriptor,
    _release_project_lock,
    _write_all,
)

__all__ = [
    "LOCK_NAME",
    "MAX_BATCH_BYTES",
    "MAX_BATCH_INPUTS",
    "REASON_BUDGET",
    "REASON_CAPTURE_FAILED",
    "REASON_CONFIG",
    "REASON_DUPLICATE",
    "REASON_INPUTS_BLOCKED",
    "REASON_LOCK_BUSY",
    "REASON_LOCK_UNAVAILABLE",
    "REASON_MALFORMED",
    "REASON_PRIVATE_STORAGE",
    "REASON_ROOT_INVALID",
    "REASON_SCAN_INCOMPLETE",
    "REASON_SCAN_UNAVAILABLE",
    "REASON_SEAL_UNSUPPORTED",
    "REASON_TOO_MANY",
    "REASON_TRAVERSAL_UNSUPPORTED",
    "ApprovedSnapshotBundle",
    "BatchSnapshotOutcome",
    "SealedReceipt",
    "capture_approved_batch",
]

MAX_BATCH_INPUTS = 20
MAX_BATCH_BYTES = 128 * 1024

REASON_ROOT_INVALID = "the repository root is invalid"
REASON_MALFORMED = "the approval batch is malformed"
REASON_TOO_MANY = "the approval batch exceeds the input limit"
REASON_DUPLICATE = "the approval batch contains duplicates"
REASON_BUDGET = "the approval batch exceeds the byte budget"
REASON_CONFIG = "invalid project configuration"
REASON_SCAN_UNAVAILABLE = "the inbox scan is unavailable"
REASON_SCAN_INCOMPLETE = "the inbox scan is incomplete"
REASON_INPUTS_BLOCKED = "raw or blocked inbox inputs are present"
REASON_PRIVATE_STORAGE = "private storage is present in the repository"
REASON_LOCK_BUSY = "the project lock is busy"
REASON_LOCK_UNAVAILABLE = "the project lock is unavailable"
REASON_TRAVERSAL_UNSUPPORTED = "secure directory traversal unsupported on this platform"
REASON_SEAL_UNSUPPORTED = "sealed snapshots are not supported on this platform"
REASON_CAPTURE_FAILED = "the approved receipt could not be sealed"


@dataclass(frozen=True)
class SealedReceipt:
    """One sealed receipt in an owned batch bundle."""

    path: str
    receipt_id: str
    digest: str
    size: int
    snapshot: ApprovedSnapshot

    def manifest(self) -> dict[str, object]:
        return {
            "path": self.path,
            "receipt_id": self.receipt_id,
            "digest": self.digest,
            "size": self.size,
            "sealed": self.snapshot.sealed,
        }


class ApprovedSnapshotBundle:
    """Closeable owner of all sealed snapshots in one successful batch."""

    def __init__(self, entries: tuple[SealedReceipt, ...]) -> None:
        self._entries = entries
        self._closed = False

    @property
    def entries(self) -> tuple[SealedReceipt, ...]:
        return self._entries

    @property
    def snapshots(self) -> tuple[ApprovedSnapshot, ...]:
        return tuple(entry.snapshot for entry in self._entries)

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def sealed(self) -> bool:
        return not self._closed and all(
            entry.snapshot.sealed for entry in self._entries
        )

    def manifest(self) -> dict[str, object]:
        return {
            "sealed": self.sealed,
            "closed": self._closed,
            "receipts": [entry.manifest() for entry in self._entries],
            "count": len(self._entries),
            "total_bytes": sum(entry.size for entry in self._entries),
        }

    def close(self) -> None:
        if self._closed:
            return
        for entry in self._entries:
            entry.snapshot.close()
        self._closed = True

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def __del__(self) -> None:
        self.close()


@dataclass(frozen=True)
class BatchSnapshotOutcome:
    """Result of one batch capture attempt, without raw content."""

    status: str
    reason: str = ""
    bundle: ApprovedSnapshotBundle | None = None

    @property
    def sealed(self) -> bool:
        return (
            self.status == "sealed"
            and self.bundle is not None
            and self.bundle.sealed
        )

    @property
    def blocked(self) -> bool:
        return self.status in {"blocked", "unsupported"}

    @property
    def execution_authorization(self) -> bool:
        return False

    @property
    def dispatch_ready(self) -> bool:
        return False

    @property
    def atomic_repository_snapshot(self) -> bool:
        return False

    @property
    def uniqueness_now(self) -> bool:
        return False

    @property
    def read_boundary(self) -> bool:
        return False

    @property
    def worker_run(self) -> bool:
        return False

    @property
    def route_proof(self) -> bool:
        return False

    def manifest(self) -> dict[str, object]:
        entries = self.bundle.entries if self.bundle is not None else ()
        return {
            "status": self.status,
            "reason": self.reason,
            "sealed": bool(self.bundle is not None and self.bundle.sealed),
            "receipts": [entry.manifest() for entry in entries],
            "count": len(entries),
            "total_bytes": sum(entry.size for entry in entries),
            "execution_authorization": False,
            "dispatch_ready": False,
            "atomic_repository_snapshot": False,
            "uniqueness_now": False,
            "read_boundary": False,
            "worker_run": False,
            "route_proof": False,
        }


def capture_approved_batch(
    root: Path,
    approvals: tuple[ApprovedReceipt, ...],
) -> BatchSnapshotOutcome:
    """Seal an explicit bounded tuple of approved receipts under the project lock."""
    root_path, reason = _root_path(root)
    if root_path is None:
        return BatchSnapshotOutcome("blocked", reason=reason)
    prepared, reason = _validate_approvals(approvals)
    if prepared is None:
        return BatchSnapshotOutcome("blocked", reason=reason)
    if not ingestion._secure_io_supported():
        return BatchSnapshotOutcome(
            "unsupported", reason=REASON_TRAVERSAL_UNSUPPORTED
        )
    if not approved_snapshot.memfd_supported():
        return BatchSnapshotOutcome("unsupported", reason=REASON_SEAL_UNSUPPORTED)
    return _capture_with_lock(root_path, prepared)


def _root_path(root: object) -> tuple[Path | None, str]:
    try:
        path = Path(root)
    except (TypeError, ValueError, OSError):
        return None, REASON_ROOT_INVALID
    text = str(path)
    if "\0" in text or approved_snapshot._has_surrogate(text):
        return None, REASON_ROOT_INVALID
    return path, ""


def _validate_approvals(
    approvals: object,
) -> tuple[tuple[ApprovedReceipt, ...] | None, str]:
    if not isinstance(approvals, tuple) or not approvals:
        return None, REASON_MALFORMED
    if len(approvals) > MAX_BATCH_INPUTS:
        return None, REASON_TOO_MANY
    seen_paths: set[str] = set()
    seen_ids: set[str] = set()
    total = 0
    for approval in approvals:
        if not isinstance(approval, ApprovedReceipt):
            return None, REASON_MALFORMED
        reason = receipt_snapshot._approval_reason(approval, MAX_BATCH_BYTES)
        if reason:
            return None, reason
        if not isinstance(approval.path, str):
            return None, REASON_MALFORMED
        parts = receipt_snapshot._path_parts(approval.path)
        if parts is None:
            return None, "the approved path is not normalized"
        if not parts[-1].lower().endswith(".md"):
            return None, "the approved receipt type is unknown"
        if approval.path in seen_paths or approval.receipt_id in seen_ids:
            return None, REASON_DUPLICATE
        seen_paths.add(approval.path)
        seen_ids.add(approval.receipt_id)
        total += approval.size
    if total > MAX_BATCH_BYTES:
        return None, REASON_BUDGET
    return tuple(approvals), ""


def _capture_with_lock(
    root: Path, approvals: tuple[ApprovedReceipt, ...]
) -> BatchSnapshotOutcome:
    gitdir, reason = worker_reservation._resolve_gitdir(root)
    if gitdir is None:
        return BatchSnapshotOutcome("blocked", reason=reason)
    lock = root / LOCK_NAME
    try:
        preflight_file(lock)
    except (ProjectBrainError, OSError):
        return BatchSnapshotOutcome("blocked", reason=REASON_LOCK_UNAVAILABLE)
    fd = -1
    identity: os.stat_result | None = None
    try:
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            return BatchSnapshotOutcome("blocked", reason=REASON_LOCK_BUSY)
        except OSError:
            return BatchSnapshotOutcome("blocked", reason=REASON_LOCK_UNAVAILABLE)
        try:
            identity = os.fstat(fd)
            os.fchmod(fd, 0o600)
            _write_all(fd, f"pid={os.getpid()}\n".encode("ascii"))
        except OSError:
            return BatchSnapshotOutcome("blocked", reason=REASON_LOCK_UNAVAILABLE)
        return _capture_under_lock(root, gitdir, approvals)
    finally:
        _close_descriptor(fd)
        if identity is not None:
            _release_project_lock(lock, identity)


def _capture_under_lock(
    root: Path,
    gitdir: Path,
    approvals: tuple[ApprovedReceipt, ...],
) -> BatchSnapshotOutcome:
    current, reason = worker_reservation._resolve_gitdir(root)
    if current is None:
        return BatchSnapshotOutcome("blocked", reason=reason)
    if current != gitdir:
        return BatchSnapshotOutcome(
            "blocked", reason=worker_reservation.REASON_STATE_CHANGED
        )
    try:
        config: Config = load_config(root)
    except (ProjectBrainError, OSError):
        return BatchSnapshotOutcome("blocked", reason=REASON_CONFIG)
    inbox_path = f"{config.knowledge_path}/inbox"
    scan, reason = _fresh_guard(root, config)
    if scan is None:
        return BatchSnapshotOutcome("blocked", reason=reason)
    prepared: list[ApprovedReceipt] = []
    for approval in approvals:
        fresh, reason = _fresh_approval(scan, approval)
        if fresh is None:
            return BatchSnapshotOutcome("blocked", reason=reason)
        prepared.append(fresh)

    entries: list[SealedReceipt] = []
    owned: list[ApprovedSnapshot] = []
    used = 0
    outcome: ReceiptSnapshotOutcome | None = None
    try:
        for approval in prepared:
            remaining = MAX_BATCH_BYTES - used
            outcome = receipt_snapshot.capture_approved_receipt(
                root, approval, inbox_path=inbox_path, max_bytes=remaining
            )
            snapshot = outcome.snapshot
            if snapshot is not None:
                owned.append(snapshot)
            if not outcome.sealed or snapshot is None:
                _close_captured(owned, outcome)
                status = (
                    "unsupported" if outcome.status == "unsupported" else "blocked"
                )
                return BatchSnapshotOutcome(
                    status, reason=outcome.reason or REASON_CAPTURE_FAILED
                )
            if (
                outcome.path != approval.path
                or outcome.receipt_id != approval.receipt_id
                or outcome.digest != approval.digest
                or outcome.size != approval.size
            ):
                _close_captured(owned, outcome)
                return BatchSnapshotOutcome(
                    "blocked", reason=REASON_CAPTURE_FAILED
                )
            entries.append(
                SealedReceipt(
                    approval.path,
                    approval.receipt_id,
                    approval.digest,
                    approval.size,
                    snapshot,
                )
            )
            used += approval.size
        return BatchSnapshotOutcome(
            "sealed", bundle=ApprovedSnapshotBundle(tuple(entries))
        )
    except BaseException:
        _close_captured(owned, outcome)
        raise


def _fresh_guard(
    root: Path, config: Config
) -> tuple[ingestion.InboxPreflight | None, str]:
    try:
        scan = ingestion.classify_inbox(root, config)
    except (ProjectBrainError, OSError):
        return None, REASON_SCAN_UNAVAILABLE
    if not scan.complete:
        return None, REASON_SCAN_INCOMPLETE
    raw = sum(1 for item in scan.inputs if item.kind == "raw")
    blocked = sum(1 for item in scan.inputs if item.blocked)
    if raw or blocked:
        return None, REASON_INPUTS_BLOCKED
    try:
        (root / ingestion.PRIVATE_DIR).lstat()
    except (FileNotFoundError, NotADirectoryError):
        return scan, ""
    except OSError:
        return None, REASON_PRIVATE_STORAGE
    return None, REASON_PRIVATE_STORAGE


def _fresh_approval(
    scan: ingestion.InboxPreflight, approval: ApprovedReceipt
) -> tuple[ApprovedReceipt | None, str]:
    matches = [
        item
        for item in scan.inputs
        if item.kind == "receipt" and item.input_id == approval.receipt_id
    ]
    if len(matches) != 1:
        return None, "the approved receipt id was not observed once in the inbox"
    record = matches[0]
    if record.path != approval.path:
        return None, "the approved path does not match the fresh inbox scan"
    if record.status != "pending":
        return None, "the approved receipt is not pending"
    if record.digest != approval.digest:
        return None, "the approved receipt no longer matches the approved digest"
    if record.size != approval.size:
        return None, "the approved receipt no longer matches the approved size"
    fresh = ingestion.receipt_uniqueness(scan, approval.receipt_id)
    if not fresh.complete:
        return None, "the uniqueness evidence is incomplete"
    if fresh.occurrences != 1:
        return None, "the approved receipt id is not unique in the inbox"
    if fresh.digest != approval.digest:
        return None, "the uniqueness evidence does not match the approved digest"
    if fresh != approval.uniqueness:
        return None, "the uniqueness evidence changed since approval"
    return (
        ApprovedReceipt(
            approval.path,
            approval.receipt_id,
            approval.digest,
            approval.size,
            fresh,
        ),
        "",
    )


def _close_captured(
    owned: list[ApprovedSnapshot],
    outcome: ReceiptSnapshotOutcome | None,
) -> None:
    snapshots = list(owned)
    if outcome is not None and outcome.snapshot is not None:
        snapshots.append(outcome.snapshot)
    seen: set[int] = set()
    for snapshot in snapshots:
        identity = id(snapshot)
        if identity in seen:
            continue
        seen.add(identity)
        try:
            snapshot.close()
        except OSError:
            pass

"""Sealed snapshots of one explicitly approved inbox receipt (PB-011).

This module is a narrow prerequisite for the private-inbox isolation work. It
captures the exact bytes of one receipt that a caller has explicitly
approved, seals them in an anonymous memory file, and classifies the captured
bytes with the receipt rules that the inbox scan already uses. It does not
launch a harness, call a model, read or write a user profile, journal the
input, acknowledge it, or archive it.

A sealed result is a statement about bytes
------------------------------------------

A successful capture returns the status ``sealed`` and a sealed memory
handle. That result says one thing: the bytes behind the approved path were
read, they hash to the approved digest, they have the approved size, and
they classify as a pending receipt under the rules the inbox scan uses. It
says nothing about whether that receipt may be processed, dispatched or
handed to a model, and it is not an authorization to do so. The only
positive result is :attr:`ReceiptSnapshotOutcome.sealed`, and
:attr:`ReceiptSnapshotOutcome.dispatch_ready` is always ``False``.

Approval is explicit
--------------------

The caller passes an :class:`ApprovedReceipt` that names one path, one stable
receipt ID, one SHA-256 digest, one byte size and the uniqueness evidence
for that receipt ID. Nothing is discovered. The module never lists a
directory, never selects an input, and never treats a ``capture-*.md`` file
name as consent. A file name is only used to classify bytes that the caller
already approved. An approval without a digest or a size is not expressible,
so bytes that were never reviewed cannot be sealed.

Uniqueness is an attestation, not an observation
------------------------------------------------

A capture reads exactly one file, so it cannot know that a second inbox
entry carries the same receipt ID. The approval therefore carries
:class:`~projectbrain.ingestion.UniquenessEvidence` that a host collected
from an inbox scan. The evidence is validated for shape and for consistency
with the approval: it has to name the same receipt ID, come from a complete
scan, report exactly one occurrence, and carry the digest of that one entry.
An approval without usable evidence is refused.

The evidence is point-in-time and forgeable. It describes the inbox as the
host saw it, not as it is now, and a caller that never scanned can still
construct one. A capture therefore proves that the approval carried a
well-formed attestation, and nothing more.

Nothing here prevents a second inbox entry from reusing the receipt
identity, and neither a journal claim nor a cooperative lock prevents it. A
claim records that one route intends to process one receipt; it does not
remove other entries and it does not stop any writer from adding one later.
A cooperative lock binds only the processes that take it, so it is a
coordination aid and not an enforcement boundary. The identity window is
closed by design, not by bookkeeping, and that design does not exist yet.
Closing it requires a digest-bound identity, so that the approval digest has
to match the bytes that are actually applied, together with a safe route
design that takes ownership of the receipt atomically before it is
processed. This module implements no claim, no lock, no quarantine and no
apply step, so it makes no claim of an automatic atomic apply. It is a
prerequisite for such a route, not the route.

Isolation
---------

Only the approved file is read. The path has to be inside the configured
inbox, and every component of it is opened descriptor relative with
``O_DIRECTORY|O_NOFOLLOW|O_CLOEXEC`` before the final entry is opened with
``O_NOFOLLOW|O_NONBLOCK|O_CLOEXEC``. Each step compares the identity that
``stat`` reported with the identity of the descriptor that was actually
opened, so a component that is replaced in between is refused instead of
followed. The final entry has to be a regular file and is read within a
bounded size. The traversal below the inbox root is as deep as the inbox
scan walks, so an approved path cannot open more directories than a scan
would. Private storage, the staging and archive copies, the journal, and
every other inbox entry stay untouched: the traversal opens the approved
path and nothing else.

Exclusions are stricter than the inbox scan
-------------------------------------------

The capture is stricter than the inbox scan, and the asymmetry fails closed.
The scan walks every directory below the inbox root and accepts ``.md`` and
``.txt`` files. The capture refuses an approved path when any component
matches the repository exclusion names, looks like a secret name, or carries
the curation manifest prefix, and it applies the discovery exclusion names to
every component below the inbox root. It also refuses a file whose name is
not a ``.md`` file. An entry that the scan reports can therefore still be
refused here, with the reason "the approved path is excluded" or "the
approved receipt type is unknown". The asymmetry only removes candidates: it
never widens what the scan refuses, and an excluded path is never opened.

The captured bytes are classified with the existing rules in
:mod:`projectbrain.ingestion`, so a file that only looks like a receipt, a
raw drop that carries a receipt name, a receipt whose captured identity
differs from the approved one, and a receipt that is already processed are
refused with the same content-free reason the inbox scan uses. The digest and
the size of the approval are checked against the captured bytes, so a
replacement that happens before the descriptor is opened cannot pass as the
approved version.

Failure is closed
-----------------

Every refusal returns an outcome with a content-free reason. No raw bytes, no
receipt body and no file name of another inbox entry appears in a reason, in
a manifest or in an exception. The only way to observe the captured bytes is
the sealed handle that a successful capture returns. An unsupported platform
is reported as ``unsupported`` and never falls back to a writable or an
on-disk copy.

The size limit is hard. A caller cannot raise it: the effective limit is
the smaller of the requested limit and :data:`MAX_RECEIPT_BYTES`.

Known races that this primitive does not remove
-----------------------------------------------

* A file replaced *before* its descriptor is opened is indistinguishable from
  a file that was edited earlier. The snapshot then describes the new bytes.
  Only the approved digest and size detect that, so an approval has to carry
  the digest of the reviewed version.
* A replacement that reuses the inode number and lands inside the same
  filesystem timestamp tick is not detected by the metadata comparison. The
  digest comparison is the authority.
* A file rewritten in place while it is read can yield a torn mixture of old
  and new bytes. The post-read ``fstat`` catches a changed size, inode or
  timestamp; an adversary who restores every timestamp is not detected by
  metadata alone. The digest comparison is the remaining authority.
* A hard link to a private file inside the inbox is a regular file with a
  permitted name. Link targets are not resolved, so the path policy is the
  only control.
* A second entry that copies the receipt identity after the host collected
  the uniqueness evidence is not detected here, and neither a journal claim
  nor a cooperative lock inside this module detects it either. The evidence
  is point-in-time and forgeable, so the digest-bound identity and the safe
  route design remain required.
* The snapshot proves what was read. It does not prove that the receipt was
  reviewed, that the approval was semantic, that the receipt is not a
  duplicate of another inbox entry at this moment, that the receipt may be
  processed, or that any harness boundary holds.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

from . import approved_snapshot, ingestion
from .approved_snapshot import ApprovedSnapshot
from .discovery import EXCLUSION_REASONS
from .errors import ProjectBrainError
from .ingestion import UniquenessEvidence
from .repository import (
    CURATION_MANIFEST_PREFIX,
    EXCLUDED,
    MAX_DEPTH,
    load_config,
    secret_name,
)
from .safepath import path_is_escaping

__all__ = [
    "MAX_INBOX_DEPTH",
    "MAX_RECEIPT_BYTES",
    "ApprovedReceipt",
    "ReceiptSnapshotOutcome",
    "UniquenessEvidence",
    "capture_approved_receipt",
]

MAX_RECEIPT_BYTES = 1_000_000

# The inbox scan walks at most this many levels below the inbox root, so an
# approved path is not allowed to open a deeper chain than a scan would.
MAX_INBOX_DEPTH = min(ingestion.MAX_INBOX_DEPTH, MAX_DEPTH)

_REPOSITORY_EXCLUDED = frozenset(part.casefold() for part in EXCLUDED)
_DISCOVERY_EXCLUDED = frozenset(
    _REPOSITORY_EXCLUDED | {part.casefold() for part in EXCLUSION_REASONS}
)
_MANIFEST_PREFIX = CURATION_MANIFEST_PREFIX.casefold()

_SHA256 = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True)
class ApprovedReceipt:
    """Explicit caller approval for one receipt version.

    The five values belong together. A path without a digest and a size is
    not a reviewed approval, an ID without a digest is not a version, and an
    approval without uniqueness evidence carries no attestation about a
    second entry that reuses the same receipt ID.
    """

    path: str
    receipt_id: str
    digest: str
    size: int
    uniqueness: UniquenessEvidence


@dataclass(frozen=True)
class ReceiptSnapshotOutcome:
    """Result of one capture attempt, without raw content.

    The only positive status is ``sealed``. It reports that bytes were
    sealed, not that the receipt is eligible, authorized or dispatchable,
    and the outcome carries no eligibility signal at all.
    """

    status: str
    path: str
    receipt_id: str | None = None
    digest: str | None = None
    size: int | None = None
    reason: str = ""
    snapshot: ApprovedSnapshot | None = None

    @property
    def sealed(self) -> bool:
        """Report whether the approved bytes were sealed.

        This is a statement about bytes: the digest, the size and the
        classification matched the approval. It is not an eligibility or an
        authorization signal.
        """
        return self.status == "sealed"

    @property
    def blocked(self) -> bool:
        return self.status in {"blocked", "unsupported"}

    @property
    def dispatch_ready(self) -> bool:
        """Report whether this outcome may be dispatched.

        It never may. A sealed snapshot proves which bytes were sealed and
        that the host attested the receipt identity as unique at scan time.
        It does not prove eligibility, it does not prove uniqueness now, and
        it does not authorize processing. The route that dispatches the
        receipt owns that decision and has to close the identity window
        itself.
        """
        return False

    def manifest(self) -> dict[str, object]:
        return {
            "status": self.status,
            "path": self.path,
            "receipt_id": self.receipt_id,
            "digest": self.digest,
            "size": self.size,
            "reason": self.reason,
            "sealed": bool(self.snapshot is not None and self.snapshot.sealed),
            "dispatch_ready": self.dispatch_ready,
        }


def capture_approved_receipt(
    root: Path,
    approval: ApprovedReceipt,
    *,
    inbox_path: str | None = None,
    max_bytes: int = MAX_RECEIPT_BYTES,
) -> ReceiptSnapshotOutcome:
    """Capture one explicitly approved receipt into a sealed snapshot.

    `approval` names one path, one receipt ID, one digest, one size and the
    host-collected uniqueness evidence for that receipt ID. The capture
    succeeds only when the bytes behind that path still hold that exact
    version, still classify as a receipt, and the approval carries a
    well-formed uniqueness attestation for that receipt ID.

    A successful capture is a sealed set of bytes. It is not a statement
    that the receipt is eligible, authorized or dispatchable, and it does
    not claim, journal or apply anything.

    `inbox_path` is the repository-relative inbox directory. When it is not
    given, the inbox of the project configuration is used, and only the
    project configuration is read to find it. The approval is refused when
    the path is not inside that inbox.

    `max_bytes` may lower the size limit but never raise it: the effective
    limit is the smaller of the requested limit and `MAX_RECEIPT_BYTES`.
    """
    if not isinstance(approval, ApprovedReceipt):
        raise TypeError("an explicit ApprovedReceipt approval is required")
    path = approval.path if isinstance(approval.path, str) else ""
    try:
        root = Path(root)
    except (TypeError, ValueError, OSError):
        return ReceiptSnapshotOutcome(
            "blocked", path, reason="the repository root is invalid"
        )
    root_text = str(root)
    if "\0" in root_text or approved_snapshot._has_surrogate(root_text):
        return ReceiptSnapshotOutcome(
            "blocked", path, reason="the repository root is invalid"
        )
    if not isinstance(max_bytes, int) or isinstance(max_bytes, bool) or max_bytes < 0:
        return ReceiptSnapshotOutcome(
            "blocked", path, reason="the size limit is invalid"
        )
    limit = min(max_bytes, MAX_RECEIPT_BYTES)
    reason = _approval_reason(approval, limit)
    if reason:
        return ReceiptSnapshotOutcome("blocked", path, reason=reason)

    parts = _path_parts(path)
    if parts is None:
        return ReceiptSnapshotOutcome(
            "blocked", path, reason="the approved path is not normalized"
        )
    if inbox_path is None:
        try:
            config = load_config(root)
        except ProjectBrainError:
            return ReceiptSnapshotOutcome(
                "blocked", path, reason="invalid project configuration"
            )
        inbox_path = f"{config.knowledge_path}/inbox"
    inbox = _inbox_parts(inbox_path)
    if inbox is None:
        return ReceiptSnapshotOutcome(
            "blocked", path, reason="the inbox path is invalid"
        )
    if _excluded(parts, inbox):
        return ReceiptSnapshotOutcome(
            "blocked", path, reason="the approved path is excluded"
        )
    if len(parts) <= len(inbox) or parts[: len(inbox)] != inbox:
        return ReceiptSnapshotOutcome(
            "blocked", path, reason="the approved path is outside the configured inbox"
        )
    if len(parts) - len(inbox) > MAX_INBOX_DEPTH:
        return ReceiptSnapshotOutcome(
            "blocked", path, reason="the approved path exceeds the inbox depth limit"
        )
    if not parts[-1].lower().endswith(".md"):
        return ReceiptSnapshotOutcome(
            "blocked", path, reason="the approved receipt type is unknown"
        )
    if not ingestion._secure_io_supported():
        return ReceiptSnapshotOutcome(
            "unsupported", path,
            reason="secure directory traversal unsupported on this platform",
        )
    if not approved_snapshot.memfd_supported():
        return ReceiptSnapshotOutcome(
            "unsupported", path,
            reason="sealed snapshots are not supported on this platform",
        )

    data, info, read_reason = approved_snapshot._read_approved(
        root, parts, limit
    )
    if data is None or info is None:
        return ReceiptSnapshotOutcome(
            "blocked", path,
            reason=read_reason or "the approved receipt is unavailable",
        )

    digest = hashlib.sha256(data).hexdigest()
    if digest != approval.digest:
        return ReceiptSnapshotOutcome(
            "blocked", path,
            reason="the approved receipt no longer matches the approved digest",
        )
    if len(data) != approval.size:
        return ReceiptSnapshotOutcome(
            "blocked", path,
            reason="the approved receipt no longer matches the approved size",
        )

    record = ingestion.classify_bytes(path, parts[-1], data, digest, len(data))
    reason = _capture_reason(record, approval)
    if reason:
        return ReceiptSnapshotOutcome("blocked", path, reason=reason)
    if not _name_matches_id(parts[-1], approval.receipt_id):
        return ReceiptSnapshotOutcome(
            "blocked", path,
            reason="the approved receipt name does not match the approved receipt id",
        )

    try:
        fd = approved_snapshot.sealed_bytes_fd(data)
    except OSError as exc:
        return ReceiptSnapshotOutcome(
            "unsupported", path, reason=_seal_reason(exc)
        )
    snapshot = ApprovedSnapshot(
        path, digest, len(data), info.st_dev, info.st_ino, fd
    )
    return ReceiptSnapshotOutcome(
        "sealed", path, approval.receipt_id, digest, len(data), "", snapshot
    )


def _approval_reason(approval: ApprovedReceipt, limit: int) -> str:
    if (
        not isinstance(approval.receipt_id, str)
        or not ingestion.RECEIPT_ID.fullmatch(approval.receipt_id)
    ):
        return "the approved receipt id is invalid"
    if not isinstance(approval.digest, str) or not _SHA256.fullmatch(approval.digest):
        return "the approved digest is invalid"
    if (
        not isinstance(approval.size, int)
        or isinstance(approval.size, bool)
        or approval.size < 0
    ):
        return "the approved size is invalid"
    if approval.size > limit:
        return "the approved receipt exceeds the size limit"
    return _uniqueness_reason(approval)


def _uniqueness_reason(approval: ApprovedReceipt) -> str:
    """Report why the host uniqueness evidence does not attest this receipt.

    The evidence is validated, not believed: it has to name the approved
    receipt ID, come from a complete scan, report exactly one occurrence and
    carry the digest of that one occurrence. Anything else is refused.
    """
    evidence = approval.uniqueness
    if not isinstance(evidence, UniquenessEvidence):
        return "the uniqueness evidence is missing"
    if evidence.receipt_id != approval.receipt_id:
        return "the uniqueness evidence names another receipt id"
    if not evidence.complete:
        return "the uniqueness evidence is incomplete"
    if evidence.occurrences < 1:
        return "the approved receipt id was not observed in the inbox"
    if evidence.occurrences > 1:
        return "the approved receipt id is not unique in the inbox"
    if evidence.digest != approval.digest:
        return "the uniqueness evidence does not match the approved digest"
    return ""


def _path_parts(relative: str) -> tuple[str, ...] | None:
    if not relative or relative != relative.strip():
        return None
    if "\\" in relative:
        return None
    if path_is_escaping(relative):
        return None
    parts = tuple(relative.split("/"))
    if any(part in {"", ".", ".."} for part in parts):
        return None
    if any(ord(char) < 32 or ord(char) == 127 for char in relative):
        return None
    return parts


def _inbox_parts(inbox_path: str) -> tuple[str, ...] | None:
    if not isinstance(inbox_path, str):
        return None
    text = inbox_path.replace("\\", "/").strip("/")
    if not text:
        return None
    parts = tuple(text.split("/"))
    if any(part in {"", ".", ".."} for part in parts):
        return None
    if parts[-1] != "inbox":
        return None
    return parts


def _excluded(parts: tuple[str, ...], inbox: tuple[str, ...]) -> bool:
    """Report whether a path component is excluded by policy.

    The repository exclusions, the secret-name rule and the curation
    manifest prefix apply to every component, so a private or generated
    location is refused wherever it appears. The discovery exclusions apply
    to everything below the inbox root, because that is the tree the inbox
    scan walks. Every comparison is case-folded, so a differently spelled
    directory does not slip past the rule it belongs to.
    """
    for index, part in enumerate(parts):
        folded = part.casefold()
        if folded in _REPOSITORY_EXCLUDED or secret_name(part):
            return True
        if folded.startswith(_MANIFEST_PREFIX):
            return True
        if index >= len(inbox) and folded in _DISCOVERY_EXCLUDED:
            return True
    return False


def _capture_reason(record: ingestion.InboxInput, approval: ApprovedReceipt) -> str:
    """Report why captured bytes are not an approved receipt."""
    if record.status == "blocked":
        return record.reason or "the approved receipt is not valid"
    if record.kind != "receipt":
        return "the approved receipt is not a receipt"
    if record.input_id != approval.receipt_id:
        return "the approved receipt id does not match the captured receipt"
    if record.status != "pending":
        return "the approved receipt is not pending"
    return ""


def _name_matches_id(name: str, receipt_id: str) -> bool:
    """Refuse a receipt name that points at another receipt identity.

    A name that follows the ``capture-<uuid>.md`` convention has to carry
    the approved identity. A name that does not follow the convention is
    classified by its content only, exactly like the inbox scan does.
    """
    stem = name[:-3] if name.lower().endswith(".md") else name
    if stem.startswith("capture-"):
        return stem == receipt_id
    return True


def _seal_reason(exc: OSError) -> str:
    if len(exc.args) > 1 and isinstance(exc.args[1], str):
        return exc.args[1]
    return "the snapshot could not be sealed"

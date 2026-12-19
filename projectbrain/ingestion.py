"""Bounded inbox input classification and stable ID/digest preflight (PB-008).

Legacy capture receipts keep their capture-UUID identity. Raw drops receive a
path-derived stable ID and a content digest, remain pending for a separate
consent and staging flow, and are never selected by the legacy receipt path.
Unsafe inputs are blocked individually with content-free reasons.

Private staged copies are never overwritten. An existing copy is reused only
when it still holds the exact version and passes the same chain, permission
and Git checks as the digest-keyed name, and an interrupted partial copy is
reported for operator review instead of being replaced.

Every read of a private staged copy requires a private, regular file and
checks the identity of the entry before and after the read. A copy that is
widened or swapped while it is read fails closed instead of being used, and
the permissions of an untrusted copy are never changed.

An existing private directory is used only when it is private. Its mode is
never changed: a staging or archive directory that is readable by group or
others fails closed instead of being repaired.

Bytes that were read elsewhere are classified by :func:`classify_bytes`, so
a snapshot of one file and the inbox scan describe that file the same way.
The duplicate scan stays with the scan: one file cannot know that another
entry carries the same receipt ID. A host that needs that knowledge asks
for it with :func:`receipt_uniqueness`, which reports what one scan observed
and marks the evidence incomplete when the scan was truncated or left a
receipt ID unresolved.

The Git checks that confirm private storage is untracked and ignored run with
a copy of the ambient environment from which the variables that redirect Git
at another repository, index or object store and the variables that inject
Git configuration are removed. They therefore always inspect the repository
that contains the worktree, and no process-global environment is changed.
"""

from __future__ import annotations

import errno
import hashlib
import os
import re
import stat as stat_module
import subprocess
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from itertools import islice
from pathlib import Path

from . import repository
from .errors import ProjectBrainError, git_environment
from .repository import Config, check_config
from .safepath import path_is_escaping, preflight_file, safe_relative
from .validation import metadata

__all__ = [
    "LOCAL_DESTINATION",
    "MAX_INBOX_DEPTH",
    "MAX_INBOX_ENTRIES",
    "MAX_INPUT_BYTES",
    "PRIVATE_ARCHIVE_DIR",
    "PRIVATE_DIR",
    "PRIVATE_IGNORE_RULE",
    "PRIVATE_INBOX",
    "PRIVATE_STAGING_DIR",
    "ArchivePreflight",
    "InboxInput",
    "InboxPreflight",
    "InputApproval",
    "PrivateStoragePreflight",
    "RawAccessDecision",
    "StagingResult",
    "UniquenessEvidence",
    "archive_relative_path",
    "classify_bytes",
    "classify_inbox",
    "git_environment",
    "legacy_staged_relative_path",
    "preflight_archive",
    "preflight_inbox",
    "preflight_private_storage",
    "preflight_raw_access",
    "private_directory_error",
    "private_ignore_reason",
    "raw_input_id",
    "receipt_uniqueness",
    "stage_raw_input",
    "staged_relative_path",
    "store_private_intake",
    "verify_input_digest",
]

MAX_INBOX_ENTRIES = 5000
MAX_INBOX_DEPTH = 12
MAX_INPUT_BYTES = 1_000_000
PRIVATE_DIR = ".projectbrain-private"
PRIVATE_IGNORE_RULE = f"{PRIVATE_DIR}/"
PRIVATE_INBOX = ".projectbrain-private/inbox"
PRIVATE_STAGING_DIR = ".projectbrain-private/inbox/staging"
PRIVATE_ARCHIVE_DIR = ".projectbrain-private/inbox/archive"
LOCAL_DESTINATION = "local"
GIT_TIMEOUT_SECONDS = 15.0
MAX_DESTINATION_CHARS = 512
ALLOWED_SUFFIXES = frozenset({".md", ".txt"})
RECEIPT_ID = re.compile(r"capture-[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_INPUT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_DIR_FLAGS = ("O_DIRECTORY", "O_NOFOLLOW", "O_NONBLOCK", "O_CLOEXEC")
_STAGED_MATCH = "match"
_STAGED_PARTIAL = "partial"
_STAGED_DIFFERENT = "different"
_STAGED_UNSAFE = "unsafe"
_PRIVATE_MODE_MASK = 0o077


@dataclass(frozen=True)
class InboxInput:
    path: str
    kind: str
    status: str
    input_id: str | None
    digest: str | None
    reason: str = ""
    size: int | None = None

    @property
    def blocked(self) -> bool:
        return self.status == "blocked"

    @property
    def eligible_for_model(self) -> bool:
        return self.kind == "receipt" and self.status == "pending"


@dataclass(frozen=True)
class InboxPreflight:
    inputs: tuple[InboxInput, ...] = ()
    complete: bool = True
    truncated: bool = False
    reason: str = ""
    bounds: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class UniquenessEvidence:
    """Host-observed evidence that one receipt ID occurs once in the inbox.

    The evidence is a point-in-time attestation that a host collected from
    an inbox scan. It records how many inbox entries carried the receipt ID,
    the digest of that entry when there is exactly one, and whether the scan
    was complete. A truncated scan cannot attest that no other entry carries
    the same receipt ID, so it is reported as incomplete.

    The evidence is a claim, not a proof. A caller that never scanned can
    still build one, so every consumer has to treat it as an attestation and
    has to keep the race it describes in view. The constructor checks only
    the shape and internal consistency of the claim; it does not authenticate
    who collected it.
    """

    receipt_id: str
    occurrences: int
    digest: str | None = None
    complete: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.receipt_id, str):
            raise TypeError("receipt_id must be text")
        if not RECEIPT_ID.fullmatch(self.receipt_id):
            raise ValueError("receipt_id must be a receipt id")
        if not isinstance(self.occurrences, int) or isinstance(
            self.occurrences, bool
        ):
            raise TypeError("occurrences must be a count")
        if self.occurrences < 0:
            raise ValueError("occurrences must be a non-negative count")
        if not isinstance(self.complete, bool):
            raise TypeError("complete must be a boolean")
        if self.digest is not None and not isinstance(self.digest, str):
            raise TypeError("digest must be text")
        if self.digest is not None and not _SHA256.fullmatch(self.digest):
            raise ValueError("digest must be a lowercase sha-256 hex digest")
        if self.digest is not None and self.occurrences != 1:
            raise ValueError("digest requires exactly one occurrence")
        if self.occurrences == 1 and self.digest is None:
            object.__setattr__(self, "complete", False)


@dataclass(frozen=True)
class InputApproval:
    """Explicit operator approval for one input version and destination."""

    input_id: str
    digest: str
    destination: str


@dataclass(frozen=True)
class RawAccessDecision:
    approved: bool
    input_id: str | None
    digest: str | None
    destination: str | None = None
    reason: str = ""

    @property
    def blocked(self) -> bool:
        return not self.approved

    def manifest(self) -> dict[str, object]:
        return {
            "approved": self.approved,
            "input_id": self.input_id,
            "digest": self.digest,
            "destination": self.destination,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class PrivateStoragePreflight:
    ok: bool
    reason: str = ""
    staging_dir: str = PRIVATE_STAGING_DIR
    archive_dir: str = PRIVATE_ARCHIVE_DIR

    @property
    def blocked(self) -> bool:
        return not self.ok

    def manifest(self) -> dict[str, object]:
        return {
            "ok": self.ok,
            "staging_dir": self.staging_dir,
            "archive_dir": self.archive_dir,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class StagingResult:
    status: str
    input_id: str | None
    digest: str | None
    size: int | None
    source_path: str | None
    staged_path: str | None
    reason: str = ""

    @property
    def ok(self) -> bool:
        return self.status == "staged"

    @property
    def blocked(self) -> bool:
        return not self.ok

    def manifest(self) -> dict[str, object]:
        return {
            "status": self.status,
            "input_id": self.input_id,
            "digest": self.digest,
            "size": self.size,
            "source_path": self.source_path,
            "staged_path": self.staged_path,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class ArchivePreflight:
    ok: bool
    input_id: str | None
    digest: str | None
    staged_path: str | None
    archive_path: str | None
    size: int | None = None
    action: str = "archive"
    reason: str = ""
    staged_identity: tuple[int, int] | None = None

    @property
    def blocked(self) -> bool:
        return not self.ok

    def manifest(self) -> dict[str, object]:
        return {
            "ok": self.ok,
            "action": self.action,
            "input_id": self.input_id,
            "digest": self.digest,
            "size": self.size,
            "staged_path": self.staged_path,
            "archive_path": self.archive_path,
            "reason": self.reason,
        }


def raw_input_id(relative_path: str) -> str:
    """Stable ID for a path-derived input; content changes keep this ID."""
    digest = hashlib.sha256(os.fsencode(relative_path)).hexdigest()
    return f"raw-{digest[:32]}"


def staged_relative_path(input_id: str, digest: str, suffix: str) -> str:
    """Private staging path keyed by input ID and the full content digest."""
    return f"{PRIVATE_STAGING_DIR}/{input_id}-{digest}{suffix}"


def legacy_staged_relative_path(input_id: str, suffix: str) -> str:
    """Staging path used before versions were digest-keyed; read only."""
    return f"{PRIVATE_STAGING_DIR}/{input_id}{suffix}"


def archive_relative_path(input_id: str, digest: str, suffix: str) -> str:
    """Private archive path keyed by input ID and the full content digest."""
    return f"{PRIVATE_ARCHIVE_DIR}/{input_id}-{digest}{suffix}"


def classify_inbox(
    root: Path,
    config: Config,
    expected_digests: Mapping[str, str] | None = None,
) -> InboxPreflight:
    """Classify bounded inbox entries without following containment escapes."""
    config = check_config(root, config)
    bounds = _bounds()
    if not _secure_io_supported():
        return InboxPreflight(
            complete=False,
            reason="secure directory traversal unsupported on this platform",
            bounds=bounds,
        )
    inbox = root / config.knowledge_path / "inbox"
    preflight_file(inbox / "SCHEMA.md")
    parts = (*Path(config.knowledge_path).parts, "inbox")
    inbox_fd, error = _open_directory_path(root, parts)
    if inbox_fd is None:
        if error == "missing":
            return InboxPreflight(bounds=bounds)
        return InboxPreflight(complete=False, reason=error, bounds=bounds)
    state: dict[str, object] = {
        "records": [],
        "visited": 0,
        "truncated": False,
        "reason": "",
        "stop": False,
    }
    try:
        _walk_directory(inbox_fd, parts, 0, bounds, state)
    finally:
        os.close(inbox_fd)
    records = state["records"]
    assert isinstance(records, list)
    if expected_digests:
        records = [_check_expected(record, expected_digests) for record in records]
    records = _mark_duplicates(records)
    truncated = bool(state["truncated"])
    reason = str(state["reason"])
    return InboxPreflight(
        inputs=tuple(sorted(records, key=lambda item: item.path)),
        complete=not truncated and not reason,
        truncated=truncated,
        reason=reason,
        bounds=bounds,
    )


def preflight_inbox(
    root: Path,
    config: Config,
    expected_digests: Mapping[str, str] | None = None,
) -> InboxPreflight:
    return classify_inbox(root, config, expected_digests)


def classify_bytes(
    relative: str,
    name: str,
    data: bytes,
    digest: str | None = None,
    size: int | None = None,
) -> InboxInput:
    """Classify already-read bytes with the inbox receipt rules.

    The branches are the ones the inbox scan uses, so bytes that were read
    somewhere else are described exactly like the scan describes them. The
    path policy, the extension check and the size bound stay with the
    caller, because they are properties of the entry and not of its bytes.

    `relative` is the display path of the entry and `name` its file name.
    The duplicate scan is not part of this function: a single file cannot
    know that another entry carries the same receipt ID.
    """
    if digest is None:
        digest = hashlib.sha256(data).hexdigest()
    if size is None:
        size = len(data)
    if data.startswith((b"\xff\xfe", b"\xfe\xff", b"\x00\x00\xfe\xff")):
        return InboxInput(relative, "raw", "blocked", raw_input_id(relative),
                          digest, "unsupported encoding", size)
    if b"\x00" in data:
        return InboxInput(relative, "raw", "blocked", raw_input_id(relative),
                          digest, "binary input", size)
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return InboxInput(relative, "raw", "blocked", raw_input_id(relative),
                          digest, "unsupported encoding", size)
    if _receipt_name_hint(name) == "receipt":
        return _classify_receipt(relative, text, digest, size)
    if Path(name).suffix.lower() == ".md":
        try:
            meta = metadata(text)
        except ProjectBrainError:
            meta = None
        if meta is not None and meta.get("type") == "capture":
            return _classify_receipt(relative, text, digest, size, meta)
        if meta is None and _explicit_capture_type(text):
            return _classify_receipt(relative, text, digest, size)
    return InboxInput(relative, "raw", "pending", raw_input_id(relative),
                      digest, "", size)


def receipt_uniqueness(preflight: InboxPreflight, receipt_id: str) -> UniquenessEvidence:
    """Report the host-observed uniqueness of one receipt ID.

    The count comes from a scan of the inbox, so the scan stays with the
    host and the caller never has to trust a second, hidden read. A scan
    that was truncated or that failed cannot attest that no other entry
    carries the same receipt ID, and neither can a scan that contains a
    receipt-like entry whose ID could not be resolved. Both cases are
    reported as incomplete.
    """
    if not isinstance(preflight, InboxPreflight):
        raise TypeError("a scanned inbox is required")
    if not isinstance(receipt_id, str):
        raise TypeError("receipt_id must be text")
    if not RECEIPT_ID.fullmatch(receipt_id):
        raise ValueError("receipt_id must be a receipt id")
    matches = [
        item
        for item in preflight.inputs
        if item.kind == "receipt" and item.input_id == receipt_id
    ]
    occurrences = len(matches)
    digest = matches[0].digest if occurrences == 1 else None
    complete = preflight.complete
    if occurrences == 1 and digest is None:
        complete = False
    if any(
        item.kind == "receipt" and not item.input_id
        for item in preflight.inputs
    ):
        complete = False
    return UniquenessEvidence(receipt_id, occurrences, digest, complete)


def verify_input_digest(root: Path, relative_path: str, expected_digest: str) -> None:
    """Fail closed when a selected input changed or became unsafe."""
    relative = safe_relative(relative_path, "input")
    if not _secure_io_supported():
        raise ProjectBrainError("secure input verification unsupported on this platform")
    parts = relative.parts
    parent_fd, error = _open_directory_path(root, parts[:-1])
    if parent_fd is None:
        raise ProjectBrainError(
            f"input changed or unreadable since preflight: {relative.as_posix()}"
        )
    try:
        data, error = _read_entry_bytes(
            parent_fd, parts[-1], _bounds()["file_bytes"]
        )
    finally:
        os.close(parent_fd)
    if error or data is None:
        if error == "oversized input":
            raise ProjectBrainError(
                f"input changed or exceeds size limit: {relative.as_posix()}"
            )
        raise ProjectBrainError(
            f"input changed or unsafe since preflight: {relative.as_posix()}"
        )
    if hashlib.sha256(data).hexdigest() != expected_digest:
        raise ProjectBrainError(
            f"input digest changed since preflight: {relative.as_posix()}"
        )


def preflight_raw_access(
    item: InboxInput,
    *,
    destination: str | None,
    approvals: Iterable[InputApproval] = (),
    expected_digest: str | None = None,
) -> RawAccessDecision:
    """Require explicit per-input approval for one destination or local work."""
    if item.blocked:
        return _raw_blocked(item, None, "input is blocked")
    if item.status != "pending":
        return _raw_blocked(item, None, "input is not pending")
    if not item.input_id or not item.digest:
        return _raw_blocked(item, None, "input identity is unavailable")
    if expected_digest is not None and item.digest != expected_digest:
        return _raw_blocked(item, None, "input digest changed since selection")
    if not _valid_destination(destination):
        return _raw_blocked(item, None, "destination unknown")
    assert isinstance(destination, str)
    approved = any(
        isinstance(approval, InputApproval)
        and approval.input_id == item.input_id
        and approval.digest == item.digest
        and approval.destination == destination
        and _valid_destination(approval.destination)
        for approval in approvals
    )
    if not approved:
        reason = (
            "local processing not approved"
            if destination == LOCAL_DESTINATION
            else "destination not approved"
        )
        return _raw_blocked(item, destination, reason)
    return RawAccessDecision(True, item.input_id, item.digest, destination, "")


def preflight_private_storage(
    root: Path,
    *,
    staging_dir: str = PRIVATE_STAGING_DIR,
    archive_dir: str = PRIVATE_ARCHIVE_DIR,
) -> PrivateStoragePreflight:
    """Verify private directories are contained, ignored and untracked by Git."""
    if not _secure_io_supported():
        return PrivateStoragePreflight(
            False, "secure directory traversal unsupported on this platform",
            staging_dir, archive_dir,
        )
    worktree, error = _private_worktree(root)
    if worktree is None:
        return PrivateStoragePreflight(False, error, staging_dir, archive_dir)
    staging_parts = _private_parts(staging_dir)
    archive_parts = _private_parts(archive_dir)
    if staging_parts is None or archive_parts is None:
        return PrivateStoragePreflight(
            False, "private path is not contained", staging_dir, archive_dir
        )
    if staging_parts == archive_parts:
        return PrivateStoragePreflight(
            False, "private staging and archive paths collide",
            "/".join(staging_parts), "/".join(archive_parts),
        )
    staging_rel = "/".join(staging_parts)
    archive_rel = "/".join(archive_parts)
    states: list[tuple[tuple[str, ...], tuple[tuple[int, int], ...]]] = []
    for parts in (staging_parts, archive_parts):
        ok, identities, reason = _chain_state(worktree, parts)
        if not ok:
            return PrivateStoragePreflight(
                False, reason, staging_rel, archive_rel
            )
        states.append((parts, identities))
    try:
        if _git_tracked(worktree, PRIVATE_DIR):
            return PrivateStoragePreflight(
                False, "private storage is tracked by Git", staging_rel, archive_rel
            )
        for relative in (staging_rel, archive_rel):
            if not _git_ignored(worktree, relative):
                return PrivateStoragePreflight(
                    False, private_ignore_reason("private storage"),
                    staging_rel, archive_rel,
                )
    except ProjectBrainError as exc:
        return PrivateStoragePreflight(
            False, str(exc), staging_rel, archive_rel
        )
    for parts, identities in states:
        ok, after, reason = _chain_state(worktree, parts)
        if not ok:
            return PrivateStoragePreflight(
                False, reason, staging_rel, archive_rel
            )
        if after != identities:
            return PrivateStoragePreflight(
                False, "private path changed during preflight",
                staging_rel, archive_rel,
            )
    return PrivateStoragePreflight(True, "", staging_rel, archive_rel)


def stage_raw_input(
    root: Path,
    config: Config,
    item: InboxInput,
    *,
    approvals: Iterable[InputApproval] = (),
    expected_digest: str | None = None,
) -> StagingResult:
    """Copy one approved raw input into verified private staging."""
    if not isinstance(item, InboxInput) or item.kind != "raw":
        return _staging_blocked(item, "not a raw input")
    if item.blocked:
        return _staging_blocked(item, "input is blocked")
    decision = preflight_raw_access(
        item,
        destination=LOCAL_DESTINATION,
        approvals=approvals,
        expected_digest=expected_digest,
    )
    if decision.blocked:
        return _staging_blocked(item, decision.reason)
    if not item.input_id or not item.digest or not item.path or item.size is None:
        return _staging_blocked(item, "input identity is unavailable")
    if not _INPUT_ID.fullmatch(item.input_id):
        return _staging_blocked(item, "invalid input id")
    if not _SHA256.fullmatch(item.digest):
        return _staging_blocked(item, "invalid input digest")
    max_bytes = _bounds()["file_bytes"]
    if item.size > max_bytes:
        return _staging_blocked(item, "input exceeds size limit")
    if not _secure_io_supported():
        return _staging_blocked(item, "secure directory traversal unsupported on this platform")
    try:
        config = check_config(root, config)
    except ProjectBrainError:
        return _staging_blocked(item, "invalid project configuration")
    try:
        relative = safe_relative(item.path, "input")
    except ProjectBrainError:
        return _staging_blocked(item, "input path is unsafe")
    inbox_parts = (*Path(config.knowledge_path).parts, "inbox")
    if (len(relative.parts) <= len(inbox_parts)
            or relative.parts[:len(inbox_parts)] != inbox_parts):
        return _staging_blocked(item, "input path is outside the configured inbox")
    suffix = relative.suffix.lower()
    if suffix not in ALLOWED_SUFFIXES:
        return _staging_blocked(item, "unsupported file type")
    storage = preflight_private_storage(root)
    if not storage.ok:
        return _staging_blocked(item, storage.reason)
    worktree, error = _private_worktree(root)
    if worktree is None:
        return _staging_blocked(item, error)
    source_rel = relative.as_posix()
    try:
        if _git_tracked(worktree, source_rel):
            return _staging_blocked(item, "input path is tracked by Git")
    except ProjectBrainError as exc:
        return _staging_blocked(item, str(exc))
    parent_fd, _ = _open_directory_path(worktree, relative.parts[:-1])
    if parent_fd is None:
        return _staging_blocked(item, "input changed or unsafe since preflight")
    try:
        data, read_error = _read_entry_bytes(parent_fd, relative.parts[-1], max_bytes)
    finally:
        os.close(parent_fd)
    if read_error or data is None:
        if read_error == "oversized input":
            return _staging_blocked(item, "input exceeds size limit")
        return _staging_blocked(item, "input changed or unsafe since preflight")
    if hashlib.sha256(data).hexdigest() != item.digest:
        return _staging_blocked(item, "input digest changed since selection")
    if len(data) != item.size:
        return _staging_blocked(item, "input changed since preflight")
    staged_rel = staged_relative_path(item.input_id, item.digest, suffix)
    if _private_parts(staged_rel) is None:
        return _staging_blocked(item, "private path is not contained", staged_rel)
    staging_parts = _private_parts(PRIVATE_STAGING_DIR)
    assert staging_parts is not None
    try:
        if not _git_ignored(worktree, staged_rel):
            return _staging_blocked(
                item, private_ignore_reason("private storage"), staged_rel
            )
        if _git_tracked(worktree, staged_rel):
            return _staging_blocked(
                item, "private storage is tracked by Git", staged_rel
            )
    except ProjectBrainError as exc:
        return _staging_blocked(item, str(exc), staged_rel)
    legacy_rel = legacy_staged_relative_path(item.input_id, suffix)
    # The staging directory holds private copies. A directory that already
    # exists is used only when it is private; its mode is never changed.
    mode_error = private_directory_error(worktree, staging_parts)
    if mode_error:
        return _staging_blocked(item, mode_error, staged_rel)
    parent_fd, identities, chain_error = _walk_chain(
        worktree, staging_parts, create=True
    )
    if parent_fd is None:
        return _staging_blocked(
            item, chain_error or "private path is unavailable", staged_rel
        )
    mode_error = private_directory_error(worktree, staging_parts)
    if mode_error:
        os.close(parent_fd)
        return _staging_blocked(item, mode_error, staged_rel)
    created_name = f"{item.input_id}-{item.digest}{suffix}"
    legacy_name = Path(legacy_rel).name
    cleanup = False
    keep = False
    try:
        ok, verify_error = _verify_chain_identities(
            worktree, staging_parts, identities
        )
        if not ok:
            return _staging_blocked(item, verify_error, staged_rel)
        if not _entry_present(parent_fd, created_name) and _entry_present(
            parent_fd, legacy_name
        ):
            # A pre-versioning copy is reused only when it still holds the
            # exact version and passes the same checks as the canonical copy.
            # The canonical copy is preferred whenever both exist.
            legacy_status, legacy_reason = _inspect_existing_staged_copy(
                worktree,
                parent_fd,
                identities,
                staging_parts,
                legacy_name,
                item.digest,
                len(data),
                max_bytes,
                None,
                "legacy staging destination",
            )
            if legacy_status == _STAGED_MATCH:
                git_error = _private_git_state_error(
                    worktree, legacy_rel, source_rel
                )
                if git_error:
                    return _staging_blocked(item, git_error, legacy_rel)
                return StagingResult(
                    "staged", item.input_id, item.digest, len(data), source_rel,
                    legacy_rel, "",
                )
            if legacy_status != _STAGED_DIFFERENT:
                return _staging_blocked(item, legacy_reason, legacy_rel)
            # A stale legacy copy holds an older version. It stays in
            # place for operator review; the digest-keyed copy is used.
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
        try:
            target_fd = os.open(created_name, flags, 0o600, dir_fd=parent_fd)
        except FileExistsError:
            # A crash between the private copy and the journal write leaves the
            # digest-keyed copy behind. Reuse it only when it still holds the
            # exact version; never overwrite it.
            reuse_status, reuse_reason = _inspect_existing_staged_copy(
                worktree,
                parent_fd,
                identities,
                staging_parts,
                created_name,
                item.digest,
                len(data),
                max_bytes,
                data,
                "staging destination",
            )
            if reuse_status != _STAGED_MATCH:
                return _staging_blocked(item, reuse_reason, staged_rel)
            git_error = _private_git_state_error(worktree, staged_rel, source_rel)
            if git_error:
                return _staging_blocked(item, git_error, staged_rel)
            return StagingResult(
                "staged", item.input_id, item.digest, len(data), source_rel,
                staged_rel, "",
            )
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                return _staging_blocked(
                    item, "staging destination is a symlink", staged_rel
                )
            if exc.errno in {errno.EACCES, errno.EPERM}:
                return _staging_blocked(
                    item, "staging destination is inaccessible", staged_rel
                )
            return _staging_blocked(
                item, "staging destination is unavailable", staged_rel
            )
        cleanup = True
        try:
            try:
                os.fchmod(target_fd, 0o600)
                _write_all(target_fd, data)
                os.fsync(target_fd)
            except OSError:
                return _staging_blocked(item, "staging write failed", staged_rel)
        finally:
            os.close(target_fd)
        stored, stored_error = _read_entry_bytes(
            parent_fd, created_name, max_bytes
        )
        if (stored_error or stored is None or len(stored) != len(data)
                or hashlib.sha256(stored).hexdigest() != item.digest):
            return _staging_blocked(
                item, "staging verification failed", staged_rel
            )
        ok, verify_error = _verify_chain_identities(
            worktree, staging_parts, identities
        )
        if not ok:
            return _staging_blocked(item, verify_error, staged_rel)
        git_error = _private_git_state_error(worktree, staged_rel, source_rel)
        if git_error:
            return _staging_blocked(item, git_error, staged_rel)
        keep = True
        return StagingResult(
            "staged", item.input_id, item.digest, len(data), source_rel,
            staged_rel, "",
        )
    finally:
        if cleanup and not keep:
            try:
                os.unlink(created_name, dir_fd=parent_fd)
            except OSError:
                pass
        os.close(parent_fd)


_PRIVATE_INTAKE_REVIEW_SUFFIX = "operator review required"


def _private_intake_read_reason(error: str) -> str:
    if error == "missing input":
        return "private intake destination is missing"
    if error == "symlinked input":
        return "private intake destination is a symlink"
    if error == "not private":
        return "private intake destination is not private"
    if error == "unsupported file type":
        return "private intake destination is not a regular file"
    if error == "oversized input":
        return "private intake destination exceeds size limit"
    if error == "changed entry":
        return "private intake destination changed during verification"
    return "private intake destination is unreadable"


def _inspect_private_intake_copy(
    parent_fd: int,
    name: str,
    digest: str,
    size: int,
    max_bytes: int,
) -> tuple[bool, str, tuple[int, int] | None]:
    """Read one private intake copy and pin its observed identity."""
    label = "private intake destination"
    data, identity, read_error = _read_private_entry(
        parent_fd, name, max_bytes
    )
    if read_error or data is None or identity is None:
        return False, _private_intake_read_reason(read_error), None
    if len(data) != size or hashlib.sha256(data).hexdigest() != digest:
        return False, "private intake destination holds a different version", identity
    ok, reason = _entry_still_private(parent_fd, name, identity, label)
    if not ok:
        return False, reason, identity
    return True, "", identity


def _verify_private_intake_copy(
    worktree: Path,
    parent_fd: int,
    staging_parts: tuple[str, ...],
    identities: tuple[tuple[int, int], ...],
    name: str,
    digest: str,
    size: int,
    max_bytes: int,
    expected_identity: tuple[int, int] | None,
) -> tuple[bool, str]:
    """Final point-in-time verification of one private intake copy."""
    label = "private intake destination"
    ok, reason = _verify_chain_identities(worktree, staging_parts, identities)
    if not ok:
        return False, reason
    mode_error = private_directory_error(worktree, staging_parts)
    if mode_error:
        return False, mode_error
    ok, reason, identity = _inspect_private_intake_copy(
        parent_fd, name, digest, size, max_bytes
    )
    if not ok:
        return False, reason
    if expected_identity is not None and identity != expected_identity:
        return False, "private intake destination changed during verification"
    ok, reason = _verify_chain_identities(worktree, staging_parts, identities)
    if not ok:
        return False, reason
    mode_error = private_directory_error(worktree, staging_parts)
    if mode_error:
        return False, mode_error
    ok, reason = _entry_still_private(parent_fd, name, identity, label)
    if not ok:
        return False, reason
    return True, ""


def store_private_intake(
    root: Path,
    config: Config,
    input_id: str,
    data: bytes,
    *,
    suffix: str = ".md",
) -> StagingResult:
    """Store explicit original bytes in verified private staging only.

    This is an additive private-intake primitive, not a complete sensitivity
    gate, publication approval, or authorization for any existing capture or
    inbox path. The caller supplies the exact bytes; no text decoding,
    rewriting, deletion, model call, profile access, or network use occurs.
    Unsafe storage, permissions, ignore/tracked state, and symlinks fail closed.

    Failed destinations are never unlinked, truncated, overwritten, or
    repaired: partial or existing bytes are preserved for operator review with
    a fixed content-free reason. Verification is point-in-time only and does
    not provide same-UID isolation; a downstream consumer must revalidate the
    exact bytes it consumes.
    """
    if not isinstance(input_id, str) or not _INPUT_ID.fullmatch(input_id):
        return StagingResult(
            "blocked", None, None, None, None, None, "invalid input id"
        )
    if not isinstance(data, bytes):
        return StagingResult(
            "blocked", input_id, None, None, None, None,
            "input bytes are unavailable",
        )
    digest = hashlib.sha256(data).hexdigest()
    size = len(data)

    def blocked(
        reason: str, staged_path: str | None = None
    ) -> StagingResult:
        return StagingResult(
            "blocked", input_id, digest, size, None, staged_path, reason
        )

    if not isinstance(suffix, str) or suffix.lower() not in ALLOWED_SUFFIXES:
        return blocked("unsupported file type")
    suffix = suffix.lower()
    max_bytes = _bounds()["file_bytes"]
    if size > max_bytes:
        return blocked("input exceeds size limit")
    if not _secure_io_supported():
        return blocked(
            "secure directory traversal unsupported on this platform"
        )
    try:
        check_config(root, config)
    except ProjectBrainError:
        return blocked("invalid project configuration")
    storage = preflight_private_storage(root)
    if not storage.ok:
        return blocked(storage.reason)
    worktree, error = _private_worktree(root)
    if worktree is None:
        return blocked(error)
    staged_rel = staged_relative_path(input_id, digest, suffix)
    if _private_parts(staged_rel) is None:
        return blocked("private path is not contained", staged_rel)
    staging_parts = _private_parts(PRIVATE_STAGING_DIR)
    assert staging_parts is not None

    def review_blocked(reason: str) -> StagingResult:
        return blocked(
            f"{reason}; {_PRIVATE_INTAKE_REVIEW_SUFFIX}", staged_rel
        )

    def git_state_error() -> str:
        try:
            if _git_tracked(worktree, PRIVATE_DIR):
                return "private storage is tracked by Git"
            if not _git_ignored(worktree, staged_rel):
                return private_ignore_reason("private storage")
            if _git_tracked(worktree, staged_rel):
                return "private storage is tracked by Git"
        except ProjectBrainError as exc:
            return str(exc)
        return ""

    git_error = git_state_error()
    if git_error:
        return blocked(git_error, staged_rel)
    mode_error = private_directory_error(worktree, staging_parts)
    if mode_error:
        return blocked(mode_error, staged_rel)
    parent_fd, identities, chain_error = _walk_chain(
        worktree, staging_parts, create=True
    )
    if parent_fd is None:
        return blocked(
            chain_error or "private path is unavailable", staged_rel
        )
    created_name = Path(staged_rel).name
    try:
        ok, verify_error = _verify_chain_identities(
            worktree, staging_parts, identities
        )
        if not ok:
            return blocked(verify_error, staged_rel)
        mode_error = private_directory_error(worktree, staging_parts)
        if mode_error:
            return blocked(mode_error, staged_rel)
        flags = (
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
        )
        try:
            target_fd = os.open(
                created_name, flags, 0o600, dir_fd=parent_fd
            )
        except FileExistsError:
            ok, pin_error, pinned_identity = _inspect_private_intake_copy(
                parent_fd, created_name, digest, size, max_bytes
            )
            if not ok:
                return review_blocked(pin_error)
            git_error = git_state_error()
            if git_error:
                return review_blocked(git_error)
            ok, verify_reason = _verify_private_intake_copy(
                worktree,
                parent_fd,
                staging_parts,
                identities,
                created_name,
                digest,
                size,
                max_bytes,
                pinned_identity,
            )
            if not ok:
                return review_blocked(verify_reason)
            return StagingResult(
                "staged", input_id, digest, size, None, staged_rel, ""
            )
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                return review_blocked(
                    "private intake destination is a symlink"
                )
            if exc.errno in {errno.EACCES, errno.EPERM}:
                return review_blocked(
                    "private intake destination is inaccessible"
                )
            return review_blocked(
                "private intake destination is unavailable"
            )
        try:
            try:
                opened = os.fstat(target_fd)
                created_identity = (opened.st_dev, opened.st_ino)
                if not stat_module.S_ISREG(opened.st_mode):
                    return review_blocked(
                        "private intake destination is not a regular file"
                    )
                os.fchmod(target_fd, 0o600)
                _write_all(target_fd, data)
                os.fsync(target_fd)
                after = os.fstat(target_fd)
                if (after.st_dev, after.st_ino) != created_identity:
                    return review_blocked(
                        "private intake destination changed during write"
                    )
                if not stat_module.S_ISREG(after.st_mode):
                    return review_blocked(
                        "private intake destination is not a regular file"
                    )
                if stat_module.S_IMODE(after.st_mode) & 0o077:
                    return review_blocked(
                        "private intake destination is not private"
                    )
            except OSError:
                return review_blocked("private intake write failed")
        finally:
            os.close(target_fd)
        git_error = git_state_error()
        if git_error:
            return review_blocked(git_error)
        ok, verify_reason = _verify_private_intake_copy(
            worktree,
            parent_fd,
            staging_parts,
            identities,
            created_name,
            digest,
            size,
            max_bytes,
            created_identity,
        )
        if not ok:
            return review_blocked(verify_reason)
        return StagingResult(
            "staged", input_id, digest, size, None, staged_rel, ""
        )
    finally:
        os.close(parent_fd)

def _entry_present(parent_fd: int, name: str) -> bool:
    """Report whether one private directory entry exists, without following it."""
    try:
        os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    except OSError:
        # An unreadable entry is treated as present so the safe path wins.
        return True
    return True


def _private_git_state_error(
    worktree: Path,
    staged_rel: str,
    source_rel: str,
) -> str:
    """Report whether private staging and the source stay outside Git.

    The check runs again on every staging attempt, including a retry that
    reuses an existing private copy.
    """
    try:
        if _git_tracked(worktree, PRIVATE_DIR):
            return "private storage is tracked by Git"
        if not _git_ignored(worktree, staged_rel):
            return private_ignore_reason("private storage")
        if _git_tracked(worktree, staged_rel):
            return "private storage is tracked by Git"
        if _git_tracked(worktree, source_rel):
            return "input path is tracked by Git"
    except ProjectBrainError as exc:
        return str(exc)
    return ""


def _entry_still_private(
    parent_fd: int,
    name: str,
    identity: tuple[int, int],
    label: str,
) -> tuple[bool, str]:
    """Re-check an existing private copy after it was read.

    The check is fd-relative and does not follow symlinks. A copy that was
    swapped or whose permissions were widened between the first stat and the
    read fails closed instead of passing as the private copy it was.
    """
    try:
        after = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return False, f"{label} changed during staging"
    except OSError as exc:
        if exc.errno in {errno.EACCES, errno.EPERM}:
            return False, f"{label} is inaccessible"
        return False, f"{label} is unavailable"
    if (after.st_dev, after.st_ino) != identity:
        return False, f"{label} changed during staging"
    if not stat_module.S_ISREG(after.st_mode):
        return False, f"{label} is not a regular file"
    if stat_module.S_IMODE(after.st_mode) & 0o077:
        return False, f"{label} is not private"
    return True, ""


def _inspect_existing_staged_copy(
    worktree: Path,
    parent_fd: int,
    identities: tuple[tuple[int, int], ...],
    staging_parts: tuple[str, ...],
    name: str,
    digest: str,
    size: int,
    max_bytes: int,
    expected: bytes | None,
    label: str,
) -> tuple[str, str]:
    """Classify one existing private copy without changing it.

    The copy is only read, never overwritten and never chmod'ed. A symlink, a
    non-regular file, a copy that is readable by group or others, an
    unreadable copy or a changed private path fails closed with a
    content-free reason. The permissions and the identity of the copy are
    re-checked after it was read, so a copy that is widened or swapped while
    it is being checked is refused instead of reused. `expected` holds the
    bytes of the requested version and is only passed for a name that pins
    that version, where a copy that holds a prefix of it is an interrupted
    partial copy. A name that does not pin a version cannot tell an
    interrupted write apart from an older version, so it is reported as a
    different version instead.
    """
    try:
        info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return _STAGED_UNSAFE, f"{label} changed during staging"
    except OSError as exc:
        if exc.errno in {errno.EACCES, errno.EPERM}:
            return _STAGED_UNSAFE, f"{label} is inaccessible"
        return _STAGED_UNSAFE, f"{label} is unavailable"
    if stat_module.S_ISLNK(info.st_mode):
        return _STAGED_UNSAFE, f"{label} is a symlink"
    if not stat_module.S_ISREG(info.st_mode):
        return _STAGED_UNSAFE, f"{label} is not a regular file"
    if stat_module.S_IMODE(info.st_mode) & 0o077:
        # A permissive copy is refused. Permissions are never changed here,
        # because the file is not trusted.
        return _STAGED_UNSAFE, f"{label} is not private"
    identity = (info.st_dev, info.st_ino)
    stored, read_error = _read_entry_bytes(parent_fd, name, max_bytes)
    if read_error or stored is None:
        if read_error == "symlinked input":
            return _STAGED_UNSAFE, f"{label} is a symlink"
        if read_error == "oversized input":
            return _STAGED_UNSAFE, f"{label} exceeds size limit"
        if read_error == "unsupported file type":
            return _STAGED_UNSAFE, f"{label} is not a regular file"
        return _STAGED_UNSAFE, f"{label} is unreadable"
    ok, reason = _entry_still_private(parent_fd, name, identity, label)
    if not ok:
        return _STAGED_UNSAFE, reason
    if len(stored) == size and hashlib.sha256(stored).hexdigest() == digest:
        ok, reason = _verify_chain_identities(
            worktree, staging_parts, identities
        )
        if not ok:
            return _STAGED_UNSAFE, reason
        # Read the copy again so a swap between the two reads cannot pass as
        # the requested version.
        confirmed, confirm_error = _read_entry_bytes(parent_fd, name, max_bytes)
        if confirm_error or confirmed is None:
            return _STAGED_UNSAFE, f"{label} changed during staging"
        ok, reason = _entry_still_private(parent_fd, name, identity, label)
        if not ok:
            return _STAGED_UNSAFE, reason
        if len(confirmed) != size or hashlib.sha256(confirmed).hexdigest() != digest:
            return _STAGED_DIFFERENT, f"{label} holds a different version"
        ok, reason = _verify_chain_identities(
            worktree, staging_parts, identities
        )
        if not ok:
            return _STAGED_UNSAFE, reason
        return _STAGED_MATCH, ""
    if expected is not None and len(stored) < len(expected) and expected.startswith(
        stored
    ):
        return _STAGED_PARTIAL, f"{label} holds an interrupted partial copy"
    return _STAGED_DIFFERENT, f"{label} holds a different version"


def preflight_archive(
    root: Path,
    staged: StagingResult,
    *,
    archive_path: str | None = None,
    delete_opt_in: bool = False,
) -> ArchivePreflight:
    """Verify a staged input and destination before an archive transition."""
    input_id = staged.input_id if isinstance(staged, StagingResult) else None
    digest = staged.digest if isinstance(staged, StagingResult) else None
    staged_path = staged.staged_path if isinstance(staged, StagingResult) else None
    size = staged.size if isinstance(staged, StagingResult) else None

    def blocked(reason: str, target: str | None = None) -> ArchivePreflight:
        return ArchivePreflight(
            False, input_id, digest, staged_path, target, size, "blocked", reason
        )

    if not isinstance(staged, StagingResult) or not staged.ok:
        return blocked("staged input is not available")
    if delete_opt_in:
        return blocked("deletion is not supported; archive is required")
    if not input_id or not _INPUT_ID.fullmatch(input_id):
        return blocked("invalid input id")
    if not digest or not _SHA256.fullmatch(digest):
        return blocked("invalid input digest")
    if staged_path is None or size is None or size < 0:
        return blocked("staged input metadata is unavailable")
    if not _secure_io_supported():
        return blocked("secure directory traversal unsupported on this platform")
    staged_parts = _private_parts(staged_path)
    if staged_parts is None or len(staged_parts) < 2:
        return blocked("staged input path is not contained")
    if archive_path is None:
        suffix = Path(staged_parts[-1]).suffix.lower()
        if suffix not in ALLOWED_SUFFIXES:
            return blocked("unsupported file type")
        target_rel = archive_relative_path(input_id, digest, suffix)
        target_parts = _private_parts(target_rel)
        assert target_parts is not None
    else:
        if not isinstance(archive_path, str):
            return blocked("archive target is outside the private root")
        target_parts = _private_parts(archive_path)
        if target_parts is None or len(target_parts) < 2:
            return blocked("archive target is outside the private root")
        target_rel = "/".join(target_parts)
    if target_parts == staged_parts:
        return blocked("archive destination already exists", target_rel)
    max_bytes = _bounds()["file_bytes"]
    if size > max_bytes:
        return blocked("staged input exceeds size limit", target_rel)
    storage = preflight_private_storage(root)
    if not storage.ok:
        return blocked(storage.reason, target_rel)
    worktree, error = _private_worktree(root)
    if worktree is None:
        return blocked(error, target_rel)
    ok, target_ids, target_error = _archive_target_state(
        worktree, target_parts
    )
    if not ok:
        return blocked(target_error, target_rel)
    try:
        if _git_tracked(worktree, PRIVATE_DIR):
            return blocked("private storage is tracked by Git", target_rel)
        if _git_tracked(worktree, target_rel):
            return blocked("private storage is tracked by Git", target_rel)
        if not _git_ignored(worktree, target_rel):
            return blocked(private_ignore_reason("archive target"), target_rel)
    except ProjectBrainError as exc:
        return blocked(str(exc), target_rel)
    ok, after_ids, target_error = _archive_target_state(worktree, target_parts)
    if not ok:
        return blocked(target_error, target_rel)
    if after_ids != target_ids:
        return blocked("private path changed during preflight", target_rel)
    verify_error, staged_identity = _verify_staged_file(
        worktree, staged_parts, digest, size, max_bytes
    )
    if verify_error:
        return blocked(verify_error, target_rel)
    return ArchivePreflight(
        True, input_id, digest, staged_path, target_rel, size, "archive", "",
        staged_identity,
    )


def _raw_blocked(
    item: InboxInput,
    destination: str | None,
    reason: str,
) -> RawAccessDecision:
    return RawAccessDecision(
        False, item.input_id, item.digest, destination, reason
    )


def _valid_destination(destination: object) -> bool:
    return (
        isinstance(destination, str)
        and bool(destination.strip())
        and destination == destination.strip()
        and len(destination) <= MAX_DESTINATION_CHARS
        and not any(ord(c) < 32 or ord(c) == 127 for c in destination)
    )


def _staging_blocked(
    item: object,
    reason: str,
    staged_path: str | None = None,
) -> StagingResult:
    if isinstance(item, InboxInput):
        return StagingResult(
            "blocked", item.input_id, item.digest, item.size, item.path,
            staged_path, reason,
        )
    return StagingResult(
        "blocked", None, None, None, None, staged_path, reason
    )


def _git_preflight_run(
    args: list[str],
    cwd: Path,
) -> subprocess.CompletedProcess[bytes]:
    try:
        return subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            check=False,
            timeout=GIT_TIMEOUT_SECONDS,
            env=git_environment(),
        )
    except FileNotFoundError as exc:
        raise ProjectBrainError("git executable not found on PATH") from exc
    except subprocess.TimeoutExpired as exc:
        raise ProjectBrainError("git preflight timed out") from exc
    except OSError as exc:
        raise ProjectBrainError("git preflight failed") from exc


def _git_ignored(worktree: Path, relative: str) -> bool:
    proc = _git_preflight_run(
        ["check-ignore", "--no-index", "-q", "--", relative],
        worktree,
    )
    if proc.returncode == 0:
        return True
    if proc.returncode == 1:
        return False
    raise ProjectBrainError("git ignore check failed")


def _git_tracked(worktree: Path, relative: str) -> bool:
    proc = _git_preflight_run(
        ["--literal-pathspecs", "ls-files", "-z", "--", relative],
        worktree,
    )
    if proc.returncode != 0:
        raise ProjectBrainError("git tracked-path check failed")
    return bool(proc.stdout)


def _private_worktree(root: Path) -> tuple[Path | None, str]:
    try:
        candidate = Path(os.path.realpath(root))
        if not candidate.is_dir():
            return None, "repository root is unavailable"
        proc = _git_preflight_run(
            ["rev-parse", "--show-toplevel"], candidate
        )
    except ProjectBrainError as exc:
        return None, str(exc)
    if proc.returncode != 0:
        return None, "repository is not a Git worktree"
    output = proc.stdout.decode("utf-8", "surrogateescape").strip()
    if not output:
        return None, "repository is not a Git worktree"
    worktree = Path(os.path.realpath(output))
    if worktree != candidate:
        return None, "private storage requires the Git worktree root"
    return worktree, ""


def _private_parts(relative: str) -> tuple[str, ...] | None:
    if not isinstance(relative, str):
        return None
    try:
        parsed = safe_relative(relative, "private path")
    except ProjectBrainError:
        return None
    parts = parsed.parts
    if not parts or parts[0] != PRIVATE_DIR:
        return None
    if any(
        part.startswith(":") or any(char in part for char in "*?[")
        for part in parts
    ):
        return None
    return parts


def _walk_chain(
    root: Path,
    parts: tuple[str, ...],
    *,
    create: bool = False,
) -> tuple[int | None, tuple[tuple[int, int], ...], str]:
    flags = _directory_flags()
    try:
        fd = os.open(root, flags)
    except OSError:
        return None, (), "repository root is inaccessible"
    identities: list[tuple[int, int]] = []
    for part in parts:
        try:
            named = os.stat(part, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            if not create:
                os.close(fd)
                return None, tuple(identities), "missing"
            try:
                os.mkdir(part, 0o700, dir_fd=fd)
            except FileExistsError:
                pass
            except OSError:
                os.close(fd)
                return None, tuple(identities), "private directory could not be created"
            try:
                named = os.stat(part, dir_fd=fd, follow_symlinks=False)
            except OSError:
                os.close(fd)
                return None, tuple(identities), "private path changed during preflight"
        except OSError as exc:
            os.close(fd)
            if exc.errno in {errno.EACCES, errno.EPERM}:
                return None, tuple(identities), "private path is inaccessible"
            return None, tuple(identities), "private path is unavailable"
        if stat_module.S_ISLNK(named.st_mode):
            os.close(fd)
            return None, tuple(identities), "private path contains a symlink"
        if not stat_module.S_ISDIR(named.st_mode):
            os.close(fd)
            return None, tuple(identities), "private path is not a directory"
        try:
            child = os.open(part, flags, dir_fd=fd)
        except OSError as exc:
            os.close(fd)
            if exc.errno == errno.ELOOP:
                return None, tuple(identities), "private path contains a symlink"
            if exc.errno == errno.ENOTDIR:
                return None, tuple(identities), "private path is not a directory"
            if exc.errno in {errno.EACCES, errno.EPERM}:
                return None, tuple(identities), "private path is inaccessible"
            return None, tuple(identities), "private path is unavailable"
        try:
            opened = os.fstat(child)
        except OSError:
            os.close(child)
            os.close(fd)
            return None, tuple(identities), "private path changed during preflight"
        if ((named.st_dev, named.st_ino)
                != (opened.st_dev, opened.st_ino)):
            os.close(child)
            os.close(fd)
            return None, tuple(identities), "private path changed during preflight"
        os.close(fd)
        fd = child
        identities.append((opened.st_dev, opened.st_ino))
    return fd, tuple(identities), ""


def _chain_state(
    root: Path,
    parts: tuple[str, ...],
) -> tuple[bool, tuple[tuple[int, int], ...], str]:
    fd, identities, reason = _walk_chain(root, parts)
    if fd is not None:
        os.close(fd)
        return True, identities, ""
    if reason == "missing":
        return True, identities, ""
    return False, identities, reason


def private_ignore_reason(subject: str) -> str:
    """Explain the exact ignore rule that private storage needs.

    The rule is one fixed line that covers the whole private directory, the
    reason names no user content, and the toolkit never edits an ignore file
    itself. The operator applies the rule by hand.
    """
    return (
        f"{subject} is not ignored by Git; add the exact line "
        f"'{PRIVATE_IGNORE_RULE}' to .gitignore or .git/info/exclude; "
        "Project Brain never changes ignore rules"
    )


def private_directory_error(root: Path, parts: tuple[str, ...]) -> str:
    """Report whether an existing private directory is private.

    The chain is walked without following symlinks. The mode of a directory
    that already exists is never changed: a directory that is readable by
    group or others fails closed instead of being repaired. Only directories
    under the private root are checked; the repository root and the parents
    of the private storage are outside it.
    """
    if not parts or parts[0] != PRIVATE_DIR:
        return ""
    fd: int | None = None
    try:
        try:
            fd = os.open(root, _directory_flags())
        except OSError:
            return "private path is unavailable"
        for part in parts:
            try:
                info = os.stat(part, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                return ""
            except OSError:
                return "private path is unavailable"
            if stat_module.S_ISLNK(info.st_mode):
                return "private path contains a symlink"
            if not stat_module.S_ISDIR(info.st_mode):
                return "private path is not a directory"
            if stat_module.S_IMODE(info.st_mode) & _PRIVATE_MODE_MASK:
                return "private directory is not private"
            try:
                child = os.open(part, _directory_flags(), dir_fd=fd)
            except OSError:
                return "private path is unavailable"
            os.close(fd)
            fd = child
    finally:
        if fd is not None:
            os.close(fd)
    return ""


def _verify_chain_identities(
    root: Path,
    parts: tuple[str, ...],
    expected: tuple[tuple[int, int], ...],
) -> tuple[bool, str]:
    ok, identities, reason = _chain_state(root, parts)
    if not ok:
        return False, reason
    if identities != expected:
        return False, "private path changed during preflight"
    return True, ""


def _archive_target_state(
    worktree: Path,
    target_parts: tuple[str, ...],
) -> tuple[bool, tuple[tuple[int, int], ...], str]:
    ok, identities, reason = _chain_state(worktree, target_parts[:-1])
    if not ok:
        return False, identities, reason
    if len(identities) != len(target_parts) - 1:
        return True, identities, ""
    parent_fd, parent_ids, error = _walk_chain(worktree, target_parts[:-1])
    if parent_fd is None:
        return False, parent_ids, error or "archive target is unavailable"
    try:
        try:
            info = os.stat(
                target_parts[-1], dir_fd=parent_fd, follow_symlinks=False
            )
        except FileNotFoundError:
            return True, parent_ids, ""
        except OSError:
            return False, parent_ids, "archive target is inaccessible"
        if stat_module.S_ISLNK(info.st_mode):
            return False, parent_ids, "archive destination is a symlink"
        return False, parent_ids, "archive destination already exists"
    finally:
        os.close(parent_fd)


def _verify_staged_file(
    worktree: Path,
    staged_parts: tuple[str, ...],
    digest: str,
    size: int,
    max_bytes: int,
) -> tuple[str, tuple[int, int] | None]:
    """Verify one private staged copy and report its observed identity.

    The copy is read through a stable, private, regular file. The observed
    identity is reported so that a later use of the same path can prove that
    it still holds the same entry.
    """
    parent_parts = staged_parts[:-1]
    parent_fd, parent_ids, _ = _walk_chain(worktree, parent_parts)
    if parent_fd is None:
        return "staged input is missing or unsafe", None
    try:
        data, identity, read_error = _read_private_entry(
            parent_fd, staged_parts[-1], max_bytes
        )
    finally:
        os.close(parent_fd)
    if read_error or data is None:
        return _staged_read_reason(read_error), None
    if len(data) != size or hashlib.sha256(data).hexdigest() != digest:
        return "staged input digest changed", identity
    ok, reason = _verify_chain_identities(worktree, parent_parts, parent_ids)
    if not ok:
        return reason, None
    return "", identity


def _staged_read_reason(error: str) -> str:
    """Map one private read failure to a content-free staged reason."""
    if error == "oversized input":
        return "staged input exceeds size limit"
    if error == "not private":
        return "staged input is not private"
    if error == "changed entry":
        return "staged input changed during verification"
    return "staged input is missing or unsafe"


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError(errno.EIO, "short write")
        view = view[written:]


def _bounds() -> dict[str, int]:
    return {
        "entries": min(MAX_INBOX_ENTRIES, repository.MAX_FILES),
        "depth": min(MAX_INBOX_DEPTH, repository.MAX_DEPTH),
        "file_bytes": min(MAX_INPUT_BYTES, repository.MAX_TEXT),
    }


def _secure_io_supported() -> bool:
    if not all(hasattr(os, name) for name in _DIR_FLAGS):
        return False
    return (
        os.open in os.supports_dir_fd
        and os.stat in os.supports_dir_fd
        and os.scandir in os.supports_fd
    )


def _directory_flags() -> int:
    return (os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)


def _file_flags() -> int:
    return (os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)


def _open_directory_path(
    root: Path,
    parts: tuple[str, ...],
) -> tuple[int | None, str]:
    flags = _directory_flags()
    try:
        fd = os.open(root, flags)
    except FileNotFoundError:
        return None, "missing"
    except OSError as exc:
        if exc.errno in {errno.ELOOP, errno.ENOTDIR}:
            return None, "inbox path contains a symlink or non-directory"
        return None, "inbox directory inaccessible"
    for part in parts:
        try:
            child = os.open(part, flags, dir_fd=fd)
        except FileNotFoundError:
            os.close(fd)
            return None, "missing"
        except OSError as exc:
            os.close(fd)
            if exc.errno == errno.ELOOP:
                return None, "inbox path contains a symlink"
            if exc.errno in {errno.ENOTDIR, errno.EACCES, errno.ENOENT}:
                return None, "inbox path is not an accessible directory"
            return None, "inbox directory inaccessible"
        os.close(fd)
        fd = child
    return fd, ""


def _open_child_directory(parent_fd: int, name: str) -> tuple[int | None, str]:
    try:
        return os.open(name, _directory_flags(), dir_fd=parent_fd), ""
    except OSError as exc:
        if exc.errno in {errno.ELOOP, errno.ENOTDIR}:
            return None, "symlinked input"
        if exc.errno in {errno.ENOENT, errno.EACCES}:
            return None, "unreadable input"
        return None, "directory inaccessible"


def _read_entry_bytes(
    parent_fd: int,
    name: str,
    max_bytes: int,
) -> tuple[bytes | None, str]:
    try:
        fd = os.open(name, _file_flags(), dir_fd=parent_fd)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return None, "symlinked input"
        return None, "unreadable input"
    try:
        info = os.fstat(fd)
        if not stat_module.S_ISREG(info.st_mode):
            return None, "unsupported file type"
        if info.st_size > max_bytes:
            return None, "oversized input"
        data = _read_fd(fd, max_bytes)
    except OSError:
        return None, "unreadable input"
    finally:
        os.close(fd)
    if len(data) > max_bytes:
        return None, "oversized input"
    return data, ""


def _read_fd(fd: int, max_bytes: int) -> bytes:
    chunks: list[bytes] = []
    remaining = max_bytes + 1
    while remaining > 0:
        chunk = os.read(fd, remaining)
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _read_private_entry(
    parent_fd: int,
    name: str,
    max_bytes: int,
) -> tuple[bytes | None, tuple[int, int] | None, str]:
    """Read one private entry through a stable, private, regular file.

    The entry is opened once without following a symlink. Its identity and
    its mode are checked before the read and again afterwards, through the
    same descriptor and through the directory entry, so a copy that is
    widened or swapped while it is read fails closed. The mode of the entry
    is never changed and the entry is never removed.
    """
    try:
        fd = os.open(name, _file_flags(), dir_fd=parent_fd)
    except FileNotFoundError:
        return None, None, "missing input"
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return None, None, "symlinked input"
        return None, None, "unreadable input"
    try:
        try:
            before = os.fstat(fd)
        except OSError:
            return None, None, "unreadable input"
        if not stat_module.S_ISREG(before.st_mode):
            return None, None, "unsupported file type"
        if stat_module.S_IMODE(before.st_mode) & _PRIVATE_MODE_MASK:
            return None, None, "not private"
        if before.st_size > max_bytes:
            return None, None, "oversized input"
        data = _read_fd(fd, max_bytes)
        after = os.fstat(fd)
    except OSError:
        return None, None, "unreadable input"
    finally:
        os.close(fd)
    identity = (before.st_dev, before.st_ino)
    if (after.st_dev, after.st_ino) != identity:
        return None, None, "changed entry"
    if stat_module.S_IMODE(after.st_mode) & _PRIVATE_MODE_MASK:
        return None, None, "not private"
    try:
        named = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except OSError:
        return None, None, "changed entry"
    if (named.st_dev, named.st_ino) != identity:
        return None, None, "changed entry"
    if not stat_module.S_ISREG(named.st_mode):
        return None, None, "changed entry"
    if stat_module.S_IMODE(named.st_mode) & _PRIVATE_MODE_MASK:
        return None, None, "not private"
    if len(data) > max_bytes:
        return None, None, "oversized input"
    return data, identity, ""


def _private_entry_identity(
    parent_fd: int,
    name: str,
) -> tuple[tuple[int, int] | None, str]:
    """Report the identity of one private directory entry.

    The entry is only inspected. Its mode is never changed and the entry is
    never removed.
    """
    try:
        info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except OSError:
        return None, "changed entry"
    if not stat_module.S_ISREG(info.st_mode):
        return None, "changed entry"
    if stat_module.S_IMODE(info.st_mode) & _PRIVATE_MODE_MASK:
        return None, "not private"
    return (info.st_dev, info.st_ino), ""


def _bounded_names(dir_fd: int, limit: int) -> tuple[list[str] | None, str]:
    """Enumerate at most limit names from dir_fd and sort them.

    The caller passes the remaining entry budget plus one, so a directory
    over budget is still sorted far enough to report the limit, while a
    directory within budget is read in full and sorted deterministically.
    """
    names: list[str] = []
    try:
        with os.scandir(dir_fd) as entries:
            for entry in islice(entries, limit):
                names.append(entry.name)
    except OSError:
        return None, "inbox directory inaccessible"
    names.sort()
    return names, ""


def _walk_directory(
    dir_fd: int,
    prefix: tuple[str, ...],
    depth: int,
    bounds: dict[str, int],
    state: dict[str, object],
) -> None:
    if state["stop"]:
        return
    remaining = max(0, bounds["entries"] - int(state["visited"]))
    names, error = _bounded_names(dir_fd, remaining + 1)
    if names is None:
        state["truncated"] = True
        state["reason"] = error
        state["stop"] = True
        return
    records = state["records"]
    assert isinstance(records, list)
    for name in names:
        if state["stop"]:
            return
        state["visited"] = int(state["visited"]) + 1
        if int(state["visited"]) > bounds["entries"]:
            state["truncated"] = True
            state["reason"] = "inbox entry limit reached"
            state["stop"] = True
            return
        relative_raw = "/".join((*prefix, name))
        display = _display_text(relative_raw)
        if depth == 0 and name == "SCHEMA.md":
            continue
        if _unsafe_name(relative_raw):
            records.append(_blocked_record(display, name, "unsafe input path"))
            continue
        try:
            info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        except OSError:
            records.append(_blocked_record(display, name, "unreadable input"))
            continue
        if stat_module.S_ISLNK(info.st_mode):
            records.append(_blocked_record(display, name, "symlinked input"))
            continue
        if stat_module.S_ISDIR(info.st_mode):
            if depth >= bounds["depth"]:
                state["truncated"] = True
                if not state["reason"]:
                    state["reason"] = "inbox depth limit reached"
                continue
            child_fd, error = _open_child_directory(dir_fd, name)
            if child_fd is None:
                records.append(_blocked_record(display, name, error))
                continue
            try:
                _walk_directory(
                    child_fd, (*prefix, name), depth + 1, bounds, state
                )
            finally:
                os.close(child_fd)
            continue
        if stat_module.S_ISREG(info.st_mode):
            if not _supported_extension(name):
                records.append(_blocked_record(
                    display, name, "unsupported file type", info.st_size
                ))
                continue
            if info.st_size > bounds["file_bytes"]:
                records.append(_blocked_record(
                    display, name, "oversized input", info.st_size
                ))
                continue
            records.append(_classify_file_at(
                dir_fd, name, display, bounds["file_bytes"]
            ))
            continue
        records.append(_blocked_record(display, name, "unsupported file type"))


def _classify_file_at(
    parent_fd: int,
    name: str,
    display: str,
    max_bytes: int,
) -> InboxInput:
    data, error = _read_entry_bytes(parent_fd, name, max_bytes)
    if error or data is None:
        return _blocked_record(display, name, error or "unreadable input")
    return classify_bytes(display, name, data)


def _classify_receipt(
    relative: str,
    text: str,
    digest: str,
    size: int,
    meta: dict[str, str] | None = None,
) -> InboxInput:
    if meta is None:
        try:
            meta = metadata(text)
        except ProjectBrainError:
            return InboxInput(relative, "receipt", "blocked", None, digest,
                              "malformed receipt metadata", size)
    raw_id = meta.get("id")
    input_id = raw_id if isinstance(raw_id, str) and RECEIPT_ID.fullmatch(raw_id) else None
    if not all(meta.get(key) for key in ("id", "title", "type", "status")):
        return InboxInput(relative, "receipt", "blocked", input_id, digest,
                          "missing receipt metadata", size)
    if meta.get("type") != "capture":
        return InboxInput(relative, "receipt", "blocked", input_id, digest,
                          "invalid receipt type", size)
    if input_id is None:
        return InboxInput(relative, "receipt", "blocked", None, digest,
                          "invalid receipt id", size)
    if meta.get("status") not in {"pending", "processed"}:
        return InboxInput(relative, "receipt", "blocked", input_id, digest,
                          "invalid receipt status", size)
    return InboxInput(relative, "receipt", meta["status"], input_id, digest, "", size)


def _blocked_record(
    display: str,
    name: str,
    reason: str,
    size: int | None = None,
) -> InboxInput:
    kind = _receipt_name_hint(name)
    input_id = None if kind == "receipt" else raw_input_id(display)
    return InboxInput(display, kind, "blocked", input_id, None, reason, size)


def _explicit_capture_type(text: str) -> bool:
    lines = text.splitlines()
    if not lines or lines[0] != "---":
        return False
    for line in lines[1:]:
        if line == "---":
            return False
        if re.fullmatch(r"""type:\s*(?:capture|"capture"|'capture')\s*""", line):
            return True
    return False


def _receipt_name_hint(name: str) -> str:
    if Path(name).suffix.lower() == ".md" and name.startswith("capture-"):
        return "receipt"
    return "raw"


def _supported_extension(name: str) -> bool:
    return Path(name).suffix.lower() in ALLOWED_SUFFIXES


def _check_expected(record: InboxInput, expected: Mapping[str, str]) -> InboxInput:
    if record.digest is None:
        return record
    expected_digest = expected.get(record.path)
    if expected_digest is None and record.input_id is not None:
        expected_digest = expected.get(record.input_id)
    if expected_digest is not None and record.digest != expected_digest:
        return replace(record, status="blocked",
                       reason="input digest changed since selection")
    return record


def _mark_duplicates(records: list[InboxInput]) -> list[InboxInput]:
    counts: dict[str, int] = {}
    for record in records:
        if record.kind == "receipt" and record.input_id:
            counts[record.input_id] = counts.get(record.input_id, 0) + 1
    result: list[InboxInput] = []
    for record in records:
        if (record.kind == "receipt" and record.input_id
                and counts.get(record.input_id, 0) > 1):
            record = replace(record, status="blocked", reason="duplicate receipt id")
        result.append(record)
    return result


def _display_text(relative: str) -> str:
    return "".join(
        char if not (ord(char) < 32 or ord(char) == 127)
        else f"\\u{ord(char):04x}"
        for char in relative
    )


def _unsafe_name(relative: str) -> bool:
    if any(ord(char) < 32 or ord(char) == 127 for char in relative):
        return True
    return path_is_escaping(relative)

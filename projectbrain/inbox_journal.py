"""Atomic inbox lifecycle journal and restart-safe archive transitions (PB-011).

The journal records input versions under private, verified storage. It stores
only metadata (IDs, digests, paths and fixed reasons), never raw input bytes or
message content. Every update replaces the journal atomically and fsyncs the
private directory. Acknowledgment requires explicit review evidence and a
passing structural lint; archive requires an acknowledged exact digest and
never overwrites an existing destination or deletes the user's source file.
Private staging and archive names are keyed by the input ID and the full
content digest, so a changed version never overwrites an earlier one; records
staged before that naming still verify against their digest-keyed path.

Code can verify digests, storage containment and structural lint results. It
cannot verify that a human or model performed semantic or diff review; those
are recorded explicit caller assertions, not enforced isolation boundaries.

A staged copy is only archived through a private, regular file whose
identity is stable across the read. A copy that is widened or swapped
between the preflight and the archive use fails closed; the archive is not
written, the journal keeps the acknowledged state and the source is left
untouched.

An existing archive destination is never overwritten. It is accepted only
when it is a private, regular file that holds the exact version, and an
existing private directory is used only when it is private; its mode is
never changed. The accepted destination is read again through the same
strict private read and has to be the entry that was inspected, so a
destination that is widened or swapped after the inspection fails closed.

The staged copy that the archived copy replaced is removed only after the
same checks, and the entry is checked again immediately before it is
removed. A removal that fails is reported in the returned result while the
journal keeps the archived state, so the removal can be retried safely.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import hashlib
import json
import os
import re
import secrets
import stat as stat_module
from collections.abc import Iterator
from dataclasses import dataclass, replace
from pathlib import Path

from . import ingestion
from .errors import ProjectBrainError
from .ingestion import (
    PRIVATE_ARCHIVE_DIR,
    PRIVATE_DIR,
    PRIVATE_INBOX,
    PRIVATE_STAGING_DIR,
    InboxInput,
    StagingResult,
)
from .repository import load_config
from .safepath import safe_relative
from .validation import validate

__all__ = [
    "JOURNAL_VERSION",
    "MAX_JOURNAL_BYTES",
    "MAX_JOURNAL_RECORDS",
    "MAX_RECORD_BYTES",
    "MAX_RECORD_METADATA_BYTES",
    "MAX_TRANSITIONS",
    "PRIVATE_JOURNAL_FILE",
    "PRIVATE_JOURNAL_LOCK",
    "STATES",
    "JournalRecord",
    "JournalResult",
    "ReviewEvidence",
    "acknowledge_input",
    "archive_acknowledged",
    "begin_processing",
    "journal_input",
    "journal_records",
    "journal_records_readonly",
    "mark_unresolved",
    "recover_archives",
]

JOURNAL_VERSION = 1
PRIVATE_JOURNAL_FILE = f"{PRIVATE_INBOX}/journal.json"
PRIVATE_JOURNAL_LOCK = f"{PRIVATE_INBOX}/journal.lock"
MAX_JOURNAL_RECORDS = 5000
MAX_JOURNAL_BYTES = 1_000_000
MAX_TRANSITIONS = 64
MAX_RECORD_BYTES = 1_000_000
MAX_RECORD_METADATA_BYTES = (1 << 63) - 1
STATES = (
    "pending",
    "blocked",
    "processing",
    "unresolved",
    "acknowledged",
    "archived",
)
_INITIAL_STATES = frozenset({"pending", "blocked"})
_ALLOWED_TRANSITIONS = {
    "pending": frozenset({"processing", "blocked"}),
    "blocked": frozenset(),
    "processing": frozenset({"unresolved", "acknowledged", "blocked"}),
    "unresolved": frozenset({"processing", "acknowledged", "blocked"}),
    "acknowledged": frozenset({"archived"}),
    "archived": frozenset(),
}

_INPUT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_ALLOWED_SUFFIXES = frozenset({".md", ".txt"})
_RECORD_KEYS = frozenset({
    "input_id",
    "digest",
    "path",
    "kind",
    "size",
    "state",
    "reason",
    "staged_path",
    "archive_path",
    "transitions",
})
_BLOCKED_REASONS = frozenset({
    "unsupported encoding",
    "binary input",
    "malformed receipt metadata",
    "missing receipt metadata",
    "invalid receipt type",
    "invalid receipt id",
    "invalid receipt status",
    "unsupported file type",
    "oversized input",
    "symlinked input",
    "unsafe input path",
    "unreadable input",
    "directory inaccessible",
    "duplicate receipt id",
    "input digest changed since selection",
    "blocked input",
})
_UNRESOLVED_REASON = "unresolved result"
_STORED_REASONS = _BLOCKED_REASONS | {_UNRESOLVED_REASON}


@dataclass(frozen=True)
class ReviewEvidence:
    """Explicit review assertions required before acknowledgment.

    Deterministic code can enforce structural lint and exact digests. The
    review flags record operator or workflow assertions; they are not proof
    that semantic review happened.
    """

    cataloged: bool = False
    citations_reviewed: bool = False
    semantic_reviewed: bool = False
    lint_passed: bool = False
    diff_reviewed: bool = False


@dataclass(frozen=True)
class JournalRecord:
    input_id: str
    digest: str | None
    path: str
    kind: str
    size: int | None
    state: str
    reason: str = ""
    staged_path: str | None = None
    archive_path: str | None = None
    transitions: tuple[str, ...] = ()

    def manifest(self) -> dict[str, object]:
        return {
            "input_id": self.input_id,
            "digest": self.digest,
            "path": self.path,
            "kind": self.kind,
            "size": self.size,
            "state": self.state,
            "reason": self.reason,
            "staged_path": self.staged_path,
            "archive_path": self.archive_path,
            "transitions": list(self.transitions),
        }


@dataclass(frozen=True)
class JournalResult:
    ok: bool
    state: str
    input_id: str | None
    digest: str | None
    reason: str = ""
    staged_path: str | None = None
    archive_path: str | None = None
    changed: bool = False
    cleanup_error: str = ""

    @property
    def blocked(self) -> bool:
        return not self.ok

    def manifest(self) -> dict[str, object]:
        return {
            "ok": self.ok,
            "state": self.state,
            "input_id": self.input_id,
            "digest": self.digest,
            "reason": self.reason,
            "staged_path": self.staged_path,
            "archive_path": self.archive_path,
            "changed": self.changed,
            "cleanup_error": self.cleanup_error,
        }


class _BlockedError(Exception):
    pass


def _fsync_file(fd: int) -> None:
    os.fsync(fd)


def _fsync_dir(fd: int) -> None:
    os.fsync(fd)


def _replace_durable(parent_fd: int, source: str, target: str) -> None:
    os.replace(source, target, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)


def _link_no_overwrite(parent_fd: int, source: str, target: str) -> None:
    os.link(
        source, target, src_dir_fd=parent_fd, dst_dir_fd=parent_fd,
        follow_symlinks=False,
    )


def _unlink_entry(parent_fd: int, name: str) -> None:
    os.unlink(name, dir_fd=parent_fd)


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError(errno.EIO, "short write")
        view = view[written:]


def _blocked_result(
    input_id: str | None,
    digest: str | None,
    reason: str,
    *,
    state: str = "blocked",
    staged_path: str | None = None,
    archive_path: str | None = None,
) -> JournalResult:
    return JournalResult(
        False, state, input_id, digest, reason, staged_path, archive_path, False
    )


def _ok_result(
    record: JournalRecord,
    *,
    changed: bool,
    reason: str | None = None,
    cleanup_error: str = "",
) -> JournalResult:
    return JournalResult(
        True, record.state, record.input_id, record.digest,
        record.reason if reason is None else reason,
        record.staged_path, record.archive_path, changed, cleanup_error,
    )


def _valid_input_id(value: object) -> bool:
    return isinstance(value, str) and bool(_INPUT_ID.fullmatch(value))


def _valid_digest(value: object) -> bool:
    return isinstance(value, str) and bool(_SHA256.fullmatch(value))


def _journal_git_check(worktree: Path) -> None:
    try:
        if ingestion._git_tracked(worktree, PRIVATE_DIR):
            raise _BlockedError("journal storage is tracked by Git")
        for relative in (PRIVATE_JOURNAL_FILE, PRIVATE_JOURNAL_LOCK):
            if not ingestion._git_ignored(worktree, relative):
                raise _BlockedError(
                    ingestion.private_ignore_reason("journal storage")
                )
            if ingestion._git_tracked(worktree, relative):
                raise _BlockedError("journal storage is tracked by Git")
    except ProjectBrainError as exc:
        raise _BlockedError(str(exc)) from None


@contextlib.contextmanager
def _journal_session(
    root: Path,
) -> Iterator[tuple[Path, int, list[JournalRecord]]]:
    storage = ingestion.preflight_private_storage(root)
    if not storage.ok:
        raise _BlockedError(storage.reason)
    worktree, error = ingestion._private_worktree(root)
    if worktree is None:
        raise _BlockedError(error)
    inbox_parts = ingestion._private_parts(PRIVATE_INBOX)
    journal_parts = ingestion._private_parts(PRIVATE_JOURNAL_FILE)
    lock_parts = ingestion._private_parts(PRIVATE_JOURNAL_LOCK)
    if inbox_parts is None or journal_parts is None or lock_parts is None:
        raise _BlockedError("journal path is not contained")
    mode_error = ingestion.private_directory_error(worktree, inbox_parts)
    if mode_error:
        raise _BlockedError(mode_error)
    _journal_git_check(worktree)
    parent_fd, identities, chain_error = ingestion._walk_chain(
        worktree, inbox_parts, create=True
    )
    if parent_fd is None:
        raise _BlockedError(chain_error or "journal directory is unavailable")
    lock_fd: int | None = None
    try:
        ok, reason = ingestion._verify_chain_identities(
            worktree, inbox_parts, identities
        )
        if not ok:
            raise _BlockedError(reason)
        mode_error = ingestion.private_directory_error(worktree, inbox_parts)
        if mode_error:
            raise _BlockedError(mode_error)
        try:
            lock_fd = os.open(
                lock_parts[-1],
                os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC,
                0o600,
                dir_fd=parent_fd,
            )
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise _BlockedError("journal path is a symlink") from None
            if exc.errno in {errno.EACCES, errno.EPERM}:
                raise _BlockedError("journal is inaccessible") from None
            raise _BlockedError("journal is unavailable") from None
        try:
            info = os.fstat(lock_fd)
            if not stat_module.S_ISREG(info.st_mode):
                raise _BlockedError("journal lock is not a regular file")
            if stat_module.S_IMODE(info.st_mode) & ingestion._PRIVATE_MODE_MASK:
                raise _BlockedError("journal lock is not private")
            os.fchmod(lock_fd, 0o600)
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
        except _BlockedError:
            raise
        except OSError:
            raise _BlockedError("journal lock failed") from None
        ok, reason = ingestion._verify_chain_identities(
            worktree, inbox_parts, identities
        )
        if not ok:
            raise _BlockedError(reason)
        mode_error = ingestion.private_directory_error(worktree, inbox_parts)
        if mode_error:
            raise _BlockedError(mode_error)
        _journal_git_check(worktree)
        records = _read_journal(parent_fd, journal_parts[-1])
        yield worktree, parent_fd, records
    finally:
        if lock_fd is not None:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(lock_fd)
            except OSError:
                pass
        try:
            os.close(parent_fd)
        except OSError:
            pass


def _read_journal(parent_fd: int, name: str) -> list[JournalRecord]:
    data, _identity, read_error = ingestion._read_private_entry(
        parent_fd, name, MAX_JOURNAL_BYTES
    )
    if read_error == "missing input":
        return []
    if read_error == "symlinked input":
        raise _BlockedError("journal path is a symlink")
    if read_error == "not private":
        raise _BlockedError("journal is not private")
    if read_error == "unsupported file type":
        raise _BlockedError("journal is not a regular file")
    if read_error == "oversized input":
        raise _BlockedError("journal is too large")
    if read_error == "changed entry":
        raise _BlockedError("journal changed during read")
    if read_error or data is None:
        raise _BlockedError("journal is unreadable")
    if len(data) > MAX_JOURNAL_BYTES:
        raise _BlockedError("journal is too large")
    return _parse_journal(data)


def _parse_journal(data: bytes) -> list[JournalRecord]:
    if not data:
        raise _BlockedError("journal is malformed")
    try:
        raw = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise _BlockedError("journal is malformed") from None
    if not isinstance(raw, dict) or set(raw) != {"version", "records"}:
        raise _BlockedError("journal is malformed")
    if raw.get("version") != JOURNAL_VERSION:
        raise _BlockedError("journal version is unsupported")
    raw_records = raw.get("records")
    if not isinstance(raw_records, list):
        raise _BlockedError("journal is malformed")
    if len(raw_records) > MAX_JOURNAL_RECORDS:
        raise _BlockedError("journal record limit reached")
    records: list[JournalRecord] = []
    seen: set[tuple[str, str | None]] = set()
    for entry in raw_records:
        record = _parse_record(entry)
        key = (record.input_id, record.digest)
        if key in seen:
            raise _BlockedError("journal contains duplicate input versions")
        seen.add(key)
        records.append(record)
    return sorted(records, key=lambda item: (item.input_id, item.digest or ""))


def _parse_record(entry: object) -> JournalRecord:
    if not isinstance(entry, dict) or set(entry) != _RECORD_KEYS:
        raise _BlockedError("journal is malformed")
    input_id = entry["input_id"]
    digest = entry["digest"]
    path = entry["path"]
    kind = entry["kind"]
    size = entry["size"]
    state = entry["state"]
    reason = entry["reason"]
    staged_path = entry["staged_path"]
    archive_path = entry["archive_path"]
    transitions = entry["transitions"]
    if not _valid_input_id(input_id):
        raise _BlockedError("journal is malformed")
    if digest is not None and not _valid_digest(digest):
        raise _BlockedError("journal is malformed")
    if state not in STATES:
        raise _BlockedError("journal is malformed")
    if digest is None and state != "blocked":
        raise _BlockedError("journal is malformed")
    if not isinstance(kind, str) or kind not in {"raw", "receipt"}:
        raise _BlockedError("journal is malformed")
    if not isinstance(path, str):
        raise _BlockedError("journal is malformed")
    try:
        safe_relative(path, "input")
    except ProjectBrainError:
        raise _BlockedError("journal is malformed") from None
    if size is not None:
        limit = (
            MAX_RECORD_METADATA_BYTES
            if state == "blocked"
            else MAX_RECORD_BYTES
        )
        if type(size) is not int or size < 0 or size > limit:
            raise _BlockedError("journal is malformed")
    if not isinstance(reason, str):
        raise _BlockedError("journal is malformed")
    if state == "blocked":
        if reason not in _BLOCKED_REASONS:
            raise _BlockedError("journal is malformed")
    elif state == "unresolved":
        if reason != _UNRESOLVED_REASON:
            raise _BlockedError("journal is malformed")
    elif reason:
        raise _BlockedError("journal is malformed")
    _validate_private_slot(staged_path, PRIVATE_STAGING_DIR)
    _validate_private_slot(archive_path, PRIVATE_ARCHIVE_DIR)
    if state == "archived" and archive_path is None:
        raise _BlockedError("journal is malformed")
    if not isinstance(transitions, list) or not transitions:
        raise _BlockedError("journal is malformed")
    if len(transitions) > MAX_TRANSITIONS:
        raise _BlockedError("journal is malformed")
    if any(not isinstance(item, str) or item not in STATES
           for item in transitions):
        raise _BlockedError("journal is malformed")
    if transitions[-1] != state:
        raise _BlockedError("journal is malformed")
    if transitions[0] not in _INITIAL_STATES:
        raise _BlockedError("journal is malformed")
    for index in range(1, len(transitions)):
        if transitions[index] not in _ALLOWED_TRANSITIONS[transitions[index - 1]]:
            raise _BlockedError("journal is malformed")
    return JournalRecord(
        input_id,
        digest,
        path,
        kind,
        size,
        state,
        reason,
        staged_path,
        archive_path,
        tuple(transitions),
    )


def _validate_private_slot(path: object, root_relative: str) -> None:
    if path is None:
        return
    if not isinstance(path, str):
        raise _BlockedError("journal is malformed")
    parts = ingestion._private_parts(path)
    prefix = ingestion._private_parts(root_relative)
    if parts is None or prefix is None:
        raise _BlockedError("journal is malformed")
    if parts[:-1] != prefix:
        raise _BlockedError("journal is malformed")


def _serialize_journal(records: list[JournalRecord]) -> bytes:
    if len(records) > MAX_JOURNAL_RECORDS:
        raise _BlockedError("journal record limit reached")
    ordered = sorted(records, key=lambda item: (item.input_id, item.digest or ""))
    payload = {
        "version": JOURNAL_VERSION,
        "records": [
            {
                "input_id": record.input_id,
                "digest": record.digest,
                "path": record.path,
                "kind": record.kind,
                "size": record.size,
                "state": record.state,
                "reason": record.reason,
                "staged_path": record.staged_path,
                "archive_path": record.archive_path,
                "transitions": list(record.transitions),
            }
            for record in ordered
        ],
    }
    encoded = (
        json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
        + "\n"
    ).encode("utf-8")
    if len(encoded) > MAX_JOURNAL_BYTES:
        raise _BlockedError("journal is too large")
    return encoded


def _write_journal(parent_fd: int, records: list[JournalRecord]) -> None:
    payload = _serialize_journal(records)
    name = _private_parts(PRIVATE_JOURNAL_FILE)[-1]
    temp_name = f".journal-{os.getpid()}-{secrets.token_hex(8)}.tmp"
    created = False
    try:
        try:
            fd = os.open(
                temp_name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                0o600,
                dir_fd=parent_fd,
            )
        except OSError:
            raise _BlockedError("journal update failed") from None
        created = True
        try:
            try:
                os.fchmod(fd, 0o600)
                _write_all(fd, payload)
                _fsync_file(fd)
            except OSError:
                raise _BlockedError("journal update failed") from None
        finally:
            os.close(fd)
        stored, error = ingestion._read_entry_bytes(
            parent_fd, temp_name, MAX_JOURNAL_BYTES
        )
        if error or stored is None or stored != payload:
            raise _BlockedError("journal verification failed")
        try:
            _replace_durable(parent_fd, temp_name, name)
            created = False
        except OSError:
            raise _BlockedError("journal update failed") from None
        try:
            _fsync_dir(parent_fd)
        except OSError:
            raise _BlockedError("journal update failed") from None
    finally:
        if created:
            try:
                _unlink_entry(parent_fd, temp_name)
            except OSError:
                pass


def _private_parts(relative: str) -> tuple[str, ...]:
    parts = ingestion._private_parts(relative)
    if parts is None:
        raise _BlockedError("journal path is not contained")
    return parts


def _index(records: list[JournalRecord]) -> dict[tuple[str, str | None], JournalRecord]:
    return {(record.input_id, record.digest): record for record in records}


def _store_record(
    parent_fd: int,
    records: list[JournalRecord],
    updated: JournalRecord,
) -> None:
    key = (updated.input_id, updated.digest)
    replaced = False
    result: list[JournalRecord] = []
    for record in records:
        if (record.input_id, record.digest) == key:
            result.append(updated)
            replaced = True
        else:
            result.append(record)
    if not replaced:
        result.append(updated)
    _write_journal(parent_fd, result)


def _append_state(record: JournalRecord, state: str, reason: str = "") -> JournalRecord:
    transitions = record.transitions
    if not transitions or transitions[-1] != state:
        if len(transitions) >= MAX_TRANSITIONS:
            raise _BlockedError("journal history limit reached")
        transitions = (*transitions, state)
    return replace(record, state=state, reason=reason, transitions=transitions)


def _verify_inbox_path(
    root: Path, relative: str, *, require_suffix: bool = True
) -> str:
    try:
        config = load_config(root)
    except ProjectBrainError:
        return "invalid project configuration"
    try:
        parsed = safe_relative(relative, "input")
    except ProjectBrainError:
        return "input path is unsafe"
    prefix = (*Path(config.knowledge_path).parts, "inbox")
    if len(parsed.parts) <= len(prefix) or parsed.parts[:len(prefix)] != prefix:
        return "input path is outside the configured inbox"
    if require_suffix and parsed.suffix.lower() not in _ALLOWED_SUFFIXES:
        return "unsupported file type"
    return ""


def _verify_source_digest(root: Path, record: JournalRecord) -> str:
    if not _valid_digest(record.digest):
        return "input identity is unavailable"
    error = _verify_inbox_path(root, record.path)
    if error:
        return error
    try:
        ingestion.verify_input_digest(root, record.path, record.digest)
    except ProjectBrainError as exc:
        message = str(exc)
        if "unsupported" in message:
            return "secure input verification unsupported on this platform"
        if "digest changed" in message:
            return "input digest changed since selection"
        return "input changed or unsafe since selection"
    return ""


def _expected_staged_path(record: JournalRecord) -> str | None:
    digest = record.digest
    if not _valid_input_id(record.input_id) or digest is None:
        return None
    if not _valid_digest(digest):
        return None
    suffix = Path(record.path).suffix.lower()
    if suffix not in _ALLOWED_SUFFIXES:
        return None
    return ingestion.staged_relative_path(record.input_id, digest, suffix)


def _legacy_staged_path(record: JournalRecord) -> str | None:
    if not _valid_input_id(record.input_id):
        return None
    suffix = Path(record.path).suffix.lower()
    if suffix not in _ALLOWED_SUFFIXES:
        return None
    return ingestion.legacy_staged_relative_path(record.input_id, suffix)


def _accepted_staged_paths(record: JournalRecord) -> tuple[str, ...]:
    """Digest-keyed staging path plus the pre-versioning name, read only."""
    paths = [path for path in (_expected_staged_path(record),
                               _legacy_staged_path(record)) if path is not None]
    return tuple(dict.fromkeys(paths))


def _verify_private_git(worktree: Path, relative: str, label: str) -> str:
    try:
        if ingestion._git_tracked(worktree, PRIVATE_DIR):
            return "private storage is tracked by Git"
        if ingestion._git_tracked(worktree, relative):
            return f"{label} is tracked by Git"
        if not ingestion._git_ignored(worktree, relative):
            return ingestion.private_ignore_reason(label)
    except ProjectBrainError as exc:
        return str(exc)
    return ""


def _verify_staged_record(
    worktree: Path,
    record: JournalRecord,
) -> tuple[str, tuple[int, int] | None]:
    """Verify one staged copy and report the identity that was observed."""
    expected = _expected_staged_path(record)
    if expected is None:
        return "staged input path is not contained", None
    if record.staged_path is None:
        return "staged input is not available", None
    if record.staged_path not in _accepted_staged_paths(record):
        return "staged input path does not match input version", None
    if not _valid_digest(record.digest):
        return "invalid input digest", None
    if record.size is None:
        return "staged input metadata is unavailable", None
    max_bytes = ingestion._bounds()["file_bytes"]
    if record.size > max_bytes:
        return "staged input exceeds size limit", None
    parts = ingestion._private_parts(record.staged_path)
    if parts is None:
        return "staged input path is not contained", None
    error, identity = ingestion._verify_staged_file(
        worktree, parts, record.digest, record.size, max_bytes
    )
    if error:
        return error, None
    git_error = _verify_private_git(worktree, record.staged_path, "staged input")
    if git_error:
        return git_error, None
    return "", identity


def _input_identity(item: InboxInput) -> str | None:
    if item.input_id is not None:
        return item.input_id
    if item.status != "blocked" or not isinstance(item.path, str):
        return None
    if item.kind == "raw":
        return ingestion.raw_input_id(item.path)
    if item.kind == "receipt":
        legacy_id = Path(item.path).stem
        if ingestion.RECEIPT_ID.fullmatch(legacy_id):
            return legacy_id
        digest = hashlib.sha256(os.fsencode(item.path)).hexdigest()
        return f"receipt-{digest[:32]}"
    return None


def _validate_inbox_input(item: object) -> JournalRecord:
    if not isinstance(item, InboxInput):
        raise _BlockedError("not an inbox input")
    if item.kind not in {"raw", "receipt"}:
        raise _BlockedError("unsupported input kind")
    if item.status not in {"pending", "blocked"}:
        raise _BlockedError("input is not pending or blocked")
    input_id = _input_identity(item)
    if not _valid_input_id(input_id):
        raise _BlockedError("input identity is unavailable")
    if item.status == "pending" and not _valid_digest(item.digest):
        raise _BlockedError("input digest is unavailable")
    if item.digest is not None and not _valid_digest(item.digest):
        raise _BlockedError("invalid input digest")
    try:
        safe_relative(item.path, "input")
    except ProjectBrainError:
        raise _BlockedError("input path is unsafe") from None
    size = item.size
    if size is not None:
        limit = (
            MAX_RECORD_METADATA_BYTES
            if item.status == "blocked"
            else MAX_RECORD_BYTES
        )
        if type(size) is not int or size < 0 or size > limit:
            raise _BlockedError("input size is invalid")
    if item.status == "blocked":
        reason = item.reason if item.reason in _BLOCKED_REASONS else "blocked input"
        state = "blocked"
    else:
        reason = ""
        state = "pending"
    return JournalRecord(
        input_id,
        item.digest,
        item.path,
        item.kind,
        size,
        state,
        reason,
        None,
        None,
        (state,),
    )


def _apply_staged(
    candidate: JournalRecord,
    staged: StagingResult | None,
    root: Path,
    worktree: Path,
) -> JournalRecord:
    if staged is None:
        return candidate
    if candidate.state != "pending":
        raise _BlockedError("blocked input cannot be staged")
    if candidate.kind != "raw":
        raise _BlockedError("staged input is not applicable")
    if not isinstance(staged, StagingResult) or not staged.ok:
        raise _BlockedError("staged input is not available")
    if (staged.input_id != candidate.input_id
            or staged.digest != candidate.digest
            or staged.size != candidate.size
            or staged.source_path != candidate.path
            or staged.staged_path is None):
        raise _BlockedError("staged input metadata does not match input")
    candidate = replace(candidate, staged_path=staged.staged_path)
    staged_error, _identity = _verify_staged_record(worktree, candidate)
    if staged_error:
        raise _BlockedError(staged_error)
    return candidate


def journal_input(
    root: Path,
    item: InboxInput,
    *,
    staged: StagingResult | None = None,
) -> JournalResult:
    """Persist one observed input version before processing."""
    base_id = _input_identity(item) if isinstance(item, InboxInput) else None
    base_digest = item.digest if isinstance(item, InboxInput) else None
    try:
        candidate = _validate_inbox_input(item)
        path_error = _verify_inbox_path(
            root, candidate.path, require_suffix=candidate.state == "pending"
        )
        if path_error:
            raise _BlockedError(path_error)
        with _journal_session(root) as (worktree, parent_fd, records):
            key = (candidate.input_id, candidate.digest)
            existing = _index(records).get(key)
            if existing is not None:
                if existing.path != candidate.path:
                    raise _BlockedError("input path changed for journaled version")
                if existing.kind != candidate.kind:
                    raise _BlockedError("input kind changed for journaled version")
                if existing.state in {"acknowledged", "archived"}:
                    return _ok_result(existing, changed=False)
                if existing.state == "blocked":
                    if candidate.state == "pending":
                        raise _BlockedError(existing.reason)
                    return _ok_result(existing, changed=False)
                candidate = _apply_staged(candidate, staged, root, worktree)
                if candidate.state == "blocked":
                    updated = _append_state(
                        existing, "blocked", candidate.reason
                    )
                    _store_record(parent_fd, records, updated)
                    return _ok_result(updated, changed=True)
                if (candidate.staged_path is not None
                        and existing.staged_path is None):
                    updated = replace(
                        existing, staged_path=candidate.staged_path
                    )
                    _store_record(parent_fd, records, updated)
                    return _ok_result(updated, changed=True)
                if (candidate.staged_path is not None
                        and existing.staged_path != candidate.staged_path):
                    # Keep a recorded staged copy that still holds this exact
                    # version; a staged file is never overwritten.
                    existing_error, _identity = _verify_staged_record(
                        worktree, existing
                    )
                    if not existing_error:
                        return _ok_result(existing, changed=False)
                    updated = replace(
                        existing, staged_path=candidate.staged_path
                    )
                    _store_record(parent_fd, records, updated)
                    return _ok_result(updated, changed=True)
                return _ok_result(existing, changed=False)
            candidate = _apply_staged(candidate, staged, root, worktree)
            _store_record(parent_fd, records, candidate)
            return _ok_result(candidate, changed=True)
    except _BlockedError as exc:
        return _blocked_result(
            base_id, base_digest, str(exc),
            state="unknown" if "journal update failed" in str(exc) else "blocked",
        )


def _require_version(
    input_id: object, digest: object
) -> tuple[str, str]:
    if not _valid_input_id(input_id):
        raise _BlockedError("invalid input id")
    if not _valid_digest(digest):
        raise _BlockedError("invalid input digest")
    return input_id, digest


def begin_processing(
    root: Path,
    input_id: str,
    digest: str,
) -> JournalResult:
    """Persist processing only after verifying the snapshotted exact digest."""
    try:
        input_id, digest = _require_version(input_id, digest)
        with _journal_session(root) as (worktree, parent_fd, records):
            record = _index(records).get((input_id, digest))
            if record is None:
                raise _BlockedError("input version is not journaled")
            if record.state == "processing":
                return _ok_result(record, changed=False)
            if record.state == "blocked":
                raise _BlockedError(record.reason or "input is blocked")
            if record.state in {"acknowledged", "archived"}:
                raise _BlockedError("input is already acknowledged; retry only archives")
            if record.state not in {"pending", "unresolved"}:
                raise _BlockedError("input is not ready for processing")
            source_error = _verify_source_digest(root, record)
            if source_error:
                raise _BlockedError(source_error)
            if record.kind == "raw":
                staged_error, _identity = _verify_staged_record(worktree, record)
                if staged_error:
                    raise _BlockedError(staged_error)
            updated = _append_state(record, "processing")
            _store_record(parent_fd, records, updated)
            return _ok_result(updated, changed=True)
    except _BlockedError as exc:
        return _blocked_result(
            input_id if isinstance(input_id, str) else None,
            digest if isinstance(digest, str) else None,
            str(exc),
            state="unknown" if "journal update failed" in str(exc) else "blocked",
        )


def mark_unresolved(
    root: Path,
    input_id: str,
    digest: str,
) -> JournalResult:
    """Record an incomplete or conflicted result without acknowledging it."""
    try:
        input_id, digest = _require_version(input_id, digest)
        with _journal_session(root) as (worktree, parent_fd, records):
            del worktree
            record = _index(records).get((input_id, digest))
            if record is None:
                raise _BlockedError("input version is not journaled")
            if record.state == "unresolved":
                return _ok_result(record, changed=False)
            if record.state in {"acknowledged", "archived"}:
                raise _BlockedError("input is already acknowledged")
            if record.state != "processing":
                raise _BlockedError("input is not processing")
            updated = _append_state(record, "unresolved", _UNRESOLVED_REASON)
            _store_record(parent_fd, records, updated)
            return _ok_result(updated, changed=True)
    except _BlockedError as exc:
        return _blocked_result(
            input_id if isinstance(input_id, str) else None,
            digest if isinstance(digest, str) else None,
            str(exc),
            state="unknown" if "journal update failed" in str(exc) else "blocked",
        )


def acknowledge_input(
    root: Path,
    input_id: str,
    digest: str,
    *,
    review: ReviewEvidence,
) -> JournalResult:
    """Acknowledge one exact digest after explicit review evidence and lint."""
    try:
        input_id, digest = _require_version(input_id, digest)
        if not isinstance(review, ReviewEvidence):
            raise _BlockedError("review evidence is required")
        for flag, label in (
            ("cataloged", "cataloging"),
            ("citations_reviewed", "citation review"),
            ("semantic_reviewed", "semantic review"),
            ("lint_passed", "lint review"),
            ("diff_reviewed", "diff review"),
        ):
            if getattr(review, flag) is not True:
                raise _BlockedError(f"{label} not confirmed")
        try:
            issues = validate(root)
        except (OSError, ProjectBrainError, ValueError):
            raise _BlockedError("structural lint unavailable") from None
        if issues:
            raise _BlockedError("structural lint failed")
        with _journal_session(root) as (worktree, parent_fd, records):
            record = _index(records).get((input_id, digest))
            if record is None:
                raise _BlockedError("input version is not journaled")
            if record.state == "acknowledged":
                return _ok_result(record, changed=False)
            if record.state == "archived":
                raise _BlockedError("input is already archived")
            if record.state not in {"processing", "unresolved"}:
                raise _BlockedError("input is not ready for acknowledgment")
            source_error = _verify_source_digest(root, record)
            if source_error:
                raise _BlockedError(source_error)
            if record.kind == "raw":
                staged_error, _identity = _verify_staged_record(worktree, record)
                if staged_error:
                    raise _BlockedError(staged_error)
            updated = _append_state(record, "acknowledged")
            _store_record(parent_fd, records, updated)
            return _ok_result(updated, changed=True)
    except _BlockedError as exc:
        return _blocked_result(
            input_id if isinstance(input_id, str) else None,
            digest if isinstance(digest, str) else None,
            str(exc),
            state="unknown" if "journal update failed" in str(exc) else "blocked",
        )


def _default_archive_path(record: JournalRecord) -> str | None:
    digest = record.digest
    if not _valid_input_id(record.input_id) or digest is None:
        return None
    if not _valid_digest(digest):
        return None
    suffix = Path(record.path).suffix.lower()
    if suffix not in _ALLOWED_SUFFIXES:
        return None
    relative = ingestion.archive_relative_path(record.input_id, digest, suffix)
    parts = ingestion._private_parts(relative)
    if parts is None:
        return None
    return "/".join(parts)


def _read_private_exact(
    worktree: Path,
    relative: str,
    digest: str,
    size: int,
    max_bytes: int,
) -> tuple[bytes | None, str]:
    parts = ingestion._private_parts(relative)
    if parts is None or len(parts) < 2:
        return None, "private path is not contained"
    parent_fd, identities, error = ingestion._walk_chain(worktree, parts[:-1])
    if parent_fd is None:
        return None, error or "private file is unavailable"
    try:
        data, _identity, read_error = ingestion._read_private_entry(
            parent_fd, parts[-1], max_bytes
        )
        if read_error or data is None:
            return None, read_error or "private file is unreadable"
        if len(data) != size or hashlib.sha256(data).hexdigest() != digest:
            return None, "private file digest changed"
        ok, reason = ingestion._verify_chain_identities(
            worktree, parts[:-1], identities
        )
        if not ok:
            return None, reason
        return data, ""
    finally:
        os.close(parent_fd)


def _verify_archive_present(
    worktree: Path,
    record: JournalRecord,
    archive_path: str,
) -> str:
    if not _valid_digest(record.digest) or record.size is None:
        return "archived metadata is unavailable"
    parts = ingestion._private_parts(archive_path)
    if parts is None:
        return "archive path is not contained"
    prefix = ingestion._private_parts(PRIVATE_ARCHIVE_DIR)
    if prefix is None or parts[:-1] != prefix:
        return "archive path is not contained"
    max_bytes = ingestion._bounds()["file_bytes"]
    if record.size > max_bytes:
        return "archived input exceeds size limit"
    data, error = _read_private_exact(
        worktree, archive_path, record.digest, record.size, max_bytes
    )
    if data is None:
        if error == "not private":
            return "archive destination is not private"
        if error == "changed entry":
            return "archive destination changed during verification"
        if error == "missing input":
            return "archived file is missing or changed"
        return error or "archived file is missing or changed"
    git_error = _verify_private_git(worktree, archive_path, "archive target")
    if git_error:
        return git_error
    return ""


def _inspect_archive_target(
    parent_fd: int,
    name: str,
    digest: str,
    size: int,
    max_bytes: int,
) -> tuple[str, str, tuple[int, int] | None]:
    """Classify an existing archive destination without changing it.

    The destination is only read and never overwritten. It is accepted as the
    archived copy only when it is a private, regular file that holds the
    exact version. Any other existing entry is refused with a content-free
    reason. The identity of an accepted destination is reported so that the
    final verification can check the same entry.
    """
    try:
        info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return "absent", "", None
    except OSError:
        return "present", "archive destination already exists", None
    if stat_module.S_ISLNK(info.st_mode):
        return (
            "present",
            "archive destination already exists and is a symlink",
            None,
        )
    if not stat_module.S_ISREG(info.st_mode):
        return (
            "present",
            "archive destination already exists and is not a regular file",
            None,
        )
    if stat_module.S_IMODE(info.st_mode) & ingestion._PRIVATE_MODE_MASK:
        return (
            "present",
            "archive destination already exists and is not private",
            None,
        )
    data, identity, read_error = ingestion._read_private_entry(
        parent_fd, name, max_bytes
    )
    if read_error == "not private":
        return (
            "present",
            "archive destination already exists and is not private",
            None,
        )
    if read_error == "changed entry":
        return (
            "present",
            "archive destination changed during inspection",
            None,
        )
    if read_error or data is None or identity is None:
        return "present", "archive destination already exists", None
    if (info.st_dev, info.st_ino) != identity:
        # The entry was swapped between the inspection and the read.
        return (
            "present",
            "archive destination changed during inspection",
            None,
        )
    if len(data) != size or hashlib.sha256(data).hexdigest() != digest:
        return "present", "archive destination already exists", None
    return "present", "", identity


def _archive_target_reason(read_error: str) -> str:
    """Map one private read failure to a content-free archive reason."""
    if read_error == "not private":
        return "archive destination is not private"
    if read_error == "changed entry":
        return "archive destination changed during verification"
    return "archive destination verification failed"


def _perform_archive(
    worktree: Path,
    record: JournalRecord,
    archive_path: str,
    expected_identity: tuple[int, int] | None = None,
) -> str:
    staged_parts = ingestion._private_parts(record.staged_path or "")
    target_parts = ingestion._private_parts(archive_path)
    if staged_parts is None or target_parts is None or len(target_parts) < 2:
        return "archive path is not contained"
    if not _valid_digest(record.digest) or record.size is None:
        return "input identity is unavailable"
    max_bytes = ingestion._bounds()["file_bytes"]
    if record.size > max_bytes:
        return "staged input exceeds size limit"
    staged_parent_fd, staged_ids, error = ingestion._walk_chain(
        worktree, staged_parts[:-1]
    )
    if staged_parent_fd is None:
        return error or "staged input is missing or unsafe"
    archive_parent_fd: int | None = None
    temp_name: str | None = None
    try:
        try:
            data, identity, read_error = ingestion._read_private_entry(
                staged_parent_fd, staged_parts[-1], max_bytes
            )
        except OSError:
            return "staged input is missing or unsafe"
        if read_error or data is None:
            return ingestion._staged_read_reason(read_error)
        if expected_identity is not None and identity != expected_identity:
            # The staged path no longer holds the entry that was verified.
            return "staged input changed during verification"
        if (len(data) != record.size
                or hashlib.sha256(data).hexdigest() != record.digest):
            return "staged input digest changed"
        ok, reason = ingestion._verify_chain_identities(
            worktree, staged_parts[:-1], staged_ids
        )
        if not ok:
            return reason
        staged_git = _verify_private_git(worktree, record.staged_path or "", "staged input")
        if staged_git:
            return staged_git
        archive_parent_fd, archive_ids, chain_error = ingestion._walk_chain(
            worktree, target_parts[:-1], create=True
        )
        if archive_parent_fd is None:
            return chain_error or "archive directory is unavailable"
        # An existing destination is never overwritten. It is accepted only
        # when it is a private, regular file that holds the exact version.
        existing, existing_reason, existing_identity = _inspect_archive_target(
            archive_parent_fd,
            target_parts[-1],
            record.digest,
            record.size,
            max_bytes,
        )
        if existing == "present" and existing_reason:
            return existing_reason
        # The destination that the final verification has to find again.
        target_identity = existing_identity
        # The archive directory holds private copies. A directory that
        # already exists is used only when it is private; its mode is never
        # changed.
        mode_error = ingestion.private_directory_error(
            worktree, target_parts[:-1]
        )
        if mode_error:
            return mode_error
        git_error = _verify_private_git(worktree, archive_path, "archive target")
        if git_error:
            return git_error
        ok, reason = ingestion._verify_chain_identities(
            worktree, target_parts[:-1], archive_ids
        )
        if not ok:
            return reason
        temp_name = f".archive-{record.input_id}-{secrets.token_hex(8)}.tmp"
        try:
            temp_fd = os.open(
                temp_name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                0o600,
                dir_fd=archive_parent_fd,
            )
        except OSError:
            temp_name = None
            return "archive transition failed"
        try:
            try:
                os.fchmod(temp_fd, 0o600)
                _write_all(temp_fd, data)
                _fsync_file(temp_fd)
            except OSError:
                return "archive transition failed"
        finally:
            os.close(temp_fd)
        stored, stored_error = ingestion._read_entry_bytes(
            archive_parent_fd, temp_name, max_bytes
        )
        if (stored_error or stored is None or len(stored) != len(data)
                or hashlib.sha256(stored).hexdigest() != record.digest):
            return "archive verification failed"
        temp_identity, temp_identity_error = ingestion._private_entry_identity(
            archive_parent_fd, temp_name
        )
        if temp_identity_error or temp_identity is None:
            return "archive verification failed"
        ok, reason = ingestion._verify_chain_identities(
            worktree, target_parts[:-1], archive_ids
        )
        if not ok:
            return reason
        git_error = _verify_private_git(worktree, archive_path, "archive target")
        if git_error:
            return git_error
        try:
            _link_no_overwrite(
                archive_parent_fd, temp_name, target_parts[-1]
            )
            # The destination is the entry that was written and verified.
            target_identity = temp_identity
        except FileExistsError:
            existing, existing_reason, existing_identity = _inspect_archive_target(
                archive_parent_fd,
                target_parts[-1],
                record.digest,
                record.size,
                max_bytes,
            )
            if existing == "absent" or existing_reason:
                return existing_reason or "archive destination already exists"
            target_identity = existing_identity
        except OSError:
            return "archive transition failed"
        # The destination is read again through the same strict private read,
        # and it has to be the entry that was inspected or written above.
        target_data, target_identity_now, target_error = (
            ingestion._read_private_entry(
                archive_parent_fd, target_parts[-1], max_bytes
            )
        )
        if target_error or target_data is None or target_identity_now is None:
            return _archive_target_reason(target_error)
        if (len(target_data) != record.size
                or hashlib.sha256(target_data).hexdigest() != record.digest):
            return "archive destination verification failed"
        if target_identity is not None and target_identity_now != target_identity:
            return "archive destination changed during verification"
        try:
            _fsync_dir(archive_parent_fd)
        except OSError:
            return "archive transition failed"
        ok, reason = ingestion._verify_chain_identities(
            worktree, target_parts[:-1], archive_ids
        )
        if not ok:
            return reason
        git_error = _verify_private_git(worktree, archive_path, "archive target")
        if git_error:
            return git_error
        final_identity, final_error = ingestion._private_entry_identity(
            staged_parent_fd, staged_parts[-1]
        )
        if final_error:
            return ingestion._staged_read_reason(final_error)
        if final_identity != identity:
            return "staged input changed during verification"
        return ""
    finally:
        if archive_parent_fd is not None:
            if temp_name is not None:
                try:
                    _unlink_entry(archive_parent_fd, temp_name)
                except OSError:
                    pass
            os.close(archive_parent_fd)
        os.close(staged_parent_fd)


def _cleanup_staged(worktree: Path, record: JournalRecord) -> str:
    """Remove the staged copy that the archived copy replaced.

    The copy is removed only when it still holds the archived version and
    still is the same entry, so a copy that was widened or swapped while it
    was checked is never removed. A copy that is already gone is reported as
    removed only after the parent directory is flushed. The returned reason is
    empty when the copy is gone and content-free otherwise.
    """
    if record.staged_path not in _accepted_staged_paths(record):
        return ""
    if not _valid_digest(record.digest) or record.size is None:
        return ""
    parts = ingestion._private_parts(record.staged_path)
    if parts is None or len(parts) < 2:
        return ""
    mode_error = ingestion.private_directory_error(worktree, parts[:-1])
    if mode_error:
        return "staged copy could not be removed"
    parent_fd, identities, _ = ingestion._walk_chain(worktree, parts[:-1])
    if parent_fd is None:
        # The private staging directory is gone, and so is the copy.
        return ""
    try:
        max_bytes = ingestion._bounds()["file_bytes"]
        data, identity, read_error = ingestion._read_private_entry(
            parent_fd, parts[-1], max_bytes
        )
        if read_error == "missing input":
            # The copy is already gone, but the removal is only durable once
            # the parent directory is flushed. A removal that was never
            # confirmed is retried here instead of being reported as done.
            try:
                _fsync_dir(parent_fd)
            except OSError:
                return "staged copy removal was not confirmed"
            return ""
        if read_error or data is None:
            return "staged copy could not be removed"
        if (len(data) != record.size
                or hashlib.sha256(data).hexdigest() != record.digest):
            # A copy that is not the private, stable copy of this version is
            # never removed.
            return "staged copy changed during cleanup"
        ok, _ = ingestion._verify_chain_identities(
            worktree, parts[:-1], identities
        )
        if not ok:
            return "staged copy could not be removed"
        # The entry is checked again immediately before the unlink, so a
        # copy that was swapped after the read is never removed.
        current, current_error = ingestion._private_entry_identity(
            parent_fd, parts[-1]
        )
        if current_error or current != identity:
            return "staged copy changed during cleanup"
        try:
            _unlink_entry(parent_fd, parts[-1])
        except OSError:
            return "staged copy could not be removed"
        try:
            _fsync_dir(parent_fd)
        except OSError:
            return "staged copy removal was not confirmed"
        return ""
    finally:
        os.close(parent_fd)


def archive_acknowledged(
    root: Path,
    input_id: str,
    digest: str,
) -> JournalResult:
    """Finish the archive transition for one acknowledged exact digest."""
    target_rel: str | None = None
    try:
        input_id, digest = _require_version(input_id, digest)
        with _journal_session(root) as (worktree, parent_fd, records):
            record = _index(records).get((input_id, digest))
            if record is None:
                raise _BlockedError("input version is not journaled")
            if record.state == "archived":
                if record.archive_path is None:
                    raise _BlockedError("archived file is missing or changed")
                archive_error = _verify_archive_present(
                    worktree, record, record.archive_path
                )
                if archive_error:
                    raise _BlockedError(archive_error)
                cleanup_error = _cleanup_staged(worktree, record)
                return _ok_result(
                    record, changed=False, cleanup_error=cleanup_error
                )
            if record.state != "acknowledged":
                raise _BlockedError("input is not acknowledged")
            if record.kind != "raw":
                raise _BlockedError("archive is not supported for this input")
            # The acknowledged digest is the reviewed version. The archive is
            # built from the verified private staged copy, so a later edit of
            # the inbox source neither changes nor blocks the archived bytes.
            staged_error, staged_identity = _verify_staged_record(worktree, record)
            if staged_error:
                raise _BlockedError(staged_error)
            assert record.digest is not None
            assert record.size is not None
            assert record.staged_path is not None
            staging = StagingResult(
                "staged",
                record.input_id,
                record.digest,
                record.size,
                record.path,
                record.staged_path,
                "",
            )
            preflight = ingestion.preflight_archive(root, staging)
            expected_identity: tuple[int, int] | None = None
            if preflight.ok:
                target_rel = preflight.archive_path
                expected_identity = preflight.staged_identity
                if expected_identity is None:
                    expected_identity = staged_identity
                elif expected_identity != staged_identity:
                    raise _BlockedError(
                        "staged input changed during verification"
                    )
            elif preflight.reason == "archive destination already exists":
                target_rel = _default_archive_path(record)
                expected_identity = staged_identity
                if target_rel is None:
                    raise _BlockedError("archive path is not contained")
            else:
                raise _BlockedError(preflight.reason or "archive preflight failed")
            if target_rel is None:
                raise _BlockedError("archive path is not contained")
            archive_error = _perform_archive(
                worktree, record, target_rel, expected_identity
            )
            if archive_error:
                raise _BlockedError(archive_error)
            updated = replace(
                _append_state(record, "archived"),
                archive_path=target_rel,
            )
            try:
                _store_record(parent_fd, records, updated)
            except _BlockedError as exc:
                return JournalResult(
                    False, "unknown", input_id, digest, str(exc),
                    record.staged_path, target_rel, False,
                )
            cleanup_error = _cleanup_staged(worktree, updated)
            return JournalResult(
                True, "archived", updated.input_id, updated.digest, "",
                updated.staged_path, target_rel, True, cleanup_error,
            )
    except _BlockedError as exc:
        reason = str(exc)
        state = "unknown" if "journal update failed" in reason else "blocked"
        return _blocked_result(
            input_id if isinstance(input_id, str) else None,
            digest if isinstance(digest, str) else None,
            reason,
            state=state,
            archive_path=target_rel,
        )


def journal_records(root: Path) -> tuple[JournalRecord, ...]:
    try:
        with _journal_session(root) as (worktree, parent_fd, records):
            del worktree, parent_fd
            return tuple(records)
    except _BlockedError as exc:
        raise ProjectBrainError(f"inbox journal unavailable: {exc}") from None


def journal_records_readonly(root: Path) -> tuple[JournalRecord, ...]:
    """Read journal metadata without creating or changing private storage.

    The lookup never creates the private directory, the lock file or the
    journal itself, so a curation preview and `pb journal list` stay read-only.
    It never changes Git state. The worktree root is checked the way the
    writer checks it, so a path that is not the Git worktree root fails
    closed instead of reporting an empty journal. An unreadable or malformed
    journal fails closed too.
    """
    try:
        worktree, worktree_error = ingestion._private_worktree(root)
        if worktree is None:
            raise _BlockedError(worktree_error)
        journal_parts = ingestion._private_parts(PRIVATE_JOURNAL_FILE)
        if journal_parts is None:
            raise _BlockedError("journal path is not contained")
        parent_parts = journal_parts[:-1]
        mode_error = ingestion.private_directory_error(worktree, parent_parts)
        if mode_error:
            raise _BlockedError(mode_error)
        parent_fd, identities, chain_error = ingestion._walk_chain(
            worktree, parent_parts, create=False
        )
        if parent_fd is None:
            if chain_error == "missing":
                return ()
            raise _BlockedError(chain_error or "journal directory is unavailable")
        try:
            ok, reason = ingestion._verify_chain_identities(
                worktree, parent_parts, identities
            )
            if not ok:
                raise _BlockedError(reason)
            mode_error = ingestion.private_directory_error(worktree, parent_parts)
            if mode_error:
                raise _BlockedError(mode_error)
            records = _read_journal(parent_fd, journal_parts[-1])
        finally:
            os.close(parent_fd)
        return tuple(records)
    except _BlockedError as exc:
        raise ProjectBrainError(f"inbox journal unavailable: {exc}") from None


def recover_archives(root: Path) -> tuple[JournalResult, ...]:
    """On restart, finish only acknowledged archives and never resynthesize."""
    try:
        records = journal_records(root)
    except ProjectBrainError as exc:
        raise ProjectBrainError(str(exc)) from None
    results: list[JournalResult] = []
    for record in records:
        if record.kind != "raw" or record.state != "acknowledged" or record.digest is None:
            continue
        results.append(
            archive_acknowledged(root, record.input_id, record.digest)
        )
    return tuple(results)

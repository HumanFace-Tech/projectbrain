"""Recoverable private archive and approved shelf publication (2.2).

This module completes the local, offline publication slice over an explicitly
approved private rewrite proposal. It verifies the bound source version,
candidate bytes, configured knowledge path, exact destination path and actual
destination state before any shelf action; archives the exact staged source
privately without overwriting an existing archive copy; applies bounded
candidate/archive lint checks and fails closed when the archive cannot be
scanned or lint is unavailable; and writes the exact candidate to one shelf
file without replacing unrelated edits. The candidate temporary file is
created in private review storage, never in the shared knowledge tree, and
only its final link or rename into the destination directory touches the
shelf. An existing destination is stat-checked again immediately before that
rename. The check and the rename are separate system calls, so an edit that
lands between them is not protected.

Multi-file operations are not one atomic transaction. A content-free private
publication record is committed immediately before a shelf action and updated
after it. Interruptions leave the record in ``publishing`` state with a
deterministic usable temporary name, so a retry can either resume an untouched
destination or recognize the exact candidate already written and finish the
record. Ambiguous filesystem state is reported as ``recovery-required``;
nothing here deletes raw input, staged copies, candidate files, archive
copies or partial temporary artifacts.

This module uses the shared curation lock and review lock, so cooperating
curation/capture and review operations serialize with publication. Those
locks and private storage checks are point-in-time checks, not isolation:
same-UID processes and privileged tools can still read or alter files.
Approval records are unauthenticated caller assertions. Passing lint or
publishing does not prove wording is generic, name-free, quote-free,
anonymous or safe, and no model, profile or network access occurs here.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import os
import re
import secrets
import stat as stat_module
from collections.abc import Iterator
from dataclasses import dataclass, replace
from pathlib import Path

from . import (
    inbox_journal,
    ingestion,
    repository,
    sensitivity_approval,
    sensitivity_lint,
    sensitivity_review,
    validation,
)
from .errors import ProjectBrainError
from .sensitivity_approval import (
    DESTINATION_ABSENT,
    DestinationState,
    SourceVersion,
    verify_approval,
)

__all__ = [
    "MAX_RECORDS",
    "MAX_STATE_BYTES",
    "PHASE_PUBLISHED",
    "PHASE_PUBLISHING",
    "PRIVATE_PUBLISH_DIR",
    "PRIVATE_PUBLISH_STATE",
    "RECOVERY_REQUIRED_STATUS",
    "STATE_VERSION",
    "PublicationRecord",
    "PublicationResult",
    "publish_approved",
    "recover_publications",
]

PRIVATE_PUBLISH_DIR = f"{ingestion.PRIVATE_INBOX}/publish"
PRIVATE_PUBLISH_STATE = f"{PRIVATE_PUBLISH_DIR}/state.json"
STATE_VERSION = 2
MAX_STATE_BYTES = 1_000_000
MAX_RECORDS = 2000
PHASE_PUBLISHING = "publishing"
PHASE_PUBLISHED = "published"
PUBLISHED_STATUS = "published"
BLOCKED_STATUS = "blocked"
RECOVERY_REQUIRED_STATUS = "recovery-required"
REASON_RECOVERY_REQUIRED = (
    "publication interrupted or uncertain; explicit recovery required"
)
REASON_STATE_RECOVERY_REQUIRED = (
    "publication state update was replaced but final verification or "
    "durability sync failed; recovery required"
)

_STATE_KEYS = frozenset({"version", "records"})
_RECORD_KEYS = frozenset({
    "proposal_id",
    "source_id",
    "source_digest",
    "knowledge_path",
    "destination",
    "expected_destination_state",
    "candidate_digest",
    "candidate_size",
    "archive_path",
    "archive_size",
    "phase",
    "temp_name",
})
_STATE_VALUE_KEYS = frozenset({"presence", "digest", "size"})
_SHA256 = re.compile(r"[0-9a-f]{64}")
_TEMP_TOKEN = re.compile(r"[0-9a-f]{16}")
_PROPOSAL_ID = re.compile(r"rewrite-[0-9a-f]{64}")
_PRIVATE_MODE_MASK = 0o077
_MAX_DESTINATION_BYTES = int(sensitivity_approval.MAX_DESTINATION_BYTES)


class _BlockedError(Exception):
    pass


class _RecoveryRequired(Exception):
    pass


@dataclass(frozen=True)
class PublicationRecord:
    """Content-free metadata for one private publication intent/result."""

    proposal_id: str
    source: SourceVersion
    knowledge_path: str
    destination: str
    expected_destination_state: DestinationState
    candidate_digest: str
    candidate_size: int
    archive_path: str
    archive_size: int
    phase: str
    temp_name: str

    def manifest(self) -> dict[str, object]:
        return {
            "proposal_id": self.proposal_id,
            "source_id": self.source.source_id,
            "source_digest": self.source.digest,
            "knowledge_path": self.knowledge_path,
            "destination": self.destination,
            "expected_destination_state": (
                self.expected_destination_state.manifest()
            ),
            "candidate_digest": self.candidate_digest,
            "candidate_size": self.candidate_size,
            "archive_path": self.archive_path,
            "archive_size": self.archive_size,
            "phase": self.phase,
        }


@dataclass(frozen=True)
class PublicationResult:
    """Content-free result of one publication or recovery attempt."""

    ok: bool
    status: str
    reason: str = ""
    proposal_id: str | None = None
    source_id: str | None = None
    source_digest: str | None = None
    knowledge_path: str | None = None
    destination: str | None = None
    candidate_digest: str | None = None
    candidate_size: int | None = None
    archive_path: str | None = None
    phase: str | None = None
    changed: bool = False

    @property
    def blocked(self) -> bool:
        return not self.ok

    @property
    def published(self) -> bool:
        return self.ok and self.status == PUBLISHED_STATUS

    @property
    def recovery_required(self) -> bool:
        return self.status == RECOVERY_REQUIRED_STATUS

    @property
    def safety_verified(self) -> bool:
        return False

    @property
    def generic_rewrite_verified(self) -> bool:
        return False

    @property
    def authenticated(self) -> bool:
        return False

    def manifest(self) -> dict[str, object]:
        return {
            "ok": self.ok,
            "status": self.status,
            "reason": self.reason,
            "proposal_id": self.proposal_id,
            "source_id": self.source_id,
            "source_digest": self.source_digest,
            "knowledge_path": self.knowledge_path,
            "destination": self.destination,
            "candidate_digest": self.candidate_digest,
            "candidate_size": self.candidate_size,
            "archive_path": self.archive_path,
            "phase": self.phase,
            "changed": self.changed,
            "recovery_required": self.recovery_required,
            "safety_verified": self.safety_verified,
            "generic_rewrite_verified": self.generic_rewrite_verified,
            "authenticated": self.authenticated,
        }


def _blocked(reason: str, proposal_id: str | None = None) -> PublicationResult:
    return PublicationResult(
        False, BLOCKED_STATUS, reason, proposal_id=proposal_id
    )


def _recovery(
    reason: str,
    proposal_id: str | None = None,
    record: PublicationRecord | None = None,
) -> PublicationResult:
    if record is not None:
        return PublicationResult(
            False,
            RECOVERY_REQUIRED_STATUS,
            reason,
            proposal_id=record.proposal_id,
            source_id=record.source.source_id,
            source_digest=record.source.digest,
            knowledge_path=record.knowledge_path,
            destination=record.destination,
            candidate_digest=record.candidate_digest,
            candidate_size=record.candidate_size,
            archive_path=record.archive_path,
            phase=record.phase,
            changed=False,
        )
    return PublicationResult(
        False,
        RECOVERY_REQUIRED_STATUS,
        reason,
        proposal_id=proposal_id,
    )


def _published_result(
    record: PublicationRecord, *, changed: bool
) -> PublicationResult:
    return PublicationResult(
        True,
        PUBLISHED_STATUS,
        "",
        proposal_id=record.proposal_id,
        source_id=record.source.source_id,
        source_digest=record.source.digest,
        knowledge_path=record.knowledge_path,
        destination=record.destination,
        candidate_digest=record.candidate_digest,
        candidate_size=record.candidate_size,
        archive_path=record.archive_path,
        phase=record.phase,
        changed=changed,
    )


def _publish_parts(relative: str) -> tuple[str, ...]:
    parts = ingestion._private_parts(relative)
    if parts is None:
        raise _BlockedError("private publication path is not contained")
    return parts


def _state_json(state: DestinationState) -> dict[str, object]:
    return {
        "presence": state.presence,
        "digest": state.digest,
        "size": state.size,
    }


def _parse_state_value(raw: object) -> DestinationState:
    if not isinstance(raw, dict) or set(raw) != _STATE_VALUE_KEYS:
        raise _BlockedError("publication storage is malformed")
    state = DestinationState(raw["presence"], raw["digest"], raw["size"])  # type: ignore[arg-type]
    if sensitivity_approval._destination_state_reason(state):
        raise _BlockedError("publication storage is malformed")
    return state


def _valid_temp_name(proposal_id: str, temp_name: object) -> bool:
    if not isinstance(temp_name, str):
        return False
    prefix = f".projectbrain-publish-{proposal_id}-"
    if not temp_name.startswith(prefix) or not temp_name.endswith(".tmp"):
        return False
    token = temp_name[len(prefix):-len(".tmp")]
    return bool(_TEMP_TOKEN.fullmatch(token))


def _archive_path_for(
    source_id: str, source_digest: str, suffix: str
) -> str:
    if suffix not in ingestion.ALLOWED_SUFFIXES:
        raise _BlockedError("unsupported source file type")
    relative = ingestion.archive_relative_path(
        source_id, source_digest, suffix
    )
    parts = ingestion._private_parts(relative)
    prefix = ingestion._private_parts(ingestion.PRIVATE_ARCHIVE_DIR)
    if (
        parts is None
        or prefix is None
        or len(parts) != len(prefix) + 1
        or parts[:-1] != prefix
    ):
        raise _BlockedError("private archive path is not contained")
    return "/".join(parts)


def _archive_path_reason(
    path: object, source_id: str, source_digest: str
) -> str:
    if not isinstance(path, str):
        return "publication storage is malformed"
    parts = ingestion._private_parts(path)
    prefix = ingestion._private_parts(ingestion.PRIVATE_ARCHIVE_DIR)
    if (
        parts is None
        or prefix is None
        or len(parts) != len(prefix) + 1
        or parts[:-1] != prefix
    ):
        return "publication storage is malformed"
    base = f"{source_id}-{source_digest}"
    name = parts[-1]
    if not name.startswith(base):
        return "publication storage is malformed"
    suffix = name[len(base):]
    if suffix != suffix.lower() or suffix not in ingestion.ALLOWED_SUFFIXES:
        return "publication storage is malformed"
    return ""


def _parse_record(entry: object) -> PublicationRecord:
    if not isinstance(entry, dict) or set(entry) != _RECORD_KEYS:
        raise _BlockedError("publication storage is malformed")
    proposal_id = entry["proposal_id"]
    source_id = entry["source_id"]
    source_digest = entry["source_digest"]
    knowledge_path = entry["knowledge_path"]
    destination = entry["destination"]
    candidate_digest = entry["candidate_digest"]
    candidate_size = entry["candidate_size"]
    archive_path = entry["archive_path"]
    archive_size = entry["archive_size"]
    phase = entry["phase"]
    temp_name = entry["temp_name"]
    if (
        not isinstance(proposal_id, str)
        or not sensitivity_review._valid_proposal_id(proposal_id)
        or not isinstance(source_id, str)
        or not isinstance(source_digest, str)
        or not isinstance(knowledge_path, str)
        or not isinstance(destination, str)
        or not isinstance(candidate_digest, str)
        or type(candidate_size) is not int
        or not isinstance(archive_size, int)
        or isinstance(archive_size, bool)
        or not isinstance(phase, str)
    ):
        raise _BlockedError("publication storage is malformed")
    if sensitivity_approval._source_fields_reason(source_id, source_digest):
        raise _BlockedError("publication storage is malformed")
    if sensitivity_approval._knowledge_path_reason(knowledge_path):
        raise _BlockedError("publication storage is malformed")
    if sensitivity_approval._destination_reason(
        knowledge_path, destination
    ):
        raise _BlockedError("publication storage is malformed")
    if (
        not _SHA256.fullmatch(candidate_digest)
        or candidate_size < 0
        or candidate_size > sensitivity_review._parse_limit()
    ):
        raise _BlockedError("publication storage is malformed")
    max_bytes = ingestion._bounds()["file_bytes"]
    if archive_size < 0 or archive_size > max_bytes:
        raise _BlockedError("publication storage is malformed")
    if _archive_path_reason(archive_path, source_id, source_digest):
        raise _BlockedError("publication storage is malformed")
    assert isinstance(archive_path, str)
    if phase not in {PHASE_PUBLISHING, PHASE_PUBLISHED}:
        raise _BlockedError("publication storage is malformed")
    if not _valid_temp_name(proposal_id, temp_name):
        raise _BlockedError("publication storage is malformed")
    state = _parse_state_value(entry["expected_destination_state"])
    record = PublicationRecord(
        proposal_id=proposal_id,
        source=SourceVersion(source_id, source_digest),
        knowledge_path=knowledge_path,
        destination=destination,
        expected_destination_state=state,
        candidate_digest=candidate_digest,
        candidate_size=candidate_size,
        archive_path=archive_path,
        archive_size=archive_size,
        phase=phase,
        temp_name=temp_name,  # type: ignore[arg-type]
    )
    expected_id = sensitivity_review.proposal_id_for(
        source_id=source_id,
        source_digest=source_digest,
        knowledge_path=knowledge_path,
        destination=destination,
        expected_destination_state=state,
        candidate_digest=candidate_digest,
        candidate_size=candidate_size,
    )
    if proposal_id != expected_id:
        raise _BlockedError("publication storage is malformed")
    return record


def _parse_state(data: bytes) -> list[PublicationRecord]:
    if not data:
        raise _BlockedError("publication storage is malformed")
    try:
        raw = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise _BlockedError("publication storage is malformed") from None
    if not isinstance(raw, dict) or set(raw) != _STATE_KEYS:
        raise _BlockedError("publication storage is malformed")
    version = raw.get("version")
    if type(version) is not int:
        raise _BlockedError("publication storage is malformed")
    if version != STATE_VERSION:
        raise _BlockedError("publication storage version is unsupported")
    raw_records = raw.get("records")
    if not isinstance(raw_records, list):
        raise _BlockedError("publication storage is malformed")
    if len(raw_records) > MAX_RECORDS:
        raise _BlockedError("publication record limit reached")
    records: list[PublicationRecord] = []
    seen: set[str] = set()
    for entry in raw_records:
        record = _parse_record(entry)
        if record.proposal_id in seen:
            raise _BlockedError("publication storage is malformed")
        seen.add(record.proposal_id)
        records.append(record)
    return sorted(records, key=lambda item: item.proposal_id)


def _record_json(record: PublicationRecord) -> dict[str, object]:
    return {
        "proposal_id": record.proposal_id,
        "source_id": record.source.source_id,
        "source_digest": record.source.digest,
        "knowledge_path": record.knowledge_path,
        "destination": record.destination,
        "expected_destination_state": _state_json(
            record.expected_destination_state
        ),
        "candidate_digest": record.candidate_digest,
        "candidate_size": record.candidate_size,
        "archive_path": record.archive_path,
        "archive_size": record.archive_size,
        "phase": record.phase,
        "temp_name": record.temp_name,
    }


def _serialize_state(records: list[PublicationRecord]) -> bytes:
    if len(records) > MAX_RECORDS:
        raise _BlockedError("publication record limit reached")
    ordered = sorted(records, key=lambda item: item.proposal_id)
    payload = {
        "version": STATE_VERSION,
        "records": [_record_json(record) for record in ordered],
    }
    encoded = (
        json.dumps(
            payload, ensure_ascii=True, sort_keys=True, separators=(",", ":")
        )
        + "\n"
    ).encode("utf-8")
    if len(encoded) > MAX_STATE_BYTES:
        raise _BlockedError("publication storage is too large")
    return encoded


def _publish_git_check(
    worktree: Path,
    relatives: tuple[str, ...] = (
        PRIVATE_PUBLISH_DIR,
        PRIVATE_PUBLISH_STATE,
    ),
) -> None:
    try:
        if ingestion._git_tracked(worktree, ingestion.PRIVATE_DIR):
            raise _BlockedError("private storage is tracked by Git")
        for relative in relatives:
            if not ingestion._git_ignored(worktree, relative):
                raise _BlockedError(
                    ingestion.private_ignore_reason("publication storage")
                )
            if ingestion._git_tracked(worktree, relative):
                raise _BlockedError(
                    "private publication storage is tracked by Git"
                )
    except ProjectBrainError as exc:
        raise _BlockedError(str(exc)) from None


def _read_publish_state(
    parent_fd: int, name: str
) -> list[PublicationRecord]:
    data, _identity, read_error = ingestion._read_private_entry(
        parent_fd, name, int(MAX_STATE_BYTES)
    )
    if read_error == "missing input":
        return []
    if read_error == "symlinked input":
        raise _BlockedError("publication storage is a symlink")
    if read_error == "not private":
        raise _BlockedError("publication storage is not private")
    if read_error == "unsupported file type":
        raise _BlockedError("publication storage is not a regular file")
    if read_error == "oversized input":
        raise _BlockedError("publication storage is too large")
    if read_error == "changed entry":
        raise _BlockedError("publication storage changed during read")
    if read_error or data is None:
        raise _BlockedError("publication storage is unreadable")
    if len(data) > int(MAX_STATE_BYTES):
        raise _BlockedError("publication storage is too large")
    return _parse_state(data)


def _verify_publish_storage_after_write(
    worktree: Path,
    publish_parts: tuple[str, ...],
    publish_ids: tuple[tuple[int, int], ...],
) -> None:
    ok, _reason = ingestion._verify_chain_identities(
        worktree, publish_parts, publish_ids
    )
    if not ok:
        raise _BlockedError("private path changed during verification")
    mode_error = ingestion.private_directory_error(worktree, publish_parts)
    if mode_error:
        raise _BlockedError(mode_error)
    _publish_git_check(worktree)


def _write_publish_state(
    parent_fd: int,
    records: list[PublicationRecord],
    *,
    worktree: Path,
    publish_parts: tuple[str, ...],
    publish_ids: tuple[tuple[int, int], ...],
) -> None:
    payload = _serialize_state(records)
    name = Path(PRIVATE_PUBLISH_STATE).name
    temp_name = f".publish-state-{os.getpid()}-{secrets.token_hex(8)}.tmp"
    created_identity: tuple[int, int] | None = None
    replaced = False
    try:
        try:
            fd = os.open(
                temp_name,
                os.O_WRONLY
                | os.O_CREAT
                | os.O_EXCL
                | os.O_NOFOLLOW
                | os.O_CLOEXEC,
                0o600,
                dir_fd=parent_fd,
            )
        except OSError:
            raise _BlockedError("publication state update failed") from None
        try:
            try:
                opened = os.fstat(fd)
                created_identity = (opened.st_dev, opened.st_ino)
                if not stat_module.S_ISREG(opened.st_mode):
                    raise _BlockedError("publication state update failed")
                os.fchmod(fd, 0o600)
                ingestion._write_all(fd, payload)
                os.fsync(fd)
                after = os.fstat(fd)
                if (after.st_dev, after.st_ino) != created_identity:
                    raise _BlockedError(
                        "publication state update verification failed"
                    )
                if not stat_module.S_ISREG(after.st_mode):
                    raise _BlockedError(
                        "publication state update verification failed"
                    )
                if stat_module.S_IMODE(after.st_mode) & _PRIVATE_MODE_MASK:
                    raise _BlockedError(
                        "publication state update verification failed"
                    )
            except _BlockedError:
                raise
            except OSError:
                raise _BlockedError("publication state update failed") from None
        finally:
            os.close(fd)
        temp_data, temp_identity, temp_error = (
            ingestion._read_private_entry(
                parent_fd, temp_name, int(MAX_STATE_BYTES)
            )
        )
        if (
            temp_error
            or temp_data is None
            or temp_data != payload
            or temp_identity != created_identity
        ):
            raise _BlockedError(
                "publication state update verification failed"
            )
        _verify_publish_storage_after_write(
            worktree, publish_parts, publish_ids
        )
        try:
            os.replace(
                temp_name,
                name,
                src_dir_fd=parent_fd,
                dst_dir_fd=parent_fd,
            )
            replaced = True
        except OSError:
            raise _BlockedError("publication state update failed") from None
        post_data, post_identity, post_error = (
            ingestion._read_private_entry(
                parent_fd, name, int(MAX_STATE_BYTES)
            )
        )
        if (
            post_error
            or post_data is None
            or post_data != payload
            or post_identity != created_identity
        ):
            raise _RecoveryRequired(REASON_STATE_RECOVERY_REQUIRED)
        try:
            os.fsync(parent_fd)
        except OSError:
            raise _RecoveryRequired(REASON_STATE_RECOVERY_REQUIRED) from None
        try:
            _verify_publish_storage_after_write(
                worktree, publish_parts, publish_ids
            )
        except _BlockedError:
            raise _RecoveryRequired(REASON_STATE_RECOVERY_REQUIRED) from None
    finally:
        if not replaced and created_identity is not None:
            identity, identity_error = ingestion._private_entry_identity(
                parent_fd, temp_name
            )
            if not identity_error and identity == created_identity:
                try:
                    os.unlink(temp_name, dir_fd=parent_fd)
                except OSError:
                    pass


@contextlib.contextmanager
def _publish_state_session(
    root: Path, *, create: bool
) -> Iterator[
    tuple[
        Path,
        int,
        tuple[str, ...],
        tuple[tuple[int, int], ...],
        list[PublicationRecord],
    ]
]:
    if not ingestion._secure_io_supported():
        raise _BlockedError(
            "secure directory traversal unsupported on this platform"
        )
    storage = ingestion.preflight_private_storage(root)
    if not storage.ok:
        raise _BlockedError(storage.reason)
    worktree, error = ingestion._private_worktree(root)
    if worktree is None:
        raise _BlockedError(error)
    publish_parts = _publish_parts(PRIVATE_PUBLISH_DIR)
    state_parts = _publish_parts(PRIVATE_PUBLISH_STATE)
    if state_parts[:-1] != publish_parts:
        raise _BlockedError("private publication path is not contained")
    mode_error = ingestion.private_directory_error(
        worktree, publish_parts
    )
    if mode_error:
        raise _BlockedError(mode_error)
    _publish_git_check(worktree)
    if create:
        try:
            parent_fd, identities, chain_error = (
                sensitivity_review._walk_chain_durable(
                    worktree, publish_parts
                )
            )
        except sensitivity_review._RecoveryRequired as exc:
            raise _RecoveryRequired(str(exc)) from None
    else:
        parent_fd, identities, chain_error = ingestion._walk_chain(
            worktree, publish_parts, create=False
        )
    if parent_fd is None:
        raise _BlockedError(
            chain_error or "publication storage is unavailable"
        )
    try:
        ok, reason = ingestion._verify_chain_identities(
            worktree, publish_parts, identities
        )
        if not ok:
            raise _BlockedError(reason)
        mode_error = ingestion.private_directory_error(
            worktree, publish_parts
        )
        if mode_error:
            raise _BlockedError(mode_error)
        _publish_git_check(worktree)
        records = _read_publish_state(parent_fd, state_parts[-1])
        ok, reason = ingestion._verify_chain_identities(
            worktree, publish_parts, identities
        )
        if not ok:
            raise _BlockedError(reason)
        mode_error = ingestion.private_directory_error(
            worktree, publish_parts
        )
        if mode_error:
            raise _BlockedError(mode_error)
        _publish_git_check(worktree)
        yield worktree, parent_fd, publish_parts, identities, records
    finally:
        try:
            os.close(parent_fd)
        except OSError:
            pass


def _read_publish_records(
    root: Path,
) -> tuple[list[PublicationRecord] | None, Path | None, str]:
    if not ingestion._secure_io_supported():
        return (
            None,
            None,
            "secure directory traversal unsupported on this platform",
        )
    storage = ingestion.preflight_private_storage(root)
    if not storage.ok:
        return None, None, storage.reason
    worktree, error = ingestion._private_worktree(root)
    if worktree is None:
        return None, None, error
    publish_parts = _publish_parts(PRIVATE_PUBLISH_DIR)
    state_parts = _publish_parts(PRIVATE_PUBLISH_STATE)
    if state_parts[:-1] != publish_parts:
        return None, worktree, "private publication path is not contained"
    mode_error = ingestion.private_directory_error(
        worktree, publish_parts
    )
    if mode_error:
        return None, worktree, mode_error
    try:
        _publish_git_check(worktree)
    except _BlockedError as exc:
        return None, worktree, str(exc)
    parent_fd, identities, chain_error = ingestion._walk_chain(
        worktree, publish_parts, create=False
    )
    if parent_fd is None:
        if chain_error == "missing":
            return [], worktree, ""
        return None, worktree, chain_error or "publication storage is unavailable"
    try:
        ok, reason = ingestion._verify_chain_identities(
            worktree, publish_parts, identities
        )
        if not ok:
            return None, worktree, reason
        mode_error = ingestion.private_directory_error(
            worktree, publish_parts
        )
        if mode_error:
            return None, worktree, mode_error
        try:
            records = _read_publish_state(parent_fd, state_parts[-1])
        except _BlockedError as exc:
            return None, worktree, str(exc)
        ok, reason = ingestion._verify_chain_identities(
            worktree, publish_parts, identities
        )
        if not ok:
            return None, worktree, reason
        return records, worktree, ""
    finally:
        try:
            os.close(parent_fd)
        except OSError:
            pass


def _save_publish_record(
    root: Path,
    record: PublicationRecord,
    *,
    expect_existing: PublicationRecord | None,
) -> None:
    try:
        with _publish_state_session(root, create=True) as (
            worktree,
            parent_fd,
            publish_parts,
            identities,
            records,
        ):
            existing = next(
                (
                    item
                    for item in records
                    if item.proposal_id == record.proposal_id
                ),
                None,
            )
            if expect_existing is None:
                if existing is not None:
                    raise _BlockedError(
                        "publication record already exists for proposal"
                    )
                updated = [*records, record]
            else:
                if existing is None:
                    raise _BlockedError("publication record is missing")
                if existing != expect_existing:
                    raise _BlockedError(
                        "publication record changed during update"
                    )
                updated = [
                    record
                    if item.proposal_id == record.proposal_id
                    else item
                    for item in records
                ]
            if len(updated) > MAX_RECORDS:
                raise _BlockedError("publication record limit reached")
            _write_publish_state(
                parent_fd,
                updated,
                worktree=worktree,
                publish_parts=publish_parts,
                publish_ids=identities,
            )
    except _BlockedError:
        raise
    except sensitivity_review._RecoveryRequired as exc:
        raise _RecoveryRequired(str(exc)) from None


def _journal_source_record(
    root: Path, source_id: str, digest: str
) -> tuple[inbox_journal.JournalRecord | None, str]:
    try:
        records = inbox_journal.journal_records_readonly(root)
    except ProjectBrainError as exc:
        return None, str(exc)
    record = next(
        (
            item
            for item in records
            if item.kind == "raw"
            and item.input_id == source_id
            and item.digest == digest
        ),
        None,
    )
    if record is None:
        return None, "source version is not journaled"
    if record.staged_path is None:
        return None, "source input is not staged"
    if record.state == "blocked":
        return None, "source input is blocked"
    if record.state == "archived":
        return None, "source input is archived"
    if record.size is None:
        return None, "source input metadata is unavailable"
    if not isinstance(record.staged_path, str):
        return None, "source input path is not contained"
    return record, ""


def _load_review_evidence(
    root: Path,
    worktree: Path,
    review_ids: tuple[tuple[int, int], ...],
    review_parts: tuple[str, ...],
    record: sensitivity_review.StoredProposal,
) -> tuple[
    bytes | None,
    inbox_journal.JournalRecord | None,
    str,
]:
    knowledge, config_error = (
        sensitivity_review._configured_knowledge_path(worktree)
    )
    if config_error or knowledge is None:
        return (
            None,
            None,
            config_error
            or sensitivity_review.REASON_CONFIGURED_KNOWLEDGE_PATH,
        )
    if knowledge != record.knowledge_path:
        return (
            None,
            None,
            sensitivity_approval.REASON_KNOWLEDGE_PATH_CHANGED,
        )
    source_error = sensitivity_review._staged_source_reason(
        worktree,
        root,
        record.source.source_id,
        record.source.digest,
    )
    if source_error:
        return None, None, source_error
    journal_record, journal_error = _journal_source_record(
        root, record.source.source_id, record.source.digest
    )
    if journal_error or journal_record is None:
        return None, None, journal_error or "source version is unavailable"
    candidate, _identity, error = sensitivity_review._read_candidate(
        worktree, review_ids, review_parts, record
    )
    if error or candidate is None:
        return None, None, error or "candidate is unavailable"
    try:
        primitive = sensitivity_review._primitive_for_record(
            record, candidate
        )
    except sensitivity_review._BlockedError as exc:
        return None, None, str(exc)
    if record.review is None:
        return None, None, sensitivity_approval.REASON_NOT_APPROVED
    outcome = verify_approval(
        record.review,
        primitive,
        current_source=record.source,
        current_candidate=candidate,
        current_knowledge_path=knowledge,
        current_destination=record.destination,
        current_destination_state=record.expected_destination_state,
    )
    if not outcome.matched:
        return None, None, outcome.reason
    return candidate, journal_record, ""


def _publish_record_mismatch(
    pub: PublicationRecord,
    record: sensitivity_review.StoredProposal,
    journal_record: inbox_journal.JournalRecord,
    archive_path: str,
) -> str:
    if (
        pub.proposal_id != record.proposal_id
        or pub.source != record.source
        or pub.knowledge_path != record.knowledge_path
        or pub.destination != record.destination
        or pub.expected_destination_state
        != record.expected_destination_state
        or pub.candidate_digest != record.candidate_digest
        or pub.candidate_size != record.candidate_size
        or pub.archive_path != archive_path
        or journal_record.size is None
        or pub.archive_size != journal_record.size
    ):
        return "publication record does not match the approved binding"
    return ""


def _ensure_archive(
    worktree: Path,
    journal_record: inbox_journal.JournalRecord,
    archive_path: str,
) -> str:
    error = inbox_journal._perform_archive(
        worktree, journal_record, archive_path, expected_identity=None
    )
    if error:
        return error
    return inbox_journal._verify_archive_present(
        worktree, journal_record, archive_path
    )


def _candidate_lint_reason(root: Path, candidate: bytes) -> str:
    try:
        text = candidate.decode("utf-8")
    except UnicodeDecodeError:
        return "candidate is not UTF-8 text"
    if "\x00" in text:
        return "candidate is binary"
    name_issue = sensitivity_lint.name_evaluation_issue(text)
    if name_issue:
        return name_issue
    archive = sensitivity_lint.scan_private_archive(root)
    if archive.issue:
        return archive.issue
    overlap_issue = archive.overlap_issue(text)
    if overlap_issue:
        return overlap_issue
    try:
        issues = validation.validate(root)
    except (OSError, ProjectBrainError, ValueError):
        return "structural lint unavailable"
    if issues:
        return "structural lint failed"
    return ""


def _exact_entry(
    parent_fd: int, name: str
) -> tuple[bool, str]:
    return sensitivity_review._exact_entry_name(parent_fd, name)


def _open_shelf_parent(
    worktree: Path,
    dir_parts: tuple[str, ...],
    knowledge_len: int,
    *,
    create: bool,
) -> tuple[int | None, tuple[tuple[int, int], ...], int, str]:
    flags = ingestion._directory_flags()
    try:
        fd = os.open(worktree, flags)
    except OSError:
        return None, (), 0, "repository root is inaccessible"
    identities: list[tuple[int, int]] = []
    keep = False
    try:
        for index, part in enumerate(dir_parts):
            exact_name, name_error = _exact_entry(fd, part)
            if name_error:
                return None, tuple(identities), index, name_error
            try:
                named = os.stat(part, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                if exact_name:
                    return (
                        None,
                        tuple(identities),
                        index,
                        "destination changed during publication",
                    )
                if not create or index < knowledge_len:
                    return None, tuple(identities), index, ""
                try:
                    os.mkdir(part, 0o777, dir_fd=fd)
                except FileExistsError:
                    pass
                except OSError:
                    return (
                        None,
                        tuple(identities),
                        index,
                        "destination directory could not be created",
                    )
                try:
                    os.fsync(fd)
                except OSError:
                    raise _RecoveryRequired(
                        "destination directory sync failed; recovery required"
                    ) from None
                try:
                    named = os.stat(
                        part, dir_fd=fd, follow_symlinks=False
                    )
                except OSError:
                    return (
                        None,
                        tuple(identities),
                        index,
                        "destination path changed during publication",
                    )
                exact_name, name_error = _exact_entry(fd, part)
                if name_error:
                    return None, tuple(identities), index, name_error
            except OSError:
                return (
                    None,
                    tuple(identities),
                    index,
                    "destination path is inaccessible",
                )
            if not exact_name:
                return (
                    None,
                    tuple(identities),
                    index,
                    "destination path contains a case or normalization alias",
                )
            if stat_module.S_ISLNK(named.st_mode):
                return (
                    None,
                    tuple(identities),
                    index,
                    "destination path contains a symlink",
                )
            if not stat_module.S_ISDIR(named.st_mode):
                return (
                    None,
                    tuple(identities),
                    index,
                    "destination path is not a directory",
                )
            try:
                child = os.open(part, flags, dir_fd=fd)
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    return (
                        None,
                        tuple(identities),
                        index,
                        "destination path contains a symlink",
                    )
                if exc.errno == errno.ENOTDIR:
                    return (
                        None,
                        tuple(identities),
                        index,
                        "destination path is not a directory",
                    )
                return (
                    None,
                    tuple(identities),
                    index,
                    "destination path is inaccessible",
                )
            try:
                opened = os.fstat(child)
            except OSError:
                os.close(child)
                return (
                    None,
                    tuple(identities),
                    index,
                    "destination changed during publication",
                )
            if (
                (named.st_dev, named.st_ino) != (opened.st_dev, opened.st_ino)
                or not stat_module.S_ISDIR(opened.st_mode)
            ):
                os.close(child)
                return (
                    None,
                    tuple(identities),
                    index,
                    "destination changed during publication",
                )
            os.close(fd)
            fd = child
            identities.append((opened.st_dev, opened.st_ino))
        keep = True
        return fd, tuple(identities), len(dir_parts), ""
    finally:
        if not keep:
            try:
                os.close(fd)
            except OSError:
                pass


def _read_shelf_file(
    parent_fd: int,
    name: str,
    max_bytes: int,
    *,
    require_single_link: bool = True,
) -> tuple[bytes | None, tuple[int, int] | None, int, str]:
    exact_name, name_error = _exact_entry(parent_fd, name)
    if name_error:
        return None, None, 0, name_error
    try:
        named = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        if exact_name:
            return None, None, 0, "entry changed during publication"
        return None, None, 0, "missing"
    except OSError:
        return None, None, 0, "entry is inaccessible"
    if not exact_name:
        return None, None, 0, "path contains a case or normalization alias"
    if stat_module.S_ISLNK(named.st_mode):
        return None, None, 0, "entry is a symlink"
    if not stat_module.S_ISREG(named.st_mode):
        return None, None, 0, "entry is not a regular file"
    if require_single_link and named.st_nlink != 1:
        return None, None, named.st_nlink, "entry is a hard link alias"
    try:
        fd = os.open(name, ingestion._file_flags(), dir_fd=parent_fd)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return None, None, 0, "entry is a symlink"
        return None, None, 0, "entry is inaccessible"
    try:
        before = os.fstat(fd)
        if not stat_module.S_ISREG(before.st_mode):
            return None, None, 0, "entry is not a regular file"
        if (before.st_dev, before.st_ino) != (
            named.st_dev,
            named.st_ino,
        ):
            return None, None, 0, "entry changed during publication"
        if require_single_link and before.st_nlink != 1:
            return None, None, before.st_nlink, "entry is a hard link alias"
        if before.st_size > max_bytes:
            return None, None, before.st_nlink, "entry exceeds size limit"
        data = ingestion._read_fd(fd, max_bytes)
        after = os.fstat(fd)
        if (
            (after.st_dev, after.st_ino) != (before.st_dev, before.st_ino)
            or after.st_nlink != before.st_nlink
            or after.st_size != before.st_size
            or len(data) != before.st_size
            or after.st_mtime_ns != before.st_mtime_ns
            or after.st_ctime_ns != before.st_ctime_ns
        ):
            return None, None, 0, "entry changed during publication"
    except OSError:
        return None, None, 0, "entry is unreadable"
    finally:
        os.close(fd)
    exact_after, name_error = _exact_entry(parent_fd, name)
    if name_error:
        return None, None, 0, name_error
    if not exact_after:
        return None, None, 0, "path contains a case or normalization alias"
    try:
        again = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except OSError:
        return None, None, 0, "entry changed during publication"
    if (
        (again.st_dev, again.st_ino) != (before.st_dev, before.st_ino)
        or not stat_module.S_ISREG(again.st_mode)
        or again.st_nlink != before.st_nlink
        or again.st_size != before.st_size
        or again.st_mtime_ns != before.st_mtime_ns
        or again.st_ctime_ns != before.st_ctime_ns
    ):
        return None, None, 0, "entry changed during publication"
    return data, (before.st_dev, before.st_ino), before.st_nlink, ""


def _published_file_mode() -> int:
    """Return the mode a normally created shelf file would get under the umask.

    The candidate temp is created private in the private review directory.
    The published file takes the mode a plain file creation would have taken,
    so a shelf page stays readable to the repository's readers.
    """
    current = os.umask(0o022)
    os.umask(current)
    return 0o666 & ~current


def _shelf_target_stat(
    parent_fd: int, name: str
) -> tuple[tuple[int, int, int, int] | None, str]:
    """Stat one shelf entry without following links for a last-moment check."""
    exact, error = _exact_entry(parent_fd, name)
    if error:
        return None, error
    try:
        info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        if exact:
            return None, "destination changed during publication"
        return None, ""
    except OSError:
        return None, "destination changed during publication"
    if not exact:
        return None, "destination entry name cannot be verified"
    if not stat_module.S_ISREG(info.st_mode):
        return None, "destination is not a regular file"
    return (
        info.st_dev,
        info.st_ino,
        info.st_size,
        info.st_mtime_ns,
    ), ""


def _inspect_shelf_target(
    parent_fd: int, name: str
) -> tuple[DestinationState | None, str]:
    data, _identity, nlink, error = _read_shelf_file(
        parent_fd, name, _MAX_DESTINATION_BYTES
    )
    if error == "missing":
        return DestinationState.absent(), ""
    if error:
        return None, error
    if data is None or nlink != 1:
        return None, "destination is a hard link alias"
    return (
        DestinationState.present(
            hashlib.sha256(data).hexdigest(), len(data)
        ),
        "",
    )


def _prepare_publish_temp(
    private_fd: int,
    temp_name: str,
    candidate: bytes,
) -> tuple[tuple[int, int] | None, str]:
    """Create the candidate temp in private storage, never in the shared tree."""
    max_bytes = sensitivity_review._parse_limit()
    data, identity, nlink, error = _read_shelf_file(
        private_fd, temp_name, max_bytes
    )
    if error == "missing":
        flags = (
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | os.O_NOFOLLOW
            | os.O_CLOEXEC
        )
        try:
            fd = os.open(
                temp_name, flags, 0o600, dir_fd=private_fd
            )
        except FileExistsError:
            return (
                None,
                (
                    "publication temporary file appeared during publication; "
                    "recovery required"
                ),
            )
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                return (
                    None,
                    "publication temporary file is a symlink; recovery required",
                )
            return (
                None,
                (
                    "publication temporary file could not be created; "
                    "recovery required"
                ),
            )
        try:
            try:
                opened = os.fstat(fd)
                created_identity = (opened.st_dev, opened.st_ino)
                if not stat_module.S_ISREG(opened.st_mode):
                    return (
                        None,
                        (
                            "publication temporary file is not a regular "
                            "file; recovery required"
                        ),
                    )
                os.fchmod(fd, 0o600)
                ingestion._write_all(fd, candidate)
                os.fsync(fd)
                after = os.fstat(fd)
                if (
                    (after.st_dev, after.st_ino) != created_identity
                    or not stat_module.S_ISREG(after.st_mode)
                    or after.st_size != len(candidate)
                    or stat_module.S_IMODE(after.st_mode) & 0o077
                ):
                    return (
                        None,
                        (
                            "publication temporary file changed during "
                            "write; recovery required"
                        ),
                    )
            except OSError:
                return (
                    None,
                    "publication temporary write failed; recovery required",
                )
        finally:
            os.close(fd)
        stored, stored_identity, stored_nlink, stored_error = (
            _read_shelf_file(private_fd, temp_name, max_bytes)
        )
        if (
            stored_error
            or stored is None
            or stored != candidate
            or stored_identity != created_identity
            or stored_nlink != 1
        ):
            return (
                None,
                "publication temporary verification failed; recovery required",
            )
        return created_identity, ""
    if error:
        return None, f"{error}; recovery required"
    if (
        data is None
        or data != candidate
        or identity is None
        or nlink != 1
    ):
        return (
            None,
            "partial publication temporary file preserved; recovery required",
        )
    return identity, ""


def _recover_linked_temp(
    worktree: Path,
    record: PublicationRecord,
    candidate: bytes,
    private_fd: int,
) -> tuple[DestinationState | None, str]:
    """Remove our verified temporary hard link left by an interrupted add."""
    if record.expected_destination_state.presence != DESTINATION_ABSENT:
        return None, ""
    destination_parts = tuple(record.destination.split("/"))
    knowledge_parts = tuple(record.knowledge_path.split("/"))
    dir_parts = destination_parts[:-1]
    parent_fd, identities, reached, error = _open_shelf_parent(
        worktree, dir_parts, len(knowledge_parts), create=False
    )
    if parent_fd is None:
        if error:
            return None, error
        return None, ""
    try:
        if reached < len(knowledge_parts) or reached < len(dir_parts):
            return None, ""
        target_name = destination_parts[-1]
        temp_name = record.temp_name
        exact_target, target_name_error = _exact_entry(
            parent_fd, target_name
        )
        exact_temp, temp_name_error = _exact_entry(private_fd, temp_name)
        if target_name_error or temp_name_error:
            return None, "destination entry names cannot be verified"
        if not exact_target or not exact_temp:
            return None, ""
        target_data, target_identity, target_nlink, target_error = (
            _read_shelf_file(
                parent_fd,
                target_name,
                _MAX_DESTINATION_BYTES,
                require_single_link=False,
            )
        )
        temp_data, temp_identity, temp_nlink, temp_error = (
            _read_shelf_file(
                private_fd,
                temp_name,
                _MAX_DESTINATION_BYTES,
                require_single_link=False,
            )
        )
        if target_error or temp_error:
            return None, ""
        if (
            target_data != candidate
            or temp_data != candidate
            or target_identity is None
            or target_identity != temp_identity
            or target_nlink != 2
            or temp_nlink != 2
        ):
            return None, ""
        current_temp, current_identity, current_nlink, current_error = (
            _read_shelf_file(
                private_fd,
                temp_name,
                _MAX_DESTINATION_BYTES,
                require_single_link=False,
            )
        )
        if (
            current_error
            or current_identity != temp_identity
            or current_nlink != 2
            or current_temp != candidate
        ):
            return (
                None,
                (
                    "publication temporary link changed during recovery; "
                    "recovery required"
                ),
            )
        try:
            os.unlink(temp_name, dir_fd=private_fd)
        except OSError:
            return (
                None,
                (
                    "publication temporary link could not be removed; "
                    "recovery required"
                ),
            )
        try:
            os.fsync(private_fd)
        except OSError:
            return (
                None,
                "private review directory sync failed; recovery required",
            )
        try:
            os.fsync(parent_fd)
        except OSError:
            return (
                None,
                "publication directory sync failed; recovery required",
            )
        final, final_error = _inspect_shelf_target(
            parent_fd, target_name
        )
        candidate_state = DestinationState.present(
            hashlib.sha256(candidate).hexdigest(), len(candidate)
        )
        if (
            final_error
            or final is None
            or not sensitivity_approval._same_state(
                final, candidate_state
            )
        ):
            return (
                None,
                (
                    "recovered publication verification failed; "
                    "recovery required"
                ),
            )
        if not sensitivity_review._destination_dirs_unchanged(
            worktree, dir_parts, identities, len(dir_parts)
        ):
            return (
                None,
                "destination path changed during recovery; recovery required",
            )
        return final, ""
    finally:
        try:
            os.close(parent_fd)
        except OSError:
            pass


def _write_shelf_candidate(
    worktree: Path,
    record: PublicationRecord,
    candidate: bytes,
    private_fd: int,
) -> str:
    destination_parts = tuple(record.destination.split("/"))
    knowledge_parts = tuple(record.knowledge_path.split("/"))
    dir_parts = destination_parts[:-1]
    parent_fd, identities, reached, error = _open_shelf_parent(
        worktree, dir_parts, len(knowledge_parts), create=True
    )
    if parent_fd is None:
        if error:
            return error
        if reached < len(knowledge_parts):
            return "knowledge directory is missing"
        return "destination directory is unavailable"
    try:
        if reached < len(knowledge_parts) or reached < len(dir_parts):
            if reached < len(knowledge_parts):
                return "knowledge directory is missing"
            return "destination directory is unavailable"
        target_name = destination_parts[-1]
        candidate_state = DestinationState.present(
            hashlib.sha256(candidate).hexdigest(), len(candidate)
        )
        current, inspect_error = _inspect_shelf_target(
            parent_fd, target_name
        )
        if inspect_error or current is None:
            return f"{inspect_error or 'destination is unavailable'}; recovery required"
        if not sensitivity_approval._same_state(
            current, record.expected_destination_state
        ):
            return (
                "destination changed during publication; recovery required"
            )
        if sensitivity_approval._same_state(
            record.expected_destination_state, candidate_state
        ):
            if not sensitivity_review._destination_dirs_unchanged(
                worktree, dir_parts, identities, len(dir_parts)
            ):
                return (
                    "destination path changed during publication; "
                    "recovery required"
                )
            return ""
        temp_identity, temp_error = _prepare_publish_temp(
            private_fd, record.temp_name, candidate
        )
        if temp_error or temp_identity is None:
            return temp_error or (
                "publication temporary file is unavailable; recovery required"
            )
        if os.fstat(private_fd).st_dev != os.fstat(parent_fd).st_dev:
            return (
                "destination is on a different filesystem than private "
                "storage; publication is unavailable"
            )
        try:
            os.chmod(
                record.temp_name, _published_file_mode(), dir_fd=private_fd
            )
        except OSError:
            return (
                "publication temporary file mode could not be set; "
                "recovery required"
            )
        pinned, pin_error = _shelf_target_stat(parent_fd, target_name)
        if pin_error:
            return f"{pin_error}; recovery required"
        current, inspect_error = _inspect_shelf_target(
            parent_fd, target_name
        )
        if inspect_error or current is None:
            return f"{inspect_error or 'destination is unavailable'}; recovery required"
        if not sensitivity_approval._same_state(
            current, record.expected_destination_state
        ):
            return (
                "destination changed during publication; recovery required"
            )
        if not sensitivity_review._destination_dirs_unchanged(
            worktree, dir_parts, identities, len(dir_parts)
        ):
            return (
                "destination path changed during publication; recovery required"
            )
        pinned_again, pin_error = _shelf_target_stat(parent_fd, target_name)
        if pin_error or pinned_again != pinned:
            return (
                "destination changed during publication; recovery required"
            )
        if record.expected_destination_state.presence == DESTINATION_ABSENT:
            try:
                os.link(
                    record.temp_name,
                    target_name,
                    src_dir_fd=private_fd,
                    dst_dir_fd=parent_fd,
                    follow_symlinks=False,
                )
            except FileExistsError:
                return (
                    "destination changed during publication; recovery required"
                )
            except OSError:
                return "shelf publication failed; recovery required"
            linked, linked_identity, linked_nlink, link_error = (
                _read_shelf_file(
                    parent_fd,
                    target_name,
                    _MAX_DESTINATION_BYTES,
                    require_single_link=False,
                )
            )
            if (
                link_error
                or linked != candidate
                or linked_identity != temp_identity
                or linked_nlink != 2
            ):
                return (
                    "shelf publication verification failed; recovery required"
                )
            temp_again, temp_again_id, temp_again_nlink, temp_again_error = (
                _read_shelf_file(
                    private_fd,
                    record.temp_name,
                    _MAX_DESTINATION_BYTES,
                    require_single_link=False,
                )
            )
            if (
                temp_again_error
                or temp_again != candidate
                or temp_again_id != temp_identity
                or temp_again_nlink != 2
            ):
                return (
                    "shelf publication verification failed; recovery required"
                )
            try:
                os.unlink(record.temp_name, dir_fd=private_fd)
            except OSError:
                return (
                    "shelf temporary link could not be removed; recovery required"
                )
        else:
            try:
                os.replace(
                    record.temp_name,
                    target_name,
                    src_dir_fd=private_fd,
                    dst_dir_fd=parent_fd,
                )
            except OSError:
                return "shelf publication failed; recovery required"
        try:
            os.fsync(private_fd)
        except OSError:
            return (
                "private review directory sync failed; recovery required"
            )
        try:
            os.fsync(parent_fd)
        except OSError:
            return "shelf directory sync failed; recovery required"
        final, final_error = _inspect_shelf_target(parent_fd, target_name)
        if final_error or final is None:
            return f"{final_error or 'destination is unavailable'}; recovery required"
        if not sensitivity_approval._same_state(final, candidate_state):
            return (
                "shelf publication verification failed; recovery required"
            )
        if not sensitivity_review._destination_dirs_unchanged(
            worktree, dir_parts, identities, len(dir_parts)
        ):
            return (
                "destination path changed during publication; recovery required"
            )
        return ""
    finally:
        try:
            os.close(parent_fd)
        except OSError:
            pass


def _verify_review_state(
    worktree: Path,
    review_parent_fd: int,
    review_ids: tuple[tuple[int, int], ...],
    review_parts: tuple[str, ...],
    records: list[sensitivity_review.StoredProposal],
) -> str:
    try:
        ok, reason = ingestion._verify_chain_identities(
            worktree, review_parts, review_ids
        )
        if not ok:
            return reason
        mode_error = ingestion.private_directory_error(
            worktree, review_parts
        )
        if mode_error:
            return mode_error
        sensitivity_review._review_git_check(
            worktree,
            (
                sensitivity_review.PRIVATE_REVIEW_DIR,
                sensitivity_review.PRIVATE_REVIEW_STATE,
                sensitivity_review.PRIVATE_REVIEW_LOCK,
            ),
        )
        sensitivity_review._reread_state_matches(
            review_parent_fd, records
        )
    except sensitivity_review._BlockedError as exc:
        return str(exc)
    return ""


def _reverify_before_shelf_action(
    root: Path,
    worktree: Path,
    review_parent_fd: int,
    review_ids: tuple[tuple[int, int], ...],
    review_parts: tuple[str, ...],
    records: list[sensitivity_review.StoredProposal],
    record: sensitivity_review.StoredProposal,
    candidate: bytes,
    journal_record: inbox_journal.JournalRecord,
    archive_path: str,
) -> str:
    state_error = _verify_review_state(
        worktree, review_parent_fd, review_ids, review_parts, records
    )
    if state_error:
        return state_error
    knowledge, config_error = (
        sensitivity_review._configured_knowledge_path(worktree)
    )
    if config_error or knowledge is None:
        return (
            config_error
            or sensitivity_review.REASON_CONFIGURED_KNOWLEDGE_PATH
        )
    if knowledge != record.knowledge_path:
        return sensitivity_approval.REASON_KNOWLEDGE_PATH_CHANGED
    source_error = sensitivity_review._staged_source_reason(
        worktree,
        root,
        record.source.source_id,
        record.source.digest,
    )
    if source_error:
        return source_error
    candidate_again, _identity, error = (
        sensitivity_review._read_candidate(
            worktree, review_ids, review_parts, record
        )
    )
    if error or candidate_again is None:
        return error or "candidate is unavailable"
    if candidate_again != candidate:
        return "candidate changed during publication"
    try:
        primitive = sensitivity_review._primitive_for_record(
            record, candidate_again
        )
    except sensitivity_review._BlockedError as exc:
        return str(exc)
    if record.review is None:
        return sensitivity_approval.REASON_NOT_APPROVED
    actual, destination_error = sensitivity_review._inspect_destination(
        worktree, record.knowledge_path, record.destination
    )
    if destination_error or actual is None:
        return destination_error or sensitivity_approval.REASON_DESTINATION
    outcome = verify_approval(
        record.review,
        primitive,
        current_source=record.source,
        current_candidate=candidate_again,
        current_knowledge_path=knowledge,
        current_destination=record.destination,
        current_destination_state=actual,
    )
    if not outcome.matched:
        return outcome.reason
    archive_error = inbox_journal._verify_archive_present(
        worktree, journal_record, archive_path
    )
    if archive_error:
        return archive_error
    return ""


def _finalize_published(
    root: Path,
    pub: PublicationRecord,
) -> PublicationResult:
    published = replace(pub, phase=PHASE_PUBLISHED)
    try:
        _save_publish_record(
            root, published, expect_existing=pub
        )
    except (_BlockedError, _RecoveryRequired):
        return _recovery(
            "publication completed but final state could not be recorded; "
            "recovery required",
            record=pub,
        )
    return _published_result(published, changed=True)


def _recovery_temp_reason(
    worktree: Path, record: PublicationRecord, candidate: bytes, private_fd: int
) -> str:
    """Inspect a recorded publication temp when the destination already matches."""
    destination_parts = tuple(record.destination.split("/"))
    knowledge_parts = tuple(record.knowledge_path.split("/"))
    dir_parts = destination_parts[:-1]
    parent_fd, identities, reached, error = _open_shelf_parent(
        worktree, dir_parts, len(knowledge_parts), create=False
    )
    if parent_fd is None:
        if error:
            return (
                "publication temporary path could not be inspected; "
                "recovery required"
            )
        return ""
    try:
        if reached < len(knowledge_parts) or reached < len(dir_parts):
            return ""
        data, identity, nlink, read_error = _read_shelf_file(
            private_fd,
            record.temp_name,
            sensitivity_review._parse_limit(),
        )
        if read_error != "missing" and (
            read_error
            or data is None
            or identity is None
            or data != candidate
            or nlink != 1
        ):
            return (
                "publication temporary file is partial or mismatched; "
                "recovery required"
            )
        if not sensitivity_review._destination_dirs_unchanged(
            worktree, dir_parts, identities, len(dir_parts)
        ):
            return "destination path changed during recovery; recovery required"
        return ""
    finally:
        try:
            os.close(parent_fd)
        except OSError:
            pass


def _publish_records_locked(
    root: Path,
    worktree: Path,
    proposal_id: str,
    review_parent_fd: int,
    review_ids: tuple[tuple[int, int], ...],
    review_parts: tuple[str, ...],
    records: list[sensitivity_review.StoredProposal],
) -> PublicationResult:
    try:
        record = sensitivity_review._require_record(records, proposal_id)
    except sensitivity_review._BlockedError as exc:
        return _blocked(str(exc), proposal_id)
    if record.review is None or record.review.approved is not True:
        return _blocked(
            sensitivity_approval.REASON_NOT_APPROVED, proposal_id
        )
    candidate, journal_record, evidence_error = _load_review_evidence(
        root, worktree, review_ids, review_parts, record
    )
    if (
        evidence_error
        or candidate is None
        or journal_record is None
    ):
        return _blocked(
            evidence_error or "source or candidate is unavailable",
            proposal_id,
        )
    if journal_record.size is None or journal_record.staged_path is None:
        return _blocked("source metadata is unavailable", proposal_id)
    suffix = Path(journal_record.path).suffix.lower()
    try:
        archive_path = _archive_path_for(
            record.source.source_id, record.source.digest, suffix
        )
    except _BlockedError as exc:
        return _blocked(str(exc), proposal_id)
    pub_records, _pub_worktree, pub_error = _read_publish_records(root)
    if pub_records is None or pub_error:
        return _blocked(
            pub_error or "publication storage is unavailable", proposal_id
        )
    pub_record = next(
        (
            item
            for item in pub_records
            if item.proposal_id == proposal_id
        ),
        None,
    )
    if pub_record is not None:
        mismatch = _publish_record_mismatch(
            pub_record, record, journal_record, archive_path
        )
        if mismatch:
            return _blocked(mismatch, proposal_id)
        archive_error = inbox_journal._verify_archive_present(
            worktree, journal_record, pub_record.archive_path
        )
        if archive_error:
            return _blocked(archive_error, proposal_id)
        candidate_state = DestinationState.present(
            hashlib.sha256(candidate).hexdigest(), len(candidate)
        )
        if pub_record.phase == PHASE_PUBLISHED:
            actual, destination_error = (
                sensitivity_review._inspect_destination(
                    worktree,
                    record.knowledge_path,
                    record.destination,
                )
            )
            if destination_error or actual is None:
                return _blocked(
                    destination_error
                    or sensitivity_approval.REASON_DESTINATION,
                    proposal_id,
                )
            if not sensitivity_approval._same_state(
                actual, candidate_state
            ):
                return _blocked(
                    "destination changed since publication", proposal_id
                )
            return _published_result(pub_record, changed=False)
        # Phase publishing: either the shelf action has not happened yet or
        # the prior process died at a recoverable point.
        recovered_state, recovered_error = _recover_linked_temp(
            worktree, pub_record, candidate, review_parent_fd
        )
        if recovered_error:
            return _recovery(recovered_error, record=pub_record)
        if recovered_state is not None:
            finalize_error = _verify_review_state(
                worktree,
                review_parent_fd,
                review_ids,
                review_parts,
                records,
            )
            if finalize_error:
                return _recovery(finalize_error, record=pub_record)
            return _finalize_published(root, pub_record)
        actual, destination_error = sensitivity_review._inspect_destination(
            worktree,
            record.knowledge_path,
            record.destination,
        )
        if destination_error:
            return _recovery(
                f"{destination_error}; recovery required",
                record=pub_record,
            )
        if actual is None:
            return _recovery(
                sensitivity_approval.REASON_DESTINATION,
                record=pub_record,
            )
        if sensitivity_approval._same_state(actual, candidate_state):
            temp_error = _recovery_temp_reason(
                worktree, pub_record, candidate, review_parent_fd
            )
            if temp_error:
                return _recovery(temp_error, record=pub_record)
            finalize_error = _verify_review_state(
                worktree,
                review_parent_fd,
                review_ids,
                review_parts,
                records,
            )
            if finalize_error:
                return _recovery(finalize_error, record=pub_record)
            return _finalize_published(root, pub_record)
        if not sensitivity_approval._same_state(
            actual, pub_record.expected_destination_state
        ):
            return _recovery(
                "destination changed since publication intent; "
                "recovery required",
                record=pub_record,
            )
        lint_error = _candidate_lint_reason(root, candidate)
        if lint_error:
            return _blocked(lint_error, proposal_id)
    else:
        actual, destination_error = sensitivity_review._inspect_destination(
            worktree,
            record.knowledge_path,
            record.destination,
        )
        if destination_error or actual is None:
            return _blocked(
                destination_error or sensitivity_approval.REASON_DESTINATION,
                proposal_id,
            )
        if not sensitivity_approval._same_state(
            actual, record.expected_destination_state
        ):
            return _blocked(
                sensitivity_review.REASON_DESTINATION_MISMATCH,
                proposal_id,
            )
        archive_error = _ensure_archive(
            worktree, journal_record, archive_path
        )
        if archive_error:
            return _blocked(archive_error, proposal_id)
        lint_error = _candidate_lint_reason(root, candidate)
        if lint_error:
            return _blocked(lint_error, proposal_id)
        candidate_digest = hashlib.sha256(candidate).hexdigest()
        temp_name = (
            f".projectbrain-publish-{proposal_id}-"
            f"{secrets.token_hex(8)}.tmp"
        )
        pub_record = PublicationRecord(
            proposal_id=proposal_id,
            source=record.source,
            knowledge_path=record.knowledge_path,
            destination=record.destination,
            expected_destination_state=(
                record.expected_destination_state
            ),
            candidate_digest=candidate_digest,
            candidate_size=len(candidate),
            archive_path=archive_path,
            archive_size=journal_record.size,
            phase=PHASE_PUBLISHING,
            temp_name=temp_name,
        )
        try:
            _save_publish_record(
                root, pub_record, expect_existing=None
            )
        except _BlockedError as exc:
            return _blocked(str(exc), proposal_id)
        except _RecoveryRequired as exc:
            return _recovery(str(exc), proposal_id=proposal_id)
    action_error = _reverify_before_shelf_action(
        root,
        worktree,
        review_parent_fd,
        review_ids,
        review_parts,
        records,
        record,
        candidate,
        journal_record,
        pub_record.archive_path,
    )
    if action_error:
        return _blocked(action_error, proposal_id)
    try:
        shelf_error = _write_shelf_candidate(
            worktree, pub_record, candidate, review_parent_fd
        )
    except _RecoveryRequired as exc:
        return _recovery(str(exc), record=pub_record)
    if shelf_error:
        return _recovery(shelf_error, record=pub_record)
    return _finalize_published(root, pub_record)


@contextlib.contextmanager
def _curation_lock(root: Path) -> Iterator[None]:
    with repository.curation_lock(root):
        yield


def publish_approved(root: Path, proposal_id: str) -> PublicationResult:
    """Archive the staged source and publish one explicitly approved rewrite.

    The operation uses the shared curation and review locks, verifies the
    recorded approval against the actual staged source, candidate, configured
    knowledge path, destination path and actual destination state, archives
    the raw staged source privately without overwrite, applies bounded candidate
    and private-archive lint checks, commits a content-free publication intent
    under private storage, writes the exact candidate to the one shelf file,
    and records completion. Interrupted or ambiguous state returns the fixed
    ``recovery-required`` status and preserves all raw, staged, candidate,
    archive and partial shelf artifacts for deterministic retry or operator
    inspection.
    """
    if not sensitivity_review._valid_proposal_id(proposal_id):
        return _blocked("invalid proposal id")
    try:
        worktree, error = ingestion._private_worktree(root)
    except ProjectBrainError as exc:
        return _blocked(str(exc), proposal_id)
    if worktree is None:
        return _blocked(error, proposal_id)
    if not ingestion._secure_io_supported():
        return _blocked(
            "secure directory traversal unsupported on this platform",
            proposal_id,
        )
    try:
        with _curation_lock(worktree):
            try:
                with sensitivity_review._review_session(
                    root, create_storage=False
                ) as (
                    review_worktree,
                    review_parent_fd,
                    review_ids,
                    review_parts,
                    records,
                ):
                    return _publish_records_locked(
                        root,
                        review_worktree,
                        proposal_id,
                        review_parent_fd,
                        review_ids,
                        review_parts,
                        records,
                    )
            except sensitivity_review._BlockedError as exc:
                return _blocked(str(exc), proposal_id)
            except sensitivity_review._RecoveryRequired as exc:
                return _recovery(str(exc), proposal_id=proposal_id)
            except _BlockedError as exc:
                return _blocked(str(exc), proposal_id)
            except _RecoveryRequired as exc:
                return _recovery(str(exc), proposal_id=proposal_id)
    except ProjectBrainError as exc:
        return _blocked(str(exc), proposal_id)


def recover_publications(root: Path) -> tuple[PublicationResult, ...]:
    """Deterministically retry publication records left in ``publishing``."""
    records, _worktree, error = _read_publish_records(root)
    if records is None:
        return (_blocked(error or "publication storage is unavailable"),)
    results: list[PublicationResult] = []
    for record in records:
        if record.phase != PHASE_PUBLISHING:
            continue
        results.append(publish_approved(root, record.proposal_id))
    return tuple(results)

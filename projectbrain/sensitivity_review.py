"""Private rewrite proposal and explicit approval records (2.1 slice).

This module is an additive offline review layer over an already private staged
inbox input. A person acting as curator supplies the exact candidate rewrite
bytes; the module stores a private proposal binding those bytes, the source
version, the configured knowledge directory, an exact canonical destination
path and the expected destination state. Actual destination state is inspected
read-only against the bound path and configuration. Approval is an explicit
boolean decision bound to the same exact values. Nothing here publishes or
archives content, changes the inbox journal, modifies capture or receipt
eligibility, or launches a model or native harness.

The candidate bytes live in a private file under
``.projectbrain-private/inbox/review/candidates/``. Metadata records hold only
source/knowledge-path/destination/digest/size bindings and review decisions.
State schema version 1 used an opaque destination token and is refused with an
explicit migration reason instead of being reinterpreted as a path. Operational
views, manifests, errors and the state file never contain candidate content.
Interactive human approval renders the exact binding and a canonical,
injective, ASCII-only escaped candidate preview immediately before asking for
confirmation; that preview is the only output path that can contain candidate
wording. Backslashes, controls, invalid bytes, non-ASCII spaces, delimiters,
invisible/default-ignorable code points and all non-ASCII characters are
escaped as documented by :func:`render_candidate_preview`.

Storage is verified fd-relative and fails closed: private storage must already
be ignored and untracked by Git, directories must be private, files are created
with mode ``0600`` without overwriting existing content, and an existing
candidate is reused only when it still holds the exact requested bytes. An
exclusive lock serializes state updates; the state file is replaced atomically
per file, its temp and post-replace identity/mode/content are verified, and its
directory is fsynced. Candidate directories are fsynced too. Candidate storage
and state metadata are separate files and are not one atomic multi-file
transaction; an interruption can leave one exact candidate file awaiting a
verified retry or operator review. Failed or interrupted operations leave
existing files intact for operator review and never delete raw input, staged
input, candidate files or state. A post-commit verification or durability
failure returns a fixed ``recovery-required`` result instead of claiming the
update failed cleanly.

Records are not authenticated. A process or attacker with the same OS user can
read, replace or forge state, candidate files and approval decisions; checks
detect inconsistent or unsafe storage but do not provide tamperproof or
same-UID protection. Approval is a recorded caller assertion. This module
cannot prove that a human reviewed the wording, that a rewrite is generic,
name-free, quote-free or anonymous, or that publication is permitted.
``safety_verified``, ``generic_rewrite_verified``, ``authenticated`` and
``published`` are always false; the complete sensitivity gate and
publication/archive workflow remain unimplemented.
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
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path

from . import inbox_journal, ingestion, sensitivity_approval
from .errors import ProjectBrainError
from .repository import load_config
from .safepath import safe_relative
from .sensitivity_approval import (
    REASON_NOT_APPROVED,
    REASON_REVIEW_DECISION,
    DestinationState,
    RewriteProposal,
    RewriteReview,
    SourceVersion,
    VerificationOutcome,
    propose_rewrite,
    review_proposal,
    verify_approval,
)

__all__ = [
    "CANCELLED_STATUS",
    "MAX_CANDIDATE_BYTES",
    "MAX_RECORDS",
    "MAX_STATE_BYTES",
    "PRIVATE_REVIEW_CANDIDATES_DIR",
    "PRIVATE_REVIEW_DIR",
    "PRIVATE_REVIEW_LOCK",
    "PRIVATE_REVIEW_STATE",
    "REASON_CONFIGURED_KNOWLEDGE_PATH",
    "REASON_DESTINATION_MISMATCH",
    "REASON_DIRECTORY_SYNC_REQUIRED",
    "REASON_INTERACTIVE_APPROVAL_REQUIRED",
    "REASON_RECOVERY_REQUIRED",
    "REASON_STATE_MIGRATION",
    "RECOVERY_REQUIRED_STATUS",
    "STATE_VERSION",
    "CandidateInput",
    "CandidatePreview",
    "ReviewResult",
    "StoredProposal",
    "approve_review",
    "candidate_preview",
    "load_candidate_file",
    "load_candidate_stream",
    "proposal_id_for",
    "propose_review",
    "render_approval_binding",
    "render_candidate_preview",
    "review_decision",
    "verify_approval_record",
]

PRIVATE_REVIEW_DIR = f"{ingestion.PRIVATE_INBOX}/review"
PRIVATE_REVIEW_STATE = f"{PRIVATE_REVIEW_DIR}/state.json"
PRIVATE_REVIEW_LOCK = f"{PRIVATE_REVIEW_DIR}/review.lock"
PRIVATE_REVIEW_CANDIDATES_DIR = f"{PRIVATE_REVIEW_DIR}/candidates"
STATE_VERSION = 2
MAX_CANDIDATE_BYTES = sensitivity_approval.MAX_CANDIDATE_BYTES
MAX_STATE_BYTES = 1_000_000
MAX_RECORDS = 2000
RECOVERY_REQUIRED_STATUS = "recovery-required"
CANCELLED_STATUS = "cancelled"
REASON_RECOVERY_REQUIRED = (
    "review state update was replaced but final verification or durability "
    "sync failed; recovery required"
)
REASON_DIRECTORY_SYNC_REQUIRED = (
    "private directory creation or entry durability sync failed; recovery required"
)
REASON_INTERACTIVE_APPROVAL_REQUIRED = (
    "approval requires interactive confirmation under the review lock"
)
REASON_CONFIGURED_KNOWLEDGE_PATH = "configured knowledge path is unavailable"
REASON_DESTINATION_MISMATCH = (
    "the destination state does not match the expected destination state"
)
REASON_STATE_MIGRATION = (
    "review storage version 1 requires explicit migration; "
    "destination tokens are not reinterpreted as paths"
)

_INPUT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_PROPOSAL_ID = re.compile(r"rewrite-[0-9a-f]{64}")
_APPROVED = "approved"
_REJECTED = "rejected"
_PROPOSED = "proposed"
_BLOCKED = "blocked"
_PRIVATE_MODE_MASK = 0o077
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
    "review",
})
_STATE_VALUE_KEYS = frozenset({"presence", "digest", "size"})
_REVIEW_KEYS = frozenset({
    "approved",
    "source_id",
    "source_digest",
    "knowledge_path",
    "destination",
    "expected_destination_state",
    "candidate_digest",
    "candidate_size",
})
_CANDIDATE_INPUT_LIMIT_REASON = "candidate exceeds size limit"


class _BlockedError(Exception):
    pass


class _RecoveryRequired(Exception):
    pass


@dataclass(frozen=True)
class CandidateInput:
    """Bounded candidate bytes read for proposal storage; hidden from repr."""

    ok: bool
    reason: str = ""
    data: bytes | None = field(default=None, repr=False)

    @property
    def blocked(self) -> bool:
        return not self.ok

    def read_candidate(self) -> bytes:
        if self.data is None:
            raise ValueError(self.reason or "candidate is unavailable")
        return self.data

    @property
    def authenticated(self) -> bool:
        return False

    def manifest(self) -> dict[str, object]:
        return {
            "ok": self.ok,
            "reason": self.reason,
            "candidate_size": None if self.data is None else len(self.data),
            "authenticated": self.authenticated,
        }


@dataclass(frozen=True)
class StoredProposal:
    """Content-free metadata for one stored private rewrite proposal."""

    proposal_id: str
    source: SourceVersion
    knowledge_path: str
    destination: str
    expected_destination_state: DestinationState
    candidate_digest: str
    candidate_size: int
    review: RewriteReview | None = None

    @property
    def approved(self) -> bool:
        return self.review is not None and self.review.approved is True

    @property
    def rejected(self) -> bool:
        return self.review is not None and self.review.approved is False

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
            "proposal_id": self.proposal_id,
            "source": self.source.manifest(),
            "knowledge_path": self.knowledge_path,
            "destination": self.destination,
            "expected_destination_state": (
                self.expected_destination_state.manifest()
            ),
            "candidate_digest": self.candidate_digest,
            "candidate_size": self.candidate_size,
            "review": self.review.manifest() if self.review else None,
            "approved": self.approved,
            "rejected": self.rejected,
            "safety_verified": self.safety_verified,
            "generic_rewrite_verified": self.generic_rewrite_verified,
            "authenticated": self.authenticated,
            "published": False,
        }


@dataclass(frozen=True)
class ReviewResult:
    """Result of storing a proposal or an explicit review decision."""

    ok: bool
    status: str
    reason: str = ""
    proposal: StoredProposal | None = None
    changed: bool = False

    @property
    def blocked(self) -> bool:
        return not self.ok

    @property
    def approved(self) -> bool:
        return self.ok and self.proposal is not None and self.proposal.approved

    @property
    def rejected(self) -> bool:
        return self.ok and self.proposal is not None and self.proposal.rejected

    @property
    def proposal_id(self) -> str | None:
        return self.proposal.proposal_id if self.proposal else None

    @property
    def safety_verified(self) -> bool:
        return False

    @property
    def generic_rewrite_verified(self) -> bool:
        return False

    @property
    def authenticated(self) -> bool:
        return False

    @property
    def recovery_required(self) -> bool:
        return self.status == RECOVERY_REQUIRED_STATUS

    def manifest(self) -> dict[str, object]:
        proposal = self.proposal
        return {
            "ok": self.ok,
            "status": self.status,
            "reason": self.reason,
            "changed": self.changed,
            "proposal_id": proposal.proposal_id if proposal else None,
            "source": proposal.source.manifest() if proposal else None,
            "knowledge_path": proposal.knowledge_path if proposal else None,
            "destination": proposal.destination if proposal else None,
            "expected_destination_state": (
                proposal.expected_destination_state.manifest()
                if proposal
                else None
            ),
            "candidate_digest": (
                proposal.candidate_digest if proposal else None
            ),
            "candidate_size": proposal.candidate_size if proposal else None,
            "review": (
                proposal.review.manifest()
                if proposal is not None and proposal.review is not None
                else None
            ),
            "approved": self.approved,
            "rejected": self.rejected,
            "recovery_required": self.recovery_required,
            "safety_verified": self.safety_verified,
            "generic_rewrite_verified": self.generic_rewrite_verified,
            "authenticated": self.authenticated,
            "published": False,
        }


@dataclass(frozen=True)
class CandidatePreview:
    """Exact candidate bytes for explicit human preview only.

    ``repr`` and :meth:`manifest` omit the bytes; callers use
    :meth:`read_candidate` only for terminal display or local verification.
    """

    ok: bool
    reason: str = ""
    proposal: StoredProposal | None = None
    candidate: bytes | None = field(default=None, repr=False)

    @property
    def blocked(self) -> bool:
        return not self.ok

    @property
    def proposal_id(self) -> str | None:
        return self.proposal.proposal_id if self.proposal else None

    @property
    def safety_verified(self) -> bool:
        return False

    @property
    def generic_rewrite_verified(self) -> bool:
        return False

    @property
    def authenticated(self) -> bool:
        return False

    def read_candidate(self) -> bytes:
        if self.candidate is None:
            raise ValueError(self.reason or "candidate is unavailable")
        return self.candidate

    def manifest(self) -> dict[str, object]:
        return {
            "ok": self.ok,
            "reason": self.reason,
            "proposal": self.proposal.manifest() if self.proposal else None,
            "safety_verified": self.safety_verified,
            "generic_rewrite_verified": self.generic_rewrite_verified,
            "authenticated": self.authenticated,
            "published": False,
        }


def _candidate_limit() -> int:
    return min(
        int(MAX_CANDIDATE_BYTES),
        int(sensitivity_approval.MAX_CANDIDATE_BYTES),
        ingestion._bounds()["file_bytes"],
    )


def _parse_limit() -> int:
    return min(
        int(sensitivity_approval.MAX_CANDIDATE_BYTES),
        ingestion._bounds()["file_bytes"],
    )


def _state_reason() -> str:
    return "review storage is malformed"


def _review_parts(relative: str) -> tuple[str, ...]:
    parts = ingestion._private_parts(relative)
    if parts is None:
        raise _BlockedError("private review path is not contained")
    return parts


def _state_json(state: DestinationState) -> dict[str, object]:
    return {
        "presence": state.presence,
        "digest": state.digest,
        "size": state.size,
    }


def _parse_state_value(raw: object) -> DestinationState:
    if not isinstance(raw, dict) or set(raw) != _STATE_VALUE_KEYS:
        raise _BlockedError(_state_reason())
    state = DestinationState(raw["presence"], raw["digest"], raw["size"])
    if sensitivity_approval._destination_state_reason(state):
        raise _BlockedError(_state_reason())
    return state


def proposal_id_for(
    *,
    source_id: str,
    source_digest: str,
    knowledge_path: str,
    destination: str,
    expected_destination_state: DestinationState,
    candidate_digest: str,
    candidate_size: int,
) -> str:
    """Return the deterministic content-free ID for one exact binding."""
    binding = {
        "source": {"source_id": source_id, "digest": source_digest},
        "knowledge_path": knowledge_path,
        "destination": destination,
        "expected_destination_state": (
            expected_destination_state.manifest()
        ),
        "candidate_digest": candidate_digest,
        "candidate_size": candidate_size,
    }
    encoded = json.dumps(
        binding, ensure_ascii=True, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return "rewrite-" + hashlib.sha256(encoded).hexdigest()


def _proposal_id_for_proposal(proposal: RewriteProposal) -> str:
    return proposal_id_for(
        source_id=proposal.source.source_id,
        source_digest=proposal.source.digest,
        knowledge_path=proposal.knowledge_path,
        destination=proposal.destination,
        expected_destination_state=proposal.expected_destination_state,
        candidate_digest=proposal.candidate_digest,
        candidate_size=proposal.candidate_size,
    )


def _candidate_name(proposal_id: str) -> str:
    return f"{proposal_id}.candidate"


def _candidate_relative(proposal_id: str) -> str:
    return f"{PRIVATE_REVIEW_CANDIDATES_DIR}/{_candidate_name(proposal_id)}"


def _valid_proposal_id(value: object) -> bool:
    return isinstance(value, str) and bool(_PROPOSAL_ID.fullmatch(value))


def _valid_input_id(value: object) -> bool:
    return isinstance(value, str) and bool(_INPUT_ID.fullmatch(value))


def _valid_digest(value: object) -> bool:
    return isinstance(value, str) and bool(_SHA256.fullmatch(value))


def _record_from_proposal(
    proposal: RewriteProposal, review: RewriteReview | None = None
) -> StoredProposal:
    return StoredProposal(
        proposal_id=_proposal_id_for_proposal(proposal),
        source=proposal.source,
        knowledge_path=proposal.knowledge_path,
        destination=proposal.destination,
        expected_destination_state=proposal.expected_destination_state,
        candidate_digest=proposal.candidate_digest,
        candidate_size=proposal.candidate_size,
        review=review,
    )


def _same_binding(record: StoredProposal, proposal: RewriteProposal) -> bool:
    return (
        record.source == proposal.source
        and record.knowledge_path == proposal.knowledge_path
        and record.destination == proposal.destination
        and record.expected_destination_state
        == proposal.expected_destination_state
        and record.candidate_digest == proposal.candidate_digest
        and record.candidate_size == proposal.candidate_size
        and record.proposal_id == _proposal_id_for_proposal(proposal)
    )


def _parse_review(raw: object, record: StoredProposal) -> RewriteReview | None:
    if raw is None:
        return None
    if not isinstance(raw, dict) or set(raw) != _REVIEW_KEYS:
        raise _BlockedError(_state_reason())
    source_id = raw["source_id"]
    source_digest = raw["source_digest"]
    knowledge_path = raw["knowledge_path"]
    destination = raw["destination"]
    expected_state = _parse_state_value(raw["expected_destination_state"])
    candidate_digest = raw["candidate_digest"]
    candidate_size = raw["candidate_size"]
    if (
        not isinstance(source_id, str)
        or not isinstance(source_digest, str)
        or not isinstance(knowledge_path, str)
        or not isinstance(destination, str)
        or not isinstance(candidate_digest, str)
        or type(candidate_size) is not int
    ):
        raise _BlockedError(_state_reason())
    review = RewriteReview(
        approved=raw["approved"],  # type: ignore[arg-type]
        source=SourceVersion(source_id, source_digest),
        knowledge_path=knowledge_path,
        destination=destination,
        expected_destination_state=expected_state,
        candidate_digest=candidate_digest,
        candidate_size=candidate_size,
    )
    if sensitivity_approval._review_reason(review):
        raise _BlockedError(_state_reason())
    if (
        review.source != record.source
        or review.knowledge_path != record.knowledge_path
        or review.destination != record.destination
        or review.expected_destination_state
        != record.expected_destination_state
        or review.candidate_digest != record.candidate_digest
        or review.candidate_size != record.candidate_size
    ):
        raise _BlockedError(_state_reason())
    return review


def _parse_record(entry: object) -> StoredProposal:
    if not isinstance(entry, dict) or set(entry) != _RECORD_KEYS:
        raise _BlockedError(_state_reason())
    proposal_id = entry["proposal_id"]
    source_id = entry["source_id"]
    source_digest = entry["source_digest"]
    knowledge_path = entry["knowledge_path"]
    destination = entry["destination"]
    candidate_digest = entry["candidate_digest"]
    candidate_size = entry["candidate_size"]
    if (
        not isinstance(proposal_id, str)
        or not _valid_proposal_id(proposal_id)
        or not isinstance(source_id, str)
        or not isinstance(source_digest, str)
        or not isinstance(knowledge_path, str)
        or not isinstance(destination, str)
        or not isinstance(candidate_digest, str)
        or type(candidate_size) is not int
    ):
        raise _BlockedError(_state_reason())
    if sensitivity_approval._source_fields_reason(source_id, source_digest):
        raise _BlockedError(_state_reason())
    if sensitivity_approval._knowledge_path_reason(knowledge_path):
        raise _BlockedError(_state_reason())
    if sensitivity_approval._destination_reason(knowledge_path, destination):
        raise _BlockedError(_state_reason())
    if (
        not _SHA256.fullmatch(candidate_digest)
        or candidate_size < 0
        or candidate_size > _parse_limit()
    ):
        raise _BlockedError(_state_reason())
    expected_state = _parse_state_value(entry["expected_destination_state"])
    record = StoredProposal(
        proposal_id=proposal_id,
        source=SourceVersion(source_id, source_digest),
        knowledge_path=knowledge_path,
        destination=destination,
        expected_destination_state=expected_state,
        candidate_digest=candidate_digest,
        candidate_size=candidate_size,
    )
    expected_id = proposal_id_for(
        source_id=record.source.source_id,
        source_digest=record.source.digest,
        knowledge_path=record.knowledge_path,
        destination=record.destination,
        expected_destination_state=record.expected_destination_state,
        candidate_digest=record.candidate_digest,
        candidate_size=record.candidate_size,
    )
    if proposal_id != expected_id:
        raise _BlockedError(_state_reason())
    return replace(record, review=_parse_review(entry["review"], record))


def _record_json(record: StoredProposal) -> dict[str, object]:
    review = None
    if record.review is not None:
        review = {
            "approved": record.review.approved,
            "source_id": record.review.source.source_id,
            "source_digest": record.review.source.digest,
            "knowledge_path": record.review.knowledge_path,
            "destination": record.review.destination,
            "expected_destination_state": _state_json(
                record.review.expected_destination_state
            ),
            "candidate_digest": record.review.candidate_digest,
            "candidate_size": record.review.candidate_size,
        }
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
        "review": review,
    }


def _serialize_state(records: list[StoredProposal]) -> bytes:
    if len(records) > int(MAX_RECORDS):
        raise _BlockedError("review record limit reached")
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
    if len(encoded) > int(MAX_STATE_BYTES):
        raise _BlockedError("review storage is too large")
    return encoded


def _parse_state(data: bytes) -> list[StoredProposal]:
    if not data:
        raise _BlockedError(_state_reason())
    try:
        raw = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise _BlockedError(_state_reason()) from None
    if not isinstance(raw, dict) or set(raw) != _STATE_KEYS:
        raise _BlockedError(_state_reason())
    version = raw.get("version")
    if type(version) is not int:
        raise _BlockedError(_state_reason())
    if version == 1:
        raise _BlockedError(REASON_STATE_MIGRATION)
    if version != STATE_VERSION:
        raise _BlockedError("review storage version is unsupported")
    raw_records = raw.get("records")
    if not isinstance(raw_records, list):
        raise _BlockedError(_state_reason())
    if len(raw_records) > int(MAX_RECORDS):
        raise _BlockedError("review record limit reached")
    records: list[StoredProposal] = []
    seen: set[str] = set()
    for entry in raw_records:
        record = _parse_record(entry)
        if record.proposal_id in seen:
            raise _BlockedError(_state_reason())
        seen.add(record.proposal_id)
        records.append(record)
    return sorted(records, key=lambda item: item.proposal_id)


def _read_state(
    parent_fd: int,
    name: str,
) -> tuple[list[StoredProposal], tuple[int, int] | None, bytes]:
    data, identity, read_error = ingestion._read_private_entry(
        parent_fd, name, int(MAX_STATE_BYTES)
    )
    if read_error == "missing input":
        return [], None, b""
    if read_error == "symlinked input":
        raise _BlockedError("review storage is a symlink")
    if read_error == "not private":
        raise _BlockedError("review storage is not private")
    if read_error == "unsupported file type":
        raise _BlockedError("review storage is not a regular file")
    if read_error == "oversized input":
        raise _BlockedError("review storage is too large")
    if read_error == "changed entry":
        raise _BlockedError("review storage changed during read")
    if read_error or data is None:
        raise _BlockedError("review storage is unreadable")
    if len(data) > int(MAX_STATE_BYTES):
        raise _BlockedError("review storage is too large")
    return _parse_state(data), identity, data


def _write_state(
    parent_fd: int,
    records: list[StoredProposal],
    *,
    worktree: Path,
    review_parts: tuple[str, ...],
    review_ids: tuple[tuple[int, int], ...],
) -> None:
    """Replace state atomically per file with verified identity and durability.

    The temp file identity, mode and content are verified before replacement;
    the replaced state is verified again by identity, private mode and content,
    the directory is fsynced and the final chain/Git privacy is checked. A
    failure after replacement raises :class:`_RecoveryRequired` because the
    state may already be committed. Candidate and state files are not one
    atomic transaction.
    """
    payload = _serialize_state(records)
    name = Path(PRIVATE_REVIEW_STATE).name
    temp_name = f".review-{os.getpid()}-{secrets.token_hex(8)}.tmp"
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
            raise _BlockedError("review update failed") from None
        try:
            try:
                opened = os.fstat(fd)
                created_identity = (opened.st_dev, opened.st_ino)
                if not stat_module.S_ISREG(opened.st_mode):
                    raise _BlockedError("review update failed")
                os.fchmod(fd, 0o600)
                ingestion._write_all(fd, payload)
                os.fsync(fd)
                after = os.fstat(fd)
                if (after.st_dev, after.st_ino) != created_identity:
                    raise _BlockedError("review update verification failed")
                if not stat_module.S_ISREG(after.st_mode):
                    raise _BlockedError("review update verification failed")
                if stat_module.S_IMODE(after.st_mode) & _PRIVATE_MODE_MASK:
                    raise _BlockedError("review update verification failed")
            except _BlockedError:
                raise
            except OSError:
                raise _BlockedError("review update failed") from None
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
            raise _BlockedError("review update verification failed")
        _verify_review_storage_after_write(
            worktree, review_parts, review_ids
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
            raise _BlockedError("review update failed") from None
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
            raise _RecoveryRequired(REASON_RECOVERY_REQUIRED)
        try:
            os.fsync(parent_fd)
        except OSError:
            raise _RecoveryRequired(REASON_RECOVERY_REQUIRED) from None
        try:
            _verify_review_storage_after_write(
                worktree, review_parts, review_ids
            )
        except _BlockedError:
            raise _RecoveryRequired(REASON_RECOVERY_REQUIRED) from None
    finally:
        if not replaced and created_identity is not None:
            identity, identity_error = ingestion._private_entry_identity(
                parent_fd, temp_name
            )
            if (
                not identity_error
                and identity == created_identity
            ):
                try:
                    os.unlink(temp_name, dir_fd=parent_fd)
                except OSError:
                    pass


def _reread_state_matches(
    parent_fd: int, records: list[StoredProposal]
) -> None:
    current, _identity, _data = _read_state(
        parent_fd, Path(PRIVATE_REVIEW_STATE).name
    )
    if current != records:
        raise _BlockedError("review storage changed during decision")


def _review_git_check(
    worktree: Path,
    relatives: tuple[str, ...] = (
        PRIVATE_REVIEW_DIR,
        PRIVATE_REVIEW_STATE,
        PRIVATE_REVIEW_LOCK,
        PRIVATE_REVIEW_CANDIDATES_DIR,
    ),
) -> None:
    try:
        if ingestion._git_tracked(worktree, ingestion.PRIVATE_DIR):
            raise _BlockedError("private storage is tracked by Git")
        for relative in relatives:
            if not ingestion._git_ignored(worktree, relative):
                raise _BlockedError(
                    ingestion.private_ignore_reason("private review storage")
                )
            if ingestion._git_tracked(worktree, relative):
                raise _BlockedError(
                    "private review storage is tracked by Git"
                )
    except ProjectBrainError as exc:
        raise _BlockedError(str(exc)) from None


def _walk_chain_durable(
    root: Path,
    parts: tuple[str, ...],
) -> tuple[int | None, tuple[tuple[int, int], ...], str]:
    """Create/open a private chain and fsync every parent entry immediately.

    Every existing or newly created child entry is made durable in its parent
    directory before descending. A parent fsync failure raises the fixed
    recovery-required failure so a retry revalidates and fsyncs the chain
    again instead of reporting success against a possibly unpersisted entry.
    """
    flags = ingestion._directory_flags()
    try:
        fd = os.open(root, flags)
    except OSError:
        return None, (), "repository root is inaccessible"
    identities: list[tuple[int, int]] = []
    keep = False
    try:
        for part in parts:
            try:
                named = os.stat(
                    part, dir_fd=fd, follow_symlinks=False
                )
            except FileNotFoundError:
                try:
                    os.mkdir(part, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass
                except OSError:
                    return (
                        None,
                        tuple(identities),
                        "private directory could not be created",
                    )
                try:
                    named = os.stat(
                        part, dir_fd=fd, follow_symlinks=False
                    )
                except OSError:
                    return (
                        None,
                        tuple(identities),
                        "private path changed during preflight",
                    )
            except OSError as exc:
                if exc.errno in {errno.EACCES, errno.EPERM}:
                    return (
                        None,
                        tuple(identities),
                        "private path is inaccessible",
                    )
                return (
                    None,
                    tuple(identities),
                    "private path is unavailable",
                )
            if stat_module.S_ISLNK(named.st_mode):
                return (
                    None,
                    tuple(identities),
                    "private path contains a symlink",
                )
            if not stat_module.S_ISDIR(named.st_mode):
                return (
                    None,
                    tuple(identities),
                    "private path is not a directory",
                )
            try:
                os.fsync(fd)
            except OSError:
                raise _RecoveryRequired(
                    REASON_DIRECTORY_SYNC_REQUIRED
                ) from None
            try:
                child = os.open(part, flags, dir_fd=fd)
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    return (
                        None,
                        tuple(identities),
                        "private path contains a symlink",
                    )
                if exc.errno == errno.ENOTDIR:
                    return (
                        None,
                        tuple(identities),
                        "private path is not a directory",
                    )
                if exc.errno in {errno.EACCES, errno.EPERM}:
                    return (
                        None,
                        tuple(identities),
                        "private path is inaccessible",
                    )
                return (
                    None,
                    tuple(identities),
                    "private path is unavailable",
                )
            try:
                opened = os.fstat(child)
            except OSError:
                os.close(child)
                return (
                    None,
                    tuple(identities),
                    "private path changed during preflight",
                )
            if (named.st_dev, named.st_ino) != (
                opened.st_dev,
                opened.st_ino,
            ):
                os.close(child)
                return (
                    None,
                    tuple(identities),
                    "private path changed during preflight",
                )
            os.close(fd)
            fd = child
            identities.append((opened.st_dev, opened.st_ino))
        keep = True
        return fd, tuple(identities), ""
    finally:
        if not keep:
            try:
                os.close(fd)
            except OSError:
                pass


@contextlib.contextmanager
def _review_session(
    root: Path, *, create_storage: bool
) -> Iterator[
    tuple[
        Path,
        int,
        tuple[str, ...],
        tuple[tuple[int, int], ...],
        list[StoredProposal],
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
    review_parts = _review_parts(PRIVATE_REVIEW_DIR)
    state_parts = _review_parts(PRIVATE_REVIEW_STATE)
    lock_parts = _review_parts(PRIVATE_REVIEW_LOCK)
    if state_parts[:-1] != review_parts or lock_parts[:-1] != review_parts:
        raise _BlockedError("private review path is not contained")
    mode_error = ingestion.private_directory_error(worktree, review_parts)
    if mode_error:
        raise _BlockedError(mode_error)
    _review_git_check(
        worktree,
        (PRIVATE_REVIEW_DIR, PRIVATE_REVIEW_STATE, PRIVATE_REVIEW_LOCK),
    )
    if create_storage:
        parent_fd, identities, chain_error = _walk_chain_durable(
            worktree, review_parts
        )
    else:
        parent_fd, identities, chain_error = ingestion._walk_chain(
            worktree, review_parts, create=False
        )
    if parent_fd is None:
        if not create_storage and chain_error == "missing":
            raise _BlockedError("proposal is missing")
        raise _BlockedError(chain_error or "review storage is unavailable")
    lock_fd: int | None = None
    try:
        ok, reason = ingestion._verify_chain_identities(
            worktree, review_parts, identities
        )
        if not ok:
            raise _BlockedError(reason)
        mode_error = ingestion.private_directory_error(worktree, review_parts)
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
                raise _BlockedError("review lock is a symlink") from None
            if exc.errno in {errno.EACCES, errno.EPERM}:
                raise _BlockedError("review lock is inaccessible") from None
            raise _BlockedError("review lock is unavailable") from None
        try:
            info = os.fstat(lock_fd)
            if not stat_module.S_ISREG(info.st_mode):
                raise _BlockedError("review lock is not a regular file")
            if stat_module.S_IMODE(info.st_mode) & _PRIVATE_MODE_MASK:
                raise _BlockedError("review lock is not private")
            os.fchmod(lock_fd, 0o600)
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
        except _BlockedError:
            raise
        except OSError:
            raise _BlockedError("review lock failed") from None
        ok, reason = ingestion._verify_chain_identities(
            worktree, review_parts, identities
        )
        if not ok:
            raise _BlockedError(reason)
        mode_error = ingestion.private_directory_error(worktree, review_parts)
        if mode_error:
            raise _BlockedError(mode_error)
        _review_git_check(
            worktree,
            (PRIVATE_REVIEW_DIR, PRIVATE_REVIEW_STATE, PRIVATE_REVIEW_LOCK),
        )
        records, _state_identity, _state_data = _read_state(
            parent_fd, state_parts[-1]
        )
        yield worktree, parent_fd, identities, review_parts, records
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


@contextlib.contextmanager
def _read_review_session(
    root: Path,
) -> Iterator[
    tuple[
        Path,
        int | None,
        tuple[tuple[int, int], ...],
        tuple[str, ...],
        int | None,
        bytes,
        list[StoredProposal],
    ]
]:
    """Read review metadata without creating storage, lock or state."""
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
    review_parts = _review_parts(PRIVATE_REVIEW_DIR)
    state_parts = _review_parts(PRIVATE_REVIEW_STATE)
    if state_parts[:-1] != review_parts:
        raise _BlockedError("private review path is not contained")
    mode_error = ingestion.private_directory_error(worktree, review_parts)
    if mode_error:
        raise _BlockedError(mode_error)
    _review_git_check(
        worktree, (PRIVATE_REVIEW_DIR, PRIVATE_REVIEW_STATE)
    )
    parent_fd, identities, chain_error = ingestion._walk_chain(
        worktree, review_parts, create=False
    )
    if parent_fd is None:
        if chain_error == "missing":
            yield worktree, None, (), review_parts, None, b"", []
            return
        raise _BlockedError(chain_error or "review storage is unavailable")
    try:
        ok, reason = ingestion._verify_chain_identities(
            worktree, review_parts, identities
        )
        if not ok:
            raise _BlockedError(reason)
        mode_error = ingestion.private_directory_error(worktree, review_parts)
        if mode_error:
            raise _BlockedError(mode_error)
        records, state_identity, state_data = _read_state(
            parent_fd, state_parts[-1]
        )
        yield (
            worktree,
            parent_fd,
            identities,
            review_parts,
            state_identity,
            state_data,
            records,
        )
    finally:
        try:
            os.close(parent_fd)
        except OSError:
            pass


def _confirm_state_unchanged(
    worktree: Path,
    parent_fd: int,
    identities: tuple[tuple[int, int], ...],
    review_parts: tuple[str, ...],
    expected_identity: tuple[int, int] | None,
    expected_data: bytes,
) -> None:
    ok, _reason = ingestion._verify_chain_identities(
        worktree, review_parts, identities
    )
    if not ok:
        raise _BlockedError("review storage changed during verification")
    mode_error = ingestion.private_directory_error(worktree, review_parts)
    if mode_error:
        raise _BlockedError(mode_error)
    _review_git_check(
        worktree, (PRIVATE_REVIEW_DIR, PRIVATE_REVIEW_STATE)
    )
    data, identity, read_error = ingestion._read_private_entry(
        parent_fd, Path(PRIVATE_REVIEW_STATE).name, int(MAX_STATE_BYTES)
    )
    if read_error or data is None or data != expected_data:
        raise _BlockedError("review storage changed during verification")
    if expected_identity is not None and identity != expected_identity:
        raise _BlockedError("review storage changed during verification")


def _verify_review_storage_after_write(
    worktree: Path,
    review_parts: tuple[str, ...],
    review_ids: tuple[tuple[int, int], ...],
) -> None:
    ok, _reason = ingestion._verify_chain_identities(
        worktree, review_parts, review_ids
    )
    if not ok:
        raise _BlockedError("private path changed during verification")
    mode_error = ingestion.private_directory_error(worktree, review_parts)
    if mode_error:
        raise _BlockedError(mode_error)
    _review_git_check(
        worktree, (PRIVATE_REVIEW_DIR, PRIVATE_REVIEW_STATE, PRIVATE_REVIEW_LOCK)
    )


def _candidate_read_reason(error: str) -> str:
    if error == "missing input":
        return "candidate is missing"
    if error == "symlinked input":
        return "candidate is a symlink"
    if error == "not private":
        return "candidate is not private"
    if error == "unsupported file type":
        return "candidate is not a regular file"
    if error == "oversized input":
        return "candidate exceeds size limit"
    if error == "changed entry":
        return "candidate changed during verification"
    return "candidate is unreadable"


def _read_candidate_from_parent(
    worktree: Path,
    parent_fd: int,
    identity_path: tuple[tuple[int, int], ...],
    name: str,
    digest: str,
    size: int,
    max_bytes: int,
) -> tuple[bytes | None, tuple[int, int] | None, str]:
    candidate_rel = (
        f"{PRIVATE_REVIEW_CANDIDATES_DIR}/{name}"
    )
    try:
        _review_git_check(worktree, (candidate_rel,))
    except _BlockedError as exc:
        return None, None, str(exc)
    ok, reason = ingestion._verify_chain_identities(
        worktree, _review_parts(PRIVATE_REVIEW_CANDIDATES_DIR),
        identity_path,
    )
    if not ok:
        return None, None, "private path changed during verification"
    mode_error = ingestion.private_directory_error(
        worktree, _review_parts(PRIVATE_REVIEW_CANDIDATES_DIR)
    )
    if mode_error:
        return None, None, mode_error
    data, identity, read_error = ingestion._read_private_entry(
        parent_fd, name, max_bytes
    )
    if read_error or data is None or identity is None:
        return None, identity, _candidate_read_reason(read_error)
    if len(data) != size or hashlib.sha256(data).hexdigest() != digest:
        return None, identity, "candidate changed since proposal"
    ok, reason = ingestion._verify_chain_identities(
        worktree, _review_parts(PRIVATE_REVIEW_CANDIDATES_DIR),
        identity_path,
    )
    if not ok:
        return None, identity, "private path changed during verification"
    mode_error = ingestion.private_directory_error(
        worktree, _review_parts(PRIVATE_REVIEW_CANDIDATES_DIR)
    )
    if mode_error:
        return None, identity, mode_error
    ok, reason = ingestion._entry_still_private(
        parent_fd, name, identity, "candidate"
    )
    if not ok:
        return None, identity, reason
    try:
        _review_git_check(worktree, (candidate_rel,))
    except _BlockedError as exc:
        return None, identity, str(exc)
    return data, identity, ""


def _read_candidate(
    worktree: Path,
    review_ids: tuple[tuple[int, int], ...],
    review_parts: tuple[str, ...],
    record: StoredProposal,
) -> tuple[bytes | None, tuple[int, int] | None, str]:
    candidate_parts = _review_parts(PRIVATE_REVIEW_CANDIDATES_DIR)
    if candidate_parts[: len(review_parts)] != review_parts:
        return None, None, "private review path is not contained"
    parent_fd, identities, chain_error = ingestion._walk_chain(
        worktree, candidate_parts, create=False
    )
    if parent_fd is None:
        if chain_error == "missing":
            return None, None, "candidate is missing"
        return None, None, chain_error or "candidate is unavailable"
    try:
        if identities[: len(review_ids)] != review_ids:
            return None, None, "private path changed during verification"
        if len(identities) != len(candidate_parts):
            return None, None, "private path changed during verification"
        ok, _reason = ingestion._verify_chain_identities(
            worktree, review_parts, review_ids
        )
        if not ok:
            return None, None, "private path changed during verification"
        max_bytes = _parse_limit()
        if record.candidate_size > max_bytes:
            return None, None, "candidate exceeds size limit"
        return _read_candidate_from_parent(
            worktree,
            parent_fd,
            identities,
            _candidate_name(record.proposal_id),
            record.candidate_digest,
            record.candidate_size,
            max_bytes,
        )
    finally:
        try:
            os.close(parent_fd)
        except OSError:
            pass


def _store_candidate(
    worktree: Path,
    review_ids: tuple[tuple[int, int], ...],
    review_parts: tuple[str, ...],
    proposal: RewriteProposal,
    data: bytes,
    max_bytes: int,
) -> tuple[str, tuple[int, int] | None]:
    candidate_parts = _review_parts(PRIVATE_REVIEW_CANDIDATES_DIR)
    if candidate_parts[: len(review_parts)] != review_parts:
        return "private review path is not contained", None
    if not _valid_proposal_id(_proposal_id_for_proposal(proposal)):
        return "invalid proposal id", None
    ok, _reason = ingestion._verify_chain_identities(
        worktree, review_parts, review_ids
    )
    if not ok:
        return "private path changed during verification", None
    mode_error = ingestion.private_directory_error(worktree, review_parts)
    if mode_error:
        return mode_error, None
    _review_git_check(worktree)
    parent_fd, identities, chain_error = _walk_chain_durable(
        worktree, candidate_parts
    )
    if parent_fd is None:
        return chain_error or "candidate directory is unavailable", None
    try:
        if identities[: len(review_ids)] != review_ids:
            return "private path changed during verification", None
        ok, _reason = ingestion._verify_chain_identities(
            worktree, candidate_parts, identities
        )
        if not ok:
            return "private path changed during verification", None
        mode_error = ingestion.private_directory_error(
            worktree, candidate_parts
        )
        if mode_error:
            return mode_error, None
        name = _candidate_name(_proposal_id_for_proposal(proposal))
        candidate_rel = f"{PRIVATE_REVIEW_CANDIDATES_DIR}/{name}"
        try:
            _review_git_check(worktree, (candidate_rel,))
        except _BlockedError as exc:
            return str(exc), None
        digest = hashlib.sha256(data).hexdigest()
        size = len(data)
        flags = (
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | os.O_NOFOLLOW
            | os.O_CLOEXEC
        )
        try:
            target_fd = os.open(name, flags, 0o600, dir_fd=parent_fd)
        except FileExistsError:
            existing, existing_identity, error = _read_candidate_from_parent(
                worktree,
                parent_fd,
                identities,
                name,
                digest,
                size,
                max_bytes,
            )
            if error or existing is None:
                return (
                    error
                    or "candidate storage already exists with different content"
                ), None
            try:
                os.fsync(parent_fd)
            except OSError:
                return (
                    "candidate directory sync failed; operator review required"
                ), None
            return "", existing_identity
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                return "candidate destination is a symlink", None
            if exc.errno in {errno.EACCES, errno.EPERM}:
                return "candidate destination is inaccessible", None
            return "candidate destination is unavailable", None
        try:
            try:
                opened = os.fstat(target_fd)
                created_identity = (opened.st_dev, opened.st_ino)
                if not stat_module.S_ISREG(opened.st_mode):
                    return "candidate destination is not a regular file", None
                os.fchmod(target_fd, 0o600)
                ingestion._write_all(target_fd, data)
                os.fsync(target_fd)
                after = os.fstat(target_fd)
                if (after.st_dev, after.st_ino) != created_identity:
                    return "candidate changed during write; operator review required", None
                if not stat_module.S_ISREG(after.st_mode):
                    return "candidate destination is not a regular file", None
                if stat_module.S_IMODE(after.st_mode) & _PRIVATE_MODE_MASK:
                    return "candidate is not private; operator review required", None
            except OSError:
                return "candidate write failed; operator review required", None
        finally:
            os.close(target_fd)
        stored, identity, error = _read_candidate_from_parent(
            worktree,
            parent_fd,
            identities,
            name,
            digest,
            size,
            max_bytes,
        )
        if (
            error
            or stored is None
            or identity != created_identity
            or len(stored) != size
        ):
            return (
                error or "candidate verification failed; operator review required"
            ), None
        try:
            os.fsync(parent_fd)
        except OSError:
            return (
                "candidate directory sync failed; operator review required"
            ), None
        return "", created_identity
    finally:
        try:
            os.close(parent_fd)
        except OSError:
            pass


def _staged_source_reason(
    worktree: Path,
    root: Path,
    input_id: str,
    digest: str,
) -> str:
    try:
        records = inbox_journal.journal_records_readonly(root)
    except ProjectBrainError as exc:
        return str(exc)
    record = next(
        (
            item
            for item in records
            if item.kind == "raw"
            and item.input_id == input_id
            and item.digest == digest
        ),
        None,
    )
    if record is None:
        return "source version is not journaled"
    if record.staged_path is None:
        return "source input is not staged"
    if record.state == "blocked":
        return "source input is blocked"
    if record.state == "archived":
        return "source input is archived"
    staged_parts = ingestion._private_parts(record.staged_path)
    if staged_parts is None or len(staged_parts) < 2:
        return "source input path is not contained"
    mode_error = ingestion.private_directory_error(
        worktree, staged_parts[:-1]
    )
    if mode_error:
        return mode_error
    error, _identity = inbox_journal._verify_staged_record(worktree, record)
    if error:
        return error
    mode_error = ingestion.private_directory_error(
        worktree, staged_parts[:-1]
    )
    if mode_error:
        return mode_error
    return ""


def _candidate_blocked(reason: str) -> CandidateInput:
    return CandidateInput(False, reason, None)


def load_candidate_file(root: Path, relative_path: str) -> CandidateInput:
    """Read bounded exact candidate bytes from one repository-relative file.

    The path is opened fd-relative without following symlinks; directories are
    verified stable around the read. A candidate file tracked by Git is
    refused so sensitive wording is not already versioned. The bytes are kept
    out of repr and manifests. This reads a draft file only; it never changes
    or deletes it.
    """
    if not isinstance(relative_path, str) or not relative_path:
        return _candidate_blocked("candidate path is invalid")
    try:
        parsed = safe_relative(relative_path, "candidate")
    except ProjectBrainError:
        return _candidate_blocked("candidate path is unsafe")
    if not parsed.parts or parsed.parts[0] == ".git":
        return _candidate_blocked("candidate path is unsafe")
    if not ingestion._secure_io_supported():
        return _candidate_blocked(
            "secure directory traversal unsupported on this platform"
        )
    worktree, error = ingestion._private_worktree(root)
    if worktree is None:
        return _candidate_blocked(error)
    max_bytes = _candidate_limit()
    source_rel = parsed.as_posix()
    try:
        if ingestion._git_tracked(worktree, source_rel):
            return _candidate_blocked("candidate file is tracked by Git")
    except ProjectBrainError as exc:
        return _candidate_blocked(str(exc))
    parent_fd, identities, chain_error = ingestion._walk_chain(
        worktree, parsed.parts[:-1], create=False
    )
    if parent_fd is None:
        if chain_error == "missing":
            return _candidate_blocked("candidate file is missing")
        return _candidate_blocked(
            chain_error or "candidate file is unavailable"
        )
    try:
        data, read_error = ingestion._read_entry_bytes(
            parent_fd, parsed.parts[-1], max_bytes
        )
        if read_error or data is None:
            if read_error == "oversized input":
                return _candidate_blocked(_CANDIDATE_INPUT_LIMIT_REASON)
            if read_error == "symlinked input":
                return _candidate_blocked("candidate file is a symlink")
            if read_error == "unsupported file type":
                return _candidate_blocked(
                    "candidate file is not a regular file"
                )
            return _candidate_blocked("candidate file is unreadable or unsafe")
        ok, _reason = ingestion._verify_chain_identities(
            worktree, parsed.parts[:-1], identities
        )
        if not ok:
            return _candidate_blocked("candidate path changed during read")
        try:
            if ingestion._git_tracked(worktree, source_rel):
                return _candidate_blocked("candidate file is tracked by Git")
        except ProjectBrainError as exc:
            return _candidate_blocked(str(exc))
    finally:
        try:
            os.close(parent_fd)
        except OSError:
            pass
    if len(data) > max_bytes:
        return _candidate_blocked(_CANDIDATE_INPUT_LIMIT_REASON)
    return CandidateInput(True, "", data)


def load_candidate_stream(stream: object) -> CandidateInput:
    """Read bounded exact candidate bytes from a stream without echoing them."""
    max_bytes = _candidate_limit()
    chunks: list[bytes] = []
    remaining = max_bytes + 1
    try:
        reader = getattr(stream, "read", None)
        if not callable(reader):
            return _candidate_blocked("candidate input is unavailable")
        while remaining > 0:
            raw = reader(remaining)
            if isinstance(raw, bytes):
                if not raw:
                    break
                chunks.append(raw)
                remaining -= len(raw)
                continue
            if isinstance(raw, str):
                if not raw:
                    break
                try:
                    data = raw.encode("utf-8")
                except UnicodeError:
                    return _candidate_blocked("candidate input is unavailable")
                chunks.append(data)
                remaining -= len(data)
                continue
            return _candidate_blocked("candidate input is unavailable")
    except Exception:  # noqa: BLE001 - fail closed without echoing input
        return _candidate_blocked("candidate input is unavailable")
    data = b"".join(chunks)
    if len(data) > max_bytes:
        return _candidate_blocked(_CANDIDATE_INPUT_LIMIT_REASON)
    return CandidateInput(True, "", data)


def _configured_knowledge_path(worktree: Path) -> tuple[str | None, str]:
    try:
        return load_config(worktree).knowledge_path, ""
    except (ProjectBrainError, OSError):
        return None, REASON_CONFIGURED_KNOWLEDGE_PATH


def _exact_entry_name(
    parent_fd: int, name: str
) -> tuple[bool, str]:
    try:
        with os.scandir(parent_fd) as entries:
            for entry in entries:
                if entry.name == name:
                    return True, ""
    except OSError:
        return False, "destination path entry names cannot be verified"
    return False, ""


def _destination_dirs(
    worktree: Path, dir_parts: tuple[str, ...]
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
            exact_name, name_error = _exact_entry_name(fd, part)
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
                        "destination changed during inspection",
                    )
                return None, tuple(identities), index, ""
            except OSError:
                return None, tuple(identities), index, "destination path is inaccessible"
            if not exact_name:
                return (
                    None,
                    tuple(identities),
                    index,
                    "destination path contains a case or normalization alias",
                )
            if stat_module.S_ISLNK(named.st_mode):
                return None, tuple(identities), index, "destination path contains a symlink"
            if not stat_module.S_ISDIR(named.st_mode):
                return None, tuple(identities), index, "destination path is not a directory"
            try:
                child = os.open(part, flags, dir_fd=fd)
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    return None, tuple(identities), index, "destination path contains a symlink"
                if exc.errno == errno.ENOTDIR:
                    return None, tuple(identities), index, "destination path is not a directory"
                return None, tuple(identities), index, "destination path is inaccessible"
            try:
                opened = os.fstat(child)
            except OSError:
                os.close(child)
                return None, tuple(identities), index, "destination changed during inspection"
            exact_after, name_error = _exact_entry_name(fd, part)
            if name_error or not exact_after:
                os.close(child)
                return (
                    None,
                    tuple(identities),
                    index,
                    name_error
                    or "destination path contains a case or normalization alias",
                )
            if (
                (named.st_dev, named.st_ino) != (opened.st_dev, opened.st_ino)
                or not stat_module.S_ISDIR(opened.st_mode)
            ):
                os.close(child)
                return None, tuple(identities), index, "destination changed during inspection"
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


def _destination_dirs_unchanged(
    worktree: Path,
    dir_parts: tuple[str, ...],
    identities: tuple[tuple[int, int], ...],
    reached: int,
) -> bool:
    fd, current, current_reached, error = _destination_dirs(worktree, dir_parts)
    if fd is not None:
        try:
            os.close(fd)
        except OSError:
            pass
    return (
        not error
        and current_reached == reached
        and current == identities
    )


def _inspect_destination(
    worktree: Path, knowledge_path: str, destination: str
) -> tuple[DestinationState | None, str]:
    if (
        sensitivity_approval._knowledge_path_reason(knowledge_path)
        or sensitivity_approval._destination_reason(
            knowledge_path, destination
        )
    ):
        return None, sensitivity_approval.REASON_DESTINATION
    parts = tuple(destination.split("/"))
    knowledge_parts = tuple(knowledge_path.split("/"))
    dir_parts = parts[:-1]
    fd, identities, reached, error = _destination_dirs(worktree, dir_parts)
    if error:
        return None, error
    state: DestinationState | None = None
    try:
        if reached < len(knowledge_parts):
            return None, "knowledge directory is missing"
        if reached < len(dir_parts):
            state = DestinationState.absent()
        else:
            assert fd is not None
            name = parts[-1]
            exact_name, name_error = _exact_entry_name(fd, name)
            if name_error:
                return None, name_error
            try:
                named = os.stat(name, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                if exact_name:
                    return None, "destination changed during inspection"
                state = DestinationState.absent()
            except OSError:
                return None, "destination path is inaccessible"
            else:
                if not exact_name:
                    return (
                        None,
                        "destination path contains a case or normalization alias",
                    )
                if stat_module.S_ISLNK(named.st_mode):
                    return None, "destination is a symlink"
                if not stat_module.S_ISREG(named.st_mode):
                    return None, "destination is not a regular file"
                if named.st_nlink != 1:
                    return None, "destination is a hard link alias"
                try:
                    target_fd = os.open(
                        name, ingestion._file_flags(), dir_fd=fd
                    )
                except OSError as exc:
                    if exc.errno == errno.ELOOP:
                        return None, "destination is a symlink"
                    return None, "destination is inaccessible"
                try:
                    before = os.fstat(target_fd)
                    if not stat_module.S_ISREG(before.st_mode):
                        return None, "destination is not a regular file"
                    if before.st_nlink != 1:
                        return None, "destination is a hard link alias"
                    if (before.st_dev, before.st_ino) != (
                        named.st_dev, named.st_ino
                    ):
                        return None, "destination changed during inspection"
                    max_bytes = int(
                        sensitivity_approval.MAX_DESTINATION_BYTES
                    )
                    if before.st_size > max_bytes:
                        return None, "destination is too large"
                    data = ingestion._read_fd(target_fd, max_bytes)
                    after = os.fstat(target_fd)
                    if (
                        (after.st_dev, after.st_ino)
                        != (before.st_dev, before.st_ino)
                        or after.st_nlink != 1
                        or after.st_size != before.st_size
                        or len(data) != before.st_size
                        or after.st_mtime_ns != before.st_mtime_ns
                        or after.st_ctime_ns != before.st_ctime_ns
                    ):
                        return None, "destination changed during inspection"
                    exact_after, name_error = _exact_entry_name(fd, name)
                    if name_error:
                        return None, name_error
                    if not exact_after:
                        return (
                            None,
                            "destination path contains a case or normalization alias",
                        )
                    try:
                        again = os.stat(
                            name, dir_fd=fd, follow_symlinks=False
                        )
                    except OSError:
                        return None, "destination changed during inspection"
                    if (
                        (again.st_dev, again.st_ino)
                        != (before.st_dev, before.st_ino)
                        or not stat_module.S_ISREG(again.st_mode)
                        or again.st_nlink != 1
                        or again.st_size != before.st_size
                        or again.st_mtime_ns != before.st_mtime_ns
                        or again.st_ctime_ns != before.st_ctime_ns
                    ):
                        return None, "destination changed during inspection"
                    state = DestinationState.present(
                        hashlib.sha256(data).hexdigest(), len(data)
                    )
                finally:
                    os.close(target_fd)
        if not _destination_dirs_unchanged(
            worktree, dir_parts, identities, reached
        ):
            return None, "destination changed during inspection"
        assert state is not None
        return state, ""
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


def _destination_binding_reason(
    worktree: Path,
    knowledge_path: str,
    destination: str,
    expected: DestinationState,
    mismatch_reason: str,
) -> str:
    actual, reason = _inspect_destination(
        worktree, knowledge_path, destination
    )
    if reason or actual is None:
        return reason or sensitivity_approval.REASON_DESTINATION
    if not sensitivity_approval._same_state(actual, expected):
        return mismatch_reason
    return ""


def _blocked_result(
    reason: str, proposal_id: str | None = None
) -> ReviewResult:
    del proposal_id
    return ReviewResult(False, _BLOCKED, reason, None, False)


def propose_review(
    root: Path,
    input_id: str,
    digest: str,
    candidate: bytes,
    *,
    destination: str,
    expected_destination_state: DestinationState,
) -> ReviewResult:
    """Store one private rewrite candidate bound to a staged source version.

    The candidate is exact bytes and is stored under private review storage
    without overwriting an existing candidate. Repeating the identical binding
    is idempotent and returns the existing record; any changed binding gets a
    different deterministic proposal ID. No publication, archival or model
    call occurs.
    """
    if not _valid_input_id(input_id):
        return _blocked_result("invalid input id")
    if not _valid_digest(digest):
        return _blocked_result("invalid input digest")
    if isinstance(candidate, bytes) and len(candidate) > _candidate_limit():
        return _blocked_result(sensitivity_approval.REASON_CANDIDATE_SIZE)
    worktree, error = ingestion._private_worktree(root)
    if worktree is None:
        return _blocked_result(error)
    knowledge_path, config_error = _configured_knowledge_path(worktree)
    if config_error or knowledge_path is None:
        return _blocked_result(config_error)
    outcome = propose_rewrite(
        source_id=input_id,
        source_digest=digest,
        candidate=candidate,  # type: ignore[arg-type]
        knowledge_path=knowledge_path,
        destination=destination,
        expected_destination_state=expected_destination_state,
    )
    if not outcome.ok or outcome.proposal is None:
        return _blocked_result(outcome.reason)
    primitive = outcome.proposal
    proposal_id = _proposal_id_for_proposal(primitive)
    data = primitive.read_candidate()
    destination_error = _destination_binding_reason(
        worktree,
        knowledge_path,
        destination,
        expected_destination_state,
        REASON_DESTINATION_MISMATCH,
    )
    if destination_error:
        return _blocked_result(destination_error, proposal_id)
    source_error = _staged_source_reason(worktree, root, input_id, digest)
    if source_error:
        return _blocked_result(source_error, proposal_id)
    try:
        with _review_session(root, create_storage=True) as (
            worktree,
            parent_fd,
            review_ids,
            review_parts,
            records,
        ):
            current_knowledge, config_error = _configured_knowledge_path(
                worktree
            )
            if config_error or current_knowledge != knowledge_path:
                raise _BlockedError(
                    config_error or REASON_CONFIGURED_KNOWLEDGE_PATH
                )
            source_error = _staged_source_reason(
                worktree, root, input_id, digest
            )
            if source_error:
                raise _BlockedError(source_error)
            destination_error = _destination_binding_reason(
                worktree,
                knowledge_path,
                destination,
                expected_destination_state,
                REASON_DESTINATION_MISMATCH,
            )
            if destination_error:
                raise _BlockedError(destination_error)
            existing = next(
                (item for item in records if item.proposal_id == proposal_id),
                None,
            )
            if existing is not None:
                if not _same_binding(existing, primitive):
                    raise _BlockedError(
                        "stored proposal does not match the requested binding"
                    )
                stored, _identity, error = _read_candidate(
                    worktree, review_ids, review_parts, existing
                )
                if error or stored is None or stored != data:
                    raise _BlockedError(
                        error or "stored candidate does not match"
                    )
                return ReviewResult(
                    True, _PROPOSED, "", existing, False
                )
            if len(records) >= int(MAX_RECORDS):
                raise _BlockedError("review record limit reached")
            error, _candidate_identity = _store_candidate(
                worktree,
                review_ids,
                review_parts,
                primitive,
                data,
                _candidate_limit(),
            )
            if error:
                raise _BlockedError(error)
            current_knowledge, config_error = _configured_knowledge_path(
                worktree
            )
            if config_error:
                raise _BlockedError(config_error)
            if current_knowledge != knowledge_path:
                raise _BlockedError(
                    sensitivity_approval.REASON_KNOWLEDGE_PATH_CHANGED
                )
            destination_error = _destination_binding_reason(
                worktree,
                knowledge_path,
                destination,
                expected_destination_state,
                REASON_DESTINATION_MISMATCH,
            )
            if destination_error:
                raise _BlockedError(destination_error)
            record = _record_from_proposal(primitive)
            _reread_state_matches(parent_fd, records)
            _write_state(
                parent_fd,
                [*records, record],
                worktree=worktree,
                review_parts=review_parts,
                review_ids=review_ids,
            )
            return ReviewResult(True, _PROPOSED, "", record, True)
    except _RecoveryRequired as exc:
        return ReviewResult(
            False, RECOVERY_REQUIRED_STATUS, str(exc), None, False
        )
    except _BlockedError as exc:
        return _blocked_result(str(exc), proposal_id)


def _require_record(
    records: list[StoredProposal], proposal_id: object
) -> StoredProposal:
    if not _valid_proposal_id(proposal_id):
        raise _BlockedError("invalid proposal id")
    record = next(
        (item for item in records if item.proposal_id == proposal_id), None
    )
    if record is None:
        raise _BlockedError("proposal is missing")
    return record


def _primitive_for_record(
    record: StoredProposal, candidate: bytes
) -> RewriteProposal:
    outcome = propose_rewrite(
        source_id=record.source.source_id,
        source_digest=record.source.digest,
        candidate=candidate,
        knowledge_path=record.knowledge_path,
        destination=record.destination,
        expected_destination_state=record.expected_destination_state,
    )
    if not outcome.ok or outcome.proposal is None:
        raise _BlockedError("stored proposal is invalid")
    proposal = outcome.proposal
    if (
        proposal.candidate_digest != record.candidate_digest
        or proposal.candidate_size != record.candidate_size
        or not _same_binding(record, proposal)
    ):
        raise _BlockedError("stored proposal is invalid")
    return proposal


def review_decision(
    root: Path,
    proposal_id: str,
    *,
    approved: bool,
) -> ReviewResult:
    """Record an explicit rejection decision for an exact proposal.

    Approval is deliberately refused here: only :func:`approve_review`, which
    renders the exact candidate and binding under the review lock and obtains
    interactive explicit confirmation, can record an approval. Rejection
    remains available without preview and records an immutable false decision.
    A changed source version, candidate, destination or expected destination
    state is a different proposal ID and never inherits this decision.
    Repeating rejection is idempotent and conflicts fail closed. No
    publication occurs.
    """
    if not isinstance(approved, bool):
        return _blocked_result(REASON_REVIEW_DECISION)
    if approved is True:
        return _blocked_result(REASON_INTERACTIVE_APPROVAL_REQUIRED)
    if not _valid_proposal_id(proposal_id):
        return _blocked_result("invalid proposal id")
    try:
        with _review_session(root, create_storage=False) as (
            worktree,
            parent_fd,
            review_ids,
            review_parts,
            records,
        ):
            record = _require_record(records, proposal_id)
            source_error = _staged_source_reason(
                worktree,
                root,
                record.source.source_id,
                record.source.digest,
            )
            if source_error:
                raise _BlockedError(source_error)
            candidate, _identity, error = _read_candidate(
                worktree, review_ids, review_parts, record
            )
            if error or candidate is None:
                raise _BlockedError(error or "candidate is unavailable")
            primitive = _primitive_for_record(record, candidate)
            decision = review_proposal(primitive, approved=approved)
            if not decision.recorded or decision.review is None:
                raise _BlockedError(
                    decision.reason or "review decision could not be recorded"
                )
            if record.review is not None:
                if record.review.approved is not approved:
                    raise _BlockedError(
                        "proposal already has a conflicting review decision"
                    )
                status = _APPROVED if approved else _REJECTED
                return ReviewResult(True, status, "", record, False)
            updated_record = replace(record, review=decision.review)
            updated = [
                updated_record
                if item.proposal_id == proposal_id
                else item
                for item in records
            ]
            source_error = _staged_source_reason(
                worktree,
                root,
                record.source.source_id,
                record.source.digest,
            )
            if source_error:
                raise _BlockedError(source_error)
            _reread_state_matches(parent_fd, records)
            candidate_again, _identity_again, error_again = _read_candidate(
                worktree, review_ids, review_parts, record
            )
            if error_again or candidate_again != candidate:
                raise _BlockedError(
                    error_again or "candidate changed during decision"
                )
            _primitive_for_record(record, candidate_again)
            _write_state(
                parent_fd,
                updated,
                worktree=worktree,
                review_parts=review_parts,
                review_ids=review_ids,
            )
            status = _APPROVED if approved else _REJECTED
            return ReviewResult(True, status, "", updated_record, True)
    except _RecoveryRequired as exc:
        return ReviewResult(
            False, RECOVERY_REQUIRED_STATUS, str(exc), None, False
        )
    except _BlockedError as exc:
        return _blocked_result(str(exc), proposal_id)


def render_approval_binding(proposal: StoredProposal) -> str:
    """Render a content-free binding summary for interactive approval."""
    if not isinstance(proposal, StoredProposal):
        raise TypeError("proposal must be stored proposal metadata")
    state = json.dumps(
        proposal.expected_destination_state.manifest(), sort_keys=True
    )
    knowledge_path = render_candidate_preview(
        proposal.knowledge_path.encode("utf-8", "surrogatepass")
    )
    destination = render_candidate_preview(
        proposal.destination.encode("utf-8", "surrogatepass")
    )
    return (
        "Approval binding (unauthenticated caller assertion; authenticated: false)\n"
        f"proposal_id: {proposal.proposal_id}\n"
        f"source_id: {proposal.source.source_id}\n"
        f"source_digest: {proposal.source.digest}\n"
        f"knowledge_path: {knowledge_path}\n"
        f"destination: {destination}\n"
        f"expected_destination_state: {state}\n"
        f"candidate_digest: {proposal.candidate_digest}\n"
        f"candidate_size: {proposal.candidate_size}\n"
    )


def approve_review(
    root: Path,
    proposal_id: str,
    *,
    confirm: Callable[[StoredProposal, bytes], bool],
) -> ReviewResult:
    """Render-bound interactive approval decision under the review lock.

    The caller's ``confirm`` callback is responsible for displaying the exact
    candidate preview and binding to the human and asking for explicit
    confirmation. While the exclusive review lock is held, this function
    verifies the configured knowledge path, actual destination state, staged
    source, candidate and review state before the callback and re-verifies
    them after an affirmative confirmation before recording the immutable
    approval. No publication occurs. A callback returning false leaves no
    decision recorded and returns the fixed ``cancelled`` status.
    """
    if not _valid_proposal_id(proposal_id):
        return _blocked_result("invalid proposal id")
    if not callable(confirm):
        return _blocked_result("approval confirmation is required")
    try:
        with _review_session(root, create_storage=False) as (
            worktree,
            parent_fd,
            review_ids,
            review_parts,
            records,
        ):
            record = _require_record(records, proposal_id)
            current_knowledge, config_error = _configured_knowledge_path(
                worktree
            )
            if config_error or current_knowledge != record.knowledge_path:
                raise _BlockedError(
                    config_error
                    or sensitivity_approval.REASON_KNOWLEDGE_PATH_CHANGED
                )
            destination_error = _destination_binding_reason(
                worktree,
                record.knowledge_path,
                record.destination,
                record.expected_destination_state,
                sensitivity_approval.REASON_DESTINATION_STATE_CHANGED,
            )
            if destination_error:
                raise _BlockedError(destination_error)
            source_error = _staged_source_reason(
                worktree,
                root,
                record.source.source_id,
                record.source.digest,
            )
            if source_error:
                raise _BlockedError(source_error)
            candidate, _identity, error = _read_candidate(
                worktree, review_ids, review_parts, record
            )
            if error or candidate is None:
                raise _BlockedError(error or "candidate is unavailable")
            primitive = _primitive_for_record(record, candidate)
            if record.review is not None:
                if record.review.approved is not True:
                    raise _BlockedError(
                        "proposal already has a conflicting review decision"
                    )
                return ReviewResult(True, _APPROVED, "", record, False)
            decision = review_proposal(primitive, approved=True)
            if not decision.recorded or decision.review is None:
                raise _BlockedError(
                    decision.reason or "review decision could not be recorded"
                )
            confirmed = confirm(record, candidate)
            if not isinstance(confirmed, bool):
                raise _BlockedError(
                    "approval confirmation must be an explicit boolean"
                )
            if not confirmed:
                return ReviewResult(
                    True, CANCELLED_STATUS, "", record, False
                )
            current_knowledge, config_error = _configured_knowledge_path(
                worktree
            )
            if config_error or current_knowledge != record.knowledge_path:
                raise _BlockedError(
                    config_error
                    or sensitivity_approval.REASON_KNOWLEDGE_PATH_CHANGED
                )
            destination_error = _destination_binding_reason(
                worktree,
                record.knowledge_path,
                record.destination,
                record.expected_destination_state,
                sensitivity_approval.REASON_DESTINATION_STATE_CHANGED,
            )
            if destination_error:
                raise _BlockedError(destination_error)
            source_error = _staged_source_reason(
                worktree,
                root,
                record.source.source_id,
                record.source.digest,
            )
            if source_error:
                raise _BlockedError(source_error)
            _reread_state_matches(parent_fd, records)
            candidate_again, _identity_again, error_again = _read_candidate(
                worktree, review_ids, review_parts, record
            )
            if error_again or candidate_again is None:
                raise _BlockedError(
                    error_again or "candidate changed during approval"
                )
            if candidate_again != candidate:
                raise _BlockedError("candidate changed during approval")
            primitive_again = _primitive_for_record(record, candidate_again)
            decision_again = review_proposal(
                primitive_again, approved=True
            )
            if not decision_again.recorded or decision_again.review is None:
                raise _BlockedError("stored proposal is invalid")
            updated_record = replace(record, review=decision_again.review)
            updated = [
                updated_record
                if item.proposal_id == proposal_id
                else item
                for item in records
            ]
            _write_state(
                parent_fd,
                updated,
                worktree=worktree,
                review_parts=review_parts,
                review_ids=review_ids,
            )
            return ReviewResult(True, _APPROVED, "", updated_record, True)
    except _RecoveryRequired as exc:
        return ReviewResult(
            False, RECOVERY_REQUIRED_STATUS, str(exc), None, False
        )
    except _BlockedError as exc:
        return _blocked_result(str(exc), proposal_id)


def candidate_preview(root: Path, proposal_id: str) -> CandidatePreview:
    """Read exact stored candidate bytes for human preview only.

    ``repr`` and :meth:`manifest` omit candidate content. This operation is
    read-only: it creates no storage, lock or state and changes nothing.
    """
    if not _valid_proposal_id(proposal_id):
        return CandidatePreview(False, "invalid proposal id", None, None)
    try:
        with _read_review_session(root) as (
            worktree,
            parent_fd,
            review_ids,
            review_parts,
            state_identity,
            state_data,
            records,
        ):
            record = _require_record(records, proposal_id)
            if parent_fd is None:
                raise _BlockedError("review storage is unavailable")
            candidate, _identity, error = _read_candidate(
                worktree, review_ids, review_parts, record
            )
            if error or candidate is None:
                raise _BlockedError(error or "candidate is unavailable")
            if _primitive_for_record(record, candidate) is None:
                raise _BlockedError("stored proposal is invalid")
            _confirm_state_unchanged(
                worktree,
                parent_fd,
                review_ids,
                review_parts,
                state_identity,
                state_data,
            )
            return CandidatePreview(True, "", record, candidate)
    except _BlockedError as exc:
        return CandidatePreview(False, str(exc), None, None)


def verify_approval_record(
    root: Path,
    proposal_id: str,
    *,
    current_source: SourceVersion,
    current_candidate: bytes,
    current_destination: str,
    current_destination_state: DestinationState,
) -> VerificationOutcome:
    """Verify a stored explicit approval against actual current state.

    This re-reads the configured knowledge path, observes the actual
    destination state, re-reads and validates the actual staged source
    against the journal record and bound digest, re-reads and verifies the
    stored candidate and metadata under the private storage chain, and checks
    the recorded approval binding against the caller's current source,
    candidate, destination and expected destination state. It does not
    publish, consume the approval, verify that a human reviewed anything,
    prove wording safe, or protect against same-UID forgery. Publication must
    revalidate its own state and record consumption; missing or changed
    source/candidate/destination files, changed configuration and changed
    bindings are refused with fixed reasons.
    """
    if not _valid_proposal_id(proposal_id):
        return VerificationOutcome(_BLOCKED, "invalid proposal id")
    try:
        with _read_review_session(root) as (
            worktree,
            parent_fd,
            review_ids,
            review_parts,
            state_identity,
            state_data,
            records,
        ):
            record = _require_record(records, proposal_id)
            if parent_fd is None:
                raise _BlockedError("review storage is unavailable")
            if record.review is None:
                return VerificationOutcome(_BLOCKED, REASON_NOT_APPROVED)
            source_error = _staged_source_reason(
                worktree,
                root,
                record.source.source_id,
                record.source.digest,
            )
            if source_error:
                raise _BlockedError(source_error)
            candidate, _identity, error = _read_candidate(
                worktree, review_ids, review_parts, record
            )
            if error or candidate is None:
                raise _BlockedError(error or "candidate is unavailable")
            primitive = _primitive_for_record(record, candidate)
            current_knowledge, config_error = _configured_knowledge_path(
                worktree
            )
            if config_error or current_knowledge is None:
                return VerificationOutcome(
                    _BLOCKED,
                    config_error or REASON_CONFIGURED_KNOWLEDGE_PATH,
                )
            result = verify_approval(
                record.review,
                primitive,
                current_source=current_source,
                current_candidate=current_candidate,
                current_knowledge_path=current_knowledge,
                current_destination=current_destination,
                current_destination_state=current_destination_state,
            )
            if result.matched:
                destination_error = _destination_binding_reason(
                    worktree,
                    record.knowledge_path,
                    record.destination,
                    record.expected_destination_state,
                    sensitivity_approval.REASON_DESTINATION_STATE_CHANGED,
                )
                if destination_error:
                    return VerificationOutcome(_BLOCKED, destination_error)
            source_error = _staged_source_reason(
                worktree,
                root,
                record.source.source_id,
                record.source.digest,
            )
            if source_error:
                raise _BlockedError(source_error)
            _confirm_state_unchanged(
                worktree,
                parent_fd,
                review_ids,
                review_parts,
                state_identity,
                state_data,
            )
            if result.matched:
                current_knowledge, config_error = _configured_knowledge_path(
                    worktree
                )
                if (
                    config_error
                    or current_knowledge != record.knowledge_path
                ):
                    return VerificationOutcome(
                        _BLOCKED,
                        config_error
                        or sensitivity_approval.REASON_KNOWLEDGE_PATH_CHANGED,
                    )
                destination_error = _destination_binding_reason(
                    worktree,
                    record.knowledge_path,
                    record.destination,
                    record.expected_destination_state,
                    sensitivity_approval.REASON_DESTINATION_STATE_CHANGED,
                )
                if destination_error:
                    return VerificationOutcome(_BLOCKED, destination_error)
            return result
    except _BlockedError as exc:
        return VerificationOutcome(_BLOCKED, str(exc))


def render_candidate_preview(candidate: object) -> str:
    r"""Render candidate bytes as a canonical injective ASCII-only preview.

    The representation is unambiguous and injective for every byte string:

    - Printable ASCII ``0x20``-``0x7e`` is shown literally except backslash.
    - Backslash is shown as ``\\``.
    - Newline, carriage return and tab are shown as ``\n``, ``\r``, ``\t``.
    - Every other Unicode code point, including all controls, DEL, non-ASCII
      spaces, separators/delimiters, format characters, bidi overrides,
      invisible/default-ignorable code points, private-use and surrogate
      code points, is escaped as lowercase ``\uXXXX`` or ``\UXXXXXXXX``.
    - Each invalid UTF-8 byte is escaped as lowercase ``\xNN``.

    Because backslash itself is escaped and only ASCII 0x20-0x7e appears
    literally, no literal wording can collide with an escape and all
    whitespace/invisible characters are visible. The rendered text is always
    ASCII and cannot emit terminal control or bidi sequences.
    """
    if not isinstance(candidate, bytes):
        raise TypeError("candidate must be exact bytes")
    text = candidate.decode("utf-8", errors="surrogateescape")
    rendered: list[str] = []
    for character in text:
        codepoint = ord(character)
        if 0xDC80 <= codepoint <= 0xDCFF:
            rendered.append(f"\\x{codepoint - 0xDC00:02x}")
        elif 0x20 <= codepoint <= 0x7E:
            rendered.append("\\\\" if character == "\\" else character)
        elif character == "\n":
            rendered.append("\\n")
        elif character == "\r":
            rendered.append("\\r")
        elif character == "\t":
            rendered.append("\\t")
        elif codepoint <= 0xFFFF:
            rendered.append(f"\\u{codepoint:04x}")
        else:
            rendered.append(f"\\U{codepoint:08x}")
    return "".join(rendered)

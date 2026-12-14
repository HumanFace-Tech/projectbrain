"""Bounded inbox input classification and stable ID/digest preflight (PB-008).

Legacy capture receipts keep their capture-UUID identity. Raw drops receive a
path-derived stable ID and a content digest, remain pending for a separate
consent and staging flow, and are never selected by the legacy receipt path.
Unsafe inputs are blocked individually with content-free reasons.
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
from pathlib import Path

from . import repository
from .errors import ProjectBrainError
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
    "PRIVATE_INBOX",
    "PRIVATE_STAGING_DIR",
    "ArchivePreflight",
    "InboxInput",
    "InboxPreflight",
    "InputApproval",
    "PrivateStoragePreflight",
    "RawAccessDecision",
    "StagingResult",
    "classify_inbox",
    "preflight_archive",
    "preflight_inbox",
    "preflight_private_storage",
    "preflight_raw_access",
    "raw_input_id",
    "stage_raw_input",
    "verify_input_digest",
]

MAX_INBOX_ENTRIES = 5000
MAX_INBOX_DEPTH = 12
MAX_INPUT_BYTES = 1_000_000
PRIVATE_DIR = ".projectbrain-private"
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
                    False, "private storage is not ignored by Git",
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
    staged_rel = f"{PRIVATE_STAGING_DIR}/{item.input_id}{suffix}"
    if _private_parts(staged_rel) is None:
        return _staging_blocked(item, "private path is not contained", staged_rel)
    staging_parts = _private_parts(PRIVATE_STAGING_DIR)
    assert staging_parts is not None
    try:
        if not _git_ignored(worktree, staged_rel):
            return _staging_blocked(
                item, "private storage is not ignored by Git", staged_rel
            )
        if _git_tracked(worktree, staged_rel):
            return _staging_blocked(
                item, "private storage is tracked by Git", staged_rel
            )
    except ProjectBrainError as exc:
        return _staging_blocked(item, str(exc), staged_rel)
    parent_fd, identities, chain_error = _walk_chain(
        worktree, staging_parts, create=True
    )
    if parent_fd is None:
        return _staging_blocked(
            item, chain_error or "private path is unavailable", staged_rel
        )
    created_name = f"{item.input_id}{suffix}"
    cleanup = False
    keep = False
    try:
        ok, verify_error = _verify_chain_identities(
            worktree, staging_parts, identities
        )
        if not ok:
            return _staging_blocked(item, verify_error, staged_rel)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
        try:
            target_fd = os.open(created_name, flags, 0o600, dir_fd=parent_fd)
        except FileExistsError:
            return _staging_blocked(
                item, "staging destination already exists", staged_rel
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
        try:
            if not _git_ignored(worktree, staged_rel):
                return _staging_blocked(
                    item, "private storage is not ignored by Git", staged_rel
                )
            if _git_tracked(worktree, staged_rel):
                return _staging_blocked(
                    item, "private storage is tracked by Git", staged_rel
                )
            if _git_tracked(worktree, source_rel):
                return _staging_blocked(
                    item, "input path is tracked by Git", staged_rel
                )
        except ProjectBrainError as exc:
            return _staging_blocked(item, str(exc), staged_rel)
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
        target_rel = f"{PRIVATE_ARCHIVE_DIR}/{input_id}{suffix}"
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
            return blocked("archive target is not ignored by Git", target_rel)
    except ProjectBrainError as exc:
        return blocked(str(exc), target_rel)
    ok, after_ids, target_error = _archive_target_state(worktree, target_parts)
    if not ok:
        return blocked(target_error, target_rel)
    if after_ids != target_ids:
        return blocked("private path changed during preflight", target_rel)
    verify_error = _verify_staged_file(
        worktree, staged_parts, digest, size, max_bytes
    )
    if verify_error:
        return blocked(verify_error, target_rel)
    return ArchivePreflight(
        True, input_id, digest, staged_path, target_rel, size, "archive", ""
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
    output = proc.stdout.decode("utf-8", "replace").strip()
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
) -> str:
    parent_parts = staged_parts[:-1]
    parent_fd, parent_ids, _ = _walk_chain(worktree, parent_parts)
    if parent_fd is None:
        return "staged input is missing or unsafe"
    try:
        data, read_error = _read_entry_bytes(
            parent_fd, staged_parts[-1], max_bytes
        )
    finally:
        os.close(parent_fd)
    if read_error or data is None:
        if read_error == "oversized input":
            return "staged input exceeds size limit"
        return "staged input is missing or unsafe"
    if len(data) != size or hashlib.sha256(data).hexdigest() != digest:
        return "staged input digest changed"
    ok, reason = _verify_chain_identities(worktree, parent_parts, parent_ids)
    if not ok:
        return reason
    return ""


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
        and os.listdir in os.supports_fd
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


def _walk_directory(
    dir_fd: int,
    prefix: tuple[str, ...],
    depth: int,
    bounds: dict[str, int],
    state: dict[str, object],
) -> None:
    if state["stop"]:
        return
    try:
        names = sorted(os.listdir(dir_fd))
    except OSError:
        state["truncated"] = True
        state["reason"] = "inbox directory inaccessible"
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
    size = len(data)
    digest = hashlib.sha256(data).hexdigest()
    if data.startswith((b"\xff\xfe", b"\xfe\xff", b"\x00\x00\xfe\xff")):
        return InboxInput(display, "raw", "blocked", raw_input_id(display), digest,
                          "unsupported encoding", size)
    if b"\x00" in data:
        return InboxInput(display, "raw", "blocked", raw_input_id(display), digest,
                          "binary input", size)
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return InboxInput(display, "raw", "blocked", raw_input_id(display), digest,
                          "unsupported encoding", size)
    if _receipt_name_hint(name) == "receipt":
        return _classify_receipt(display, text, digest, size)
    if Path(name).suffix.lower() == ".md":
        try:
            meta = metadata(text)
        except ProjectBrainError:
            meta = None
        if meta is not None and meta.get("type") == "capture":
            return _classify_receipt(display, text, digest, size, meta)
        if meta is None and _explicit_capture_type(text):
            return _classify_receipt(display, text, digest, size)
    return InboxInput(display, "raw", "pending", raw_input_id(display), digest,
                      "", size)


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

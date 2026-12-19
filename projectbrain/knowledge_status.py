"""Read-only local knowledge and run status without contents or model calls (PB-014).

This module is a narrow offline report. It scans the configured inbox through
the bounded intake classifier and the configured knowledge directory with
descriptor-relative, no-follow traversal from an opened root directory
descriptor, bounded enumeration, and opened descriptor identity checks. It
never follows symlinks, never writes or creates storage, and never invokes a
model or network call. Inbox bytes are classified only by the existing intake
classifier; their contents, paths, and reasons are not returned here. The
knowledge scan reads Markdown frontmatter but returns only counts.

Inbox enumeration is bounded: ``ingestion.classify_inbox`` scans each inbox
directory with a descriptor-relative ``os.scandir`` and stops at its entry
budget, so a directory listing is never read in full.

Git diagnostics run local read-only commands with system and global Git
configuration isolated, repo-config ``core.fsmonitor`` disabled with a value
that every Git version reads as disabled, optional locks disabled, and
bounded output and time. Repository configuration still supplies local facts
such as the current commit and the local tracking ref.
The report never names a branch or an upstream: it reports whether a tracking
ref exists and whether the local commit is ahead of or behind it.

The inbox journal and run-history lookups run their own Git commands with a
copy of the ambient environment from which the variables that redirect Git at
another repository, index or object store are removed. Those lookups always
resolve the repository that contains the worktree, and no process-global
environment is changed. They keep the user's global and system Git
configuration, so a project that relies on a global ignore file keeps
working.

Definitions
-----------

``pending_receipts``
    Valid capture receipts whose inbox metadata status is ``pending``, as
    reported by the bounded inbox classifier, excluding exact
    ``(input_id, digest)`` versions that the read-only inbox journal already
    records as ``acknowledged`` or ``archived``. The classification is a
    verified classification count, not a filename guess. A different digest
    for the same input ID stays pending.

    The number is exact only when the inbox scan and the journal lookup both
    completed. Otherwise the report sets ``pending_receipts_exact`` to false
    and the number is the count the bounded scan observed, not an exhaustive
    total: it can still contain versions the journal already completed.

``raw_drops``
    Valid pending raw inbox inputs that are not receipts, are not blocked, and
    have no exact ``(input_id, digest)`` journal record in the ``acknowledged``
    or ``archived`` state. Blocked inputs are counted separately. This is a
    pending count, not physical presence of inbox bytes: archiving never
    deletes the user's source file.

    The number is exact only when the inbox scan and the journal lookup both
    completed. Otherwise the report sets ``raw_drops_exact`` to false and the
    number is the count the bounded scan observed, not an exhaustive total.

``blocked_inputs``
    Inbox entries the bounded classifier marks blocked, including unsupported
    types, unsafe paths, symlinks, oversized files, unsupported encodings,
    binary data, malformed or missing receipt metadata, invalid receipt
    identity/type/status, and duplicate receipt IDs. If the inbox scan is
    incomplete, this is an observed lower bound rather than an exhaustive
    count. Which entries a truncated scan observes depends on directory
    enumeration order, so a partial count can differ between two runs over
    the same inbox.

    ``blocked_inputs_exact`` states whether that count is an exhaustive total.
    It is true only when the bounded inbox scan itself completed, so a journal
    lookup that failed does not make the blocked count a lower bound: the
    journal decides which pending inputs are already done, not which entries
    are blocked.

``canonical_pages``
    Markdown files below the configured knowledge path, outside the configured
    ``inbox`` subtree and control files, that carry valid canonical frontmatter
    (``id``, ``title``, ``type``, ``status`` using the existing schema sets).
    Files with malformed or incomplete frontmatter are not counted. Source
    catalog records are counted separately and excluded from this count.

``catalog_records``
    Valid canonical pages whose frontmatter uses the bundled source-catalog
    convention: ``type: concept`` and an ``id`` starting with ``source-``. The
    existing guidance allows a project-chosen catalog location, so location
    alone is not used to identify them. This is a convention-based count, not a
    guarantee that every custom record uses that identifier prefix.

``folders``
    Distinct directories below the configured knowledge path that directly
    contain at least one counted canonical page or catalog record. Root-level
    pages do not add a folder. This is a directory count, not a semantic
    concept count.

Run state, duration estimates, and locks are read from the per-worktree run
history without creating or changing it. A duration estimate is computed only
for the current comparable inbox basis: the ``inbox`` scope and the number of
selected pending receipts after exact journal exclusions. Fewer than five
comparable retained successful samples yield an explicit ``unknown`` with no
numerical range. If the inbox scan or journal lookup is incomplete, the
duration estimate is reported as unavailable with no range instead of using a
possibly wrong input count, and the estimate reports its input count as
inexact. A lock file's presence is never liveness evidence; worker liveness is
always reported as unknown. Optional Git diagnostics are limited to non-path
metadata and never include dirty-file paths, the repository root, branch names
or upstream names.

Exclusions use the repository/discovery conventions (dependency, generated,
vendor, secret, private and curation-manifest names) and never follow
symlinks. A symlinked, unreadable, special, raced or truncated entry makes the
relevant scan incomplete rather than traversing it; raced entries are never
counted and raced directory contributions are discarded. An inaccessible or
malformed private inbox journal makes the inbox scan incomplete: the journal
exclusion could not be applied, so the pending counts are reported with
``pending_receipts_exact`` and ``raw_drops_exact`` set to false instead of as
exact totals. A missing repository root is incomplete, not an empty complete
project.

When the report cannot scan the project at all - secure filesystem traversal
is unsupported, the project configuration is unavailable, or the repository
root is missing - it counts nothing. Every count is then zero, and
``pending_receipts_exact``, ``raw_drops_exact`` and ``blocked_inputs_exact``
are all false, because no total was observed. Returned values contain only
counts, fixed flags and fixed reasons: no file contents, paths, inbox IDs,
raw reasons, repository root, or diffs.
"""

from __future__ import annotations

import errno
import os
import re
import select
import signal
import stat as stat_module
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from .discovery import EXCLUSION_REASONS
from .errors import ProjectBrainError, git_environment
from .inbox_journal import journal_records_readonly
from .ingestion import PRIVATE_DIR, classify_inbox
from .repository import (
    CURATION_MANIFEST_PREFIX,
    EXCLUDED,
    MAX_DEPTH,
    MAX_FILES,
    MAX_TEXT,
    Config,
    check_config,
    load_config,
    secret_name,
)
from .run_history import OUTCOMES, duration_estimate, read_run_history
from .validation import STATUSES, TYPES, metadata

__all__ = [
    "CURATION_LOCK_NAME",
    "DEFINITIONS",
    "KnowledgeStatus",
    "knowledge_status",
    "status_report",
]

CURATION_LOCK_NAME = ".projectbrain.lock"

_COMPLETED_JOURNAL_STATES = frozenset({"acknowledged", "archived"})
_GIT_TIMEOUT_SECONDS = 15.0
_GIT_MAX_OUTPUT_BYTES = 1_000_000
_GIT_SAFE_CONFIG = (
    "-c",
    "core.fsmonitor=",
    "-c",
    "core.pager=cat",
    "-c",
    "protocol.allow=never",
)
_CONTROLS = frozenset({"index.md", "SCHEMA.md", "curation-log.md"})
_EXCLUDED_NAMES = frozenset(
    {name.lower() for name in EXCLUDED}
    | {name.lower() for name in EXCLUSION_REASONS}
)
_SLUG = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_DIR_FLAGS = ("O_DIRECTORY", "O_NOFOLLOW", "O_NONBLOCK", "O_CLOEXEC")

DEFINITIONS = {
    "pending_receipts": (
        "pending capture receipts from the bounded classifier, excluding exact "
        "acknowledged or archived journal versions; exact only when the inbox "
        "scan and the journal lookup completed"
    ),
    "raw_drops": (
        "pending raw inbox inputs not blocked or superseded by an exact "
        "acknowledged or archived journal version; pending count, not physical "
        "presence; exact only when the inbox scan and the journal lookup "
        "completed"
    ),
    "blocked_inputs": (
        "inbox entries blocked by the bounded classifier; partial if the scan is "
        "incomplete, and a truncated scan observes entries in enumeration order"
    ),
    "blocked_inputs_exact": (
        "true when the bounded inbox scan completed, so the blocked count is an "
        "exhaustive total; false when the count is an observed lower bound"
    ),
    "canonical_pages": (
        "valid canonical Markdown pages outside inbox, controls and catalog records"
    ),
    "catalog_records": (
        "valid concepts with a source- id, following the source catalog template"
    ),
    "folders": (
        "directories below the knowledge path containing a counted page or catalog record; "
        "not a semantic concept count"
    ),
    "duration_estimate": (
        "historical min-max of retained successful samples with the same scope and input count; "
        "unknown below five comparable samples; unavailable if the history is unreadable or "
        "inbox counts are incomplete"
    ),
}


@dataclass(frozen=True)
class KnowledgeStatus:
    """Privacy-safe local counts; no contents, paths, IDs or raw reasons."""

    pending_receipts: int = 0
    raw_drops: int = 0
    blocked_inputs: int = 0
    canonical_pages: int = 0
    catalog_records: int = 0
    folders: int = 0
    inbox_complete: bool = True
    inbox_reason: str = ""
    knowledge_complete: bool = True
    knowledge_reason: str = ""
    pending_receipts_exact: bool = True
    raw_drops_exact: bool = True
    blocked_inputs_exact: bool = True

    def manifest(self) -> dict[str, object]:
        return {
            "pending_receipts": self.pending_receipts,
            "raw_drops": self.raw_drops,
            "blocked_inputs": self.blocked_inputs,
            "canonical_pages": self.canonical_pages,
            "catalog_records": self.catalog_records,
            "folders": self.folders,
            "inbox_complete": self.inbox_complete,
            "inbox_reason": self.inbox_reason,
            "knowledge_complete": self.knowledge_complete,
            "knowledge_reason": self.knowledge_reason,
            "pending_receipts_exact": self.pending_receipts_exact,
            "raw_drops_exact": self.raw_drops_exact,
            "blocked_inputs_exact": self.blocked_inputs_exact,
        }


def _unscanned_status(reason: str) -> KnowledgeStatus:
    """Return the report for a project the report could not scan at all.

    Nothing was enumerated, so no count is an exact total: the pending
    counts and the blocked count are unverified lower bounds of zero.
    """
    return KnowledgeStatus(
        inbox_complete=False,
        inbox_reason=reason,
        knowledge_complete=False,
        knowledge_reason=reason,
        pending_receipts_exact=False,
        raw_drops_exact=False,
        blocked_inputs_exact=False,
    )


def knowledge_status(
    root: Path,
    config: Config | None = None,
) -> KnowledgeStatus:
    """Return local inbox and knowledge counts without writing or launching."""
    if not _secure_io_supported():
        return _unscanned_status("secure filesystem traversal is unsupported")
    try:
        if config is None:
            config = load_config(root)
        else:
            config = check_config(root, config)
    except (ProjectBrainError, OSError):
        return _unscanned_status("project configuration is unavailable")
    root_fd, root_reason = _open_root(root)
    if root_fd is None:
        return _unscanned_status(
            "repository root is missing"
            if root_reason == "missing"
            else "repository root is unavailable"
        )
    try:
        knowledge_parts = Path(config.knowledge_path).parts
        (
            pending_receipts,
            raw_drops,
            blocked_inputs,
            inbox_complete,
            inbox_reason,
            counts_exact,
            blocked_exact,
        ) = _inbox_counts(root, root_fd, config)
        pages, catalog, folders, knowledge_complete = _knowledge_counts(
            root_fd, knowledge_parts
        )
    finally:
        try:
            os.close(root_fd)
        except OSError:
            pass
    knowledge_reason = (
        "" if knowledge_complete else "knowledge scan incomplete or unavailable"
    )
    return KnowledgeStatus(
        pending_receipts=pending_receipts,
        raw_drops=raw_drops,
        blocked_inputs=blocked_inputs,
        canonical_pages=pages,
        catalog_records=catalog,
        folders=folders,
        inbox_complete=inbox_complete,
        inbox_reason=inbox_reason,
        knowledge_complete=knowledge_complete,
        knowledge_reason=knowledge_reason,
        pending_receipts_exact=counts_exact,
        raw_drops_exact=counts_exact,
        blocked_inputs_exact=blocked_exact,
    )


def status_report(
    root: Path,
    config: Config | None = None,
) -> dict[str, object]:
    """Return the knowledge-first local report used by CLI and wizard output."""
    counts = knowledge_status(root, config)
    return {
        "pending_receipts": counts.pending_receipts,
        "raw_drops": counts.raw_drops,
        "blocked_inputs": counts.blocked_inputs,
        "canonical_pages": counts.canonical_pages,
        "catalog_records": counts.catalog_records,
        "folders": counts.folders,
        "inbox_complete": counts.inbox_complete,
        "inbox_reason": counts.inbox_reason,
        "knowledge_complete": counts.knowledge_complete,
        "knowledge_reason": counts.knowledge_reason,
        "pending_receipts_exact": counts.pending_receipts_exact,
        "raw_drops_exact": counts.raw_drops_exact,
        "blocked_inputs_exact": counts.blocked_inputs_exact,
        "runs": _run_report(
            root, counts.pending_receipts, basis_complete=counts.inbox_complete
        ),
        "git": _git_report(root),
    }


def _journal_completed_keys(
    root: Path, root_fd: int
) -> tuple[frozenset[tuple[str, str]], bool]:
    try:
        os.stat(PRIVATE_DIR, dir_fd=root_fd, follow_symlinks=False)
    except FileNotFoundError:
        return frozenset(), True
    except OSError:
        return frozenset(), False
    try:
        records = journal_records_readonly(root)
    except (ProjectBrainError, OSError, ValueError):
        return frozenset(), False
    completed = frozenset(
        (record.input_id, record.digest)
        for record in records
        if record.digest is not None
        and record.state in _COMPLETED_JOURNAL_STATES
    )
    return completed, True


def _journal_completed(
    item: object, completed: frozenset[tuple[str, str]]
) -> bool:
    input_id = getattr(item, "input_id", None)
    digest = getattr(item, "digest", None)
    return (
        isinstance(input_id, str)
        and isinstance(digest, str)
        and (input_id, digest) in completed
    )


def _inbox_counts(
    root: Path, root_fd: int, config: Config
) -> tuple[int, int, int, bool, str, bool, bool]:
    """Return the observed inbox counts and whether they are exact totals.

    The pending counts are exact only when the bounded scan and the journal
    lookup both completed. Otherwise they are the observed subset, not an
    exhaustive total. The blocked count is exact whenever the bounded scan
    itself completed, because the journal decides which pending inputs are
    already done, not which inbox entries are blocked.
    """
    try:
        scan = classify_inbox(root, config)
    except (ProjectBrainError, OSError, ValueError):
        return 0, 0, 0, False, "inbox scan unavailable", False, False
    completed, journal_complete = _journal_completed_keys(root, root_fd)
    pending_receipts = 0
    raw_drops = 0
    blocked = 0
    for item in scan.inputs:
        if item.status == "blocked":
            blocked += 1
        elif (
            item.kind == "receipt"
            and item.status == "pending"
            and not _journal_completed(item, completed)
        ):
            pending_receipts += 1
        elif (
            item.kind == "raw"
            and item.status == "pending"
            and not _journal_completed(item, completed)
        ):
            raw_drops += 1
    reasons: list[str] = []
    if not scan.complete:
        reasons.append(scan.reason or "inbox scan incomplete")
    if not journal_complete:
        reasons.append("inbox journal is unavailable")
    # The scan and the journal lookup decide both pending flags: without them
    # the observed counts are a subset, not a total.
    complete = scan.complete and journal_complete
    return (
        pending_receipts,
        raw_drops,
        blocked,
        complete,
        "; ".join(reasons),
        complete,
        scan.complete,
    )


def _record_manifest(record: object) -> dict[str, object] | None:
    manifest = getattr(record, "manifest", None)
    if not callable(manifest):
        return None
    return manifest()


def _curation_lock_present(root: Path) -> bool:
    try:
        os.lstat(root / CURATION_LOCK_NAME)
    except OSError:
        return False
    return True


def _run_report(
    root: Path, pending_receipts: int, *, basis_complete: bool = True
) -> dict[str, object]:
    history = read_run_history(root)
    if basis_complete:
        estimate = duration_estimate(
            history, scope="inbox", input_count=pending_receipts
        )
        estimate_payload: dict[str, object] = {
            "status": estimate.status,
            "samples": estimate.samples,
            "scope": "inbox",
            "input_count": pending_receipts,
            "input_count_exact": True,
        }
        if estimate.historical:
            estimate_payload["min_ms"] = estimate.min_ms
            estimate_payload["max_ms"] = estimate.max_ms
    else:
        estimate_payload = {
            "status": "unavailable",
            "samples": 0,
            "scope": "inbox",
            "input_count": pending_receipts,
            "input_count_exact": False,
            "reason": "inbox counts incomplete",
        }
    if not history.available:
        state = "unavailable"
    elif history.latest_attempt is None:
        state = "no-runs"
    else:
        state = history.latest_attempt.outcome
    return {
        "available": history.available,
        "reason": history.reason,
        "state": state,
        "latest_attempt": _record_manifest(history.latest_attempt),
        "latest_success": _record_manifest(history.latest_success),
        "latest_partial": _record_manifest(history.latest_partial),
        "outcome_counts": {
            name: int(history.outcome_counts.get(name, 0))
            for name in OUTCOMES
        },
        "lock_present": history.lock_present,
        "curation_lock_present": _curation_lock_present(root),
        "worker_liveness": "unknown",
        "estimate": estimate_payload,
    }


def _git_environment() -> dict[str, str]:
    """Return the environment for the Git diagnostics of the report.

    The shared environment of :func:`projectbrain.errors.git_environment`
    is the base: the ambient configuration injection and the variables that
    redirect Git at another repository, index or object store are removed,
    and the process environment is not changed. Global and system
    configuration are isolated further, so a global configuration that
    names an fsmonitor hook is never read at all.
    """
    environment = git_environment()
    environment.update(
        {
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_SYSTEM": os.devnull,
            "GIT_ATTR_NOSYSTEM": "1",
            "GIT_PAGER": "cat",
        }
    )
    return environment


def _terminate_git(process: subprocess.Popen[bytes]) -> None:
    # Check returncode instead of poll() so an exited leader stays unreaped
    # until the whole process group is signalled. Reaping first would skip
    # descendants that still hold the pipe and risk signalling a reused PID.
    if process.returncode is None:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except OSError:
            try:
                process.kill()
            except OSError:
                pass
    try:
        process.wait(timeout=2)
    except (subprocess.TimeoutExpired, OSError):
        pass


def _git_read(
    root: Path, args: list[str]
) -> tuple[int, str] | None:
    try:
        process = subprocess.Popen(
            ["git", *_GIT_SAFE_CONFIG, *args],
            cwd=str(root),
            env=_git_environment(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            start_new_session=True,
        )
    except (FileNotFoundError, OSError):
        return None
    chunks: list[bytes] = []
    total = 0
    deadline = time.monotonic() + _GIT_TIMEOUT_SECONDS
    timed_out = False
    oversized = False
    try:
        assert process.stdout is not None
        stream = process.stdout.fileno()
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                break
            try:
                ready, _, _ = select.select([stream], [], [], remaining)
            except (OSError, ValueError):
                return None
            if not ready:
                continue
            try:
                chunk = os.read(
                    stream, min(65536, _GIT_MAX_OUTPUT_BYTES + 1 - total)
                )
            except OSError:
                return None
            if not chunk:
                break
            total += len(chunk)
            if total > _GIT_MAX_OUTPUT_BYTES:
                oversized = True
                break
            chunks.append(chunk)
        if timed_out or oversized:
            _terminate_git(process)
            return None
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            _terminate_git(process)
            return None
        try:
            returncode = process.wait(timeout=remaining)
        except subprocess.TimeoutExpired:
            _terminate_git(process)
            return None
    finally:
        try:
            if process.stdout is not None:
                process.stdout.close()
        except OSError:
            pass
        if process.returncode is None:
            _terminate_git(process)
    text = b"".join(chunks).decode("utf-8", "replace").rstrip("\n")
    return returncode, text


def _git_report(root: Path) -> dict[str, object]:
    status_result = _git_read(root, ["status", "--porcelain"])
    if status_result is None or status_result[0]:
        return {"available": False, "reason": "git diagnostics unavailable"}
    dirty = bool(status_result[1])
    changed_files = len(status_result[1].splitlines())
    head_result = _git_read(root, ["rev-parse", "--verify", "HEAD"])
    head = ""
    if head_result is not None and head_result[0] == 0:
        head = head_result[1]
    upstream_result = _git_read(
        root, ["rev-parse", "--verify", "--quiet", "@{upstream}"]
    )
    upstream_code = 1
    if upstream_result is not None:
        upstream_code = upstream_result[0]
    # The upstream is resolved without asking Git for its name: the report
    # says whether a tracking ref exists, not which one.
    payload: dict[str, object] = {
        "available": True,
        "dirty": dirty,
        "changed_files": changed_files,
        "head": head or None,
        "has_upstream": upstream_code == 0,
        "remote": "unknown (not checked; local refs only)",
        "freshness": "unknown",
    }
    if upstream_code == 0:
        counts_result = _git_read(
            root,
            ["rev-list", "--left-right", "--count", "HEAD...@{upstream}"],
        )
        if counts_result is not None and counts_result[0] == 0:
            parts = counts_result[1].split()
            try:
                ahead, behind = map(int, parts)
            except ValueError:
                pass
            else:
                payload["ahead"] = ahead
                payload["behind"] = behind
                payload["freshness"] = (
                    "behind local tracking ref"
                    if behind
                    else "current against local tracking ref"
                )
    return payload


def _detect_secure_io() -> bool:
    if not all(hasattr(os, name) for name in _DIR_FLAGS):
        return False
    return (
        os.open in os.supports_dir_fd
        and os.stat in os.supports_dir_fd
        and os.scandir in os.supports_fd
    )


_SECURE_IO_SUPPORTED = _detect_secure_io()


def _secure_io_supported() -> bool:
    return _SECURE_IO_SUPPORTED


def _directory_flags() -> int:
    return os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def _file_flags() -> int:
    return os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC


def _open_root(root: Path) -> tuple[int | None, str]:
    try:
        absolute = Path(os.path.abspath(os.fspath(root)))
    except (OSError, TypeError):
        return None, "unavailable"
    if not absolute.is_absolute() or absolute.anchor != "/":
        return None, "unavailable"
    fd: int | None = None
    try:
        fd = os.open("/", _directory_flags())
        for part in absolute.parts[1:]:
            if part in {"", "."}:
                continue
            child, _info, reason = _open_dir_child(fd, part)
            if child is None:
                os.close(fd)
                return None, reason
            os.close(fd)
            fd = child
        return fd, ""
    except OSError:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        return None, "unavailable"


def _open_dir_child(
    parent_fd: int, name: str
) -> tuple[int | None, os.stat_result | None, str]:
    try:
        named = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None, None, "missing"
    except OSError:
        return None, None, "inaccessible"
    if stat_module.S_ISLNK(named.st_mode):
        return None, None, "symlink"
    if not stat_module.S_ISDIR(named.st_mode):
        return None, None, "not-directory"
    try:
        child = os.open(name, _directory_flags(), dir_fd=parent_fd)
    except FileNotFoundError:
        return None, None, "missing"
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return None, None, "symlink"
        if exc.errno == errno.ENOTDIR:
            return None, None, "not-directory"
        return None, None, "unavailable"
    try:
        opened = os.fstat(child)
    except OSError:
        os.close(child)
        return None, None, "changed"
    if (
        not stat_module.S_ISDIR(opened.st_mode)
        or _dir_identity(named) != _dir_identity(opened)
    ):
        os.close(child)
        return None, None, "changed"
    return child, opened, ""


def _open_relative_dir(
    root_fd: int, parts: tuple[str, ...]
) -> tuple[int | None, str]:
    try:
        current = os.dup(root_fd)
    except OSError:
        return None, "unavailable"
    for part in parts:
        child, _info, reason = _open_dir_child(current, part)
        if child is None:
            try:
                os.close(current)
            except OSError:
                pass
            return None, reason
        try:
            os.close(current)
        except OSError:
            pass
        current = child
    return current, ""


def _open_regular_entry(
    parent_fd: int, name: str
) -> tuple[int | None, os.stat_result | None, str]:
    try:
        named = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None, None, "missing"
    except OSError:
        return None, None, "inaccessible"
    if stat_module.S_ISLNK(named.st_mode):
        return None, None, "symlink"
    if not stat_module.S_ISREG(named.st_mode):
        return None, None, "not-regular"
    try:
        fd = os.open(name, _file_flags(), dir_fd=parent_fd)
    except FileNotFoundError:
        return None, None, "missing"
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return None, None, "symlink"
        if exc.errno == errno.EACCES or exc.errno == errno.EPERM:
            return None, None, "inaccessible"
        return None, None, "unavailable"
    try:
        info = os.fstat(fd)
    except OSError:
        os.close(fd)
        return None, None, "changed"
    if (
        not stat_module.S_ISREG(info.st_mode)
        or _file_identity(named) != _file_identity(info)
    ):
        os.close(fd)
        return None, None, "changed"
    return fd, info, ""


def _read_entry(
    parent_fd: int, name: str, max_bytes: int
) -> tuple[bytes | None, os.stat_result | None, str]:
    fd, info, reason = _open_regular_entry(parent_fd, name)
    if fd is None:
        return None, None, reason
    try:
        assert info is not None
        if info.st_size > max_bytes:
            return None, info, "oversized"
        data = _read_bounded(fd, max_bytes)
        if len(data) > max_bytes:
            return None, None, "oversized"
        try:
            after = os.fstat(fd)
        except OSError:
            return None, None, "changed"
        if _file_identity(after) != _file_identity(info):
            return None, None, "changed"
        if not _entry_matches(parent_fd, name, info):
            return None, None, "changed"
        return data, info, ""
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def _read_bounded(fd: int, max_bytes: int) -> bytes:
    chunks: list[bytes] = []
    remaining = max_bytes + 1
    while remaining > 0:
        chunk = os.read(fd, remaining)
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _bounded_names(
    dir_fd: int, state: dict[str, object], limit: int
) -> list[str]:
    names: list[str] = []
    iterator = None
    try:
        iterator = os.scandir(dir_fd)
        for entry in iterator:
            state["visited"] = int(state["visited"]) + 1
            if int(state["visited"]) > limit:
                state["complete"] = False
                state["stop"] = True
                break
            names.append(entry.name)
    except OSError:
        state["complete"] = False
        state["stop"] = True
        names = []
    finally:
        if iterator is not None:
            try:
                iterator.close()
            except OSError:
                pass
    names.sort()
    return names


def _dir_identity(info: os.stat_result) -> tuple[int, int, int]:
    return (info.st_dev, info.st_ino, info.st_mode)


def _file_identity(info: os.stat_result) -> tuple[int, int, int, int, int]:
    return (
        info.st_dev,
        info.st_ino,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def _entry_matches(
    parent_fd: int, name: str, info: os.stat_result
) -> bool:
    try:
        current = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except OSError:
        return False
    if stat_module.S_ISDIR(info.st_mode):
        return stat_module.S_ISDIR(current.st_mode) and (
            _dir_identity(current) == _dir_identity(info)
        )
    return stat_module.S_ISREG(current.st_mode) and (
        _file_identity(current) == _file_identity(info)
    )


def _walk_knowledge(
    dir_fd: int,
    prefix: tuple[str, ...],
    depth: int,
    state: dict[str, object],
) -> None:
    if state["stop"]:
        return
    names = _bounded_names(dir_fd, state, MAX_FILES)
    for name in names:
        if state["stop"]:
            return
        if not prefix and name == "inbox":
            continue
        if _excluded_name(name):
            continue
        try:
            named = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        except OSError:
            state["complete"] = False
            continue
        if stat_module.S_ISLNK(named.st_mode):
            state["complete"] = False
            continue
        try:
            if stat_module.S_ISDIR(named.st_mode):
                if depth >= MAX_DEPTH:
                    state["complete"] = False
                    continue
                before = _knowledge_snapshot(state)
                child, info, _reason = _open_dir_child(dir_fd, name)
                if child is None:
                    state["complete"] = False
                    continue
                try:
                    _walk_knowledge(
                        child, (*prefix, name), depth + 1, state
                    )
                finally:
                    try:
                        os.close(child)
                    except OSError:
                        pass
                if info is None or not _entry_matches(dir_fd, name, info):
                    _knowledge_restore(state, before)
                    state["complete"] = False
                    state["stop"] = True
                    return
            elif stat_module.S_ISREG(named.st_mode):
                if Path(name).suffix.lower() != ".md":
                    continue
                relative = "/".join((*prefix, name))
                if relative in _CONTROLS:
                    continue
                _count_knowledge_file(dir_fd, name, prefix, state)
            else:
                state["complete"] = False
        except OSError:
            state["complete"] = False
            continue


def _knowledge_snapshot(
    state: dict[str, object]
) -> tuple[int, int, set[tuple[str, ...]]]:
    folders = state["folders"]
    assert isinstance(folders, set)
    return int(state["pages"]), int(state["catalog"]), set(folders)


def _knowledge_restore(
    state: dict[str, object],
    snapshot: tuple[int, int, set[tuple[str, ...]]],
) -> None:
    state["pages"], state["catalog"], folders = snapshot
    state["folders"] = set(folders)


def _count_knowledge_file(
    parent_fd: int,
    name: str,
    prefix: tuple[str, ...],
    state: dict[str, object],
) -> None:
    data, _info, _reason = _read_entry(parent_fd, name, MAX_TEXT)
    if data is None:
        state["complete"] = False
        return
    try:
        text = data.decode("utf-8")
    except UnicodeError:
        state["complete"] = False
        return
    try:
        meta = metadata(text)
    except ProjectBrainError:
        return
    for key in ("id", "title", "type", "status"):
        if key not in meta:
            return
    if not _SLUG.fullmatch(meta["id"]):
        return
    if meta["type"] not in TYPES or meta["status"] not in STATUSES:
        return
    if meta["type"] == "concept" and meta["id"].startswith("source-"):
        state["catalog"] = int(state["catalog"]) + 1
    else:
        state["pages"] = int(state["pages"]) + 1
    if prefix:
        folders = state["folders"]
        assert isinstance(folders, set)
        folders.add(prefix)


def _knowledge_counts(
    root_fd: int, knowledge_parts: tuple[str, ...]
) -> tuple[int, int, int, bool]:
    dir_fd, reason = _open_relative_dir(root_fd, knowledge_parts)
    if dir_fd is None:
        return 0, 0, 0, reason == "missing"
    state: dict[str, object] = {
        "pages": 0,
        "catalog": 0,
        "folders": set(),
        "visited": 0,
        "complete": True,
        "stop": False,
    }
    try:
        _walk_knowledge(dir_fd, (), 0, state)
    finally:
        try:
            os.close(dir_fd)
        except OSError:
            pass
    folders = state["folders"]
    assert isinstance(folders, set)
    return (
        int(state["pages"]),
        int(state["catalog"]),
        len(folders),
        bool(state["complete"]),
    )


def _excluded_name(name: str) -> bool:
    return (
        name.lower() in _EXCLUDED_NAMES
        or secret_name(name)
        or name.startswith(CURATION_MANIFEST_PREFIX)
    )

"""Bounded privacy-minimal per-worktree run history (PB-013).

This module is a narrow local state primitive for future status and worker
admission work. Curation records confirmed run attempts through it on a best
effort basis; it is not wired into the inbox journal or any model route, and
it makes no network, profile or model calls.

Trusted same-UID threat model
-----------------------------

Publication is enabled under a trusted same-UID threat model: cooperating
processes of the same operating-system user are trusted, and no hostile
same-UID process is assumed. The checks here are inexpensive safety checks,
not an isolation boundary. A hostile same-UID process can still rewrite
names between a check and a replacement, and this module never claims
protection against it.

Storage
-------

State lives under the repository Git directory, in ``projectbrain/`` resolved
through Git for the current worktree. A linked worktree has its own Git
directory, so it has its own history file; the main worktree and every linked
worktree do not share run records. The Git lookup runs with a copy of the
ambient environment from which the variables that redirect Git at another
repository, index or object store and the variables that inject Git
configuration are removed, so it always resolves the repository that
contains the worktree and no process-global environment is changed. The
directory chain is walked descriptor-relative from the filesystem root with ``O_DIRECTORY|O_NOFOLLOW|O_CLOEXEC`` and identity
checks, and the state directory and entries are opened relative to that
descriptor without following symlinks.

The state directory is created with mode ``0700`` and the JSON file and lock
file with mode ``0600``. A newly created directory or file is corrected with
a descriptor-relative or new-descriptor chmod/fchmod, so a restrictive umask
cannot make this module's own new entries unusable; an existing state
directory, lock file or history file is never chmodded, widened, repaired,
removed or overwritten when it is refused. No process-global umask is
changed. A unique temporary file is created with ``O_CREAT|O_EXCL``, written,
fsynced and atomically replaced over the history file, followed by an fsync
of the state directory. The state directory is fsynced in its parent Git
directory on every publication attempt, so an earlier failed directory-entry
fsync is retried before a later publication succeeds. Only a temporary file
created by the current call is removed on failure; preexisting entries are
never unlinked.

Cooperating writers serialize with a nonblocking exclusive ``flock`` on a
persistent private lock file. If another cooperating writer already holds the
lock, publication returns a fixed content-free busy result instead of
blocking indefinitely. An existing lock file is never removed, rewritten or
treated as proof that a worker is alive. A stale lock file left by a dead
process is harmless and is not liveness evidence.

What is stored
--------------

The stored format holds the latest attempt, the latest successful attempt,
the latest partial attempt, fixed outcome totals and at most
:data:`MAX_SAMPLES` recent successful timing samples. An attempt contains
only an opaque generated run ID, a fixed outcome name, a fixed scope name,
numeric start/end/duration milliseconds, and an input count. It never stores
paths, prompts, transcript text, filenames, credentials, provider metadata
or arbitrary caller strings. Invalid values are refused instead of being
written.

Retention is global, not per scope: the retained samples are the most recent
successful samples across every scope and input count, and the oldest are
evicted first. A scope can therefore lose comparable samples to samples of
another scope, and a comparable sample count can fall below the calibration
threshold after it was previously met.

Duration estimates use successful samples with the same fixed scope and the
same input count, because those are the only stored comparability dimensions.
Fewer than :data:`MIN_COMPARABLE_SAMPLES` comparable retained successful
samples yield an explicitly ``unknown`` estimate with no numerical range. At
least that many comparable samples yield a rough local ``historical`` range
(the minimum and maximum retained comparable durations) and the comparable
sample count. A history that cannot be read yields an ``unavailable``
estimate. An unknown estimate reflects the retained comparable samples only:
it may mean that comparable runs never happened, or that they happened and
were later evicted by global retention; the file records no evidence of
which.

Reading is not proof of authenticity
-------------------------------------

A successful read is a view of local bytes under the trusted same-UID
assumption, not proof of provenance. This module cannot distinguish bytes it
wrote from bytes another same-UID actor wrote, and
:attr:`RunHistory.authentic` is therefore always false. It is a
constant-false property rather than a field, so it cannot be constructed
true, assigned, or replaced. A reader must not treat a readable history as an
authenticated record of runs.

Failure
-------

Malformed, oversized, non-private, symlinked or changed state fails closed:
readers report an unavailable history with a fixed content-free reason and
no partial records. Publication refuses malformed or unsafe existing state
without replacing it. The journal under ``.projectbrain-private/`` and every
repository file are outside this module's storage and are never read,
changed or deleted.

A read that races with a concurrent cooperating writer can report a
transient unavailable result with a fixed content-free reason, because reads
do not wait on the writer lock and fail closed when storage changes during
the read. Callers may retry such a read.
"""

from __future__ import annotations

import errno
import fcntl
import json
import os
import re
import secrets
import stat as stat_module
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from .errors import git_environment

__all__ = [
    "HISTORY_VERSION",
    "MAX_HISTORY_BYTES",
    "MAX_SAMPLES",
    "MIN_COMPARABLE_SAMPLES",
    "OUTCOMES",
    "SCOPES",
    "DurationEstimate",
    "RunHistory",
    "RunRecord",
    "RunRecordResult",
    "RunSample",
    "duration_estimate",
    "read_run_history",
    "record_run",
]

HISTORY_VERSION = 1
MAX_HISTORY_BYTES = 64 * 1024
MAX_SAMPLES = 50
MIN_COMPARABLE_SAMPLES = 5
OUTCOMES = ("success", "partial", "failure", "cancelled")
SCOPES = ("initial", "inbox", "changes", "lint", "full")

_STATE_DIRECTORY = "projectbrain"
_HISTORY_NAME = "run-history.json"
_LOCK_NAME = "run-history.lock"
_MAX_COUNT = 1_000_000_000
_MAX_TIMESTAMP_MS = 253_402_300_799_999
_RUN_ID = re.compile(r"run-[0-9a-f]{32}")
_PRIVATE_MODE_MASK = 0o077
_DIR_FLAGS = ("O_DIRECTORY", "O_NOFOLLOW", "O_NONBLOCK", "O_CLOEXEC")
_GIT_TIMEOUT_SECONDS = 15.0

_RECORD_KEYS = frozenset({
    "run_id",
    "outcome",
    "scope",
    "started_at_ms",
    "ended_at_ms",
    "duration_ms",
    "input_count",
})
_SAMPLE_KEYS = frozenset({"scope", "input_count", "duration_ms"})
_HISTORY_KEYS = frozenset({
    "version",
    "latest_attempt",
    "latest_success",
    "latest_partial",
    "outcome_counts",
    "samples",
})


@dataclass(frozen=True)
class RunRecord:
    """One privacy-minimal run attempt."""

    run_id: str
    outcome: str
    scope: str
    started_at_ms: int
    ended_at_ms: int
    duration_ms: int
    input_count: int

    def manifest(self) -> dict[str, object]:
        return {
            "run_id": self.run_id,
            "outcome": self.outcome,
            "scope": self.scope,
            "started_at_ms": self.started_at_ms,
            "ended_at_ms": self.ended_at_ms,
            "duration_ms": self.duration_ms,
            "input_count": self.input_count,
        }


@dataclass(frozen=True)
class RunSample:
    """One retained successful duration sample."""

    scope: str
    input_count: int
    duration_ms: int

    def manifest(self) -> dict[str, object]:
        return {
            "scope": self.scope,
            "input_count": self.input_count,
            "duration_ms": self.duration_ms,
        }


@dataclass(frozen=True)
class DurationEstimate:
    """A rough local duration estimate or an explicit unknown.

    ``status`` is ``"unknown"`` when the retained comparable samples are
    too few to say anything, ``"historical"`` when at least
    :data:`MIN_COMPARABLE_SAMPLES` comparable retained successful samples
    provide a rough historical range, and ``"unavailable"`` when the history
    could not be read. The range is local history under the trusted same-UID
    model, not an authenticated record and not a deadline.
    """

    status: str
    samples: int
    min_ms: int | None = None
    max_ms: int | None = None

    @property
    def unknown(self) -> bool:
        """True when no duration range is available."""
        return self.status in ("unknown", "unavailable")

    @property
    def unavailable(self) -> bool:
        """True when the history could not be read."""
        return self.status == "unavailable"

    @property
    def historical(self) -> bool:
        """True when a rough historical range is available."""
        return self.status == "historical"

    def manifest(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "status": self.status,
            "samples": self.samples,
        }
        if self.status == "historical":
            payload["min_ms"] = self.min_ms
            payload["max_ms"] = self.max_ms
        return payload


@dataclass(frozen=True)
class RunHistory:
    """Read-only view of available per-worktree run history.

    ``lock_present`` reports only that the lock entry exists. It is not
    liveness evidence and never means a worker is active.

    ``authentic`` is a constant-false property, not a field. Under the
    trusted same-UID threat model this module writes state, but it still
    cannot prove who wrote the bytes it read, so no caller can construct an
    authentic history and a readable history is not authenticated evidence.
    """

    available: bool = True
    reason: str = ""
    latest_attempt: RunRecord | None = None
    latest_success: RunRecord | None = None
    latest_partial: RunRecord | None = None
    outcome_counts: dict[str, int] = field(
        default_factory=lambda: {name: 0 for name in OUTCOMES}
    )
    samples: tuple[RunSample, ...] = ()
    lock_present: bool = False

    @property
    def authentic(self) -> bool:
        """Always false: a read never proves who wrote the bytes."""
        return False

    def manifest(self) -> dict[str, object]:
        return {
            "available": self.available,
            "reason": self.reason,
            "latest_attempt": (
                self.latest_attempt.manifest()
                if self.latest_attempt is not None else None
            ),
            "latest_success": (
                self.latest_success.manifest()
                if self.latest_success is not None else None
            ),
            "latest_partial": (
                self.latest_partial.manifest()
                if self.latest_partial is not None else None
            ),
            "outcome_counts": {
                name: int(self.outcome_counts.get(name, 0))
                for name in OUTCOMES
            },
            "samples": [sample.manifest() for sample in self.samples],
            "lock_present": self.lock_present,
            "authentic": self.authentic,
        }


@dataclass(frozen=True)
class RunRecordResult:
    """Result of appending one run attempt, with no content or paths."""

    ok: bool
    reason: str = ""
    record: RunRecord | None = None
    changed: bool = False

    @property
    def blocked(self) -> bool:
        return not self.ok

    def manifest(self) -> dict[str, object]:
        return {
            "ok": self.ok,
            "reason": self.reason,
            "changed": self.changed,
            "record": self.record.manifest() if self.record is not None else None,
        }


@dataclass(frozen=True)
class _State:
    """The parsed content of one history file."""

    latest_attempt: RunRecord | None
    latest_success: RunRecord | None
    latest_partial: RunRecord | None
    outcome_counts: dict[str, int]
    samples: tuple[RunSample, ...]


def _detect_secure_io() -> bool:
    if not all(hasattr(os, name) for name in _DIR_FLAGS):
        return False
    return (
        os.open in os.supports_dir_fd
        and os.stat in os.supports_dir_fd
    )


_SECURE_IO_SUPPORTED = _detect_secure_io()


def _secure_io_supported() -> bool:
    return _SECURE_IO_SUPPORTED


def _directory_flags() -> int:
    return os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def _file_flags() -> int:
    return os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC


def read_run_history(root: Path) -> RunHistory:
    """Read per-worktree run history without creating or changing storage.

    A missing state directory or history file is an available empty history.
    Malformed, oversized, non-private, symlinked or raced state fails closed
    as unavailable, with a fixed reason and no partial records. Reads do not
    wait on the writer lock, so a read racing with a concurrent writer can
    report a transient unavailable result that a caller may retry.

    A successful read is inspection of local bytes, not proof of
    provenance: :attr:`RunHistory.authentic` stays false.
    """
    if not _secure_io_supported():
        return _unavailable("secure directory traversal unsupported on this platform")
    gitdir = _resolve_gitdir(root)
    if isinstance(gitdir, str):
        return _unavailable(gitdir)
    gitdir_fd, reason = _open_absolute_directory(gitdir)
    if gitdir_fd is None:
        return _unavailable(reason)
    try:
        state_fd, reason = _open_state_directory(gitdir_fd)
        if state_fd is None:
            if reason == "missing":
                return RunHistory()
            return _unavailable(reason)
        try:
            ok, reason = _verify_state_directory(gitdir_fd, state_fd)
            if not ok:
                return _unavailable(reason)
            lock_present, reason = _lock_presence(state_fd)
            if reason:
                return _unavailable(reason)
            data, reason = _read_history_file(state_fd)
            if reason:
                return _unavailable(reason)
            if data is None:
                return RunHistory(lock_present=lock_present)
            state, reason = _parse_history(data)
            if state is None:
                return _unavailable(reason)
            ok, reason = _verify_state_directory(gitdir_fd, state_fd)
            if not ok:
                return _unavailable(reason)
            return RunHistory(
                latest_attempt=state.latest_attempt,
                latest_success=state.latest_success,
                latest_partial=state.latest_partial,
                outcome_counts=dict(state.outcome_counts),
                samples=state.samples,
                lock_present=lock_present,
            )
        finally:
            try:
                os.close(state_fd)
            except OSError:
                pass
    finally:
        try:
            os.close(gitdir_fd)
        except OSError:
            pass


def record_run(
    root: Path,
    *,
    outcome: str,
    scope: str,
    started_at_ms: int,
    ended_at_ms: int,
    input_count: int,
) -> RunRecordResult:
    """Atomically append one privacy-minimal run attempt.

    Inputs are validated before any filesystem access. The attempt is stored
    under the private Git-resolved worktree state directory, using a
    nonblocking cooperative ``flock`` lock and an fsynced temporary file
    followed by an atomic replacement and directory fsync. If another
    cooperating writer holds the lock, publication returns a fixed
    content-free busy result without blocking. Existing malformed,
    non-private, symlinked or otherwise unsafe state fails closed and is left
    untouched.

    The result carries only fixed content-free reasons, no path and no caller
    string. Under the trusted same-UID threat model cooperating writers are
    safe; this is not protection against a hostile same-UID process.
    """
    reason = _validate_inputs(
        outcome, scope, started_at_ms, ended_at_ms, input_count
    )
    if reason:
        return RunRecordResult(False, reason=reason)
    if not _valid_root(root):
        return RunRecordResult(False, reason="repository root is invalid")
    if not _secure_io_supported():
        return RunRecordResult(
            False,
            reason="secure directory traversal unsupported on this platform",
        )
    gitdir = _resolve_gitdir(root)
    if isinstance(gitdir, str):
        return RunRecordResult(False, reason=gitdir)
    gitdir_fd, reason = _open_absolute_directory(gitdir)
    if gitdir_fd is None:
        return RunRecordResult(False, reason=reason)
    state_fd: int | None = None
    lock_fd: int | None = None
    try:
        reason = _preflight_existing_state(gitdir_fd)
        if reason:
            return RunRecordResult(False, reason=reason)
        state_fd, reason = _ensure_state_directory(gitdir_fd)
        if state_fd is None:
            return RunRecordResult(False, reason=reason)
        lock_fd, reason = _acquire_lock(state_fd)
        if lock_fd is None:
            return RunRecordResult(False, reason=reason)
        ok, reason = _verify_state_directory(gitdir_fd, state_fd)
        if not ok:
            return RunRecordResult(False, reason=reason)
        data, reason = _read_history_file(state_fd)
        if reason:
            return RunRecordResult(False, reason=reason)
        if data is None:
            previous = _empty_state()
        else:
            previous, reason = _parse_history(data)
            if previous is None:
                return RunRecordResult(False, reason=reason)
        record = RunRecord(
            "run-" + secrets.token_hex(16),
            outcome,
            scope,
            started_at_ms,
            ended_at_ms,
            ended_at_ms - started_at_ms,
            input_count,
        )
        updated, reason = _append_record(previous, record)
        if updated is None:
            return RunRecordResult(False, reason=reason)
        payload = _serialize_history(updated)
        if len(payload) > MAX_HISTORY_BYTES:
            return RunRecordResult(False, reason="run history is too large")
        ok, reason = _verify_state_directory(gitdir_fd, state_fd)
        if not ok:
            return RunRecordResult(False, reason=reason)
        reason, changed = _write_history_atomic(
            gitdir_fd, state_fd, payload
        )
        if reason:
            return RunRecordResult(False, reason=reason, changed=changed)
        return RunRecordResult(True, record=record, changed=True)
    finally:
        if lock_fd is not None:
            _release_lock(lock_fd)
        if state_fd is not None:
            try:
                os.close(state_fd)
            except OSError:
                pass
        try:
            os.close(gitdir_fd)
        except OSError:
            pass


def duration_estimate(
    history: RunHistory,
    *,
    scope: str,
    input_count: int,
) -> DurationEstimate:
    """Return a rough historical range or an explicit unknown.

    Comparability is exact equality of the fixed scope and numeric input
    count. Fewer than :data:`MIN_COMPARABLE_SAMPLES` comparable retained
    successful samples yield an ``unknown`` estimate with no numerical range.
    At least that many comparable samples yield a rough local ``historical``
    range from the retained minimum and maximum durations plus the sample
    count. A history that cannot be read yields ``unavailable``.

    Retention is global, so comparable samples can be evicted by samples of
    another scope; an unknown estimate does not distinguish that from
    comparable runs never having happened.
    """
    if not history.available:
        return DurationEstimate("unavailable", 0)
    if scope not in SCOPES or not _valid_count(input_count):
        return DurationEstimate("unknown", 0)
    durations = [
        sample.duration_ms
        for sample in history.samples
        if sample.scope == scope and sample.input_count == input_count
    ]
    comparable = len(durations)
    if comparable < MIN_COMPARABLE_SAMPLES:
        return DurationEstimate("unknown", comparable)
    return DurationEstimate(
        "historical", comparable, min(durations), max(durations)
    )


def _empty_state() -> _State:
    return _State(
        None,
        None,
        None,
        {name: 0 for name in OUTCOMES},
        (),
    )


def _append_record(
    previous: _State, record: RunRecord
) -> tuple[_State | None, str]:
    counts = {name: int(previous.outcome_counts.get(name, 0)) for name in OUTCOMES}
    if counts[record.outcome] >= _MAX_COUNT:
        return None, "run history count limit reached"
    counts[record.outcome] += 1
    latest_success = previous.latest_success
    latest_partial = previous.latest_partial
    samples = list(previous.samples)
    if record.outcome == "success":
        latest_success = record
        samples.append(
            RunSample(record.scope, record.input_count, record.duration_ms)
        )
        if len(samples) > MAX_SAMPLES:
            samples = samples[-MAX_SAMPLES:]
    elif record.outcome == "partial":
        latest_partial = record
    return (
        _State(
            record,
            latest_success,
            latest_partial,
            counts,
            tuple(samples),
        ),
        "",
    )


def _serialize_history(state: _State) -> bytes:
    payload = {
        "version": HISTORY_VERSION,
        "latest_attempt": (
            state.latest_attempt.manifest()
            if state.latest_attempt is not None else None
        ),
        "latest_success": (
            state.latest_success.manifest()
            if state.latest_success is not None else None
        ),
        "latest_partial": (
            state.latest_partial.manifest()
            if state.latest_partial is not None else None
        ),
        "outcome_counts": {
            name: int(state.outcome_counts.get(name, 0))
            for name in OUTCOMES
        },
        "samples": [sample.manifest() for sample in state.samples],
    }
    encoded = json.dumps(
        payload, ensure_ascii=True, sort_keys=True, separators=(",", ":")
    )
    return (encoded + "\n").encode("utf-8")


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError(errno.EIO, "short write")
        view = view[written:]


def _write_history_atomic(
    gitdir_fd: int, state_fd: int, payload: bytes
) -> tuple[str, bool]:
    temp_name = f".run-history-{os.getpid()}-{secrets.token_hex(8)}.tmp"
    created = False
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
                dir_fd=state_fd,
            )
        except OSError:
            return "run history update failed", False
        created = True
        try:
            try:
                os.fchmod(fd, 0o600)
                _write_all(fd, payload)
                os.fsync(fd)
            except OSError:
                return "run history update failed", False
        finally:
            try:
                os.close(fd)
            except OSError:
                pass
        ok, reason = _verify_state_directory(gitdir_fd, state_fd)
        if not ok:
            return reason, False
        try:
            os.replace(
                temp_name,
                _HISTORY_NAME,
                src_dir_fd=state_fd,
                dst_dir_fd=state_fd,
            )
            created = False
        except OSError:
            return "run history update failed", False
        try:
            os.fsync(state_fd)
        except OSError:
            return "run history update failed", True
        return "", True
    finally:
        if created:
            try:
                os.unlink(temp_name, dir_fd=state_fd)
            except OSError:
                pass


def _preflight_existing_state(gitdir_fd: int) -> str:
    """Validate existing storage before creating a lock or directory."""
    state_fd, reason = _open_state_directory(gitdir_fd)
    if state_fd is None:
        if reason == "missing":
            return ""
        return reason
    try:
        ok, reason = _verify_state_directory(gitdir_fd, state_fd)
        if not ok:
            return reason
        _present, reason = _lock_presence(state_fd)
        if reason:
            return reason
        data, reason = _read_history_file(state_fd)
        if reason:
            return reason
        if data is not None:
            parsed, reason = _parse_history(data)
            if parsed is None:
                return reason
        ok, reason = _verify_state_directory(gitdir_fd, state_fd)
        if not ok:
            return reason
        return ""
    finally:
        try:
            os.close(state_fd)
        except OSError:
            pass


def _ensure_state_directory(gitdir_fd: int) -> tuple[int | None, str]:
    try:
        os.stat(_STATE_DIRECTORY, dir_fd=gitdir_fd, follow_symlinks=False)
    except FileNotFoundError:
        try:
            os.mkdir(_STATE_DIRECTORY, 0o700, dir_fd=gitdir_fd)
        except FileExistsError:
            pass
        except OSError:
            return None, "run history directory is inaccessible"
        else:
            try:
                os.chmod(
                    _STATE_DIRECTORY,
                    0o700,
                    dir_fd=gitdir_fd,
                    follow_symlinks=False,
                )
            except OSError:
                return None, "run history directory is not private"
    except OSError:
        return None, "run history directory is inaccessible"
    try:
        os.fsync(gitdir_fd)
    except OSError:
        return None, "run history directory is unavailable"
    state_fd, reason = _open_state_directory(gitdir_fd)
    if state_fd is None and reason == "missing":
        return None, "run history directory is unavailable"
    return state_fd, reason


def _open_lock_entry(state_fd: int) -> tuple[int | None, bool, str]:
    flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    try:
        fd = os.open(_LOCK_NAME, flags, dir_fd=state_fd)
        return fd, False, ""
    except FileNotFoundError:
        pass
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return None, False, "run history lock is a symlink"
        return None, False, "run history lock is unavailable"
    try:
        fd = os.open(
            _LOCK_NAME,
            flags | os.O_CREAT | os.O_EXCL,
            0o600,
            dir_fd=state_fd,
        )
        return fd, True, ""
    except FileExistsError:
        try:
            fd = os.open(_LOCK_NAME, flags, dir_fd=state_fd)
            return fd, False, ""
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                return None, False, "run history lock is a symlink"
            return None, False, "run history lock is unavailable"
    except OSError:
        return None, False, "run history lock is unavailable"


def _verify_lock_entry(state_fd: int, fd: int) -> str:
    try:
        opened = os.fstat(fd)
    except OSError:
        return "run history lock is unavailable"
    if not stat_module.S_ISREG(opened.st_mode):
        return "run history lock is not a regular file"
    if stat_module.S_IMODE(opened.st_mode) & _PRIVATE_MODE_MASK:
        return "run history lock is not private"
    try:
        named = os.stat(_LOCK_NAME, dir_fd=state_fd, follow_symlinks=False)
    except OSError:
        return "run history lock is unavailable"
    if stat_module.S_ISLNK(named.st_mode):
        return "run history lock is a symlink"
    if not stat_module.S_ISREG(named.st_mode):
        return "run history lock is not a regular file"
    if stat_module.S_IMODE(named.st_mode) & _PRIVATE_MODE_MASK:
        return "run history lock is not private"
    if (named.st_dev, named.st_ino) != (opened.st_dev, opened.st_ino):
        return "run history lock is unavailable"
    return ""


def _acquire_lock(state_fd: int) -> tuple[int | None, str]:
    fd, created, reason = _open_lock_entry(state_fd)
    if fd is None:
        return None, reason
    handed = False
    try:
        if created:
            try:
                os.fchmod(fd, 0o600)
            except OSError:
                return None, "run history lock is unavailable"
        reason = _verify_lock_entry(state_fd, fd)
        if reason:
            return None, reason
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in {
                errno.EAGAIN,
                errno.EWOULDBLOCK,
                errno.EACCES,
            }:
                return None, "run history lock is busy"
            return None, "run history lock is unavailable"
        reason = _verify_lock_entry(state_fd, fd)
        if reason:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            return None, reason
        handed = True
        return fd, ""
    finally:
        if not handed:
            try:
                os.close(fd)
            except OSError:
                pass


def _release_lock(fd: int) -> None:
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        os.close(fd)
    except OSError:
        pass


def _unavailable(reason: str) -> RunHistory:
    return RunHistory(available=False, reason=reason)


def _validate_inputs(
    outcome: object,
    scope: object,
    started_at_ms: object,
    ended_at_ms: object,
    input_count: object,
) -> str:
    if not isinstance(outcome, str) or outcome not in OUTCOMES:
        return "run outcome is not supported"
    if not isinstance(scope, str) or scope not in SCOPES:
        return "run scope is not supported"
    if not _valid_count(input_count):
        return "input count is invalid"
    if (
        not _valid_timestamp(started_at_ms)
        or not _valid_timestamp(ended_at_ms)
        or ended_at_ms < started_at_ms
    ):
        return "attempt timestamps are invalid"
    return ""


def _valid_count(value: object) -> bool:
    return (
        type(value) is int
        and 0 <= value <= _MAX_COUNT
    )


def _valid_timestamp(value: object) -> bool:
    return (
        type(value) is int
        and 0 <= value <= _MAX_TIMESTAMP_MS
    )


def _valid_root(root: object) -> bool:
    """Check that the root is a path-like value without touching storage."""
    try:
        text = os.fspath(root)
    except (TypeError, ValueError):
        return False
    return isinstance(text, str) and bool(text) and "\0" not in text


def _resolve_gitdir(root: Path) -> Path | str:
    try:
        text = os.fspath(root)
    except (TypeError, ValueError):
        return "repository root is invalid"
    if not isinstance(text, str) or not text or "\0" in text:
        return "repository root is invalid"
    try:
        candidate = Path(os.path.realpath(text))
    except (OSError, ValueError):
        return "repository root is invalid"
    if not candidate.is_dir():
        return "repository root is unavailable"
    top = _git(["rev-parse", "--show-toplevel"], candidate)
    if top is None:
        return "repository Git worktree lookup failed"
    if not top or "\n" in top:
        return "repository is not a Git worktree"
    if Path(os.path.realpath(top)) != candidate:
        return "run history requires the Git worktree root"
    gitdir = _git(["rev-parse", "--absolute-git-dir"], candidate)
    if gitdir is None:
        return "repository Git directory lookup failed"
    if not gitdir or "\n" in gitdir or "\0" in gitdir:
        return "repository Git directory is unavailable"
    try:
        resolved = Path(os.path.realpath(gitdir))
    except (OSError, ValueError):
        return "repository Git directory is unavailable"
    if not os.path.isabs(gitdir) or not resolved.is_dir():
        return "repository Git directory is unavailable"
    return resolved


def _git(args: list[str], cwd: Path) -> str | None:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            check=False,
            timeout=_GIT_TIMEOUT_SECONDS,
            env=git_environment(),
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return None
    if proc.returncode != 0:
        return ""
    text = proc.stdout.decode("utf-8", "surrogateescape")
    return text.removesuffix("\n")


def _open_absolute_directory(path: Path) -> tuple[int | None, str]:
    try:
        absolute = Path(os.path.abspath(os.fspath(path)))
    except (OSError, TypeError, ValueError):
        return None, "run history storage is unavailable"
    if not absolute.is_absolute() or absolute.anchor != "/":
        return None, "run history storage is unavailable"
    try:
        fd = os.open("/", _directory_flags())
    except OSError:
        return None, "run history storage is unavailable"
    try:
        for part in absolute.parts[1:]:
            if part in {"", "."}:
                continue
            child, _info, reason = _open_directory_child(fd, part)
            if child is None:
                try:
                    os.close(fd)
                except OSError:
                    pass
                return None, reason
            try:
                os.close(fd)
            except OSError:
                pass
            fd = child
        return fd, ""
    except OSError:
        try:
            os.close(fd)
        except OSError:
            pass
        return None, "run history storage is unavailable"


def _open_directory_child(
    parent_fd: int, name: str
) -> tuple[int | None, os.stat_result | None, str]:
    try:
        named = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None, None, "run history storage is missing"
    except OSError:
        return None, None, "run history storage is inaccessible"
    if stat_module.S_ISLNK(named.st_mode):
        return None, None, "run history storage contains a symlink"
    if not stat_module.S_ISDIR(named.st_mode):
        return None, None, "run history storage is not a directory"
    try:
        child = os.open(name, _directory_flags(), dir_fd=parent_fd)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return None, None, "run history storage contains a symlink"
        if exc.errno == errno.ENOTDIR:
            return None, None, "run history storage is not a directory"
        return None, None, "run history storage is inaccessible"
    try:
        opened = os.fstat(child)
    except OSError:
        os.close(child)
        return None, None, "run history storage changed"
    if (
        not stat_module.S_ISDIR(opened.st_mode)
        or (named.st_dev, named.st_ino) != (opened.st_dev, opened.st_ino)
    ):
        os.close(child)
        return None, None, "run history storage changed"
    return child, opened, ""


def _open_state_directory(gitdir_fd: int) -> tuple[int | None, str]:
    """Open the existing state directory without creating or changing it.

    A missing directory is reported as ``missing`` and is never created.
    """
    try:
        named = os.stat(
            _STATE_DIRECTORY, dir_fd=gitdir_fd, follow_symlinks=False
        )
    except FileNotFoundError:
        return None, "missing"
    except OSError:
        return None, "run history directory is inaccessible"
    if stat_module.S_ISLNK(named.st_mode):
        return None, "run history directory is a symlink"
    if not stat_module.S_ISDIR(named.st_mode):
        return None, "run history directory is not a directory"
    reason = _state_directory_mode_reason(named)
    if reason:
        return None, reason
    try:
        child = os.open(_STATE_DIRECTORY, _directory_flags(), dir_fd=gitdir_fd)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return None, "run history directory is a symlink"
        if exc.errno == errno.ENOTDIR:
            return None, "run history directory is not a directory"
        return None, "run history directory is inaccessible"
    try:
        opened = os.fstat(child)
    except OSError:
        os.close(child)
        return None, "run history directory changed"
    if (
        not stat_module.S_ISDIR(opened.st_mode)
        or (named.st_dev, named.st_ino) != (opened.st_dev, opened.st_ino)
    ):
        os.close(child)
        return None, "run history directory changed"
    reason = _state_directory_mode_reason(opened)
    if reason:
        os.close(child)
        return None, reason
    return child, ""


def _state_directory_mode_reason(info: os.stat_result) -> str:
    """Check that the state directory stays private.

    The directory is never widened, repaired or removed: a directory that is
    readable by group or another user is refused.
    """
    if stat_module.S_IMODE(info.st_mode) & _PRIVATE_MODE_MASK:
        return "run history directory is not private"
    return ""


def _verify_state_directory(gitdir_fd: int, state_fd: int) -> tuple[bool, str]:
    try:
        named = os.stat(
            _STATE_DIRECTORY, dir_fd=gitdir_fd, follow_symlinks=False
        )
    except OSError:
        return False, "run history directory changed"
    if stat_module.S_ISLNK(named.st_mode) or not stat_module.S_ISDIR(named.st_mode):
        return False, "run history directory changed"
    try:
        opened = os.fstat(state_fd)
    except OSError:
        return False, "run history directory changed"
    if (named.st_dev, named.st_ino) != (opened.st_dev, opened.st_ino):
        return False, "run history directory changed"
    if stat_module.S_IMODE(opened.st_mode) & _PRIVATE_MODE_MASK:
        return False, "run history directory is not private"
    return True, ""


def _lock_presence(state_fd: int) -> tuple[bool, str]:
    """Report whether a lock entry exists, without touching it.

    The presence of the entry is not liveness evidence and the entry is
    never opened, created, removed or modified.
    """
    try:
        info = os.stat(
            _LOCK_NAME, dir_fd=state_fd, follow_symlinks=False
        )
    except FileNotFoundError:
        return False, ""
    except OSError:
        return False, "run history lock is unavailable"
    if stat_module.S_ISLNK(info.st_mode):
        return False, "run history lock is a symlink"
    if not stat_module.S_ISREG(info.st_mode):
        return False, "run history lock is not a regular file"
    if stat_module.S_IMODE(info.st_mode) & _PRIVATE_MODE_MASK:
        return False, "run history lock is not private"
    return True, ""


def _file_identity(info: os.stat_result) -> tuple[int, int, int, int, int]:
    return (
        info.st_dev,
        info.st_ino,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def _read_private_file(
    parent_fd: int, name: str, max_bytes: int
) -> tuple[bytes | None, str]:
    try:
        fd = os.open(name, _file_flags(), dir_fd=parent_fd)
    except FileNotFoundError:
        return None, "missing"
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return None, "symlink"
        if exc.errno in {errno.EACCES, errno.EPERM}:
            return None, "inaccessible"
        return None, "unavailable"
    try:
        try:
            before = os.fstat(fd)
        except OSError:
            return None, "unavailable"
        if not stat_module.S_ISREG(before.st_mode):
            return None, "not-regular"
        if stat_module.S_IMODE(before.st_mode) & _PRIVATE_MODE_MASK:
            return None, "not-private"
        if before.st_size > max_bytes:
            return None, "oversized"
        try:
            data = _read_bounded(fd, max_bytes)
            after = os.fstat(fd)
        except OSError:
            return None, "unavailable"
        if len(data) > max_bytes:
            return None, "oversized"
        if stat_module.S_IMODE(after.st_mode) & _PRIVATE_MODE_MASK:
            return None, "not-private"
        if _file_identity(after) != _file_identity(before):
            return None, "changed"
        try:
            named = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        except OSError:
            return None, "changed"
        if stat_module.S_ISLNK(named.st_mode):
            return None, "symlink"
        if not stat_module.S_ISREG(named.st_mode):
            return None, "not-regular"
        if stat_module.S_IMODE(named.st_mode) & _PRIVATE_MODE_MASK:
            return None, "not-private"
        if _file_identity(named) != _file_identity(before):
            return None, "changed"
        return data, ""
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


def _history_read_reason(reason: str, label: str) -> str:
    if reason == "symlink":
        return f"{label} is a symlink"
    if reason == "not-private":
        return f"{label} is not private"
    if reason == "not-regular":
        return f"{label} is not a regular file"
    if reason == "oversized":
        return f"{label} is too large"
    if reason == "changed":
        return f"{label} changed during read"
    return f"{label} is unavailable"


def _read_history_file(state_fd: int) -> tuple[bytes | None, str]:
    data, reason = _read_private_file(
        state_fd, _HISTORY_NAME, MAX_HISTORY_BYTES
    )
    if data is not None:
        return data, ""
    if reason == "missing":
        return None, ""
    return None, _history_read_reason(reason, "run history")


def _parse_history(data: bytes) -> tuple[_State | None, str]:
    if not data:
        return None, "run history is malformed"
    try:
        raw = json.loads(
            data.decode("utf-8"),
            object_pairs_hook=_no_duplicate_keys,
            parse_constant=_reject_constant,
        )
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError, RecursionError):
        return None, "run history is malformed"
    if not isinstance(raw, dict) or set(raw) != _HISTORY_KEYS:
        return None, "run history is malformed"
    version = raw.get("version")
    if type(version) is not int:
        return None, "run history is malformed"
    if version != HISTORY_VERSION:
        return None, "run history version is unsupported"
    raw_counts = raw.get("outcome_counts")
    if not isinstance(raw_counts, dict) or set(raw_counts) != set(OUTCOMES):
        return None, "run history is malformed"
    counts: dict[str, int] = {}
    for name in OUTCOMES:
        value = raw_counts.get(name)
        if not _valid_count(value):
            return None, "run history is malformed"
        counts[name] = value
    latest_attempt, reason = _parse_record(
        raw.get("latest_attempt"), None
    )
    if reason:
        return None, reason
    latest_success, reason = _parse_record(
        raw.get("latest_success"), "success"
    )
    if reason:
        return None, reason
    latest_partial, reason = _parse_record(
        raw.get("latest_partial"), "partial"
    )
    if reason:
        return None, reason
    raw_samples = raw.get("samples")
    if not isinstance(raw_samples, list) or len(raw_samples) > MAX_SAMPLES:
        return None, "run history is malformed"
    samples: list[RunSample] = []
    for entry in raw_samples:
        sample = _parse_sample(entry)
        if sample is None:
            return None, "run history is malformed"
        samples.append(sample)
    if latest_attempt is not None and counts.get(latest_attempt.outcome, 0) < 1:
        return None, "run history is malformed"
    if latest_success is not None and counts.get("success", 0) < 1:
        return None, "run history is malformed"
    if latest_partial is not None and counts.get("partial", 0) < 1:
        return None, "run history is malformed"
    if len(samples) > counts.get("success", 0):
        return None, "run history is malformed"
    if counts.get("success", 0) > 0 and not samples:
        return None, "run history is malformed"
    if samples:
        if latest_success is None:
            return None, "run history is malformed"
        last = samples[-1]
        if (
            last.scope != latest_success.scope
            or last.input_count != latest_success.input_count
            or last.duration_ms != latest_success.duration_ms
        ):
            return None, "run history is malformed"
    return (
        _State(
            latest_attempt,
            latest_success,
            latest_partial,
            counts,
            tuple(samples),
        ),
        "",
    )


def _reject_constant(value: str) -> object:
    raise ValueError(f"invalid JSON constant: {value}")


def _no_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _parse_record(
    raw: object, required_outcome: str | None
) -> tuple[RunRecord | None, str]:
    if raw is None:
        return None, ""
    if not isinstance(raw, dict) or set(raw) != _RECORD_KEYS:
        return None, "run history is malformed"
    run_id = raw.get("run_id")
    outcome = raw.get("outcome")
    scope = raw.get("scope")
    started = raw.get("started_at_ms")
    ended = raw.get("ended_at_ms")
    duration = raw.get("duration_ms")
    input_count = raw.get("input_count")
    if not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id):
        return None, "run history is malformed"
    if not isinstance(outcome, str) or outcome not in OUTCOMES:
        return None, "run history is malformed"
    if required_outcome is not None and outcome != required_outcome:
        return None, "run history is malformed"
    if not isinstance(scope, str) or scope not in SCOPES:
        return None, "run history is malformed"
    if (
        not _valid_timestamp(started)
        or not _valid_timestamp(ended)
        or ended < started
        or not _valid_timestamp(duration)
        or duration != ended - started
        or not _valid_count(input_count)
    ):
        return None, "run history is malformed"
    return (
        RunRecord(
            run_id,
            outcome,
            scope,
            started,
            ended,
            duration,
            input_count,
        ),
        "",
    )


def _parse_sample(raw: object) -> RunSample | None:
    if not isinstance(raw, dict) or set(raw) != _SAMPLE_KEYS:
        return None
    scope = raw.get("scope")
    input_count = raw.get("input_count")
    duration = raw.get("duration_ms")
    if not isinstance(scope, str) or scope not in SCOPES:
        return None
    if not _valid_count(input_count) or not _valid_timestamp(duration):
        return None
    return RunSample(scope, input_count, duration)

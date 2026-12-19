"""Durable offline cooldown reservation for a future background worker.

This module is one independently useful primitive for the release 6.3 work. It
provides a private, bounded, durable record of a cooldown window that a
future background worker can check before it dispatches anything. It does not
complete task 6.3: there is no production worker, no asynchronous route, no
adapter, no dispatch step and no agent workflow here, and calling this module
creates none of them.

What it does
------------

:func:`reserve_cooldown` answers one question: may a run start now, and if it
may, is the cooldown window for it recorded? :func:`read_reservation` reads
that durable record without changing anything.

A reservation is a recorded window, not a lease
-----------------------------------------------

The durable state records a window: a start, an end and the cooldown length
that was applied. It records no owner, it grants no right to run, and it
expires by arithmetic rather than by the end of a process. Two windows can
overlap: a run that started near the end of its window can still be
executing after that window ends, and the next reservation is granted on
schedule. A reservation therefore never guarantees that only one run is in
flight, and it is not a lock.

The project lock is not held for the run
----------------------------------------

The lock is taken for the duration of the reservation call only and is
released when that call returns. A host that goes on to run something must
take the project lock again for the whole run and must own the consent for
that run. This module does neither, knows nothing about the run, and cannot
tell whether one is still going.

The reservation is taken under the same project lock the CLI already uses, so
a running curation and a reservation attempt exclude each other while the
reservation is taken. The lock is the ``.projectbrain.lock`` file in the
worktree root that :func:`projectbrain.curation.run_curation` creates with
``O_CREAT|O_EXCL`` and removes only when the file it created is still the
file it finds. This module reuses that exact filename and those exact
semantics. It does not replace the lock with an advisory ``flock``, it never
reaps or overwrites a lock it did not create, and a stale lock left by a dead
process blocks a reservation until an operator removes it. The existing CLI
behaviour is unchanged.

Lock identity and leftover lock files
-------------------------------------

The lock file is created with mode ``0600`` and is corrected to ``0600`` on
its own descriptor, so a restrictive umask cannot leave this module's own
lock unusable. The inode identity of the file is the only proof that the
file this call may remove is the file this call created. When that identity
cannot be proven, the file is left in place instead of being removed, because
removing it could delete a file this call never created. Such a leftover is
empty, it is not evidence that a worker is alive, and it needs operator
inspection and removal. A lock left behind by a dead process is never reaped
or overwritten automatically either. The descriptor of the lock is closed on
every path, so an interrupted call leaves no open descriptor behind.

Cancellation
------------

A cancellation is not swallowed. A ``KeyboardInterrupt`` raised inside the
call propagates to the caller, the project lock is released when its inode
identity was proven, and the durable state may already have been replaced: a
cancellation that arrives after the atomic replacement leaves the new bytes
in place, and a replacement whose directory entry was never made durable may
not survive a crash. A caller that was cancelled must re-read the state
before it decides anything. It must not assume that the state is unchanged,
and it must not assume that the state is durable.

Descriptor ownership and two unavoidable limits
-----------------------------------------------

The descriptor of the project lock, the descriptor of the temporary state
file, the descriptor of the state file it reads and every directory
descriptor of the traversal are each owned from the moment the open returns
them. The block that closes them is already the active handler of the
enclosing code, and the code after each open is arranged so the instructions
that follow the assignment are inside that handler's covered range, so an
ordinary exception, a cancellation or a line-trace interruption raised on
any line after the descriptor was assigned reaches the cleanup and the
descriptor is closed. That includes a directory descriptor that has been
looked up but not yet transferred to its parent: the lookup and the transfer
both keep it owned, so an interruption between them closes it rather than
leaking it.

The temporary descriptor is also closed on a covered line just before the
successful return, so an interruption on the final return line itself leaks
nothing.

Ownership is transferred before a descriptor is closed. In one assignment the
descriptor number is moved into a separate local and the variable the cleanup
reads is cleared, and only then is the local closed; a cleanup that closes
several descriptors closes each distinct number once. A cleanup can
therefore never close a descriptor number that another open has reused in
the meantime. The cost is the opposite failure: an interruption between the
ownership transfer and the close call leaves the descriptor open instead of
closing an unrelated one.

Two limits are inherent to Python and are not claimed to be protected:

* An interruption raised between entering the cleanup block and the close
  call, which includes the line event on the line that performs the close
  itself, aborts that close. The descriptor may stay open; no other
  descriptor is closed in its place.
* An interruption inside the opening call itself arrives before Python has a
  descriptor, so there is nothing to close.

In both cases some descriptor may stay open until the operating system
releases it at process exit. No file is unlinked because of it: the lock is
removed only when its inode identity was proven, and a temporary state file
is removed only when the opened descriptor proved its exclusive creation, so
the affected file is left in place for operator inspection rather than
risking the removal of a file this call did not create. No claim of
asynchronous-signal safety is made for the cleanup itself: the boundaries
here are the Python line events and ordinary exception delivery, not an
async-signal-safe handler.

Durability of a replaced state file
-----------------------------------

The state file is replaced by an atomic rename. When the rename succeeded but
the fsync of the state directory failed, the entry was replaced but the
replacement is not known to be durable, and the previous bytes are not
guaranteed to be recoverable. The result reports ``changed`` for that case
and refuses the request, so the caller treats the window as unconfirmed and
re-reads the state.

Nothing is written before the lock is held. The opt-in and route gates are
checked before any filesystem access at all, so a disabled or unsupported
request leaves no lock file, no state directory and no state file behind. The
Git worktree is resolved read only before the project lock is created, so an
invalid root never leaves a lock behind, and it is resolved again under the
lock, so a repository that changed in the meantime is refused.

No harness, model, provider, profile or network
-----------------------------------------------

The only child process this module starts is the bounded local Git lookup
that resolves the worktree metadata directory. It starts no harness, no
agent, no model, no provider and no profile, it opens no network connection,
it reads no user profile, it starts no timer and it schedules no retry. It
dispatches nothing and it acknowledges nothing.

Storage
-------

State lives under the repository Git directory, in ``projectbrain/`` resolved
through Git for the current worktree. A linked worktree has its own Git
directory, so it has its own reservation; the main worktree and every linked
worktree do not share one. The Git lookup runs with a copy of the ambient
environment from which the variables that redirect Git at another repository,
index or object store and the variables that inject Git configuration are
removed, so it always resolves the repository that contains the worktree and
no process-global environment is changed. The directory chain is walked
descriptor-relative from the filesystem root with
``O_DIRECTORY|O_NOFOLLOW|O_CLOEXEC`` and identity checks, and the state
directory and its entries are opened relative to that descriptor without
following symlinks.

The state directory is created with mode ``0700`` and the state file with
mode ``0600``. A newly created directory or file is corrected with a
descriptor-relative or new-descriptor chmod, so a restrictive umask cannot
make this module's own new entries unusable; an existing state directory or
state file is never chmodded, widened, repaired, removed or overwritten when
it is refused. No process-global umask is changed. The state file is written
through a unique temporary file created with ``O_CREAT|O_EXCL``, written,
fsynced and atomically replaced over the state file, followed by an fsync of
the state directory. Only a temporary file created by the current call is
removed on failure; preexisting entries are never unlinked.

Fail closed
-----------

Malformed, oversized, non-private, symlinked or otherwise unsafe state fails
closed: the request is refused with a fixed content-free reason, the existing
bytes are left untouched, and nothing is written. A failure of the atomic
write or of either fsync fails closed as well. A recorded timestamp in the
future relative to the caller's clock is refused, because a clock that moved
backwards cannot be compared with a stored window. A window whose end would
fall outside the representable timestamp range is refused before anything is
written, so a stored window can always be read back.

Capability limits
-----------------

The module needs descriptor-relative directory traversal and reports an
unsupported platform with one stable reason instead of falling back to a
weaker path. There is no blanket skip for a platform, a filesystem or a
feature: one unsupported primitive refuses the request and nothing else
changes.

The root must be the real Git worktree root, and it is resolved read only
before the project lock is created and resolved again under that lock, so a
repository that is redirected or replaced while the request is in flight is
refused instead of used. The lock path is resolved through the root path, so
a root that is reached through a symlinked component is refused by the same
preflight the CLI applies to its own lock. None of this changes the shared
CLI lock semantics.

What the state holds
--------------------

The stored format holds a version, the reservation start, the reservation
end and the recorded cooldown length. It holds no path, prompt, transcript
text, filename, input identifier, credential, provider metadata or arbitrary
caller string. A refusal reason never echoes a caller value, a path or
content.

Timestamps are caller supplied
------------------------------

``now_seconds`` is a caller-supplied fact. This module reads no clock, starts
no timer and schedules no retry, so a caller can supply an inaccurate or
stale value and the module only compares the numbers it was given. The
recorded reservation start is that caller's claim, not proof that a run
started, that a run finished, or that the real inbox was quiet. The quiet
period is not evaluated here: it is a separate caller-supplied fact that
:func:`projectbrain.worker_admission.evaluate_worker_admission` compares
against receipt capture times. Nothing in this module verifies quietness.

A reservation is not authorization
-----------------------------------

A granted reservation means only that the supplied facts satisfied the
conditions below and that the cooldown window was recorded. It is not
a permission, not an execution authorization, and not a claim that a worker,
a route, an adapter, a model binding or an asynchronous runtime exists. The
route argument is a host-asserted string, not verified capability: this
module never discovers, verifies, binds, probes or authorizes a route, and
an unknown or unsupported route is refused before anything is written. The
host still owns every side effect: taking the per-project lock for the whole
run, snapshotting inputs, checking route capability and model binding,
dispatching, cancellation, durability, and leaving unselected inputs pending.
This module performs none of them. No input is acknowledged, archived or
deleted here; inputs that were not selected remain pending.

Trusted same-UID threat model
------------------------------

Publication is enabled under a trusted same-UID threat model: cooperating
processes of the same operating-system user are trusted, and no hostile
same-UID process is assumed. The checks here are inexpensive safety checks,
not an isolation boundary. A hostile same-UID process can still rewrite
names between a check and a replacement, and this module never claims
protection against it. A readable state file is inspection of local bytes,
not proof of who wrote them.
"""

from __future__ import annotations

import errno
import json
import os
import secrets
import stat as stat_module
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .errors import ProjectBrainError, git_environment
from .safepath import preflight_file
from .worker_admission import (
    MAX_TIMESTAMP_SECONDS,
    ROUTE_UNAVAILABLE,
    ROUTE_VERIFIED_ASYNC,
)

__all__ = [
    "DEFAULT_COOLDOWN_SECONDS",
    "LOCK_NAME",
    "MAX_COOLDOWN_SECONDS",
    "MAX_STATE_BYTES",
    "REASON_CLOCK_ROLLBACK",
    "REASON_COOLDOWN_ACTIVE",
    "REASON_DISABLED",
    "REASON_INVALID_REQUEST",
    "REASON_LOCK_BUSY",
    "REASON_LOCK_UNAVAILABLE",
    "REASON_NOT_A_WORKTREE",
    "REASON_ROUTE_UNAVAILABLE",
    "REASON_STATE_CHANGED",
    "REASON_STATE_MALFORMED",
    "REASON_STATE_UNAVAILABLE",
    "REASON_STATE_VERSION_UNSUPPORTED",
    "REASON_UNSUPPORTED",
    "REASON_WRITE_FAILED",
    "RESERVATION_VERSION",
    "ROUTE_UNAVAILABLE",
    "ROUTE_VERIFIED_ASYNC",
    "Reservation",
    "ReservationResult",
    "ReservationState",
    "read_reservation",
    "reserve_cooldown",
]

RESERVATION_VERSION = 1
DEFAULT_COOLDOWN_SECONDS = 300
MAX_COOLDOWN_SECONDS = 1_000_000_000
MAX_STATE_BYTES = 8 * 1024

#: The project lock shared with ``projectbrain.curation.run_curation``.
LOCK_NAME = ".projectbrain.lock"

_STATE_DIRECTORY = "projectbrain"
_STATE_NAME = "worker-reservation.json"

_PRIVATE_MODE_MASK = 0o077
_GIT_TIMEOUT_SECONDS = 15.0

_STATE_KEYS = frozenset({
    "version",
    "reserved_at_seconds",
    "reserved_until_seconds",
    "cooldown_seconds",
})

REASON_INVALID_REQUEST = "the reservation request is invalid"
REASON_DISABLED = "worker opt-in is disabled"
REASON_ROUTE_UNAVAILABLE = "verified asynchronous route is unavailable"
REASON_LOCK_BUSY = "the project lock is busy"
REASON_LOCK_UNAVAILABLE = "the project lock is unavailable"
REASON_NOT_A_WORKTREE = "the repository is not a Git worktree"
REASON_STATE_UNAVAILABLE = "the reservation state is unavailable"
REASON_STATE_MALFORMED = "the reservation state is malformed"
REASON_STATE_VERSION_UNSUPPORTED = "the reservation state version is unsupported"
REASON_STATE_CHANGED = "the repository Git directory changed"
REASON_UNSUPPORTED = "secure directory traversal unsupported on this platform"
REASON_CLOCK_ROLLBACK = "the clock moved backwards"
REASON_COOLDOWN_ACTIVE = "the cooldown is active"
REASON_WRITE_FAILED = "the reservation could not be written"


@dataclass(frozen=True)
class Reservation:
    """One durable cooldown reservation, with no path or content."""

    reserved_at_seconds: int
    reserved_until_seconds: int
    cooldown_seconds: int

    def manifest(self) -> dict[str, object]:
        return {
            "reserved_at_seconds": self.reserved_at_seconds,
            "reserved_until_seconds": self.reserved_until_seconds,
            "cooldown_seconds": self.cooldown_seconds,
        }


@dataclass(frozen=True)
class ReservationResult:
    """Outcome of one reservation attempt.

    ``ok`` reports that the cooldown window was claimed, never that a run is
    authorized or started. ``execution_authorization`` is always false. On a
    refusal ``reason`` is one of the fixed exported reason constants and no
    caller value, path or content appears in it. ``changed`` reports whether
    the durable state bytes were replaced. It is true for a granted
    reservation, and it is also true for a refused attempt whose atomic
    rename succeeded but whose directory fsync failed: in that case the
    entry was replaced, the replacement is not known to be durable, and the
    previous bytes are not guaranteed to be recoverable, so the caller has
    to re-read the state.
    """

    ok: bool
    reason: str = ""
    reservation: Reservation | None = None
    changed: bool = False

    @property
    def blocked(self) -> bool:
        """True when no reservation was granted."""
        return not self.ok

    @property
    def execution_authorization(self) -> bool:
        """Always false: a reservation is not execution permission."""
        return False

    def manifest(self) -> dict[str, object]:
        return {
            "ok": self.ok,
            "reason": self.reason,
            "changed": self.changed,
            "reservation": (
                self.reservation.manifest() if self.reservation is not None else None
            ),
            "execution_authorization": False,
        }


@dataclass(frozen=True)
class ReservationState:
    """Read-only view of the durable reservation state.

    ``available`` is false when the state could not be read; ``reason`` then
    carries a fixed content-free reason and no partial record is reported.
    ``reservation`` is ``None`` when no reservation has been recorded.
    """

    available: bool = True
    reason: str = ""
    reservation: Reservation | None = None

    def manifest(self) -> dict[str, object]:
        return {
            "available": self.available,
            "reason": self.reason,
            "reservation": (
                self.reservation.manifest() if self.reservation is not None else None
            ),
        }


def reserve_cooldown(
    root: Path,
    *,
    now_seconds: int,
    cooldown_seconds: int = DEFAULT_COOLDOWN_SECONDS,
    opt_in: bool = False,
    route_support: str = ROUTE_UNAVAILABLE,
) -> ReservationResult:
    """Record the cooldown window for one future worker run.

    The request is refused without touching the filesystem when it is
    malformed, when the worker opt-in is disabled, when the route is not the
    host-asserted asynchronous string, or when the platform cannot do the
    descriptor-relative traversal this module needs. The Git worktree is
    then resolved read only, and only a valid worktree reaches the project
    lock, which is created with the same filename and the same semantics the
    CLI uses. The durable state is read, compared and replaced only under
    that lock, and the Git directory is resolved again under the lock so a
    repository that changed in the meantime is refused.

    The cooldown is inclusive: a window of 300 seconds that started at
    ``t`` is over at ``t + 300`` and still active at ``t + 299``. The
    comparison against the previous window uses the longer of the requested
    cooldown and the cooldown the previous reservation recorded, so a caller
    cannot shorten a window that is already on record. The window that a
    granted reservation records uses exactly the requested cooldown; the
    longer recorded value only widens the comparison against the previous
    window. A recorded start in the future relative to ``now_seconds`` is
    refused, because a clock that moved backwards cannot be compared with a
    stored window, and a window that would end outside the representable
    timestamp range is refused before anything is written.

    The result reports whether the window was recorded. It is never an
    execution authorization, and it never means that a run started, that a
    route exists, or that any input was selected, acknowledged or removed.
    The window is not a lease: it has no owner, it does not keep a run
    from overlapping the next window, and the lock is released when this
    call returns.
    """
    reason = _validate_request(
        now_seconds, cooldown_seconds, opt_in, route_support
    )
    if reason:
        return ReservationResult(False, reason=reason)
    if not opt_in:
        return ReservationResult(False, reason=REASON_DISABLED)
    if route_support != ROUTE_VERIFIED_ASYNC:
        return ReservationResult(False, reason=REASON_ROUTE_UNAVAILABLE)
    if not _secure_io_supported():
        return ReservationResult(False, reason=REASON_UNSUPPORTED)
    if not _valid_root(root):
        return ReservationResult(False, reason=REASON_INVALID_REQUEST)
    gitdir, reason = _resolve_gitdir(root)
    if gitdir is None:
        return ReservationResult(False, reason=reason)

    lock = Path(root) / LOCK_NAME
    try:
        preflight_file(lock)
    except (ProjectBrainError, OSError):
        return ReservationResult(False, reason=REASON_LOCK_UNAVAILABLE)

    fd = -1
    identity: os.stat_result | None = None
    try:
        try:
            fd = os.open(
                lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600
            )
        except FileExistsError:
            return ReservationResult(False, reason=REASON_LOCK_BUSY)
        except OSError:
            return ReservationResult(False, reason=REASON_LOCK_UNAVAILABLE)
        # The first statement after the open is a call inside the covered
        # range, so an interruption on the line after the descriptor is
        # assigned still reaches the cleanup below.
        identity = os.fstat(fd)
        os.fchmod(fd, 0o600)
        _write_all(fd, f"pid={os.getpid()}\n".encode("ascii"))
        return _reserve_under_lock(
            root, gitdir, now_seconds, cooldown_seconds
        )
    except OSError:
        return ReservationResult(False, reason=REASON_LOCK_UNAVAILABLE)
    finally:
        # The descriptor is closed on every path, including an interruption.
        # The lock is removed only when its inode identity was proven, so a
        # file this call never created is never unlinked.
        _close_descriptor(fd)
        if identity is not None:
            _release_project_lock(lock, identity)


def read_reservation(root: Path) -> ReservationState:
    """Read the durable reservation state without creating or changing it.

    A missing state directory or state file is an available state with no
    reservation. Malformed, oversized, non-private, symlinked or raced state
    fails closed as unavailable, with a fixed content-free reason and no
    partial record. The read does not take the project lock, so a read that
    races with a reservation attempt can report a transient unavailable state
    that a caller may retry.

    ``reservation.reserved_at_seconds`` is the value a host can pass as
    ``last_attempt_at_seconds`` to
    :func:`projectbrain.worker_admission.evaluate_worker_admission`. It is
    the caller's own claim about when a run started, not proof of one.
    """
    if not _valid_root(root):
        return ReservationState(available=False, reason=REASON_INVALID_REQUEST)
    if not _secure_io_supported():
        return ReservationState(available=False, reason=REASON_UNSUPPORTED)
    gitdir, reason = _resolve_gitdir(root)
    if gitdir is None:
        return ReservationState(available=False, reason=reason)
    gitdir_fd: int | None = None
    state_fd: int | None = None
    try:
        gitdir_fd = _open_absolute_directory(gitdir)
        if gitdir_fd is None:
            return ReservationState(available=False, reason=REASON_STATE_UNAVAILABLE)
        state_fd, reason = _open_state_directory(gitdir_fd)
        if state_fd is None:
            if reason == "missing":
                return ReservationState()
            return ReservationState(available=False, reason=REASON_STATE_UNAVAILABLE)
        ok, _reason = _verify_state_directory(gitdir_fd, state_fd)
        if not ok:
            return ReservationState(available=False, reason=REASON_STATE_UNAVAILABLE)
        data, reason = _read_state_file(state_fd)
        if reason:
            return ReservationState(available=False, reason=reason)
        if data is None:
            return ReservationState()
        reservation, reason = _parse_state(data)
        if reservation is None:
            return ReservationState(available=False, reason=reason)
        ok, _reason = _verify_state_directory(gitdir_fd, state_fd)
        if not ok:
            return ReservationState(available=False, reason=REASON_STATE_UNAVAILABLE)
        return ReservationState(reservation=reservation)
    finally:
        # Both descriptors are owned from the moment they are assigned, so an
        # interruption on any later line closes them.
        _close_descriptors(state_fd, gitdir_fd)


def _reserve_under_lock(
    root: Path,
    gitdir: Path,
    now_seconds: int,
    cooldown_seconds: int,
) -> ReservationResult:
    """Read, compare and replace the durable state under the project lock."""
    current, reason = _resolve_gitdir(root)
    if current is None:
        return ReservationResult(False, reason=reason)
    if current != gitdir:
        return ReservationResult(False, reason=REASON_STATE_CHANGED)
    gitdir_fd: int | None = None
    state_fd: int | None = None
    try:
        gitdir_fd = _open_absolute_directory(current)
        if gitdir_fd is None:
            return ReservationResult(False, reason=REASON_STATE_UNAVAILABLE)
        state_fd, reason = _ensure_state_directory(gitdir_fd)
        if state_fd is None:
            return ReservationResult(False, reason=reason)
        ok, _reason = _verify_state_directory(gitdir_fd, state_fd)
        if not ok:
            return ReservationResult(False, reason=REASON_STATE_UNAVAILABLE)
        data, reason = _read_state_file(state_fd)
        if reason:
            return ReservationResult(False, reason=reason)
        ok, _reason = _verify_state_directory(gitdir_fd, state_fd)
        if not ok:
            return ReservationResult(False, reason=REASON_STATE_UNAVAILABLE)
        previous: Reservation | None = None
        if data is not None:
            previous, reason = _parse_state(data)
            if previous is None:
                return ReservationResult(False, reason=reason)
        if previous is not None:
            if now_seconds < previous.reserved_at_seconds:
                return ReservationResult(False, reason=REASON_CLOCK_ROLLBACK)
            # The longer value only widens the comparison against the
            # previous window; the window that is recorded below uses the
            # requested cooldown.
            compared = max(previous.cooldown_seconds, cooldown_seconds)
            if now_seconds - previous.reserved_at_seconds < compared:
                return ReservationResult(False, reason=REASON_COOLDOWN_ACTIVE)
        reservation = Reservation(
            reserved_at_seconds=now_seconds,
            reserved_until_seconds=now_seconds + cooldown_seconds,
            cooldown_seconds=cooldown_seconds,
        )
        payload = _serialize_state(reservation)
        written, changed, reason = _write_state_atomic(
            gitdir_fd, state_fd, payload
        )
        if not written:
            return ReservationResult(
                False, reason=reason, changed=changed
            )
        return ReservationResult(True, reservation=reservation, changed=True)
    finally:
        # Both descriptors are owned from the moment they are assigned, so an
        # interruption on any later line closes them.
        _close_descriptors(state_fd, gitdir_fd)


def _validate_request(
    now_seconds: object,
    cooldown_seconds: object,
    opt_in: object,
    route_support: object,
) -> str:
    if type(opt_in) is not bool:
        return REASON_INVALID_REQUEST
    if not isinstance(route_support, str) or route_support not in (
        ROUTE_UNAVAILABLE,
        ROUTE_VERIFIED_ASYNC,
    ):
        return REASON_INVALID_REQUEST
    if not _valid_timestamp(now_seconds):
        return REASON_INVALID_REQUEST
    if not _valid_cooldown(cooldown_seconds):
        return REASON_INVALID_REQUEST
    if now_seconds + cooldown_seconds > MAX_TIMESTAMP_SECONDS:
        return REASON_INVALID_REQUEST
    return ""


def _valid_timestamp(value: object) -> bool:
    return type(value) is int and 0 <= value <= MAX_TIMESTAMP_SECONDS


def _valid_cooldown(value: object) -> bool:
    return type(value) is int and 0 <= value <= MAX_COOLDOWN_SECONDS


def _valid_root(root: object) -> bool:
    """Check that the root is a path-like value without touching storage."""
    try:
        text = os.fspath(root)
    except (TypeError, ValueError):
        return False
    return isinstance(text, str) and bool(text) and "\0" not in text


def _serialize_state(reservation: Reservation) -> bytes:
    payload = {
        "version": RESERVATION_VERSION,
        "reserved_at_seconds": reservation.reserved_at_seconds,
        "reserved_until_seconds": reservation.reserved_until_seconds,
        "cooldown_seconds": reservation.cooldown_seconds,
    }
    encoded = json.dumps(
        payload, ensure_ascii=True, sort_keys=True, separators=(",", ":")
    )
    return (encoded + "\n").encode("utf-8")


def _parse_state(data: bytes) -> tuple[Reservation | None, str]:
    if not data:
        return None, REASON_STATE_MALFORMED
    try:
        raw = json.loads(
            data.decode("utf-8"),
            object_pairs_hook=_no_duplicate_keys,
            parse_constant=_reject_constant,
        )
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError, RecursionError):
        return None, REASON_STATE_MALFORMED
    if not isinstance(raw, dict) or set(raw) != _STATE_KEYS:
        return None, REASON_STATE_MALFORMED
    version = raw.get("version")
    if type(version) is not int:
        return None, REASON_STATE_MALFORMED
    if version != RESERVATION_VERSION:
        return None, REASON_STATE_VERSION_UNSUPPORTED
    reserved_at = raw.get("reserved_at_seconds")
    reserved_until = raw.get("reserved_until_seconds")
    cooldown = raw.get("cooldown_seconds")
    if (
        not _valid_timestamp(reserved_at)
        or not _valid_timestamp(reserved_until)
        or not _valid_cooldown(cooldown)
    ):
        return None, REASON_STATE_MALFORMED
    if reserved_until != reserved_at + cooldown:
        return None, REASON_STATE_MALFORMED
    return Reservation(reserved_at, reserved_until, cooldown), ""


def _reject_constant(value: str) -> object:
    raise ValueError(f"invalid JSON constant: {value}")


def _no_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError(errno.EIO, "short write")
        view = view[written:]


def _close_descriptor(fd: int | None) -> None:
    """Close one owned descriptor; a missing or already closed one is ignored."""
    if fd is None or fd < 0:
        return
    try:
        os.close(fd)
    except OSError:
        pass


def _close_descriptors(*descriptors: int | None) -> None:
    """Close each distinct owned descriptor once."""
    seen: set[int] = set()
    for descriptor in descriptors:
        if descriptor is None or descriptor < 0 or descriptor in seen:
            continue
        seen.add(descriptor)
        _close_descriptor(descriptor)


def _fsync_directory(fd: int) -> bool:
    """Sync one directory descriptor, reporting a failure instead of raising."""
    try:
        os.fsync(fd)
    except OSError:
        return False
    return True


def _release_project_lock(lock: Path, identity: os.stat_result) -> None:
    """Remove the lock only when it is still the file this call created.

    The inode identity is the only proof available. When it cannot be
    proven, the file is left in place instead of being removed, so a file
    this call never created is never unlinked.
    """
    try:
        current = lock.lstat()
    except OSError:
        return
    if (current.st_dev, current.st_ino) != (identity.st_dev, identity.st_ino):
        return
    try:
        lock.unlink()
    except OSError:
        pass


def _write_state_atomic(
    gitdir_fd: int, state_fd: int, payload: bytes
) -> tuple[bool, bool, str]:
    """Replace the state file atomically, or report the failure.

    The returned flag reports whether the entry was replaced. A rename that
    succeeded followed by a failed directory fsync reports the replacement
    without claiming that it is durable, and the previous bytes are not
    guaranteed to be recoverable.

    The temporary descriptor is owned by a ``finally`` that is already active
    when the open is attempted, and the code after the open stays inside the
    handler's covered range, so after the open returns a descriptor it is
    closed on every ordinary path and on an interruption at any later line
    except the cleanup line that performs the close itself. The descriptor is
    also closed on a covered line before a successful return. The open
    descriptor is also the proof of creation: a temporary file is unlinked
    only when that descriptor exists or the rename already moved it. An
    interruption inside the open itself can still leave the temporary file
    behind, because a descriptor the open never returned cannot be captured
    and the inode of such a file is never proven.
    """
    temp_name = f".worker-reservation-{os.getpid()}-{secrets.token_hex(8)}.tmp"
    fd = -1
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
                dir_fd=state_fd,
            )
        except OSError:
            return False, False, REASON_WRITE_FAILED
        # The first statement after the open is a call inside the covered
        # range, so an interruption on the line after the descriptor is
        # assigned still reaches the cleanup below.
        os.fchmod(fd, 0o600)
        _write_all(fd, payload)
        os.fsync(fd)
        ok, _reason = _verify_state_directory(gitdir_fd, state_fd)
        if not ok:
            return False, False, REASON_WRITE_FAILED
        os.replace(
            temp_name,
            _STATE_NAME,
            src_dir_fd=state_fd,
            dst_dir_fd=state_fd,
        )
        replaced = True
        if not _fsync_directory(state_fd):
            return False, True, REASON_WRITE_FAILED
        # Ownership is transferred before the descriptor is closed, so the
        # cleanup below can never close a number another open has reused. An
        # interruption before the close leaves it open rather than closing an
        # unrelated descriptor.
        closing, fd = fd, -1
        _close_descriptor(closing)
        return True, True, ""
    except OSError:
        return False, False, REASON_WRITE_FAILED
    finally:
        # The descriptor is closed on every path that reaches this block; an
        # open descriptor proves the exclusive creation of the temporary
        # name. Without it, or after the rename moved the name, the temporary
        # name is never touched.
        _close_descriptor(fd)
        if fd >= 0 and not replaced:
            try:
                os.unlink(temp_name, dir_fd=state_fd)
            except OSError:
                pass


def _detect_secure_io() -> bool:
    if not all(
        hasattr(os, name)
        for name in ("O_DIRECTORY", "O_NOFOLLOW", "O_NONBLOCK", "O_CLOEXEC")
    ):
        return False
    return os.open in os.supports_dir_fd and os.stat in os.supports_dir_fd


_SECURE_IO_SUPPORTED = _detect_secure_io()


def _secure_io_supported() -> bool:
    return _SECURE_IO_SUPPORTED


def _directory_flags() -> int:
    return os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def _file_flags() -> int:
    return os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC


def _resolve_gitdir(root: Path) -> tuple[Path | None, str]:
    """Resolve the Git directory of the worktree that contains ``root``."""
    try:
        text = os.fspath(root)
    except (TypeError, ValueError):
        return None, REASON_INVALID_REQUEST
    if not isinstance(text, str) or not text or "\0" in text:
        return None, REASON_INVALID_REQUEST
    try:
        candidate = Path(os.path.realpath(text))
    except (OSError, ValueError):
        return None, REASON_INVALID_REQUEST
    if not candidate.is_dir():
        return None, REASON_NOT_A_WORKTREE
    top = _git(["rev-parse", "--show-toplevel"], candidate)
    if top is None:
        return None, REASON_NOT_A_WORKTREE
    if not top or "\n" in top:
        return None, REASON_NOT_A_WORKTREE
    if Path(os.path.realpath(top)) != candidate:
        return None, REASON_NOT_A_WORKTREE
    gitdir = _git(["rev-parse", "--absolute-git-dir"], candidate)
    if gitdir is None:
        return None, REASON_STATE_UNAVAILABLE
    if not gitdir or "\n" in gitdir or "\0" in gitdir:
        return None, REASON_STATE_UNAVAILABLE
    try:
        resolved = Path(os.path.realpath(gitdir))
    except (OSError, ValueError):
        return None, REASON_STATE_UNAVAILABLE
    if not os.path.isabs(gitdir) or not resolved.is_dir():
        return None, REASON_STATE_UNAVAILABLE
    return resolved, ""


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


def _open_absolute_directory(path: Path) -> int | None:
    try:
        absolute = Path(os.path.abspath(os.fspath(path)))
    except (OSError, TypeError, ValueError):
        return None
    if not absolute.is_absolute() or absolute.anchor != "/":
        return None
    fd: int | None = None
    child: int | None = None
    try:
        fd = os.open("/", _directory_flags())
        for part in absolute.parts[1:]:
            if part in {"", "."}:
                continue
            child, _info = _open_directory_child(fd, part)
            if child is None:
                return None
            # Ownership of the child is transferred to `fd` before the parent
            # is closed, so the handlers below can never close a descriptor
            # number that another open has reused.
            previous, fd = fd, child
            child = None
            _close_descriptor(previous)
        return fd
    except OSError:
        _close_descriptors(child, fd)
        return None
    except BaseException:
        # Both the current descriptor and a child that has been returned by
        # the lookup but not yet transferred are owned and closed here, so an
        # interruption at any line never leaks either of them.
        _close_descriptors(child, fd)
        raise


def _open_directory_child(
    parent_fd: int, name: str
) -> tuple[int | None, os.stat_result | None]:
    try:
        named = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except OSError:
        return None, None
    if stat_module.S_ISLNK(named.st_mode):
        return None, None
    if not stat_module.S_ISDIR(named.st_mode):
        return None, None
    child: int | None = None
    try:
        child = os.open(name, _directory_flags(), dir_fd=parent_fd)
        opened = os.fstat(child)
        if (
            not stat_module.S_ISDIR(opened.st_mode)
            or (named.st_dev, named.st_ino) != (opened.st_dev, opened.st_ino)
        ):
            closing, child = child, None
            _close_descriptor(closing)
            return None, None
        return child, opened
    except OSError:
        _close_descriptor(child)
        return None, None
    except BaseException:
        # The descriptor is closed unless it is returned to the caller, so an
        # interruption at any line after the open never leaks it.
        _close_descriptor(child)
        raise


def _open_state_directory(gitdir_fd: int) -> tuple[int | None, str]:
    """Open the existing state directory without creating or changing it."""
    try:
        named = os.stat(
            _STATE_DIRECTORY, dir_fd=gitdir_fd, follow_symlinks=False
        )
    except FileNotFoundError:
        return None, "missing"
    except OSError:
        return None, REASON_STATE_UNAVAILABLE
    if stat_module.S_ISLNK(named.st_mode):
        return None, REASON_STATE_UNAVAILABLE
    if not stat_module.S_ISDIR(named.st_mode):
        return None, REASON_STATE_UNAVAILABLE
    if stat_module.S_IMODE(named.st_mode) & _PRIVATE_MODE_MASK:
        return None, REASON_STATE_UNAVAILABLE
    child: int | None = None
    try:
        child = os.open(_STATE_DIRECTORY, _directory_flags(), dir_fd=gitdir_fd)
        opened = os.fstat(child)
        if (
            not stat_module.S_ISDIR(opened.st_mode)
            or (named.st_dev, named.st_ino) != (opened.st_dev, opened.st_ino)
            or stat_module.S_IMODE(opened.st_mode) & _PRIVATE_MODE_MASK
        ):
            closing, child = child, None
            _close_descriptor(closing)
            return None, REASON_STATE_UNAVAILABLE
        return child, ""
    except OSError:
        _close_descriptor(child)
        return None, REASON_STATE_UNAVAILABLE
    except BaseException:
        # The descriptor is closed unless it is returned to the caller, so an
        # interruption at any line after the open never leaks it.
        _close_descriptor(child)
        raise


def _ensure_state_directory(gitdir_fd: int) -> tuple[int | None, str]:
    """Open the private state directory, creating it when it is missing."""
    try:
        os.stat(_STATE_DIRECTORY, dir_fd=gitdir_fd, follow_symlinks=False)
    except FileNotFoundError:
        try:
            os.mkdir(_STATE_DIRECTORY, 0o700, dir_fd=gitdir_fd)
        except FileExistsError:
            pass
        except OSError:
            return None, REASON_STATE_UNAVAILABLE
        else:
            try:
                os.chmod(
                    _STATE_DIRECTORY,
                    0o700,
                    dir_fd=gitdir_fd,
                    follow_symlinks=False,
                )
            except OSError:
                return None, REASON_STATE_UNAVAILABLE
    except OSError:
        return None, REASON_STATE_UNAVAILABLE
    try:
        os.fsync(gitdir_fd)
    except OSError:
        return None, REASON_STATE_UNAVAILABLE
    state_fd: int | None = None
    try:
        state_fd, reason = _open_state_directory(gitdir_fd)
        if state_fd is None:
            return None, reason or REASON_STATE_UNAVAILABLE
        return state_fd, ""
    except BaseException:
        # The descriptor is closed unless it is returned to the caller, so an
        # interruption at any line after the open never leaks it.
        _close_descriptor(state_fd)
        raise


def _verify_state_directory(gitdir_fd: int, state_fd: int) -> tuple[bool, str]:
    try:
        named = os.stat(
            _STATE_DIRECTORY, dir_fd=gitdir_fd, follow_symlinks=False
        )
    except OSError:
        return False, REASON_STATE_UNAVAILABLE
    if stat_module.S_ISLNK(named.st_mode) or not stat_module.S_ISDIR(named.st_mode):
        return False, REASON_STATE_UNAVAILABLE
    try:
        opened = os.fstat(state_fd)
    except OSError:
        return False, REASON_STATE_UNAVAILABLE
    if (named.st_dev, named.st_ino) != (opened.st_dev, opened.st_ino):
        return False, REASON_STATE_UNAVAILABLE
    if stat_module.S_IMODE(opened.st_mode) & _PRIVATE_MODE_MASK:
        return False, REASON_STATE_UNAVAILABLE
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
    """Read one private regular file without following symlinks."""
    fd: int | None = None
    try:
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
        # The first statement after the open is a call inside the covered
        # range, so an interruption on the line after the descriptor is
        # assigned still reaches the cleanup below.
        before = os.fstat(fd)
        if not stat_module.S_ISREG(before.st_mode):
            return None, "not-regular"
        if stat_module.S_IMODE(before.st_mode) & _PRIVATE_MODE_MASK:
            return None, "not-private"
        if before.st_size > max_bytes:
            return None, "oversized"
        data = _read_bounded(fd, max_bytes)
        after = os.fstat(fd)
        if len(data) > max_bytes:
            return None, "oversized"
        if stat_module.S_IMODE(after.st_mode) & _PRIVATE_MODE_MASK:
            return None, "not-private"
        if _file_identity(after) != _file_identity(before):
            return None, "changed"
        named = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        if stat_module.S_ISLNK(named.st_mode):
            return None, "symlink"
        if not stat_module.S_ISREG(named.st_mode):
            return None, "not-regular"
        if stat_module.S_IMODE(named.st_mode) & _PRIVATE_MODE_MASK:
            return None, "not-private"
        if _file_identity(named) != _file_identity(before):
            return None, "changed"
        return data, ""
    except OSError:
        return None, "unavailable"
    finally:
        # The descriptor is owned from the moment it is assigned, so an
        # interruption on any later line closes it.
        _close_descriptor(fd)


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


def _read_state_file(state_fd: int) -> tuple[bytes | None, str]:
    data, reason = _read_private_file(state_fd, _STATE_NAME, MAX_STATE_BYTES)
    if data is not None:
        return data, ""
    if reason == "missing":
        return None, ""
    return None, REASON_STATE_UNAVAILABLE

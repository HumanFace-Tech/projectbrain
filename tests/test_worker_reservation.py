"""Tests for the durable offline cooldown reservation primitive.

Every repository is a synthetic Git repository in a temporary directory. No
harness, worker, model, profile, network, detached process or real project is
involved; the only child process is the bounded local ``git`` lookup that
resolves the worktree metadata directory.
"""

from __future__ import annotations

import inspect
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from projectbrain import worker_admission, worker_reservation
from projectbrain.worker_admission import (
    DEFAULT_MIN_PENDING_RECEIPTS,
    DEFAULT_QUIET_SECONDS,
    LOCK_FREE,
    MAX_TIMESTAMP_SECONDS,
    REASON_MALFORMED_FACTS,
    STATE_PENDING,
    AdmissionFacts,
    ReceiptFact,
    evaluate_worker_admission,
)
from projectbrain.worker_reservation import (
    DEFAULT_COOLDOWN_SECONDS,
    LOCK_NAME,
    REASON_CLOCK_ROLLBACK,
    REASON_COOLDOWN_ACTIVE,
    REASON_DISABLED,
    REASON_INVALID_REQUEST,
    REASON_LOCK_BUSY,
    REASON_LOCK_UNAVAILABLE,
    REASON_NOT_A_WORKTREE,
    REASON_ROUTE_UNAVAILABLE,
    REASON_STATE_CHANGED,
    REASON_STATE_MALFORMED,
    REASON_STATE_UNAVAILABLE,
    REASON_STATE_VERSION_UNSUPPORTED,
    REASON_UNSUPPORTED,
    REASON_WRITE_FAILED,
    ROUTE_UNAVAILABLE,
    ROUTE_VERIFIED_ASYNC,
    Reservation,
    read_reservation,
    reserve_cooldown,
)

NOW = 1_700_000_000
SENTINEL = "RAW-PRIVATE-SENTINEL"


class DescriptorSpy:
    """Records the descriptors this module opens and which ones are closed."""

    def __init__(self, on_open=None, on_close=None) -> None:
        self.opened: dict[int, str] = {}
        self.closed: set[int] = set()
        self.close_calls: list[int] = []
        self.live: set[int] = set()
        self._real_open = os.open
        self._real_close = os.close
        self._on_open = on_open
        self._on_close = on_close

    def open(self, path, flags, *args, **kwargs):
        fd = self._real_open(path, flags, *args, **kwargs)
        try:
            name = os.path.basename(os.fspath(path))
        except (TypeError, ValueError):
            name = ""
        self.opened[fd] = name
        self.live.add(fd)
        if self._on_open is not None:
            self._on_open(name)
        return fd

    def close(self, fd):
        self.closed.add(fd)
        self.close_calls.append(fd)
        self.live.discard(fd)
        name = self.opened.get(fd)
        result = self._real_close(fd)
        if self._on_close is not None:
            self._on_close(fd, name)
        return result

    def fds_named(self, name: str) -> list[int]:
        return sorted(fd for fd, item in self.opened.items() if item == name)

    def is_open(self, fd: int) -> bool:
        try:
            os.fstat(fd)
        except OSError:
            return False
        return True

    def assert_all_closed(self, case: unittest.TestCase) -> None:
        """Every descriptor opened during the call was closed by this call."""
        case.assertTrue(self.opened)
        case.assertEqual(sorted(self.live), [])
        for fd in self.opened:
            case.assertIn(fd, self.closed)
            case.assertFalse(self.is_open(fd))


def line_in(function, needle: str) -> int:
    """Return the absolute line number of ``needle`` inside ``function``."""
    lines, start = inspect.getsourcelines(function)
    for offset, text in enumerate(lines):
        if needle in text:
            return start + offset
    raise AssertionError(f"no line with {needle!r} in {function.__name__}")


class InterruptAtLine:
    """Raise ``KeyboardInterrupt`` at one line event of a module frame.

    The injector fires exactly once, at the line event the module emits
    immediately before executing the matching line, which is the point right
    after the previous statement returned.
    """

    def __init__(self, function, needle: str) -> None:
        self.filename = worker_reservation.__file__
        self.line = line_in(function, needle)
        self.needle = needle
        self.fired = False
        self._previous = None

    def _local(self, frame, event, arg):
        if event == "line" and frame.f_lineno == self.line and not self.fired:
            self.fired = True
            raise KeyboardInterrupt
        return self._local

    def _global(self, frame, event, arg):
        if event == "call" and frame.f_code.co_filename == self.filename:
            return self._local
        return None

    def __enter__(self):
        self._previous = sys.gettrace()
        sys.settrace(self._global)
        return self

    def __exit__(self, *exc):
        sys.settrace(self._previous)
        return False


class InterruptAfterOpen:
    """Raise ``KeyboardInterrupt`` at the first module line after an open.

    ``arm`` is called by the descriptor spy once the open has returned the
    descriptor; the interrupt then fires at the next line event the module
    executes, which is the first line after the descriptor was assigned and
    no matter which line that is.
    """

    def __init__(self, match) -> None:
        self.filename = worker_reservation.__file__
        self.match = match
        self.armed = False
        self.fired = False
        self.line: int | None = None
        self._previous = None

    def arm(self, name: str) -> None:
        if self.match(name):
            self.armed = True

    def _local(self, frame, event, arg):
        if event == "line" and self.armed and not self.fired:
            self.fired = True
            self.line = frame.f_lineno
            raise KeyboardInterrupt
        return self._local

    def _global(self, frame, event, arg):
        if event == "call" and frame.f_code.co_filename == self.filename:
            return self._local
        return None

    def __enter__(self):
        self._previous = sys.gettrace()
        sys.settrace(self._global)
        return self

    def __exit__(self, *exc):
        sys.settrace(self._previous)
        return False


class InterruptAfterClose:
    """Open an unrelated file at the first module line after a close.

    ``arm`` is called by the descriptor spy once a matching descriptor has
    been closed, so its number is free. At the next line event the module
    executes, an unrelated file is opened and therefore reuses that number,
    and the interrupt is raised there. A cleanup that closes the stale number
    again closes the unrelated file; one that transferred ownership first
    leaves it alone.
    """

    def __init__(self, match, path: Path) -> None:
        self.filename = worker_reservation.__file__
        self.match = match
        self.path = path
        self._real_open = os.open
        self.armed = False
        self.fired = False
        self.line: int | None = None
        self.unrelated_fd: int | None = None
        self.spy: DescriptorSpy | None = None
        self.marker = 0
        self._previous = None

    def arm(self, fd: int, name: str | None) -> None:
        if name is not None and self.match(fd, name):
            self.armed = True

    def _local(self, frame, event, arg):
        if event == "line" and self.armed and not self.fired:
            self.fired = True
            self.line = frame.f_lineno
            self.unrelated_fd = self._real_open(str(self.path), os.O_RDWR)
            if self.spy is not None:
                self.marker = len(self.spy.close_calls)
            raise KeyboardInterrupt
        return self._local

    def _global(self, frame, event, arg):
        if event == "call" and frame.f_code.co_filename == self.filename:
            return self._local
        return None

    def __enter__(self):
        self._previous = sys.gettrace()
        sys.settrace(self._global)
        return self

    def __exit__(self, *exc):
        sys.settrace(self._previous)
        return False


def quiet_close(fd: int | None) -> None:
    if fd is None:
        return
    try:
        os.close(fd)
    except OSError:
        pass


class ReservationCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.root = self.base / "repo"
        self.root.mkdir()
        self.git("init", "-q")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "user.name", "Test User")
        self.git("commit", "-q", "--allow-empty", "-m", "initial")

    def git(self, *args: str, cwd: Path | None = None) -> str:
        result = subprocess.run(
            ["git", *args],
            cwd=self.root if cwd is None else cwd,
            check=False,
            text=True,
            capture_output=True,
        )
        if result.returncode != 0:
            raise AssertionError(result.stderr)
        return result.stdout.strip()

    def gitdir(self, root: Path | None = None) -> Path:
        target = self.root if root is None else root
        return Path(
            os.path.realpath(
                self.git("rev-parse", "--absolute-git-dir", cwd=target)
            )
        )

    def state_dir(self, root: Path | None = None) -> Path:
        return self.gitdir(root) / "projectbrain"

    def state_file(self, root: Path | None = None) -> Path:
        return self.state_dir(root) / "worker-reservation.json"

    def lock_file(self, root: Path | None = None) -> Path:
        return (self.root if root is None else root) / LOCK_NAME

    def write_state(
        self,
        payload: object,
        root: Path | None = None,
        mode: int = 0o600,
    ) -> Path:
        state = self.state_dir(root)
        state.mkdir(parents=True, exist_ok=True)
        os.chmod(state, 0o700)
        target = self.state_file(root)
        if isinstance(payload, bytes):
            target.write_bytes(payload)
        else:
            target.write_text(
                json.dumps(payload, ensure_ascii=True, sort_keys=True),
                encoding="utf-8",
            )
        os.chmod(target, mode)
        return target

    def reserve(self, root: Path | None = None, **overrides: object):
        values: dict[str, object] = {
            "now_seconds": NOW,
            "cooldown_seconds": DEFAULT_COOLDOWN_SECONDS,
            "opt_in": True,
            "route_support": ROUTE_VERIFIED_ASYNC,
        }
        values.update(overrides)
        target = self.root if root is None else root
        return reserve_cooldown(target, **values)

    def assert_content_free(self, value: object) -> None:
        text = repr(value)
        self.assertNotIn(SENTINEL, text)
        self.assertNotIn(str(self.root), text)
        self.assertNotIn(str(self.base), text)
        manifest = getattr(value, "manifest", None)
        if callable(manifest):
            serialized = json.dumps(manifest(), sort_keys=True)
            self.assertNotIn(SENTINEL, serialized)
            self.assertNotIn(str(self.root), serialized)
            self.assertNotIn(str(self.base), serialized)

    def lock_opens(self) -> tuple[list[str], object]:
        """Return a recorder and a spy for every open of the shared lock."""
        real_open = os.open
        opened: list[str] = []

        def spy_open(path, flags, *args, **kwargs):
            try:
                name = os.path.basename(os.fspath(path))
            except (TypeError, ValueError):
                name = ""
            if name == LOCK_NAME:
                opened.append(name)
            return real_open(path, flags, *args, **kwargs)

        return opened, spy_open


class GateTests(ReservationCase):
    def test_disabled_request_leaves_no_state_and_no_lock(self) -> None:
        result = self.reserve(opt_in=False)

        self.assertFalse(result.ok)
        self.assertTrue(result.blocked)
        self.assertEqual(result.reason, REASON_DISABLED)
        self.assertIsNone(result.reservation)
        self.assertFalse(result.changed)
        self.assert_content_free(result)
        self.assertFalse(self.state_dir().exists())
        self.assertFalse(self.lock_file().exists())
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_unsupported_route_leaves_no_state_and_no_lock(self) -> None:
        result = self.reserve(route_support=ROUTE_UNAVAILABLE)

        self.assertFalse(result.ok)
        self.assertEqual(result.reason, REASON_ROUTE_UNAVAILABLE)
        self.assertFalse(self.state_dir().exists())
        self.assertFalse(self.lock_file().exists())
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_default_arguments_are_disabled(self) -> None:
        result = reserve_cooldown(self.root, now_seconds=NOW)

        self.assertFalse(result.ok)
        self.assertEqual(result.reason, REASON_DISABLED)
        self.assertFalse(self.state_dir().exists())

    def test_invalid_request_is_refused_without_touching_storage(self) -> None:
        cases = [
            {"now_seconds": -1},
            {"now_seconds": True},
            {"now_seconds": "1700000000"},
            {"cooldown_seconds": -1},
            {"cooldown_seconds": True},
            {"cooldown_seconds": worker_reservation.MAX_COOLDOWN_SECONDS + 1},
            {"opt_in": "yes"},
            {"route_support": "verified-async-ish"},
            {"route_support": 1},
            {
                "now_seconds": MAX_TIMESTAMP_SECONDS,
                "cooldown_seconds": 1,
            },
            {
                "now_seconds": MAX_TIMESTAMP_SECONDS - 10,
                "cooldown_seconds": 11,
            },
        ]
        for overrides in cases:
            with self.subTest(overrides=overrides):
                result = self.reserve(**overrides)
                self.assertFalse(result.ok)
                self.assertEqual(result.reason, REASON_INVALID_REQUEST)
                self.assertFalse(self.state_dir().exists())
                self.assertFalse(self.lock_file().exists())

    def test_a_window_that_ends_at_the_maximum_timestamp_round_trips(
        self,
    ) -> None:
        edge = MAX_TIMESTAMP_SECONDS

        result = self.reserve(now_seconds=edge - 300, cooldown_seconds=300)

        self.assertTrue(result.ok, result.reason)
        self.assertEqual(result.reservation, Reservation(edge - 300, edge, 300))
        view = read_reservation(self.root)
        self.assertTrue(view.available)
        self.assertEqual(view.reservation, Reservation(edge - 300, edge, 300))

    def test_the_shared_maximum_timestamp_matches_admission_at_the_boundary(
        self,
    ) -> None:
        edge = MAX_TIMESTAMP_SECONDS
        self.assertEqual(edge, 253_402_300_799)
        self.assertEqual(worker_admission.MAX_TIMESTAMP_SECONDS, edge)
        self.assertIs(worker_reservation.MAX_TIMESTAMP_SECONDS, edge)

        receipt_facts = tuple(
            ReceiptFact(
                input_id=f"receipt-{index:02d}",
                digest=f"{index:064x}",
                state=STATE_PENDING,
                captured_at_seconds=edge - DEFAULT_QUIET_SECONDS,
                size_bytes=100,
                estimated_tokens=20,
            )
            for index in range(DEFAULT_MIN_PENDING_RECEIPTS)
        )

        def admission(now: int):
            return evaluate_worker_admission(
                AdmissionFacts(
                    now_seconds=now,
                    receipts=receipt_facts,
                    opt_in=True,
                    route_support=ROUTE_VERIFIED_ASYNC,
                    lock_state=LOCK_FREE,
                )
            )

        admitted = admission(edge)
        self.assertTrue(admitted.admitted, admitted.reason)
        refused = admission(edge + 1)
        self.assertFalse(refused.admitted)
        self.assertEqual(refused.reason, REASON_MALFORMED_FACTS)
        self.assertEqual(refused.selected, ())

        accepted = self.reserve(now_seconds=edge, cooldown_seconds=0)
        self.assertTrue(accepted.ok, accepted.reason)
        self.assertEqual(accepted.reservation, Reservation(edge, edge, 0))

        for overrides in (
            {"now_seconds": edge + 1, "cooldown_seconds": 0},
            {"now_seconds": edge, "cooldown_seconds": 1},
        ):
            with self.subTest(overrides=overrides):
                result = self.reserve(**overrides)
                self.assertFalse(result.ok)
                self.assertEqual(result.reason, REASON_INVALID_REQUEST)
                self.assertFalse(result.changed)

        view = read_reservation(self.root)
        self.assertTrue(view.available)
        self.assertEqual(view.reservation, Reservation(edge, edge, 0))

    def test_an_unsupported_platform_is_refused_without_touching_storage(
        self,
    ) -> None:
        with patch.object(
            worker_reservation, "_SECURE_IO_SUPPORTED", False
        ):
            result = self.reserve(now_seconds=NOW, cooldown_seconds=300)
            view = read_reservation(self.root)

        self.assertFalse(result.ok)
        self.assertEqual(result.reason, REASON_UNSUPPORTED)
        self.assertFalse(self.state_dir().exists())
        self.assertFalse(self.lock_file().exists())
        self.assertFalse(view.available)
        self.assertEqual(view.reason, REASON_UNSUPPORTED)
        self.assertIsNone(view.reservation)

    def test_a_root_outside_a_worktree_is_refused_without_a_lock(self) -> None:
        plain = self.base / "plain"
        plain.mkdir()
        opened, spy_open = self.lock_opens()

        with patch.object(worker_reservation.os, "open", side_effect=spy_open):
            result = self.reserve(
                root=plain, now_seconds=NOW, cooldown_seconds=300
            )

        self.assertFalse(result.ok)
        self.assertEqual(result.reason, REASON_NOT_A_WORKTREE)
        self.assertEqual(opened, [])
        self.assertFalse((plain / LOCK_NAME).exists())
        self.assertFalse(self.state_dir().exists())

    def test_a_root_reached_through_a_symlink_is_refused(self) -> None:
        link = self.base / "link"
        link.symlink_to(self.root)
        opened, spy_open = self.lock_opens()

        with patch.object(worker_reservation.os, "open", side_effect=spy_open):
            result = self.reserve(
                root=link, now_seconds=NOW, cooldown_seconds=300
            )

        self.assertFalse(result.ok)
        self.assertEqual(result.reason, REASON_LOCK_UNAVAILABLE)
        self.assertEqual(opened, [])
        self.assertFalse((link / LOCK_NAME).exists())
        self.assertFalse(self.state_dir().exists())

    def test_a_repository_that_changes_under_the_lock_is_refused(self) -> None:
        real_resolve = worker_reservation._resolve_gitdir
        calls: list[Path] = []

        def flaky_resolve(root: Path):
            calls.append(Path(root))
            if len(calls) == 1:
                return real_resolve(root)
            return (self.base / "other-git-dir", "")

        with patch.object(
            worker_reservation, "_resolve_gitdir", side_effect=flaky_resolve
        ):
            result = self.reserve(now_seconds=NOW, cooldown_seconds=300)

        self.assertFalse(result.ok)
        self.assertEqual(result.reason, REASON_STATE_CHANGED)
        self.assertFalse(result.changed)
        self.assertFalse(self.state_dir().exists())
        self.assertFalse(self.lock_file().exists())

    def test_invalid_root_is_refused_without_touching_storage(self) -> None:
        for root in (None, 123, "", "with\0nul"):
            with self.subTest(root=root):
                result = reserve_cooldown(
                    root,
                    now_seconds=NOW,
                    opt_in=True,
                    route_support=ROUTE_VERIFIED_ASYNC,
                )
                self.assertFalse(result.ok)
                self.assertEqual(result.reason, REASON_INVALID_REQUEST)
                self.assertFalse(self.state_dir().exists())


class ReservationTests(ReservationCase):
    def test_reservation_writes_private_state_and_releases_the_lock(
        self,
    ) -> None:
        result = self.reserve(now_seconds=NOW, cooldown_seconds=300)

        self.assertTrue(result.ok, result.reason)
        self.assertFalse(result.blocked)
        self.assertTrue(result.changed)
        self.assertEqual(result.reason, "")
        self.assertEqual(
            result.reservation,
            Reservation(NOW, NOW + 300, 300),
        )
        self.assertFalse(result.execution_authorization)
        self.assert_content_free(result)

        state = self.state_dir()
        self.assertEqual(stat.S_IMODE(state.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(self.state_file().stat().st_mode), 0o600)
        self.assertFalse(self.lock_file().exists())
        self.assertEqual(self.git("status", "--porcelain"), "")

        raw = self.state_file().read_bytes()
        self.assertNotIn(SENTINEL.encode(), raw)
        self.assertNotIn(str(self.root).encode(), raw)
        payload = json.loads(raw.decode("utf-8"))
        self.assertEqual(
            set(payload),
            {
                "version",
                "reserved_at_seconds",
                "reserved_until_seconds",
                "cooldown_seconds",
            },
        )
        self.assertEqual(payload["reserved_at_seconds"], NOW)

        state_view = read_reservation(self.root)
        self.assertTrue(state_view.available)
        self.assertEqual(state_view.reason, "")
        self.assertEqual(state_view.reservation, result.reservation)

    def test_cooldown_is_inclusive_and_blocks_the_next_window(self) -> None:
        first = self.reserve(now_seconds=NOW, cooldown_seconds=300)
        self.assertTrue(first.ok, first.reason)

        blocked = self.reserve(now_seconds=NOW + 299, cooldown_seconds=300)
        self.assertFalse(blocked.ok)
        self.assertEqual(blocked.reason, REASON_COOLDOWN_ACTIVE)
        self.assertFalse(blocked.changed)
        self.assert_content_free(blocked)
        self.assertFalse(self.lock_file().exists())

        payload = json.loads(self.state_file().read_text(encoding="utf-8"))
        self.assertEqual(payload["reserved_at_seconds"], NOW)

        edge = self.reserve(now_seconds=NOW + 300, cooldown_seconds=300)
        self.assertTrue(edge.ok, edge.reason)
        self.assertEqual(edge.reservation, Reservation(NOW + 300, NOW + 600, 300))
        payload = json.loads(self.state_file().read_text(encoding="utf-8"))
        self.assertEqual(payload["reserved_at_seconds"], NOW + 300)

    def test_a_shorter_requested_cooldown_cannot_shorten_a_recorded_window(
        self,
    ) -> None:
        first = self.reserve(now_seconds=NOW, cooldown_seconds=600)
        self.assertTrue(first.ok, first.reason)

        blocked = self.reserve(now_seconds=NOW + 599, cooldown_seconds=1)
        self.assertFalse(blocked.ok)
        self.assertEqual(blocked.reason, REASON_COOLDOWN_ACTIVE)

        allowed = self.reserve(now_seconds=NOW + 600, cooldown_seconds=1)
        self.assertTrue(allowed.ok, allowed.reason)

        # The recorded window uses the requested cooldown, not the longer
        # value that only widened the comparison against the old window.
        self.assertEqual(
            allowed.reservation, Reservation(NOW + 600, NOW + 601, 1)
        )
        payload = json.loads(self.state_file().read_text(encoding="utf-8"))
        self.assertEqual(payload["cooldown_seconds"], 1)
        self.assertEqual(payload["reserved_until_seconds"], NOW + 601)

    def test_a_longer_requested_cooldown_widens_the_comparison(self) -> None:
        first = self.reserve(now_seconds=NOW, cooldown_seconds=60)
        self.assertTrue(first.ok, first.reason)

        blocked = self.reserve(now_seconds=NOW + 30, cooldown_seconds=600)
        self.assertFalse(blocked.ok)
        self.assertEqual(blocked.reason, REASON_COOLDOWN_ACTIVE)
        payload = json.loads(self.state_file().read_text(encoding="utf-8"))
        self.assertEqual(payload["cooldown_seconds"], 60)

    def test_durable_state_survives_a_restart(self) -> None:
        first = self.reserve(now_seconds=NOW, cooldown_seconds=300)
        self.assertTrue(first.ok, first.reason)

        # A new host process reads the same durable state from disk.
        view = read_reservation(self.root)
        self.assertTrue(view.available)
        self.assertEqual(view.reservation, first.reservation)

        again = self.reserve(now_seconds=NOW + 10, cooldown_seconds=300)
        self.assertFalse(again.ok)
        self.assertEqual(again.reason, REASON_COOLDOWN_ACTIVE)
        self.assertFalse(self.lock_file().exists())

    def test_clock_rollback_fails_closed_and_keeps_the_state(self) -> None:
        first = self.reserve(now_seconds=NOW, cooldown_seconds=300)
        self.assertTrue(first.ok, first.reason)
        before = self.state_file().read_bytes()

        rolled = self.reserve(now_seconds=NOW - 60, cooldown_seconds=300)
        self.assertFalse(rolled.ok)
        self.assertEqual(rolled.reason, REASON_CLOCK_ROLLBACK)
        self.assertFalse(rolled.changed)
        self.assert_content_free(rolled)
        self.assertEqual(self.state_file().read_bytes(), before)
        self.assertFalse(self.lock_file().exists())

    def test_immutable_inputs_stay_pending_and_unchanged(self) -> None:
        source = self.root / "notes.md"
        source.write_text("pending input\n", encoding="utf-8")
        before = source.read_bytes()
        stamp = source.stat().st_mtime_ns

        result = self.reserve(now_seconds=NOW, cooldown_seconds=300)

        self.assertTrue(result.ok, result.reason)
        self.assertFalse(result.execution_authorization)
        self.assertEqual(source.read_bytes(), before)
        self.assertEqual(source.stat().st_mtime_ns, stamp)
        self.assertFalse((self.root / ".projectbrain-private").exists())
        self.assertEqual(self.git("status", "--porcelain"), "?? notes.md")

    def test_state_lives_in_the_git_directory_not_the_worktree(self) -> None:
        result = self.reserve(now_seconds=NOW, cooldown_seconds=300)

        self.assertTrue(result.ok, result.reason)
        self.assertTrue(self.state_file().is_file())
        self.assertFalse((self.root / "projectbrain").exists())
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_a_linked_worktree_keeps_its_own_reservation(self) -> None:
        linked = self.base / "linked"
        self.git("worktree", "add", "-q", "-b", "side", str(linked))

        first = self.reserve(now_seconds=NOW, cooldown_seconds=300)
        self.assertTrue(first.ok, first.reason)

        other = self.reserve(root=linked, now_seconds=NOW, cooldown_seconds=300)
        self.assertTrue(other.ok, other.reason)
        self.assertNotEqual(
            self.state_file().resolve(), self.state_file(linked).resolve()
        )
        self.assertTrue(self.state_file(linked).is_file())

    def test_read_reservation_creates_nothing(self) -> None:
        view = read_reservation(self.root)

        self.assertTrue(view.available)
        self.assertEqual(view.reason, "")
        self.assertIsNone(view.reservation)
        self.assertFalse(self.state_dir().exists())
        self.assertFalse(self.lock_file().exists())
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_read_reservation_outside_a_worktree_is_unavailable(self) -> None:
        plain = self.base / "plain"
        plain.mkdir()

        view = read_reservation(plain)

        self.assertFalse(view.available)
        self.assertEqual(view.reason, worker_reservation.REASON_NOT_A_WORKTREE)


class LockTests(ReservationCase):
    def test_an_existing_cli_lock_blocks_the_reservation(self) -> None:
        lock = self.lock_file()
        payload = "pid=4242\n".encode("ascii")
        lock.write_bytes(payload)
        os.chmod(lock, 0o600)

        result = self.reserve(now_seconds=NOW, cooldown_seconds=300)

        self.assertFalse(result.ok)
        self.assertEqual(result.reason, REASON_LOCK_BUSY)
        self.assertFalse(result.changed)
        self.assert_content_free(result)
        self.assertEqual(lock.read_bytes(), payload)
        self.assertTrue(lock.exists())
        self.assertFalse(self.state_dir().exists())

    def test_a_stale_lock_is_never_reaped(self) -> None:
        lock = self.lock_file()
        lock.write_bytes(b"pid=1\n")
        os.chmod(lock, 0o600)

        for _attempt in range(2):
            result = self.reserve(now_seconds=NOW, cooldown_seconds=300)
            self.assertFalse(result.ok)
            self.assertEqual(result.reason, REASON_LOCK_BUSY)

        self.assertTrue(lock.exists())
        self.assertEqual(lock.read_bytes(), b"pid=1\n")

    def test_simultaneous_contenders_grant_one_reservation(self) -> None:
        contenders = 6
        barrier = threading.Barrier(contenders)
        results: list[object] = []
        guard = threading.Lock()

        def contender() -> None:
            barrier.wait()
            outcome = self.reserve(now_seconds=NOW, cooldown_seconds=300)
            with guard:
                results.append(outcome)

        threads = [
            threading.Thread(target=contender) for _ in range(contenders)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)

        self.assertEqual(len(results), contenders)
        granted = [item for item in results if item.ok]
        self.assertEqual(len(granted), 1)
        for item in results:
            if item.ok:
                continue
            self.assertIn(
                item.reason, {REASON_LOCK_BUSY, REASON_COOLDOWN_ACTIVE}
            )
            self.assertFalse(item.execution_authorization)
        payload = json.loads(self.state_file().read_text(encoding="utf-8"))
        self.assertEqual(payload["reserved_at_seconds"], NOW)
        self.assertFalse(self.lock_file().exists())

    def test_the_lock_is_removed_when_the_reservation_is_cancelled(self) -> None:
        with patch.object(
            worker_reservation,
            "_reserve_under_lock",
            side_effect=KeyboardInterrupt,
        ), self.assertRaises(KeyboardInterrupt):
            self.reserve(now_seconds=NOW, cooldown_seconds=300)

        self.assertFalse(self.lock_file().exists())
        self.assertFalse(self.state_dir().exists())

    def test_the_lock_is_removed_when_the_reservation_fails(self) -> None:
        self.write_state(b"not json")

        result = self.reserve(now_seconds=NOW, cooldown_seconds=300)

        self.assertFalse(result.ok)
        self.assertFalse(self.lock_file().exists())

    def test_a_lock_identity_that_cannot_be_proven_is_left_for_inspection(
        self,
    ) -> None:
        real_open = os.open
        real_fstat = os.fstat
        opened: dict[str, int] = {}

        def spy_open(path, flags, *args, **kwargs):
            fd = real_open(path, flags, *args, **kwargs)
            try:
                name = os.path.basename(os.fspath(path))
            except (TypeError, ValueError):
                name = ""
            if name == LOCK_NAME:
                opened["fd"] = fd
            return fd

        def flaky_fstat(fd):
            if fd == opened.get("fd"):
                raise OSError("boom")
            return real_fstat(fd)

        with patch.object(
            worker_reservation.os, "open", side_effect=spy_open
        ), patch.object(
            worker_reservation.os, "fstat", side_effect=flaky_fstat
        ):
            result = self.reserve(now_seconds=NOW, cooldown_seconds=300)

        self.assertFalse(result.ok)
        self.assertEqual(result.reason, REASON_LOCK_UNAVAILABLE)
        self.assertFalse(result.changed)
        self.assert_content_free(result)
        # The file cannot be shown to be the one this call created, so it is
        # left in place for operator inspection instead of being removed.
        self.assertTrue(self.lock_file().exists())
        self.assertEqual(self.lock_file().read_bytes(), b"")
        self.assertFalse(self.state_dir().exists())

    def test_the_lock_is_private_under_a_restrictive_umask(self) -> None:
        observed: dict[str, int] = {}
        real_reserve = worker_reservation._reserve_under_lock

        def spy(root, gitdir, now_seconds, cooldown_seconds):
            observed["mode"] = stat.S_IMODE(self.lock_file().stat().st_mode)
            return real_reserve(root, gitdir, now_seconds, cooldown_seconds)

        previous = os.umask(0o777)
        try:
            with patch.object(
                worker_reservation,
                "_reserve_under_lock",
                side_effect=spy,
            ):
                result = self.reserve(now_seconds=NOW, cooldown_seconds=300)
            current = os.umask(0o777)
        finally:
            os.umask(previous)

        self.assertTrue(result.ok, result.reason)
        self.assertEqual(observed["mode"], 0o600)
        self.assertEqual(current, 0o777)
        self.assertEqual(
            stat.S_IMODE(self.state_file().stat().st_mode), 0o600
        )


class StateFailureTests(ReservationCase):
    def test_malformed_state_fails_closed_without_replacing_bytes(self) -> None:
        good = {
            "version": worker_reservation.RESERVATION_VERSION,
            "reserved_at_seconds": NOW,
            "reserved_until_seconds": NOW + 300,
            "cooldown_seconds": 300,
        }
        cases: list[tuple[bytes, str]] = [
            (b"", REASON_STATE_MALFORMED),
            (b"{not json", REASON_STATE_MALFORMED),
            (b"[]", REASON_STATE_MALFORMED),
            (b'{"version":1}', REASON_STATE_MALFORMED),
            (
                json.dumps({**good, "extra": 1}, sort_keys=True).encode("utf-8"),
                REASON_STATE_MALFORMED,
            ),
            (
                json.dumps({**good, "version": 99}, sort_keys=True).encode("utf-8"),
                REASON_STATE_VERSION_UNSUPPORTED,
            ),
            (
                json.dumps(
                    {**good, "reserved_at_seconds": "soon"}, sort_keys=True
                ).encode("utf-8"),
                REASON_STATE_MALFORMED,
            ),
            (
                json.dumps(
                    {**good, "reserved_until_seconds": NOW + 1}, sort_keys=True
                ).encode("utf-8"),
                REASON_STATE_MALFORMED,
            ),
            (
                json.dumps(
                    {**good, "secret": SENTINEL}, sort_keys=True
                ).encode("utf-8"),
                REASON_STATE_MALFORMED,
            ),
            (
                json.dumps(good, sort_keys=True, separators=(",", ":"))
                .replace('"version":1', '"version":1,"version":1', 1)
                .encode("utf-8"),
                REASON_STATE_MALFORMED,
            ),
        ]
        for data, reason in cases:
            with self.subTest(data=data[:48]):
                target = self.write_state(data)
                result = self.reserve(now_seconds=NOW + 10_000, cooldown_seconds=300)
                self.assertFalse(result.ok)
                self.assertFalse(result.changed)
                self.assertEqual(result.reason, reason)
                self.assert_content_free(result)
                self.assertEqual(target.read_bytes(), data)
                self.assertFalse(self.lock_file().exists())

    def test_non_private_state_is_refused_without_repair(self) -> None:
        target = self.write_state(b"{}", mode=0o644)

        result = self.reserve(now_seconds=NOW, cooldown_seconds=300)

        self.assertFalse(result.ok)
        self.assertEqual(result.reason, REASON_STATE_UNAVAILABLE)
        self.assertEqual(
            stat.S_IMODE(target.stat().st_mode), 0o644
        )
        self.assertEqual(target.read_bytes(), b"{}")
        self.assertFalse(self.lock_file().exists())

    def test_a_symlinked_state_file_is_not_followed(self) -> None:
        state = self.state_dir()
        state.mkdir(parents=True, exist_ok=True)
        os.chmod(state, 0o700)
        target = self.base / "outside.json"
        target.write_bytes(b"{}")
        link = self.state_file()
        os.symlink(target, link)

        result = self.reserve(now_seconds=NOW, cooldown_seconds=300)

        self.assertFalse(result.ok)
        self.assertEqual(result.reason, REASON_STATE_UNAVAILABLE)
        self.assertEqual(target.read_bytes(), b"{}")
        self.assertTrue(link.is_symlink())
        self.assertFalse(self.lock_file().exists())

    def test_an_oversized_state_file_is_refused(self) -> None:
        target = self.write_state(b"{" + b"x" * 8192)

        result = self.reserve(now_seconds=NOW, cooldown_seconds=300)

        self.assertFalse(result.ok)
        self.assertEqual(result.reason, REASON_STATE_UNAVAILABLE)
        self.assertEqual(target.stat().st_size, 8193)
        self.assertFalse(self.lock_file().exists())

    def test_a_failed_replace_preserves_the_previous_state(self) -> None:
        first = self.reserve(now_seconds=NOW, cooldown_seconds=300)
        self.assertTrue(first.ok, first.reason)
        before = self.state_file().read_bytes()

        with patch.object(
            worker_reservation.os, "replace", side_effect=OSError("boom")
        ):
            result = self.reserve(now_seconds=NOW + 1000, cooldown_seconds=300)

        self.assertFalse(result.ok)
        self.assertEqual(result.reason, REASON_WRITE_FAILED)
        self.assertFalse(result.changed)
        self.assert_content_free(result)
        self.assertEqual(self.state_file().read_bytes(), before)
        self.assertEqual(
            sorted(path.name for path in self.state_dir().iterdir()),
            ["worker-reservation.json"],
        )
        self.assertFalse(self.lock_file().exists())

    def test_a_failed_file_fsync_preserves_the_previous_state(self) -> None:
        first = self.reserve(now_seconds=NOW, cooldown_seconds=300)
        self.assertTrue(first.ok, first.reason)
        before = self.state_file().read_bytes()
        real_fsync = os.fsync

        def flaky_fsync(fd: int) -> None:
            try:
                info = os.fstat(fd)
            except OSError:
                info = None
            if info is not None and stat.S_ISREG(info.st_mode):
                raise OSError("boom")
            return real_fsync(fd)

        with patch.object(
            worker_reservation.os, "fsync", side_effect=flaky_fsync
        ):
            result = self.reserve(now_seconds=NOW + 1000, cooldown_seconds=300)

        self.assertFalse(result.ok)
        self.assertEqual(result.reason, REASON_WRITE_FAILED)
        self.assertFalse(result.changed)
        self.assertFalse(result.execution_authorization)
        self.assertEqual(self.state_file().read_bytes(), before)
        self.assertEqual(
            sorted(path.name for path in self.state_dir().iterdir()),
            ["worker-reservation.json"],
        )
        self.assertFalse(self.lock_file().exists())

    def test_a_failed_directory_fsync_after_the_replace_is_reported(self) -> None:
        first = self.reserve(now_seconds=NOW, cooldown_seconds=300)
        self.assertTrue(first.ok, first.reason)
        state = self.state_dir()
        inode = state.stat().st_ino
        real_fsync = os.fsync

        def flaky_fsync(fd: int) -> None:
            try:
                info = os.fstat(fd)
            except OSError:
                info = None
            if info is not None and info.st_ino == inode:
                raise OSError("boom")
            return real_fsync(fd)

        with patch.object(
            worker_reservation.os, "fsync", side_effect=flaky_fsync
        ):
            result = self.reserve(now_seconds=NOW + 1000, cooldown_seconds=300)

        self.assertFalse(result.ok)
        self.assertEqual(result.reason, REASON_WRITE_FAILED)
        self.assertTrue(result.changed)
        self.assertFalse(result.execution_authorization)
        self.assertFalse(self.lock_file().exists())
        # The rename happened: the entry was replaced, the replacement is
        # not known to be durable, and the previous bytes are gone.
        payload = json.loads(self.state_file().read_text(encoding="utf-8"))
        self.assertEqual(payload["reserved_at_seconds"], NOW + 1000)

    def test_a_cancellation_after_the_replace_propagates(self) -> None:
        first = self.reserve(now_seconds=NOW, cooldown_seconds=300)
        self.assertTrue(first.ok, first.reason)
        state = self.state_dir()
        inode = state.stat().st_ino
        real_fsync = os.fsync

        def interrupt_fsync(fd: int) -> None:
            try:
                info = os.fstat(fd)
            except OSError:
                info = None
            if info is not None and info.st_ino == inode:
                raise KeyboardInterrupt
            return real_fsync(fd)

        with patch.object(
            worker_reservation.os, "fsync", side_effect=interrupt_fsync
        ), self.assertRaises(KeyboardInterrupt):
            self.reserve(now_seconds=NOW + 1000, cooldown_seconds=300)

        # The cancellation is not swallowed, the lock is released, and the
        # state may already have been replaced: the caller has to re-read it.
        self.assertFalse(self.lock_file().exists())
        payload = json.loads(self.state_file().read_text(encoding="utf-8"))
        self.assertEqual(payload["reserved_at_seconds"], NOW + 1000)
        view = read_reservation(self.root)
        self.assertTrue(view.available)
        self.assertEqual(view.reservation, Reservation(NOW + 1000, NOW + 1300, 300))

    def test_only_the_own_temporary_file_is_removed(self) -> None:
        state = self.state_dir()
        state.mkdir(parents=True, exist_ok=True)
        os.chmod(state, 0o700)
        decoy = state / ".worker-reservation-crashed.tmp"
        decoy.write_bytes((SENTINEL + " interrupted").encode("utf-8"))
        os.chmod(decoy, 0o600)

        result = self.reserve(now_seconds=NOW, cooldown_seconds=300)

        self.assertTrue(result.ok, result.reason)
        self.assertEqual(
            decoy.read_bytes(), (SENTINEL + " interrupted").encode("utf-8")
        )
        self.assertEqual(
            sorted(path.name for path in self.state_dir().iterdir()),
            [".worker-reservation-crashed.tmp", "worker-reservation.json"],
        )


class DescriptorLifecycleTests(ReservationCase):
    """An interruption never leaks a descriptor and never unlinks blindly."""

    def interrupt_reserve(
        self,
        function,
        needle: str,
        *,
        now_seconds: int = NOW,
        pre_reserve: bool = False,
    ) -> DescriptorSpy:
        if pre_reserve:
            first = self.reserve(now_seconds=NOW, cooldown_seconds=300)
            self.assertTrue(first.ok, first.reason)
        spy = DescriptorSpy()
        interrupt = InterruptAtLine(function, needle)
        with (
            patch.object(worker_reservation.os, "open", side_effect=spy.open),
            patch.object(worker_reservation.os, "close", side_effect=spy.close),
            interrupt,
            self.assertRaises(KeyboardInterrupt),
        ):
            self.reserve(now_seconds=now_seconds, cooldown_seconds=300)
        self.assertTrue(interrupt.fired, f"no line event at {needle!r}")
        return spy

    def interrupt_after_open_reserve(
        self,
        match,
        *,
        now_seconds: int = NOW,
        pre_reserve: bool = False,
    ) -> DescriptorSpy:
        if pre_reserve:
            first = self.reserve(now_seconds=NOW, cooldown_seconds=300)
            self.assertTrue(first.ok, first.reason)
        interrupt = InterruptAfterOpen(match)
        spy = DescriptorSpy(on_open=interrupt.arm)
        with (
            patch.object(worker_reservation.os, "open", side_effect=spy.open),
            patch.object(worker_reservation.os, "close", side_effect=spy.close),
            interrupt,
            self.assertRaises(KeyboardInterrupt),
        ):
            self.reserve(now_seconds=now_seconds, cooldown_seconds=300)
        self.assertTrue(interrupt.fired, "no line event after the open")
        return spy

    def interrupt_after_close_reserve(
        self,
        match,
        unrelated: Path,
        *,
        now_seconds: int = NOW,
        pre_reserve: bool = False,
    ) -> tuple[DescriptorSpy, InterruptAfterClose]:
        if pre_reserve:
            first = self.reserve(now_seconds=NOW, cooldown_seconds=300)
            self.assertTrue(first.ok, first.reason)
        interrupt = InterruptAfterClose(match, unrelated)
        spy = DescriptorSpy(on_close=interrupt.arm)
        interrupt.spy = spy
        with (
            patch.object(worker_reservation.os, "open", side_effect=spy.open),
            patch.object(worker_reservation.os, "close", side_effect=spy.close),
            interrupt,
            self.assertRaises(KeyboardInterrupt),
        ):
            self.reserve(now_seconds=now_seconds, cooldown_seconds=300)
        self.assertTrue(interrupt.fired, "no line event after the close")
        return spy, interrupt

    def test_an_unrelated_file_survives_the_temporary_close_boundary(
        self,
    ) -> None:
        first = self.reserve(now_seconds=NOW, cooldown_seconds=300)
        self.assertTrue(first.ok, first.reason)
        unrelated = self.base / "unrelated.bin"
        unrelated.write_bytes(b"")

        spy, interrupt = self.interrupt_after_close_reserve(
            lambda fd, name: name.endswith(".tmp"),
            unrelated,
            now_seconds=NOW + 1000,
        )

        fd = interrupt.unrelated_fd
        self.assertIsNotNone(fd)
        self.addCleanup(quiet_close, fd)
        # The freed number was reused by the unrelated file, and the module's
        # cleanup did not close that number a second time.
        self.assertNotIn(fd, spy.close_calls[interrupt.marker:])
        os.pwrite(fd, b"alive", 0)
        self.assertEqual(unrelated.read_bytes(), b"alive")
        # The interrupt fired after the durable replacement, so the new
        # window is in place and the lock was released.
        view = read_reservation(self.root)
        self.assertTrue(view.available)
        self.assertEqual(
            view.reservation, Reservation(NOW + 1000, NOW + 1300, 300)
        )
        self.assertFalse(self.lock_file().exists())

    def test_an_unrelated_file_survives_the_directory_transfer_boundary(
        self,
    ) -> None:
        unrelated = self.base / "unrelated.bin"
        unrelated.write_bytes(b"")

        spy, interrupt = self.interrupt_after_close_reserve(
            lambda fd, name: name == "", unrelated
        )

        fd = interrupt.unrelated_fd
        self.assertIsNotNone(fd)
        self.addCleanup(quiet_close, fd)
        # The freed parent number was reused by the unrelated file, and the
        # transfer handler did not close that number a second time.
        self.assertNotIn(fd, spy.close_calls[interrupt.marker:])
        os.pwrite(fd, b"alive", 0)
        self.assertEqual(unrelated.read_bytes(), b"alive")
        self.assertFalse(self.lock_file().exists())
        self.assertFalse(self.state_dir().exists())

    def test_an_unrelated_file_survives_the_child_mismatch_close_boundary(
        self,
    ) -> None:
        unrelated = self.base / "unrelated.bin"
        unrelated.write_bytes(b"")
        parent = os.open(self.base, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, parent)
        real_fstat = os.fstat

        def mismatched_fstat(fd: int):
            info = real_fstat(fd)
            return os.stat_result((
                info.st_mode,
                info.st_ino + 1,
                info.st_dev,
                info.st_nlink,
                info.st_uid,
                info.st_gid,
                info.st_size,
                info.st_atime,
                info.st_mtime,
                info.st_ctime,
            ))

        interrupt = InterruptAfterClose(
            lambda fd, name: name == self.root.name, unrelated
        )
        spy = DescriptorSpy(on_close=interrupt.arm)
        interrupt.spy = spy
        with (
            patch.object(worker_reservation.os, "open", side_effect=spy.open),
            patch.object(worker_reservation.os, "close", side_effect=spy.close),
            patch.object(
                worker_reservation.os, "fstat", side_effect=mismatched_fstat
            ),
            interrupt,
            self.assertRaises(KeyboardInterrupt),
        ):
            worker_reservation._open_directory_child(
                parent, self.root.name
            )

        fd = interrupt.unrelated_fd
        self.assertIsNotNone(fd)
        self.addCleanup(quiet_close, fd)
        # The identity mismatch closed the child; the interrupt came after and
        # the cleanup did not close the reused number a second time.
        self.assertNotIn(fd, spy.close_calls[interrupt.marker:])
        os.pwrite(fd, b"alive", 0)
        self.assertEqual(unrelated.read_bytes(), b"alive")

    def test_an_interruption_right_after_the_lock_fd_assignment(self) -> None:
        spy = self.interrupt_after_open_reserve(
            lambda name: name == LOCK_NAME
        )

        lock_fds = spy.fds_named(LOCK_NAME)
        self.assertEqual(len(lock_fds), 1)
        spy.assert_all_closed(self)
        # The identity was never proven, so the empty lock is left for the
        # operator instead of being unlinked.
        self.assertTrue(self.lock_file().exists())
        self.assertEqual(self.lock_file().read_bytes(), b"")
        self.assertFalse(self.state_dir().exists())

    def test_an_interruption_at_the_lock_fd_line_closes_it(self) -> None:
        spy = self.interrupt_reserve(
            worker_reservation.reserve_cooldown, "identity = os.fstat(fd)"
        )

        lock_fds = spy.fds_named(LOCK_NAME)
        self.assertEqual(len(lock_fds), 1)
        spy.assert_all_closed(self)
        self.assertTrue(self.lock_file().exists())
        self.assertEqual(self.lock_file().read_bytes(), b"")
        self.assertFalse(self.state_dir().exists())

    def test_an_interruption_right_after_the_child_fd_assignment(self) -> None:
        spy = self.interrupt_after_open_reserve(
            lambda name: name == self.gitdir().name
        )

        spy.assert_all_closed(self)
        self.assertFalse(self.lock_file().exists())
        self.assertFalse(self.state_dir().exists())

    def test_an_interruption_right_after_the_state_file_fd_assignment(
        self,
    ) -> None:
        spy = self.interrupt_after_open_reserve(
            lambda name: name == self.state_file().name,
            now_seconds=NOW + 1000,
            pre_reserve=True,
        )

        spy.assert_all_closed(self)
        self.assertFalse(self.lock_file().exists())
        view = read_reservation(self.root)
        self.assertTrue(view.available)
        self.assertEqual(view.reservation, Reservation(NOW, NOW + 300, 300))

    def test_an_interruption_at_the_child_return_closes_both_descriptors(
        self,
    ) -> None:
        spy = self.interrupt_reserve(
            worker_reservation._open_absolute_directory, "if child is None:"
        )

        # The parent, the child the lookup just returned and the project lock
        # are all closed, and nothing is written.
        spy.assert_all_closed(self)
        self.assertFalse(self.lock_file().exists())
        self.assertFalse(self.state_dir().exists())

    def test_an_interruption_at_the_child_open_closes_it(self) -> None:
        spy = self.interrupt_reserve(
            worker_reservation._open_directory_child,
            "opened = os.fstat(child)",
        )

        spy.assert_all_closed(self)
        self.assertFalse(self.lock_file().exists())
        self.assertFalse(self.state_dir().exists())

    def test_an_interruption_right_after_the_temporary_fd_assignment(
        self,
    ) -> None:
        first = self.reserve(now_seconds=NOW, cooldown_seconds=300)
        self.assertTrue(first.ok, first.reason)
        before = self.state_file().read_bytes()
        spy = self.interrupt_after_open_reserve(
            lambda name: name.endswith(".tmp"),
            now_seconds=NOW + 1000,
        )

        temp_fds = [
            fd for fd, name in spy.opened.items() if name.endswith(".tmp")
        ]
        self.assertEqual(len(temp_fds), 1)
        spy.assert_all_closed(self)
        self.assertEqual(self.state_file().read_bytes(), before)
        self.assertEqual(
            sorted(path.name for path in self.state_dir().iterdir()),
            ["worker-reservation.json"],
        )
        self.assertFalse(self.lock_file().exists())

    def test_an_interruption_at_the_temporary_fd_line_removes_the_file(
        self,
    ) -> None:
        first = self.reserve(now_seconds=NOW, cooldown_seconds=300)
        self.assertTrue(first.ok, first.reason)
        before = self.state_file().read_bytes()
        spy = self.interrupt_reserve(
            worker_reservation._write_state_atomic,
            "os.fchmod(fd, 0o600)",
            now_seconds=NOW + 1000,
        )

        temp_fds = [
            fd for fd, name in spy.opened.items() if name.endswith(".tmp")
        ]
        self.assertEqual(len(temp_fds), 1)
        spy.assert_all_closed(self)
        self.assertEqual(self.state_file().read_bytes(), before)
        self.assertEqual(
            sorted(path.name for path in self.state_dir().iterdir()),
            ["worker-reservation.json"],
        )
        self.assertFalse(self.lock_file().exists())

    def test_an_interruption_on_the_temporary_success_return_leaks_nothing(
        self,
    ) -> None:
        spy = self.interrupt_reserve(
            worker_reservation._write_state_atomic,
            'return True, True, ""',
        )

        spy.assert_all_closed(self)
        self.assertFalse(self.lock_file().exists())
        view = read_reservation(self.root)
        self.assertTrue(view.available)
        self.assertEqual(view.reservation, Reservation(NOW, NOW + 300, 300))

    def test_an_interruption_at_the_state_file_fd_line_closes_it(self) -> None:
        spy = self.interrupt_reserve(
            worker_reservation._read_private_file,
            "before = os.fstat(fd)",
            now_seconds=NOW + 1000,
            pre_reserve=True,
        )

        spy.assert_all_closed(self)
        self.assertFalse(self.lock_file().exists())

    def test_an_interruption_at_the_state_directory_handoff_closes_it(
        self,
    ) -> None:
        spy = self.interrupt_reserve(
            worker_reservation._ensure_state_directory,
            'return state_fd, ""',
        )

        spy.assert_all_closed(self)
        self.assertFalse(self.lock_file().exists())

    def test_a_cancellation_at_the_lock_identity_leaves_a_stale_lock(self) -> None:
        spy = DescriptorSpy()
        real_fstat = os.fstat

        def interrupt_fstat(fd: int):
            if spy.opened.get(fd) == LOCK_NAME:
                raise KeyboardInterrupt
            return real_fstat(fd)

        with (
            patch.object(worker_reservation.os, "open", side_effect=spy.open),
            patch.object(worker_reservation.os, "close", side_effect=spy.close),
            patch.object(
                worker_reservation.os, "fstat", side_effect=interrupt_fstat
            ),
            self.assertRaises(KeyboardInterrupt),
        ):
            self.reserve(now_seconds=NOW, cooldown_seconds=300)

        lock_fds = spy.fds_named(LOCK_NAME)
        self.assertEqual(len(lock_fds), 1)
        # The descriptor is closed even though the call was interrupted.
        self.assertIn(lock_fds[0], spy.closed)
        self.assertFalse(spy.is_open(lock_fds[0]))
        # The identity was never proven, so the lock is left for the operator
        # instead of risking the removal of somebody else's file.
        self.assertTrue(self.lock_file().exists())
        self.assertEqual(self.lock_file().read_bytes(), b"")
        self.assertFalse(self.state_dir().exists())

    def test_a_cancellation_inside_the_lock_creation_leaves_the_lock(
        self,
    ) -> None:
        real_open = os.open
        captured: dict[str, int] = {}

        def interrupting_open(path, flags, *args, **kwargs):
            fd = real_open(path, flags, *args, **kwargs)
            try:
                name = os.path.basename(os.fspath(path))
            except (TypeError, ValueError):
                name = ""
            if name == LOCK_NAME:
                captured["fd"] = fd
                raise KeyboardInterrupt
            return fd

        def cleanup() -> None:
            try:
                os.close(captured["fd"])
            except OSError:
                pass

        with (
            patch.object(
                worker_reservation.os, "open", side_effect=interrupting_open
            ),
            self.assertRaises(KeyboardInterrupt),
        ):
            self.reserve(now_seconds=NOW, cooldown_seconds=300)

        self.addCleanup(cleanup)
        # The descriptor was never returned, so the module cannot close it
        # and cannot prove the inode of the file it created.
        self.assertTrue(self.lock_file().exists())
        self.assertEqual(self.lock_file().read_bytes(), b"")
        self.assertFalse(self.state_dir().exists())

    def test_a_cancellation_at_the_temporary_file_keeps_the_previous_state(
        self,
    ) -> None:
        first = self.reserve(now_seconds=NOW, cooldown_seconds=300)
        self.assertTrue(first.ok, first.reason)
        before = self.state_file().read_bytes()
        spy = DescriptorSpy()
        real_fsync = os.fsync

        def interrupt_fsync(fd: int) -> None:
            try:
                info = os.fstat(fd)
            except OSError:
                info = None
            if info is not None and stat.S_ISREG(info.st_mode):
                raise KeyboardInterrupt
            return real_fsync(fd)

        with (
            patch.object(worker_reservation.os, "open", side_effect=spy.open),
            patch.object(worker_reservation.os, "close", side_effect=spy.close),
            patch.object(
                worker_reservation.os, "fsync", side_effect=interrupt_fsync
            ),
            self.assertRaises(KeyboardInterrupt),
        ):
            self.reserve(now_seconds=NOW + 1000, cooldown_seconds=300)

        temp_fds = [
            fd for fd, name in spy.opened.items() if name.endswith(".tmp")
        ]
        self.assertEqual(len(temp_fds), 1)
        # The temporary descriptor is closed and its file is removed.
        self.assertIn(temp_fds[0], spy.closed)
        self.assertFalse(spy.is_open(temp_fds[0]))
        self.assertEqual(self.state_file().read_bytes(), before)
        self.assertEqual(
            sorted(path.name for path in self.state_dir().iterdir()),
            ["worker-reservation.json"],
        )
        self.assertFalse(self.lock_file().exists())

    def test_a_cancellation_inside_the_temporary_creation_leaves_the_file(
        self,
    ) -> None:
        first = self.reserve(now_seconds=NOW, cooldown_seconds=300)
        self.assertTrue(first.ok, first.reason)
        before = self.state_file().read_bytes()
        real_open = os.open
        captured: dict[str, int] = {}

        def interrupting_open(path, flags, *args, **kwargs):
            fd = real_open(path, flags, *args, **kwargs)
            try:
                name = os.path.basename(os.fspath(path))
            except (TypeError, ValueError):
                name = ""
            if name.endswith(".tmp"):
                captured["fd"] = fd
                raise KeyboardInterrupt
            return fd

        def cleanup() -> None:
            try:
                os.close(captured["fd"])
            except OSError:
                pass

        with (
            patch.object(
                worker_reservation.os, "open", side_effect=interrupting_open
            ),
            self.assertRaises(KeyboardInterrupt),
        ):
            self.reserve(now_seconds=NOW + 1000, cooldown_seconds=300)

        self.addCleanup(cleanup)
        # The temporary file was created but never handed over, so its inode
        # was never proven and it is not removed.
        leftovers = [
            path
            for path in self.state_dir().iterdir()
            if path.name.endswith(".tmp")
        ]
        self.assertEqual(len(leftovers), 1)
        self.assertEqual(self.state_file().read_bytes(), before)
        self.assertFalse(self.lock_file().exists())


class BoundaryTests(ReservationCase):
    def test_a_restrictive_umask_does_not_change_the_new_entries(self) -> None:
        previous = os.umask(0o777)
        try:
            result = self.reserve(now_seconds=NOW, cooldown_seconds=300)
            observed = os.umask(0o777)
        finally:
            os.umask(previous)

        self.assertTrue(result.ok, result.reason)
        self.assertEqual(observed, 0o777)
        self.assertEqual(
            stat.S_IMODE(self.state_dir().stat().st_mode), 0o700
        )
        self.assertEqual(
            stat.S_IMODE(self.state_file().stat().st_mode), 0o600
        )

    def test_the_module_never_changes_the_process_umask(self) -> None:
        source = Path(worker_reservation.__file__).read_text(encoding="utf-8")
        self.assertNotIn("os.umask", source)

    def test_the_module_starts_no_harness_or_detached_process(self) -> None:
        source = Path(worker_reservation.__file__).read_text(encoding="utf-8")
        for forbidden in (
            "Popen",
            "os.fork",
            "start_new_session",
            "threading",
            "Timer",
            "socket",
            "urllib",
            "requests",
            "opencode",
            "hermes",
            "claude",
        ):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, source)

    def test_the_module_does_not_use_an_advisory_lock(self) -> None:
        source = Path(worker_reservation.__file__).read_text(encoding="utf-8")
        self.assertNotIn("fcntl", source)

    def test_the_module_uses_the_shared_cli_lock_name(self) -> None:
        from projectbrain import curation, repository

        self.assertEqual(LOCK_NAME, ".projectbrain.lock")
        self.assertEqual(LOCK_NAME, repository.CURATION_LOCK)
        self.assertEqual(LOCK_NAME, curation.CURATION_LOCK)
        self.assertIs(curation.curation_lock, repository.curation_lock)

        with repository.curation_lock(self.root):
            lock = self.lock_file()
            self.assertTrue(lock.is_file())
            blocked = self.reserve(now_seconds=NOW, cooldown_seconds=300)
            self.assertTrue(blocked.blocked)
            self.assertEqual(blocked.reason, REASON_LOCK_BUSY)
            self.assertTrue(lock.is_file())
        self.assertFalse(lock.exists())

        repository.initialize(self.root, repository.Config())
        calls: list[Path] = []
        real_lock = repository.curation_lock

        def spy(root: Path):
            calls.append(root)
            return real_lock(root)

        with patch.object(repository, "curation_lock", side_effect=spy):
            receipt = repository.capture(self.root, "Approved summary", [])
        self.assertEqual(calls, [self.root])
        self.assertTrue(receipt.is_file())
        self.assertFalse((self.root / LOCK_NAME).exists())

    def test_a_reservation_is_never_execution_authorization(self) -> None:
        granted = self.reserve(now_seconds=NOW, cooldown_seconds=300)
        refused = self.reserve(now_seconds=NOW, cooldown_seconds=300)

        self.assertTrue(granted.ok)
        self.assertFalse(refused.ok)
        self.assertFalse(granted.execution_authorization)
        self.assertFalse(refused.execution_authorization)
        self.assertFalse(
            granted.manifest()["execution_authorization"]
        )
        self.assertFalse(
            refused.manifest()["execution_authorization"]
        )


if __name__ == "__main__":
    unittest.main()

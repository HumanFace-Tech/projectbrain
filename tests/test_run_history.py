from __future__ import annotations

import dataclasses
import fcntl
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from projectbrain import run_history
from projectbrain.run_history import (
    MAX_HISTORY_BYTES,
    MAX_SAMPLES,
    MIN_COMPARABLE_SAMPLES,
    OUTCOMES,
    RunHistory,
    RunRecord,
    RunSample,
    duration_estimate,
    read_run_history,
    record_run,
)

SENTINEL = "RAW-PRIVATE-SENTINEL"
BASE_MS = 1_700_000_000_000


class RunHistoryCase(unittest.TestCase):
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

    def history_file(self, root: Path | None = None) -> Path:
        return self.state_dir(root) / "run-history.json"

    def lock_file(self, root: Path | None = None) -> Path:
        return self.state_dir(root) / "run-history.lock"

    def record_payload(
        self,
        *,
        outcome: str = "success",
        scope: str = "inbox",
        started: int = BASE_MS,
        duration: int = 10,
        input_count: int = 1,
        run_id: str | None = None,
    ) -> dict[str, object]:
        return {
            "run_id": run_id or ("run-" + "a" * 32),
            "outcome": outcome,
            "scope": scope,
            "started_at_ms": started,
            "ended_at_ms": started + duration,
            "duration_ms": duration,
            "input_count": input_count,
        }

    def valid_payload(
        self,
        *,
        record: dict[str, object] | None = None,
        counts: dict[str, int] | None = None,
        samples: list[dict[str, object]] | None = None,
        latest_success: bool = True,
        latest_partial: bool = False,
    ) -> dict[str, object]:
        entry = self.record_payload() if record is None else record
        totals = {name: 0 for name in OUTCOMES}
        totals[str(entry["outcome"])] = 1
        if counts:
            totals.update(counts)
        if samples is None:
            samples = (
                [
                    {
                        "scope": entry["scope"],
                        "input_count": entry["input_count"],
                        "duration_ms": entry["duration_ms"],
                    }
                ]
                if totals.get("success", 0) > 0
                else []
            )
        partial = None
        if latest_partial:
            partial = {**entry, "outcome": "partial"}
            totals["partial"] = max(totals.get("partial", 0), 1)
        return {
            "version": run_history.HISTORY_VERSION,
            "latest_attempt": entry,
            "latest_success": entry if latest_success else None,
            "latest_partial": partial,
            "outcome_counts": totals,
            "samples": samples,
        }

    def encode(self, payload: object) -> bytes:
        return json.dumps(
            payload, ensure_ascii=True, sort_keys=True
        ).encode("utf-8")

    def write_history(
        self,
        payload: object,
        root: Path | None = None,
        mode: int = 0o600,
    ) -> Path:
        state = self.state_dir(root)
        state.mkdir(parents=True, exist_ok=True)
        os.chmod(state, 0o700)
        target = self.history_file(root)
        target.write_bytes(
            payload if isinstance(payload, bytes) else self.encode(payload)
        )
        os.chmod(target, mode)
        return target

    def write_lock(self, root: Path | None = None, mode: int = 0o600) -> Path:
        state = self.state_dir(root)
        state.mkdir(parents=True, exist_ok=True)
        os.chmod(state, 0o700)
        target = self.lock_file(root)
        target.write_bytes(b"")
        os.chmod(target, mode)
        return target

    def snapshot(self, path: Path) -> dict[str, tuple]:
        if path.is_symlink():
            return {".": ("symlink", os.readlink(path))}
        if not path.exists():
            return {}
        entries: dict[str, tuple] = {}
        for item in sorted(path.rglob("*")):
            name = item.relative_to(path).as_posix()
            info = item.lstat()
            if stat.S_ISLNK(info.st_mode):
                entries[name] = ("symlink", os.readlink(item))
            elif stat.S_ISDIR(info.st_mode):
                entries[name] = (
                    "dir",
                    stat.S_IMODE(info.st_mode),
                    info.st_mtime_ns,
                )
            else:
                entries[name] = (
                    "file",
                    item.read_bytes(),
                    stat.S_IMODE(info.st_mode),
                    info.st_mtime_ns,
                )
        return entries

    def record(
        self,
        root: Path | None = None,
        *,
        outcome: str = "success",
        scope: str = "inbox",
        started: int = BASE_MS,
        duration: int = 10,
        input_count: int = 1,
    ):
        target = self.root if root is None else root
        return record_run(
            target,
            outcome=outcome,
            scope=scope,
            started_at_ms=started,
            ended_at_ms=started + duration,
            input_count=input_count,
        )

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


class PublicationTests(RunHistoryCase):
    def test_success_records_private_state_and_returns_record(self) -> None:
        result = self.record()
        self.assertTrue(result.ok)
        self.assertFalse(result.blocked)
        self.assertTrue(result.changed)
        self.assertEqual(result.reason, "")
        self.assertIsNotNone(result.record)
        self.assertRegex(result.record.run_id, r"^run-[0-9a-f]{32}$")
        self.assertEqual(result.record.outcome, "success")
        self.assertEqual(result.record.scope, "inbox")
        self.assertEqual(result.record.duration_ms, 10)
        self.assertEqual(result.record.input_count, 1)
        self.assert_content_free(result)

        state = self.state_dir()
        self.assertEqual(stat.S_IMODE(state.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(self.history_file().stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.lock_file().stat().st_mode), 0o600)
        self.assertEqual(
            sorted(path.name for path in state.iterdir()),
            ["run-history.json", "run-history.lock"],
        )
        raw = self.history_file().read_bytes()
        self.assertNotIn(SENTINEL.encode(), raw)
        self.assertNotIn(str(self.root).encode(), raw)
        self.assertNotIn(str(self.base).encode(), raw)
        payload = json.loads(raw.decode("utf-8"))
        self.assertEqual(
            set(payload),
            {
                "version",
                "latest_attempt",
                "latest_success",
                "latest_partial",
                "outcome_counts",
                "samples",
            },
        )
        self.assertEqual(self.git("status", "--porcelain"), "")

        history = read_run_history(self.root)
        self.assertTrue(history.available)
        self.assertEqual(history.latest_attempt, result.record)
        self.assertEqual(history.latest_success, result.record)
        self.assertIsNone(history.latest_partial)
        self.assertEqual(history.outcome_counts["success"], 1)
        self.assertEqual(history.samples, (RunSample("inbox", 1, 10),))
        self.assertTrue(history.lock_present)
        self.assertFalse(history.authentic)

    def test_sequence_tracks_latest_attempt_success_partial_and_counts(
        self,
    ) -> None:
        first = self.record(outcome="success", duration=10)
        self.assertTrue(first.ok)
        partial = self.record(outcome="partial", duration=20, started=BASE_MS + 100)
        self.assertTrue(partial.ok)
        failure = self.record(outcome="failure", duration=30, started=BASE_MS + 200)
        self.assertTrue(failure.ok)
        second = self.record(outcome="success", duration=40, started=BASE_MS + 300)
        self.assertTrue(second.ok)

        history = read_run_history(self.root)
        self.assertTrue(history.available)
        self.assertEqual(history.latest_attempt, second.record)
        self.assertEqual(history.latest_success, second.record)
        self.assertEqual(history.latest_partial, partial.record)
        self.assertEqual(
            history.outcome_counts,
            {"success": 2, "partial": 1, "failure": 1, "cancelled": 0},
        )
        self.assertEqual(
            history.samples,
            (
                RunSample("inbox", 1, 10),
                RunSample("inbox", 1, 40),
            ),
        )

        cancelled = self.record(
            outcome="cancelled", duration=5, started=BASE_MS + 400
        )
        self.assertTrue(cancelled.ok)
        history = read_run_history(self.root)
        self.assertEqual(history.latest_attempt, cancelled.record)
        self.assertEqual(history.latest_success, second.record)
        self.assertEqual(history.latest_partial, partial.record)
        self.assertEqual(history.outcome_counts["cancelled"], 1)
        self.assertEqual(len(history.samples), 2)

    def test_invalid_inputs_refused_without_touching_storage(self) -> None:
        cases = [
            ({"outcome": SENTINEL}, "run outcome is not supported"),
            ({"outcome": "unknown"}, "run outcome is not supported"),
            ({"scope": SENTINEL}, "run scope is not supported"),
            ({"scope": "nowhere"}, "run scope is not supported"),
            ({"input_count": -1}, "input count is invalid"),
            ({"input_count": True}, "input count is invalid"),
            ({"input_count": 1_000_000_001}, "input count is invalid"),
            (
                {"started_at_ms": -1, "ended_at_ms": 0},
                "attempt timestamps are invalid",
            ),
            (
                {"started_at_ms": 10, "ended_at_ms": 9},
                "attempt timestamps are invalid",
            ),
            (
                {"started_at_ms": True, "ended_at_ms": 10},
                "attempt timestamps are invalid",
            ),
            (
                {
                    "started_at_ms": 0,
                    "ended_at_ms": 253_402_300_800_000,
                },
                "attempt timestamps are invalid",
            ),
        ]
        for overrides, reason in cases:
            with self.subTest(overrides=overrides):
                params = {
                    "outcome": "success",
                    "scope": "inbox",
                    "started_at_ms": BASE_MS,
                    "ended_at_ms": BASE_MS + 10,
                    "input_count": 1,
                }
                params.update(overrides)
                result = record_run(self.root, **params)
                self.assertFalse(result.ok)
                self.assertFalse(result.changed)
                self.assertIsNone(result.record)
                self.assertEqual(result.reason, reason)
                self.assert_content_free(result)
                self.assertFalse(self.state_dir().exists())

    def test_invalid_root_refused_without_touching_storage(self) -> None:
        for root in (None, 123, "", "with\0nul"):
            with self.subTest(root=root):
                result = record_run(
                    root,
                    outcome="success",
                    scope="inbox",
                    started_at_ms=BASE_MS,
                    ended_at_ms=BASE_MS + 10,
                    input_count=1,
                )
                self.assertFalse(result.ok)
                self.assertFalse(result.changed)
                self.assertIsNone(result.record)
                self.assertEqual(result.reason, "repository root is invalid")
                self.assert_content_free(result)
        self.assertFalse(self.state_dir().exists())

    def test_non_git_root_and_subdir_are_refused(self) -> None:
        plain = self.base / "plain"
        plain.mkdir()
        result = self.record(root=plain)
        self.assertFalse(result.ok)
        self.assertEqual(result.reason, "repository is not a Git worktree")
        self.assertFalse((plain / "projectbrain").exists())

        subdir = self.root / "sub"
        subdir.mkdir()
        result = self.record(root=subdir)
        self.assertFalse(result.ok)
        self.assertEqual(
            result.reason, "run history requires the Git worktree root"
        )
        self.assertFalse(self.state_dir().exists())

    def test_sentinel_and_path_are_never_stored(self) -> None:
        result = self.record(scope="inbox", outcome="success", duration=12)
        self.assertTrue(result.ok)
        self.assert_content_free(result)
        raw = self.history_file().read_text(encoding="utf-8")
        for secret in (SENTINEL, str(self.root), str(self.base)):
            self.assertNotIn(secret, raw)
        self.assertEqual(self.lock_file().read_bytes(), b"")

    def test_restrictive_umask_is_handled_without_global_umask_change(
        self,
    ) -> None:
        previous = os.umask(0o777)
        try:
            result = self.record(duration=15)
            observed = os.umask(0o777)
        finally:
            os.umask(previous)
        self.assertEqual(observed, 0o777)
        self.assertTrue(result.ok, result.reason)
        self.assertEqual(
            stat.S_IMODE(self.state_dir().stat().st_mode), 0o700
        )
        self.assertEqual(
            stat.S_IMODE(self.history_file().stat().st_mode), 0o600
        )
        self.assertEqual(
            stat.S_IMODE(self.lock_file().stat().st_mode), 0o600
        )
        history = read_run_history(self.root)
        self.assertTrue(history.available)
        self.assertEqual(history.latest_attempt, result.record)

    def test_module_does_not_mutate_process_umask(self) -> None:
        source = Path(run_history.__file__).read_text(encoding="utf-8")
        self.assertNotIn("os.umask", source)

    def test_preexisting_sentinel_temp_entry_is_never_removed(self) -> None:
        state = self.state_dir()
        state.mkdir(mode=0o700)
        os.chmod(state, 0o700)
        decoy = state / ".run-history-crashed.tmp"
        payload = (SENTINEL + " interrupted").encode("utf-8")
        decoy.write_bytes(payload)
        os.chmod(decoy, 0o600)

        result = self.record()

        self.assertTrue(result.ok)
        self.assertEqual(decoy.read_bytes(), payload)
        self.assertEqual(
            sorted(path.name for path in state.iterdir()),
            [
                ".run-history-crashed.tmp",
                "run-history.json",
                "run-history.lock",
            ],
        )

    def test_existing_lock_bytes_are_never_rewritten(self) -> None:
        lock = self.write_lock()
        lock_payload = f"999999 {SENTINEL}\n".encode()
        lock.write_bytes(lock_payload)
        os.chmod(lock, 0o600)

        result = self.record()

        self.assertTrue(result.ok)
        self.assertEqual(lock.read_bytes(), lock_payload)
        history = read_run_history(self.root)
        self.assertTrue(history.available)
        self.assertTrue(history.lock_present)

    def test_malformed_state_fails_closed_without_replacing_bytes(self) -> None:
        good = self.valid_payload()
        cases: list[tuple[bytes, str]] = [
            (b"", "run history is malformed"),
            (b"{not json", "run history is malformed"),
            (b'{"version":1}', "run history is malformed"),
            (self.encode({**good, "extra": 1}), "run history is malformed"),
            (self.encode({**good, "version": 2}), "run history version is unsupported"),
            (self.encode({**good, "secret": SENTINEL}), "run history is malformed"),
            (
                self.encode(
                    {
                        **good,
                        "latest_attempt": {
                            **good["latest_attempt"],
                            "outcome": SENTINEL,
                        },
                    }
                ),
                "run history is malformed",
            ),
            (
                self.encode(
                    {
                        **good,
                        "samples": [good["samples"][0]] * (MAX_SAMPLES + 1),
                    }
                ),
                "run history is malformed",
            ),
            (
                json.dumps(good, sort_keys=True, separators=(",", ":"))
                .replace('"version":1', '"version":1,"version":1', 1)
                .encode("utf-8"),
                "run history is malformed",
            ),
            (
                json.dumps(good, sort_keys=True, separators=(",", ":"))
                .replace('"version":1', '"version":NaN', 1)
                .encode("utf-8"),
                "run history is malformed",
            ),
        ]
        for data, reason in cases:
            with self.subTest(data=data[:60]):
                target = self.write_history(data)
                before = self.snapshot(self.state_dir())
                result = self.record()
                self.assertFalse(result.ok)
                self.assertFalse(result.changed)
                self.assertIsNone(result.record)
                self.assertEqual(result.reason, reason)
                self.assert_content_free(result)
                self.assertEqual(target.read_bytes(), data)
                self.assertEqual(self.snapshot(self.state_dir()), before)
                self.assertEqual(
                    sorted(path.name for path in self.state_dir().iterdir()),
                    ["run-history.json"],
                )

    def test_count_limit_refuses_without_changing_state(self) -> None:
        payload = self.valid_payload(
            counts={"success": run_history._MAX_COUNT}
        )
        target = self.write_history(payload)
        self.write_lock()
        before = self.snapshot(self.state_dir())
        result = self.record()
        self.assertFalse(result.ok)
        self.assertFalse(result.changed)
        self.assertIsNone(result.record)
        self.assertEqual(result.reason, "run history count limit reached")
        self.assert_content_free(result)
        self.assertEqual(target.read_bytes(), self.encode(payload))
        self.assertEqual(self.snapshot(self.state_dir()), before)

    def test_held_lock_returns_busy_without_blocking(self) -> None:
        self.assertTrue(self.record().ok)
        before = self.snapshot(self.state_dir())
        lock_fd = os.open(self.lock_file(), os.O_RDWR)
        self.addCleanup(os.close, lock_fd)
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.addCleanup(fcntl.flock, lock_fd, fcntl.LOCK_UN)

        started = time.monotonic()
        result = self.record()
        elapsed = time.monotonic() - started

        self.assertFalse(result.ok)
        self.assertTrue(result.blocked)
        self.assertFalse(result.changed)
        self.assertIsNone(result.record)
        self.assertEqual(result.reason, "run history lock is busy")
        self.assert_content_free(result)
        self.assertLess(elapsed, 2.0)
        self.assertEqual(self.snapshot(self.state_dir()), before)

    def test_stale_lock_from_dead_process_is_harmless(self) -> None:
        lock = self.write_lock()
        lock_payload = f"999999 {SENTINEL}\n".encode()
        lock.write_bytes(lock_payload)
        os.chmod(lock, 0o600)
        script = (
            "import fcntl, os, sys\n"
            "fd = os.open(sys.argv[1], os.O_RDWR)\n"
            "fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
            "os.close(fd)\n"
        )
        subprocess.run(
            [sys.executable, "-c", script, str(lock)],
            check=True,
        )
        self.assertTrue(lock.exists())

        result = self.record()

        self.assertTrue(result.ok, result.reason)
        self.assertEqual(lock.read_bytes(), lock_payload)
        history = read_run_history(self.root)
        self.assertTrue(history.available)
        self.assertTrue(history.lock_present)
        self.assertIsNotNone(history.latest_attempt)

    def test_new_state_directory_fsyncs_gitdir(self) -> None:
        gitdir = self.gitdir().stat()
        calls: list[tuple[int, int]] = []
        real_fsync = os.fsync

        def recording_fsync(fd: int) -> None:
            info = os.fstat(fd)
            calls.append((info.st_dev, info.st_ino))
            real_fsync(fd)

        with patch.object(run_history.os, "fsync", side_effect=recording_fsync):
            result = self.record()

        self.assertTrue(result.ok, result.reason)
        self.assertIn((gitdir.st_dev, gitdir.st_ino), calls)

    def test_new_state_directory_parent_fsync_fault_is_reported(self) -> None:
        with patch.object(run_history.os, "fsync", side_effect=OSError("boom")):
            result = self.record()

        self.assertFalse(result.ok)
        self.assertFalse(result.changed)
        self.assertIsNone(result.record)
        self.assertEqual(result.reason, "run history directory is unavailable")
        self.assertNotIn("boom", result.reason)
        self.assert_content_free(result)
        self.assertTrue(self.state_dir().is_dir())
        self.assertEqual(list(self.state_dir().iterdir()), [])

    def test_existing_state_directory_retries_gitdir_fsync_after_fault(self) -> None:
        with patch.object(run_history.os, "fsync", side_effect=OSError("boom")):
            failed = self.record()
        self.assertFalse(failed.ok)
        self.assertEqual(failed.reason, "run history directory is unavailable")
        state = self.state_dir()
        self.assertTrue(state.is_dir())
        self.assertEqual(stat.S_IMODE(state.stat().st_mode), 0o700)
        self.assertEqual(list(state.iterdir()), [])

        gitdir = self.gitdir().stat()
        calls: list[tuple[int, int]] = []
        chmod_calls: list[str] = []
        real_fsync = os.fsync
        real_chmod = os.chmod

        def recording_fsync(fd: int) -> None:
            info = os.fstat(fd)
            calls.append((info.st_dev, info.st_ino))
            real_fsync(fd)

        def recording_chmod(path: object, mode: int, **kwargs: object) -> None:
            chmod_calls.append(os.fspath(path))
            real_chmod(path, mode, **kwargs)

        with (
            patch.object(run_history.os, "fsync", side_effect=recording_fsync),
            patch.object(run_history.os, "chmod", side_effect=recording_chmod),
        ):
            result = self.record()

        self.assertTrue(result.ok, result.reason)
        self.assertIn((gitdir.st_dev, gitdir.st_ino), calls)
        self.assertEqual(chmod_calls, [])
        self.assertEqual(stat.S_IMODE(state.stat().st_mode), 0o700)

    def test_refuses_nonprivate_entries_without_repair(self) -> None:
        payload = self.encode(self.valid_payload())
        target = self.write_history(payload)
        os.chmod(self.state_dir(), 0o755)
        before = self.snapshot(self.state_dir())
        result = self.record()
        self.assertFalse(result.ok)
        self.assertEqual(result.reason, "run history directory is not private")
        self.assertEqual(stat.S_IMODE(self.state_dir().stat().st_mode), 0o755)
        self.assertEqual(self.snapshot(self.state_dir()), before)
        os.chmod(self.state_dir(), 0o700)

        os.chmod(target, 0o644)
        result = self.record()
        self.assertFalse(result.ok)
        self.assertEqual(result.reason, "run history is not private")
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o644)
        self.assertEqual(target.read_bytes(), payload)
        os.chmod(target, 0o600)

        lock = self.write_lock(mode=0o644)
        result = self.record()
        self.assertFalse(result.ok)
        self.assertEqual(result.reason, "run history lock is not private")
        self.assertEqual(stat.S_IMODE(lock.stat().st_mode), 0o644)

    def test_refuses_symlinks_without_touching_targets(self) -> None:
        outside = self.base / "outside"
        outside.mkdir()
        os.chmod(outside, 0o700)
        secret = outside / "secret.txt"
        secret.write_bytes((SENTINEL + " outside").encode("utf-8"))
        os.chmod(secret, 0o600)
        before_outside = self.snapshot(outside)

        state = self.state_dir()
        state.symlink_to(outside, target_is_directory=True)
        result = self.record()
        self.assertFalse(result.ok)
        self.assertEqual(result.reason, "run history directory is a symlink")
        self.assertTrue(state.is_symlink())
        self.assertEqual(self.snapshot(outside), before_outside)
        state.unlink()

        state.mkdir(mode=0o700)
        os.chmod(state, 0o700)
        self.history_file().symlink_to(secret)
        result = self.record()
        self.assertFalse(result.ok)
        self.assertEqual(result.reason, "run history is a symlink")
        self.assertTrue(self.history_file().is_symlink())
        self.assertEqual(self.snapshot(outside), before_outside)
        self.history_file().unlink()

        self.lock_file().symlink_to(secret)
        result = self.record()
        self.assertFalse(result.ok)
        self.assertEqual(result.reason, "run history lock is a symlink")
        self.assertTrue(self.lock_file().is_symlink())
        self.assertEqual(self.snapshot(outside), before_outside)

    def test_failed_replace_preserves_history_and_cleans_only_own_temp(
        self,
    ) -> None:
        payload = self.valid_payload()
        target = self.write_history(payload)
        before_bytes = target.read_bytes()
        decoy = self.state_dir() / ".run-history-sentinel.tmp"
        decoy_payload = (SENTINEL + " keep").encode("utf-8")
        decoy.write_bytes(decoy_payload)
        os.chmod(decoy, 0o600)

        with patch.object(
            run_history.os, "replace", side_effect=OSError("boom")
        ):
            result = self.record()

        self.assertFalse(result.ok)
        self.assertFalse(result.changed)
        self.assertEqual(result.reason, "run history update failed")
        self.assertNotIn("boom", result.reason)
        self.assert_content_free(result)
        self.assertEqual(target.read_bytes(), before_bytes)
        self.assertEqual(decoy.read_bytes(), decoy_payload)
        self.assertEqual(
            sorted(path.name for path in self.state_dir().iterdir()),
            [".run-history-sentinel.tmp", "run-history.json", "run-history.lock"],
        )

    def test_write_and_fsync_failures_preserve_history_and_cleanup(self) -> None:
        payload = self.valid_payload()
        target = self.write_history(payload)
        before_bytes = target.read_bytes()

        with patch(
            "projectbrain.run_history._write_all",
            side_effect=OSError("boom"),
        ):
            result = self.record()
        self.assertFalse(result.ok)
        self.assertFalse(result.changed)
        self.assertEqual(result.reason, "run history update failed")
        self.assertEqual(target.read_bytes(), before_bytes)
        self.assertEqual(
            sorted(path.name for path in self.state_dir().iterdir()),
            ["run-history.json", "run-history.lock"],
        )

        gitdir = self.gitdir().stat()
        real_fsync = os.fsync

        def fail_non_gitdir_fsync(fd: int) -> None:
            info = os.fstat(fd)
            if (info.st_dev, info.st_ino) == (gitdir.st_dev, gitdir.st_ino):
                real_fsync(fd)
                return
            raise OSError("boom")

        with patch.object(
            run_history.os, "fsync", side_effect=fail_non_gitdir_fsync
        ):
            result = self.record()
        self.assertFalse(result.ok)
        self.assertFalse(result.changed)
        self.assertEqual(result.reason, "run history update failed")
        self.assertEqual(target.read_bytes(), before_bytes)
        self.assertEqual(
            sorted(path.name for path in self.state_dir().iterdir()),
            ["run-history.json", "run-history.lock"],
        )

    def test_directory_fsync_failure_after_replace_is_reported(self) -> None:
        payload = self.valid_payload()
        target = self.write_history(payload)
        gitdir = self.gitdir().stat()
        real_fsync = os.fsync
        calls: list[tuple[int, int]] = []

        def flaky_fsync(fd: int) -> None:
            info = os.fstat(fd)
            calls.append((info.st_dev, info.st_ino))
            if (info.st_dev, info.st_ino) == (gitdir.st_dev, gitdir.st_ino):
                real_fsync(fd)
                return
            if len(calls) == 3:
                raise OSError("boom")
            real_fsync(fd)

        with patch.object(run_history.os, "fsync", side_effect=flaky_fsync):
            result = self.record()

        self.assertFalse(result.ok)
        self.assertTrue(result.changed)
        self.assertEqual(result.reason, "run history update failed")
        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[0], (gitdir.st_dev, gitdir.st_ino))
        self.assertNotEqual(target.read_bytes(), self.encode(payload))
        history = read_run_history(self.root)
        self.assertTrue(history.available)
        self.assertEqual(history.outcome_counts["success"], 2)
        self.assertEqual(
            sorted(path.name for path in self.state_dir().iterdir()),
            ["run-history.json", "run-history.lock"],
        )

    def test_recording_keeps_private_journal_untouched(self) -> None:
        private = self.root / ".projectbrain-private" / "inbox"
        private.mkdir(parents=True)
        os.chmod(self.root / ".projectbrain-private", 0o700)
        os.chmod(private, 0o700)
        journal = private / "journal.json"
        payload = ('{"version":1,"records":[{"note":"' + SENTINEL + '"}]}\n')
        journal.write_bytes(payload.encode("utf-8"))
        os.chmod(journal, 0o600)
        before = self.snapshot(private)

        self.assertTrue(self.record().ok)
        read_run_history(self.root)

        self.assertEqual(self.snapshot(private), before)


class RetentionAndEstimateTests(RunHistoryCase):
    def test_retention_is_global_and_bounded_across_scopes(self) -> None:
        for index in range(30):
            result = self.record(
                scope="inbox",
                duration=100 + index,
                started=BASE_MS + index,
            )
            self.assertTrue(result.ok)
        for index in range(30):
            result = self.record(
                scope="lint",
                duration=200 + index,
                started=BASE_MS + 1000 + index,
            )
            self.assertTrue(result.ok)

        history = read_run_history(self.root)
        self.assertTrue(history.available)
        self.assertEqual(history.outcome_counts["success"], 60)
        self.assertEqual(len(history.samples), MAX_SAMPLES)
        self.assertEqual(history.samples[0], RunSample("inbox", 1, 110))
        self.assertEqual(history.samples[19], RunSample("inbox", 1, 129))
        self.assertEqual(history.samples[20], RunSample("lint", 1, 200))
        self.assertEqual(history.samples[-1], RunSample("lint", 1, 229))
        self.assertLessEqual(
            self.history_file().stat().st_size, MAX_HISTORY_BYTES
        )

        inbox = duration_estimate(history, scope="inbox", input_count=1)
        self.assertEqual(inbox.status, "historical")
        self.assertEqual(inbox.samples, 20)
        self.assertEqual((inbox.min_ms, inbox.max_ms), (110, 129))
        lint = duration_estimate(history, scope="lint", input_count=1)
        self.assertEqual(lint.status, "historical")
        self.assertEqual(lint.samples, 30)
        self.assertEqual((lint.min_ms, lint.max_ms), (200, 229))

    def test_global_retention_can_evict_a_scope_below_threshold(self) -> None:
        for index in range(MIN_COMPARABLE_SAMPLES):
            self.assertTrue(
                self.record(
                    scope="inbox",
                    duration=100 + index,
                    started=BASE_MS + index,
                ).ok
            )
        history = read_run_history(self.root)
        before = duration_estimate(history, scope="inbox", input_count=1)
        self.assertEqual(before.status, "historical")
        self.assertEqual(before.samples, MIN_COMPARABLE_SAMPLES)

        for index in range(MAX_SAMPLES):
            self.assertTrue(
                self.record(
                    scope="lint",
                    duration=300 + index,
                    started=BASE_MS + 10_000 + index,
                ).ok
            )
        history = read_run_history(self.root)
        after = duration_estimate(history, scope="inbox", input_count=1)
        self.assertEqual(after.status, "unknown")
        self.assertEqual(after.samples, 0)
        self.assertIsNone(after.min_ms)
        self.assertIsNone(after.max_ms)
        self.assertEqual(after.manifest(), {"status": "unknown", "samples": 0})
        lint = duration_estimate(history, scope="lint", input_count=1)
        self.assertEqual(lint.status, "historical")
        self.assertEqual(lint.samples, MAX_SAMPLES)

    def test_estimate_is_unknown_below_the_comparable_threshold(self) -> None:
        for index in range(MIN_COMPARABLE_SAMPLES - 1):
            self.assertTrue(
                self.record(
                    scope="inbox",
                    input_count=2,
                    duration=100 + index * 100,
                    started=BASE_MS + index,
                ).ok
            )
        history = read_run_history(self.root)
        estimate = duration_estimate(
            history, scope="inbox", input_count=2
        )
        self.assertEqual(estimate.status, "unknown")
        self.assertTrue(estimate.unknown)
        self.assertFalse(estimate.unavailable)
        self.assertFalse(estimate.historical)
        self.assertEqual(estimate.samples, MIN_COMPARABLE_SAMPLES - 1)
        self.assertIsNone(estimate.min_ms)
        self.assertIsNone(estimate.max_ms)
        self.assertEqual(
            estimate.manifest(),
            {"status": "unknown", "samples": MIN_COMPARABLE_SAMPLES - 1},
        )

    def test_historical_range_requires_exact_scope_and_input_count(self) -> None:
        durations = (100, 200, 300, 400, 500)
        for index, duration in enumerate(durations):
            self.assertTrue(
                self.record(
                    scope="inbox",
                    input_count=2,
                    duration=duration,
                    started=BASE_MS + index,
                ).ok
            )
        self.assertTrue(
            self.record(scope="lint", input_count=2, duration=9_000).ok
        )
        self.assertTrue(
            self.record(scope="inbox", input_count=9, duration=9_000).ok
        )
        history = read_run_history(self.root)
        estimate = duration_estimate(
            history, scope="inbox", input_count=2
        )
        self.assertEqual(estimate.status, "historical")
        self.assertTrue(estimate.historical)
        self.assertFalse(estimate.unknown)
        self.assertFalse(estimate.unavailable)
        self.assertEqual(estimate.samples, MIN_COMPARABLE_SAMPLES)
        self.assertEqual(estimate.min_ms, 100)
        self.assertEqual(estimate.max_ms, 500)
        self.assertEqual(
            estimate.manifest(),
            {
                "status": "historical",
                "samples": MIN_COMPARABLE_SAMPLES,
                "min_ms": 100,
                "max_ms": 500,
            },
        )
        other = duration_estimate(history, scope="inbox", input_count=1)
        self.assertEqual(other.status, "unknown")
        self.assertEqual(other.samples, 0)

    def test_unavailable_history_has_an_unavailable_estimate(self) -> None:
        estimate = duration_estimate(
            RunHistory(available=False, reason="run history is malformed"),
            scope="inbox",
            input_count=1,
        )
        self.assertEqual(estimate.status, "unavailable")
        self.assertTrue(estimate.unknown)
        self.assertTrue(estimate.unavailable)
        self.assertFalse(estimate.historical)
        self.assertEqual(estimate.samples, 0)
        self.assertIsNone(estimate.min_ms)
        self.assertIsNone(estimate.max_ms)
        self.assertEqual(
            estimate.manifest(), {"status": "unavailable", "samples": 0}
        )

    def test_invalid_query_has_an_unknown_estimate(self) -> None:
        history = RunHistory(
            available=True,
            samples=tuple(
                RunSample("inbox", 2, duration)
                for duration in range(100, 600, 100)
            ),
        )
        for scope, input_count in (
            (SENTINEL, 2),
            ("inbox", -1),
            ("inbox", True),
            ("inbox", 1_000_000_001),
        ):
            with self.subTest(scope=scope, input_count=input_count):
                estimate = duration_estimate(
                    history, scope=scope, input_count=input_count
                )
                self.assertEqual(estimate.status, "unknown")
                self.assertTrue(estimate.unknown)
                self.assertFalse(estimate.historical)
                self.assertEqual(estimate.samples, 0)


    def test_retention_does_not_touch_inbox_journal(self) -> None:
        private = self.root / ".projectbrain-private" / "inbox"
        private.mkdir(parents=True)
        os.chmod(self.root / ".projectbrain-private", 0o700)
        os.chmod(private, 0o700)
        journal = private / "journal.json"
        payload = '{"version":1,"records":[{"note":"' + SENTINEL + '"}]}\n'
        journal.write_bytes(payload.encode("utf-8"))
        os.chmod(journal, 0o600)
        before = self.snapshot(private)

        for index in range(MAX_SAMPLES + 5):
            result = self.record(
                scope="lint",
                duration=100 + index,
                started=BASE_MS + index,
            )
            self.assertTrue(result.ok, result.reason)
        history = read_run_history(self.root)
        self.assertTrue(history.available)
        self.assertEqual(len(history.samples), MAX_SAMPLES)

        self.assertEqual(self.snapshot(private), before)


class WorktreeAndConcurrencyTests(RunHistoryCase):
    def test_linked_worktree_publishes_its_own_history(self) -> None:
        worktree = self.base / "linked"
        self.git("worktree", "add", "--detach", "-q", str(worktree), "HEAD")

        root_result = self.record(
            duration=10, started=BASE_MS
        )
        linked_result = self.record(
            root=worktree,
            outcome="partial",
            duration=20,
            started=BASE_MS + 100,
        )
        self.assertTrue(root_result.ok)
        self.assertTrue(linked_result.ok)

        root_history = read_run_history(self.root)
        linked_history = read_run_history(worktree)
        self.assertEqual(root_history.latest_attempt, root_result.record)
        self.assertEqual(root_history.latest_success, root_result.record)
        self.assertEqual(root_history.samples, (RunSample("inbox", 1, 10),))
        self.assertEqual(linked_history.latest_attempt, linked_result.record)
        self.assertIsNone(linked_history.latest_success)
        self.assertEqual(linked_history.latest_partial, linked_result.record)
        self.assertEqual(linked_history.samples, ())
        self.assertEqual(linked_history.outcome_counts["partial"], 1)
        self.assertNotEqual(self.state_dir(), self.state_dir(worktree))
        self.assertTrue(
            str(self.state_dir(worktree)).startswith(
                str(self.gitdir(self.root) / "worktrees")
            )
        )
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertEqual(self.git("status", "--porcelain", cwd=worktree), "")

    def test_concurrent_records_preserve_every_attempt(self) -> None:
        workers = 8
        per_worker = 5
        barrier = threading.Barrier(workers)
        results = []
        errors: list[BaseException] = []

        def worker(worker_id: int) -> None:
            try:
                barrier.wait(timeout=10)
                for index in range(per_worker):
                    duration = 100 + worker_id * 10 + index
                    result = None
                    for _attempt in range(1000):
                        result = self.record(
                            scope="inbox",
                            input_count=1,
                            duration=duration,
                            started=BASE_MS + worker_id * 1000 + index,
                        )
                        if result.ok or result.reason not in {
                            "run history lock is busy",
                            "run history changed during read",
                        }:
                            break
                        time.sleep(0.001)
                    results.append(result)
            except Exception as exc:  # noqa: BLE001 - collect any worker failure
                errors.append(exc)

        threads = [
            threading.Thread(target=worker, args=(worker_id,))
            for worker_id in range(workers)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)

        self.assertEqual(errors, [])
        self.assertEqual(len(results), workers * per_worker)
        self.assertTrue(all(result.ok for result in results))
        history = read_run_history(self.root)
        self.assertTrue(history.available)
        self.assertEqual(
            history.outcome_counts["success"], workers * per_worker
        )
        self.assertEqual(len(history.samples), workers * per_worker)
        self.assertEqual(
            sorted(path.name for path in self.state_dir().iterdir()),
            ["run-history.json", "run-history.lock"],
        )
        estimate = duration_estimate(
            history, scope="inbox", input_count=1
        )
        self.assertEqual(estimate.status, "historical")
        self.assertEqual(estimate.samples, workers * per_worker)

    def test_repository_path_with_trailing_space_publishes_and_reads(
        self,
    ) -> None:
        spaced = self.base / "spaced repo "
        spaced.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=spaced, check=True)
        subprocess.run(
            ["git", "config", "user.email", "test@example.invalid"],
            cwd=spaced,
            check=True,
        )
        subprocess.run(
            ["git", "config", "user.name", "Test User"], cwd=spaced, check=True
        )
        subprocess.run(
            ["git", "commit", "-q", "--allow-empty", "-m", "initial"],
            cwd=spaced,
            check=True,
        )
        result = self.record(root=spaced, duration=12)
        self.assertTrue(result.ok)
        history = read_run_history(spaced)
        self.assertTrue(history.available)
        self.assertEqual(history.latest_attempt, result.record)
        self.assertEqual(history.outcome_counts["success"], 1)


class MalformedSampleAndCountTests(RunHistoryCase):
    def test_malformed_samples_and_counts_fail_closed(self) -> None:
        good = self.valid_payload()
        sample = good["samples"][0]
        counts = good["outcome_counts"]
        cases = [
            {**good, "samples": {}},
            {**good, "samples": [SENTINEL]},
            {**good, "samples": [{**sample, "extra": 1}]},
            {**good, "samples": [{"scope": "inbox", "input_count": 1}]},
            {**good, "samples": [{**sample, "scope": SENTINEL}]},
            {**good, "samples": [{**sample, "input_count": True}]},
            {**good, "samples": [{**sample, "input_count": -1}]},
            {
                **good,
                "samples": [
                    {**sample, "input_count": run_history._MAX_COUNT + 1}
                ],
            },
            {**good, "samples": [{**sample, "duration_ms": True}]},
            {**good, "samples": [{**sample, "duration_ms": -1}]},
            {
                **good,
                "samples": [
                    {
                        **sample,
                        "duration_ms": run_history._MAX_TIMESTAMP_MS + 1,
                    }
                ],
            },
            {**good, "samples": []},
            {**good, "samples": [sample, sample]},
            {
                **good,
                "samples": [
                    {**sample, "duration_ms": sample["duration_ms"] + 1}
                ],
            },
            {**good, "latest_success": None},
            {**good, "outcome_counts": {"success": 1}},
            {
                **good,
                "outcome_counts": {
                    **counts,
                    "success": run_history._MAX_COUNT + 1,
                },
            },
            {**good, "outcome_counts": {**counts, "success": -1}},
        ]
        for payload in cases:
            data = self.encode(payload)
            with self.subTest(payload=payload):
                target = self.write_history(data)
                before = self.snapshot(self.state_dir())

                history = read_run_history(self.root)
                self.assertFalse(history.available)
                self.assertEqual(history.reason, "run history is malformed")
                self.assertIsNone(history.latest_attempt)
                self.assertIsNone(history.latest_success)
                self.assertEqual(history.samples, ())
                self.assert_content_free(history)

                result = self.record()
                self.assertFalse(result.ok)
                self.assertFalse(result.changed)
                self.assertIsNone(result.record)
                self.assertEqual(result.reason, "run history is malformed")
                self.assert_content_free(result)
                self.assertEqual(target.read_bytes(), data)
                self.assertEqual(self.snapshot(self.state_dir()), before)


class ReadOnlyHistoryTests(RunHistoryCase):
    """Reads stay read-only, bounded and content-free."""

    def test_valid_history_is_read_without_creating_anything(self) -> None:
        payload = self.valid_payload()
        self.write_history(payload)
        before = self.snapshot(self.gitdir())

        history = read_run_history(self.root)

        self.assertTrue(history.available)
        self.assertEqual(history.reason, "")
        self.assertEqual(
            history.latest_attempt,
            RunRecord(
                "run-" + "a" * 32,
                "success",
                "inbox",
                BASE_MS,
                BASE_MS + 10,
                10,
                1,
            ),
        )
        self.assertEqual(history.latest_attempt, history.latest_success)
        self.assertIsNone(history.latest_partial)
        self.assertEqual(history.outcome_counts["success"], 1)
        self.assertEqual(history.samples, (RunSample("inbox", 1, 10),))
        self.assertFalse(history.lock_present)
        self.assertFalse(history.authentic)
        self.assertFalse(history.manifest()["authentic"])
        self.assert_content_free(history)
        self.assertEqual(self.snapshot(self.gitdir()), before)
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_missing_state_directory_is_an_available_empty_history(self) -> None:
        history = read_run_history(self.root)
        self.assertTrue(history.available)
        self.assertEqual(history.reason, "")
        self.assertIsNone(history.latest_attempt)
        self.assertIsNone(history.latest_success)
        self.assertEqual(history.outcome_counts, {name: 0 for name in OUTCOMES})
        self.assertEqual(history.samples, ())
        self.assertFalse(history.lock_present)
        self.assertFalse(self.state_dir().exists())

    def test_malformed_history_fails_closed_without_partial_records(self) -> None:
        good = self.valid_payload()
        cases: list[bytes] = [
            b"",
            b"{not json",
            b'{"version":1}',
            self.encode({**good, "extra": 1}),
            self.encode({**good, "version": 2}),
            self.encode(
                {
                    **good,
                    "latest_attempt": {
                        **good["latest_attempt"],
                        "outcome": SENTINEL,
                    },
                }
            ),
            self.encode(
                {
                    **good,
                    "latest_attempt": {
                        **good["latest_attempt"],
                        "duration_ms": 11,
                    },
                }
            ),
            self.encode(
                {
                    **good,
                    "outcome_counts": {
                        **good["outcome_counts"],
                        "success": True,
                    },
                }
            ),
            self.encode(
                {
                    **good,
                    "latest_success": {
                        **good["latest_success"],
                        "outcome": "failure",
                    },
                }
            ),
            self.encode(
                {
                    **good,
                    "samples": [good["samples"][0]] * (MAX_SAMPLES + 1),
                }
            ),
            self.encode({**good, "secret": SENTINEL}),
            json.dumps(good, sort_keys=True, separators=(",", ":"))
            .replace('"version":1', '"version":1,"version":1', 1)
            .encode("utf-8"),
            json.dumps(good, sort_keys=True, separators=(",", ":"))
            .replace('"version":1', '"version":NaN', 1)
            .encode("utf-8"),
        ]
        for data in cases:
            with self.subTest(data=data[:60]):
                self.write_history(data)
                before = self.snapshot(self.state_dir())
                history = read_run_history(self.root)
                self.assertFalse(history.available)
                self.assertIsNone(history.latest_attempt)
                self.assertIsNone(history.latest_success)
                self.assertEqual(history.samples, ())
                self.assert_content_free(history)
                self.assertNotIn("secret", history.reason)
                self.assertEqual(self.snapshot(self.state_dir()), before)

    def test_non_private_state_or_history_is_refused_without_repair(self) -> None:
        payload = self.valid_payload()
        self.write_history(payload)
        history_path = self.history_file()
        before = history_path.read_bytes()

        os.chmod(self.state_dir(), 0o755)
        history = read_run_history(self.root)
        self.assertFalse(history.available)
        self.assertEqual(history.reason, "run history directory is not private")
        self.assertEqual(stat.S_IMODE(self.state_dir().stat().st_mode), 0o755)
        os.chmod(self.state_dir(), 0o700)

        os.chmod(history_path, 0o644)
        history = read_run_history(self.root)
        self.assertFalse(history.available)
        self.assertEqual(history.reason, "run history is not private")
        self.assertEqual(stat.S_IMODE(history_path.stat().st_mode), 0o644)
        self.assertEqual(history_path.read_bytes(), before)
        os.chmod(history_path, 0o600)

    def test_symlinked_state_directory_and_history_are_not_followed(self) -> None:
        outside = self.base / "outside"
        outside.mkdir()
        os.chmod(outside, 0o700)
        secret = outside / "secret.txt"
        secret.write_bytes((SENTINEL + " outside").encode("utf-8"))
        os.chmod(secret, 0o600)
        before_outside = self.snapshot(outside)

        state = self.state_dir()
        state.symlink_to(outside, target_is_directory=True)
        history = read_run_history(self.root)
        self.assertFalse(history.available)
        self.assertEqual(history.reason, "run history directory is a symlink")
        self.assertEqual(self.snapshot(outside), before_outside)
        state.unlink()

        state.mkdir(mode=0o700)
        os.chmod(state, 0o700)
        self.history_file().symlink_to(secret)
        history = read_run_history(self.root)
        self.assertFalse(history.available)
        self.assertEqual(history.reason, "run history is a symlink")
        self.assertEqual(self.snapshot(outside), before_outside)
        self.assertNotIn(SENTINEL, repr(history))

    def test_oversized_and_non_regular_history_are_refused(self) -> None:
        oversized = b"x" * (MAX_HISTORY_BYTES + 1)
        self.write_history(oversized)
        history = read_run_history(self.root)
        self.assertFalse(history.available)
        self.assertEqual(history.reason, "run history is too large")
        self.assertEqual(self.history_file().read_bytes(), oversized)

        self.history_file().unlink()
        self.history_file().mkdir(mode=0o700)
        history = read_run_history(self.root)
        self.assertFalse(history.available)
        self.assertEqual(history.reason, "run history is not a regular file")

    def test_lock_entry_is_reported_without_being_opened_or_changed(self) -> None:
        self.write_history(self.valid_payload())
        lock = self.write_lock()
        lock_payload = f"999999 {SENTINEL}\n".encode()
        lock.write_bytes(lock_payload)
        os.chmod(lock, 0o600)

        history = read_run_history(self.root)

        self.assertTrue(history.available)
        self.assertTrue(history.lock_present)
        self.assertIsNotNone(history.latest_attempt)
        self.assertNotIn("active", history.manifest())
        self.assert_content_free(history)
        self.assertEqual(lock.read_bytes(), lock_payload)

        lock.unlink()
        secret = self.base / "lock-target"
        secret.write_bytes((SENTINEL + " lock").encode("utf-8"))
        os.chmod(secret, 0o600)
        lock.symlink_to(secret)
        history = read_run_history(self.root)
        self.assertFalse(history.available)
        self.assertEqual(history.reason, "run history lock is a symlink")
        self.assertEqual(
            secret.read_bytes(), (SENTINEL + " lock").encode("utf-8")
        )

    def test_empty_root_is_unavailable(self) -> None:
        history = read_run_history("")
        self.assertFalse(history.available)
        self.assertEqual(history.reason, "repository root is invalid")
        self.assert_content_free(history)

    def test_non_git_root_is_unavailable(self) -> None:
        plain = self.base / "plain"
        plain.mkdir()
        history = read_run_history(plain)
        self.assertFalse(history.available)
        self.assertEqual(history.reason, "repository is not a Git worktree")
        self.assertFalse((plain / "projectbrain").exists())

        subdir = self.root / "sub"
        subdir.mkdir()
        history = read_run_history(subdir)
        self.assertFalse(history.available)
        self.assertEqual(
            history.reason, "run history requires the Git worktree root"
        )

    def test_linked_worktree_reads_its_own_state(self) -> None:
        worktree = self.base / "linked"
        self.git("worktree", "add", "--detach", "-q", str(worktree), "HEAD")

        root_record = self.record_payload(duration=10)
        linked_record = self.record_payload(outcome="partial", duration=20)
        self.write_history(self.valid_payload(record=root_record))
        linked_state = self.state_dir(worktree)
        linked_state.mkdir(parents=True, exist_ok=True)
        os.chmod(linked_state, 0o700)
        linked_payload = {
            **self.valid_payload(record=linked_record),
            "latest_success": None,
            "samples": [],
        }
        self.write_history(linked_payload, root=worktree)

        root_history = read_run_history(self.root)
        linked_history = read_run_history(worktree)

        self.assertEqual(root_history.latest_attempt.outcome, "success")
        self.assertEqual(linked_history.latest_attempt.outcome, "partial")
        self.assertIsNone(linked_history.latest_success)
        self.assertEqual(linked_history.samples, ())
        self.assertNotEqual(self.state_dir(), self.state_dir(worktree))
        self.assertTrue(
            str(self.state_dir(worktree)).startswith(
                str(self.gitdir(self.root) / "worktrees")
            )
        )

    def test_repository_path_with_trailing_space_is_read(self) -> None:
        spaced = self.base / "spaced repo "
        spaced.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=spaced, check=True)
        subprocess.run(
            ["git", "config", "user.email", "test@example.invalid"],
            cwd=spaced,
            check=True,
        )
        subprocess.run(
            ["git", "config", "user.name", "Test User"], cwd=spaced, check=True
        )
        subprocess.run(
            ["git", "commit", "-q", "--allow-empty", "-m", "initial"],
            cwd=spaced,
            check=True,
        )
        state = Path(
            os.path.realpath(
                subprocess.run(
                    ["git", "rev-parse", "--absolute-git-dir"],
                    cwd=spaced,
                    check=True,
                    capture_output=True,
                    text=True,
                ).stdout.strip()
            )
        ) / "projectbrain"
        state.mkdir()
        os.chmod(state, 0o700)
        (state / "run-history.json").write_bytes(
            self.encode(self.valid_payload())
        )
        os.chmod(state / "run-history.json", 0o600)

        history = read_run_history(spaced)

        self.assertTrue(history.available)
        self.assertEqual(history.outcome_counts["success"], 1)

    def test_history_entry_swap_during_read_fails_closed(self) -> None:
        self.write_history(self.valid_payload())
        history_path = self.history_file()
        backup = self.state_dir() / "backup.json"
        outside = self.base / "read-outside"
        outside.write_bytes((SENTINEL + " outside").encode("utf-8"))
        os.chmod(outside, 0o600)
        real_read = run_history._read_bounded
        swapped = False

        def swap_after_read(fd: int, max_bytes: int) -> bytes:
            nonlocal swapped
            data = real_read(fd, max_bytes)
            if not swapped:
                swapped = True
                history_path.rename(backup)
                history_path.symlink_to(outside)
            return data

        with patch(
            "projectbrain.run_history._read_bounded", side_effect=swap_after_read
        ):
            history = read_run_history(self.root)

        self.assertTrue(swapped)
        self.assertFalse(history.available)
        self.assertIn(
            history.reason,
            {"run history is a symlink", "run history changed during read"},
        )
        self.assertIsNone(history.latest_attempt)
        self.assert_content_free(history)
        self.assertEqual(
            outside.read_bytes(), (SENTINEL + " outside").encode("utf-8")
        )

    def test_state_directory_swap_during_read_fails_closed(self) -> None:
        self.write_history(self.valid_payload())
        original = self.state_dir()
        moved = self.gitdir() / "projectbrain-moved"
        outside = self.base / "swap-outside"
        outside.mkdir()
        os.chmod(outside, 0o700)
        sentinel = outside / "sentinel.txt"
        sentinel.write_bytes((SENTINEL + " outside").encode("utf-8"))
        os.chmod(sentinel, 0o600)
        before_outside = self.snapshot(outside)
        real_read = run_history._read_bounded
        swapped = False

        def swap_after_read(fd: int, max_bytes: int) -> bytes:
            nonlocal swapped
            data = real_read(fd, max_bytes)
            if not swapped:
                swapped = True
                original.rename(moved)
                original.symlink_to(outside, target_is_directory=True)
            return data

        with patch(
            "projectbrain.run_history._read_bounded", side_effect=swap_after_read
        ):
            history = read_run_history(self.root)

        self.assertTrue(swapped)
        self.assertFalse(history.available)
        self.assertEqual(history.reason, "run history directory changed")
        self.assertEqual(self.snapshot(outside), before_outside)
        self.assertFalse((outside / "run-history.json").exists())

    def test_reads_never_touch_the_private_journal(self) -> None:
        private = self.root / ".projectbrain-private" / "inbox"
        private.mkdir(parents=True)
        os.chmod(self.root / ".projectbrain-private", 0o700)
        os.chmod(private, 0o700)
        journal = private / "journal.json"
        payload = ('{"version":1,"records":[{"note":"' + SENTINEL + '"}]}\n')
        journal.write_bytes(payload.encode("utf-8"))
        os.chmod(journal, 0o600)
        before = self.snapshot(private)

        read_run_history(self.root)

        self.assertEqual(self.snapshot(private), before)


class AuthenticFlagTests(RunHistoryCase):
    """Authenticity is a constant-false property, never a constructible flag."""

    def test_authentic_cannot_be_constructed_true(self) -> None:
        with self.assertRaises(TypeError):
            RunHistory(authentic=True)
        with self.assertRaises(TypeError):
            RunHistory(available=True, authentic=True)

    def test_authentic_cannot_be_assigned(self) -> None:
        history = RunHistory()
        self.assertFalse(history.authentic)
        with self.assertRaises(dataclasses.FrozenInstanceError):
            history.authentic = True
        with self.assertRaises(AttributeError):
            object.__setattr__(history, "authentic", True)
        self.assertFalse(history.authentic)
        self.assertFalse(history.manifest()["authentic"])

    def test_missing_unavailable_and_populated_histories_are_unauthentic(
        self,
    ) -> None:
        before = self.snapshot(self.gitdir())

        missing = read_run_history(self.root)
        self.assertTrue(missing.available)
        self.assertFalse(missing.authentic)
        self.assertFalse(missing.manifest()["authentic"])
        self.assertEqual(self.snapshot(self.gitdir()), before)

        self.write_history(b"{not json")
        before = self.snapshot(self.gitdir())
        unavailable = read_run_history(self.root)
        self.assertFalse(unavailable.available)
        self.assertFalse(unavailable.authentic)
        self.assertFalse(unavailable.manifest()["authentic"])
        self.assertEqual(self.snapshot(self.gitdir()), before)

        self.history_file().unlink()
        result = self.record()
        self.assertTrue(result.ok)
        before = self.snapshot(self.gitdir())
        populated = read_run_history(self.root)
        self.assertTrue(populated.available)
        self.assertFalse(populated.authentic)
        self.assertFalse(populated.manifest()["authentic"])
        # Reading never writes.
        self.assertEqual(self.snapshot(self.gitdir()), before)


if __name__ == "__main__":
    unittest.main()

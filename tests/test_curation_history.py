"""Integration tests for best-effort curation run history recording."""

from __future__ import annotations

import contextlib
import io
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from projectbrain.curation import (
    HISTORY_WARNING,
    curation_plan,
    pending_inbox,
    run_curation,
)
from projectbrain.errors import ProjectBrainError
from projectbrain.inbox_journal import journal_records_readonly
from projectbrain.repository import Config, capture, initialize
from projectbrain.run_history import RunRecordResult, read_run_history

HARNESS_COMMANDS = {"opencode", "hermes"}


@contextlib.contextmanager
def patched_harness_run(**mock_kwargs: object):
    real_run = subprocess.run
    harness = Mock(**mock_kwargs)

    def dispatch(argv: list[str], *args: object, **kwargs: object):
        if argv and argv[0] in HARNESS_COMMANDS:
            return harness(argv, *args, **kwargs)
        return real_run(argv, *args, **kwargs)

    with patch("projectbrain.curation.subprocess.run", new=dispatch):
        yield harness


class CurationHistoryCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.root = self.base / "repo"
        self.root.mkdir()
        self.environment = patch.dict(
            os.environ,
            {
                "HOME": str(self.base / "home"),
                "XDG_CONFIG_HOME": str(self.base / "xdg"),
            },
        )
        self.environment.start()
        self.addCleanup(self.environment.stop)
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        initialize(self.root, Config(model="test/model"))

    def write(self, relative: str, text: str) -> Path:
        target = self.root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        return target

    def state_dir(self) -> Path:
        output = subprocess.run(
            ["git", "rev-parse", "--absolute-git-dir"],
            cwd=self.root,
            check=True,
            text=True,
            capture_output=True,
        ).stdout.strip()
        return Path(os.path.realpath(output)) / "projectbrain"

    def assert_no_history(self) -> None:
        history = read_run_history(self.root)
        self.assertTrue(history.available)
        self.assertIsNone(history.latest_attempt)
        self.assertIsNone(history.latest_success)
        self.assertIsNone(history.latest_partial)
        self.assertEqual(
            history.outcome_counts,
            {"success": 0, "partial": 0, "failure": 0, "cancelled": 0},
        )
        self.assertFalse((self.state_dir() / "run-history.json").exists())

    def test_no_attempt_is_recorded_before_a_confirmed_launch(self) -> None:
        self.write("README.md", "# Project\n")
        preview = curation_plan(self.root, "initial", Config(model="test/model"))
        self.assertFalse(preview.no_work)
        self.assert_no_history()

        with self.assertRaises(ProjectBrainError):
            run_curation(preview, confirmed=False)
        self.assert_no_history()

        lock = self.write(".projectbrain.lock", "other process")
        with self.assertRaises(ProjectBrainError):
            run_curation(preview, confirmed=True)
        self.assertEqual(lock.read_text(encoding="utf-8"), "other process")
        lock.unlink()
        self.assert_no_history()

    def test_no_work_and_guard_refusal_record_nothing(self) -> None:
        empty = curation_plan(self.root, "initial", Config(model="test/model"))
        self.assertTrue(empty.no_work)
        with patched_harness_run() as launch:
            self.assertEqual(run_curation(empty, confirmed=True), 0)
            launch.assert_not_called()
        self.assert_no_history()

        receipt = capture(self.root, "Approved evidence", [])
        relative = receipt.relative_to(self.root).as_posix()
        plan = curation_plan(self.root, "inbox", Config(model="test/model"))
        self.assertEqual(plan.inputs, [relative])
        self.write("knowledge/inbox/raw.txt", "raw material\n")
        with patched_harness_run() as launch:
            with self.assertRaises(ProjectBrainError):
                run_curation(plan, confirmed=True)
            launch.assert_not_called()
        self.assertFalse((self.root / ".projectbrain.lock").exists())
        self.assert_no_history()

    def test_success_records_mode_count_and_timestamps(self) -> None:
        self.write("README.md", "# Project\n")
        self.write("docs/guide.md", "# Guide\n")
        self.write("docs/sentinel-name-SECRET.md", "# Hidden name\n")
        plan = curation_plan(
            self.root,
            "initial",
            Config(harness="hermes", model="model-SECRET", provider="provider-SECRET"),
        )
        self.assertEqual(len(plan.inputs), 3)
        before = time.time_ns() // 1_000_000
        with patched_harness_run() as launch:
            launch.return_value = subprocess.CompletedProcess(plan.argv, 0)
            self.assertEqual(run_curation(plan, confirmed=True), 0)
        after = time.time_ns() // 1_000_000

        history = read_run_history(self.root)
        self.assertTrue(history.available)
        record = history.latest_attempt
        self.assertIsNotNone(record)
        assert record is not None
        self.assertEqual(record.outcome, "success")
        self.assertEqual(record.scope, "initial")
        self.assertEqual(record.input_count, 3)
        self.assertGreaterEqual(record.started_at_ms, before)
        self.assertLessEqual(record.ended_at_ms, after)
        self.assertEqual(
            record.duration_ms, record.ended_at_ms - record.started_at_ms
        )
        self.assertEqual(history.outcome_counts["success"], 1)
        self.assertIsNotNone(history.latest_success)
        self.assertIsNone(history.latest_partial)

        stored = (self.state_dir() / "run-history.json").read_text(encoding="utf-8")
        for forbidden in (
            "sentinel-name-SECRET",
            "model-SECRET",
            "provider-SECRET",
            str(self.root),
            "Project Brain curation mode",
        ):
            self.assertNotIn(forbidden, stored)
        self.assertFalse((self.root / ".projectbrain.lock").exists())

    def test_partial_for_nonzero_exit_and_keeps_edits(self) -> None:
        self.write("README.md", "# Project\n")
        plan = curation_plan(self.root, "initial", Config(model="test/model"))
        with patched_harness_run() as launch:
            launch.return_value = subprocess.CompletedProcess(plan.argv, 7)
            self.assertEqual(run_curation(plan, confirmed=True), 7)

        history = read_run_history(self.root)
        record = history.latest_attempt
        self.assertIsNotNone(record)
        assert record is not None
        self.assertEqual(record.outcome, "partial")
        self.assertEqual(record.scope, "initial")
        self.assertEqual(record.input_count, 1)
        self.assertEqual(history.outcome_counts["partial"], 1)
        self.assertIsNotNone(history.latest_partial)
        self.assertIsNone(history.latest_success)
        self.assertFalse((self.root / ".projectbrain.lock").exists())

    def test_partial_for_post_run_lint_failure_and_keeps_edits(self) -> None:
        self.write("README.md", "# Project\n")
        plan = curation_plan(self.root, "initial", Config(model="test/model"))

        def fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            self.write("knowledge/broken.md", "partial edit, not metadata")
            return subprocess.CompletedProcess(argv, 0)

        with patched_harness_run(side_effect=fake_run):
            self.assertEqual(run_curation(plan, confirmed=True), 1)

        self.assertTrue((self.root / "knowledge/broken.md").exists())
        history = read_run_history(self.root)
        record = history.latest_attempt
        self.assertIsNotNone(record)
        assert record is not None
        self.assertEqual(record.outcome, "partial")
        self.assertEqual(history.outcome_counts["partial"], 1)
        self.assertIsNone(history.latest_success)
        self.assertFalse((self.root / ".projectbrain.lock").exists())

    def test_post_run_validation_exception_records_partial_and_propagates(
        self,
    ) -> None:
        self.write("README.md", "# Project\n")
        plan = curation_plan(self.root, "initial", Config(model="test/model"))
        with (
            patched_harness_run() as launch,
            patch(
                "projectbrain.curation.validate",
                side_effect=RuntimeError("validation crashed"),
            ),
            self.assertRaises(RuntimeError),
        ):
            launch.return_value = subprocess.CompletedProcess(plan.argv, 0)
            run_curation(plan, confirmed=True)

        history = read_run_history(self.root)
        record = history.latest_attempt
        self.assertIsNotNone(record)
        assert record is not None
        self.assertEqual(record.outcome, "partial")
        self.assertEqual(record.scope, "initial")
        self.assertEqual(history.outcome_counts["partial"], 1)
        self.assertIsNone(history.latest_success)
        self.assertFalse((self.root / ".projectbrain.lock").exists())
        self.assertEqual(list(self.root.glob(".projectbrain-curation-*")), [])

    def test_launch_oserror_records_failure(self) -> None:
        self.write("README.md", "# Project\n")
        plan = curation_plan(self.root, "initial", Config(model="test/model"))
        with patched_harness_run(side_effect=FileNotFoundError("fake missing harness")):
            self.assertEqual(run_curation(plan, confirmed=True), 1)

        history = read_run_history(self.root)
        record = history.latest_attempt
        self.assertIsNotNone(record)
        assert record is not None
        self.assertEqual(record.outcome, "failure")
        self.assertEqual(history.outcome_counts["failure"], 1)
        self.assertIsNone(history.latest_success)
        self.assertFalse((self.root / ".projectbrain.lock").exists())

    def test_interruption_records_cancelled_and_releases_lock(self) -> None:
        self.write("README.md", "# Project\n")
        plan = curation_plan(self.root, "initial", Config(model="test/model"))
        with (
            patched_harness_run(side_effect=KeyboardInterrupt()),
            self.assertRaises(KeyboardInterrupt),
        ):
            run_curation(plan, confirmed=True)

        history = read_run_history(self.root)
        record = history.latest_attempt
        self.assertIsNotNone(record)
        assert record is not None
        self.assertEqual(record.outcome, "cancelled")
        self.assertEqual(record.scope, "initial")
        self.assertEqual(history.outcome_counts["cancelled"], 1)
        self.assertFalse((self.root / ".projectbrain.lock").exists())
        self.assertEqual(list(self.root.glob(".projectbrain-curation-*")), [])

    def test_best_effort_history_failure_warns_without_changing_outcome(self) -> None:
        self.write("README.md", "# Project\n")
        plan = curation_plan(
            self.root, "initial", Config(model="provider/model-SECRET")
        )
        failures = (
            RuntimeError(f"{self.root} provider prompt"),
            RunRecordResult(False, reason="secret detail"),
        )
        for failure in failures:
            with self.subTest(failure=type(failure).__name__):
                kwargs = (
                    {"side_effect": failure}
                    if isinstance(failure, BaseException)
                    else {"return_value": failure}
                )
                stream = io.StringIO()
                with (
                    patch(
                        "projectbrain.curation.run_history.record_run", **kwargs
                    ),
                    patched_harness_run() as launch,
                    contextlib.redirect_stdout(stream),
                ):
                    launch.return_value = subprocess.CompletedProcess(plan.argv, 0)
                    self.assertEqual(run_curation(plan, confirmed=True), 0)
                output = stream.getvalue()
                self.assertIn(HISTORY_WARNING, output)
                self.assertNotIn(str(self.root), output)
                self.assertNotIn("model-SECRET", output)
                self.assertNotIn("provider", output)
                self.assertNotIn("secret detail", output)
                self.assertFalse((self.root / ".projectbrain.lock").exists())

    def test_success_does_not_acknowledge_inputs(self) -> None:
        relative = capture(
            self.root, "Approved evidence", []
        ).relative_to(self.root).as_posix()
        plan = curation_plan(self.root, "inbox", Config(model="test/model"))
        self.assertEqual(plan.inputs, [relative])
        with patched_harness_run() as launch:
            launch.return_value = subprocess.CompletedProcess(plan.argv, 0)
            self.assertEqual(run_curation(plan, confirmed=True), 0)

        history = read_run_history(self.root)
        self.assertEqual(history.latest_attempt.outcome, "success")
        self.assertEqual(history.latest_attempt.scope, "inbox")
        self.assertEqual(history.latest_attempt.input_count, 1)
        self.assertEqual(pending_inbox(self.root, Config()), [relative])
        self.assertEqual(journal_records_readonly(self.root), ())
        self.assertFalse((self.root / ".projectbrain-private").exists())


if __name__ == "__main__":
    unittest.main()

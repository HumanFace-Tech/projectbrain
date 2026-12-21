"""Offline generic curation lifecycle tests with real fake-process harnesses.

These are tests-only checks against synthetic temporary Git repositories,
homes and fake executables. No test launches a real harness, reads a real
profile or credentials, contacts a network endpoint, or makes a model call.

The fake executable exercises only the generic curation lifecycle: lock and
manifest handling, exit statuses, cleanup, and run-history outcomes. It does
not demonstrate harness isolation, credentials, permissions, or model calls.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from test_projectbrain import ProjectCase

from projectbrain.curation import curation_plan, run_curation
from projectbrain.repository import CURATION_MANIFEST_PREFIX, Config, capture
from projectbrain.run_history import read_run_history

FAKE_OPENCODE = r'''#!@PYTHON@
import json
import os
import stat
import sys
from pathlib import Path


def main():
    root = Path(os.getcwd())
    lock = root / ".projectbrain.lock"
    manifests = sorted(root.glob(".projectbrain-curation-*.json"))
    manifest = manifests[0] if len(manifests) == 1 else None
    record = {
        "argv": sys.argv,
        "cwd": str(root),
        "lock_present": lock.is_file(),
        "lock_text": lock.read_text(encoding="utf-8") if lock.is_file() else None,
        "manifest_names": [path.name for path in manifests],
        "manifest_mode": (
            stat.S_IMODE(manifest.stat().st_mode) if manifest is not None else None
        ),
        "manifest_data": (
            json.loads(manifest.read_text(encoding="utf-8"))
            if manifest is not None else None
        ),
    }
    Path(os.environ["PB_FAKE_RECORD"]).write_text(
        json.dumps(record, sort_keys=True), encoding="utf-8"
    )
    mode = os.environ.get("PB_FAKE_MODE", "success")
    if mode == "change-receipt":
        receipt = root / record["manifest_data"][0]
        text = receipt.read_text(encoding="utf-8")
        receipt.write_text(text.replace("status: pending", "status: processed"), encoding="utf-8")
    if mode in {"lint", "exit7"}:
        (root / "knowledge" / "broken.md").write_text(
            "partial edit without metadata\n", encoding="utf-8"
        )
    if mode == "exit7":
        return 7
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''


class OfflineHarnessCase(ProjectCase):
    def setUp(self) -> None:
        super().setUp()
        self.bin_dir = self.base / "bin"
        self.bin_dir.mkdir(exist_ok=True)
        git = shutil.which("git")
        if git is not None:
            (self.bin_dir / "git").symlink_to(git)
        self.record = self.base / "fake-record.json"

    def write_executable(self, name: str, source: str) -> Path:
        path = self.bin_dir / name
        path.write_text(source, encoding="utf-8")
        path.chmod(0o755)
        return path

    @contextlib.contextmanager
    def harness_environment(self, **extra: str):
        environment = {
            "PATH": str(self.bin_dir),
            "HOME": str(self.home),
        }
        environment.update(extra)
        with patch.dict(os.environ, environment, clear=True):
            yield

    def manifest_paths(self) -> list[Path]:
        return list(self.root.glob(f"{CURATION_MANIFEST_PREFIX}*"))


class GenericRunCurationLifecycleTests(OfflineHarnessCase):
    def setUp(self) -> None:
        super().setUp()
        self.init(Config(harness="opencode", model="test/model"))
        self.write("README.md", "# Project\n")
        self.write_executable(
            "opencode",
            FAKE_OPENCODE.replace("@PYTHON@", sys.executable),
        )

    def fake_env(self, mode: str) -> contextlib.AbstractContextManager[None]:
        return self.harness_environment(
            PB_FAKE_RECORD=str(self.record), PB_FAKE_MODE=mode
        )

    def plan(self):
        return curation_plan(
            self.root, "initial", Config(harness="opencode", model="test/model")
        )

    def test_success_observes_lock_and_manifest_then_records_history(self) -> None:
        plan = self.plan()
        self.assertEqual(plan.inputs, ["README.md"])
        output = io.StringIO()
        with self.fake_env("success"), contextlib.redirect_stdout(output):
            code = run_curation(plan, confirmed=True)
        self.assertEqual(code, 0)

        recorded = json.loads(self.record.read_text(encoding="utf-8"))
        self.assertEqual(recorded["cwd"], str(self.root))
        self.assertTrue(recorded["lock_present"])
        self.assertTrue(recorded["lock_text"].startswith("pid="))
        self.assertEqual(len(recorded["manifest_names"]), 1)
        manifest_name = recorded["manifest_names"][0]
        self.assertTrue(manifest_name.startswith(CURATION_MANIFEST_PREFIX))
        self.assertEqual(recorded["manifest_mode"], 0o600)
        self.assertEqual(recorded["manifest_data"], plan.inputs)
        argv = recorded["argv"]
        self.assertIn("run", argv)
        self.assertNotIn("--dir", argv)
        self.assertEqual(argv[argv.index("--model") + 1], "test/model")
        self.assertTrue(any(manifest_name in arg for arg in argv[1:]))

        self.assertFalse((self.root / ".projectbrain.lock").exists())
        self.assertEqual(self.manifest_paths(), [])
        history = read_run_history(self.root)
        self.assertTrue(history.available)
        self.assertIsNotNone(history.latest_attempt)
        assert history.latest_attempt is not None
        self.assertEqual(history.latest_attempt.outcome, "success")
        self.assertEqual(history.latest_attempt.scope, "initial")
        self.assertEqual(history.latest_attempt.input_count, 1)
        self.assertEqual(history.outcome_counts["success"], 1)

    def test_inbox_reports_failure_when_harness_changes_receipt(self) -> None:
        receipt = capture(self.root, "Approved project evidence", ["README.md"])
        plan = curation_plan(self.root, "inbox", Config(harness="opencode", model="test/model"))
        output = io.StringIO()
        with self.fake_env("change-receipt"), contextlib.redirect_stdout(output):
            code = run_curation(plan, confirmed=True)
        self.assertEqual(code, 1)
        self.assertIn("A selected receipt changed", output.getvalue())
        self.assertNotIn("pb journal acknowledge", output.getvalue())
        self.assertIn("status: processed", receipt.read_text(encoding="utf-8"))
        self.assertEqual(self.manifest_paths(), [])
        self.assertFalse((self.root / ".projectbrain.lock").exists())
        self.assertEqual(read_run_history(self.root).outcome_counts["partial"], 1)

    def test_post_lint_failure_keeps_edits_records_partial_and_cleans_up(
        self,
    ) -> None:
        plan = self.plan()
        output = io.StringIO()
        with self.fake_env("lint"), contextlib.redirect_stdout(output):
            code = run_curation(plan, confirmed=True)
        self.assertEqual(code, 1)
        self.assertIn(
            "Curation failed or post-run lint failed", output.getvalue()
        )
        self.assertTrue((self.root / "knowledge" / "broken.md").exists())
        self.assertFalse((self.root / ".projectbrain.lock").exists())
        self.assertEqual(self.manifest_paths(), [])
        history = read_run_history(self.root)
        self.assertIsNotNone(history.latest_attempt)
        assert history.latest_attempt is not None
        self.assertEqual(history.latest_attempt.outcome, "partial")
        self.assertEqual(history.outcome_counts["partial"], 1)

    def test_nonzero_exit_keeps_edits_records_partial_and_cleans_up(self) -> None:
        plan = self.plan()
        output = io.StringIO()
        with self.fake_env("exit7"), contextlib.redirect_stdout(output):
            code = run_curation(plan, confirmed=True)
        self.assertEqual(code, 7)
        self.assertTrue((self.root / "knowledge" / "broken.md").exists())
        self.assertFalse((self.root / ".projectbrain.lock").exists())
        self.assertEqual(self.manifest_paths(), [])
        history = read_run_history(self.root)
        self.assertIsNotNone(history.latest_attempt)
        assert history.latest_attempt is not None
        self.assertEqual(history.latest_attempt.outcome, "partial")
        self.assertEqual(history.outcome_counts["partial"], 1)

    def test_launch_failure_cleans_up_and_records_failure(self) -> None:
        plan = self.plan()
        (self.bin_dir / "opencode").unlink()
        output = io.StringIO()
        with self.fake_env("success"), contextlib.redirect_stdout(output):
            code = run_curation(plan, confirmed=True)
        self.assertEqual(code, 1)
        self.assertIn("Harness launch failed", output.getvalue())
        self.assertFalse(self.record.exists())
        self.assertFalse((self.root / ".projectbrain.lock").exists())
        self.assertEqual(self.manifest_paths(), [])
        history = read_run_history(self.root)
        self.assertIsNotNone(history.latest_attempt)
        assert history.latest_attempt is not None
        self.assertEqual(history.latest_attempt.outcome, "failure")
        self.assertEqual(history.outcome_counts["failure"], 1)


if __name__ == "__main__":
    unittest.main()

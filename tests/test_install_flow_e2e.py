"""Real terminal install flows, confined to disposable profiles; no harness calls."""

from __future__ import annotations

import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

try:
    import pexpect
except ImportError:
    pexpect = None


@unittest.skipUnless(pexpect is not None, "pexpect is not installed")
class InstallFlowE2ETests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(prefix="pb-install-e2e-")
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.repo = Path(__file__).resolve().parents[1]
        self.profile = self.home / "opencode"
        self.profile.mkdir()
        self.env = {**os.environ, "HOME": str(self.home),
                    "XDG_CONFIG_HOME": str(self.home / "xdg"),
                    "OPENCODE_CONFIG_DIR": str(self.profile),
                    "HERMES_HOME": str(self.home / "hermes"),
                    "PYTHONPATH": str(self.repo), "PYTHONIOENCODING": "utf-8",
                    "NO_COLOR": "1", "TERM": "xterm-256color",
                    "PROMPT_TOOLKIT_NO_CPR": "1"}
        preview = subprocess.run(
            [sys.executable, "-m", "projectbrain", "install", "--harness", "opencode", "--dry-run"],
            cwd=self.home, env=self.env, text=True, capture_output=True, timeout=15, check=False,
        )
        self.assertEqual(preview.returncode, 0, preview.stderr)
        self.assertEqual(list(self.profile.iterdir()), [])

    def run_install(self, answer: str | None) -> str:
        transcript = io.StringIO()
        child = pexpect.spawn(sys.executable, ["-m", "projectbrain", "install"],
                              cwd=str(self.home), env=self.env, encoding="utf-8",
                              timeout=15, dimensions=(40, 240))
        self.addCleanup(child.close, force=True)
        child.logfile_read = transcript
        child.expect_exact("Choose integrations")
        child.send(" \r")
        if answer is not None:
            child.expect_exact("Install these integrations?")
            child.send(answer + "\r")
        child.expect(pexpect.EOF)
        child.close()
        self.assertEqual(child.exitstatus, 0, transcript.getvalue())
        output = transcript.getvalue()
        self.assertNotIn("SKILL.md", output)
        self.assertNotIn("references/curation.md", output)
        self.assertNotIn(str(self.repo / "projectbrain/assets"), output)
        self.assertLessEqual(output.count(" → "), 3, output)
        return output

    def test_fresh_install_then_no_confirmation_when_up_to_date(self) -> None:
        output = self.run_install("y")
        self.assertIn("📦 OpenCode — ready to install (20 files)", output)
        for label, count in (("skills/project-brain/", 17), ("commands/", 1), ("agents/", 2)):
            self.assertIn(f"{label} → {self.profile / label} ({count} files)", output)
        self.assertEqual(output.count(" → "), 3)
        self.assertIn("Installed 20 files.", output)
        files = [path for path in self.profile.rglob("*") if path.is_file()]
        self.assertEqual(len(files), 20)
        before = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in files}

        output = self.run_install(None)
        self.assertIn("✅ OpenCode is already installed and up to date — nothing to do.", output)
        self.assertNotIn("Install these integrations?", output)
        self.assertNotIn(" → ", output)
        self.assertEqual(before, {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in files})
        self.assertFalse((self.home / "hermes").exists())

    def test_declining_install_writes_nothing(self) -> None:
        output = self.run_install("n")
        self.assertEqual(output.count(" → "), 3)
        self.assertIn("Cancelled.", output)
        self.assertEqual(list(self.profile.iterdir()), [])
        self.assertFalse((self.home / "hermes").exists())

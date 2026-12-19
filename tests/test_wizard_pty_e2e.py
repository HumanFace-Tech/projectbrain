"""Real terminal wizard flows in disposable homes; no harness or model calls."""

from __future__ import annotations

import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

try:
    import pexpect
except ImportError:
    pexpect = None

from projectbrain.repository import Config, capture, initialize, load_config
from projectbrain.run_history import record_run

SENTINEL = "RAW-PRIVATE-SENTINEL"
BASE_MS = 1_700_000_000_000


@unittest.skipUnless(pexpect is not None, "pexpect is not installed")
class WizardPtyE2ETests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(prefix="pb-wizard-e2e-")
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.home = self.base / "home"
        self.home.mkdir()
        self.repo = self.base / "repo"
        self.repo.mkdir()
        self.fake_bin = self.base / "bin"
        self.fake_bin.mkdir()
        self.harness_log = self.base / "harness.log"
        self.profiles = {
            "opencode": self.home / "opencode-profile",
            "hermes": self.home / "hermes",
            "claude": self.home / "claude",
        }
        self.install_fake_harnesses()
        overrides = {
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.home / "xdg"),
            "OPENCODE_CONFIG_DIR": str(self.profiles["opencode"]),
            "HERMES_HOME": str(self.profiles["hermes"]),
            "CLAUDE_CONFIG_DIR": str(self.profiles["claude"]),
            "PB_TEST_HARNESS_LOG": str(self.harness_log),
            "NO_COLOR": "1",
            "TERM": "xterm-256color",
            "PROMPT_TOOLKIT_NO_CPR": "1",
            "PATH": os.pathsep.join(
                [str(self.fake_bin), os.environ.get("PATH", "")]
            ),
        }
        self.environment = patch.dict(os.environ, overrides)
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.env = {
            **os.environ,
            "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
            "PYTHONIOENCODING": "utf-8",
        }

    def install_fake_harnesses(self) -> None:
        for name in ("opencode", "hermes", "claude"):
            script = self.fake_bin / name
            script.write_text(
                f"#!{sys.executable}\n"
                "import json, os, sys\n"
                "log = os.environ.get('PB_TEST_HARNESS_LOG')\n"
                "if log:\n"
                "    with open(log, 'a', encoding='utf-8') as handle:\n"
                f"        handle.write(json.dumps({{'name': {name!r}, "
                "'argv': sys.argv[1:], 'cwd': os.getcwd(), "
                "'home': os.environ.get('HOME')}) + '\\n')\n"
                "if sys.argv[1:] == ['models']:\n"
                "    sys.exit(1)\n"
                "sys.exit(42)\n",
                encoding="utf-8",
            )
            script.chmod(
                script.stat().st_mode
                | stat.S_IXUSR
                | stat.S_IXGRP
                | stat.S_IXOTH
            )

    def git(self, *args: str) -> str:
        result = subprocess.run(
            ["git", *args],
            cwd=self.repo,
            env=self.env,
            text=True,
            capture_output=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def commit_all(self, message: str) -> None:
        self.git("add", "-A")
        self.git(
            "-c", "user.email=test@example.invalid",
            "-c", "user.name=Test",
            "-c", "commit.gpgsign=false",
            "commit", "-qm", message,
        )

    def write(self, relative: str, text: str) -> Path:
        target = self.repo / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        return target

    def write_bytes(self, relative: str, data: bytes) -> Path:
        target = self.repo / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        return target

    def page(
        self,
        relative: str,
        identity: str,
        *,
        page_type: str = "concept",
        status: str = "current",
    ) -> Path:
        return self.write(
            relative,
            f"---\nid: {identity}\ntitle: Page\ntype: {page_type}\n"
            f"status: {status}\n---\n\n# Page\n",
        )

    def record(
        self,
        *,
        outcome: str,
        duration_ms: int,
        started_at_ms: int,
        input_count: int = 1,
    ) -> None:
        result = record_run(
            self.repo,
            outcome=outcome,
            scope="inbox",
            started_at_ms=started_at_ms,
            ended_at_ms=started_at_ms + duration_ms,
            input_count=input_count,
        )
        self.assertTrue(result.ok, result.reason)

    def snapshot_tree(self, root: Path) -> dict[str, object]:
        entries: dict[str, object] = {}
        for directory, dirs, files in os.walk(root):
            current = Path(directory)
            if current == self.repo:
                dirs[:] = [name for name in dirs if name != ".git"]
            dirs.sort()
            for name in sorted(dirs):
                path = current / name
                entries[path.relative_to(root).as_posix()] = "dir"
            for name in sorted(files):
                path = current / name
                entries[path.relative_to(root).as_posix()] = path.read_bytes()
        return entries

    def snapshot(self) -> dict[str, object]:
        return self.snapshot_tree(self.repo)

    def populated_repository(self) -> None:
        self.git("init", "-q")
        initialize(self.repo, Config())
        capture(self.repo, SENTINEL + " approved summary", [])
        self.write("knowledge/inbox/meeting-SECRET.txt", SENTINEL + " minutes\n")
        self.write_bytes(
            "knowledge/inbox/binary-SECRET.txt", b"\x00" + SENTINEL.encode()
        )
        self.write("knowledge/inbox/data-SECRET.json", '{"x": "unsupported"}\n')
        self.page("knowledge/overview.md", "overview", page_type="overview")
        self.page("knowledge/concepts/retention.md", "retention")
        self.write(
            "knowledge/sources/source-record.md",
            "---\nid: source-record-01\ntitle: Record\ntype: concept\n"
            "status: current\n---\n\n# Record\n",
        )
        self.record(
            outcome="success", duration_ms=120, started_at_ms=BASE_MS
        )
        self.record(
            outcome="failure", duration_ms=40, started_at_ms=BASE_MS + 1_000
        )
        self.write(".gitignore", ".projectbrain-private/\n")
        self.write("tracked.txt", "original\n")
        private = self.repo / ".projectbrain-private"
        private.mkdir(mode=0o700)
        os.chmod(private, 0o700)
        private_secret = private / "private-secret.txt"
        private_secret.write_text(SENTINEL + " private\n", encoding="utf-8")
        os.chmod(private_secret, 0o600)
        self.commit_all("baseline")
        self.write("tracked.txt", "unstaged edit\n")

    def spawn(self) -> tuple[pexpect.spawn, io.StringIO]:
        transcript = io.StringIO()
        child = pexpect.spawn(
            sys.executable,
            ["-m", "projectbrain"],
            cwd=str(self.repo),
            env=self.env,
            encoding="utf-8",
            timeout=15,
            dimensions=(40, 240),
        )
        self.addCleanup(child.close, force=True)
        child.logfile_read = transcript
        return child, transcript

    def finish(
        self, child: pexpect.spawn, transcript: io.StringIO, expected: int
    ) -> str:
        child.expect(pexpect.EOF)
        child.close()
        output = transcript.getvalue()
        self.assertEqual(child.exitstatus, expected, output)
        return output

    def choose_menu(self, child: pexpect.spawn, downs: int) -> None:
        child.expect_exact("What would you like to do?")
        child.send("\x1b[B" * downs + "\r")

    def test_pty_menu_arrow_navigation_inspects_knowledge_first_status(self) -> None:
        self.populated_repository()
        before = self.snapshot()
        before_home = self.snapshot_tree(self.home)
        child, transcript = self.spawn()
        self.choose_menu(child, 5)
        child.expect_exact("Project path (inside an existing Git repository)")
        child.send("\r")
        output = self.finish(child, transcript, 0)

        self.assertIn("Project Brain / Inspect / status", output)
        status = output[output.index("Project Brain / Inspect / status"):]
        self.assertRegex(status, r"Pending receipts\s+1")
        self.assertRegex(status, r"Raw drops \(pending\)\s+1")
        self.assertRegex(status, r"Blocked inputs\s+2")
        self.assertRegex(status, r"Inbox scan\s+complete")
        self.assertRegex(status, r"Canonical pages\s+2")
        self.assertRegex(status, r"Catalog records\s+1")
        self.assertRegex(status, r"Folders\s+2")
        self.assertRegex(status, r"Knowledge scan\s+complete")
        self.assertRegex(status, r"Run state\s+failure")
        self.assertRegex(
            status,
            r"Latest attempt\s+failure - inbox with 1 input\(s\), 40 ms",
        )
        self.assertRegex(
            status,
            r"Latest success\s+success - inbox with 1 input\(s\), 120 ms",
        )
        self.assertRegex(status, r"Latest partial\s+none")
        self.assertRegex(
            status,
            r"Run outcomes\s+success=1, partial=0, failure=1, cancelled=0",
        )
        self.assertRegex(status, r"Worker liveness\s+unknown")
        self.assertRegex(status, r"Working tree\s+modified")
        self.assertRegex(status, r"Changed files\s+1")
        self.assertLess(
            status.index("Pending receipts"), status.index("Working tree")
        )
        self.assertNotIn('"dirty":', status)
        self.assertNotIn("\x1b", status)

        for value in (
            SENTINEL,
            "meeting-SECRET",
            "binary-SECRET",
            "data-SECRET",
            "private-secret",
            "overview.md",
            "retention.md",
            "source-record.md",
        ):
            self.assertNotIn(value, output)
        self.assertNotIn(str(self.repo), status)
        self.assertNotIn(str(self.base), status)
        self.assertNotIn(str(self.home), output)
        self.assertFalse(self.harness_log.exists())
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.snapshot_tree(self.home), before_home)
        self.assertFalse((self.repo / ".projectbrain-private/inbox").exists())
        for path in self.profiles.values():
            self.assertFalse(path.exists(), path)

    def test_pty_configure_unavailable_models_falls_back_to_unverified_manual(
        self,
    ) -> None:
        self.git("init", "-q")
        initialize(self.repo, Config())
        before_home = self.snapshot_tree(self.home)
        child, transcript = self.spawn()
        self.choose_menu(child, 2)
        child.expect_exact("Project path (inside an existing Git repository)")
        child.send("\r")
        child.expect_exact("Save curator settings to")
        child.send("\r")
        child.expect_exact("Curator harness")
        child.send("\x1b[B\r")
        child.expect_exact("Model selection")
        child.send("\x1b[B\r")
        child.expect_exact(
            "Model ID (typed by hand; not verified against the advertised catalog)"
        )
        child.send("test-org/example-model\r")
        child.expect_exact("Save these curator settings?")
        child.send("y\r")
        output = self.finish(child, transcript, 0)

        self.assertIn(
            "Advertised OpenCode models are unavailable: "
            "opencode models exited with a nonzero status.",
            output,
        )
        self.assertIn(
            "Enter the model ID by hand; Project Brain cannot verify it.",
            output,
        )
        self.assertIn("not verified against the advertised catalog", output)
        self.assertIn(
            "Model test-org/example-model was not verified against the "
            "advertised catalog.",
            output,
        )
        self.assertIn("Curator settings saved.", output)
        self.assertEqual(
            load_config(self.repo),
            Config(harness="opencode", model="test-org/example-model"),
        )
        self.assertTrue(self.harness_log.exists())
        records = [
            json.loads(line)
            for line in self.harness_log.read_text(encoding="utf-8").splitlines()
            if line
        ]
        self.assertEqual(len(records), 1, records)
        self.assertEqual(records[0]["name"], "opencode")
        self.assertEqual(records[0]["argv"], ["models"])
        self.assertEqual(Path(records[0]["cwd"]).resolve(), self.repo.resolve())
        self.assertEqual(records[0]["home"], str(self.home))
        self.assertEqual(self.snapshot_tree(self.home), before_home)
        for path in self.profiles.values():
            self.assertFalse(path.exists(), path)
        self.assertFalse((self.home / "xdg" / "projectbrain" / "config.toml").exists())
        self.assertFalse((self.repo / ".projectbrain-private").exists())

    def test_ctrl_c_at_menu_cancels_130_without_writes(self) -> None:
        self.git("init", "-q")
        initialize(self.repo, Config())
        before = self.snapshot()
        before_home = self.snapshot_tree(self.home)
        child, transcript = self.spawn()
        child.expect_exact("What would you like to do?")
        child.sendintr()
        child.expect(pexpect.EOF)
        child.close()
        output = transcript.getvalue()
        self.assertEqual(child.exitstatus, 130, output)
        self.assertIn("pb: cancelled", output)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.snapshot_tree(self.home), before_home)
        self.assertFalse(self.harness_log.exists())
        for path in self.profiles.values():
            self.assertFalse(path.exists(), path)

    def test_eof_in_configure_cancels_130_without_writes(self) -> None:
        self.git("init", "-q")
        initialize(self.repo, Config())
        before = self.snapshot()
        before_home = self.snapshot_tree(self.home)
        child, transcript = self.spawn()
        self.choose_menu(child, 2)
        child.expect_exact("Project path (inside an existing Git repository)")
        child.send("\r")
        child.expect_exact("Save curator settings to")
        child.send("\r")
        child.expect_exact("Curator harness")
        child.send("\x1b[B\x1b[B\r")
        child.expect_exact("Model selection")
        child.send("\r")
        child.expect_exact("Hermes provider for this scope")
        child.sendeof()
        child.expect(pexpect.EOF)
        child.close()
        output = transcript.getvalue()
        self.assertEqual(child.exitstatus, 130, output)
        self.assertIn("pb: cancelled", output)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.snapshot_tree(self.home), before_home)
        self.assertFalse(self.harness_log.exists())
        for path in self.profiles.values():
            self.assertFalse(path.exists(), path)

    def test_no_tty_prints_help_without_escapes_and_no_writes(self) -> None:
        self.git("init", "-q")
        initialize(self.repo, Config())
        before = self.snapshot()
        before_home = self.snapshot_tree(self.home)
        result = subprocess.run(
            [sys.executable, "-m", "projectbrain"],
            cwd=self.repo,
            env=self.env,
            stdin=subprocess.DEVNULL,
            text=True,
            capture_output=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("usage: pb", result.stdout)
        self.assertIn("install", result.stdout)
        self.assertIn("status", result.stdout)
        self.assertNotIn("What would you like to do?", result.stdout)
        self.assertNotIn("\x1b", result.stdout + result.stderr)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.snapshot_tree(self.home), before_home)
        self.assertFalse(self.harness_log.exists())


if __name__ == "__main__":
    unittest.main()

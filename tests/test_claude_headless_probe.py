"""Offline fake-executable contract probe for Claude Code headless flags.

This module is tests-only. It creates a synthetic executable named ``claude``
inside a temporary directory and runs it with a synthetic prompt. It never
calls a real Claude Code binary, reads or writes a real profile, or makes a
network or model request.

The probe checks the caller side of the documented headless contract only:
the exact flags, a temp-only working directory and home, explicit credential
environment, non-interactive standard input, JSON result parsing and failure
handling. The fake is cooperative. It cannot prove that Claude Code honors
``--bare``, skips hooks/skills/commands/subagents/MCP/CLAUDE.md, avoids a
subscription login, enforces ``--allowedTools`` or ``--permission-mode
dontAsk``, or uses a particular endpoint, model, cost or provider terms.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import patch

SYNTHETIC_PROMPT = "Report the synthetic marker without using tools."
# A test fixture token, not a Project Brain production allowlist.
SYNTHETIC_TOOL = "SyntheticToolFixture"
SYNTHETIC_RESULT = "synthetic result"

REASON_HARNESS_TIMED_OUT = "the fake harness timed out"
REASON_HARNESS_FAILED = "the fake harness exited with a nonzero code"
REASON_LAUNCH_FAILED = "the fake harness could not be started"
REASON_RESULT_MALFORMED = "the harness output is not a valid result object"
REASON_RESULT_ERROR = "the result object reports an error"

FAKE_SOURCE = r'''#!@PYTHON@
"""Synthetic fake claude executable for offline contract tests."""

import json
import os
import sys
import time
from pathlib import Path


def record(payload):
    target = os.environ.get("PB_FAKE_RECORD")
    if not target:
        return
    Path(target).write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")


def main():
    stdin_is_tty = sys.stdin.isatty()
    stdin_bytes = -1
    if not stdin_is_tty:
        try:
            stdin_bytes = len(sys.stdin.buffer.read())
        except OSError:
            stdin_bytes = -1
    payload = {
        "argv": sys.argv,
        "cwd": os.getcwd(),
        "env": dict(os.environ),
        "pid": os.getpid(),
        "stdin_bytes": stdin_bytes,
        "stdin_is_tty": stdin_is_tty,
    }
    mode = os.environ.get("PB_FAKE_MODE", "json")
    delay = float(os.environ.get("PB_FAKE_DELAY", "0") or "0")
    record(payload)
    if delay > 0:
        time.sleep(delay)
    if mode == "json":
        print(json.dumps({
            "type": "result",
            "is_error": False,
            "result": "synthetic result",
        }))
        return 0
    if mode == "is_error":
        print(json.dumps({
            "type": "result",
            "is_error": True,
            "result": "synthetic error result",
        }))
        return 0
    if mode == "malformed":
        print("not-json")
        return 0
    if mode == "wrong_type":
        print(json.dumps({"type": "assistant", "result": "synthetic"}))
        return 0
    if mode == "fail":
        sys.stderr.write("synthetic failure\n")
        return 7
    sys.stderr.write("unknown fake mode\n")
    return 64


if __name__ == "__main__":
    raise SystemExit(main())
'''


@dataclass(frozen=True)
class HeadlessOutcome:
    status: str
    reason: str = ""
    returncode: int | None = None
    result: str | None = None


def build_headless_argv(executable: Path, prompt: str, tool: str) -> list[str]:
    """Return the expected headless invocation for the synthetic probe."""
    return [
        str(executable),
        "--bare",
        "-p",
        prompt,
        "--allowedTools",
        tool,
        "--permission-mode",
        "dontAsk",
        "--output-format",
        "json",
    ]


def run_fake_headless(
    executable: Path,
    prompt: str,
    workdir: Path,
    *,
    home: Path,
    config_dir: Path,
    extra_env: dict[str, str] | None = None,
    timeout: float = 10.0,
) -> HeadlessOutcome:
    """Run the synthetic executable with an explicit, minimal environment."""
    argv = build_headless_argv(executable, prompt, SYNTHETIC_TOOL)
    environment = {
        "PATH": "/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "HOME": str(home),
        "CLAUDE_CONFIG_DIR": str(config_dir),
    }
    if extra_env:
        environment.update(extra_env)
    try:
        process = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=workdir,
            env=environment,
            text=True,
            encoding="utf-8",
            errors="replace",
            start_new_session=True,
        )
    except OSError:
        return HeadlessOutcome("failed", REASON_LAUNCH_FAILED)
    try:
        stdout, _stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.communicate()
        return HeadlessOutcome(
            "timed_out", REASON_HARNESS_TIMED_OUT, process.returncode
        )
    if process.returncode != 0:
        return HeadlessOutcome(
            "failed", REASON_HARNESS_FAILED, process.returncode
        )
    try:
        payload = json.loads(stdout)
    except json.JSONDecodeError:
        return HeadlessOutcome("failed", REASON_RESULT_MALFORMED, 0)
    if (
        not isinstance(payload, dict)
        or payload.get("type") != "result"
        or not isinstance(payload.get("is_error"), bool)
        or not isinstance(payload.get("result"), str)
    ):
        return HeadlessOutcome("failed", REASON_RESULT_MALFORMED, 0)
    if payload["is_error"]:
        return HeadlessOutcome("failed", REASON_RESULT_ERROR, 0)
    return HeadlessOutcome("ok", "", 0, payload["result"])


class ClaudeHeadlessProbeTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(prefix="pb-claude-headless-")
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.bin_dir = self.base / "bin"
        self.bin_dir.mkdir()
        self.workdir = self.base / "repo"
        self.workdir.mkdir()
        self.home = self.base / "home"
        self.home.mkdir()
        self.profile = self.base / "claude-profile"
        self.profile.mkdir()
        self.record_path = self.base / "record.json"
        self.executable = self.bin_dir / "claude"
        self.executable.write_text(
            FAKE_SOURCE.replace("@PYTHON@", sys.executable),
            encoding="utf-8",
        )
        self.executable.chmod(0o755)

    def run_probe(
        self,
        *,
        mode: str = "json",
        delay: float = 0.0,
        extra_env: dict[str, str] | None = None,
        timeout: float = 10.0,
        executable: Path | None = None,
    ) -> HeadlessOutcome:
        environment = {
            "PB_FAKE_RECORD": str(self.record_path),
            "PB_FAKE_MODE": mode,
            "PB_FAKE_DELAY": str(delay),
        }
        if extra_env:
            environment.update(extra_env)
        return run_fake_headless(
            executable if executable is not None else self.executable,
            SYNTHETIC_PROMPT,
            self.workdir,
            home=self.home,
            config_dir=self.profile,
            extra_env=environment,
            timeout=timeout,
        )

    def read_record(self) -> dict[str, Any]:
        return json.loads(self.record_path.read_text(encoding="utf-8"))

    def test_invocation_has_exact_documented_flags_and_runs_noninteractively(
        self,
    ) -> None:
        outcome = self.run_probe()
        self.assertEqual(outcome.status, "ok", outcome.reason)
        self.assertEqual(outcome.result, SYNTHETIC_RESULT)
        recorded = self.read_record()
        self.assertEqual(
            recorded["argv"],
            [
                str(self.executable),
                "--bare",
                "-p",
                SYNTHETIC_PROMPT,
                "--allowedTools",
                SYNTHETIC_TOOL,
                "--permission-mode",
                "dontAsk",
                "--output-format",
                "json",
            ],
        )
        self.assertFalse(recorded["stdin_is_tty"])
        self.assertEqual(recorded["stdin_bytes"], 0)
        self.assertEqual(recorded["cwd"], str(self.workdir))
        self.assertEqual(recorded["env"]["HOME"], str(self.home))
        self.assertEqual(recorded["env"]["CLAUDE_CONFIG_DIR"], str(self.profile))
        self.assertEqual(list(self.profile.iterdir()), [])

    def test_environment_passes_only_explicit_credentials(self) -> None:
        with patch.dict(
            os.environ,
            {
                "ANTHROPIC_API_KEY": "ambient-synthetic-placeholder",
                "PB_AMBIENT_SENTINEL": "ambient-value",
            },
        ):
            outcome = self.run_probe(
                extra_env={
                    "ANTHROPIC_API_KEY": "explicit-synthetic-placeholder",
                }
            )
        self.assertEqual(outcome.status, "ok", outcome.reason)
        recorded_env = self.read_record()["env"]
        self.assertEqual(
            recorded_env["ANTHROPIC_API_KEY"],
            "explicit-synthetic-placeholder",
        )
        self.assertNotIn("PB_AMBIENT_SENTINEL", recorded_env)
        self.assertEqual(recorded_env["HOME"], str(self.home))
        self.assertEqual(recorded_env["CLAUDE_CONFIG_DIR"], str(self.profile))

    def test_nonzero_exit_is_reported_as_a_harness_failure(self) -> None:
        outcome = self.run_probe(mode="fail")
        self.assertEqual(outcome.status, "failed")
        self.assertEqual(outcome.reason, REASON_HARNESS_FAILED)
        self.assertEqual(outcome.returncode, 7)
        self.assertIsNone(outcome.result)

    def test_invalid_or_error_result_objects_are_not_accepted(self) -> None:
        cases = (
            ("malformed", REASON_RESULT_MALFORMED),
            ("wrong_type", REASON_RESULT_MALFORMED),
            ("is_error", REASON_RESULT_ERROR),
        )
        for mode, expected_reason in cases:
            with self.subTest(mode=mode):
                self.record_path.unlink(missing_ok=True)
                outcome = self.run_probe(mode=mode)
                self.assertEqual(outcome.status, "failed")
                self.assertEqual(outcome.reason, expected_reason)
                self.assertEqual(outcome.returncode, 0)
                self.assertIsNone(outcome.result)

    def test_missing_executable_is_reported_without_launching_anything(self) -> None:
        outcome = self.run_probe(executable=self.bin_dir / "missing")
        self.assertEqual(outcome.status, "failed")
        self.assertEqual(outcome.reason, REASON_LAUNCH_FAILED)
        self.assertFalse(self.record_path.exists())

    def test_timeout_kills_and_reaps_the_fake_executable(self) -> None:
        started = time.monotonic()
        outcome = self.run_probe(mode="json", delay=5.0, timeout=1.0)
        elapsed = time.monotonic() - started
        self.assertEqual(outcome.status, "timed_out")
        self.assertEqual(outcome.reason, REASON_HARNESS_TIMED_OUT)
        self.assertLess(elapsed, 4.0)
        recorded = self.read_record()
        pid = int(recorded["pid"])
        self.assertFalse(Path(f"/proc/{pid}").exists())


if __name__ == "__main__":
    unittest.main()

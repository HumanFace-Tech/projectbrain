"""run_curation Claude branch lifecycle test (task 2.6 M6)."""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_claude_dispatch import FAKE_CLAUDE

from projectbrain import curation, run_history
from projectbrain.claude_policy import (
    RequestedBinding,
    load_standing_policy,
    prepare_binding,
)
from projectbrain.repository import Config, initialize

MODEL = "qwen4-synthetic"


class ClaudeLifecycleCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.root = self.base / "repo"
        self.root.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        (self.root / ".gitignore").write_text(".projectbrain-private/\n", encoding="utf-8")
        (self.root / "README.md").write_text(
            "# Synthetic\n\nThe parser emits JSON facts.\n", encoding="utf-8"
        )
        initialize(self.root, Config(harness="claude", model=MODEL))
        binary = self.base / "bin"
        binary.mkdir()
        self.claude = binary / "claude"
        self.claude.write_text(f"#!{sys.executable}\n{FAKE_CLAUDE}", encoding="utf-8")
        self.claude.chmod(0o755)
        self.mode_file = binary / "mode"

    def make_binding(self, endpoint: str):
        policy_path = self.base / "policy.json"
        policy_path.write_text(json.dumps({"version": 1, "records": [{
            "model": MODEL, "provider": "local", "endpoint": endpoint,
            "transport": "local-http", "project": str(self.root),
        }]}), encoding="utf-8")
        policy = load_standing_policy(policy_path)
        return prepare_binding(policy, RequestedBinding(
            model=MODEL, provider="local", endpoint=endpoint,
            transport="local-http", project=str(self.root),
        ))

    def run_branch(self, binding, mode: str):
        self.mode_file.write_text(mode, encoding="utf-8")
        (self.mode_file.parent / "claude").write_text(
            f"#!{sys.executable}\n{FAKE_CLAUDE}", encoding="utf-8"
        )
        environment = {
            "PATH": str(self.mode_file.parent) + os.pathsep + os.environ.get("PATH", ""),
            "HOME": str(self.base / "home"),
        }
        plan = curation.curation_plan(self.root, "initial", Config(harness="claude", model=MODEL))
        from dataclasses import replace
        plan = replace(plan, argv=[str(self.claude), *plan.argv[1:]])
        out = io.StringIO()
        with patch.dict(os.environ, environment), contextlib.redirect_stdout(out):
            code = curation.run_curation(plan, confirmed=True, claude_binding=binding)
        return code, out.getvalue()

    def test_success_and_failure_paths(self) -> None:
        from test_claude_dispatch import FakeUpstream

        with FakeUpstream() as upstream:
            binding = self.make_binding(upstream.endpoint)
            code, out = self.run_branch(binding, "comply")
            self.assertEqual(code, 0, out)
            self.assertIn("Upstream reported model", out)
            self.assertNotIn(".projectbrain.lock", "".join(p.name for p in self.root.iterdir()))
            self.assertEqual(list(self.root.glob(".projectbrain-curation-*")), [])
            history = run_history.read_run_history(self.root)
            self.assertEqual(history.outcome_counts["success"], 1)
            code, out = self.run_branch(binding, "exit-fail")
            self.assertNotEqual(code, 0, out)
            history = run_history.read_run_history(self.root)
            self.assertEqual(history.outcome_counts["failure"], 1)
            self.assertNotIn("synthetic prompt", out)


if __name__ == "__main__":
    unittest.main()

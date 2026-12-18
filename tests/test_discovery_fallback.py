"""PB-006 fallback contract: discovery stays deterministic and manual.

The synthetic isolation prototype in `tests/isolated_assessment.py` is not
integrated because it does not prove race-safe snapshots or production harness
boundaries. These tests cover the shipped unavailable/manual path only.
"""

from __future__ import annotations

import contextlib
import io
import json
import shutil
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

from test_projectbrain import ProjectCase

import projectbrain
from projectbrain.cli import main
from projectbrain.curation import curation_plan, run_curation
from projectbrain.repository import Config


class DiscoveryFallbackTests(ProjectCase):
    def test_discover_reports_unavailable_manual_state_without_model_action(self) -> None:
        self.write("README.md", "# Readme\n")
        self.write("docs/guide.md", "# Guide\n")
        self.init()
        code, output = self.cli("discover")
        self.assertEqual(code, 0, output)
        payload = json.loads(output)
        self.assertEqual(payload["assessment"], "candidate-documents")
        self.assertEqual(payload["model_assessment"], "unavailable")
        self.assertIn("verified", payload["model_assessment_reason"])
        self.assertIn("manual review", payload["model_assessment_reason"])
        self.assertIn("manual review", payload["manual_review"])
        self.assertIn("unavailable", payload["manual_review"])
        self.assertEqual(
            [document["path"] for document in payload["documents"]],
            ["README.md", "docs/guide.md"],
        )
        for option in ("--run", "--assess", "--model", "--harness", "--yes"):
            with self.subTest(option=option), \
                    contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                main(["--root", str(self.root), "discover", option])

    def test_discovery_and_preview_never_invoke_a_harness(self) -> None:
        self.write("README.md", "# Readme\n")
        self.write("docs/guide.md", "# Guide\n")
        self.init()
        launched: list[list[str]] = []
        forbidden = {"opencode", "hermes", "bwrap"}
        real_run = subprocess.run
        real_popen = subprocess.Popen

        def guard_run(argv, *args, **kwargs):
            if argv and Path(str(argv[0])).name in forbidden:
                launched.append(list(map(str, argv)))
                raise AssertionError(f"harness invoked: {argv}")
            return real_run(argv, *args, **kwargs)

        def guard_popen(argv, *args, **kwargs):
            if argv and Path(str(argv[0])).name in forbidden:
                launched.append(list(map(str, argv)))
                raise AssertionError(f"harness invoked: {argv}")
            return real_popen(argv, *args, **kwargs)

        with patch("subprocess.run", guard_run), patch("subprocess.Popen", guard_popen):
            code, output = self.cli("discover")
            self.assertEqual(code, 0, output)
            plan = curation_plan(self.root, "initial", Config())
            self.assertFalse(plan.no_work)
            code, output = self.cli("curate", "initial", "--yes")
            self.assertEqual(code, 0, output)
            self.assertIn("Preview only", output)
        self.assertEqual(launched, [])

    def test_model_output_cannot_widen_candidates_or_grant_path_authority(self) -> None:
        self.write("README.md", "# Readme\n")
        self.write("docs/guide.md", "# Guide\n")
        self.write("docs/code.py", "pass\n")
        self.write("notes/one.md", "# One\n")
        self.write("notes/impl.py", "pass\n")
        self.write("notes/helper.py", "pass\n")
        self.write("src/main.py", "pass\n")
        self.write(".env", "SECRET-SENTINEL\n")
        self.write(".projectbrain-private/inbox/raw.md", "RAW-SENTINEL\n")
        self.write("assessments.json", json.dumps({
            "status": "ok",
            "assessments": [
                {"path": "README.md", "note": "MODEL-SENTINEL"},
                {"path": "docs/code.py", "note": "MODEL-SENTINEL"},
                {"path": "notes/one.md", "note": "MODEL-SENTINEL"},
                {"path": "notes/impl.py", "note": "MODEL-SENTINEL"},
                {"path": "src/main.py", "note": "MODEL-SENTINEL"},
                {"path": "AGENTS.md", "note": "MODEL-SENTINEL"},
                {"path": "knowledge/private.md", "note": "MODEL-SENTINEL"},
                {"path": ".env", "note": "MODEL-SENTINEL"},
                {"path": "../outside.md", "note": "MODEL-SENTINEL"},
            ],
        }))
        (self.root / "AGENTS.md").symlink_to(".projectbrain-private/inbox/raw.md")
        self.init()
        code, output = self.cli("discover")
        self.assertEqual(code, 0, output)
        payload = json.loads(output)
        self.assertEqual(
            [document["path"] for document in payload["documents"]],
            ["README.md", "docs/guide.md"],
        )
        self.assertNotIn("docs", [document["path"] for document in payload["documents"]])
        self.assertNotIn("notes", [candidate["path"] for candidate in payload["candidates"]])
        self.assertNotIn("src", [candidate["path"] for candidate in payload["candidates"]])
        self.assertEqual(
            next(c for c in payload["candidates"] if c["path"] == "AGENTS.md")["state"],
            "blocked",
        )
        self.assertIn("AGENTS.md", payload["unassessed"])
        for sentinel in ("MODEL-SENTINEL", "RAW-SENTINEL", "SECRET-SENTINEL"):
            self.assertNotIn(sentinel, output)
        # Private storage blocks every model-backed curation run, so it is
        # removed here to keep the plan-level exclusions under test.
        shutil.rmtree(self.root / ".projectbrain-private")
        plan = curation_plan(self.root, "initial", Config())
        self.assertEqual(plan.inputs, ["README.md", "docs/guide.md"])
        self.assertIn("unassessed", plan.review)
        self.assertIn("manual review", plan.review)
        for path in ("docs/code.py", "notes/one.md", "notes/impl.py", "src/main.py",
                     "AGENTS.md", "knowledge/private.md", ".env", "../outside.md"):
            self.assertNotIn(path, plan.inputs)
            self.assertNotIn(path, plan.prompt)
        self.assertNotIn("MODEL-SENTINEL", plan.prompt)
        self.assertNotIn("MODEL-SENTINEL", plan.review)

    def test_unavailable_assessment_keeps_manual_fallback_without_launch_or_widening(self) -> None:
        self.write("src/main.py", "pass\n")
        self.init()
        code, output = self.cli("discover")
        self.assertEqual(code, 0, output)
        payload = json.loads(output)
        self.assertEqual(payload["assessment"], "unassessed")
        self.assertEqual(payload["model_assessment"], "unavailable")
        self.assertIn("manual review", payload["manual_review"])
        self.assertEqual(payload["documents"], [])
        self.assertEqual(payload["candidates"], [])
        plan = curation_plan(self.root, "initial", Config())
        self.assertTrue(plan.no_work)
        self.assertEqual(plan.inputs, [])
        self.assertIn("unassessed", plan.review)
        self.assertIn("manual review", plan.review)
        self.assertIn("no harness launched", plan.message)
        stream = io.StringIO()
        with patch("projectbrain.curation.subprocess.run") as run, \
                contextlib.redirect_stdout(stream):
            self.assertEqual(run_curation(plan, confirmed=True), 0)
            run.assert_not_called()
        self.assertIn("no harness launched", stream.getvalue())

    def test_product_package_does_not_integrate_the_unverified_prototype(self) -> None:
        package = Path(projectbrain.__file__).parent
        for path in package.rglob("*.py"):
            source = path.read_text(encoding="utf-8")
            with self.subTest(path=path.name):
                self.assertNotIn("isolated_assessment", source)
                self.assertNotIn("bwrap", source)
                self.assertNotIn("bubblewrap", source)


if __name__ == "__main__":
    unittest.main()

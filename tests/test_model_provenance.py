"""Model provenance and route capability for the shipped curation routes.

Project Brain reaches a model through two routes:

* the native harness route: the installed OpenCode `/curate` command, its
  primary and curator agents, and the Hermes `/project-brain` skill run inside
  the harness and use its active model. Project Brain neither pins that model
  nor reads it, and the shipped native assets say so.
* the CLI route: `pb curate` resolves one Project Brain selection, pins it in
  the harness argument list, and reports the layer it came from.

No background worker route is shipped. There is no worker adapter to exercise
and no harness version gate to test, so this module covers the two shipped
routes and proves the manual fallback that replaces an unavailable worker:
pending work stays pending, and `pb curate inbox` remains the explicit route.

Everything here is offline. No real OpenCode or Hermes process, model,
credential, or profile is used, and no harness is launched by a preview.
"""

from __future__ import annotations

import contextlib
import io
import os
import re
import shutil
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

from test_projectbrain import ProjectCase

import projectbrain
from projectbrain.cli import main
from projectbrain.curation import pending_inbox
from projectbrain.global_config import global_config_path
from projectbrain.repository import Config, capture

ASSETS = Path(projectbrain.__file__).parent / "assets"
NATIVE_COMMAND = ASSETS / "opencode" / "commands" / "curate.md"
NATIVE_PRIMARY = ASSETS / "opencode" / "agents" / "project-brain.md"
NATIVE_AGENT = ASSETS / "opencode" / "agents" / "project-brain-curator.md"
NATIVE_AGENTS = (NATIVE_PRIMARY, NATIVE_AGENT)
SHARED_SKILL = ASSETS / "skills" / "project-brain" / "SKILL.md"
NATIVE_ASSETS = (NATIVE_COMMAND, *NATIVE_AGENTS, SHARED_SKILL)

RESEARCH = Path(__file__).resolve().parents[1] / "docs" / "research.md"
CONFIGURATION = Path(__file__).resolve().parents[1] / "docs" / "configuration.md"

# Process primitives that would make a background worker possible. Two
# read-only bounded diagnostics -- the `opencode models` listing in
# `model_catalog.py` and local Git diagnostics in `knowledge_status.py` -- each
# start exactly one short-lived child in its own process group so the group can
# be killed on timeout. No other file, including `receipt_proposal_runner.py`,
# may use `start_new_session`.
START_NEW_SESSION_ALLOWANCES = {
    "model_catalog.py": 1,
    "knowledge_status.py": 1,
    "claude_dispatch.py": 1,
}
BACKGROUND_PRIMITIVES = (
    "threading.Thread",
    "multiprocessing",
    "asyncio",
    "os.fork",
    "os.posix_spawn",
    "nohup",
    "systemd-run",
    "crontab",
    "start_new_session",
)


def normalized(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().lower()


class TextAssertions(unittest.TestCase):
    def assertContains(self, text: str, needle: str) -> None:
        """Assert a substring without printing the whole document on failure."""
        self.assertTrue(needle in text, f"missing text: {needle}")


class NativeRouteModelTests(ProjectCase):
    """The native route inherits the active harness model."""

    def test_native_assets_inherit_the_active_model_and_pin_none(self) -> None:
        command = normalized(NATIVE_COMMAND.read_text(encoding="utf-8"))
        skill = normalized(SHARED_SKILL.read_text(encoding="utf-8"))
        self.assertIn("uses the active opencode model", command)
        self.assertIn(
            "does not apply `.projectbrain.toml` cli model/provider settings", command)
        for path in NATIVE_AGENTS:
            agent = normalized(path.read_text(encoding="utf-8"))
            with self.subTest(agent=path.name):
                self.assertIn("use the active native model", agent)
                self.assertIn(
                    "toml model/provider settings apply to `pb curate` cli launches, "
                    "not this native invocation", agent)
        self.assertIn(
            "uses the active harness model, not the cli's toml model settings", skill)
        for path in NATIVE_ASSETS:
            text = path.read_text(encoding="utf-8")
            with self.subTest(path=path.name):
                self.assertNotIn("--model", text)

    def test_native_route_report_discloses_unknown_model_details(self) -> None:
        command = normalized(NATIVE_COMMAND.read_text(encoding="utf-8"))
        self.assertIn(
            "inspect and report the active model/provider/endpoint if exposed "
            "before execution", command)
        self.assertIn("if unknown, report that uncertainty", command)
        for path in NATIVE_AGENTS:
            agent = normalized(path.read_text(encoding="utf-8"))
            with self.subTest(agent=path.name):
                self.assertIn(
                    "inspect/report model details if exposed; otherwise disclose uncertainty",
                    agent)
                self.assertIn("do not select an endpoint", agent)

    def test_native_route_never_adopts_the_project_brain_selection(self) -> None:
        self.write("README.md", "# Readme\n")
        self.init(Config(harness="opencode", model="acme/alpha"))
        code, output = self.cli("curate", "initial")
        self.assertEqual(code, 0, output)
        self.assertIn("model=acme/alpha (project)", output)
        for path in NATIVE_ASSETS:
            text = path.read_text(encoding="utf-8")
            with self.subTest(path=path.name):
                self.assertNotIn("acme/alpha", text)

    def test_cli_does_not_read_or_write_native_harness_configuration(self) -> None:
        self.write("README.md", "# Readme\n")
        native = self.base / "xdg" / "opencode"
        native.mkdir(parents=True, exist_ok=True)
        config = native / "opencode.json"
        config.write_text('{"model": "native/model"}\n', encoding="utf-8")
        before = config.read_bytes()
        self.init()
        code, output = self.cli("curate", "initial")
        self.assertEqual(code, 0, output)
        self.assertIn("model=inherited (default)", output)
        self.assertNotIn("native/model", output)
        self.assertEqual(config.read_bytes(), before)
        self.assertEqual(sorted(item.name for item in native.iterdir()), ["opencode.json"])
        self.assertFalse(global_config_path().exists())


class CliRouteModelProvenanceTests(ProjectCase):
    """The CLI route pins one selection and reports where it came from."""

    def test_cli_route_reports_the_pinned_model_and_its_source_layer(self) -> None:
        self.write("README.md", "# Readme\n")
        self.init()
        code, output = self.cli("curate", "initial", "--model", "acme/alpha")
        self.assertEqual(code, 0, output)
        self.assertIn("model=acme/alpha (cli)", output)
        self.assertNotIn("--model acme/alpha", output)
        code, output = self.cli("curate", "initial", "--model", "acme/alpha", "--show-prompt")
        self.assertEqual(code, 0, output)
        self.assertIn("--model acme/alpha", output)

    def test_project_layer_is_reported_as_the_source(self) -> None:
        self.write("README.md", "# Readme\n")
        self.init(Config(harness="opencode", model="project/model"))
        code, output = self.cli("curate", "initial")
        self.assertEqual(code, 0, output)
        self.assertIn("model=project/model (project)", output)
        self.assertNotIn("--model project/model", output)
        code, output = self.cli("curate", "initial", "--show-prompt")
        self.assertEqual(code, 0, output)
        self.assertIn("--model project/model", output)

    def test_user_layer_is_reported_as_the_source(self) -> None:
        self.write("README.md", "# Readme\n")
        self.init()
        path = global_config_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            'version = 1\nharness = "opencode"\nmodel = "user/model"\n',
            encoding="utf-8",
        )
        code, output = self.cli("curate", "initial")
        self.assertEqual(code, 0, output)
        self.assertIn("model=user/model (user)", output)
        self.assertNotIn("--model user/model", output)
        code, output = self.cli("curate", "initial", "--show-prompt")
        self.assertEqual(code, 0, output)
        self.assertIn("--model user/model", output)

    def test_cli_layer_beats_the_project_layer(self) -> None:
        self.write("README.md", "# Readme\n")
        self.init(Config(harness="opencode", model="project/model"))
        code, output = self.cli("curate", "initial", "--model", "cli/model")
        self.assertEqual(code, 0, output)
        self.assertIn("model=cli/model (cli)", output)
        self.assertNotIn("project/model", output)

    def test_unselected_model_is_reported_as_inherited_from_the_harness(self) -> None:
        self.write("README.md", "# Readme\n")
        self.init()
        code, output = self.cli("curate", "initial")
        self.assertEqual(code, 0, output)
        self.assertIn("model=inherited (default)", output)
        self.assertIn(
            "Warning: model inherited from harness; provider, cost and endpoint "
            "are unknown to Project Brain.", output)
        preview = next(line for line in output.splitlines() if line.startswith("Preview:"))
        self.assertNotIn("--model", preview)

    def test_hermes_route_reports_inheritance_the_same_way(self) -> None:
        self.write("README.md", "# Readme\n")
        self.init()
        code, output = self.cli("curate", "initial", "--harness", "hermes")
        self.assertEqual(code, 0, output)
        self.assertIn("harness=hermes (cli)", output)
        self.assertIn("model=inherited (default)", output)
        self.assertIn(
            "Warning: model inherited from harness; provider, cost and endpoint "
            "are unknown to Project Brain.", output)

    def test_the_two_routes_do_not_claim_model_parity(self) -> None:
        self.write("README.md", "# Readme\n")
        self.init()
        code, inherited = self.cli("curate", "initial")
        self.assertEqual(code, 0, inherited)
        code, pinned = self.cli("curate", "initial", "--model", "acme/alpha")
        self.assertEqual(code, 0, pinned)
        self.assertIn("model=inherited (default)", inherited)
        self.assertNotIn("acme/alpha", inherited)
        self.assertIn("model=acme/alpha (cli)", pinned)
        self.assertNotIn("model=inherited", pinned)
        self.assertNotIn("model inherited from harness", pinned)


class UnsupportedRouteFallbackTests(ProjectCase):
    """No background worker is shipped, so the manual fallback is the route."""

    def test_no_background_worker_route_is_shipped(self) -> None:
        stream = io.StringIO()
        with contextlib.redirect_stdout(stream), self.assertRaises(SystemExit):
            main(["--help"])
        help_text = stream.getvalue()
        for command in ("install", "init", "configure", "curate", "journal",
                        "discover", "status", "lint", "capture"):
            self.assertIn(command, help_text)
        self.assertNotIn("worker", help_text)
        with contextlib.redirect_stderr(io.StringIO()), \
                contextlib.redirect_stdout(io.StringIO()), \
                self.assertRaises(SystemExit) as raised:
            main(["--root", str(self.root), "worker"])
        self.assertEqual(raised.exception.code, 2)
        package = Path(projectbrain.__file__).parent
        for path in package.rglob("*.py"):
            relative = path.relative_to(package).as_posix()
            source = path.read_text(encoding="utf-8")
            for primitive in BACKGROUND_PRIMITIVES:
                if primitive == "start_new_session":
                    with self.subTest(path=relative, primitive=primitive):
                        self.assertEqual(
                            source.count(primitive),
                            START_NEW_SESSION_ALLOWANCES.get(relative, 0),
                        )
                    continue
                with self.subTest(path=relative, primitive=primitive):
                    self.assertNotIn(primitive, source)

    def test_start_new_session_allowance_is_exactly_one_per_diagnostic(self) -> None:
        self.assertEqual(
            START_NEW_SESSION_ALLOWANCES,
            {"model_catalog.py": 1, "knowledge_status.py": 1, "claude_dispatch.py": 1},
        )
        self.assertNotIn("receipt_proposal_runner.py", START_NEW_SESSION_ALLOWANCES)
        package = Path(projectbrain.__file__).parent
        for relative, allowed in START_NEW_SESSION_ALLOWANCES.items():
            source = (package / relative).read_text(encoding="utf-8")
            self.assertEqual(source.count("start_new_session"), allowed, relative)

    def test_preview_starts_no_process_and_keeps_pending_work(self) -> None:
        self.init()
        path = capture(self.root, "Approved summary", [])
        relative = path.relative_to(self.root).as_posix()
        self.assertEqual(pending_inbox(self.root, Config()), [relative])
        launched: list[list[str]] = []
        real_run = subprocess.run
        real_popen = subprocess.Popen

        def guard_run(argv, *args, **kwargs):
            if argv and Path(str(argv[0])).name in {"opencode", "hermes"}:
                launched.append(list(map(str, argv)))
                raise AssertionError(f"harness invoked: {argv}")
            return real_run(argv, *args, **kwargs)

        def guard_popen(argv, *args, **kwargs):
            if argv and Path(str(argv[0])).name in {"opencode", "hermes"}:
                launched.append(list(map(str, argv)))
                raise AssertionError(f"harness invoked: {argv}")
            return real_popen(argv, *args, **kwargs)

        with patch("subprocess.run", guard_run), patch("subprocess.Popen", guard_popen):
            code, output = self.cli("curate", "inbox")
        self.assertEqual(code, 0, output)
        self.assertEqual(launched, [])
        self.assertIn("Preview only", output)
        self.assertIn("Preview:", output)
        self.assertEqual(pending_inbox(self.root, Config()), [relative])
        self.assertFalse((self.root / ".projectbrain.lock").exists())
        self.assertEqual(list(self.root.glob(".projectbrain-curation-*")), [])

    def test_unsupported_harness_reports_the_failure_and_keeps_pending_work(self) -> None:
        self.init()
        path = capture(self.root, "Approved summary", [])
        relative = path.relative_to(self.root).as_posix()
        git = shutil.which("git")
        self.assertIsNotNone(git)
        harness_less = self.base / "harness-less-path"
        harness_less.mkdir()
        os.symlink(git, harness_less / "git")
        with patch.dict(os.environ, {"PATH": str(harness_less)}):
            code, output = self.cli("curate", "inbox", "--run", "--yes")
        self.assertEqual(code, 1, output)
        self.assertIn("Harness launch failed", output)
        self.assertIn("Curation failed or post-run lint failed", output)
        self.assertEqual(pending_inbox(self.root, Config()), [relative])
        self.assertIn("status: pending", path.read_text(encoding="utf-8"))
        self.assertFalse((self.root / ".projectbrain.lock").exists())
        self.assertEqual(list(self.root.glob(".projectbrain-curation-*")), [])


class RouteDocumentationTests(TextAssertions, ProjectCase):
    """The shipped documentation states the same limits the tests prove."""

    def test_documentation_states_the_unavailable_route_and_the_manual_fallback(self) -> None:
        research = normalized(RESEARCH.read_text(encoding="utf-8"))
        self.assertContains(research, "no worker adapter exists")
        self.assertContains(research, "pb curate inbox")
        self.assertContains(research, "manual fallback")
        configuration = normalized(CONFIGURATION.read_text(encoding="utf-8"))
        self.assertContains(configuration, "model provenance by route")
        self.assertContains(configuration, "active harness model")
        self.assertContains(configuration, "no background curator worker")
        self.assertContains(configuration, "pb curate inbox")
        self.assertContains(
            configuration,
            "provider, cost and endpoint are unknown to project brain")

if __name__ == "__main__":
    unittest.main()

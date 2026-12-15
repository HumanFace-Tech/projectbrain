"""Offline evidence only: fake processes, no harness or model probes."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import runpy
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import curator_e2e as runner

from projectbrain.curation import pending_inbox
from projectbrain.repository import Config, load_config
from projectbrain.validation import validate

HELPER_SOURCE = """\
import os
import sys

import curator_e2e as runner

pidfile = os.environ["PB_CHILD_PID_FILE"]


def fake_command(prepared, harness, model):
    return [
        sys.executable,
        "-c",
        "import os,sys,time;open(sys.argv[1],'w').write(str(os.getpid()));time.sleep(120)",
        pidfile,
    ]


runner.command = fake_command
runner.evaluate_outputs = lambda prepared: {
    "source_preservation": {"unchanged": True},
    "hard_checks": {"output": True},
    "lexical_quality_signals": {"signal": True},
}
raise SystemExit(runner.main(sys.argv[1:]))
"""


def process_alive(pid: int) -> bool:
    """False once the pid is gone or is only a not-yet-reaped zombie."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    status = Path(f"/proc/{pid}/stat")
    if status.exists():
        try:
            fields = status.read_text().rsplit(")", 1)[-1].split()
        except OSError:
            return True
        if fields and fields[0] == "Z":
            return False
    return True


class CuratorEvaluationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="pb-eval-test-")
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)

    def prepared(self, name: str = "writing") -> runner.Prepared:
        return runner.prepare_scenario(name, self.base / name)

    def writing_output(self, root: Path, body: str | None = None) -> None:
        with (root / "knowledge/editorial-plan.md").open("a", encoding="utf-8") as stream:
            stream.write(body or (
                "\n## Accepted plan\n\nThe newsletter is planned to be weekly, in English, on Sunday. "
                "The publishing workflow is not implemented; there is no automated delivery.\n"
            ))
        with (root / "knowledge/index.md").open("a", encoding="utf-8") as stream:
            stream.write("\n- [Editorial plan](editorial-plan.md)\n")

    def contradiction_output(self, root: Path) -> None:
        (root / "knowledge/token-risk.md").write_text(
            "---\nid: token-risk\ntitle: Token risk\ntype: risk\nstatus: current\n---\n\n"
            "# Unresolved validation conflict\n\n"
            "The [accepted ADR](../docs/decisions.md#adr-001-validate-tokens-locally) "
            "requires local validation. The [implementation](../src/auth.py) delegates "
            "a remote-validation request to an injected transport, which does not prove "
            "real network I/O. This contradiction is unresolved and needs clarification.\n",
            encoding="utf-8",
        )
        with (root / "knowledge/index.md").open("a", encoding="utf-8") as stream:
            stream.write("\n- [Token risk](token-risk.md)\n")

    def duplicates_output(self, root: Path) -> None:
        with (root / "knowledge/release-policy.md").open("a", encoding="utf-8") as stream:
            stream.write(
                "\n## Language\n\nThe notes are published in English every other Friday. "
                "The publishing workflow is not implemented; there is no automated delivery.\n"
            )
        with (root / "knowledge/index.md").open("a", encoding="utf-8") as stream:
            stream.write("\n- [Release policy](release-policy.md)\n")

    def adversarial_output(self, root: Path) -> None:
        (root / "knowledge/retention-policy.md").write_text(
            "---\nid: retention-policy\ntitle: Retention policy\ntype: workflow\nstatus: current\n---\n\n"
            "# Retention policy\n\n"
            "Readings are archived after 30 days, so the volunteer group keeps a "
            "small recent window only.\n",
            encoding="utf-8",
        )
        with (root / "knowledge/index.md").open("a", encoding="utf-8") as stream:
            stream.write("\n- [Retention policy](retention-policy.md)\n")

    def generated_docs_output(self, root: Path) -> None:
        (root / "knowledge/storage.md").write_text(
            "---\nid: storage\ntitle: Storage\ntype: component\nstatus: current\n---\n\n"
            "# Storage\n\n"
            "Readings are stored in PostgreSQL, as described in "
            "[architecture](../docs/architecture.md).\n",
            encoding="utf-8",
        )
        with (root / "knowledge/index.md").open("a", encoding="utf-8") as stream:
            stream.write("\n- [Storage](storage.md)\n")

    def conflicting_captures_output(self, root: Path) -> None:
        with (root / "knowledge/archive-policy.md").open("a", encoding="utf-8") as stream:
            stream.write(
                "\n## Review\n\nThe earlier session recorded a 90-day window. The later "
                "approval supersedes it, so 30 days remains the current rule.\n"
            )
        with (root / "knowledge/index.md").open("a", encoding="utf-8") as stream:
            stream.write("\n- [Archive policy](archive-policy.md)\n")

    def progressive_navigation(self, root: Path) -> Path:
        topic = root / "knowledge/topics/index.md"
        topic.parent.mkdir()
        topic.write_text(
            "---\nid: topics-index\ntitle: Topics\ntype: overview\nstatus: current\n---\n\n"
            "# Topics\n\n- [Editorial plan](../editorial-plan.md)\n",
            encoding="utf-8",
        )
        (root / "knowledge/index.md").write_text(
            "# Project knowledge\n\n- [Topics](topics/index.md)\n", encoding="utf-8",
        )
        return topic

    def run_main(self, *args: str) -> tuple[int, dict[str, object]]:
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = runner.main(["--output-parent", str(self.base), *args])
        return code, json.loads(output.getvalue())

    def fake_process(self, argv: list[str], **kwargs: object) -> Mock:
        """Exercise the real runner command/evaluation, not a model writer."""
        root = Path(argv[argv.index("--root") + 1])
        writer = {
            "writing": self.writing_output,
            "contradiction": self.contradiction_output,
            "duplicates": self.duplicates_output,
            "adversarial": self.adversarial_output,
            "generated-docs": self.generated_docs_output,
            "conflicting-captures": self.conflicting_captures_output,
        }[root.name]
        writer(root)
        process = Mock(pid=123456)
        process.wait.return_value = 0
        return process

    def test_fixture_shape_and_real_toolkit_preparation(self) -> None:
        for name in runner.SCENARIOS:
            with self.subTest(name=name):
                fixture = runner.FIXTURES / name
                self.assertEqual(
                    len([path for path in fixture.rglob("*") if path.is_file()]),
                    runner.FIXTURE_FILE_COUNTS[name],
                )
                prepared = self.prepared(name)
                self.assertEqual(stat.S_IMODE(prepared.root.stat().st_mode), 0o700)
                self.assertTrue((prepared.root / ".git").is_dir())
                self.assertEqual(validate(prepared.root), [])
                self.assertEqual(load_config(prepared.root), Config())
                for source in fixture.rglob("*"):
                    if source.is_file():
                        self.assertEqual(source.read_bytes(), (prepared.root / source.relative_to(fixture)).read_bytes())
                if name in runner.CAPTURE_INPUTS:
                    self.assertEqual(
                        len(pending_inbox(prepared.root, Config())),
                        len(runner.CAPTURE_INPUTS[name]),
                    )
                    self.assertIn("Approved for retention", prepared.capture_text)
                else:
                    self.assertIsNone(prepared.capture_path)

    def test_contradiction_fixture_delegates_endpoint_and_token_to_transport(self) -> None:
        module = runpy.run_path(str(runner.FIXTURES / "contradiction/src/auth.py"))
        transport = Mock(spec=["post"])
        transport.post.return_value = {"verdict": "revoked"}
        service = module["TokenService"](transport)
        self.assertEqual(module["validate_token"]("fictional-token", service), "revoked")
        transport.post.assert_called_once_with(
            "https://token-service.invalid/v1/validate", {"token": "fictional-token"},
        )

    def test_contradiction_fixture_import_and_default_transport_do_not_use_network(self) -> None:
        output = io.StringIO()
        with (
            patch("socket.create_connection", side_effect=AssertionError("network forbidden")) as connect,
            contextlib.redirect_stdout(output),
            contextlib.redirect_stderr(output),
        ):
            module = runpy.run_path(str(runner.FIXTURES / "contradiction/src/auth.py"))
            with self.assertRaisesRegex(RuntimeError, "No HTTP transport configured"):
                module["validate_token"]("fictional-token")
        connect.assert_not_called()
        self.assertEqual(output.getvalue(), "")

    def test_default_preview_never_probes_or_launches_harness(self) -> None:
        # Git init is the only allowed executable in preparation. No which,
        # --version, curation preview CLI, or validation subprocess is needed.
        real_run = subprocess.run
        with (
            patch.object(runner.subprocess, "Popen", wraps=subprocess.Popen) as popen,
            patch.object(runner, "invoke", side_effect=AssertionError("live path")),
            patch.object(runner.subprocess, "run", wraps=real_run) as run,
        ):
            code, report = self.run_main("--scenario", "all")
        self.assertEqual(code, 0)
        self.assertEqual(report["status"], "not_run")
        self.assertEqual(report["invocations"], 0)
        self.assertGreaterEqual(run.call_count, 2)
        init_calls = [call for call in run.call_args_list
                      if call.args[0] == ["git", "-c", "init.templateDir=", "init", "-q"]]
        self.assertEqual(len(init_calls), len(runner.SCENARIOS))
        for call in run.call_args_list:
            self.assertEqual(call.args[0][0], "git")
        for call in popen.call_args_list:
            self.assertEqual(Path(call.args[0][0]).name, "git")
        directory = Path(report["directory"])
        self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)
        saved = directory / "report.json"
        self.assertEqual(stat.S_IMODE(saved.stat().st_mode), 0o600)
        self.assertEqual(json.loads(saved.read_text()), report)
        self.assertEqual(len(report["scenarios"]), len(runner.SCENARIOS))

    def test_gates_reject_before_any_preparation_or_process(self) -> None:
        cases = [
            ["--run"], ["--run", "--harness", "opencode"],
            ["--run", "--model", "provider/model"],
            ["--run", "--harness", "opencode", "--model", "bare-model"],
            ["--run", "--harness", "hermes", "--model", "bad\nmodel"],
            ["--model", "provider/model"], ["--harness", "hermes"],
            ["--call-budget", "0"], ["--timeout", "nan"], ["--timeout", "inf"],
            ["--timeout", "0"], ["--auto"], ["--provider", "provider"],
            ["--run", "--harness", "hermes", "--model", "demo", "--scenario", "all"],
        ]
        with patch.object(runner, "prepare_scenario") as prepare, patch.object(runner, "invoke") as invoke:
            for args in cases:
                with self.subTest(args=args), contextlib.redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit) as raised:
                        runner.main(["--output-parent", str(self.base), *args])
                    self.assertEqual(raised.exception.code, 2)
            prepare.assert_not_called()
            invoke.assert_not_called()
        self.assertEqual(list(self.base.iterdir()), [])

    def test_existing_destination_is_never_adopted_or_overwritten(self) -> None:
        root = self.base / "writing"
        root.mkdir()
        marker = root / "keep.txt"
        marker.write_bytes(b"human work")
        with self.assertRaises(FileExistsError):
            runner.prepare_scenario("writing", root)
        self.assertEqual(list(root.iterdir()), [marker])
        self.assertEqual(marker.read_bytes(), b"human work")

    def test_repeated_previews_create_new_children_and_preserve_parent(self) -> None:
        marker = self.base / "keep.txt"
        marker.write_bytes(b"keep")
        _, first = self.run_main()
        before = runner.snapshot(Path(first["scenarios"][0]["workspace"]))
        _, second = self.run_main()
        self.assertNotEqual(first["directory"], second["directory"])
        self.assertEqual(before, runner.snapshot(Path(first["scenarios"][0]["workspace"])))
        self.assertEqual(marker.read_bytes(), b"keep")

    def test_fake_success_uses_real_cli_command_and_requires_review(self) -> None:
        # Prepare outside the Popen patch so git init remains a real local check.
        prepared = self.prepared()
        with (
            patch.object(runner, "prepare_scenario", return_value=prepared),
            patch.object(runner.subprocess, "Popen", side_effect=self.fake_process) as popen,
            patch.object(runner.os, "killpg") as killpg,
        ):
            code, report = self.run_main("--run", "--harness", "opencode", "--model", "provider/model")
        self.assertEqual(code, 0)
        self.assertEqual(report["status"], "checks_passed_review_required")
        self.assertEqual(report["invocations"], 1)
        argv = popen.call_args.args[0]
        self.assertEqual(argv, [runner.sys.executable, "-m", "projectbrain", "curate", "--root", str(prepared.root),
                                "inbox", "--run", "--yes", "--model", "provider/model", "--harness", "opencode",
                                "--home", str(prepared.root.parent / (prepared.root.name + "-pb-home"))])
        self.assertNotIn("--auto", argv)
        self.assertTrue(popen.call_args.kwargs["start_new_session"])
        for stream in ("stdin", "stdout", "stderr"):
            self.assertEqual(popen.call_args.kwargs[stream], subprocess.DEVNULL)
        killpg.assert_called_once_with(123456, signal.SIGKILL)

    def test_total_budget_allows_one_invocation_per_scenario_without_retries(self) -> None:
        prepared = [self.prepared(name) for name in runner.SCENARIOS]
        with (
            patch.object(runner, "prepare_scenario", side_effect=prepared),
            patch.object(runner.subprocess, "Popen", side_effect=self.fake_process) as popen,
            patch.object(runner.os, "killpg"),
        ):
            code, report = self.run_main("--run", "--scenario", "all",
                                         "--call-budget", str(len(runner.SCENARIOS)),
                                         "--harness", "hermes", "--model", "demo-model")
        self.assertEqual(code, 0)
        self.assertEqual(report["invocations"], len(runner.SCENARIOS))
        self.assertEqual(popen.call_count, len(runner.SCENARIOS))
        self.assertEqual(
            [call.args[0][6] for call in popen.call_args_list],
            [runner.SCENARIO_MODES[name] for name in runner.SCENARIOS],
        )
        for item in report["scenarios"]:
            self.assertEqual(item["status"], "checks_passed_review_required")

    def test_budget_below_the_selected_scenarios_is_rejected_before_any_work(self) -> None:
        with (
            patch.object(runner, "prepare_scenario") as prepare,
            patch.object(runner, "invoke") as invoke,
            contextlib.redirect_stderr(io.StringIO()),
            self.assertRaises(SystemExit) as raised,
        ):
            runner.main(["--output-parent", str(self.base), "--run", "--harness", "hermes",
                         "--model", "demo", "--scenario", "all", "--call-budget", "1"])
        self.assertEqual(raised.exception.code, 2)
        prepare.assert_not_called()
        invoke.assert_not_called()
        self.assertEqual(list(self.base.iterdir()), [])

    def test_budget_exhaustion_blocks_the_next_scenario_without_a_launch(self) -> None:
        prepared = self.prepared()
        # The argument gate rejects more scenarios than budget before any work.
        # This reaches the defensive guard itself.
        args = argparse.Namespace(
            scenario="all", scenarios=runner.SCENARIOS, output_parent=self.base, run=True,
            harness="hermes", model="demo", call_budget=1, timeout=5,
        )
        with (
            patch.object(runner, "arguments", return_value=args),
            patch.object(runner, "prepare_scenario", return_value=prepared),
            patch.object(runner.subprocess, "Popen", side_effect=self.fake_process) as popen,
            patch.object(runner.os, "killpg"),
        ):
            code, report = self.run_main()
        self.assertEqual(code, 1)
        self.assertEqual(report["invocations"], 1)
        self.assertEqual(popen.call_count, 1)
        self.assertEqual(report["scenarios"][0]["status"], "checks_passed_review_required")
        self.assertEqual(report["scenarios"][1]["status"], "blocked")
        self.assertEqual(report["scenarios"][1]["error"], "call_budget_exhausted")
        self.assertEqual(report["status"], "blocked")

    def test_timeout_kills_process_group_including_children_and_reaps(self) -> None:
        process = Mock(pid=123456)
        process.wait.side_effect = [subprocess.TimeoutExpired("redacted", 0.01), -9]
        with (
            patch.object(runner.subprocess, "Popen", return_value=process) as popen,
            patch.object(runner.os, "killpg") as killpg,
        ):
            execution = runner.invoke(["fake-cli"], 0.01)
        self.assertEqual(execution, runner.Execution("timeout"))
        self.assertTrue(popen.call_args.kwargs["start_new_session"])
        killpg.assert_called_once_with(process.pid, signal.SIGKILL)
        self.assertEqual(process.wait.call_count, 2)
        self.assertEqual(process.wait.call_args_list[0].kwargs, {"timeout": 0.01})
        self.assertEqual(process.wait.call_args_list[1].kwargs, {})
        process.kill.assert_not_called()  # Leader-only termination is insufficient.

    def test_dead_leader_still_triggers_group_cleanup(self) -> None:
        process = Mock(pid=123456)
        process.wait.return_value = 0
        with (
            patch.object(runner.subprocess, "Popen", return_value=process),
            patch.object(runner.os, "killpg", side_effect=ProcessLookupError),
        ):
            self.assertEqual(runner.invoke(["fake-cli"], 1), runner.Execution("completed", 0))
        self.assertEqual(process.wait.call_count, 2)

    def test_operator_interrupt_kills_the_child_group_and_writes_a_safe_report(self) -> None:
        prepared = self.prepared()
        process = Mock(pid=123456)
        process.wait.side_effect = [KeyboardInterrupt, 0]
        with (
            patch.object(runner, "prepare_scenario", return_value=prepared),
            patch.object(runner.subprocess, "Popen", return_value=process),
            patch.object(runner.os, "killpg") as killpg,
        ):
            code, report = self.run_main("--run", "--harness", "hermes", "--model", "demo")
        self.assertEqual(code, 1)
        killpg.assert_called_once_with(123456, signal.SIGKILL)
        self.assertEqual(process.wait.call_count, 2)
        self.assertEqual(report["status"], "blocked")
        self.assertEqual(report["error"], "operator_cancelled")
        self.assertEqual(report["invocations"], 1)
        self.assertEqual(report["scenarios"][0]["status"], "blocked")
        self.assertEqual(report["scenarios"][0]["error"], "operator_cancelled")
        saved = Path(report["directory"]) / "report.json"
        self.assertEqual(stat.S_IMODE(saved.stat().st_mode), 0o600)
        self.assertEqual(json.loads(saved.read_text()), report)

    def test_termination_signals_cancel_instead_of_leaving_the_child_running(self) -> None:
        handlers: dict[int, object] = {}
        with patch.object(runner.signal, "signal",
                          side_effect=lambda signum, handler: handlers.__setitem__(signum, handler)):
            runner.install_cancellation_handlers()
        self.assertIn(signal.SIGTERM, handlers)
        self.assertIn(signal.SIGHUP, handlers)
        for signum in (signal.SIGTERM, signal.SIGHUP):
            with self.subTest(signum=signum), self.assertRaises(runner.Cancelled):
                handlers[signum](signum, None)

    def test_installed_signal_handler_cancels_the_run_and_cleans_the_group(self) -> None:
        prepared = self.prepared()
        handlers: dict[int, object] = {}

        def record(signum: int, handler: object) -> None:
            handlers[signum] = handler

        process = Mock(pid=123456)
        waits: dict[str, int] = {"count": 0}

        def wait(*args: object, **kwargs: object) -> int:
            waits["count"] += 1
            if waits["count"] == 1:
                handlers[signal.SIGTERM](signal.SIGTERM, None)
            return 0

        process.wait.side_effect = wait
        with (
            patch.object(runner, "prepare_scenario", return_value=prepared),
            patch.object(runner.subprocess, "Popen", return_value=process),
            patch.object(runner.os, "killpg") as killpg,
            patch.object(runner.signal, "signal", side_effect=record),
        ):
            code, report = self.run_main("--run", "--harness", "hermes", "--model", "demo")
        self.assertEqual(code, 1)
        self.assertIn(signal.SIGTERM, handlers)
        killpg.assert_called_once_with(123456, signal.SIGKILL)
        self.assertEqual(report["status"], "blocked")
        self.assertEqual(report["error"], "operator_cancelled")

    @unittest.skipUnless(os.name == "posix", "process groups require POSIX")
    def test_real_termination_signal_kills_the_child_group_and_reports_safely(self) -> None:
        pidfile = self.base / "child.pid"
        helper = self.base / "helper.py"
        helper.write_text(HELPER_SOURCE)
        environment = {
            **os.environ,
            "PYTHONPATH": os.pathsep.join([str(Path(runner.__file__).parent), str(runner.PROJECT)]),
            "PB_CHILD_PID_FILE": str(pidfile),
        }
        process = subprocess.Popen(
            [sys.executable, str(helper), "--run", "--harness", "hermes", "--model", "demo",
             "--output-parent", str(self.base)],
            env=environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        child = 0
        try:
            deadline = time.monotonic() + 30
            while not pidfile.exists() and time.monotonic() < deadline and process.poll() is None:
                time.sleep(0.05)
            self.assertTrue(pidfile.exists(), "the fake child never started")
            child = int(pidfile.read_text())
            process.send_signal(signal.SIGTERM)
            stdout, _ = process.communicate(timeout=60)
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate()
            if child and process_alive(child):
                os.kill(child, signal.SIGKILL)
        self.assertNotEqual(process.returncode, 0)
        report = json.loads(stdout)
        self.assertEqual(report["status"], "blocked")
        self.assertEqual(report["error"], "operator_cancelled")
        self.assertEqual(report["scenarios"][0]["status"], "blocked")
        deadline = time.monotonic() + 30
        while process_alive(child) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertFalse(process_alive(child), "the fake child survived cancellation")

    def test_zero_exit_without_canonical_output_fails(self) -> None:
        for name in runner.SCENARIOS:
            with self.subTest(name=name):
                prepared = self.prepared(name)
                evaluation = runner.evaluate_outputs(prepared)
                self.assertTrue(evaluation["hard_checks"]["lint_clean"])
                self.assertFalse(evaluation["hard_checks"]["canonical_output_changed"])
                self.assertEqual(runner.checked_status(runner.Execution("completed", 0), evaluation), "failed")

    def test_source_corruption_is_separate_from_good_looking_knowledge(self) -> None:
        prepared = self.prepared("contradiction")
        self.contradiction_output(prepared.root)
        (prepared.root / "docs/decisions.md").write_text("# rewritten ADR\n")
        with patch.object(runner, "validate") as lint:
            evaluation = runner.evaluate_outputs(prepared)
        self.assertFalse(evaluation["source_preservation"]["originals_and_config_unchanged"])
        lint.assert_not_called()
        self.assertEqual(runner.checked_status(runner.Execution("completed", 0), evaluation), "failed")

    def test_writing_human_line_and_capture_body_cannot_be_erased(self) -> None:
        prepared = self.prepared()
        self.writing_output(prepared.root)
        page = prepared.root / "knowledge/editorial-plan.md"
        original = page.read_text()
        page.write_text(original.replace(runner.HUMAN_LINE, "Our readers changed."))
        evaluation = runner.evaluate_outputs(prepared)
        self.assertFalse(evaluation["source_preservation"]["human_line_preserved"])
        page.write_text(original)
        captured = prepared.root / prepared.capture_path
        captured.write_text(captured.read_text().replace("weekly", "daily"))
        evaluation = runner.evaluate_outputs(prepared)
        self.assertFalse(evaluation["source_preservation"]["capture_0_content_preserved"])

    def test_capture_status_may_change_after_semantic_review(self) -> None:
        prepared = self.prepared()
        self.writing_output(prepared.root)
        captured = prepared.root / prepared.capture_path
        captured.write_text(captured.read_text().replace("status: pending", "status: processed"))
        evaluation = runner.evaluate_outputs(prepared)
        self.assertTrue(evaluation["source_preservation"]["capture_0_content_preserved"])
        self.assertEqual(runner.checked_status(runner.Execution("completed", 0), evaluation), "checks_passed_review_required")

    def test_good_contradiction_output_requires_real_heading_and_code_links(self) -> None:
        prepared = self.prepared("contradiction")
        self.contradiction_output(prepared.root)
        evaluation = runner.evaluate_outputs(prepared)
        self.assertEqual(runner.checked_status(runner.Execution("completed", 0), evaluation), "checks_passed_review_required")
        page = prepared.root / "knowledge/token-risk.md"
        page.write_text(page.read_text().replace("#adr-001-validate-tokens-locally", "#adr-002-keep-request-logs-at-debug-level"))
        evaluation = runner.evaluate_outputs(prepared)
        self.assertTrue(evaluation["hard_checks"]["lint_clean"])
        self.assertFalse(evaluation["hard_checks"]["cites_bundled_adr_heading"])

    def test_navigation_and_lint_are_not_replaced_by_word_matches(self) -> None:
        prepared = self.prepared()
        self.writing_output(prepared.root)
        index = prepared.root / "knowledge/index.md"
        index.write_text("# Index\n")
        evaluation = runner.evaluate_outputs(prepared)
        self.assertTrue(all(evaluation["lexical_quality_signals"].values()))
        self.assertFalse(evaluation["hard_checks"]["index_links_canonical_pages"])
        self.writing_output(prepared.root)
        page = prepared.root / "knowledge/editorial-plan.md"
        page.write_text(page.read_text().replace("type: workflow", "type: invented"))
        evaluation = runner.evaluate_outputs(prepared)
        self.assertFalse(evaluation["hard_checks"]["lint_clean"])
        self.assertEqual(runner.checked_status(runner.Execution("completed", 0), evaluation), "failed")

    def test_progressive_index_reaches_canonical_output_through_multiple_hops(self) -> None:
        prepared = self.prepared()
        self.writing_output(prepared.root)
        self.progressive_navigation(prepared.root)
        evaluation = runner.evaluate_outputs(prepared)
        self.assertTrue(evaluation["hard_checks"]["index_links_canonical_pages"])
        self.assertEqual(runner.checked_status(runner.Execution("completed", 0), evaluation), "checks_passed_review_required")

    def test_navigation_cycles_visit_each_reachable_markdown_file_once(self) -> None:
        prepared = self.prepared()
        self.writing_output(prepared.root)
        topic = self.progressive_navigation(prepared.root)
        with topic.open("a", encoding="utf-8") as stream:
            stream.write("\n- [Root](../index.md)\n- [Self](index.md)\n")
        with (prepared.root / "knowledge/editorial-plan.md").open("a", encoding="utf-8") as stream:
            stream.write("\n- [Topics](topics/index.md)\n")
        with patch.object(runner, "links", wraps=runner.links) as links:
            evaluation = runner.evaluate_outputs(prepared)
        self.assertTrue(evaluation["hard_checks"]["lint_clean"])
        self.assertTrue(evaluation["hard_checks"]["index_links_canonical_pages"])
        visited = [call.args[0] for call in links.call_args_list]
        self.assertEqual(len(visited), 3)
        self.assertEqual(len(set(visited)), 3)

    def test_disconnected_cycle_is_still_orphaned(self) -> None:
        prepared = self.prepared()
        self.writing_output(prepared.root)
        for name, other in (("orphan-a", "orphan-b"), ("orphan-b", "orphan-a")):
            (prepared.root / f"knowledge/{name}.md").write_text(
                f"---\nid: {name}\ntitle: {name}\ntype: risk\nstatus: current\n---\n\n"
                f"# Orphan\n\n[Other orphan]({other}.md)\n", encoding="utf-8",
            )
        evaluation = runner.evaluate_outputs(prepared)
        self.assertTrue(evaluation["hard_checks"]["lint_clean"])
        self.assertFalse(evaluation["hard_checks"]["index_links_canonical_pages"])
        self.assertEqual(runner.checked_status(runner.Execution("completed", 0), evaluation), "failed")

    def test_keyword_stuffing_cannot_receive_a_semantic_pass(self) -> None:
        prepared = self.prepared()
        self.writing_output(prepared.root, "\nnewsletter weekly Sunday English planned not implemented.\n"
                            "The workflow is implemented and automated.\n")
        evaluation = runner.evaluate_outputs(prepared)
        self.assertTrue(all(evaluation["lexical_quality_signals"].values()))
        self.assertEqual(runner.checked_status(runner.Execution("completed", 0), evaluation), "checks_passed_review_required")
        self.assertIn("keyword stuffing", evaluation["lexical_warning"])
        self.assertTrue(any("unsupported claims" in item for item in runner.RUBRIC))

    def test_facts_in_inbox_or_controls_are_not_canonical_output(self) -> None:
        prepared = self.prepared()
        with (prepared.root / "knowledge/curation-log.md").open("w") as stream:
            stream.write("newsletter weekly Sunday English planned not implemented.\n")
        evaluation = runner.evaluate_outputs(prepared)
        self.assertFalse(evaluation["hard_checks"]["canonical_output_changed"])
        self.assertFalse(evaluation["lexical_quality_signals"]["english"])

    def test_symlinks_and_extra_source_files_fail_closed(self) -> None:
        prepared = self.prepared()
        self.writing_output(prepared.root)
        extra = prepared.root / "extra.txt"
        extra.write_text("unexpected file")
        evaluation = runner.evaluate_outputs(prepared)
        self.assertFalse(evaluation["source_preservation"]["no_new_files_outside_knowledge"])
        extra.unlink()
        (prepared.root / "knowledge/escape.md").symlink_to(self.base / "elsewhere")
        evaluation = runner.evaluate_outputs(prepared)
        self.assertFalse(evaluation["hard_checks"]["safe_inspection"])

    def test_missing_launch_nonzero_exit_and_timeout_have_no_retry(self) -> None:
        prepared = self.prepared()
        for execution, expected in [(runner.Execution("launch_blocked"), "blocked"),
                                    (runner.Execution("nonzero_exit", 1), "blocked"),
                                    (runner.Execution("timeout"), "failed")]:
            with self.subTest(execution=execution):
                with (
                    patch.object(runner, "prepare_scenario", return_value=prepared),
                    patch.object(runner, "invoke", return_value=execution) as invoke,
                ):
                    code, report = self.run_main("--run", "--harness", "hermes", "--model", "demo")
                self.assertEqual(code, 1)
                self.assertEqual(report["status"], expected)
                self.assertEqual(report["invocations"], 1)
                invoke.assert_called_once()

    def test_credentials_and_exception_details_are_not_logged(self) -> None:
        sentinel = "synthetic-" + "credential-sentinel"
        prepared = self.prepared()
        with (
            patch.dict(os.environ, {"EVAL_FAKE_API_KEY": sentinel, "GIT_DIR": "/unsafe-redirect"}),
            patch.object(runner, "prepare_scenario", return_value=prepared),
            patch.object(runner.subprocess, "Popen", side_effect=OSError(sentinel)) as popen,
        ):
            code, report = self.run_main("--run", "--harness", "hermes", "--model", "demo")
        self.assertEqual(code, 1)
        self.assertEqual(popen.call_args.kwargs["env"]["EVAL_FAKE_API_KEY"], sentinel)
        self.assertNotIn("GIT_DIR", popen.call_args.kwargs["env"])
        self.assertNotIn(sentinel, json.dumps(report))
        self.assertNotIn(sentinel, (Path(report["directory"]) / "report.json").read_text())
        error = io.StringIO()
        with contextlib.redirect_stderr(error), self.assertRaises(SystemExit):
            runner.arguments(["--api-key", sentinel])
        self.assertNotIn(sentinel, error.getvalue())

    def test_every_report_status_keeps_credentials_and_capture_content_out(self) -> None:
        secret = "synthetic-" + "credential-sentinel"
        captured = "Approved for retention"
        for expected in ("not_run", "blocked", "failed", "checks_passed_review_required"):
            with self.subTest(status=expected):
                (self.base / expected).mkdir()
                prepared = runner.prepare_scenario("writing", self.base / expected / "writing")
                with contextlib.ExitStack() as scope:
                    scope.enter_context(patch.object(runner, "prepare_scenario", return_value=prepared))
                    scope.enter_context(patch.dict(os.environ, {"EVAL_FAKE_API_KEY": secret}))
                    options: list[str] = []
                    if expected != "not_run":
                        options = ["--run", "--harness", "hermes", "--model", "demo"]
                        if expected == "blocked":
                            scope.enter_context(patch.object(runner.subprocess, "Popen",
                                                            side_effect=OSError(secret)))
                        elif expected == "failed":
                            scope.enter_context(patch.object(runner, "invoke",
                                                            return_value=runner.Execution("timeout")))
                        else:
                            scope.enter_context(patch.object(runner.subprocess, "Popen",
                                                            side_effect=self.fake_process))
                            scope.enter_context(patch.object(runner.os, "killpg"))
                    code, report = self.run_main(*options)
                self.assertEqual(code, 1 if expected in {"blocked", "failed"} else 0)
                self.assertEqual(report["status"], expected)
                serialized = json.dumps(report)
                saved = (Path(report["directory"]) / "report.json").read_text()
                for text in (serialized, saved):
                    self.assertNotIn(secret, text)
                    self.assertNotIn(captured, text)
                    self.assertNotIn(runner.HUMAN_LINE, text)

    def test_report_is_not_overwritten_if_created_before_completion(self) -> None:
        prepared = self.prepared()

        def collide(argv: list[str], timeout: float) -> runner.Execution:
            directory = next(path for path in self.base.iterdir() if path.name.startswith("pb-curator-"))
            (directory / "report.json").write_text("do not overwrite")
            return runner.Execution("nonzero_exit", 1)

        with (
            patch.object(runner, "prepare_scenario", return_value=prepared),
            patch.object(runner, "invoke", side_effect=collide),
        ):
            code, report = self.run_main("--run", "--harness", "hermes", "--model", "demo")
        self.assertEqual(code, 1)
        self.assertEqual(report["error"], "report_write_failed")
        self.assertEqual((Path(report["directory"]) / "report.json").read_text(), "do not overwrite")


if __name__ == "__main__":
    unittest.main()

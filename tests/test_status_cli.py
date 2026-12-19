from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from projectbrain import prompts
from projectbrain.cli import main
from projectbrain.inbox_journal import (
    ReviewEvidence,
    acknowledge_input,
    archive_acknowledged,
    begin_processing,
    journal_input,
)
from projectbrain.ingestion import (
    LOCAL_DESTINATION,
    InputApproval,
    classify_inbox,
    stage_raw_input,
)
from projectbrain.knowledge_status import knowledge_status, status_report
from projectbrain.repository import Config, capture, initialize
from projectbrain.run_history import record_run

SENTINEL = "RAW-PRIVATE-SENTINEL"
BASE_MS = 1_700_000_000_000


class StatusCliCase(unittest.TestCase):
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

    def init(self) -> None:
        initialize(self.root, Config())

    def write(self, relative: str, text: str) -> Path:
        target = self.root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        return target

    def write_bytes(self, relative: str, data: bytes) -> Path:
        target = self.root / relative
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
        body: str = "# Page\n",
    ) -> Path:
        return self.write(
            relative,
            f"---\nid: {identity}\ntitle: Page\ntype: {page_type}\n"
            f"status: {status}\n---\n\n{body}",
        )

    def cli(self, *args: str) -> tuple[int, str, str]:
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(["--root", str(self.root), *args])
        return code, out.getvalue(), err.getvalue()

    def json_cli(self, *args: str) -> tuple[int, dict[str, object], str]:
        code, out, err = self.cli(*args)
        payload: dict[str, object] = {}
        if out.strip():
            payload = json.loads(out)
        return code, payload, err

    def inspect_output(self) -> str:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(prompts.inspect(self.root), 0)
        return out.getvalue()

    def gitdir(self) -> Path:
        result = subprocess.run(
            ["git", "rev-parse", "--absolute-git-dir"],
            cwd=self.root,
            text=True,
            capture_output=True,
            check=True,
        )
        return Path(os.path.realpath(result.stdout.strip()))

    def state_dir(self) -> Path:
        return self.gitdir() / "projectbrain"

    def record(
        self,
        *,
        outcome: str = "success",
        scope: str = "inbox",
        input_count: int = 1,
        duration_ms: int = 100,
        started_at_ms: int = BASE_MS,
    ) -> None:
        result = record_run(
            self.root,
            outcome=outcome,
            scope=scope,
            started_at_ms=started_at_ms,
            ended_at_ms=started_at_ms + duration_ms,
            input_count=input_count,
        )
        self.assertTrue(result.ok, result.reason)

    def snapshot(self, *, exclude_git: bool = True) -> dict[str, tuple]:
        entries: dict[str, tuple] = {}
        for directory, dirs, files in os.walk(self.root):
            current = Path(directory)
            if exclude_git and current == self.root:
                dirs[:] = [name for name in dirs if name != ".git"]
            dirs.sort()
            for name in sorted(dirs):
                path = current / name
                entries[path.relative_to(self.root).as_posix()] = ("dir",)
            for name in sorted(files):
                path = current / name
                entries[path.relative_to(self.root).as_posix()] = (
                    "file",
                    path.read_bytes(),
                )
        return entries

    def private_file(self, relative: str, data: bytes) -> Path:
        parts = Path(relative).parts
        current = self.root
        for part in parts[:-1]:
            current = current / part
            current.mkdir(exist_ok=True)
            os.chmod(current, 0o700)
        target = current / parts[-1]
        target.write_bytes(data)
        os.chmod(target, 0o600)
        return target

    def ignore_private_storage(self) -> None:
        self.write(".gitignore", ".projectbrain-private/\n")

    def inbox_item(self, path: Path) -> object:
        relative = path.relative_to(self.root).as_posix()
        scan = classify_inbox(self.root, Config())
        return next(item for item in scan.inputs if item.path == relative)

    def acknowledge_receipt(self, path: Path) -> None:
        item = self.inbox_item(path)
        result = journal_input(self.root, item)
        self.assertTrue(result.ok, result)
        result = begin_processing(self.root, item.input_id, item.digest)
        self.assertTrue(result.ok, result)
        result = acknowledge_input(
            self.root,
            item.input_id,
            item.digest,
            review=ReviewEvidence(True, True, True, True, True),
        )
        self.assertTrue(result.ok, result)
        self.assertEqual(result.state, "acknowledged")

    def archive_raw(self, path: Path) -> None:
        item = self.inbox_item(path)
        approval = InputApproval(
            item.input_id, item.digest, LOCAL_DESTINATION
        )
        staged = stage_raw_input(
            self.root, Config(), item, approvals=[approval]
        )
        self.assertTrue(staged.ok, staged)
        result = journal_input(self.root, item, staged=staged)
        self.assertTrue(result.ok, result)
        result = begin_processing(self.root, item.input_id, item.digest)
        self.assertTrue(result.ok, result)
        result = acknowledge_input(
            self.root,
            item.input_id,
            item.digest,
            review=ReviewEvidence(True, True, True, True, True),
        )
        self.assertTrue(result.ok, result)
        result = archive_acknowledged(self.root, item.input_id, item.digest)
        self.assertTrue(result.ok, result)
        self.assertEqual(result.state, "archived")

    def fake_harnesses(self) -> Path:
        binary = self.base / "bin"
        binary.mkdir(exist_ok=True)
        marker = self.base / "harness-called"
        for name in ("opencode", "hermes"):
            script = binary / name
            script.write_text(
                f"#!/bin/sh\necho called > {marker}\n", encoding="utf-8"
            )
            script.chmod(0o755)
        environment = patch.dict(
            os.environ,
            {"PATH": str(binary) + os.pathsep + os.environ.get("PATH", "")},
        )
        environment.start()
        self.addCleanup(environment.stop)
        return marker


class KnowledgeFirstStatusTests(StatusCliCase):
    def test_mixed_work_and_prior_failure_is_distinct_private_and_read_only(
        self,
    ) -> None:
        self.init()
        capture(self.root, SENTINEL + " approved summary", [])
        self.write("knowledge/inbox/meeting-SECRET.txt", SENTINEL + " minutes\n")
        self.write_bytes("knowledge/inbox/binary-SECRET.txt", b"\x00" + SENTINEL.encode())
        self.write("knowledge/inbox/data-SECRET.json", '{"x": "unsupported"}\n')
        self.page("knowledge/overview.md", "overview", page_type="overview")
        self.page("knowledge/concepts/retention.md", "retention")
        self.write(
            "knowledge/sources/source-record.md",
            "---\nid: source-record-01\ntitle: Record\ntype: concept\n"
            "status: current\n---\n\n# Record\n",
        )
        self.record(outcome="success", duration_ms=120, started_at_ms=BASE_MS)
        self.record(
            outcome="failure", duration_ms=40, started_at_ms=BASE_MS + 1_000
        )
        before_root = self.snapshot()
        before_state = self.snapshot_dir(self.state_dir())
        before_git = self.snapshot_dir(self.gitdir())

        code, payload, err = self.json_cli("status")
        self.assertEqual(code, 0, err)
        self.assertEqual(payload["pending_receipts"], 1)
        self.assertEqual(payload["raw_drops"], 1)
        self.assertEqual(payload["blocked_inputs"], 2)
        self.assertEqual(payload["canonical_pages"], 2)
        self.assertEqual(payload["catalog_records"], 1)
        self.assertEqual(payload["folders"], 2)
        self.assertTrue(payload["inbox_complete"])
        self.assertTrue(payload["knowledge_complete"])
        runs = payload["runs"]
        assert isinstance(runs, dict)
        self.assertTrue(runs["available"])
        self.assertEqual(runs["state"], "failure")
        self.assertEqual(runs["latest_attempt"]["outcome"], "failure")
        self.assertEqual(runs["latest_success"]["outcome"], "success")
        self.assertIsNone(runs["latest_partial"])
        self.assertEqual(
            runs["outcome_counts"],
            {"success": 1, "partial": 0, "failure": 1, "cancelled": 0},
        )
        self.assertEqual(runs["worker_liveness"], "unknown")
        estimate = runs["estimate"]
        self.assertEqual(estimate["status"], "unknown")
        self.assertEqual(estimate["samples"], 1)
        self.assertEqual(estimate["scope"], "inbox")
        self.assertEqual(estimate["input_count"], 1)
        self.assertNotIn("min_ms", estimate)
        self.assertNotIn("max_ms", estimate)
        git = payload["git"]
        assert isinstance(git, dict)
        self.assertTrue(git["available"])
        self.assertTrue(git["dirty"])
        self.assertIsInstance(git["changed_files"], int)
        self.assertNotIn("root", git)
        self.assertNotIn("changes", git)

        code, output, err = self.cli("status")
        self.assertEqual(code, 0, err)
        self.assertIn('"dirty": true', output)
        forbidden = (
            SENTINEL,
            "meeting-SECRET",
            "binary-SECRET",
            "data-SECRET",
            "overview.md",
            "retention.md",
            "source-record.md",
            str(self.root),
            str(self.base),
        )
        for value in forbidden:
            self.assertNotIn(value, output)
        self.assertEqual(self.snapshot(), before_root)
        self.assertEqual(self.snapshot_dir(self.state_dir()), before_state)
        self.assertEqual(self.snapshot_dir(self.gitdir()), before_git)

    def snapshot_dir(self, path: Path) -> dict[str, bytes]:
        if not path.exists():
            return {}
        return {
            item.relative_to(path).as_posix(): item.read_bytes()
            for item in sorted(path.rglob("*"))
            if item.is_file()
        }

    def test_status_never_invokes_a_harness_or_creates_private_state(self) -> None:
        self.init()
        capture(self.root, "Approved summary", [])
        self.write("knowledge/inbox/meeting.txt", SENTINEL + " minutes\n")
        marker = self.fake_harnesses()
        before = self.snapshot()

        code, output, err = self.cli("status")
        self.assertEqual(code, 0, err)
        self.assertNotIn(SENTINEL, output)
        self.assertFalse(marker.exists())
        self.assertEqual(self.snapshot(), before)
        self.assertFalse((self.root / ".projectbrain-private").exists())
        self.assertFalse(self.state_dir().exists())

    def test_no_history_or_stale_lock_reports_no_success_or_active_worker(self) -> None:
        self.init()
        self.write(".projectbrain.lock", "pid=999999\n" + SENTINEL + "\n")

        code, payload, err = self.json_cli("status")
        self.assertEqual(code, 0, err)
        self.assertTrue(payload["inbox_complete"])
        runs = payload["runs"]
        assert isinstance(runs, dict)
        self.assertTrue(runs["available"])
        self.assertEqual(runs["state"], "no-runs")
        self.assertIsNone(runs["latest_attempt"])
        self.assertIsNone(runs["latest_success"])
        self.assertIsNone(runs["latest_partial"])
        self.assertEqual(
            runs["outcome_counts"],
            {"success": 0, "partial": 0, "failure": 0, "cancelled": 0},
        )
        self.assertTrue(runs["curation_lock_present"])
        self.assertFalse(runs["lock_present"])
        self.assertEqual(runs["worker_liveness"], "unknown")
        estimate = runs["estimate"]
        self.assertEqual(estimate["status"], "unknown")
        self.assertEqual(estimate["samples"], 0)
        self.assertNotIn("min_ms", estimate)
        self.assertNotIn("max_ms", estimate)

        rendered = self.inspect_output()
        self.assertIn("no recorded run; lock file present (liveness unknown)", rendered)
        self.assertIn("Worker liveness", rendered)
        self.assertIn("does not prove an active worker", rendered)
        self.assertNotIn(SENTINEL, rendered)
        self.assertNotIn(str(self.root), rendered)

    def test_estimate_requires_five_comparable_successes(self) -> None:
        self.init()
        capture(self.root, "Approved summary", [])
        for index, duration in enumerate((100, 200, 300, 400)):
            self.record(
                outcome="success",
                scope="inbox",
                input_count=1,
                duration_ms=duration,
                started_at_ms=BASE_MS + index * 1_000,
            )
        self.record(
            outcome="success",
            scope="lint",
            input_count=1,
            duration_ms=9_000,
            started_at_ms=BASE_MS + 5_000,
        )
        self.record(
            outcome="success",
            scope="inbox",
            input_count=2,
            duration_ms=8_000,
            started_at_ms=BASE_MS + 6_000,
        )

        code, payload, err = self.json_cli("status")
        self.assertEqual(code, 0, err)
        estimate = payload["runs"]["estimate"]
        self.assertEqual(estimate["status"], "unknown")
        self.assertEqual(estimate["samples"], 4)
        self.assertEqual(estimate["scope"], "inbox")
        self.assertEqual(estimate["input_count"], 1)
        self.assertNotIn("min_ms", estimate)
        self.assertNotIn("max_ms", estimate)
        rendered = self.inspect_output()
        self.assertIn("unknown (inbox with 1 input(s); 4 comparable successful run(s)", rendered)
        self.assertIn("needs at least 5", rendered)
        self.assertNotIn("100-400", rendered)

        self.record(
            outcome="success",
            scope="inbox",
            input_count=1,
            duration_ms=500,
            started_at_ms=BASE_MS + 7_000,
        )
        code, payload, err = self.json_cli("status")
        self.assertEqual(code, 0, err)
        estimate = payload["runs"]["estimate"]
        self.assertEqual(estimate["status"], "historical")
        self.assertEqual(estimate["samples"], 5)
        self.assertEqual(estimate["scope"], "inbox")
        self.assertEqual(estimate["input_count"], 1)
        self.assertEqual(estimate["min_ms"], 100)
        self.assertEqual(estimate["max_ms"], 500)
        rendered = self.inspect_output()
        self.assertIn("100-500 ms", rendered)
        self.assertIn("5 comparable successful runs", rendered)
        self.assertIn("rough local historical range", rendered)

    def test_partial_outcome_is_reported_without_replacing_success(self) -> None:
        self.init()
        capture(self.root, "Approved summary", [])
        self.record(
            outcome="partial", duration_ms=300, started_at_ms=BASE_MS
        )
        self.record(
            outcome="success", duration_ms=200, started_at_ms=BASE_MS + 1_000
        )
        code, payload, err = self.json_cli("status")
        self.assertEqual(code, 0, err)
        runs = payload["runs"]
        assert isinstance(runs, dict)
        self.assertEqual(runs["state"], "success")
        self.assertEqual(runs["latest_attempt"]["outcome"], "success")
        self.assertEqual(runs["latest_success"]["outcome"], "success")
        self.assertEqual(runs["latest_partial"]["outcome"], "partial")
        self.assertEqual(runs["outcome_counts"]["partial"], 1)
        self.assertEqual(runs["outcome_counts"]["success"], 1)
        rendered = self.inspect_output()
        self.assertIn("Latest partial", rendered)
        self.assertRegex(rendered, r"Latest partial\s+partial - inbox")

    def test_malformed_history_is_graceful_and_content_free(self) -> None:
        self.init()
        state = self.state_dir()
        state.mkdir(mode=0o700)
        os.chmod(state, 0o700)
        history = state / "run-history.json"
        history.write_text("{malformed " + SENTINEL, encoding="utf-8")
        os.chmod(history, 0o600)

        code, payload, err = self.json_cli("status")
        self.assertEqual(code, 0, err)
        runs = payload["runs"]
        assert isinstance(runs, dict)
        self.assertFalse(runs["available"])
        self.assertEqual(runs["reason"], "run history is malformed")
        self.assertEqual(runs["state"], "unavailable")
        self.assertIsNone(runs["latest_attempt"])
        self.assertIsNone(runs["latest_success"])
        self.assertEqual(runs["outcome_counts"]["success"], 0)
        self.assertEqual(runs["worker_liveness"], "unknown")
        estimate = runs["estimate"]
        self.assertEqual(estimate["status"], "unavailable")
        self.assertEqual(estimate["samples"], 0)
        self.assertNotIn("min_ms", estimate)
        code, output, err = self.cli("status")
        self.assertEqual(code, 0, err)
        self.assertNotIn(SENTINEL, output)
        self.assertNotIn(str(self.root), output)
        rendered = self.inspect_output()
        self.assertIn("unavailable (run history is malformed)", rendered)
        self.assertIn("unknown (history unavailable", rendered)
        self.assertNotIn(SENTINEL, rendered)

    def test_malformed_config_is_graceful_and_content_free(self) -> None:
        self.write(".projectbrain.toml", f'version = [{SENTINEL}\n')
        code, payload, err = self.json_cli("status")
        self.assertEqual(code, 0, err)
        self.assertEqual(payload["pending_receipts"], 0)
        self.assertEqual(payload["canonical_pages"], 0)
        self.assertFalse(payload["inbox_complete"])
        self.assertFalse(payload["knowledge_complete"])
        self.assertFalse(payload["pending_receipts_exact"])
        self.assertFalse(payload["raw_drops_exact"])
        self.assertFalse(payload["blocked_inputs_exact"])
        self.assertEqual(
            payload["inbox_reason"], "project configuration is unavailable"
        )
        self.assertEqual(
            payload["knowledge_reason"], "project configuration is unavailable"
        )
        code, output, err = self.cli("status")
        self.assertEqual(code, 0, err)
        self.assertNotIn(SENTINEL, output)
        self.assertNotIn(str(self.root), output)
        rendered = self.inspect_output()
        self.assertIn("incomplete (project configuration is unavailable)", rendered)
        self.assertIn("unverified", rendered)
        self.assertIn("Settings", rendered)
        self.assertIn("unavailable", rendered)
        self.assertNotIn(SENTINEL, rendered)
        result = knowledge_status(self.root)
        self.assertFalse(result.inbox_complete)
        self.assertFalse(result.knowledge_complete)
        self.assertFalse(result.pending_receipts_exact)
        self.assertFalse(result.raw_drops_exact)
        self.assertFalse(result.blocked_inputs_exact)

    def test_empty_uninitialized_repository_reports_zeros(self) -> None:
        before = self.snapshot()
        code, payload, err = self.json_cli("status")
        self.assertEqual(code, 0, err)
        self.assertEqual(payload["pending_receipts"], 0)
        self.assertEqual(payload["raw_drops"], 0)
        self.assertEqual(payload["blocked_inputs"], 0)
        self.assertEqual(payload["canonical_pages"], 0)
        self.assertEqual(payload["catalog_records"], 0)
        self.assertEqual(payload["folders"], 0)
        self.assertTrue(payload["inbox_complete"])
        self.assertTrue(payload["knowledge_complete"])
        runs = payload["runs"]
        assert isinstance(runs, dict)
        self.assertTrue(runs["available"])
        self.assertEqual(runs["state"], "no-runs")
        self.assertIsNone(runs["latest_attempt"])
        git = payload["git"]
        assert isinstance(git, dict)
        self.assertTrue(git["available"])
        self.assertFalse(git["dirty"])
        self.assertIsNone(git["head"])
        self.assertEqual(self.snapshot(), before)
        self.assertFalse((self.root / ".projectbrain-private").exists())
        self.assertFalse(self.state_dir().exists())

    def test_private_records_and_inbox_state_survive_status(self) -> None:
        self.init()
        capture(self.root, "Approved summary", [])
        private = self.root / ".projectbrain-private/inbox"
        private.mkdir(parents=True)
        os.chmod(self.root / ".projectbrain-private", 0o700)
        os.chmod(private, 0o700)
        journal = private / "journal.json"
        journal.write_text("acknowledged " + SENTINEL, encoding="utf-8")
        os.chmod(journal, 0o600)
        self.record(outcome="success", duration_ms=150)
        before = self.snapshot()
        before_state = self.snapshot_dir(self.state_dir())

        code, payload, err = self.json_cli("status")
        self.assertEqual(code, 0, err)
        self.assertEqual(payload["pending_receipts"], 1)
        self.assertFalse(payload["inbox_complete"])
        self.assertEqual(payload["inbox_reason"], "inbox journal is unavailable")
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.snapshot_dir(self.state_dir()), before_state)
        out = json.dumps(payload)
        self.assertNotIn(SENTINEL, out)
        self.assertNotIn("journal.json", out)

    def test_acknowledged_receipt_is_excluded_and_estimate_uses_selected_pending(self) -> None:
        self.init()
        self.ignore_private_storage()
        acknowledged_receipt = capture(self.root, "Approved summary", [])
        capture(self.root, "Still pending", [])
        self.acknowledge_receipt(acknowledged_receipt)
        for index, duration in enumerate((100, 200, 300, 400, 500)):
            self.record(
                outcome="success",
                scope="inbox",
                input_count=1,
                duration_ms=duration,
                started_at_ms=BASE_MS + index * 1_000,
            )
        for index in range(5):
            self.record(
                outcome="success",
                scope="inbox",
                input_count=2,
                duration_ms=9_000 + index,
                started_at_ms=BASE_MS + 100_000 + index * 1_000,
            )
        before = self.snapshot()

        code, payload, err = self.json_cli("status")
        self.assertEqual(code, 0, err)
        self.assertEqual(payload["pending_receipts"], 1)
        self.assertTrue(payload["inbox_complete"])
        runs = payload["runs"]
        assert isinstance(runs, dict)
        estimate = runs["estimate"]
        assert isinstance(estimate, dict)
        self.assertEqual(estimate["status"], "historical")
        self.assertEqual(estimate["input_count"], 1)
        self.assertEqual(estimate["scope"], "inbox")
        self.assertEqual(estimate["samples"], 5)
        self.assertEqual(estimate["min_ms"], 100)
        self.assertEqual(estimate["max_ms"], 500)
        self.assertEqual(self.snapshot(), before)

    def test_archived_raw_is_not_a_pending_drop_but_source_remains(self) -> None:
        self.init()
        self.ignore_private_storage()
        raw = self.write(
            "knowledge/inbox/meeting.txt", SENTINEL + " minutes\n"
        )
        self.archive_raw(raw)
        before = self.snapshot()

        code, payload, err = self.json_cli("status")
        self.assertEqual(code, 0, err)
        self.assertEqual(payload["raw_drops"], 0)
        self.assertTrue(payload["inbox_complete"])
        self.assertTrue(raw.exists())
        self.assertEqual(self.snapshot(), before)

    def test_malformed_journal_is_incomplete_and_suppresses_estimate(self) -> None:
        self.init()
        self.ignore_private_storage()
        capture(self.root, "Approved summary", [])
        for index, duration in enumerate((100, 200, 300, 400, 500)):
            self.record(
                outcome="success",
                scope="inbox",
                input_count=1,
                duration_ms=duration,
                started_at_ms=BASE_MS + index * 1_000,
            )
        self.private_file(
            ".projectbrain-private/inbox/journal.json",
            ("{malformed " + SENTINEL).encode("utf-8"),
        )
        before = self.snapshot()

        code, payload, err = self.json_cli("status")
        self.assertEqual(code, 0, err)
        self.assertFalse(payload["inbox_complete"])
        self.assertEqual(payload["inbox_reason"], "inbox journal is unavailable")
        runs = payload["runs"]
        assert isinstance(runs, dict)
        estimate = runs["estimate"]
        assert isinstance(estimate, dict)
        self.assertEqual(estimate["status"], "unavailable")
        self.assertEqual(estimate["samples"], 0)
        self.assertEqual(estimate["input_count"], 1)
        self.assertEqual(estimate["reason"], "inbox counts incomplete")
        self.assertNotIn("min_ms", estimate)
        self.assertNotIn("max_ms", estimate)
        rendered = self.inspect_output()
        self.assertIn("incomplete (inbox journal is unavailable)", rendered)
        self.assertNotIn("100-500", rendered)
        self.assertNotIn(SENTINEL, rendered)
        self.assertNotIn(str(self.root), rendered)
        self.assertEqual(self.snapshot(), before)

    def test_wizard_report_is_knowledge_first_plain_and_content_free(self) -> None:
        self.init()
        capture(self.root, SENTINEL + " approved summary", [])
        self.write("knowledge/inbox/meeting-SECRET.txt", SENTINEL + " minutes\n")
        self.page("knowledge/overview.md", "overview", page_type="overview")
        self.record(outcome="success", duration_ms=120, started_at_ms=BASE_MS)
        self.record(
            outcome="failure", duration_ms=40, started_at_ms=BASE_MS + 1_000
        )
        rendered = self.inspect_output()
        self.assertIn("Pending receipts", rendered)
        self.assertIn("Raw drops (pending)", rendered)
        self.assertIn("Blocked inputs", rendered)
        self.assertIn("Canonical pages", rendered)
        self.assertIn("Catalog records", rendered)
        self.assertIn("Folders", rendered)
        self.assertIn("Latest attempt", rendered)
        self.assertIn("failure", rendered)
        self.assertIn("Latest success", rendered)
        self.assertIn("success", rendered)
        self.assertIn("Run outcomes", rendered)
        self.assertIn("Working tree", rendered)
        self.assertLess(rendered.index("Pending receipts"), rendered.index("Working tree"))
        self.assertNotIn('"dirty":', rendered)
        self.assertNotIn(SENTINEL, rendered)
        self.assertNotIn("meeting-SECRET", rendered)
        self.assertNotIn(str(self.root), rendered)

    def test_wizard_marks_pending_counts_as_unverified(self) -> None:
        self.init()
        capture(self.root, "Approved summary", [])
        self.write("knowledge/inbox/meeting.txt", SENTINEL + " minutes\n")
        self.private_file(
            ".projectbrain-private/inbox/journal.json",
            ("{malformed " + SENTINEL).encode("utf-8"),
        )

        code, payload, err = self.json_cli("status")
        self.assertEqual(code, 0, err)
        self.assertFalse(payload["inbox_complete"])
        self.assertFalse(payload["pending_receipts_exact"])
        self.assertFalse(payload["raw_drops_exact"])
        self.assertEqual(payload["pending_receipts"], 1)
        self.assertEqual(payload["raw_drops"], 1)
        rendered = self.inspect_output()
        self.assertIn("Pending receipts", rendered)
        self.assertIn("Raw drops (pending)", rendered)
        self.assertIn("unverified", rendered)
        self.assertIn("inbox journal is unavailable", rendered)
        self.assertNotIn(SENTINEL, rendered)
        self.assertNotIn(str(self.root), rendered)

    def test_blocked_count_is_a_lower_bound_when_the_scan_is_incomplete(self) -> None:
        self.write(".projectbrain.toml", f'version = [{SENTINEL}\n')

        code, payload, err = self.json_cli("status")
        self.assertEqual(code, 0, err)
        self.assertFalse(payload["blocked_inputs_exact"])
        rendered = self.inspect_output()
        self.assertIn("Blocked inputs", rendered)
        self.assertIn("unverified: lower bound", rendered)
        self.assertIn("project configuration is unavailable", rendered)
        self.assertNotIn(SENTINEL, rendered)

    def test_blocked_count_is_exact_when_only_the_journal_is_unavailable(self) -> None:
        self.init()
        self.ignore_private_storage()
        self.write("knowledge/inbox/data.json", '{"x": "unsupported"}\n')
        self.private_file(
            ".projectbrain-private/inbox/journal.json",
            ("{malformed " + SENTINEL).encode("utf-8"),
        )

        code, payload, err = self.json_cli("status")
        self.assertEqual(code, 0, err)
        self.assertEqual(payload["blocked_inputs"], 1)
        self.assertTrue(payload["blocked_inputs_exact"])
        self.assertFalse(payload["inbox_complete"])
        self.assertEqual(payload["inbox_reason"], "inbox journal is unavailable")
        rendered = self.inspect_output()
        self.assertIn("Blocked inputs", rendered)
        self.assertNotIn("lower bound", rendered)
        self.assertNotIn(SENTINEL, rendered)

    def test_status_never_names_a_branch_or_an_upstream(self) -> None:
        self.init()
        self.write("tracked.txt", "one\n")

        def git(*args: str) -> None:
            subprocess.run(
                ["git", *args],
                cwd=self.root,
                check=True,
                capture_output=True,
            )

        git("add", "tracked.txt")
        git(
            "-c", "user.email=test@example.invalid",
            "-c", "user.name=Test",
            "commit", "-qm", "initial",
        )
        git("checkout", "-qb", "secret-branch-name")
        git("update-ref", "refs/remotes/origin/main", "HEAD")
        git("config", "branch.secret-branch-name.remote", "origin")
        git("config", "branch.secret-branch-name.merge", "refs/heads/main")
        git(
            "config", "remote.origin.fetch",
            "+refs/heads/*:refs/remotes/origin/*",
        )

        code, payload, err = self.json_cli("status")
        self.assertEqual(code, 0, err)
        git_payload = payload["git"]
        assert isinstance(git_payload, dict)
        self.assertTrue(git_payload["available"])
        self.assertTrue(git_payload["has_upstream"])
        self.assertNotIn("upstream", git_payload)
        output = json.dumps(payload)
        self.assertNotIn("secret-branch-name", output)
        self.assertNotIn("origin/main", output)
        rendered = self.inspect_output()
        self.assertIn("Upstream tracking", rendered)
        self.assertNotIn("secret-branch-name", rendered)
        self.assertNotIn("origin/main", rendered)

    def test_status_does_not_run_a_configured_fsmonitor_hook(self) -> None:
        self.init()
        marker = self.base / "fsmonitor-ran"
        script = self.base / "fsmonitor.sh"
        script.write_text(
            "#!/bin/sh\n"
            f"printf ran >> '{marker}'\n"
            "printf 'version 1\\n'\n"
            "printf '\\0'\n",
            encoding="utf-8",
        )
        script.chmod(0o755)
        subprocess.run(
            ["git", "config", "core.fsmonitor", str(script)],
            cwd=self.root,
            check=True,
            capture_output=True,
        )

        code, payload, err = self.json_cli("status")
        self.assertEqual(code, 0, err)
        git_payload = payload["git"]
        assert isinstance(git_payload, dict)
        self.assertTrue(git_payload["available"])
        self.assertFalse(marker.exists(), "the status report ran the hook")

    def test_run_history_ignores_ambient_git_redirection(self) -> None:
        self.init()
        self.record(outcome="success", duration_ms=120, started_at_ms=BASE_MS)
        other = self.base / "other"
        other.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=other, check=True)

        with patch.dict(
            os.environ,
            {
                "GIT_DIR": str(other / ".git"),
                "GIT_WORK_TREE": str(other),
            },
        ):
            report = status_report(self.root)
            self.assertEqual(os.environ["GIT_DIR"], str(other / ".git"))

        runs = report["runs"]
        assert isinstance(runs, dict)
        self.assertTrue(runs["available"])
        self.assertEqual(runs["latest_attempt"]["outcome"], "success")


class EstimateBasisLabelTests(StatusCliCase):
    def test_unreadable_history_is_not_reported_as_an_incomplete_basis(self) -> None:
        self.init()
        capture(self.root, "Approved summary", [])
        state = self.state_dir()
        state.mkdir(mode=0o700)
        history = state / "run-history.json"
        history.write_text("{malformed " + SENTINEL, encoding="utf-8")
        os.chmod(history, 0o600)

        code, payload, err = self.json_cli("status")
        self.assertEqual(code, 0, err)
        estimate = payload["runs"]["estimate"]
        assert isinstance(estimate, dict)
        self.assertEqual(estimate["status"], "unavailable")
        self.assertNotIn("reason", estimate)
        rendered = self.inspect_output()
        self.assertIn("unknown (history unavailable", rendered)
        self.assertNotIn("inbox counts incomplete", rendered)
        self.assertNotIn(SENTINEL, rendered)

    def test_incomplete_inbox_basis_is_not_reported_as_an_unreadable_history(self) -> None:
        self.init()
        self.ignore_private_storage()
        capture(self.root, "Approved summary", [])
        for index, duration in enumerate((100, 200, 300, 400, 500)):
            self.record(
                outcome="success",
                scope="inbox",
                input_count=1,
                duration_ms=duration,
                started_at_ms=BASE_MS + index * 1_000,
            )
        self.private_file(
            ".projectbrain-private/inbox/journal.json",
            ("{malformed " + SENTINEL).encode("utf-8"),
        )

        code, payload, err = self.json_cli("status")
        self.assertEqual(code, 0, err)
        runs = payload["runs"]
        assert isinstance(runs, dict)
        estimate = runs["estimate"]
        assert isinstance(estimate, dict)
        self.assertEqual(estimate["status"], "unavailable")
        self.assertEqual(estimate["reason"], "inbox counts incomplete")
        rendered = self.inspect_output()
        self.assertIn("unknown (inbox counts incomplete", rendered)
        self.assertNotIn("history unavailable", rendered)
        self.assertNotIn("100-500", rendered)
        self.assertNotIn(SENTINEL, rendered)


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

import json
import os
import signal
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from projectbrain import ingestion
from projectbrain import knowledge_status as knowledge_status_module
from projectbrain.inbox_journal import (
    ReviewEvidence,
    acknowledge_input,
    archive_acknowledged,
    begin_processing,
    journal_input,
)
from projectbrain.ingestion import (
    LOCAL_DESTINATION,
    InboxPreflight,
    InputApproval,
    classify_inbox,
    stage_raw_input,
)
from projectbrain.knowledge_status import (
    DEFINITIONS,
    KnowledgeStatus,
    _git_report,
    knowledge_status,
    status_report,
)
from projectbrain.repository import Config, capture, initialize

SENTINEL = "RAW-PRIVATE-SENTINEL"


class KnowledgeStatusCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.root = self.base / "repo"
        self.root.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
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

    def snapshot(self) -> dict[str, bytes]:
        result: dict[str, bytes] = {}
        for directory, dirs, files in os.walk(self.root):
            base = Path(directory)
            dirs[:] = sorted(name for name in dirs if name != ".git")
            for name in sorted(files):
                path = base / name
                result[path.relative_to(self.root).as_posix()] = path.read_bytes()
        return result

    def git(self, *args: str) -> str:
        result = subprocess.run(
            ["git", *args],
            cwd=self.root,
            check=True,
            text=True,
            capture_output=True,
        )
        return result.stdout.strip()

    def ignore_private_storage(self) -> None:
        self.write(".gitignore", ".projectbrain-private/\n")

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

    def inbox_item(self, path: Path) -> object:
        relative = path.relative_to(self.root).as_posix()
        scan = classify_inbox(self.root, Config())
        return next(item for item in scan.inputs if item.path == relative)

    def acknowledge_receipt(self, path: Path) -> object:
        self.ignore_private_storage()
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
        return item

    def archive_raw(self, path: Path) -> object:
        self.ignore_private_storage()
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
        return item


class EmptyAndMixedTests(KnowledgeStatusCase):
    def test_empty_project_reports_zeros_and_creates_nothing(self) -> None:
        self.root = self.base / "uninitialized"
        self.root.mkdir()
        before = self.snapshot()
        result = knowledge_status(self.root)
        self.assertEqual(
            result.manifest(),
            {
                "pending_receipts": 0,
                "raw_drops": 0,
                "blocked_inputs": 0,
                "canonical_pages": 0,
                "catalog_records": 0,
                "folders": 0,
                "inbox_complete": True,
                "inbox_reason": "",
                "knowledge_complete": True,
                "knowledge_reason": "",
                "pending_receipts_exact": True,
                "raw_drops_exact": True,
                "blocked_inputs_exact": True,
            },
        )
        self.assertEqual(self.snapshot(), before)
        self.assertFalse((self.root / ".projectbrain-private").exists())

    def test_initialized_empty_project_reports_zeros(self) -> None:
        result = knowledge_status(self.root, Config())
        self.assertEqual(result.pending_receipts, 0)
        self.assertEqual(result.raw_drops, 0)
        self.assertEqual(result.blocked_inputs, 0)
        self.assertEqual(result.canonical_pages, 0)
        self.assertEqual(result.catalog_records, 0)
        self.assertEqual(result.folders, 0)
        self.assertTrue(result.inbox_complete)
        self.assertTrue(result.knowledge_complete)

    def test_mixed_valid_and_blocked_counts_are_distinct(self) -> None:
        receipt = capture(self.root, "Approved summary", [])
        processed = capture(self.root, "Processed summary", [])
        processed.write_text(
            processed.read_text(encoding="utf-8").replace(
                "status: pending", "status: processed"
            ),
            encoding="utf-8",
        )
        self.assertTrue(receipt.exists())
        self.write("knowledge/inbox/meeting.txt", SENTINEL + " minutes\n")
        self.write_bytes(
            "knowledge/inbox/binary.txt", b"\xff\xfe\x00not utf8\n"
        )
        self.write(
            "knowledge/inbox/capture-deadbeef-0000-4000-8000-000000000000.md",
            "---\ntitle: Broken receipt\ntype: capture\nstatus: pending\n---\nbody\n",
        )
        self.write("knowledge/inbox/data.json", '{"raw": "unsupported"}\n')

        self.page("knowledge/overview.md", "overview", page_type="overview")
        self.page("knowledge/concepts/retention.md", "retention")
        self.page(
            "knowledge/sources/not-a-catalog-record.md",
            "source-overview",
            page_type="overview",
        )
        self.write(
            "knowledge/sources/record.md",
            "---\n"
            "id: source-catalog-record-01\n"
            "title: Reviewed source record\n"
            "type: concept\n"
            "status: current\n"
            "kind: meeting\n"
            "date: unknown\n"
            "participants: unknown\n"
            "summary: Sanitized summary.\n"
            "---\n\n# Source record\n",
        )
        self.write("knowledge/broken.md", "missing frontmatter\n")
        self.page("knowledge/node_modules/ignored.md", "ignored", page_type="overview")
        self.page("knowledge/public/generated.md", "generated", page_type="overview")
        self.page("knowledge/credentials/secret.md", "secret", page_type="overview")
        self.write("knowledge/notes.txt", "not a canonical page\n")

        result = knowledge_status(self.root, Config())
        self.assertEqual(result.pending_receipts, 1)
        self.assertEqual(result.raw_drops, 1)
        self.assertEqual(result.blocked_inputs, 3)
        self.assertEqual(result.canonical_pages, 3)
        self.assertEqual(result.catalog_records, 1)
        self.assertEqual(result.folders, 2)
        self.assertTrue(result.inbox_complete)
        self.assertTrue(result.knowledge_complete)
        self.assertTrue(all(definition for definition in DEFINITIONS.values()))

    def test_malformed_data_is_not_counted(self) -> None:
        capture(self.root, "Approved summary", [])
        self.write(
            "knowledge/inbox/capture-deadbeef-0000-4000-8000-000000000001.md",
            "no frontmatter\n",
        )
        self.write("knowledge/bad.md", "missing frontmatter\n")
        self.page("knowledge/bad-type.md", "bad-type", page_type="unknown-type")
        self.page("knowledge/bad-status.md", "bad-status", status="done")
        self.page("knowledge/bad-id.md", "UPPERCASE")
        self.write(
            "knowledge/bad-catalog.md",
            "---\nid: source-missing-status\ntitle: Broken\ntype: concept\n---\nbody\n",
        )
        self.write_bytes("knowledge/binary.md", b"\xff\xfe\x00not utf8\n")

        result = knowledge_status(self.root, Config())
        self.assertEqual(result.pending_receipts, 1)
        self.assertEqual(result.raw_drops, 0)
        self.assertEqual(result.blocked_inputs, 1)
        self.assertEqual(result.canonical_pages, 0)
        self.assertEqual(result.catalog_records, 0)
        self.assertEqual(result.folders, 0)
        self.assertTrue(result.inbox_complete)
        self.assertFalse(result.knowledge_complete)
        self.assertTrue(result.knowledge_reason)

    def test_raw_content_and_names_never_leak(self) -> None:
        capture(self.root, SENTINEL + " approved summary", [])
        self.write("knowledge/inbox/meeting-private-name.txt", SENTINEL + " minutes\n")
        self.page(
            "knowledge/overview.md", "overview", page_type="overview",
            body=SENTINEL + "\n",
        )

        result = knowledge_status(self.root, Config())
        rendered = "\n".join(
            (
                repr(result),
                str(result),
                json.dumps(result.manifest(), sort_keys=True),
            )
        )
        self.assertNotIn(SENTINEL, rendered)
        self.assertNotIn(str(self.root), rendered)
        self.assertNotIn("meeting-private-name.txt", rendered)
        self.assertNotIn("overview.md", rendered)


class SafetyTests(KnowledgeStatusCase):
    def test_symlinks_are_not_followed_and_siblings_are_still_counted(self) -> None:
        outside = self.base / "outside"
        outside.mkdir()
        (outside / "secret.md").write_text(
            "---\nid: outside\ntitle: Outside\ntype: concept\n"
            "status: current\n---\nOUTSIDE-SENTINEL\n",
            encoding="utf-8",
        )
        nested = outside / "nested"
        nested.mkdir()
        (nested / "page.md").write_text(
            "---\nid: outside-nested\ntitle: Outside\ntype: concept\n"
            "status: current\n---\nOUTSIDE-SENTINEL\n",
            encoding="utf-8",
        )
        (self.root / "knowledge").mkdir(exist_ok=True)
        (self.root / "knowledge/00-link.md").symlink_to(outside / "secret.md")
        (self.root / "knowledge/linked-dir").symlink_to(
            nested, target_is_directory=True
        )
        (self.root / "knowledge/inbox/leak.txt").symlink_to(outside / "secret.md")
        self.page("knowledge/overview.md", "overview", page_type="overview")

        result = knowledge_status(self.root, Config())
        self.assertEqual(result.canonical_pages, 1)
        self.assertEqual(result.catalog_records, 0)
        self.assertEqual(result.folders, 0)
        self.assertEqual(result.blocked_inputs, 1)
        self.assertEqual(result.pending_receipts, 0)
        self.assertEqual(result.raw_drops, 0)
        self.assertTrue(result.inbox_complete)
        self.assertFalse(result.knowledge_complete)
        self.assertNotIn("OUTSIDE-SENTINEL", repr(result))
        self.assertNotIn("OUTSIDE-SENTINEL", json.dumps(result.manifest()))

    def test_status_is_read_only_and_ignores_private_run_state(self) -> None:
        capture(self.root, "Approved summary", [])
        self.write("knowledge/inbox/meeting.txt", SENTINEL + " minutes\n")
        self.page("knowledge/concepts/retention.md", "retention")
        journal = self.root / ".projectbrain-private/inbox/journal.json"
        journal.parent.mkdir(parents=True)
        journal.write_text("{malformed journal " + SENTINEL, encoding="utf-8")
        before = self.snapshot()

        result = knowledge_status(self.root, Config())
        self.assertEqual(result.pending_receipts, 1)
        self.assertEqual(result.raw_drops, 1)
        self.assertEqual(result.canonical_pages, 1)
        self.assertFalse(result.inbox_complete)
        self.assertEqual(result.inbox_reason, "inbox journal is unavailable")
        self.assertEqual(self.snapshot(), before)
        self.assertNotIn("run", json.dumps(result.manifest()))

    def test_no_harness_or_subprocess_is_invoked(self) -> None:
        capture(self.root, "Approved summary", [])
        self.write("knowledge/inbox/meeting.txt", SENTINEL + " minutes\n")
        binary = self.base / "bin"
        binary.mkdir()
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
        with patch(
            "subprocess.run", side_effect=AssertionError("subprocess.run invoked")
        ) as run, patch(
            "subprocess.Popen", side_effect=AssertionError("subprocess.Popen invoked")
        ) as popen:
            result = knowledge_status(self.root, Config())
        self.assertEqual(result.pending_receipts, 1)
        self.assertEqual(result.raw_drops, 1)
        run.assert_not_called()
        popen.assert_not_called()
        self.assertFalse(marker.exists())

    def test_malformed_config_fails_gracefully_without_leaking_content(self) -> None:
        self.write(".projectbrain.toml", f'version = [{SENTINEL}\n')
        result = knowledge_status(self.root)
        self.assertFalse(result.inbox_complete)
        self.assertFalse(result.knowledge_complete)
        self.assertEqual(result.inbox_reason, "project configuration is unavailable")
        self.assertEqual(result.knowledge_reason, "project configuration is unavailable")
        rendered = repr(result) + json.dumps(result.manifest())
        self.assertNotIn(SENTINEL, rendered)
        self.assertNotIn(str(self.root), rendered)


class UnscannedProjectTests(KnowledgeStatusCase):
    """A project the report cannot scan is never a complete empty project."""

    def assert_nothing_is_exact(self, result: KnowledgeStatus) -> None:
        self.assertEqual(result.pending_receipts, 0)
        self.assertEqual(result.raw_drops, 0)
        self.assertEqual(result.blocked_inputs, 0)
        self.assertFalse(result.pending_receipts_exact)
        self.assertFalse(result.raw_drops_exact)
        self.assertFalse(result.blocked_inputs_exact)
        self.assertFalse(result.inbox_complete)
        self.assertFalse(result.knowledge_complete)

    def test_unsupported_traversal_counts_nothing_and_is_never_exact(self) -> None:
        capture(self.root, "Approved summary", [])
        self.write("knowledge/inbox/data.json", '{"x": "unsupported"}\n')

        with patch(
            "projectbrain.knowledge_status._secure_io_supported",
            return_value=False,
        ):
            result = knowledge_status(self.root, Config())
            report = status_report(self.root, Config())

        self.assert_nothing_is_exact(result)
        self.assertEqual(
            result.inbox_reason, "secure filesystem traversal is unsupported"
        )
        self.assertEqual(
            result.knowledge_reason, "secure filesystem traversal is unsupported"
        )
        self.assertFalse(report["pending_receipts_exact"])
        self.assertFalse(report["raw_drops_exact"])
        self.assertFalse(report["blocked_inputs_exact"])

    def test_unavailable_configuration_counts_nothing_and_is_never_exact(
        self,
    ) -> None:
        self.write(".projectbrain.toml", f'version = [{SENTINEL}\n')

        result = knowledge_status(self.root)
        report = status_report(self.root)

        self.assert_nothing_is_exact(result)
        self.assertEqual(result.inbox_reason, "project configuration is unavailable")
        self.assertFalse(report["pending_receipts_exact"])
        self.assertFalse(report["raw_drops_exact"])
        self.assertFalse(report["blocked_inputs_exact"])

    def test_missing_root_counts_nothing_and_is_never_exact(self) -> None:
        missing = self.base / "missing-root"

        result = knowledge_status(missing)
        report = status_report(missing)

        self.assert_nothing_is_exact(result)
        self.assertEqual(result.inbox_reason, "repository root is missing")
        self.assertFalse(report["pending_receipts_exact"])
        self.assertFalse(report["raw_drops_exact"])
        self.assertFalse(report["blocked_inputs_exact"])

    def test_unavailable_root_counts_nothing_and_is_never_exact(self) -> None:
        with patch(
            "projectbrain.knowledge_status._open_root",
            return_value=(None, "inaccessible"),
        ):
            result = knowledge_status(self.root, Config())
        self.assert_nothing_is_exact(result)
        self.assertEqual(result.inbox_reason, "repository root is unavailable")


class MissingRootAndInboxTests(KnowledgeStatusCase):
    def test_missing_root_is_incomplete_not_empty(self) -> None:
        missing = self.base / "missing-root"
        result = knowledge_status(missing)
        self.assertEqual(result.pending_receipts, 0)
        self.assertEqual(result.raw_drops, 0)
        self.assertFalse(result.inbox_complete)
        self.assertFalse(result.knowledge_complete)
        self.assertEqual(result.inbox_reason, "repository root is missing")
        self.assertEqual(result.knowledge_reason, "repository root is missing")
        self.assertFalse(missing.exists())
        report = status_report(missing)
        self.assertFalse(report["inbox_complete"])
        runs = report["runs"]
        assert isinstance(runs, dict)
        estimate = runs["estimate"]
        assert isinstance(estimate, dict)
        self.assertEqual(estimate["status"], "unavailable")
        self.assertNotIn("min_ms", estimate)
        self.assertNotIn("max_ms", estimate)
        git = report["git"]
        assert isinstance(git, dict)
        self.assertFalse(git["available"])

    def test_incomplete_inbox_classification_is_reported_incomplete(self) -> None:
        capture(self.root, "Approved summary", [])
        item = self.inbox_item(
            self.root / "knowledge/inbox" / self.receipt_name()
        )
        incomplete = InboxPreflight(
            inputs=(item,),
            complete=False,
            truncated=True,
            reason="inbox entry limit reached",
        )
        with patch(
            "projectbrain.knowledge_status.classify_inbox",
            return_value=incomplete,
        ):
            result = knowledge_status(self.root, Config())
        self.assertFalse(result.inbox_complete)
        self.assertEqual(result.inbox_reason, "inbox entry limit reached")
        self.assertEqual(result.pending_receipts, 1)

    def receipt_name(self) -> str:
        inbox = self.root / "knowledge/inbox"
        names = sorted(
            path.name
            for path in inbox.iterdir()
            if path.name.startswith("capture-")
        )
        self.assertEqual(len(names), 1)
        return names[0]

    def test_bounded_inbox_listing_is_documented(self) -> None:
        doc = knowledge_status_module.__doc__ or ""
        self.assertIn("os.scandir", doc)
        self.assertIn("ingestion.classify_inbox", doc)


class CountExactnessTests(KnowledgeStatusCase):
    def receipt_name(self) -> str:
        inbox = self.root / "knowledge/inbox"
        names = sorted(
            path.name
            for path in inbox.iterdir()
            if path.name.startswith("capture-")
        )
        self.assertEqual(len(names), 1)
        return names[0]

    def test_complete_basis_marks_the_pending_counts_as_exact(self) -> None:
        capture(self.root, "Approved summary", [])
        self.write("knowledge/inbox/meeting.txt", SENTINEL + " minutes\n")

        result = knowledge_status(self.root, Config())
        self.assertTrue(result.inbox_complete)
        self.assertTrue(result.pending_receipts_exact)
        self.assertTrue(result.raw_drops_exact)
        report = status_report(self.root, Config())
        self.assertTrue(report["pending_receipts_exact"])
        self.assertTrue(report["raw_drops_exact"])

    def test_unavailable_journal_marks_the_pending_counts_as_not_exact(
        self,
    ) -> None:
        capture(self.root, "Approved summary", [])
        self.write("knowledge/inbox/meeting.txt", SENTINEL + " minutes\n")
        self.private_file(
            ".projectbrain-private/inbox/journal.json",
            ("{malformed " + SENTINEL).encode("utf-8"),
        )

        result = knowledge_status(self.root, Config())
        self.assertFalse(result.inbox_complete)
        self.assertEqual(result.inbox_reason, "inbox journal is unavailable")
        self.assertFalse(result.pending_receipts_exact)
        self.assertFalse(result.raw_drops_exact)
        self.assertEqual(result.pending_receipts, 1)
        self.assertEqual(result.raw_drops, 1)
        report = status_report(self.root, Config())
        self.assertFalse(report["pending_receipts_exact"])
        self.assertFalse(report["raw_drops_exact"])
        self.assertEqual(report["pending_receipts"], 1)
        estimate = report["runs"]["estimate"]
        assert isinstance(estimate, dict)
        self.assertFalse(estimate["input_count_exact"])

    def test_truncated_scan_marks_the_pending_counts_as_not_exact(self) -> None:
        capture(self.root, "Approved summary", [])
        item = self.inbox_item(
            self.root / "knowledge/inbox" / self.receipt_name()
        )
        truncated = InboxPreflight(
            inputs=(item,),
            complete=False,
            truncated=True,
            reason="inbox entry limit reached",
        )
        with patch(
            "projectbrain.knowledge_status.classify_inbox",
            return_value=truncated,
        ):
            result = knowledge_status(self.root, Config())
        self.assertFalse(result.inbox_complete)
        self.assertEqual(result.inbox_reason, "inbox entry limit reached")
        self.assertFalse(result.pending_receipts_exact)
        self.assertFalse(result.raw_drops_exact)
        self.assertEqual(result.pending_receipts, 1)

    def test_truncated_partial_counts_are_documented_as_order_dependent(
        self,
    ) -> None:
        doc = knowledge_status_module.__doc__ or ""
        self.assertIn("enumeration order", doc)
        self.assertIn("pending_receipts_exact", doc)
        self.assertIn("raw_drops_exact", doc)
        self.assertIn("blocked_inputs_exact", doc)
        self.assertIn(
            "enumeration order",
            DEFINITIONS["blocked_inputs"],
        )

    def test_truncated_scan_marks_the_blocked_count_as_a_lower_bound(self) -> None:
        self.write("knowledge/inbox/data.json", '{"x": "unsupported"}\n')
        blocked_item = self.inbox_item(self.root / "knowledge/inbox/data.json")
        truncated = InboxPreflight(
            inputs=(blocked_item,),
            complete=False,
            truncated=True,
            reason="inbox entry limit reached",
        )
        with patch(
            "projectbrain.knowledge_status.classify_inbox",
            return_value=truncated,
        ):
            result = knowledge_status(self.root, Config())
            report = status_report(self.root, Config())
        self.assertEqual(result.blocked_inputs, 1)
        self.assertFalse(result.blocked_inputs_exact)
        self.assertFalse(report["blocked_inputs_exact"])

    def test_unavailable_journal_keeps_the_blocked_count_exact(self) -> None:
        self.write("knowledge/inbox/data.json", '{"x": "unsupported"}\n')
        self.private_file(
            ".projectbrain-private/inbox/journal.json",
            ("{malformed " + SENTINEL).encode("utf-8"),
        )

        result = knowledge_status(self.root, Config())
        report = status_report(self.root, Config())

        self.assertEqual(result.blocked_inputs, 1)
        self.assertTrue(result.blocked_inputs_exact)
        self.assertFalse(result.pending_receipts_exact)
        self.assertTrue(report["blocked_inputs_exact"])
        self.assertFalse(report["pending_receipts_exact"])


class GitPrivacyTests(KnowledgeStatusCase):
    def initial_commit(self) -> None:
        self.write("tracked.txt", "one\n")
        self.git("add", "tracked.txt")
        self.git(
            "-c", "user.email=test@example.invalid",
            "-c", "user.name=Test",
            "commit", "-qm", "initial",
        )

    def test_status_never_names_a_branch_or_an_upstream(self) -> None:
        self.initial_commit()
        self.git("checkout", "-qb", "secret-branch-name")
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.git("config", "branch.secret-branch-name.remote", "origin")
        self.git(
            "config", "branch.secret-branch-name.merge", "refs/heads/main"
        )
        self.git(
            "config", "remote.origin.fetch",
            "+refs/heads/*:refs/remotes/origin/*",
        )

        report = _git_report(self.root)
        self.assertTrue(report["available"])
        self.assertNotIn("upstream", report)
        self.assertIs(report["has_upstream"], True)
        rendered = json.dumps(report, sort_keys=True)
        self.assertNotIn("secret-branch-name", rendered)
        self.assertNotIn("origin/main", rendered)
        self.assertNotIn("origin", rendered)

    def test_status_without_an_upstream_reports_no_tracking_ref(self) -> None:
        self.initial_commit()

        report = _git_report(self.root)
        self.assertTrue(report["available"])
        self.assertIs(report["has_upstream"], False)
        self.assertNotIn("upstream", report)

    def test_status_never_asks_git_for_a_ref_name(self) -> None:
        self.initial_commit()
        self.git("checkout", "-qb", "secret-branch-name")
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.git("config", "branch.secret-branch-name.remote", "origin")
        self.git("config", "branch.secret-branch-name.merge", "refs/heads/main")
        self.git(
            "config", "remote.origin.fetch",
            "+refs/heads/*:refs/remotes/origin/*",
        )
        real_read = knowledge_status_module._git_read
        calls: list[list[str]] = []

        def spy(root: Path, args: list[str]) -> tuple[int, str] | None:
            calls.append(list(args))
            return real_read(root, args)

        with patch(
            "projectbrain.knowledge_status._git_read", side_effect=spy
        ):
            report = _git_report(self.root)
        self.assertTrue(report["available"])
        self.assertTrue(calls)
        for args in calls:
            self.assertNotIn("--abbrev-ref", args)
            self.assertNotIn("--symbolic-full-name", args)


class GitEnvironmentTests(KnowledgeStatusCase):
    def other_repository(self) -> Path:
        other = self.base / "other"
        other.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=other, check=True)
        return other

    def test_git_environment_drops_redirection_without_changing_the_process(
        self,
    ) -> None:
        redirected = {
            "GIT_DIR": "/tmp/pb-fixture/elsewhere/.git",
            "GIT_WORK_TREE": "/tmp/pb-fixture/elsewhere",
            "GIT_INDEX_FILE": "/tmp/pb-fixture/elsewhere/index",
            "GIT_OBJECT_DIRECTORY": "/tmp/pb-fixture/elsewhere/objects",
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "core.fsmonitor",
            "GIT_CONFIG_VALUE_0": "/bin/false",
        }
        with patch.dict(os.environ, redirected):
            environment = ingestion.git_environment()
            for name in redirected:
                self.assertNotIn(name, environment)
            self.assertEqual(os.environ["GIT_DIR"], redirected["GIT_DIR"])
            self.assertEqual(
                os.environ["GIT_WORK_TREE"], redirected["GIT_WORK_TREE"]
            )
        self.assertIn("PATH", environment)
        self.assertEqual(environment["GIT_OPTIONAL_LOCKS"], "0")
        self.assertNotIn("GIT_DIR", os.environ)

    def test_the_git_environment_isolates_global_and_system_configuration(
        self,
    ) -> None:
        redirected = {
            "GIT_DIR": "/tmp/pb-fixture/elsewhere/.git",
            "GIT_WORK_TREE": "/tmp/pb-fixture/elsewhere",
            "GIT_INDEX_FILE": "/tmp/pb-fixture/elsewhere/index",
            "GIT_OBJECT_DIRECTORY": "/tmp/pb-fixture/elsewhere/objects",
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "core.fsmonitor",
            "GIT_CONFIG_VALUE_0": "/bin/false",
        }
        with patch.dict(os.environ, redirected):
            environment = knowledge_status_module._git_environment()
            for name in redirected:
                self.assertNotIn(name, environment)
            self.assertEqual(os.environ["GIT_DIR"], redirected["GIT_DIR"])
        self.assertEqual(environment["GIT_CONFIG_GLOBAL"], os.devnull)
        self.assertEqual(environment["GIT_CONFIG_SYSTEM"], os.devnull)
        self.assertEqual(environment["GIT_CONFIG_NOSYSTEM"], "1")
        self.assertEqual(environment["GIT_OPTIONAL_LOCKS"], "0")
        self.assertEqual(environment["GIT_TERMINAL_PROMPT"], "0")
        self.assertEqual(environment["LC_ALL"], "C")

    def test_journal_lookup_ignores_ambient_git_redirection(self) -> None:
        receipt = capture(self.root, "Approved summary", [])
        self.acknowledge_receipt(receipt)
        other = self.other_repository()

        with patch.dict(
            os.environ,
            {
                "GIT_DIR": str(other / ".git"),
                "GIT_WORK_TREE": str(other),
            },
        ):
            result = knowledge_status(self.root, Config())
            self.assertEqual(
                os.environ["GIT_DIR"], str(other / ".git")
            )
        self.assertTrue(result.inbox_complete)
        self.assertEqual(result.inbox_reason, "")
        self.assertEqual(result.pending_receipts, 0)
        self.assertTrue(result.pending_receipts_exact)


class JournalExclusionTests(KnowledgeStatusCase):
    def test_acknowledged_receipt_exact_version_is_excluded(self) -> None:
        receipt = capture(self.root, "Approved summary", [])
        self.acknowledge_receipt(receipt)
        reader = capture(self.root, "Still pending", [])
        self.ignore_private_storage()
        before = self.snapshot()

        result = knowledge_status(self.root, Config())
        self.assertEqual(result.pending_receipts, 1)
        self.assertTrue(result.inbox_complete)
        self.assertEqual(self.snapshot(), before)

        receipt.write_text(
            receipt.read_text(encoding="utf-8") + "\nchanged version\n",
            encoding="utf-8",
        )
        changed = knowledge_status(self.root, Config())
        self.assertEqual(changed.pending_receipts, 2)
        self.assertTrue(changed.inbox_complete)
        self.assertTrue(reader.exists())

    def test_archived_raw_exact_version_is_excluded_and_changed_stays(self) -> None:
        raw = self.write(
            "knowledge/inbox/meeting.txt", SENTINEL + " minutes\n"
        )
        self.archive_raw(raw)
        before = self.snapshot()

        result = knowledge_status(self.root, Config())
        self.assertEqual(result.raw_drops, 0)
        self.assertTrue(result.inbox_complete)
        self.assertEqual(self.snapshot(), before)
        self.assertTrue(raw.exists())

        raw.write_text(SENTINEL + " changed minutes\n", encoding="utf-8")
        changed = knowledge_status(self.root, Config())
        self.assertEqual(changed.raw_drops, 1)
        self.assertTrue(changed.inbox_complete)

    def test_malformed_and_inaccessible_journal_mark_incomplete(self) -> None:
        capture(self.root, "Approved summary", [])
        self.write(
            "knowledge/inbox/meeting.txt", SENTINEL + " minutes\n"
        )
        journal = self.private_file(
            ".projectbrain-private/inbox/journal.json",
            ("{malformed " + SENTINEL).encode("utf-8"),
        )
        before = self.snapshot()
        result = knowledge_status(self.root, Config())
        self.assertFalse(result.inbox_complete)
        self.assertEqual(result.inbox_reason, "inbox journal is unavailable")
        self.assertEqual(self.snapshot(), before)
        rendered = repr(result) + json.dumps(result.manifest(), sort_keys=True)
        self.assertNotIn(SENTINEL, rendered)
        self.assertNotIn(str(self.root), rendered)
        self.assertNotIn("journal.json", rendered)
        self.assertTrue(journal.is_file())

        journal.unlink()
        journal.symlink_to(self.base / "missing-journal-target")
        symlinked = knowledge_status(self.root, Config())
        self.assertFalse(symlinked.inbox_complete)
        self.assertEqual(symlinked.inbox_reason, "inbox journal is unavailable")


class GitSafetyTests(KnowledgeStatusCase):
    def initial_commit(self) -> None:
        self.write("tracked.txt", "one\n")
        self.git("add", "tracked.txt")
        self.git(
            "-c", "user.email=test@example.invalid",
            "-c", "user.name=Test",
            "commit", "-qm", "initial",
        )

    def test_repo_config_fsmonitor_is_not_executed_and_local_facts_remain(self) -> None:
        self.initial_commit()
        script = self.base / "fsmonitor.sh"
        marker = self.base / "fsmonitor-ran"
        script.write_text(
            "#!/bin/sh\n"
            f"printf ran >> {marker}\n"
            "printf 'version 1\\n'\n"
            "printf '\\0'\n",
            encoding="utf-8",
        )
        script.chmod(0o755)
        self.git("config", "core.fsmonitor", str(script))
        self.write("dirty.txt", "two\n")
        subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=self.root,
            check=True,
            capture_output=True,
        )
        self.assertTrue(marker.exists())
        marker.unlink()

        report = _git_report(self.root)
        self.assertTrue(report["available"])
        self.assertTrue(report["dirty"])
        self.assertIsInstance(report["head"], str)
        self.assertFalse(marker.exists())
        self.assertNotIn(str(self.root), json.dumps(report))

    def test_no_hook_named_after_the_disabled_value_is_executed(self) -> None:
        # Git 2.35.1 and earlier read the boolean values of core.fsmonitor
        # as hook pathnames, so a hook named after the value would run.
        self.initial_commit()
        hook = self.root / ".git" / "hooks" / "false"
        marker = self.base / "false-hook-ran"
        hook.write_text(
            "#!/bin/sh\n" f"printf ran >> '{marker}'\n", encoding="utf-8"
        )
        hook.chmod(0o755)

        report = _git_report(self.root)
        self.assertTrue(report["available"])
        self.assertFalse(marker.exists())

    def test_the_git_command_line_disables_fsmonitor_for_every_git_version(
        self,
    ) -> None:
        self.initial_commit()
        commands: list[list[str]] = []
        real_popen = subprocess.Popen

        def spy(command, *args, **kwargs):
            commands.append(list(command))
            return real_popen(command, *args, **kwargs)

        with patch.object(knowledge_status_module.subprocess, "Popen", spy):
            report = _git_report(self.root)
        self.assertTrue(report["available"])
        self.assertTrue(commands)
        for command in commands:
            self.assertIn("core.fsmonitor=", command)
            self.assertNotIn("core.fsmonitor=false", command)

    def test_global_git_config_is_isolated(self) -> None:
        self.initial_commit()
        script = self.base / "global-fsmonitor.sh"
        marker = self.base / "global-fsmonitor-ran"
        script.write_text(
            "#!/bin/sh\n"
            f"printf ran >> {marker}\n"
            "printf 'version 1\\n'\n"
            "printf '\\0'\n",
            encoding="utf-8",
        )
        script.chmod(0o755)
        global_config = self.base / "global.gitconfig"
        global_config.write_text(
            f"[core]\n\tfsmonitor = {script}\n", encoding="utf-8"
        )
        with patch.dict(
            os.environ, {"GIT_CONFIG_GLOBAL": str(global_config)}
        ):
            report = _git_report(self.root)
        self.assertTrue(report["available"])
        self.assertFalse(marker.exists())

    def test_git_output_and_time_are_bounded(self) -> None:
        self.write(
            "knowledge/very-long-untracked-name-for-output-bound.txt", "x\n"
        )
        with patch(
            "projectbrain.knowledge_status._GIT_MAX_OUTPUT_BYTES", 16
        ):
            bounded = _git_report(self.root)
        self.assertFalse(bounded["available"])
        self.assertEqual(bounded["reason"], "git diagnostics unavailable")

        binary = self.base / "bin"
        binary.mkdir()
        fake = binary / "git"
        fake.write_text("#!/bin/sh\nexec sleep 5\n", encoding="utf-8")
        fake.chmod(0o755)
        environment = patch.dict(
            os.environ,
            {"PATH": str(binary) + os.pathsep + os.environ.get("PATH", "")},
        )
        environment.start()
        self.addCleanup(environment.stop)
        start = time.monotonic()
        with patch(
            "projectbrain.knowledge_status._GIT_TIMEOUT_SECONDS", 0.15
        ):
            timed = _git_report(self.root)
        elapsed = time.monotonic() - start
        self.assertFalse(timed["available"])
        self.assertEqual(timed["reason"], "git diagnostics unavailable")
        self.assertLess(elapsed, 2.0)

    def test_git_timeout_tears_down_the_child_process_group(self) -> None:
        binary = self.base / "bin"
        binary.mkdir()
        fake = binary / "git"
        fake.write_text("#!/bin/sh\nexec sleep 5\n", encoding="utf-8")
        fake.chmod(0o755)
        environment = patch.dict(
            os.environ,
            {"PATH": str(binary) + os.pathsep + os.environ.get("PATH", "")},
        )
        environment.start()
        self.addCleanup(environment.stop)
        real_popen = subprocess.Popen
        real_killpg = os.killpg
        spawned: list[subprocess.Popen[bytes]] = []
        signalled: list[tuple[int, int]] = []

        def spy_popen(command, *args, **kwargs):
            process = real_popen(command, *args, **kwargs)
            spawned.append(process)
            self.assertIs(kwargs.get("start_new_session"), True)
            return process

        def spy_killpg(pid: int, sig: int) -> None:
            signalled.append((pid, sig))
            real_killpg(pid, sig)

        with patch.object(
            knowledge_status_module.subprocess, "Popen", side_effect=spy_popen
        ), patch.object(
            knowledge_status_module.os, "killpg", side_effect=spy_killpg
        ), patch(
            "projectbrain.knowledge_status._GIT_TIMEOUT_SECONDS", 0.15
        ):
            report = _git_report(self.root)
        self.assertFalse(report["available"])
        self.assertEqual(len(spawned), 1)
        self.assertIsNotNone(spawned[0].poll())
        self.assertEqual(signalled, [(spawned[0].pid, signal.SIGKILL)])

    def test_git_timeout_kills_descendants_that_outlive_the_leader(self) -> None:
        binary = self.base / "bin"
        binary.mkdir()
        pidfile = self.base / "descendant.pid"
        fake = binary / "git"
        fake.write_text(
            "#!/bin/sh\n"
            "sleep 30 &\n"
            f"printf '%s' \"$!\" > '{pidfile}'\n"
            "exit 0\n",
            encoding="utf-8",
        )
        fake.chmod(0o755)
        environment = patch.dict(
            os.environ,
            {"PATH": str(binary) + os.pathsep + os.environ.get("PATH", "")},
        )
        environment.start()
        descendant: int | None = None
        try:
            with patch(
                "projectbrain.knowledge_status._GIT_TIMEOUT_SECONDS", 0.15
            ):
                report = _git_report(self.root)
            self.assertFalse(report["available"])
            self.assertEqual(report["reason"], "git diagnostics unavailable")
            self.assertTrue(pidfile.exists())
            descendant = int(pidfile.read_text(encoding="utf-8"))
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                try:
                    os.kill(descendant, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.02)
            else:
                self.fail("background descendant survived git timeout")
        finally:
            environment.stop()
            if descendant is None and pidfile.exists():
                try:
                    descendant = int(pidfile.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    descendant = None
            if descendant is not None:
                try:
                    os.kill(descendant, signal.SIGKILL)
                except OSError:
                    pass

    def test_invalid_utf8_status_and_private_paths_do_not_crash_or_leak(self) -> None:
        knowledge = self.root / "knowledge"
        knowledge.mkdir(exist_ok=True)
        name = b"bad-\xff-" + SENTINEL.encode("utf-8") + b".txt"
        raw_path = os.fsencode(knowledge) + b"/" + name
        fd = os.open(raw_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.write(fd, b"x")
        finally:
            os.close(fd)
        self.git("config", "core.quotePath", "false")

        report = _git_report(self.root)
        self.assertTrue(report["available"])
        self.assertTrue(report["dirty"])
        self.assertGreaterEqual(report["changed_files"], 1)
        rendered = json.dumps(report, sort_keys=True)
        self.assertNotIn(SENTINEL, rendered)
        self.assertNotIn(str(self.root), rendered)


class BoundAndRaceTests(KnowledgeStatusCase):
    def test_parent_symlink_swap_fails_closed(self) -> None:
        outside = self.base / "outside"
        outside.mkdir()
        (outside / "secret.md").write_text(
            "---\nid: outside\ntitle: Outside\ntype: concept\n"
            "status: current\n---\nOUTSIDE-SENTINEL\n",
            encoding="utf-8",
        )
        self.page("knowledge/concepts/retention.md", "retention")
        real_open = os.open
        swapped = False

        def swap_open(path: object, flags: int, *args: object, **kwargs: object) -> int:
            nonlocal swapped
            dir_fd = kwargs.get("dir_fd")
            if (
                not swapped
                and path == "concepts"
                and dir_fd is not None
                and flags & os.O_DIRECTORY
            ):
                swapped = True
                os.rename(
                    self.root / "knowledge/concepts",
                    self.root / "knowledge/concepts-real",
                )
                (self.root / "knowledge/concepts").symlink_to(
                    outside, target_is_directory=True
                )
            return real_open(path, flags, *args, **kwargs)

        with patch("projectbrain.knowledge_status.os.open", side_effect=swap_open):
            result = knowledge_status(self.root, Config())
        self.assertTrue(swapped)
        self.assertFalse(result.knowledge_complete)
        self.assertEqual(result.canonical_pages, 0)
        self.assertEqual(result.folders, 0)
        rendered = repr(result) + json.dumps(result.manifest(), sort_keys=True)
        self.assertNotIn("OUTSIDE-SENTINEL", rendered)

    def test_file_symlink_swap_fails_closed(self) -> None:
        outside = self.base / "outside"
        outside.mkdir()
        (outside / "secret.md").write_text(
            "---\nid: outside\ntitle: Outside\ntype: concept\n"
            "status: current\n---\nOUTSIDE-SENTINEL\n",
            encoding="utf-8",
        )
        self.page("knowledge/page.md", "page", body="SAFE\n")
        real_open = os.open
        swapped = False

        def swap_open(path: object, flags: int, *args: object, **kwargs: object) -> int:
            nonlocal swapped
            dir_fd = kwargs.get("dir_fd")
            if (
                not swapped
                and path == "page.md"
                and dir_fd is not None
                and not flags & os.O_DIRECTORY
            ):
                swapped = True
                os.rename(
                    self.root / "knowledge/page.md",
                    self.root / "knowledge/page-real.md",
                )
                (self.root / "knowledge/page.md").symlink_to(
                    outside / "secret.md"
                )
            return real_open(path, flags, *args, **kwargs)

        with patch("projectbrain.knowledge_status.os.open", side_effect=swap_open):
            result = knowledge_status(self.root, Config())
        self.assertTrue(swapped)
        self.assertFalse(result.knowledge_complete)
        self.assertEqual(result.canonical_pages, 0)
        rendered = repr(result) + json.dumps(result.manifest(), sort_keys=True)
        self.assertNotIn("OUTSIDE-SENTINEL", rendered)

    def test_bounded_enumeration_stops_before_sorting_all_entries(self) -> None:
        for index in range(20):
            self.page(f"knowledge/page-{index:02d}.md", f"page-{index:02d}")
        real_scandir = os.scandir
        iterators: list[object] = []

        class CountingScandir:
            def __init__(self, inner: object) -> None:
                self._inner = inner
                self.pulls = 0

            def __iter__(self) -> CountingScandir:
                return self

            def __next__(self) -> object:
                self.pulls += 1
                if self.pulls > 3:
                    raise AssertionError("enumeration exceeded bound before sort")
                return next(self._inner)

            def close(self) -> None:
                self._inner.close()

        def bounded_scandir(path: object) -> CountingScandir:
            iterator = CountingScandir(real_scandir(path))
            iterators.append(iterator)
            return iterator

        with patch("projectbrain.knowledge_status.MAX_FILES", 2), patch(
            "projectbrain.knowledge_status.os.scandir", side_effect=bounded_scandir
        ):
            result = knowledge_status(self.root, Config())
        self.assertTrue(iterators)
        self.assertTrue(
            all(iterator.pulls <= 3 for iterator in iterators),
            [iterator.pulls for iterator in iterators],
        )
        self.assertFalse(result.knowledge_complete)
        self.assertLessEqual(result.canonical_pages, 2)


if __name__ == "__main__":
    unittest.main()

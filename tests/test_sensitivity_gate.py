"""Capture-route sensitivity hold tests (add-sensitivity-gate 1.1).

These tests verify that detected sensitive categories and uncertain scans hold
a capture instead of writing it into the shared knowledge inbox, and that a
refusal never contains the captured material. They also verify that legacy
receipt admission is unchanged, because that route is not covered by this
gate. All data is synthetic; no model, profile, or network is used.
"""

from __future__ import annotations

import contextlib
import io
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from projectbrain import sensitivity_gate
from projectbrain.curation import pending_inbox
from projectbrain.errors import ProjectBrainError
from projectbrain.repository import Config, capture, initialize

SENTINEL = "SYNTHETIC-CAPTURE-SENTINEL"

CATEGORY_CASES = (
    ("personnel_performance",
     "Jordan Smith received a poor performance review."),
    ("compensation", "Her salary and bonus were reduced."),
    ("legal", "Legal counsel advised a settlement."),
    ("health", "Medical leave followed a diagnosis."),
    ("credentials_secrets", "Rotate the API key and password."),
    ("customer_personal_data",
     "Customer email alice@example.com was exported."),
    ("confidentiality", "This note is confidential and off the record."),
    ("name_evaluation", "Alice Johnson is underperforming this quarter."),
)


class CaptureGateCase(unittest.TestCase):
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
        self.write(".gitignore", ".projectbrain-private/\n")
        initialize(self.root, Config())

    def write(self, relative: str, text: str) -> Path:
        target = self.root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        return target

    def cli(self, *args: str) -> tuple[int, str, str]:
        from projectbrain.cli import main

        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(["--root", str(self.root), *args])
        return code, out.getvalue(), err.getvalue()

    def inbox_files(self) -> list[str]:
        inbox = self.root / "knowledge/inbox"
        if not inbox.is_dir():
            return []
        return sorted(
            path.name for path in inbox.iterdir()
            if path.is_file() and path.name.startswith("capture-")
        )


class CaptureHoldTests(CaptureGateCase):
    def test_each_sensitive_category_holds_the_capture(self) -> None:
        for category, text in CATEGORY_CASES:
            with self.subTest(category=category):
                summary = f"{SENTINEL} {text}"
                with self.assertRaises(ProjectBrainError) as raised:
                    capture(self.root, summary, [])
                message = str(raised.exception)
                self.assertIn("capture held", message)
                self.assertIn(category, message)
                self.assertNotIn(SENTINEL, message)
                self.assertNotIn(text, message)
                self.assertEqual(self.inbox_files(), [])
                self.assertFalse((self.root / ".projectbrain.lock").exists())

    def test_name_next_to_evaluation_language_is_held(self) -> None:
        summary = (
            f"{SENTINEL} Dana Petrov does not meet expectations and needs "
            "improvement this quarter."
        )
        with self.assertRaises(ProjectBrainError) as raised:
            capture(self.root, summary, [])
        message = str(raised.exception)
        self.assertIn("name_evaluation", message)
        self.assertNotIn("Dana Petrov", message)
        self.assertNotIn(SENTINEL, message)
        self.assertEqual(self.inbox_files(), [])

    def test_uncertain_scan_holds_the_capture(self) -> None:
        oversized = "a" * (sensitivity_gate.sensitivity.MAX_SCAN_CHARS + 1)
        with self.assertRaises(ProjectBrainError) as raised:
            capture(self.root, oversized, [])
        message = str(raised.exception)
        self.assertIn("could not be determined", message)
        self.assertNotIn(oversized, message)
        self.assertEqual(self.inbox_files(), [])

    def test_optional_fields_are_scanned(self) -> None:
        cases = (
            {"rationale": f"{SENTINEL} her salary was reduced"},
            {"provenance": f"{SENTINEL} Medical leave followed a diagnosis"},
            {"status": f"{SENTINEL} written warning for Alice Johnson"},
            {"kind": f"{SENTINEL} performance review"},
        )
        for fields in cases:
            with self.subTest(fields=sorted(fields)):
                with self.assertRaises(ProjectBrainError) as raised:
                    capture(self.root, "Approved summary", [], **fields)
                message = str(raised.exception)
                self.assertIn("capture held", message)
                self.assertNotIn(SENTINEL, message)
                self.assertEqual(self.inbox_files(), [])

    def test_absent_optional_fields_are_not_uncertain(self) -> None:
        hold = sensitivity_gate.capture_hold(["Approved summary"])
        self.assertFalse(hold.held)
        self.assertEqual(hold.categories, ())
        self.assertFalse(hold.uncertain)
        self.assertEqual(hold.message(), "")
        self.assertFalse(hold.manifest()["authorized"])

    def test_unusable_field_input_holds(self) -> None:
        for fields in (None, b"raw bytes", 42):
            with self.subTest(fields=type(fields).__name__):
                hold = sensitivity_gate.capture_hold(fields)
                self.assertTrue(hold.held)
                self.assertTrue(hold.uncertain)
                self.assertIn("could not be determined", hold.message())

    def test_evidence_paths_are_not_prose(self) -> None:
        source = self.write("docs/legal/overview.md", "# Overview\n")
        receipt = capture(
            self.root,
            "Approved summary of the change",
            [source.relative_to(self.root).as_posix()],
        )
        self.assertTrue(receipt.is_file())
        self.assertEqual(pending_inbox(self.root, Config()),
                         [receipt.relative_to(self.root).as_posix()])

    def test_evidence_path_with_a_name_and_evaluation_is_held(self) -> None:
        for relative in (
            "notes/Jane Doe performance review.txt",
            "notes/Jane Doe performance evaluation.txt",
            "notes/Jane Doe performance reviews.txt",
            "notes/Jane Doe performance appraisal.txt",
            "notes/Jane Doe annual review.txt",
        ):
            with self.subTest(relative=relative):
                source = self.write(relative, "notes\n")
                with self.assertRaises(ProjectBrainError) as raised:
                    capture(
                        self.root,
                        "Approved summary of the change",
                        [source.relative_to(self.root).as_posix()],
                    )
                message = str(raised.exception)
                self.assertIn("capture held", message)
                self.assertIn("name_evaluation", message)
                self.assertNotIn("Jane Doe", message)
                self.assertEqual(self.inbox_files(), [])

    def test_bare_string_evidence_path_is_scanned_as_one_path(self) -> None:
        hold = sensitivity_gate.capture_hold(
            ["Approved summary of the change"],
            "notes/Jane Doe performance review.txt",
        )
        self.assertTrue(hold.held)
        self.assertIn("name_evaluation", hold.categories)
        self.assertNotIn("Jane Doe", hold.message())

    def test_clean_capture_is_written(self) -> None:
        receipt = capture(self.root, "Approved summary of the parser change", [])
        self.assertTrue(receipt.is_file())
        self.assertEqual(self.inbox_files(), [receipt.name])
        self.assertEqual(pending_inbox(self.root, Config()),
                         [receipt.relative_to(self.root).as_posix()])

    def test_cli_refusal_is_content_free_and_leaves_no_lock(self) -> None:
        code, out, err = self.cli(
            "capture", f"{SENTINEL} Jordan Smith received a written warning."
        )
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("capture held", err)
        self.assertIn("personnel_performance", err)
        self.assertNotIn(SENTINEL, err)
        self.assertNotIn("Jordan Smith", err)
        self.assertEqual(self.inbox_files(), [])
        self.assertFalse((self.root / ".projectbrain.lock").exists())

    def test_hold_manifest_is_content_free(self) -> None:
        hold = sensitivity_gate.capture_hold(
            [f"{SENTINEL} Alice Johnson is underperforming this quarter."]
        )
        self.assertTrue(hold.held)
        self.assertIn("name_evaluation", hold.categories)
        self.assertFalse(hold.manifest()["authorized"])
        self.assertNotIn(SENTINEL, repr(hold.manifest()))
        self.assertNotIn("Alice Johnson", hold.message())


class UncoveredRouteTests(CaptureGateCase):
    def test_legacy_receipt_admission_is_unchanged(self) -> None:
        """Legacy receipt admission stays outside this gate.

        Receipts that were captured before this change keep their eligibility
        until the owner decides how legacy material enters curation. This
        test records that boundary so a later change to it is deliberate.
        """
        manual = self.write(
            "knowledge/inbox/capture-77777777-7777-4777-8777-777777777777.md",
            "---\n"
            "id: capture-77777777-7777-4777-8777-777777777777\n"
            "title: Manual\n"
            "type: capture\n"
            "status: pending\n"
            "---\n\n"
            "Alice Johnson is lazy and this manual text stays pending.\n",
        )
        relative = manual.relative_to(self.root).as_posix()
        self.assertIn(relative, pending_inbox(self.root, Config()))


if __name__ == "__main__":
    unittest.main()

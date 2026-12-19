from __future__ import annotations

import contextlib
import hashlib
import io
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from projectbrain.cli import main
from projectbrain.curation import pending_inbox
from projectbrain.errors import ProjectBrainError
from projectbrain.ingestion import classify_inbox
from projectbrain.repository import Config, capture, initialize
from projectbrain.validation import metadata, validate

GUIDANCE = (
    Path(__file__).resolve().parents[1]
    / "projectbrain/assets/skills/project-brain/references/session-capture.md"
)


def normalized(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().lower()


class ReceiptCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.root = self.base / "repo"
        self.root.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        self.environment = patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.base / "xdg")})
        self.environment.start()
        self.addCleanup(self.environment.stop)
        initialize(self.root, Config())

    def write(self, relative: str, text: str) -> Path:
        target = self.root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        return target

    def relative(self, path: Path) -> str:
        return path.relative_to(self.root).as_posix()

    def cli(self, *args: str) -> tuple[int, str]:
        stream = io.StringIO()
        with contextlib.redirect_stdout(stream), contextlib.redirect_stderr(stream):
            code = main(["--root", str(self.root), *args])
        return code, stream.getvalue()


class ReceiptTests(ReceiptCase):
    def test_capture_records_kind_summary_and_optional_fields(self) -> None:
        self.write("docs/design.md", "# Design\n")
        summary = "Decision title\nSecond line of approved summary."
        path = capture(
            self.root, summary, ["docs/design.md"],
            kind="decision", rationale="Chosen for isolation.",
            status="draft", provenance="actor: Test; PR #12",
        )
        self.assertRegex(path.name, r"^capture-[0-9a-f-]+\.md$")
        self.assertEqual(path.parent, self.root / "knowledge/inbox")
        meta = metadata(path.read_text(encoding="utf-8"))
        self.assertEqual(meta["type"], "capture")
        self.assertEqual(meta["status"], "pending")
        self.assertEqual(meta["kind"], "decision")
        self.assertEqual(meta["summary"], summary)
        self.assertEqual(meta["rationale"], "Chosen for isolation.")
        self.assertEqual(meta["claim_status"], "draft")
        self.assertEqual(meta["provenance"], "actor: Test; PR #12")
        self.assertEqual(meta["title"], "Decision title")
        self.assertIn(summary, path.read_text(encoding="utf-8"))
        self.assertIn("docs/design.md", path.read_text(encoding="utf-8"))
        self.assertEqual(validate(self.root), [])
        relative = self.relative(path)
        self.assertEqual(pending_inbox(self.root, Config()), [relative])
        item = next(item for item in classify_inbox(self.root, Config()).inputs
                    if item.path == relative)
        self.assertEqual((item.kind, item.status, item.input_id),
                         ("receipt", "pending", meta["id"]))

    def test_legacy_capture_api_and_schema_remain_valid(self) -> None:
        path = capture(self.root, "Approved summary", [])
        meta = metadata(path.read_text(encoding="utf-8"))
        self.assertEqual(meta["status"], "pending")
        self.assertEqual(meta["type"], "capture")
        self.assertEqual(meta["kind"], "outcome")
        self.assertEqual(meta["summary"], "Approved summary")
        self.assertNotIn("rationale", meta)
        self.assertNotIn("claim_status", meta)
        self.assertNotIn("provenance", meta)
        self.assertEqual(validate(self.root), [])

        legacy = self.write(
            "knowledge/inbox/capture-11111111-1111-4111-8111-111111111111.md",
            "---\nid: capture-11111111-1111-4111-8111-111111111111\n"
            "title: Legacy capture\ntype: capture\nstatus: pending\n---\n\n"
            "Legacy body.\n",
        )
        self.assertEqual(validate(self.root), [])
        legacy_relative = self.relative(legacy)
        self.assertIn(legacy_relative, pending_inbox(self.root, Config()))
        scans = classify_inbox(self.root, Config()).inputs
        legacy_item = next(item for item in scans if item.path == legacy_relative)
        self.assertEqual(legacy_item.status, "pending")
        self.assertEqual(legacy_item.input_id,
                         "capture-11111111-1111-4111-8111-111111111111")

    def test_optional_fields_are_omitted_when_unknown(self) -> None:
        path = capture(self.root, "Feature delivered", [], kind="feature")
        text = path.read_text(encoding="utf-8")
        meta = metadata(text)
        self.assertEqual(meta["kind"], "feature")
        self.assertEqual(meta["summary"], "Feature delivered")
        for absent in ("rationale", "claim_status", "provenance"):
            self.assertNotIn(absent, meta)
        self.assertNotIn("Evidence paths", text)

    def test_invalid_capture_fields_are_rejected_without_writing(self) -> None:
        self.write(".env", "SECRET=1\n")
        self.write("docs/design.md", "# Design\n")
        (self.root / "docs/link.md").symlink_to("design.md")
        cases = (
            (" ", []),
            ("Summary", ["../outside"]),
            ("Summary", [".env"]),
            ("Summary", ["docs/missing.md"]),
            ("Summary", ["docs"]),
            ("Summary", ["docs/link.md"]),
        )
        for summary, sources in cases:
            with self.subTest(summary=summary, sources=sources), \
                    self.assertRaises(ProjectBrainError):
                capture(self.root, summary, sources)
        for kwargs in (
            {"kind": " "},
            {"kind": "decision\nstatus: processed"},
            {"kind": "decision\x1b"},
            {"rationale": " "},
            {"status": ""},
            {"status": "draft\nstatus: processed"},
            {"status": "draft\x1b"},
            {"provenance": " "},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ProjectBrainError):
                capture(self.root, "Summary", [], **kwargs)
        inbox = self.root / "knowledge/inbox"
        self.assertEqual([p.name for p in inbox.glob("capture-*.md")], [])

    def test_cli_capture_accepts_fields_and_does_not_prompt(self) -> None:
        self.write("docs/design.md", "# Design\n")
        with patch("projectbrain.cli.confirm", side_effect=AssertionError("must not prompt")):
            code, output = self.cli(
                "capture", "--kind", "decision", "--summary", "Approved summary",
                "--rationale", "Why it was chosen", "--status", "unverified",
                "--provenance", "actor: Test", "--source", "docs/design.md",
            )
        self.assertEqual(code, 0, output)
        relative = output.strip()
        self.assertTrue(relative.startswith("knowledge/inbox/capture-"))
        meta = metadata((self.root / relative).read_text(encoding="utf-8"))
        self.assertEqual(meta["kind"], "decision")
        self.assertEqual(meta["summary"], "Approved summary")
        self.assertEqual(meta["rationale"], "Why it was chosen")
        self.assertEqual(meta["claim_status"], "unverified")
        self.assertEqual(meta["provenance"], "actor: Test")
        self.assertEqual(meta["status"], "pending")
        self.assertEqual(self.cli("capture", "--summary", "Legacy CLI summary")[0], 0)

    def test_capture_alone_never_runs_a_model_or_edits_canonical_pages(self) -> None:
        page = self.write(
            "knowledge/overview.md",
            "---\nid: overview\ntitle: Overview\ntype: overview\nstatus: current\n---\n\n"
            "# Overview\n",
        )
        before = {self.relative(p): p.read_bytes()
                  for p in (self.root / "knowledge").rglob("*") if p.is_file()}
        with patch("projectbrain.cli.repository_root", return_value=self.root), \
                patch("subprocess.run", side_effect=AssertionError("no model or subprocess")), \
                patch("projectbrain.cli.confirm", side_effect=AssertionError("no dialog")):
            code, output = self.cli(
                "capture", "--kind", "feature", "--summary", "Feature summary",
            )
        self.assertEqual(code, 0, output)
        created = self.root / output.strip()
        self.assertTrue(created.is_file())
        after = {self.relative(p): p.read_bytes()
                 for p in (self.root / "knowledge").rglob("*") if p.is_file()}
        added = set(after) - set(before)
        self.assertEqual(added, {self.relative(created)})
        for relative, data in before.items():
            self.assertEqual(after[relative], data)
        self.assertEqual(page.read_bytes(), before["knowledge/overview.md"])
        self.assertFalse((self.root / ".projectbrain.lock").exists())
        self.assertEqual(list(self.root.glob(".projectbrain-curation-*")), [])
        self.assertEqual(hashlib.sha256(created.read_bytes()).hexdigest(),
                         hashlib.sha256(after[self.relative(created)]).hexdigest())


class SessionCaptureGuidanceTests(unittest.TestCase):
    def test_guidance_documents_receipts_and_honest_opt_in_boundary(self) -> None:
        text = normalized(GUIDANCE.read_text(encoding="utf-8"))
        for phrase in (
            "feature", "decision", "summary", "rationale", "provenance",
            "draft", "unverified", "conflicting", "agents.md", "opt-in",
            "non-sensitive", "per-receipt dialog", "sensitive",
            "ask before writing", "cannot enforce consent",
            "does not inspect project policy or verify approval",
            "does not run a model", "canonical pages", "legacy",
            "separate approval", "never invent",
        ):
            self.assertIn(phrase, text, phrase)
        self.assertIn("pb capture --root . --kind decision --summary", text)


if __name__ == "__main__":
    unittest.main()

"""Private storage boundary verification (add-sensitivity-gate 1.2).

These tests verify the operator-facing boundary of private storage: staging
and archival require ignored and untracked private storage, the raw source is
preserved through the whole lifecycle, and unsafe private paths fail closed
without deleting anything. All data is synthetic; no model, profile, or
network is used.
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

from projectbrain.ingestion import PRIVATE_ARCHIVE_DIR, PRIVATE_STAGING_DIR
from projectbrain.repository import Config, initialize

SENTINEL = "RAW-BOUNDARY-SENTINEL"
RAW_INPUT = "knowledge/inbox/meeting.txt"


class PrivateBoundaryCase(unittest.TestCase):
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
        self.source = self.write(RAW_INPUT, SENTINEL + " minutes\n")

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

    def git(self, *args: str) -> str:
        result = subprocess.run(
            ["git", *args], check=False, cwd=self.root, text=True, capture_output=True
        )
        return result.stdout.strip()

    def private_dir(self, relative: str, mode: int = 0o700) -> Path:
        target = self.root / relative
        target.mkdir(parents=True, exist_ok=True)
        for path in (target, *target.parents):
            if path == self.root:
                break
            os.chmod(path, mode)
        return target

    def private_files(self, relative: str) -> list[Path]:
        target = self.root / relative
        if not target.is_dir():
            return []
        return sorted(path for path in target.rglob("*") if path.is_file())

    def stage(self) -> tuple[int, str, str]:
        return self.cli(
            "journal", "stage", RAW_INPUT, "--approve-local"
        )


class StagingBoundaryTests(PrivateBoundaryCase):
    def test_staging_requires_ignored_private_storage(self) -> None:
        self.write(".gitignore", "build/\n")
        code, out, err = self.stage()
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn(".projectbrain-private/", err)
        self.assertIn("not ignored by Git", err)
        self.assertEqual(self.private_files(PRIVATE_STAGING_DIR), [])
        self.assertEqual(
            self.source.read_text(encoding="utf-8"), SENTINEL + " minutes\n"
        )

    def test_staging_requires_untracked_private_storage(self) -> None:
        tracked = self.private_dir(f"{PRIVATE_STAGING_DIR}/seed")
        (tracked / "kept.md").write_text("kept\n", encoding="utf-8")
        self.git("add", "-f", f"{PRIVATE_STAGING_DIR}/seed/kept.md")
        code, out, err = self.stage()
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("tracked by Git", err)
        self.assertEqual(
            self.source.read_text(encoding="utf-8"), SENTINEL + " minutes\n"
        )

    def test_staging_refuses_a_permissive_private_root(self) -> None:
        self.private_dir(".projectbrain-private", mode=0o755)
        code, out, err = self.stage()
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("not private", err)
        self.assertEqual(self.private_files(PRIVATE_STAGING_DIR), [])
        self.assertEqual(
            self.source.read_text(encoding="utf-8"), SENTINEL + " minutes\n"
        )


class RetentionBoundaryTests(PrivateBoundaryCase):
    def journal_entry(self) -> tuple[str, str]:
        code, out, err = self.cli("journal", "list")
        self.assertEqual(code, 0, out + err)
        import json

        records = json.loads(out)["records"]
        self.assertEqual(len(records), 1)
        return records[0]["input_id"], records[0]["digest"]

    def test_the_raw_source_survives_staging_and_archival(self) -> None:
        code, out, err = self.stage()
        self.assertEqual(code, 0, out + err)
        staged = self.private_files(PRIVATE_STAGING_DIR)
        self.assertEqual(len(staged), 1)
        self.assertEqual(staged[0].read_text(encoding="utf-8"),
                         SENTINEL + " minutes\n")
        self.assertEqual(oct(staged[0].stat().st_mode & 0o777), oct(0o600))
        self.assertEqual(
            self.source.read_text(encoding="utf-8"), SENTINEL + " minutes\n"
        )

        input_id, digest = self.journal_entry()
        code, out, err = self.cli("journal", "begin", input_id, digest)
        self.assertEqual(code, 0, out + err)
        code, out, err = self.cli(
            "journal", "acknowledge", input_id, digest,
            "--reviewed-cataloged", "--reviewed-citations",
            "--reviewed-semantic", "--reviewed-lint", "--reviewed-diff",
        )
        self.assertEqual(code, 0, out + err)
        code, out, err = self.cli("journal", "archive", input_id, digest)
        self.assertEqual(code, 0, out + err)

        archived = self.private_files(PRIVATE_ARCHIVE_DIR)
        self.assertEqual(len(archived), 1)
        self.assertEqual(archived[0].read_text(encoding="utf-8"),
                         SENTINEL + " minutes\n")
        self.assertEqual(oct(archived[0].stat().st_mode & 0o777), oct(0o600))
        self.assertEqual(self.private_files(PRIVATE_STAGING_DIR), [])
        self.assertTrue(self.source.is_file())
        self.assertEqual(
            self.source.read_text(encoding="utf-8"), SENTINEL + " minutes\n"
        )

    def test_archival_fails_closed_when_private_storage_stops_being_ignored(
        self,
    ) -> None:
        code, out, err = self.stage()
        self.assertEqual(code, 0, out + err)
        staged = self.private_files(PRIVATE_STAGING_DIR)
        self.assertEqual(len(staged), 1)
        input_id, digest = self.journal_entry()
        code, out, err = self.cli("journal", "begin", input_id, digest)
        self.assertEqual(code, 0, out + err)
        code, out, err = self.cli(
            "journal", "acknowledge", input_id, digest,
            "--reviewed-cataloged", "--reviewed-citations",
            "--reviewed-semantic", "--reviewed-lint", "--reviewed-diff",
        )
        self.assertEqual(code, 0, out + err)

        self.write(".gitignore", "build/\n")
        code, out, err = self.cli("journal", "archive", input_id, digest)
        self.assertEqual(code, 1)
        self.assertIn("not ignored by Git", err)
        self.assertEqual(self.private_files(PRIVATE_ARCHIVE_DIR), [])
        self.assertEqual(len(self.private_files(PRIVATE_STAGING_DIR)), 1)
        self.assertEqual(
            self.source.read_text(encoding="utf-8"), SENTINEL + " minutes\n"
        )

    def test_journal_records_stay_content_free(self) -> None:
        code, out, err = self.stage()
        self.assertEqual(code, 0, out + err)
        self.assertNotIn(SENTINEL, out)
        self.assertNotIn(SENTINEL, err)
        code, out, err = self.cli("journal", "list")
        self.assertEqual(code, 0, out + err)
        self.assertNotIn(SENTINEL, out)


if __name__ == "__main__":
    unittest.main()

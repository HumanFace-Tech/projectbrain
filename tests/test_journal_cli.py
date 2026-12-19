from __future__ import annotations

import contextlib
import errno
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from projectbrain.cli import main
from projectbrain.inbox_journal import PRIVATE_JOURNAL_FILE

SENTINEL = "RAW-CLI-SENTINEL"
PRIVATE_DIR = ".projectbrain-private"
STAGING_DIR = f"{PRIVATE_DIR}/inbox/staging"
ARCHIVE_DIR = f"{PRIVATE_DIR}/inbox/archive"


class JournalCliCase(unittest.TestCase):
    REVIEW_FLAGS = (
        "--reviewed-cataloged", "--reviewed-citations",
        "--reviewed-semantic", "--reviewed-lint", "--reviewed-diff",
    )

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
        self.write(".gitignore", f"{PRIVATE_DIR}/\n")

    def write(self, relative: str, text: str) -> Path:
        target = self.root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        return target

    def write_private(self, relative: str, text: str) -> Path:
        target = self.root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        for path in (target.parent, *target.parent.parents):
            if path == self.root:
                break
            os.chmod(path, 0o700)
        target.write_text(text, encoding="utf-8")
        os.chmod(target, 0o600)
        return target

    def cli(self, *args: str) -> tuple[int, str, str]:
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = main(["--root", str(self.root), *args])
            except SystemExit as exc:  # argparse usage errors
                code = int(exc.code or 0)
        return code, out.getvalue(), err.getvalue()

    def json_cli(self, *args: str) -> tuple[int, dict[str, object], str]:
        code, out, err = self.cli(*args)
        payload: dict[str, object] = {}
        if out.strip():
            payload = json.loads(out)
        return code, payload, err

    def git_status(self) -> str:
        result = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=self.root, text=True, capture_output=True, check=True,
        )
        return result.stdout

    def init(self) -> None:
        code, _out, err = self.cli("init")
        self.assertEqual(code, 0, err)

    def drop(self, relative: str = "knowledge/inbox/meeting.txt") -> Path:
        return self.write(relative, f"{SENTINEL} minutes\n")

    def stage(self, relative: str = "knowledge/inbox/meeting.txt") -> dict[str, object]:
        code, payload, err = self.json_cli(
            "journal", "stage", relative, "--approve-local"
        )
        self.assertEqual(code, 0, err)
        return payload

    def records(self) -> list[dict[str, object]]:
        code, payload, err = self.json_cli("journal", "list")
        self.assertEqual(code, 0, err)
        records = payload.get("records")
        assert isinstance(records, list)
        return records

    def record(self, input_id: str, digest: str) -> dict[str, object]:
        for entry in self.records():
            if entry["input_id"] == input_id and entry["digest"] == digest:
                return entry
        raise AssertionError(f"no journal record for {input_id}")

    def acknowledge(
        self, input_id: str, digest: str, flags: tuple[str, ...] | None = None
    ) -> tuple[int, str, str]:
        return self.cli(
            "journal", "acknowledge", input_id, digest,
            *(self.REVIEW_FLAGS if flags is None else flags),
        )


class LifecycleTests(JournalCliCase):
    def test_cli_runs_stage_journal_begin_acknowledge_and_archive(self) -> None:
        self.init()
        source = self.drop()
        original = source.read_bytes()

        code, staged, err = self.json_cli(
            "journal", "stage", "knowledge/inbox/meeting.txt", "--approve-local"
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(staged["state"], "pending")
        self.assertTrue(staged["ok"])
        input_id = str(staged["input_id"])
        digest = str(staged["digest"])
        staged_path = str(staged["staged_path"])
        self.assertTrue(staged_path.startswith(f"{STAGING_DIR}/"))
        staged_file = self.root / staged_path
        self.assertTrue(staged_file.is_file())
        self.assertEqual(staged_file.read_bytes(), original)
        self.assertEqual(staged_file.stat().st_mode & 0o777, 0o600)
        self.assertNotIn(SENTINEL, json.dumps(staged))

        listed = self.records()
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["state"], "pending")
        self.assertEqual(listed[0]["kind"], "raw")

        code, begun, err = self.json_cli("journal", "begin", input_id, digest)
        self.assertEqual(code, 0, err)
        self.assertEqual(begun["state"], "processing")

        code, acknowledged, err = self.json_cli(
            "journal", "acknowledge", input_id, digest,
            "--reviewed-cataloged", "--reviewed-citations",
            "--reviewed-semantic", "--reviewed-lint", "--reviewed-diff",
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(acknowledged["state"], "acknowledged")

        code, archived, err = self.json_cli("journal", "archive", input_id, digest)
        self.assertEqual(code, 0, err)
        self.assertEqual(archived["state"], "archived")
        archive_path = str(archived["archive_path"])
        self.assertTrue(archive_path.startswith(f"{ARCHIVE_DIR}/"))
        archive = self.root / archive_path
        self.assertEqual(archive.read_bytes(), original)
        self.assertEqual(archive.stat().st_mode & 0o777, 0o600)
        self.assertFalse(staged_file.exists())
        self.assertTrue(source.exists())
        self.assertEqual(source.read_bytes(), original)

        final = self.record(input_id, digest)
        self.assertEqual(final["state"], "archived")
        self.assertEqual(
            final["transitions"],
            ["pending", "processing", "acknowledged", "archived"],
        )

    def test_cli_output_never_contains_raw_content(self) -> None:
        self.init()
        self.drop()
        _code, staged, _err = self.json_cli(
            "journal", "stage", "knowledge/inbox/meeting.txt", "--approve-local"
        )
        input_id = str(staged["input_id"])
        digest = str(staged["digest"])
        self.cli("journal", "begin", input_id, digest)
        code, out, err = self.acknowledge(input_id, digest)
        self.assertEqual(code, 0, err)
        self.assertNotIn(SENTINEL, out)
        self.assertNotIn(SENTINEL, err)
        code, out, err = self.cli("journal", "list")
        self.assertEqual(code, 0, err)
        self.assertNotIn(SENTINEL, out)
        self.assertNotIn(SENTINEL, err)
        journal = (self.root / PRIVATE_JOURNAL_FILE).read_text(encoding="utf-8")
        self.assertNotIn(SENTINEL, journal)

    def test_receipt_records_without_staging_and_cannot_be_archived(self) -> None:
        self.init()
        code, out, err = self.cli("capture", "--summary", "Approved durable finding")
        self.assertEqual(code, 0, err)
        relative = out.strip().splitlines()[-1]

        code, recorded, err = self.json_cli("journal", "record", relative)
        self.assertEqual(code, 0, err)
        self.assertEqual(recorded["state"], "pending")
        input_id = str(recorded["input_id"])
        digest = str(recorded["digest"])
        self.assertIsNone(recorded["staged_path"])

        code, _begun, err = self.json_cli("journal", "begin", input_id, digest)
        self.assertEqual(code, 0, err)
        code, _acknowledged, err = self.acknowledge(input_id, digest)
        self.assertEqual(code, 0, err)

        code, _out, err = self.json_cli("journal", "archive", input_id, digest)
        self.assertEqual(code, 1)
        self.assertIn("archive is not supported", err)
        self.assertEqual(self.record(input_id, digest)["state"], "acknowledged")

    def test_blocked_input_is_journaled_with_a_fixed_reason(self) -> None:
        self.init()
        target = self.root / "knowledge/inbox/binary.txt"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"\x00" + SENTINEL.encode("utf-8"))

        code, recorded, err = self.json_cli(
            "journal", "record", "knowledge/inbox/binary.txt"
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(recorded["state"], "blocked")
        self.assertEqual(recorded["reason"], "binary input")
        self.assertNotIn(SENTINEL, json.dumps(recorded))
        self.assertTrue(target.exists())

    def test_blocked_malformed_receipt_and_oversized_input_are_recorded(
        self,
    ) -> None:
        self.init()
        malformed_rel = (
            "knowledge/inbox/capture-deadbeef-0000-4000-8000-000000000000.md"
        )
        self.write(
            malformed_rel,
            "---\nid: capture-deadbeef-0000-4000-8000-000000000000\n"
            f"title: {SENTINEL}\ntype: capture\ntype: duplicate\n---\n"
            f"{SENTINEL} body\n",
        )
        code, recorded, err = self.json_cli(
            "journal", "record", malformed_rel
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(recorded["state"], "blocked")
        self.assertEqual(recorded["reason"], "malformed receipt metadata")
        self.assertEqual(
            recorded["input_id"],
            "capture-deadbeef-0000-4000-8000-000000000000",
        )
        self.assertNotIn(SENTINEL, json.dumps(recorded))
        self.assertNotIn(SENTINEL, err)

        oversized_rel = "knowledge/inbox/large.txt"
        target = self.root / oversized_rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"a" * (1_000_000 + 5))
        code, recorded, err = self.json_cli(
            "journal", "record", oversized_rel
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(recorded["state"], "blocked")
        self.assertEqual(recorded["reason"], "oversized input")
        self.assertNotIn(SENTINEL, json.dumps(recorded))
        self.assertNotIn(SENTINEL, err)

        listed = self.records()
        self.assertEqual(len(listed), 2)
        sizes = {entry["path"]: entry["size"] for entry in listed}
        self.assertEqual(sizes[oversized_rel], 1_000_005)
        journal = self.root / PRIVATE_JOURNAL_FILE
        self.assertLessEqual(len(journal.read_bytes()), 1_000_000)
        self.assertNotIn(b"a" * 32, journal.read_bytes())


class ReadOnlyListTests(JournalCliCase):
    def test_list_creates_no_private_storage_and_no_lock(self) -> None:
        self.init()
        before = self.git_status()
        code, payload, err = self.json_cli("journal", "list")
        self.assertEqual(code, 0, err)
        self.assertEqual(payload.get("records"), [])
        self.assertFalse((self.root / PRIVATE_DIR).exists())
        self.assertFalse((self.root / f"{PRIVATE_DIR}/inbox/journal.lock").exists())
        self.assertFalse((self.root / PRIVATE_JOURNAL_FILE).exists())
        self.assertEqual(self.git_status(), before)

    def test_list_reports_journaled_versions_without_creating_state(self) -> None:
        self.init()
        self.drop()
        self.stage()
        before = self.git_status()
        listed = self.records()
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["state"], "pending")
        self.assertEqual(self.git_status(), before)

    def test_list_fails_closed_on_a_malformed_journal(self) -> None:
        self.init()
        journal = self.write_private(PRIVATE_JOURNAL_FILE, "{not-json")
        before = self.git_status()
        code, out, err = self.cli("journal", "list")
        self.assertEqual(code, 1)
        self.assertIn("inbox journal unavailable", err)
        self.assertEqual(out, "")
        self.assertEqual(journal.read_text(encoding="utf-8"), "{not-json")
        self.assertEqual(self.git_status(), before)

    def test_list_returns_controlled_error_for_a_malformed_kind(self) -> None:
        self.init()
        payload = {
            "version": 1,
            "records": [{
                "input_id": "id",
                "digest": None,
                "path": "a",
                "kind": [],
                "size": 0,
                "state": "blocked",
                "reason": "blocked input",
                "staged_path": None,
                "archive_path": None,
                "transitions": ["blocked"],
            }],
        }
        self.write_private(PRIVATE_JOURNAL_FILE, json.dumps(payload) + "\n")
        before = self.git_status()
        code, out, err = self.cli("journal", "list")
        self.assertEqual(code, 1)
        self.assertIn("inbox journal unavailable: journal is malformed", err)
        self.assertEqual(out, "")
        self.assertEqual(self.git_status(), before)

    def test_list_refuses_a_non_private_journal_file_or_directory(self) -> None:
        self.init()
        self.drop()
        self.stage()
        journal = self.root / PRIVATE_JOURNAL_FILE
        os.chmod(journal, 0o644)
        code, out, err = self.cli("journal", "list")
        self.assertEqual(code, 1)
        self.assertIn("inbox journal unavailable", err)
        self.assertIn("not private", err)
        self.assertEqual(out, "")
        self.assertEqual(os.stat(journal).st_mode & 0o777, 0o644)

        os.chmod(journal, 0o600)
        inbox = journal.parent
        os.chmod(inbox, 0o755)
        code, out, err = self.cli("journal", "list")
        self.assertEqual(code, 1)
        self.assertIn("inbox journal unavailable", err)
        self.assertIn("not private", err)
        self.assertEqual(out, "")
        self.assertEqual(os.stat(inbox).st_mode & 0o777, 0o755)


class ConsentTests(JournalCliCase):
    def test_staging_requires_explicit_local_approval(self) -> None:
        self.init()
        self.drop()
        code, out, err = self.cli("journal", "stage", "knowledge/inbox/meeting.txt")
        self.assertEqual(code, 2)
        self.assertIn("--approve-local", err)
        self.assertEqual(out, "")
        self.assertFalse((self.root / PRIVATE_DIR).exists())
        self.assertFalse((self.root / PRIVATE_JOURNAL_FILE).exists())
        self.assertTrue((self.root / "knowledge/inbox/meeting.txt").exists())

    def test_stage_names_the_private_ignore_rule_when_storage_is_not_ignored(self) -> None:
        self.init()
        source = self.drop()
        self.write(".gitignore", "not-private/\n")
        code, out, err = self.cli(
            "journal", "stage", "knowledge/inbox/meeting.txt", "--approve-local"
        )
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn(".projectbrain-private/", err)
        self.assertNotIn(SENTINEL, out + err)
        self.assertTrue(source.exists())
        self.assertFalse((self.root / PRIVATE_DIR).exists())
        self.assertFalse((self.root / PRIVATE_JOURNAL_FILE).exists())

    def test_raw_input_cannot_be_recorded_without_staging(self) -> None:
        self.init()
        self.drop()
        code, _out, err = self.cli("journal", "record", "knowledge/inbox/meeting.txt")
        self.assertEqual(code, 1)
        self.assertIn("raw inputs need explicit local staging approval", err)
        self.assertFalse((self.root / PRIVATE_JOURNAL_FILE).exists())

    def test_acknowledgment_requires_every_review_flag(self) -> None:
        self.init()
        self.drop()
        staged = self.stage()
        input_id = str(staged["input_id"])
        digest = str(staged["digest"])
        self.cli("journal", "begin", input_id, digest)

        code, out, err = self.cli("journal", "acknowledge", input_id, digest)
        self.assertEqual(code, 2)
        self.assertIn("--reviewed-cataloged", err)
        self.assertEqual(out, "")
        self.assertEqual(self.record(input_id, digest)["state"], "processing")

        flags = self.REVIEW_FLAGS
        for missing in flags:
            code, _out, err = self.acknowledge(
                input_id, digest,
                tuple(flag for flag in flags if flag != missing),
            )
            self.assertEqual(code, 2, missing)
            self.assertIn(missing, err)
            self.assertEqual(self.record(input_id, digest)["state"], "processing")

        code, _out, err = self.acknowledge(input_id, digest)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.record(input_id, digest)["state"], "acknowledged")

    def test_preview_and_unknown_paths_do_not_write(self) -> None:
        self.init()
        code, _out, err = self.cli("journal", "stage", "knowledge/inbox/missing.txt",
                                   "--approve-local")
        self.assertEqual(code, 1)
        self.assertIn("not in the configured inbox", err)
        self.assertFalse((self.root / PRIVATE_JOURNAL_FILE).exists())


class ErrorAndRecoveryTests(JournalCliCase):
    def test_unknown_versions_and_wrong_states_fail_closed(self) -> None:
        self.init()
        digest = "0" * 64
        code, _out, err = self.json_cli("journal", "begin", "raw-missing", digest)
        self.assertEqual(code, 1)
        self.assertIn("not journaled", err)

        self.drop()
        staged = self.stage()
        input_id = str(staged["input_id"])
        version = str(staged["digest"])

        code, _out, err = self.json_cli("journal", "archive", input_id, version)
        self.assertEqual(code, 1)
        self.assertIn("not acknowledged", err)
        self.assertEqual(self.record(input_id, version)["state"], "pending")

        code, _out, err = self.json_cli(
            "journal", "acknowledge", input_id, "1" * 64,
            "--reviewed-cataloged", "--reviewed-citations",
            "--reviewed-semantic", "--reviewed-lint", "--reviewed-diff",
        )
        self.assertEqual(code, 1)
        self.assertIn("not journaled", err)
        self.assertEqual(self.record(input_id, version)["state"], "pending")

        code, repeated, err = self.json_cli(
            "journal", "stage", "knowledge/inbox/meeting.txt", "--approve-local"
        )
        self.assertEqual(code, 0, err)
        self.assertTrue(repeated["ok"])
        self.assertEqual(repeated["state"], "pending")
        self.assertFalse(repeated["changed"])
        self.assertEqual(self.record(input_id, version)["state"], "pending")

    def test_recover_finishes_acknowledged_archive_without_overwrite(self) -> None:
        self.init()
        source = self.drop()
        original = source.read_bytes()
        staged = self.stage()
        input_id = str(staged["input_id"])
        digest = str(staged["digest"])
        self.cli("journal", "begin", input_id, digest)
        code, _out, err = self.acknowledge(input_id, digest)
        self.assertEqual(code, 0, err)

        collision = self.root / f"{ARCHIVE_DIR}/{input_id}-{digest}.txt"
        collision.parent.mkdir(parents=True, exist_ok=True)
        # The private archive directory has to be private to be used.
        os.chmod(collision.parent, 0o700)
        collision.write_text("EXISTING-ARCHIVE\n", encoding="utf-8")
        inode = collision.stat().st_ino

        code, payload, err = self.json_cli("journal", "recover")
        self.assertEqual(code, 1)
        self.assertIn("already exists", err)
        recovered = payload.get("recovered")
        assert isinstance(recovered, list)
        self.assertEqual(len(recovered), 1)
        self.assertFalse(recovered[0]["ok"])
        self.assertEqual(collision.read_text(encoding="utf-8"), "EXISTING-ARCHIVE\n")
        self.assertEqual(collision.stat().st_ino, inode)
        self.assertEqual(self.record(input_id, digest)["state"], "acknowledged")

        collision.unlink()
        code, payload, err = self.json_cli("journal", "recover")
        self.assertEqual(code, 0, err)
        recovered = payload.get("recovered")
        assert isinstance(recovered, list)
        self.assertEqual(len(recovered), 1)
        self.assertTrue(recovered[0]["ok"])
        self.assertEqual(self.record(input_id, digest)["state"], "archived")
        archive = self.root / f"{ARCHIVE_DIR}/{input_id}-{digest}.txt"
        self.assertEqual(archive.read_bytes(), original)
        self.assertTrue(source.exists())

        code, payload, err = self.json_cli("journal", "recover")
        self.assertEqual(code, 0, err)
        self.assertEqual(payload.get("recovered"), [])

    def test_archive_warns_on_stderr_when_the_cleanup_is_incomplete(self) -> None:
        self.init()
        source = self.drop()
        staged = self.stage()
        input_id = str(staged["input_id"])
        digest = str(staged["digest"])
        self.cli("journal", "begin", input_id, digest)
        code, _out, err = self.acknowledge(input_id, digest)
        self.assertEqual(code, 0, err)

        def fail_unlink(parent_fd: int, name: str) -> None:
            raise OSError(errno.EIO, "injected unlink failure")

        with patch(
            "projectbrain.inbox_journal._unlink_entry", side_effect=fail_unlink
        ):
            code, payload, err = self.json_cli(
                "journal", "archive", input_id, digest
            )
        # The archive itself succeeded, so the exit code stays zero.
        self.assertEqual(code, 0, err)
        self.assertEqual(payload["state"], "archived")
        self.assertEqual(payload["ok"], True)
        self.assertIn("staged copy", str(payload["cleanup_error"]))
        # The warning is content free and names the command that retries it.
        self.assertIn("cleanup", err)
        self.assertIn("pb journal archive", err)
        self.assertNotIn(SENTINEL, err)
        self.assertTrue(source.exists())

    def test_curate_preview_writes_no_journal_or_private_state(self) -> None:
        self.init()
        code, out, err = self.cli("capture", "--summary", "Approved durable finding")
        self.assertEqual(code, 0, err)
        code, out, err = self.cli("curate", "inbox")
        self.assertEqual(code, 0, err)
        self.assertIn("Preview", out)
        self.assertFalse((self.root / PRIVATE_DIR).exists())
        self.assertFalse((self.root / PRIVATE_JOURNAL_FILE).exists())

    def test_journal_without_an_action_is_refused(self) -> None:
        self.init()
        code, _out, err = self.cli("journal")
        self.assertEqual(code, 1)
        self.assertIn("journal needs an action", err)


class StagingRetryTests(JournalCliCase):
    def test_repeated_stage_keeps_one_private_copy_and_one_record(self) -> None:
        self.init()
        source = self.drop()
        original = source.read_bytes()
        staged = self.stage()
        staged_path = self.root / str(staged["staged_path"])
        before = staged_path.stat()

        repeated = self.stage()
        self.assertEqual(repeated["input_id"], staged["input_id"])
        self.assertEqual(repeated["digest"], staged["digest"])
        self.assertEqual(repeated["staged_path"], staged["staged_path"])
        self.assertFalse(repeated["changed"])

        after = staged_path.stat()
        self.assertEqual(after.st_ino, before.st_ino)
        self.assertEqual(after.st_mtime_ns, before.st_mtime_ns)
        self.assertEqual(staged_path.read_bytes(), original)
        self.assertEqual(
            sorted(entry.name for entry in (self.root / STAGING_DIR).iterdir()),
            [Path(str(staged["staged_path"])).name],
        )
        self.assertEqual(len(self.records()), 1)
        self.assertTrue(source.exists())
        self.assertEqual(source.read_bytes(), original)

    def test_stage_retry_after_a_crash_before_the_journal_write(self) -> None:
        self.init()
        source = self.drop()
        original = source.read_bytes()
        staged = self.stage()
        staged_path = self.root / str(staged["staged_path"])
        before = staged_path.stat()
        (self.root / PRIVATE_JOURNAL_FILE).unlink()
        self.assertEqual(self.records(), [])

        retried = self.stage()
        self.assertTrue(retried["ok"])
        self.assertTrue(retried["changed"])
        self.assertEqual(retried["state"], "pending")
        self.assertEqual(retried["input_id"], staged["input_id"])
        self.assertEqual(retried["digest"], staged["digest"])
        self.assertEqual(retried["staged_path"], staged["staged_path"])

        after = staged_path.stat()
        self.assertEqual(after.st_ino, before.st_ino)
        self.assertEqual(after.st_mtime_ns, before.st_mtime_ns)
        self.assertEqual(staged_path.read_bytes(), original)
        records = self.records()
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["state"], "pending")
        self.assertEqual(records[0]["staged_path"], staged["staged_path"])
        self.assertNotIn(SENTINEL, json.dumps(records[0]))
        self.assertTrue(source.exists())

    def test_stage_refuses_a_leftover_partial_copy_without_deleting_it(self) -> None:
        self.init()
        source = self.drop()
        original = source.read_bytes()
        staged = self.stage()
        staged_path = self.root / str(staged["staged_path"])
        staged_path.write_bytes(original[: len(original) // 2])
        partial = staged_path.read_bytes()
        inode = staged_path.stat().st_ino
        (self.root / PRIVATE_JOURNAL_FILE).unlink()

        code, out, err = self.cli(
            "journal", "stage", "knowledge/inbox/meeting.txt", "--approve-local"
        )
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("interrupted partial copy", err)
        self.assertEqual(staged_path.read_bytes(), partial)
        self.assertEqual(staged_path.stat().st_ino, inode)
        self.assertEqual(source.read_bytes(), original)
        self.assertEqual(self.records(), [])

    def test_stage_refuses_a_group_readable_staged_copy(self) -> None:
        self.init()
        source = self.drop()
        original = source.read_bytes()
        staged = self.stage()
        staged_path = self.root / str(staged["staged_path"])
        os.chmod(staged_path, 0o640)
        (self.root / PRIVATE_JOURNAL_FILE).unlink()

        code, out, err = self.cli(
            "journal", "stage", "knowledge/inbox/meeting.txt", "--approve-local"
        )
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("not private", err)
        self.assertEqual(staged_path.stat().st_mode & 0o777, 0o640)
        self.assertEqual(staged_path.read_bytes(), original)
        self.assertEqual(source.read_bytes(), original)
        self.assertEqual(self.records(), [])

    def test_model_run_guard_still_refuses_after_staging(self) -> None:
        self.init()
        self.drop()
        self.stage()
        code, out, err = self.cli("curate", "inbox", "--run", "--yes")
        self.assertEqual(code, 1)
        self.assertIn("curation refused", err)
        self.assertNotIn(SENTINEL, out + err)


if __name__ == "__main__":
    unittest.main()

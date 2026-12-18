from __future__ import annotations

import fcntl
import hashlib
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from projectbrain import inbox_journal, ingestion
from projectbrain.inbox_journal import (
    PRIVATE_JOURNAL_FILE,
    PRIVATE_JOURNAL_LOCK,
    ReviewEvidence,
    acknowledge_input,
    begin_processing,
    journal_input,
    journal_records,
    mark_unresolved,
    recover_archives,
)
from projectbrain.ingestion import (
    PRIVATE_ARCHIVE_DIR,
    InboxInput,
    InputApproval,
    classify_inbox,
    stage_raw_input,
)
from projectbrain.repository import Config, initialize

SENTINEL = "RAW-PRIVATE-SENTINEL"
CHILD_KILL = 91
CHECKOUT = Path(inbox_journal.__file__).resolve().parents[1]

CHILD_SCRIPT = r'''
import json
import os
import sys
import time
from pathlib import Path

from projectbrain import inbox_journal
from projectbrain.inbox_journal import (
    ReviewEvidence,
    acknowledge_input,
    archive_acknowledged,
    begin_processing,
    journal_input,
    journal_records,
    mark_unresolved,
    recover_archives,
)
from projectbrain.ingestion import (
    LOCAL_DESTINATION,
    InboxInput,
    InputApproval,
    StagingResult,
    stage_raw_input,
)
from projectbrain.repository import load_config

KILL = 91


def die():
    os._exit(KILL)


def install_boundary(boundary):
    if not boundary:
        return
    if boundary in {"replace_before", "replace_after"}:
        real = inbox_journal._replace_durable
        if boundary == "replace_before":
            inbox_journal._replace_durable = lambda *args, **kwargs: die()
        else:
            def replace_after(*args, **kwargs):
                real(*args, **kwargs)
                die()
            inbox_journal._replace_durable = replace_after
        return
    if boundary in {"fsync_file_before", "fsync_file_after"}:
        real = inbox_journal._fsync_file
        if boundary == "fsync_file_before":
            inbox_journal._fsync_file = lambda *args, **kwargs: die()
        else:
            def fsync_file_after(*args, **kwargs):
                real(*args, **kwargs)
                die()
            inbox_journal._fsync_file = fsync_file_after
        return
    if boundary in {"fsync_dir_before", "fsync_dir_after"}:
        real = inbox_journal._fsync_dir
        if boundary == "fsync_dir_before":
            inbox_journal._fsync_dir = lambda *args, **kwargs: die()
        else:
            def fsync_dir_after(*args, **kwargs):
                real(*args, **kwargs)
                die()
            inbox_journal._fsync_dir = fsync_dir_after
        return
    if boundary in {"link_before", "link_after"}:
        real = inbox_journal._link_no_overwrite
        if boundary == "link_before":
            inbox_journal._link_no_overwrite = lambda *args, **kwargs: die()
        else:
            def link_after(*args, **kwargs):
                real(*args, **kwargs)
                die()
            inbox_journal._link_no_overwrite = link_after
        return
    if boundary == "stage_write_partial":
        import projectbrain.ingestion as staging_module
        real_write = staging_module.os.write

        def partial_write(fd, data):
            payload = bytes(data)
            real_write(fd, payload[: max(1, len(payload) // 2)])
            die()

        staging_module.os.write = partial_write
        return
    if boundary == "cleanup_unlink_fail":
        def fail_unlink(parent_fd, name):
            raise OSError("injected cleanup failure")

        inbox_journal._unlink_entry = fail_unlink
        return
    raise SystemExit(f"unknown boundary: {boundary}")


spec = json.loads(sys.argv[1])
root = Path(spec["root"])
action = spec["action"]
install_boundary(spec.get("boundary"))

if spec.get("gate"):
    ready = Path(spec["ready"])
    go = Path(spec["gate"])
    ready.write_text("ready", encoding="utf-8")
    deadline = time.monotonic() + 30
    while not go.exists():
        if time.monotonic() > deadline:
            raise SystemExit("gate timeout")
        time.sleep(0.01)

if action == "journal_input":
    item = InboxInput(**spec["item"])
    staged = StagingResult(**spec["staged"]) if spec.get("staged") else None
    result = journal_input(root, item, staged=staged)
    print(json.dumps(result.manifest(), sort_keys=True))
elif action == "stage":
    item = InboxInput(**spec["item"])
    config = load_config(root)
    approval = InputApproval(item.input_id, item.digest, LOCAL_DESTINATION)
    staged = stage_raw_input(
        root, config, item, approvals=[approval], expected_digest=item.digest
    )
    print(json.dumps(staged.manifest(), sort_keys=True), flush=True)
    if not staged.ok:
        raise SystemExit(1)
    if spec.get("die"):
        die()
elif action == "stage_and_journal":
    item = InboxInput(**spec["item"])
    config = load_config(root)
    approval = InputApproval(item.input_id, item.digest, LOCAL_DESTINATION)
    staged = stage_raw_input(
        root, config, item, approvals=[approval], expected_digest=item.digest
    )
    if not staged.ok:
        print(json.dumps({"ok": False, "reason": staged.reason}), flush=True)
        raise SystemExit(1)
    result = journal_input(root, item, staged=staged)
    print(json.dumps(result.manifest(), sort_keys=True), flush=True)
elif action == "begin_processing":
    result = begin_processing(root, spec["input_id"], spec["digest"])
    print(json.dumps(result.manifest(), sort_keys=True))
elif action == "mark_unresolved":
    result = mark_unresolved(root, spec["input_id"], spec["digest"])
    print(json.dumps(result.manifest(), sort_keys=True))
elif action == "acknowledge":
    result = acknowledge_input(
        root,
        spec["input_id"],
        spec["digest"],
        review=ReviewEvidence(True, True, True, True, True),
    )
    print(json.dumps(result.manifest(), sort_keys=True))
elif action == "inspect":
    records = journal_records(root)
    print(json.dumps(
        {"records": [record.manifest() for record in records]},
        sort_keys=True,
    ))
elif action == "archive":
    result = archive_acknowledged(root, spec["input_id"], spec["digest"])
    print(json.dumps(result.manifest(), sort_keys=True))
elif action == "recover":
    results = recover_archives(root)
    records = journal_records(root)
    print(json.dumps(
        {
            "results": [result.manifest() for result in results],
            "records": [record.manifest() for record in records],
        },
        sort_keys=True,
    ))
else:
    raise SystemExit(f"unknown action: {action}")
'''


class ProcessJournalCase(unittest.TestCase):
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

    def make_item(
        self,
        relative: str,
        text: str,
    ) -> tuple[Path, InboxInput]:
        path = self.write(relative, text)
        scan = classify_inbox(self.root, Config())
        item = next(record for record in scan.inputs if record.path == relative)
        self.assertEqual(item.kind, "raw")
        self.assertEqual(item.status, "pending")
        return path, item

    def stage(self, item: InboxInput) -> ingestion.StagingResult:
        assert item.input_id is not None and item.digest is not None
        approval = InputApproval(item.input_id, item.digest, ingestion.LOCAL_DESTINATION)
        result = stage_raw_input(
            self.root, Config(), item, approvals=[approval]
        )
        self.assertTrue(result.ok, result)
        return result

    def staged_item(
        self,
        relative: str,
        text: str,
    ) -> tuple[Path, InboxInput, ingestion.StagingResult]:
        path, item = self.make_item(relative, text)
        staged = self.stage(item)
        return path, item, staged

    def journal_pending(
        self,
        relative: str,
        text: str,
    ) -> tuple[Path, InboxInput, ingestion.StagingResult]:
        path, item, staged = self.staged_item(relative, text)
        result = journal_input(self.root, item, staged=staged)
        self.assertTrue(result.ok, result)
        return path, item, staged

    def journal_acknowledged(
        self,
        relative: str,
        text: str,
    ) -> tuple[Path, InboxInput, ingestion.StagingResult]:
        path, item, staged = self.journal_pending(relative, text)
        assert item.input_id is not None and item.digest is not None
        self.assertTrue(begin_processing(self.root, item.input_id, item.digest).ok)
        acknowledged = acknowledge_input(
            self.root,
            item.input_id,
            item.digest,
            review=ReviewEvidence(True, True, True, True, True),
        )
        self.assertTrue(acknowledged.ok, acknowledged)
        return path, item, staged

    def journal_processing(
        self,
        relative: str,
        text: str,
    ) -> tuple[Path, InboxInput, ingestion.StagingResult]:
        path, item, staged = self.journal_pending(relative, text)
        assert item.input_id is not None and item.digest is not None
        self.assertTrue(begin_processing(self.root, item.input_id, item.digest).ok)
        return path, item, staged

    def record(self, input_id: str, digest: str) -> inbox_journal.JournalRecord:
        return next(
            record for record in journal_records(self.root)
            if record.input_id == input_id and record.digest == digest
        )

    def journal_dir(self) -> Path:
        return self.root / Path(PRIVATE_JOURNAL_FILE).parent

    def journal_temps(self) -> list[Path]:
        return list(self.journal_dir().glob(".journal-*.tmp"))

    def new_journal_temps(self, before: list[Path]) -> list[Path]:
        return [temp for temp in self.journal_temps() if temp not in before]

    def inspect(self) -> list[dict[str, object]]:
        payload = self.run_action("inspect")
        records = payload["records"]
        assert isinstance(records, list)
        return records

    def inspect_record(self, input_id: str, digest: str) -> dict[str, object]:
        for record in self.inspect():
            if record["input_id"] == input_id and record["digest"] == digest:
                return record
        self.fail(f"no journal record for {input_id} {digest}")

    def journal_bytes(self) -> bytes:
        return (self.root / PRIVATE_JOURNAL_FILE).read_bytes()

    def archive_path(self, item: InboxInput) -> Path:
        assert item.input_id is not None and item.digest is not None
        return self.root / (
            f"{PRIVATE_ARCHIVE_DIR}/{item.input_id}-{item.digest}.txt"
        )

    def item_payload(self, item: InboxInput) -> dict[str, object]:
        return {
            "path": item.path,
            "kind": item.kind,
            "status": item.status,
            "input_id": item.input_id,
            "digest": item.digest,
            "reason": item.reason,
            "size": item.size,
        }

    def staged_payload(
        self, staged: ingestion.StagingResult
    ) -> dict[str, object]:
        return {
            "status": staged.status,
            "input_id": staged.input_id,
            "digest": staged.digest,
            "size": staged.size,
            "source_path": staged.source_path,
            "staged_path": staged.staged_path,
            "reason": staged.reason,
        }

    def child_env(self) -> dict[str, str]:
        env = os.environ.copy()
        existing = env.get("PYTHONPATH")
        env["PYTHONPATH"] = (
            str(CHECKOUT) if not existing else f"{CHECKOUT}{os.pathsep}{existing}"
        )
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        return env

    def spawn_child(self, spec: dict[str, object]) -> subprocess.Popen[str]:
        return subprocess.Popen(
            [sys.executable, "-c", CHILD_SCRIPT, json.dumps(spec)],
            cwd=self.base,
            env=self.child_env(),
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

    def run_child(
        self, spec: dict[str, object], *, timeout: float = 30.0
    ) -> tuple[int, str, str]:
        proc = self.spawn_child(spec)
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
        return proc.returncode, stdout, stderr

    def crash(
        self,
        action: str,
        boundary: str,
        **payload: object,
    ) -> tuple[str, str]:
        spec: dict[str, object] = {
            "root": str(self.root),
            "action": action,
            "boundary": boundary,
            **payload,
        }
        code, stdout, stderr = self.run_child(spec)
        self.assertEqual(
            code,
            CHILD_KILL,
            f"{action}/{boundary} did not terminate at boundary: "
            f"stdout={stdout!r} stderr={stderr!r}",
        )
        return stdout, stderr

    def run_action(self, action: str, **payload: object) -> dict[str, object]:
        spec: dict[str, object] = {
            "root": str(self.root),
            "action": action,
            **payload,
        }
        code, stdout, stderr = self.run_child(spec)
        self.assertEqual(
            code, 0, f"{action} failed: stdout={stdout!r} stderr={stderr!r}"
        )
        return json.loads(stdout)

    def recover_fresh(self) -> dict[str, object]:
        return self.run_action("recover")


class JournalProcessDeathTests(ProcessJournalCase):
    def test_journal_input_process_death_at_replace_and_fsync_boundaries(self) -> None:
        cases = (
            ("fsync_file_before", None),
            ("fsync_file_after", None),
            ("replace_before", None),
            ("replace_after", "pending"),
            ("fsync_dir_before", "pending"),
            ("fsync_dir_after", "pending"),
        )
        journal_dir = self.root / Path(PRIVATE_JOURNAL_FILE).parent
        for index, (boundary, expected_state) in enumerate(cases):
            with self.subTest(boundary=boundary):
                relative = f"knowledge/inbox/journal-{index}.txt"
                path, item, staged = self.staged_item(
                    relative, f"journal {boundary} {SENTINEL}\n"
                )
                assert item.input_id is not None and item.digest is not None
                original = path.read_bytes()
                expected_digest = hashlib.sha256(original).hexdigest()
                self.assertEqual(item.digest, expected_digest)

                self.crash(
                    "journal_input",
                    boundary,
                    item=self.item_payload(item),
                    staged=self.staged_payload(staged),
                )

                matching = [
                    record for record in journal_records(self.root)
                    if record.input_id == item.input_id
                    and record.digest == item.digest
                ]
                if expected_state is None:
                    self.assertEqual(matching, [])
                else:
                    self.assertEqual(len(matching), 1)
                    self.assertEqual(matching[0].state, expected_state)
                    self.assertEqual(matching[0].digest, expected_digest)
                self.assertEqual(path.read_bytes(), original)
                self.assertEqual(
                    hashlib.sha256(path.read_bytes()).hexdigest(), expected_digest
                )
                assert staged.staged_path is not None
                self.assertTrue((self.root / staged.staged_path).is_file())
                journal_path = self.root / PRIVATE_JOURNAL_FILE
                if journal_path.exists():
                    self.assertNotIn(
                        SENTINEL, journal_path.read_text(encoding="utf-8")
                    )
                if expected_state is None:
                    temps = list(journal_dir.glob(".journal-*.tmp"))
                    self.assertTrue(
                        temps, "expected the interrupted temp journal to remain"
                    )
                    for temp in temps:
                        self.assertNotIn(
                            SENTINEL, temp.read_text(encoding="utf-8")
                        )

                retried = self.run_action(
                    "journal_input",
                    item=self.item_payload(item),
                    staged=self.staged_payload(staged),
                )
                self.assertTrue(retried["ok"], retried)
                self.assertEqual(retried["state"], "pending")
                record = self.record(item.input_id, item.digest)
                self.assertEqual(record.state, "pending")
                self.assertEqual(record.digest, expected_digest)
                self.assertEqual(path.read_bytes(), original)

    def test_begin_processing_process_death_at_replace_and_fsync_boundaries(self) -> None:
        cases = (
            ("replace_before", "pending", True),
            ("replace_after", "processing", False),
            ("fsync_dir_before", "processing", False),
            ("fsync_dir_after", "processing", False),
        )
        for index, (boundary, expected_state, expected_changed) in enumerate(cases):
            with self.subTest(boundary=boundary):
                relative = f"knowledge/inbox/processing-{index}.txt"
                path, item, _staged = self.journal_pending(
                    relative, f"processing {boundary} {SENTINEL}\n"
                )
                assert item.input_id is not None and item.digest is not None
                original = path.read_bytes()
                expected_digest = hashlib.sha256(original).hexdigest()

                self.crash(
                    "begin_processing",
                    boundary,
                    input_id=item.input_id,
                    digest=item.digest,
                )

                record = self.record(item.input_id, item.digest)
                self.assertEqual(record.state, expected_state)
                self.assertEqual(record.digest, expected_digest)
                self.assertEqual(path.read_bytes(), original)

                retried = self.run_action(
                    "begin_processing",
                    input_id=item.input_id,
                    digest=item.digest,
                )
                self.assertTrue(retried["ok"], retried)
                self.assertEqual(retried["state"], "processing")
                self.assertEqual(retried["changed"], expected_changed)
                self.assertEqual(
                    self.record(item.input_id, item.digest).state, "processing"
                )
                self.assertEqual(path.read_bytes(), original)


class UnresolvedProcessDeathTests(ProcessJournalCase):
    def test_mark_unresolved_process_death_at_replace_and_fsync_boundaries(self) -> None:
        cases = (
            ("fsync_file_before", "processing", True),
            ("fsync_file_after", "processing", True),
            ("replace_before", "processing", True),
            ("replace_after", "unresolved", False),
            ("fsync_dir_before", "unresolved", False),
            ("fsync_dir_after", "unresolved", False),
        )
        for index, (boundary, expected_state, expected_changed) in enumerate(cases):
            with self.subTest(boundary=boundary):
                relative = f"knowledge/inbox/unresolved-{index}.txt"
                path, item, staged = self.journal_processing(
                    relative, f"unresolved {boundary} {SENTINEL}\n"
                )
                assert item.input_id is not None and item.digest is not None
                original = path.read_bytes()
                expected_digest = hashlib.sha256(original).hexdigest()
                self.assertEqual(item.digest, expected_digest)
                archive = self.archive_path(item)
                temps_before = self.journal_temps()

                stdout, stderr = self.crash(
                    "mark_unresolved",
                    boundary,
                    input_id=item.input_id,
                    digest=item.digest,
                )
                self.assertNotIn(SENTINEL, stdout)
                self.assertNotIn(SENTINEL, stderr)
                new_temps = self.new_journal_temps(temps_before)

                # A fresh process sees the state that was durably written.
                record = self.inspect_record(item.input_id, item.digest)
                self.assertEqual(record["state"], expected_state)
                self.assertEqual(record["digest"], expected_digest)
                transitions = record["transitions"]
                assert isinstance(transitions, list)
                self.assertEqual(transitions[-1], expected_state)
                expected_transitions = ["pending", "processing"]
                if expected_state == "unresolved":
                    expected_transitions.append("unresolved")
                self.assertEqual(transitions, expected_transitions)

                # The crash never acknowledged or archived the input.
                self.assertNotIn(record["state"], {"acknowledged", "archived"})
                self.assertFalse(archive.exists())
                recovered = self.recover_fresh()
                self.assertEqual(recovered["results"], [])
                self.assertFalse(archive.exists())

                # The source and its staged copy are untouched.
                self.assertEqual(path.read_bytes(), original)
                self.assertEqual(
                    hashlib.sha256(path.read_bytes()).hexdigest(), expected_digest
                )
                assert staged.staged_path is not None
                staged_file = self.root / staged.staged_path
                self.assertTrue(staged_file.is_file())
                self.assertEqual(staged_file.read_bytes(), original)

                temps = new_temps
                if expected_state == "processing":
                    self.assertTrue(
                        temps, "expected the interrupted temp journal to remain"
                    )
                else:
                    self.assertEqual(temps, [])
                for temp in temps:
                    self.assertNotIn(SENTINEL, temp.read_text(encoding="utf-8"))

                retried = self.run_action(
                    "mark_unresolved",
                    input_id=item.input_id,
                    digest=item.digest,
                )
                self.assertTrue(retried["ok"], retried)
                self.assertEqual(retried["state"], "unresolved")
                self.assertEqual(retried["changed"], expected_changed)
                self.assertEqual(retried["digest"], expected_digest)
                final = self.inspect_record(item.input_id, item.digest)
                self.assertEqual(final["state"], "unresolved")
                self.assertEqual(final["digest"], expected_digest)
                self.assertEqual(path.read_bytes(), original)
                self.assertFalse(archive.exists())
                self.assertNotIn(SENTINEL, self.journal_bytes().decode("utf-8"))


class AcknowledgeProcessDeathTests(ProcessJournalCase):
    def test_acknowledge_process_death_at_replace_and_fsync_boundaries(self) -> None:
        cases = (
            ("fsync_file_before", "processing", True),
            ("fsync_file_after", "processing", True),
            ("replace_before", "processing", True),
            ("replace_after", "acknowledged", False),
            ("fsync_dir_before", "acknowledged", False),
            ("fsync_dir_after", "acknowledged", False),
        )
        for index, (boundary, expected_state, expected_changed) in enumerate(cases):
            with self.subTest(boundary=boundary):
                relative = f"knowledge/inbox/acknowledge-{index}.txt"
                path, item, staged = self.journal_processing(
                    relative, f"acknowledge {boundary} {SENTINEL}\n"
                )
                assert item.input_id is not None and item.digest is not None
                original = path.read_bytes()
                expected_digest = hashlib.sha256(original).hexdigest()
                self.assertEqual(item.digest, expected_digest)
                archive = self.archive_path(item)
                temps_before = self.journal_temps()

                stdout, stderr = self.crash(
                    "acknowledge",
                    boundary,
                    input_id=item.input_id,
                    digest=item.digest,
                )
                self.assertNotIn(SENTINEL, stdout)
                self.assertNotIn(SENTINEL, stderr)
                new_temps = self.new_journal_temps(temps_before)

                # A fresh process sees the state that was durably written.
                record = self.inspect_record(item.input_id, item.digest)
                self.assertEqual(record["state"], expected_state)
                self.assertEqual(record["digest"], expected_digest)
                transitions = record["transitions"]
                assert isinstance(transitions, list)
                self.assertEqual(transitions[-1], expected_state)
                expected_transitions = ["pending", "processing"]
                if expected_state == "acknowledged":
                    expected_transitions.append("acknowledged")
                self.assertEqual(transitions, expected_transitions)

                # The acknowledgment step never archives anything.
                self.assertFalse(archive.exists())
                if expected_state == "processing":
                    # The crash did not acknowledge the input, so a restart
                    # has nothing to recover and creates no archive.
                    recovered = self.recover_fresh()
                    self.assertEqual(recovered["results"], [])
                    self.assertFalse(archive.exists())

                # The source and its staged copy are untouched.
                self.assertEqual(path.read_bytes(), original)
                self.assertEqual(
                    hashlib.sha256(path.read_bytes()).hexdigest(), expected_digest
                )
                assert staged.staged_path is not None
                staged_file = self.root / staged.staged_path
                self.assertTrue(staged_file.is_file())
                self.assertEqual(staged_file.read_bytes(), original)

                temps = new_temps
                if expected_state == "processing":
                    self.assertTrue(
                        temps, "expected the interrupted temp journal to remain"
                    )
                else:
                    self.assertEqual(temps, [])
                for temp in temps:
                    self.assertNotIn(SENTINEL, temp.read_text(encoding="utf-8"))

                retried = self.run_action(
                    "acknowledge",
                    input_id=item.input_id,
                    digest=item.digest,
                )
                self.assertTrue(retried["ok"], retried)
                self.assertEqual(retried["state"], "acknowledged")
                self.assertEqual(retried["changed"], expected_changed)
                self.assertEqual(retried["digest"], expected_digest)
                self.assertFalse(archive.exists())
                self.assertEqual(
                    self.inspect_record(item.input_id, item.digest)["state"],
                    "acknowledged",
                )
                self.assertEqual(path.read_bytes(), original)

                # A restart archives the acknowledged version exactly.
                recovered = self.recover_fresh()
                results = recovered["results"]
                assert isinstance(results, list)
                self.assertEqual(len(results), 1)
                self.assertTrue(results[0]["ok"], results)
                self.assertEqual(results[0]["state"], "archived")
                self.assertTrue(results[0]["changed"], results)
                self.assertEqual(results[0]["digest"], expected_digest)
                self.assertTrue(archive.is_file())
                self.assertEqual(archive.read_bytes(), original)
                self.assertEqual(
                    hashlib.sha256(archive.read_bytes()).hexdigest(), expected_digest
                )
                self.assertEqual(stat.S_IMODE(archive.stat().st_mode), 0o600)
                self.assertFalse(staged_file.exists())
                self.assertEqual(path.read_bytes(), original)
                self.assertNotIn(SENTINEL, self.journal_bytes().decode("utf-8"))


class BlockedTransitionProcessDeathTests(ProcessJournalCase):
    def receipt_identity(self, index: int) -> str:
        return f"capture-{index:08x}-2222-3333-4444-555555555555"

    def write_receipt(self, relative: str, identity: str, title: str) -> Path:
        return self.write(
            relative,
            "---\n"
            f"id: {identity}\n"
            f"title: {title}\n"
            "type: capture\n"
            "status: pending\n"
            "---\n\n"
            f"{SENTINEL}\n",
        )

    def receipt_item(self, relative: str) -> InboxInput:
        scan = classify_inbox(self.root, Config())
        return next(record for record in scan.inputs if record.path == relative)

    def prepare_blocked_transition(
        self,
        index: int,
        prior: str,
    ) -> tuple[Path, InboxInput, InboxInput]:
        """Journal a receipt and block the same version afterwards.

        A second receipt that reuses the identity makes the first one
        blocked, so the journal keeps the pending, processing or unresolved
        record and moves it into the blocked state.
        """
        identity = self.receipt_identity(index)
        first = f"knowledge/inbox/{identity}.md"
        second = f"knowledge/inbox/duplicate-{index:08x}.md"
        path = self.write_receipt(first, identity, "First receipt")
        item = self.receipt_item(first)
        self.assertEqual(item.status, "pending")
        self.assertEqual(item.input_id, identity)
        journaled = journal_input(self.root, item)
        self.assertTrue(journaled.ok, journaled)
        if prior in {"processing", "unresolved"}:
            assert item.input_id is not None and item.digest is not None
            self.assertTrue(
                begin_processing(self.root, item.input_id, item.digest).ok
            )
        if prior == "unresolved":
            assert item.input_id is not None and item.digest is not None
            self.assertTrue(
                mark_unresolved(self.root, item.input_id, item.digest).ok
            )
        self.write_receipt(second, identity, "Second receipt")
        blocked = self.receipt_item(first)
        self.assertEqual(blocked.status, "blocked")
        self.assertEqual(blocked.reason, "duplicate receipt id")
        self.assertEqual(blocked.input_id, item.input_id)
        self.assertEqual(blocked.digest, item.digest)
        return path, item, blocked

    def test_blocked_transition_process_death_at_replace_and_fsync_boundaries(
        self,
    ) -> None:
        cases = (
            ("fsync_file_before", True),
            ("fsync_file_after", True),
            ("replace_before", True),
            ("replace_after", False),
            ("fsync_dir_before", False),
            ("fsync_dir_after", False),
        )
        priors = ("pending", "processing", "unresolved")
        index = 0
        for prior in priors:
            for boundary, interrupted in cases:
                with self.subTest(prior=prior, boundary=boundary):
                    path, item, blocked = self.prepare_blocked_transition(
                        index, prior
                    )
                    index += 1
                    assert item.input_id is not None and item.digest is not None
                    original = path.read_bytes()
                    expected_digest = hashlib.sha256(original).hexdigest()
                    self.assertEqual(item.digest, expected_digest)
                    archive = self.archive_path(item)
                    expected_state = "blocked"
                    if interrupted:
                        expected_state = prior
                    temps_before = self.journal_temps()

                    stdout, stderr = self.crash(
                        "journal_input",
                        boundary,
                        item=self.item_payload(blocked),
                    )
                    self.assertNotIn(SENTINEL, stdout)
                    self.assertNotIn(SENTINEL, stderr)
                    new_temps = self.new_journal_temps(temps_before)

                    record = self.inspect_record(item.input_id, item.digest)
                    self.assertEqual(record["state"], expected_state)
                    self.assertEqual(record["digest"], expected_digest)
                    transitions = record["transitions"]
                    assert isinstance(transitions, list)
                    self.assertEqual(transitions[-1], expected_state)
                    if interrupted:
                        self.assertNotIn("blocked", transitions)
                        self.assertNotEqual(
                            record["reason"], "duplicate receipt id"
                        )
                    else:
                        self.assertEqual(transitions[-2], prior)
                        self.assertEqual(record["reason"], "duplicate receipt id")

                    # The crash never acknowledged or archived the input.
                    self.assertNotIn(record["state"], {"acknowledged", "archived"})
                    self.assertFalse(archive.exists())
                    recovered = self.recover_fresh()
                    self.assertEqual(recovered["results"], [])
                    self.assertFalse(archive.exists())

                    # The blocked source file and its digest are untouched.
                    self.assertEqual(path.read_bytes(), original)
                    self.assertEqual(
                        hashlib.sha256(path.read_bytes()).hexdigest(),
                        expected_digest,
                    )

                    temps = new_temps
                    if interrupted:
                        self.assertTrue(
                            temps, "expected the interrupted temp journal to remain"
                        )
                    else:
                        self.assertEqual(temps, [])
                    for temp in temps:
                        self.assertNotIn(SENTINEL, temp.read_text(encoding="utf-8"))

                    retried = self.run_action(
                        "journal_input", item=self.item_payload(blocked)
                    )
                    self.assertTrue(retried["ok"], retried)
                    self.assertEqual(retried["state"], "blocked")
                    self.assertEqual(retried["changed"], interrupted)
                    self.assertEqual(retried["reason"], "duplicate receipt id")
                    self.assertEqual(retried["digest"], expected_digest)
                    final = self.inspect_record(item.input_id, item.digest)
                    self.assertEqual(final["state"], "blocked")
                    self.assertEqual(final["digest"], expected_digest)
                    self.assertEqual(path.read_bytes(), original)
                    self.assertFalse(archive.exists())
                    self.assertNotIn(
                        SENTINEL, self.journal_bytes().decode("utf-8")
                    )

    def test_blocked_record_creation_process_death_at_replace_and_fsync(
        self,
    ) -> None:
        cases = (
            ("fsync_file_before", True),
            ("fsync_file_after", True),
            ("replace_before", True),
            ("replace_after", False),
            ("fsync_dir_before", False),
            ("fsync_dir_after", False),
        )
        for index, (boundary, interrupted) in enumerate(cases):
            with self.subTest(boundary=boundary):
                relative = f"knowledge/inbox/blocked-{index}.txt"
                target = self.root / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(b"\x00" + SENTINEL.encode("utf-8") + b"\n")
                original = target.read_bytes()
                scan = classify_inbox(self.root, Config())
                item = next(
                    record for record in scan.inputs if record.path == relative
                )
                self.assertEqual(item.status, "blocked")
                self.assertEqual(item.reason, "binary input")
                assert item.input_id is not None and item.digest is not None
                expected_digest = hashlib.sha256(original).hexdigest()
                self.assertEqual(item.digest, expected_digest)
                archive = self.archive_path(item)
                temps_before = self.journal_temps()

                stdout, stderr = self.crash(
                    "journal_input",
                    boundary,
                    item=self.item_payload(item),
                )
                self.assertNotIn(SENTINEL, stdout)
                self.assertNotIn(SENTINEL, stderr)
                new_temps = self.new_journal_temps(temps_before)

                records = self.inspect()
                matching = [
                    record for record in records
                    if record["input_id"] == item.input_id
                    and record["digest"] == item.digest
                ]
                if interrupted:
                    self.assertEqual(matching, [])
                else:
                    self.assertEqual(len(matching), 1)
                    self.assertEqual(matching[0]["state"], "blocked")
                    self.assertEqual(matching[0]["reason"], "binary input")
                    self.assertEqual(matching[0]["digest"], expected_digest)
                    self.assertEqual(matching[0]["transitions"], ["blocked"])
                self.assertFalse(archive.exists())
                recovered = self.recover_fresh()
                self.assertEqual(recovered["results"], [])
                self.assertFalse(archive.exists())

                self.assertEqual(target.read_bytes(), original)
                self.assertEqual(
                    hashlib.sha256(target.read_bytes()).hexdigest(), expected_digest
                )
                temps = new_temps
                if interrupted:
                    self.assertTrue(
                        temps, "expected the interrupted temp journal to remain"
                    )
                else:
                    self.assertEqual(temps, [])
                for temp in temps:
                    self.assertNotIn(SENTINEL, temp.read_text(encoding="utf-8"))

                retried = self.run_action(
                    "journal_input", item=self.item_payload(item)
                )
                self.assertTrue(retried["ok"], retried)
                self.assertEqual(retried["state"], "blocked")
                self.assertEqual(retried["reason"], "binary input")
                self.assertEqual(retried["changed"], interrupted)
                final = self.inspect_record(item.input_id, item.digest)
                self.assertEqual(final["state"], "blocked")
                self.assertEqual(final["digest"], expected_digest)
                self.assertEqual(target.read_bytes(), original)
                self.assertFalse(archive.exists())
                self.assertNotIn(SENTINEL, self.journal_bytes().decode("utf-8"))


class ArchiveProcessDeathTests(ProcessJournalCase):
    def test_archive_process_death_at_link_fsync_and_replace_boundaries(self) -> None:
        cases = (
            # boundary, target exists after death, journal state after death
            ("fsync_file_before", False, "acknowledged"),
            ("fsync_file_after", False, "acknowledged"),
            ("link_before", False, "acknowledged"),
            ("link_after", True, "acknowledged"),
            ("fsync_dir_before", True, "acknowledged"),
            ("fsync_dir_after", True, "acknowledged"),
            ("replace_before", True, "acknowledged"),
            ("replace_after", True, "archived"),
        )
        for index, (boundary, target_exists, state) in enumerate(cases):
            with self.subTest(boundary=boundary):
                relative = f"knowledge/inbox/archive-{index}.txt"
                path, item, staged = self.journal_acknowledged(
                    relative, f"archive {boundary} {SENTINEL}\n"
                )
                assert item.input_id is not None and item.digest is not None
                original = path.read_bytes()
                expected_digest = hashlib.sha256(original).hexdigest()
                self.assertEqual(item.digest, expected_digest)
                archive_rel = (
                    f"{PRIVATE_ARCHIVE_DIR}/{item.input_id}-{item.digest}.txt"
                )
                archive = self.root / archive_rel

                self.crash(
                    "archive",
                    boundary,
                    input_id=item.input_id,
                    digest=item.digest,
                )

                self.assertEqual(path.read_bytes(), original)
                self.assertTrue((self.root / staged.staged_path).is_file())
                record = self.record(item.input_id, item.digest)
                self.assertEqual(record.state, state)
                self.assertEqual(record.digest, expected_digest)
                if target_exists:
                    self.assertTrue(archive.is_file())
                    self.assertEqual(archive.read_bytes(), original)
                    before_inode = archive.stat().st_ino
                    before_mtime = archive.stat().st_mtime_ns
                    self.assertEqual(
                        hashlib.sha256(archive.read_bytes()).hexdigest(),
                        expected_digest,
                    )
                else:
                    self.assertFalse(archive.exists())
                    before_inode = None
                    before_mtime = None

                if state == "acknowledged":
                    recovered = self.recover_fresh()
                    results = recovered["results"]
                    assert isinstance(results, list)
                    self.assertEqual(len(results), 1)
                    self.assertTrue(results[0]["ok"], results)
                    self.assertEqual(results[0]["state"], "archived")
                    self.assertEqual(results[0]["input_id"], item.input_id)
                    self.assertEqual(results[0]["digest"], item.digest)
                    self.assertTrue(results[0]["changed"], results)
                else:
                    recovered = self.recover_fresh()
                    self.assertEqual(recovered["results"], [])
                    finalized = self.run_action(
                        "archive",
                        input_id=item.input_id,
                        digest=item.digest,
                    )
                    self.assertTrue(finalized["ok"], finalized)
                    self.assertEqual(finalized["state"], "archived")
                    self.assertFalse(finalized["changed"], finalized)

                self.assertTrue(archive.is_file())
                assert archive_rel == self.record(
                    item.input_id, item.digest
                ).archive_path
                self.assertEqual(archive.read_bytes(), original)
                self.assertEqual(
                    hashlib.sha256(archive.read_bytes()).hexdigest(),
                    expected_digest,
                )
                self.assertEqual(
                    stat.S_IMODE(archive.stat().st_mode), 0o600
                )
                if target_exists:
                    self.assertEqual(archive.stat().st_ino, before_inode)
                    self.assertEqual(archive.stat().st_mtime_ns, before_mtime)
                self.assertEqual(path.read_bytes(), original)
                self.assertFalse((self.root / staged.staged_path).exists())
                self.assertEqual(
                    self.record(item.input_id, item.digest).state, "archived"
                )
                self.assertNotIn(
                    SENTINEL, self.journal_bytes().decode("utf-8")
                )


class SeparateProcessWriterTests(ProcessJournalCase):
    def test_separate_process_writers_serialize_without_lost_records(self) -> None:
        entries: list[tuple[Path, InboxInput, ingestion.StagingResult, bytes]] = []
        for index in range(4):
            relative = f"knowledge/inbox/process-{index}.txt"
            path, item, staged = self.staged_item(
                relative, f"process writer {index} {SENTINEL}\n"
            )
            entries.append((path, item, staged, path.read_bytes()))

        go = self.base / "go"
        specs: list[dict[str, object]] = []
        ready_paths: list[Path] = []
        for index, (_path, item, staged, _original) in enumerate(entries):
            ready = self.base / f"ready-{index}"
            ready_paths.append(ready)
            specs.append({
                "root": str(self.root),
                "action": "journal_input",
                "item": self.item_payload(item),
                "staged": self.staged_payload(staged),
                "ready": str(ready),
                "gate": str(go),
            })

        procs = [self.spawn_child(spec) for spec in specs]
        try:
            deadline = time.monotonic() + 15
            while not all(path.exists() for path in ready_paths):
                if time.monotonic() > deadline:
                    self.fail("child writers did not reach the start gate")
                time.sleep(0.01)
            go.write_text("go", encoding="utf-8")

            results: list[dict[str, object]] = []
            for index, proc in enumerate(procs):
                stdout, stderr = proc.communicate(timeout=30)
                self.assertEqual(
                    proc.returncode,
                    0,
                    f"writer {index} failed: stdout={stdout!r} stderr={stderr!r}",
                )
                results.append(json.loads(stdout))
        finally:
            for proc in procs:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()

        self.assertTrue(all(result["ok"] for result in results), results)
        self.assertTrue(all(result["state"] == "pending" for result in results))
        records = journal_records(self.root)
        self.assertEqual(len(records), len(entries))
        for path, item, staged, original in entries:
            assert item.input_id is not None and item.digest is not None
            assert staged.staged_path is not None
            expected_digest = hashlib.sha256(original).hexdigest()
            record = self.record(item.input_id, item.digest)
            self.assertEqual(record.state, "pending")
            self.assertEqual(record.digest, expected_digest)
            self.assertEqual(record.staged_path, staged.staged_path)
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual((self.root / staged.staged_path).read_bytes(), original)
        journal_dir = self.root / Path(PRIVATE_JOURNAL_FILE).parent
        self.assertEqual(list(journal_dir.glob(".journal-*.tmp")), [])

    def test_separate_process_writer_waits_for_cross_process_journal_lock(self) -> None:
        _first_path, first, _first_staged = self.journal_pending(
            "knowledge/inbox/lock-first.txt", f"lock first {SENTINEL}\n"
        )
        second_path, second = self.make_item(
            "knowledge/inbox/lock-second.txt", f"lock second {SENTINEL}\n"
        )
        assert first.input_id is not None and first.digest is not None
        assert second.input_id is not None and second.digest is not None
        original = second_path.read_bytes()
        expected_digest = hashlib.sha256(original).hexdigest()

        lock_path = self.root / PRIVATE_JOURNAL_LOCK
        lock_fd = os.open(lock_path, os.O_RDWR)
        self.addCleanup(os.close, lock_fd)
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        before = self.journal_bytes()
        spec: dict[str, object] = {
            "root": str(self.root),
            "action": "journal_input",
            "item": self.item_payload(second),
        }
        proc = self.spawn_child(spec)
        try:
            time.sleep(0.3)
            self.assertIsNone(
                proc.poll(),
                "writer must block while another process holds the journal lock",
            )
            self.assertEqual(self.journal_bytes(), before)
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            stdout, stderr = proc.communicate(timeout=30)
            self.assertEqual(
                proc.returncode,
                0,
                f"blocked writer failed: stdout={stdout!r} stderr={stderr!r}",
            )
            result = json.loads(stdout)
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["state"], "pending")
        finally:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            except OSError:
                pass
            if proc.poll() is None:
                proc.kill()
                proc.wait()

        self.assertEqual(second_path.read_bytes(), original)
        self.assertEqual(
            hashlib.sha256(second_path.read_bytes()).hexdigest(), expected_digest
        )
        self.assertEqual(
            self.record(first.input_id, first.digest).state, "pending"
        )
        second_record = self.record(second.input_id, second.digest)
        self.assertEqual(second_record.state, "pending")
        self.assertEqual(second_record.digest, expected_digest)


class StagingCrashRecoveryTests(ProcessJournalCase):
    def test_fresh_process_retries_staging_after_a_crash_before_the_journal_write(self) -> None:
        path, item = self.make_item(
            "knowledge/inbox/crash.txt", f"crash before journal {SENTINEL}\n"
        )
        original = path.read_bytes()
        expected_digest = hashlib.sha256(original).hexdigest()
        self.assertEqual(item.digest, expected_digest)
        assert item.input_id is not None
        staged_rel = (
            f".projectbrain-private/inbox/staging/{item.input_id}-{item.digest}.txt"
        )
        staged = self.root / staged_rel

        self.crash("stage", "", item=self.item_payload(item), die=True)

        self.assertTrue(staged.is_file())
        self.assertEqual(staged.read_bytes(), original)
        before = staged.stat()
        self.assertFalse((self.root / PRIVATE_JOURNAL_FILE).exists())
        self.assertEqual(journal_records(self.root), ())

        retried = self.run_action(
            "stage_and_journal", item=self.item_payload(item)
        )
        self.assertTrue(retried["ok"], retried)
        self.assertTrue(retried["changed"])
        self.assertEqual(retried["state"], "pending")
        self.assertEqual(retried["digest"], expected_digest)
        self.assertEqual(retried["staged_path"], staged_rel)

        after = staged.stat()
        self.assertEqual(after.st_ino, before.st_ino)
        self.assertEqual(after.st_mtime_ns, before.st_mtime_ns)
        self.assertEqual(staged.read_bytes(), original)
        self.assertEqual(path.read_bytes(), original)

        record = self.record(item.input_id, item.digest)
        self.assertEqual(record.state, "pending")
        self.assertEqual(record.digest, expected_digest)
        self.assertEqual(record.staged_path, staged_rel)
        self.assertNotIn(SENTINEL, self.journal_bytes().decode("utf-8"))

    def test_fresh_process_refuses_a_tampered_staged_copy_on_retry(self) -> None:
        path, item = self.make_item(
            "knowledge/inbox/tampered.txt", f"tampered {SENTINEL}\n"
        )
        original = path.read_bytes()
        expected_digest = hashlib.sha256(original).hexdigest()
        self.assertEqual(item.digest, expected_digest)
        assert item.input_id is not None
        staged_rel = (
            f".projectbrain-private/inbox/staging/{item.input_id}-{item.digest}.txt"
        )
        staged = self.root / staged_rel

        self.crash("stage", "", item=self.item_payload(item), die=True)
        self.assertTrue(staged.is_file())
        staged.write_text("TAMPERED-STAGING\n", encoding="utf-8")
        tampered_inode = staged.stat().st_ino

        code, stdout, stderr = self.run_child({
            "root": str(self.root),
            "action": "stage_and_journal",
            "item": self.item_payload(item),
        })
        self.assertEqual(code, 1, f"stdout={stdout!r} stderr={stderr!r}")
        self.assertIn("different version", stdout)
        self.assertEqual(staged.read_text(encoding="utf-8"), "TAMPERED-STAGING\n")
        self.assertEqual(staged.stat().st_ino, tampered_inode)
        self.assertEqual(path.read_bytes(), original)
        self.assertFalse((self.root / PRIVATE_JOURNAL_FILE).exists())

    def test_process_death_mid_write_leaves_a_classified_partial_copy(self) -> None:
        path, item = self.make_item(
            "knowledge/inbox/midwrite.txt", f"mid write {SENTINEL}\n"
        )
        original = path.read_bytes()
        expected_digest = hashlib.sha256(original).hexdigest()
        self.assertEqual(item.digest, expected_digest)
        assert item.input_id is not None
        staged_rel = (
            f".projectbrain-private/inbox/staging/{item.input_id}-{item.digest}.txt"
        )
        staged = self.root / staged_rel

        self.crash("stage", "stage_write_partial", item=self.item_payload(item))

        self.assertTrue(staged.is_file())
        partial = staged.read_bytes()
        self.assertTrue(0 < len(partial) < len(original))
        self.assertTrue(original.startswith(partial))
        self.assertEqual(stat.S_IMODE(staged.stat().st_mode), 0o600)
        partial_inode = staged.stat().st_ino
        self.assertFalse((self.root / PRIVATE_JOURNAL_FILE).exists())
        self.assertEqual(journal_records(self.root), ())

        code, stdout, stderr = self.run_child({
            "root": str(self.root),
            "action": "stage_and_journal",
            "item": self.item_payload(item),
        })
        self.assertEqual(code, 1, f"stdout={stdout!r} stderr={stderr!r}")
        self.assertIn("interrupted partial copy", stdout)
        self.assertEqual(staged.read_bytes(), partial)
        self.assertEqual(staged.stat().st_ino, partial_inode)
        self.assertEqual(path.read_bytes(), original)
        self.assertFalse((self.root / PRIVATE_JOURNAL_FILE).exists())

        # Recovery is operator-reviewed: the leftover copy is removed by hand
        # and the staging attempt runs again.
        staged.unlink()
        retried = self.run_action(
            "stage_and_journal", item=self.item_payload(item)
        )
        self.assertTrue(retried["ok"], retried)
        self.assertEqual(retried["state"], "pending")
        self.assertEqual(retried["digest"], expected_digest)
        self.assertEqual(retried["staged_path"], staged_rel)
        self.assertEqual(staged.read_bytes(), original)
        self.assertEqual(path.read_bytes(), original)
        self.assertNotIn(SENTINEL, self.journal_bytes().decode("utf-8"))


class StagedPrivacyRecoveryTests(ProcessJournalCase):
    def test_recovery_reports_a_cleanup_failure_and_the_retry_removes_the_copy(
        self,
    ) -> None:
        path, item, staged = self.journal_acknowledged(
            "knowledge/inbox/cleanup-recovery.txt", f"cleanup {SENTINEL}\n"
        )
        assert item.input_id is not None and item.digest is not None
        staged_path = self.root / staged.staged_path
        archive_rel = f"{PRIVATE_ARCHIVE_DIR}/{item.input_id}-{item.digest}.txt"
        original = path.read_bytes()

        code, stdout, stderr = self.run_child({
            "root": str(self.root),
            "action": "recover",
            "boundary": "cleanup_unlink_fail",
        })
        self.assertEqual(code, 0, f"stdout={stdout!r} stderr={stderr!r}")
        results = json.loads(stdout)["results"]
        self.assertEqual(len(results), 1)
        self.assertTrue(results[0]["ok"], results)
        self.assertEqual(results[0]["state"], "archived")
        self.assertIn("staged copy", results[0]["cleanup_error"])
        # The archived state is truthful and the staged copy is still there.
        self.assertEqual(
            self.record(item.input_id, item.digest).state, "archived"
        )
        self.assertEqual((self.root / archive_rel).read_bytes(), original)
        self.assertTrue(staged_path.is_file())
        self.assertTrue(path.exists())

        # The retry of the same version removes the copy and reports nothing.
        finalized = self.run_action(
            "archive", input_id=item.input_id, digest=item.digest
        )
        self.assertTrue(finalized["ok"], finalized)
        self.assertEqual(finalized["state"], "archived")
        self.assertFalse(finalized["changed"])
        self.assertEqual(finalized["cleanup_error"], "")
        self.assertFalse(staged_path.exists())
        self.assertEqual((self.root / archive_rel).read_bytes(), original)
        self.assertTrue(path.exists())

    def test_recovery_does_not_archive_a_widened_staged_copy(self) -> None:
        path, item, staged = self.journal_acknowledged(
            "knowledge/inbox/widened-recovery.txt", f"widened {SENTINEL}\n"
        )
        assert item.input_id is not None and item.digest is not None
        archive_rel = f"{PRIVATE_ARCHIVE_DIR}/{item.input_id}-{item.digest}.txt"
        staged_path = self.root / staged.staged_path
        original = path.read_bytes()
        os.chmod(staged_path, 0o644)
        inode = staged_path.stat().st_ino

        results = recover_archives(self.root)
        self.assertEqual(len(results), 1)
        self.assertFalse(results[0].ok)
        self.assertIn("not private", results[0].reason)
        self.assertFalse((self.root / archive_rel).exists())
        self.assertEqual(
            self.record(item.input_id, item.digest).state, "acknowledged"
        )
        # The untrusted copy is never repaired, overwritten or removed.
        self.assertEqual(stat.S_IMODE(staged_path.stat().st_mode), 0o644)
        self.assertEqual(staged_path.stat().st_ino, inode)
        self.assertEqual(path.read_bytes(), original)


if __name__ == "__main__":
    unittest.main()

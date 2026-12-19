"""Synthetic tests for private rewrite proposals and approval records (2.1).

Every input is synthetic. No model, harness, profile, network, publication or
archive transition is used, and existing raw inbox inputs are never deleted.
"""

from __future__ import annotations

import contextlib
import dataclasses
import errno
import fcntl
import hashlib
import io
import json
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from projectbrain import (
    inbox_journal,
    ingestion,
    sensitivity_review,
)
from projectbrain.cli import main
from projectbrain.ingestion import (
    LOCAL_DESTINATION,
    PRIVATE_ARCHIVE_DIR,
    PRIVATE_DIR,
    InputApproval,
    classify_inbox,
    stage_raw_input,
)
from projectbrain.repository import Config, initialize, save_config
from projectbrain.sensitivity_approval import (
    REASON_CANDIDATE_CHANGED,
    REASON_CANDIDATE_SIZE,
    REASON_CURRENT_DESTINATION,
    REASON_DESTINATION,
    REASON_DESTINATION_CHANGED,
    REASON_DESTINATION_STATE_CHANGED,
    REASON_KNOWLEDGE_PATH_CHANGED,
    REASON_NOT_APPROVED,
    REASON_REVIEW_DECISION,
    REASON_SOURCE_CHANGED,
    DestinationState,
    SourceVersion,
)
from projectbrain.sensitivity_review import (
    CANCELLED_STATUS,
    PRIVATE_REVIEW_CANDIDATES_DIR,
    PRIVATE_REVIEW_DIR,
    PRIVATE_REVIEW_LOCK,
    PRIVATE_REVIEW_STATE,
    REASON_CONFIGURED_KNOWLEDGE_PATH,
    REASON_DESTINATION_MISMATCH,
    REASON_DIRECTORY_SYNC_REQUIRED,
    REASON_INTERACTIVE_APPROVAL_REQUIRED,
    REASON_RECOVERY_REQUIRED,
    REASON_STATE_MIGRATION,
    RECOVERY_REQUIRED_STATUS,
    approve_review,
    candidate_preview,
    load_candidate_file,
    load_candidate_stream,
    propose_review,
    render_approval_binding,
    render_candidate_preview,
    review_decision,
    verify_approval_record,
)

SENTINEL = "SYNTHETIC-REVIEW-SENTINEL"
RAW_SENTINEL = "SYNTHETIC-RAW-SOURCE-SENTINEL"
RAW_TEXT = f"{RAW_SENTINEL} raw private meeting notes\n"
CANDIDATE = f"# Generic consequence\n\n{SENTINEL} approved wording.\n".encode()
ABSENT = DestinationState.absent()
PRESENT_BYTES = b"existing shelf bytes\n"
PRESENT = DestinationState.present(
    hashlib.sha256(PRESENT_BYTES).hexdigest(), len(PRESENT_BYTES)
)


class ReviewCase(unittest.TestCase):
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

    def write_private(self, relative: str, data: bytes) -> Path:
        target = self.root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        for directory in (target.parent, *target.parent.parents):
            if directory == self.root:
                break
            os.chmod(directory, 0o700)
        target.write_bytes(data)
        os.chmod(target, 0o600)
        return target

    def make_source(
        self, relative: str = "knowledge/inbox/meeting.txt", text: str = RAW_TEXT
    ):
        source = self.write(relative, text)
        scan = classify_inbox(self.root, Config())
        item = next(record for record in scan.inputs if record.path == relative)
        approval = InputApproval(
            item.input_id, item.digest, LOCAL_DESTINATION
        )
        staged = stage_raw_input(
            self.root, Config(), item, approvals=[approval]
        )
        self.assertTrue(staged.ok, staged)
        journaled = inbox_journal.journal_input(
            self.root, item, staged=staged
        )
        self.assertTrue(journaled.ok, journaled)
        return source, item, staged

    def propose(
        self,
        item,
        candidate: bytes = CANDIDATE,
        *,
        destination: str = "knowledge/concepts/shared.md",
        state: DestinationState = ABSENT,
    ) -> sensitivity_review.ReviewResult:
        return propose_review(
            self.root,
            item.input_id,
            item.digest,
            candidate,
            destination=destination,
            expected_destination_state=state,
        )

    def proposal_id(self, **kwargs: object) -> str:
        _source, item, _staged = self.make_source()
        result = self.propose(item, **kwargs)  # type: ignore[arg-type]
        self.assertTrue(result.ok, result.manifest())
        assert result.proposal is not None
        return result.proposal.proposal_id

    def approve(self, proposal_id: str) -> sensitivity_review.ReviewResult:
        result = approve_review(
            self.root, proposal_id, confirm=lambda _proposal, _candidate: True
        )
        self.assertTrue(result.ok, result.manifest())
        self.assertTrue(result.approved, result.manifest())
        self.assertEqual(result.status, "approved")
        return result

    def attempt_approve(
        self, proposal_id: str
    ) -> sensitivity_review.ReviewResult:
        return approve_review(
            self.root, proposal_id, confirm=lambda _proposal, _candidate: True
        )

    def candidate_path(self, proposal_id: str) -> Path:
        return (
            self.root
            / PRIVATE_REVIEW_CANDIDATES_DIR
            / f"{proposal_id}.candidate"
        )

    def assert_content_free(self, value: object) -> None:
        self.assertNotIn(SENTINEL, repr(value))
        manifest = getattr(value, "manifest", None)
        if callable(manifest):
            self.assertNotIn(
                SENTINEL, json.dumps(manifest(), sort_keys=True)
            )
            self.assertNotIn(SENTINEL, repr(manifest()))

    def cli(self, *args: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = main(["--root", str(self.root), *args])
            except SystemExit as exc:
                code = int(exc.code or 0)
        return code, out.getvalue(), err.getvalue()

    def assert_state_content_free(self) -> None:
        state_path = self.root / PRIVATE_REVIEW_STATE
        if state_path.exists():
            text = state_path.read_text(encoding="utf-8")
            self.assertNotIn(SENTINEL, text)
            self.assertNotIn(RAW_SENTINEL, text)

    def assert_no_source_output(self, text: str) -> None:
        self.assertNotIn(RAW_SENTINEL, text)


class ProposalTests(ReviewCase):
    def test_exact_candidate_is_stored_privately_and_metadata_is_content_free(
        self,
    ) -> None:
        source, item, staged = self.make_source()
        raw_before = source.read_bytes()
        staged_file = self.root / staged.staged_path
        staged_before = staged_file.read_bytes()
        journal_before = (
            self.root / inbox_journal.PRIVATE_JOURNAL_FILE
        ).read_bytes()
        exact = (
            b"  # Generic\r\n\xff\n"
            + SENTINEL.encode()
            + b" wording with exact bytes\n"
        )
        result = self.propose(item, exact)
        self.assertTrue(result.ok, result.manifest())
        self.assertEqual(result.status, "proposed")
        self.assertTrue(result.changed)
        self.assertFalse(result.approved)
        self.assertFalse(result.rejected)
        self.assertFalse(result.safety_verified)
        self.assertFalse(result.generic_rewrite_verified)
        self.assertIn('"published": false', json.dumps(result.manifest()))
        self.assertIn('"authenticated": false', json.dumps(result.manifest()))
        self.assert_content_free(result)
        assert result.proposal_id is not None
        candidate_file = self.candidate_path(result.proposal_id)
        self.assertEqual(candidate_file.read_bytes(), exact)
        self.assertEqual(candidate_file.stat().st_mode & 0o777, 0o600)
        for directory in (
            self.root / f"{PRIVATE_DIR}/inbox",
            self.root / PRIVATE_REVIEW_DIR,
            self.root / PRIVATE_REVIEW_CANDIDATES_DIR,
        ):
            self.assertEqual(directory.stat().st_mode & 0o777, 0o700)
        self.assertEqual(
            (self.root / PRIVATE_REVIEW_STATE).stat().st_mode & 0o777,
            0o600,
        )
        self.assertEqual(
            (self.root / PRIVATE_REVIEW_LOCK).stat().st_mode & 0o777,
            0o600,
        )
        self.assert_state_content_free()
        preview = candidate_preview(self.root, result.proposal_id)
        self.assertTrue(preview.ok, preview.reason)
        self.assertEqual(preview.read_candidate(), exact)
        self.assertIn('"authenticated": false', json.dumps(preview.manifest()))
        self.assert_content_free(preview)
        self.assertEqual(source.read_bytes(), raw_before)
        self.assertEqual(staged_file.read_bytes(), staged_before)
        self.assertEqual(
            (self.root / inbox_journal.PRIVATE_JOURNAL_FILE).read_bytes(),
            journal_before,
        )
        record = next(
            entry
            for entry in inbox_journal.journal_records_readonly(self.root)
            if entry.input_id == item.input_id
        )
        self.assertEqual(record.state, "pending")
        self.assertFalse((self.root / PRIVATE_ARCHIVE_DIR).exists())
        self.assertEqual(
            list((self.root / "knowledge/inbox").rglob("*.md")),
            [self.root / "knowledge/inbox/SCHEMA.md"],
        )

    def test_idempotent_repeat_and_changed_bindings_never_overwrite(self) -> None:
        _source, item, _staged = self.make_source()
        first = self.propose(item)
        self.assertTrue(first.ok, first.manifest())
        assert first.proposal_id is not None
        first_path = self.candidate_path(first.proposal_id)
        before = first_path.stat()
        repeated = self.propose(item)
        self.assertTrue(repeated.ok, repeated.manifest())
        self.assertFalse(repeated.changed)
        self.assertEqual(repeated.proposal_id, first.proposal_id)
        after = first_path.stat()
        self.assertEqual(
            (before.st_dev, before.st_ino), (after.st_dev, after.st_ino)
        )
        self.assertEqual(first_path.read_bytes(), CANDIDATE)

        changed_candidate = b"# Different generic consequence\n"
        second = self.propose(item, changed_candidate)
        self.assertTrue(second.ok, second.manifest())
        self.assertNotEqual(second.proposal_id, first.proposal_id)
        assert second.proposal_id is not None
        self.assertEqual(first_path.read_bytes(), CANDIDATE)
        self.assertEqual(
            self.candidate_path(second.proposal_id).read_bytes(),
            changed_candidate,
        )

        changed_destination = self.propose(item, destination="knowledge/concepts/other.md")
        self.write_bytes("knowledge/concepts/present.md", PRESENT_BYTES)
        changed_state = self.propose(
            item,
            destination="knowledge/concepts/present.md",
            state=PRESENT,
        )
        ids = {
            first.proposal_id,
            second.proposal_id,
            changed_destination.proposal_id,
            changed_state.proposal_id,
        }
        self.assertEqual(len(ids), 4)
        state = json.loads(
            (self.root / PRIVATE_REVIEW_STATE).read_text(encoding="utf-8")
        )
        self.assertEqual(len(state["records"]), 4)
        for path in self.root.joinpath(
            PRIVATE_REVIEW_CANDIDATES_DIR
        ).iterdir():
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assert_state_content_free()

    def test_invalid_bindings_and_unstaged_source_fail_without_creating_review(
        self,
    ) -> None:
        _source, item, _staged = self.make_source()
        invalid_cases = (
            ("", item.digest, CANDIDATE, "knowledge/concepts/shared.md", ABSENT),
            (item.input_id, "0" * 64, CANDIDATE, "knowledge/concepts/shared.md", ABSENT),
            (item.input_id, item.digest, "text", "knowledge/concepts/shared.md", ABSENT),
            (item.input_id, item.digest, CANDIDATE, "bad destination", ABSENT),
            (
                item.input_id,
                item.digest,
                CANDIDATE,
                "knowledge/concepts/shared.md",
                DestinationState.present("bad", 1),
            ),
        )
        for input_id, digest, candidate, destination, state in invalid_cases:
            with self.subTest(destination=destination, state=state):
                result = propose_review(
                    self.root,
                    input_id,
                    digest,
                    candidate,  # type: ignore[arg-type]
                    destination=destination,
                    expected_destination_state=state,
                )
                self.assertFalse(result.ok)
                self.assertIsNone(result.proposal)
                self.assertNotIn(SENTINEL, result.reason)
                self.assert_content_free(result)

        with patch.object(
            sensitivity_review, "MAX_CANDIDATE_BYTES", 4
        ):
            oversized = self.propose(item, b"12345")
        self.assertFalse(oversized.ok)
        self.assertEqual(oversized.reason, REASON_CANDIDATE_SIZE)
        self.assertFalse((self.root / PRIVATE_REVIEW_DIR).exists())

        unstaged = propose_review(
            self.root,
            "raw-unstaged",
            "1" * 64,
            CANDIDATE,
            destination="knowledge/concepts/shared.md",
            expected_destination_state=ABSENT,
        )
        self.assertFalse(unstaged.ok)
        self.assertEqual(unstaged.reason, "source version is not journaled")
        self.assertFalse((self.root / PRIVATE_REVIEW_DIR).exists())

    def test_destination_path_validation_rejects_unsafe_paths_and_aliases(
        self,
    ) -> None:
        _source, item, _staged = self.make_source()
        invalid = (
            "shared-shelf",
            "knowledge",
            "knowledge/",
            "knowledge/generic",
            "knowledge/generic.txt",
            "knowledge/generic.MD",
            "other/generic.md",
            "/knowledge/generic.md",
            "../knowledge/generic.md",
            "knowledge/../generic.md",
            "knowledge/./generic.md",
            "knowledge//generic.md",
            "knowledge/concepts/../../generic.md",
            "knowledge\\concepts\\generic.md",
            " knowledge/generic.md",
            "knowledge/generic.md ",
            "knowledge/ generic.md",
            "knowledge/generic.md/",
            "knowledge/inbox/generic.md",
            "knowledge/Inbox/generic.md",
            "knowledge/.projectbrain-private/generic.md",
            "knowledge/.hidden/generic.md",
            "knowledge/secrets/generic.md",
            "knowledge/index.md",
            "knowledge/SCHEMA.md",
            "knowledge/curation-log.md",
            "knowledge/INDEX.md",
            "knowledge/generic.md\x00",
            "knowledge/generic\x1b.md",
            "knowledge/generic\u202e.md",
        )
        for destination in invalid:
            with self.subTest(destination=destination):
                result = self.propose(item, destination=destination)
                self.assertFalse(result.ok)
                self.assertEqual(result.reason, REASON_DESTINATION)
                self.assert_content_free(result)
        self.assertFalse((self.root / PRIVATE_REVIEW_DIR).exists())
        self.assertEqual(
            (self.root / "knowledge/index.md").is_file(), True
        )

    def test_exact_destination_and_knowledge_path_are_preserved_content_free(
        self,
    ) -> None:
        _source, item, _staged = self.make_source()
        exact = "knowledge/New Folder/Caf\u00e9 Name.md"
        result = self.propose(item, destination=exact)
        self.assertTrue(result.ok, result.manifest())
        assert result.proposal is not None
        self.assertEqual(result.proposal.knowledge_path, "knowledge")
        self.assertEqual(result.proposal.destination, exact)
        manifest = result.manifest()
        self.assertEqual(manifest["knowledge_path"], "knowledge")
        self.assertEqual(manifest["destination"], exact)
        self.assert_content_free(result)
        state = json.loads(
            (self.root / PRIVATE_REVIEW_STATE).read_text(encoding="utf-8")
        )
        self.assertEqual(state["version"], 2)
        self.assertEqual(state["records"][0]["knowledge_path"], "knowledge")
        self.assertEqual(state["records"][0]["destination"], exact)
        self.assert_state_content_free()
        rendered = render_approval_binding(result.proposal)
        self.assertIn("knowledge_path: knowledge", rendered)
        self.assertIn(
            "destination: "
            + render_candidate_preview(exact.encode("utf-8")),
            rendered,
        )
        self.assertNotIn(SENTINEL, rendered)
        self.assertNotIn(RAW_SENTINEL, rendered)
        alias = self.propose(
            item, destination="knowledge/New Folder/caf\u00e9 name.md"
        )
        self.assertTrue(alias.ok, alias.manifest())
        self.assertNotEqual(alias.proposal_id, result.proposal_id)

    def test_symlink_parent_hardlink_and_knowledge_aliases_are_refused(
        self,
    ) -> None:
        _source, item, _staged = self.make_source()
        self.write_bytes("elsewhere/target.md", PRESENT_BYTES)
        (self.root / "knowledge/concepts").mkdir(parents=True)
        link = self.root / "knowledge/concepts/link.md"
        link.symlink_to("../../elsewhere/target.md")
        final_link = self.propose(
            item, destination="knowledge/concepts/link.md"
        )
        self.assertFalse(final_link.ok)
        self.assertIn("symlink", final_link.reason)
        self.assertFalse((self.root / PRIVATE_REVIEW_DIR).exists())
        link.unlink()

        parent_link = self.root / "knowledge/linkdir"
        parent_link.symlink_to("../elsewhere", target_is_directory=True)
        via_parent = self.propose(
            item, destination="knowledge/linkdir/target.md"
        )
        self.assertFalse(via_parent.ok)
        self.assertIn("symlink", via_parent.reason)
        self.assertFalse((self.root / PRIVATE_REVIEW_DIR).exists())
        parent_link.unlink()

        self.write_bytes("knowledge/concepts/original.md", PRESENT_BYTES)
        os.link(
            self.root / "knowledge/concepts/original.md",
            self.root / "knowledge/concepts/hard.md",
        )
        hard = self.propose(
            item,
            destination="knowledge/concepts/hard.md",
            state=PRESENT,
        )
        self.assertFalse(hard.ok)
        self.assertIn("hard link alias", hard.reason)
        self.assertFalse((self.root / PRIVATE_REVIEW_DIR).exists())

        real_knowledge = self.root / "knowledge-real"
        (self.root / "knowledge").rename(real_knowledge)
        (self.root / "knowledge").symlink_to(
            real_knowledge.name, target_is_directory=True
        )
        symlinked_knowledge = self.propose(item)
        self.assertFalse(symlinked_knowledge.ok)
        self.assertEqual(
            symlinked_knowledge.reason, REASON_CONFIGURED_KNOWLEDGE_PATH
        )
        self.assertFalse((self.root / PRIVATE_REVIEW_DIR).exists())

    def test_on_disk_entry_names_reject_case_and_normalization_aliases(
        self,
    ) -> None:
        _source, item, _staged = self.make_source()
        self.write_bytes("knowledge/Concepts/Case.md", PRESENT_BYTES)
        self.write_bytes(
            "knowledge/Concepts/Cafe\u0301.md", PRESENT_BYTES
        )
        real_scandir = os.scandir

        class Entry:
            def __init__(self, name: str) -> None:
                self.name = name

        class FakeScandir:
            def __init__(self, names: list[str]) -> None:
                self._names = names

            def __enter__(self) -> object:
                return iter([Entry(name) for name in self._names])

            def __exit__(self, *_exc: object) -> bool:
                return False

        def variant_scandir(fd: int):
            with real_scandir(fd) as entries:
                names = [entry.name for entry in entries]
            names = [
                "case.md" if name == "Case.md" else name for name in names
            ]
            names = [
                "Caf\u00e9.md" if name == "Cafe\u0301.md" else name
                for name in names
            ]
            return FakeScandir(names)

        with patch.object(
            sensitivity_review.os, "scandir", side_effect=variant_scandir
        ):
            case_alias = self.propose(
                item,
                destination="knowledge/Concepts/Case.md",
                state=PRESENT,
            )
            normalization_alias = self.propose(
                item,
                destination="knowledge/Concepts/Cafe\u0301.md",
                state=PRESENT,
            )
        self.assertFalse(case_alias.ok)
        self.assertIn("alias", case_alias.reason)
        self.assertFalse(normalization_alias.ok)
        self.assertIn("alias", normalization_alias.reason)
        self.assertFalse((self.root / PRIVATE_REVIEW_DIR).exists())

        exact = self.propose(
            item,
            destination="knowledge/Concepts/Case.md",
            state=PRESENT,
        )
        self.assertTrue(exact.ok, exact.manifest())

    def test_unverifiable_entry_names_fail_closed(self) -> None:
        _source, item, _staged = self.make_source()
        self.write_bytes("knowledge/Concepts/Target.md", PRESENT_BYTES)
        with patch.object(
            sensitivity_review.os,
            "scandir",
            side_effect=OSError("unsupported entry names"),
        ):
            blocked = self.propose(
                item,
                destination="knowledge/Concepts/Target.md",
                state=PRESENT,
            )
        self.assertFalse(blocked.ok)
        self.assertEqual(
            blocked.reason, "destination path entry names cannot be verified"
        )
        self.assertNotIn("unsupported entry names", repr(blocked))
        self.assertFalse((self.root / PRIVATE_REVIEW_DIR).exists())

    def test_configured_knowledge_path_oserror_is_fixed_blocked(self) -> None:
        _source, item, _staged = self.make_source()
        with patch.object(
            sensitivity_review,
            "load_config",
            side_effect=OSError("permission denied"),
        ):
            blocked = self.propose(item)
        self.assertFalse(blocked.ok)
        self.assertEqual(blocked.reason, REASON_CONFIGURED_KNOWLEDGE_PATH)
        self.assertNotIn("permission denied", repr(blocked))
        self.assertFalse((self.root / PRIVATE_REVIEW_DIR).exists())

    def test_proposal_rechecks_config_and_destination_after_candidate_storage(
        self,
    ) -> None:
        _source, item, _staged = self.make_source()
        real_store = sensitivity_review._store_candidate

        def store_then_change_config(*args: object, **kwargs: object):
            result = real_store(*args, **kwargs)
            if result[0] == "":
                (self.root / "shelves").mkdir(exist_ok=True)
                save_config(self.root, Config(knowledge_path="shelves"))
            return result

        with patch.object(
            sensitivity_review,
            "_store_candidate",
            side_effect=store_then_change_config,
        ):
            config_changed = self.propose(item)
        self.assertFalse(config_changed.ok)
        self.assertEqual(
            config_changed.reason, REASON_KNOWLEDGE_PATH_CHANGED
        )
        state_path = self.root / PRIVATE_REVIEW_STATE
        self.assertFalse(state_path.exists())
        candidate_files = list(
            (self.root / PRIVATE_REVIEW_CANDIDATES_DIR).iterdir()
        )
        self.assertEqual(len(candidate_files), 1)
        self.assertEqual(candidate_files[0].read_bytes(), CANDIDATE)
        save_config(self.root, Config(knowledge_path="knowledge"))

        _source2, item2, _staged2 = self.make_source(
            "knowledge/inbox/storage.txt", "storage raw\n"
        )

        def store_then_create_destination(
            *args: object, **kwargs: object
        ):
            result = real_store(*args, **kwargs)
            if result[0] == "":
                self.write_bytes(
                    "knowledge/concepts/shared.md", PRESENT_BYTES
                )
            return result

        with patch.object(
            sensitivity_review,
            "_store_candidate",
            side_effect=store_then_create_destination,
        ):
            destination_changed = self.propose(
                item2, destination="knowledge/concepts/shared.md"
            )
        self.assertFalse(destination_changed.ok)
        self.assertEqual(
            destination_changed.reason, REASON_DESTINATION_MISMATCH
        )
        self.assertFalse(state_path.exists())

    def test_approval_binding_escapes_paths_ascii_injectively(self) -> None:
        _source, item, _staged = self.make_source()
        nfc = "knowledge/Concepts/Caf\u00e9.md"
        nfd = "knowledge/Concepts/Cafe\u0301.md"
        nfc_result = self.propose(item, destination=nfc)
        nfd_result = self.propose(item, destination=nfd)
        self.assertTrue(nfc_result.ok, nfc_result.manifest())
        self.assertTrue(nfd_result.ok, nfd_result.manifest())
        assert nfc_result.proposal is not None
        assert nfd_result.proposal is not None
        self.assertNotEqual(nfc_result.proposal_id, nfd_result.proposal_id)
        nfc_binding = render_approval_binding(nfc_result.proposal)
        nfd_binding = render_approval_binding(nfd_result.proposal)
        self.assertTrue(nfc_binding.isascii())
        self.assertTrue(nfd_binding.isascii())
        self.assertIn("destination: knowledge/Concepts/Caf\\u00e9.md", nfc_binding)
        self.assertIn("destination: knowledge/Concepts/Cafe\\u0301.md", nfd_binding)
        self.assertNotEqual(nfc_binding, nfd_binding)

        literal = dataclasses.replace(
            nfc_result.proposal,
            knowledge_path="knowledge\\Concepts",
            destination="knowledge/Concepts/Caf\\u00e9.md",
        )
        literal_binding = render_approval_binding(literal)
        self.assertTrue(literal_binding.isascii())
        expected_knowledge = render_candidate_preview(
            literal.knowledge_path.encode("utf-8")
        )
        expected_destination = render_candidate_preview(
            literal.destination.encode("utf-8")
        )
        encoded_unicode = render_candidate_preview(
            nfc.encode("utf-8")
        )
        self.assertIn(
            f"knowledge_path: {expected_knowledge}", literal_binding
        )
        self.assertIn(
            f"destination: {expected_destination}", literal_binding
        )
        self.assertNotEqual(expected_destination, encoded_unicode)
        self.assertIn("\\\\", expected_destination)

    def test_staged_source_must_remain_private_and_exact(self) -> None:
        _source, item, staged = self.make_source()
        staged_file = self.root / staged.staged_path
        staging_dir = self.root / ".projectbrain-private/inbox/staging"
        os.chmod(staging_dir, 0o755)
        unsafe_dir = self.propose(item)
        self.assertFalse(unsafe_dir.ok)
        self.assertIn("not private", unsafe_dir.reason)
        self.assertEqual(staging_dir.stat().st_mode & 0o777, 0o755)
        os.chmod(staging_dir, 0o700)

        original = staged_file.read_bytes()
        staged_file.write_bytes(b"tampered source\n")
        os.chmod(staged_file, 0o600)
        tampered = self.propose(item)
        self.assertFalse(tampered.ok)
        self.assertIn("digest changed", tampered.reason)
        self.assertEqual(staged_file.read_bytes(), b"tampered source\n")
        self.assertFalse((self.root / PRIVATE_REVIEW_DIR).exists())

        staged_file.unlink()
        missing = self.propose(item)
        self.assertFalse(missing.ok)
        self.assertIn("missing", missing.reason)
        self.assertEqual(
            (self.root / "knowledge/inbox/meeting.txt").read_bytes(),
            RAW_TEXT.encode(),
        )
        del original


class PreviewTests(ReviewCase):
    def test_preview_is_read_only_for_missing_or_invalid_proposals(self) -> None:
        invalid = candidate_preview(self.root, f"{SENTINEL}-invalid")
        self.assertFalse(invalid.ok)
        self.assertEqual(invalid.reason, "invalid proposal id")
        self.assert_content_free(invalid)
        missing = candidate_preview(self.root, "rewrite-" + "0" * 64)
        self.assertFalse(missing.ok)
        self.assertEqual(missing.reason, "proposal is missing")
        self.assertFalse((self.root / PRIVATE_DIR).exists())

    def test_preview_rendering_is_injective_ascii_and_escapes_all_controls(
        self,
    ) -> None:
        invisible = (
            "\u202e right-to-left\r\n\u00a0\u00ad\u200b"
            "\u2060\ufe0f\ufeff\u2028\u2029\U0001f600"
        )
        candidate = (
            b"line one\n\x1b[31mred\x1b[0m "
            + invisible.encode("utf-8")
            + b"\xff invalid byte\t"
            + SENTINEL.encode()
            + b"\n\\u001b literal\n"
        )
        rendered = render_candidate_preview(candidate)
        self.assertTrue(rendered.isascii())
        self.assertNotIn("\x1b", rendered)
        self.assertNotIn("\r", rendered)
        self.assertNotIn("\t", rendered)
        self.assertNotIn("\n", rendered)
        self.assertNotIn("\u202e", rendered)
        self.assertNotIn("\u00a0", rendered)
        self.assertIn("\\n", rendered)
        self.assertIn("\\u001b", rendered)
        self.assertIn("\\u00a0", rendered)
        self.assertIn("\\u00ad", rendered)
        self.assertIn("\\u200b", rendered)
        self.assertIn("\\u2060", rendered)
        self.assertIn("\\ufe0f", rendered)
        self.assertIn("\\ufeff", rendered)
        self.assertIn("\\u2028", rendered)
        self.assertIn("\\u2029", rendered)
        self.assertIn("\\U0001f600", rendered)
        self.assertIn("\\\\u001b", rendered)
        self.assertIn("\\xff", rendered)
        self.assertIn(SENTINEL, rendered)
        self.assertNotIn(RAW_SENTINEL, rendered)
        with self.assertRaises(TypeError):
            render_candidate_preview("not bytes")  # type: ignore[arg-type]

    def test_preview_representation_has_no_escape_or_unicode_collisions(
        self,
    ) -> None:
        rendered_single = {
            render_candidate_preview(bytes([value])): value
            for value in range(256)
        }
        self.assertEqual(len(rendered_single), 256)
        pairs = (
            (b"\\x1b", b"\x1b"),
            (b"\\u001b", b"\x1b"),
            (b"\\xff", b"\xff"),
            (b"\x80", "\u0080".encode("utf-8")),
            (b"\\n", b"\n"),
            (b"\\\\", b"\\"),
            ("\u00a0".encode(), b" "),
            ("\u202e".encode(), b"\\u202e"),
            (b"\\U0001f600", "\U0001f600".encode("utf-8")),
            ("\u2028".encode(), b"\n"),
        )
        left_rendered_values = set()
        for left, right in pairs:
            left_rendered = render_candidate_preview(left)
            right_rendered = render_candidate_preview(right)
            self.assertNotEqual(
                left_rendered, right_rendered, (left, right)
            )
            self.assertTrue(left_rendered.isascii())
            self.assertTrue(right_rendered.isascii())
            left_rendered_values.add(left_rendered)
        self.assertEqual(len(left_rendered_values), len(pairs))
        combined = b"".join(
            (b"\\", b"\n", b"n", b"\xff", b"\x80")
        )
        self.assertEqual(
            render_candidate_preview(combined).isascii(), True
        )

    def test_preview_errors_never_disclose_candidate_content(self) -> None:
        _source, item, _staged = self.make_source()
        result = self.propose(item)
        assert result.proposal_id is not None
        candidate_file = self.candidate_path(result.proposal_id)
        candidate_file.write_bytes(b"tampered")
        os.chmod(candidate_file, 0o600)
        preview = candidate_preview(self.root, result.proposal_id)
        self.assertFalse(preview.ok)
        self.assertEqual(preview.reason, "candidate changed since proposal")
        self.assert_content_free(preview)


class DecisionTests(ReviewCase):
    def test_explicit_approval_and_rejection_bind_exact_values(self) -> None:
        _source, item, _staged = self.make_source()
        proposed = self.propose(item)
        assert proposed.proposal_id is not None
        for decision in (1, 0, "yes", None):
            with self.subTest(decision=decision):
                blocked = review_decision(
                    self.root,
                    proposed.proposal_id,
                    approved=decision,  # type: ignore[arg-type]
                )
                self.assertFalse(blocked.ok)
                self.assertEqual(blocked.reason, REASON_REVIEW_DECISION)
                self.assert_content_free(blocked)
        restricted = review_decision(
            self.root, proposed.proposal_id, approved=True
        )
        self.assertFalse(restricted.ok)
        self.assertEqual(
            restricted.reason, REASON_INTERACTIVE_APPROVAL_REQUIRED
        )
        self.assert_content_free(restricted)
        approved = self.approve(proposed.proposal_id)
        self.assertTrue(approved.ok, approved.manifest())
        self.assertEqual(approved.status, "approved")
        self.assertTrue(approved.approved)
        self.assertTrue(approved.changed)
        self.assert_content_free(approved)
        assert approved.proposal is not None
        assert approved.proposal.review is not None
        self.assertIs(approved.proposal.review.approved, True)
        self.assertEqual(approved.proposal.review.source, proposed.proposal.source)
        self.assertEqual(
            approved.proposal.review.destination, proposed.proposal.destination
        )
        self.assertEqual(
            approved.proposal.review.expected_destination_state,
            proposed.proposal.expected_destination_state,
        )
        repeated = self.approve(proposed.proposal_id)
        self.assertTrue(repeated.ok)
        self.assertFalse(repeated.changed)
        conflict = review_decision(
            self.root, proposed.proposal_id, approved=False
        )
        self.assertFalse(conflict.ok)
        self.assertEqual(
            conflict.reason,
            "proposal already has a conflicting review decision",
        )
        self.assert_state_content_free()

        _source2, item2, _staged2 = self.make_source(
            "knowledge/inbox/other.txt", "other synthetic source\n"
        )
        rejected_proposal = self.propose(item2)
        assert rejected_proposal.proposal_id is not None
        rejected = review_decision(
            self.root, rejected_proposal.proposal_id, approved=False
        )
        self.assertTrue(rejected.ok, rejected.manifest())
        self.assertEqual(rejected.status, "rejected")
        self.assertTrue(rejected.rejected)
        self.assertFalse(rejected.approved)
        self.assertEqual(
            review_decision(
                self.root, rejected_proposal.proposal_id, approved=False
            ).status,
            "rejected",
        )
        low_level_approved = review_decision(
            self.root, rejected_proposal.proposal_id, approved=True
        )
        self.assertFalse(low_level_approved.ok)
        self.assertEqual(
            low_level_approved.reason,
            REASON_INTERACTIVE_APPROVAL_REQUIRED,
        )
        blocked = self.attempt_approve(rejected_proposal.proposal_id)
        self.assertFalse(blocked.ok)
        self.assertEqual(
            blocked.reason,
            "proposal already has a conflicting review decision",
        )
        self.assert_content_free(blocked)

    def test_approval_verification_matches_and_stale_values_are_refused(
        self,
    ) -> None:
        _source, item, _staged = self.make_source()
        proposed = self.propose(item)
        assert proposed.proposal_id is not None
        unreviewed = verify_approval_record(
            self.root,
            proposed.proposal_id,
            current_source=SourceVersion(item.input_id, item.digest),
            current_candidate=CANDIDATE,
            current_destination="knowledge/concepts/shared.md",
            current_destination_state=ABSENT,
        )
        self.assertFalse(unreviewed.ok)
        self.assertEqual(unreviewed.reason, REASON_NOT_APPROVED)
        self.approve(proposed.proposal_id)
        source = SourceVersion(item.input_id, item.digest)
        matched = verify_approval_record(
            self.root,
            proposed.proposal_id,
            current_source=source,
            current_candidate=CANDIDATE,
            current_destination="knowledge/concepts/shared.md",
            current_destination_state=ABSENT,
        )
        self.assertTrue(matched.matched, matched.reason)
        self.assert_content_free(matched)
        stale = (
            (
                {
                    "current_source": SourceVersion(
                        item.input_id, "0" * 64
                    )
                },
                REASON_SOURCE_CHANGED,
            ),
            (
                {"current_candidate": b"changed candidate"},
                REASON_CANDIDATE_CHANGED,
            ),
            (
                {"current_destination": "knowledge/concepts/other.md"},
                REASON_DESTINATION_CHANGED,
            ),
            (
                {"current_destination_state": PRESENT},
                REASON_DESTINATION_STATE_CHANGED,
            ),
        )
        for overrides, reason in stale:
            with self.subTest(reason=reason):
                kwargs: dict[str, object] = {
                    "current_source": source,
                    "current_candidate": CANDIDATE,
                    "current_destination": "knowledge/concepts/shared.md",
                    "current_destination_state": ABSENT,
                }
                kwargs.update(overrides)
                outcome = verify_approval_record(
                    self.root,
                    proposed.proposal_id,
                    **kwargs,  # type: ignore[arg-type]
                )
                self.assertFalse(outcome.ok)
                self.assertEqual(outcome.reason, reason)
                self.assert_content_free(outcome)

        self.write_bytes("knowledge/concepts/shared.md", PRESENT_BYTES)
        present_proposal = self.propose(item, state=PRESENT)
        assert present_proposal.proposal_id is not None
        self.approve(present_proposal.proposal_id)
        self.assertTrue(
            verify_approval_record(
                self.root,
                present_proposal.proposal_id,
                current_source=source,
                current_candidate=CANDIDATE,
                current_destination="knowledge/concepts/shared.md",
                current_destination_state=PRESENT,
            ).matched
        )
        empty_present = DestinationState.present(
            hashlib.sha256(b"").hexdigest(), 0
        )
        self.assertEqual(
            verify_approval_record(
                self.root,
                present_proposal.proposal_id,
                current_source=source,
                current_candidate=CANDIDATE,
                current_destination="knowledge/concepts/shared.md",
                current_destination_state=empty_present,
            ).reason,
            REASON_DESTINATION_STATE_CHANGED,
        )

    def test_actual_destination_absent_and_present_states_are_verified(
        self,
    ) -> None:
        _source, item, _staged = self.make_source()
        destination = "knowledge/concepts/generic.md"
        missing = self.propose(
            item, destination=destination, state=PRESENT
        )
        self.assertFalse(missing.ok)
        self.assertEqual(missing.reason, REASON_DESTINATION_MISMATCH)
        self.assertFalse((self.root / PRIVATE_REVIEW_DIR).exists())

        self.write_bytes(destination, PRESENT_BYTES)
        wrong_absent = self.propose(
            item, destination=destination, state=ABSENT
        )
        self.assertFalse(wrong_absent.ok)
        self.assertEqual(wrong_absent.reason, REASON_DESTINATION_MISMATCH)
        wrong_digest = DestinationState.present(
            hashlib.sha256(b"different bytes!!\n").hexdigest(),
            len(PRESENT_BYTES),
        )
        mismatch = self.propose(
            item, destination=destination, state=wrong_digest
        )
        self.assertFalse(mismatch.ok)
        self.assertEqual(mismatch.reason, REASON_DESTINATION_MISMATCH)

        matching = self.propose(
            item, destination=destination, state=PRESENT
        )
        self.assertTrue(matching.ok, matching.manifest())
        assert matching.proposal_id is not None
        state = json.loads(
            (self.root / PRIVATE_REVIEW_STATE).read_text(encoding="utf-8")
        )
        record = next(
            entry
            for entry in state["records"]
            if entry["proposal_id"] == matching.proposal_id
        )
        self.assertIsNone(record["review"])

        self.write_bytes(destination, b"changed destination content\n")
        repeated = self.propose(
            item, destination=destination, state=PRESENT
        )
        self.assertFalse(repeated.ok)
        self.assertEqual(repeated.reason, REASON_DESTINATION_MISMATCH)
        changed_before_approval = self.attempt_approve(matching.proposal_id)
        self.assertFalse(changed_before_approval.ok)
        self.assertEqual(
            changed_before_approval.reason,
            REASON_DESTINATION_STATE_CHANGED,
        )
        state = json.loads(
            (self.root / PRIVATE_REVIEW_STATE).read_text(encoding="utf-8")
        )
        record = next(
            entry
            for entry in state["records"]
            if entry["proposal_id"] == matching.proposal_id
        )
        self.assertIsNone(record["review"])

        self.write_bytes(destination, PRESENT_BYTES)
        approved = self.attempt_approve(matching.proposal_id)
        self.assertTrue(approved.ok, approved.manifest())
        source = SourceVersion(item.input_id, item.digest)
        matched = verify_approval_record(
            self.root,
            matching.proposal_id,
            current_source=source,
            current_candidate=CANDIDATE,
            current_destination=destination,
            current_destination_state=PRESENT,
        )
        self.assertTrue(matched.matched, matched.reason)
        self.write_bytes(destination, b"changed after approval\n")
        stale = verify_approval_record(
            self.root,
            matching.proposal_id,
            current_source=source,
            current_candidate=CANDIDATE,
            current_destination=destination,
            current_destination_state=PRESENT,
        )
        self.assertFalse(stale.ok)
        self.assertEqual(
            stale.reason, REASON_DESTINATION_STATE_CHANGED
        )
        self.write_bytes(destination, PRESENT_BYTES)
        self.assertTrue(
            verify_approval_record(
                self.root,
                matching.proposal_id,
                current_source=source,
                current_candidate=CANDIDATE,
                current_destination=destination,
                current_destination_state=PRESENT,
            ).matched
        )

        empty_destination = "knowledge/concepts/empty.md"
        self.write_bytes(empty_destination, b"")
        empty_state = DestinationState.present(
            hashlib.sha256(b"").hexdigest(), 0
        )
        empty_absent = self.propose(
            item, destination=empty_destination, state=ABSENT
        )
        self.assertFalse(empty_absent.ok)
        self.assertEqual(
            empty_absent.reason, REASON_DESTINATION_MISMATCH
        )
        empty_present = self.propose(
            item, destination=empty_destination, state=empty_state
        )
        self.assertTrue(empty_present.ok, empty_present.manifest())

    def test_configured_knowledge_path_changes_invalidate_binding(self) -> None:
        _source, item, _staged = self.make_source()
        proposed = self.propose(item)
        assert proposed.proposal_id is not None
        self.approve(proposed.proposal_id)
        source = SourceVersion(item.input_id, item.digest)
        current = {
            "current_source": source,
            "current_candidate": CANDIDATE,
            "current_destination": "knowledge/concepts/shared.md",
            "current_destination_state": ABSENT,
        }
        self.assertTrue(
            verify_approval_record(
                self.root, proposed.proposal_id, **current
            ).matched
        )
        save_config(self.root, Config(knowledge_path="shelves"))
        (self.root / "shelves").mkdir()
        changed = verify_approval_record(
            self.root, proposed.proposal_id, **current
        )
        self.assertFalse(changed.ok)
        self.assertEqual(changed.reason, REASON_KNOWLEDGE_PATH_CHANGED)
        stale_approve = self.attempt_approve(proposed.proposal_id)
        self.assertFalse(stale_approve.ok)
        self.assertEqual(
            stale_approve.reason, REASON_KNOWLEDGE_PATH_CHANGED
        )
        outside = self.propose(item)
        self.assertFalse(outside.ok)
        self.assertEqual(outside.reason, REASON_DESTINATION)

        bindings = str(item.input_id), str(item.digest), CANDIDATE
        new_valid = propose_review(
            self.root,
            bindings[0],
            bindings[1],
            bindings[2],
            destination="shelves/concepts/generic.md",
            expected_destination_state=ABSENT,
        )
        self.assertTrue(new_valid.ok, new_valid.manifest())
        assert new_valid.proposal is not None
        self.assertEqual(new_valid.proposal.knowledge_path, "shelves")
        self.assertNotEqual(new_valid.proposal_id, proposed.proposal_id)
        self.assertFalse(new_valid.manifest()["published"])
        self.assert_content_free(new_valid)

        save_config(self.root, Config(knowledge_path="knowledge"))
        restored = verify_approval_record(
            self.root, proposed.proposal_id, **current
        )
        self.assertTrue(restored.matched, restored.reason)
        new_stale = self.attempt_approve(new_valid.proposal.proposal_id)
        self.assertFalse(new_stale.ok)
        self.assertEqual(
            new_stale.reason, REASON_KNOWLEDGE_PATH_CHANGED
        )

    def test_verify_approval_observes_actual_destination_and_refuses_alias(
        self,
    ) -> None:
        _source, item, _staged = self.make_source()
        proposed = self.propose(item)
        assert proposed.proposal_id is not None
        self.approve(proposed.proposal_id)
        source = SourceVersion(item.input_id, item.digest)
        destination = "knowledge/concepts/shared.md"
        self.write_bytes(destination, PRESENT_BYTES)
        actual_changed = verify_approval_record(
            self.root,
            proposed.proposal_id,
            current_source=source,
            current_candidate=CANDIDATE,
            current_destination=destination,
            current_destination_state=ABSENT,
        )
        self.assertFalse(actual_changed.ok)
        self.assertEqual(
            actual_changed.reason, REASON_DESTINATION_STATE_CHANGED
        )
        alias = verify_approval_record(
            self.root,
            proposed.proposal_id,
            current_source=source,
            current_candidate=CANDIDATE,
            current_destination="knowledge/../" + destination,
            current_destination_state=ABSENT,
        )
        self.assertFalse(alias.ok)
        self.assertEqual(alias.reason, REASON_CURRENT_DESTINATION)

        (self.root / destination).unlink()
        (self.root / destination).symlink_to("other.md")
        symlinked = verify_approval_record(
            self.root,
            proposed.proposal_id,
            current_source=source,
            current_candidate=CANDIDATE,
            current_destination=destination,
            current_destination_state=ABSENT,
        )
        self.assertFalse(symlinked.ok)
        self.assertIn("symlink", symlinked.reason)
        self.assert_content_free(symlinked)

    def test_approve_rechecks_config_and_destination_after_confirm(
        self,
    ) -> None:
        _source, item, _staged = self.make_source()
        proposed = self.propose(item)
        assert proposed.proposal_id is not None
        state_path = self.root / PRIVATE_REVIEW_STATE

        def change_config(_proposal, _candidate) -> bool:
            (self.root / "shelves").mkdir(exist_ok=True)
            save_config(self.root, Config(knowledge_path="shelves"))
            return True

        config_changed = approve_review(
            self.root, proposed.proposal_id, confirm=change_config
        )
        self.assertFalse(config_changed.ok)
        self.assertEqual(
            config_changed.reason, REASON_KNOWLEDGE_PATH_CHANGED
        )
        state = json.loads(state_path.read_text(encoding="utf-8"))
        record = next(
            entry
            for entry in state["records"]
            if entry["proposal_id"] == proposed.proposal_id
        )
        self.assertIsNone(record["review"])
        save_config(self.root, Config(knowledge_path="knowledge"))

        def change_destination(_proposal, _candidate) -> bool:
            self.write_bytes(
                "knowledge/concepts/shared.md", PRESENT_BYTES
            )
            return True

        destination_changed = approve_review(
            self.root, proposed.proposal_id, confirm=change_destination
        )
        self.assertFalse(destination_changed.ok)
        self.assertEqual(
            destination_changed.reason,
            REASON_DESTINATION_STATE_CHANGED,
        )
        state = json.loads(state_path.read_text(encoding="utf-8"))
        record = next(
            entry
            for entry in state["records"]
            if entry["proposal_id"] == proposed.proposal_id
        )
        self.assertIsNone(record["review"])
        self.assert_content_free(destination_changed)

    def test_tampered_candidate_state_and_missing_source_fail_closed(
        self,
    ) -> None:
        source, item, staged = self.make_source()
        proposed = self.propose(item)
        assert proposed.proposal_id is not None
        self.approve(proposed.proposal_id)
        candidate_file = self.candidate_path(proposed.proposal_id)
        original_candidate = candidate_file.read_bytes()
        candidate_file.write_bytes(b"same length tampered? no\n")
        os.chmod(candidate_file, 0o600)
        tampered_candidate = verify_approval_record(
            self.root,
            proposed.proposal_id,
            current_source=SourceVersion(item.input_id, item.digest),
            current_candidate=CANDIDATE,
            current_destination="knowledge/concepts/shared.md",
            current_destination_state=ABSENT,
        )
        self.assertFalse(tampered_candidate.ok)
        self.assertEqual(
            tampered_candidate.reason, "candidate changed since proposal"
        )
        candidate_file.unlink()
        missing_candidate = candidate_preview(
            self.root, proposed.proposal_id
        )
        self.assertFalse(missing_candidate.ok)
        self.assertEqual(missing_candidate.reason, "candidate is missing")
        candidate_file.write_bytes(original_candidate)
        os.chmod(candidate_file, 0o600)

        state_path = self.root / PRIVATE_REVIEW_STATE
        original_state = state_path.read_bytes()
        state = json.loads(original_state.decode("utf-8"))
        state["records"][0]["review"]["destination"] = "knowledge/concepts/other.md"
        state_path.write_text(
            json.dumps(state, sort_keys=True) + "\n", encoding="utf-8"
        )
        os.chmod(state_path, 0o600)
        tampered_state = candidate_preview(self.root, proposed.proposal_id)
        self.assertFalse(tampered_state.ok)
        self.assertEqual(tampered_state.reason, "review storage is malformed")
        self.assert_content_free(tampered_state)
        state_path.write_bytes(original_state)
        os.chmod(state_path, 0o600)

        staged_file = self.root / staged.staged_path
        staged_file.unlink()
        missing_source = self.attempt_approve(proposed.proposal_id)
        self.assertFalse(missing_source.ok)
        self.assertEqual(
            source.read_bytes(), RAW_TEXT.encode()
        )
        self.assert_content_free(missing_source)

    def test_preview_after_approval_does_not_expose_review_in_state(self) -> None:
        _source, item, _staged = self.make_source()
        proposed = self.propose(item)
        assert proposed.proposal_id is not None
        self.approve(proposed.proposal_id)
        state_text = (self.root / PRIVATE_REVIEW_STATE).read_text(
            encoding="utf-8"
        )
        self.assertIn('"approved":true', state_text)
        self.assertNotIn(SENTINEL, state_text)


    def test_verify_approval_record_rereads_actual_staged_source(self) -> None:
        _source, item, staged = self.make_source()
        proposed = self.propose(item)
        assert proposed.proposal_id is not None
        self.approve(proposed.proposal_id)
        source = SourceVersion(item.input_id, item.digest)
        staged_file = self.root / staged.staged_path
        original = staged_file.read_bytes()
        matched = verify_approval_record(
            self.root,
            proposed.proposal_id,
            current_source=source,
            current_candidate=CANDIDATE,
            current_destination="knowledge/concepts/shared.md",
            current_destination_state=ABSENT,
        )
        self.assertTrue(matched.matched, matched.reason)

        staged_file.write_bytes(b"changed staged source\n")
        os.chmod(staged_file, 0o600)
        changed = verify_approval_record(
            self.root,
            proposed.proposal_id,
            current_source=source,
            current_candidate=CANDIDATE,
            current_destination="knowledge/concepts/shared.md",
            current_destination_state=ABSENT,
        )
        self.assertFalse(changed.ok)
        self.assertIn("digest changed", changed.reason)
        self.assert_content_free(changed)
        self.assertNotIn(RAW_SENTINEL, repr(changed))

        staged_file.write_bytes(original)
        os.chmod(staged_file, 0o600)
        self.assertTrue(
            verify_approval_record(
                self.root,
                proposed.proposal_id,
                current_source=source,
                current_candidate=CANDIDATE,
                current_destination="knowledge/concepts/shared.md",
                current_destination_state=ABSENT,
            ).matched
        )
        staged_file.unlink()
        missing = verify_approval_record(
            self.root,
            proposed.proposal_id,
            current_source=source,
            current_candidate=CANDIDATE,
            current_destination="knowledge/concepts/shared.md",
            current_destination_state=ABSENT,
        )
        self.assertFalse(missing.ok)
        self.assertIn("missing", missing.reason)
        self.assertEqual(
            (self.root / "knowledge/inbox/meeting.txt").read_bytes(),
            RAW_TEXT.encode(),
        )

    def test_state_version_is_strict_integer_and_records_unauthenticated(
        self,
    ) -> None:
        _source, item, _staged = self.make_source()
        proposed = self.propose(item)
        assert proposed.proposal_id is not None
        self.assertFalse(proposed.manifest()["authenticated"])
        state_path = self.root / PRIVATE_REVIEW_STATE
        original = json.loads(state_path.read_text(encoding="utf-8"))
        for bad_version in (True, False, 1.0, "1"):
            with self.subTest(version=bad_version):
                tampered = dict(original, version=bad_version)
                state_path.write_text(
                    json.dumps(tampered, sort_keys=True) + "\n",
                    encoding="utf-8",
                )
                os.chmod(state_path, 0o600)
                preview = candidate_preview(self.root, proposed.proposal_id)
                self.assertFalse(preview.ok)
                self.assertEqual(
                    preview.reason, "review storage is malformed"
                )
        state_path.write_text(
            json.dumps(dict(original, version=1), sort_keys=True) + "\n",
            encoding="utf-8",
        )
        os.chmod(state_path, 0o600)
        self.assertEqual(
            candidate_preview(self.root, proposed.proposal_id).reason,
            REASON_STATE_MIGRATION,
        )
        state_path.write_text(
            json.dumps(dict(original, version=3), sort_keys=True) + "\n",
            encoding="utf-8",
        )
        os.chmod(state_path, 0o600)
        self.assertEqual(
            candidate_preview(self.root, proposed.proposal_id).reason,
            "review storage version is unsupported",
        )
        state_path.write_text(
            json.dumps(original, sort_keys=True) + "\n", encoding="utf-8"
        )
        os.chmod(state_path, 0o600)
        self.assertTrue(candidate_preview(self.root, proposed.proposal_id).ok)

    def test_approve_review_requires_boolean_and_rechecks_after_confirm(
        self,
    ) -> None:
        _source, item, staged = self.make_source(
            "knowledge/inbox/source-one.txt", "source one raw\n"
        )
        proposed = self.propose(item)
        assert proposed.proposal_id is not None
        non_boolean = approve_review(
            self.root,
            proposed.proposal_id,
            confirm=lambda _proposal, _candidate: "yes",  # type: ignore[arg-type,return-value]
        )
        self.assertFalse(non_boolean.ok)
        self.assertEqual(
            non_boolean.reason,
            "approval confirmation must be an explicit boolean",
        )
        cancelled = approve_review(
            self.root,
            proposed.proposal_id,
            confirm=lambda _proposal, _candidate: False,
        )
        self.assertTrue(cancelled.ok)
        self.assertEqual(cancelled.status, CANCELLED_STATUS)
        self.assertFalse(cancelled.approved)

        staged_file = self.root / staged.staged_path
        original_staged = staged_file.read_bytes()

        def tamper_source(_proposal, _candidate) -> bool:
            staged_file.write_bytes(b"tampered source\n")
            os.chmod(staged_file, 0o600)
            return True

        source_changed = approve_review(
            self.root, proposed.proposal_id, confirm=tamper_source
        )
        self.assertFalse(source_changed.ok)
        self.assertIn("digest changed", source_changed.reason)
        state = json.loads(
            (self.root / PRIVATE_REVIEW_STATE).read_text(encoding="utf-8")
        )
        self.assertIsNone(state["records"][0]["review"])
        staged_file.write_bytes(original_staged)
        os.chmod(staged_file, 0o600)

        _source2, item2, _staged2 = self.make_source(
            "knowledge/inbox/source-two.txt", "source two raw\n"
        )
        candidate_tamper_proposal = self.propose(item2)
        assert candidate_tamper_proposal.proposal_id is not None
        tampered_candidate_path = self.candidate_path(
            candidate_tamper_proposal.proposal_id
        )

        def tamper_candidate(_proposal, _candidate) -> bool:
            tampered_candidate_path.write_bytes(b"tampered candidate\n")
            os.chmod(tampered_candidate_path, 0o600)
            return True

        candidate_changed = approve_review(
            self.root,
            candidate_tamper_proposal.proposal_id,
            confirm=tamper_candidate,
        )
        self.assertFalse(candidate_changed.ok)
        self.assertIn("candidate", candidate_changed.reason)
        state = json.loads(
            (self.root / PRIVATE_REVIEW_STATE).read_text(encoding="utf-8")
        )
        candidate_record = next(
            entry
            for entry in state["records"]
            if entry["proposal_id"] == candidate_tamper_proposal.proposal_id
        )
        self.assertIsNone(candidate_record["review"])

        _source3, item3, _staged3 = self.make_source(
            "knowledge/inbox/source-three.txt", "source three raw\n"
        )
        state_proposal = self.propose(item3)
        assert state_proposal.proposal_id is not None

        def replace_state(_proposal, _candidate) -> bool:
            state_path = self.root / PRIVATE_REVIEW_STATE
            state_path.write_text(
                '{"records":[],"version":2}\n', encoding="utf-8"
            )
            os.chmod(state_path, 0o600)
            return True

        state_changed = approve_review(
            self.root, state_proposal.proposal_id, confirm=replace_state
        )
        self.assertFalse(state_changed.ok)
        self.assertEqual(
            state_changed.reason, "review storage changed during decision"
        )
        self.assertEqual(
            json.loads(
                (self.root / PRIVATE_REVIEW_STATE).read_text(encoding="utf-8")
            )["records"],
            [],
        )

class StorageSafetyTests(ReviewCase):
    def test_ignore_tracking_symlink_and_permission_failures_preserve_evidence(
        self,
    ) -> None:
        _source, item, staged = self.make_source()
        staged_file = self.root / staged.staged_path
        self.write(".gitignore", "other/\n")
        ignored = self.propose(item)
        self.assertFalse(ignored.ok)
        self.assertIn("not ignored", ignored.reason)
        self.assertIn(PRIVATE_DIR, ignored.reason)
        self.assertFalse((self.root / PRIVATE_REVIEW_DIR).exists())
        self.write(".gitignore", f"{PRIVATE_DIR}/\n")

        outside = self.base / "outside-review"
        outside.mkdir()
        review_link = self.root / PRIVATE_REVIEW_DIR
        review_link.symlink_to(outside, target_is_directory=True)
        linked = self.propose(item)
        self.assertFalse(linked.ok)
        self.assertIn("symlink", linked.reason)
        self.assertEqual(list(outside.iterdir()), [])
        review_link.unlink()

        result = self.propose(item)
        self.assertTrue(result.ok, result.manifest())
        assert result.proposal_id is not None
        state_before = (self.root / PRIVATE_REVIEW_STATE).read_bytes()

        review_dir = self.root / PRIVATE_REVIEW_DIR
        os.chmod(review_dir, 0o755)
        widened_dir = self.attempt_approve(result.proposal_id)
        self.assertFalse(widened_dir.ok)
        self.assertIn("not private", widened_dir.reason)
        self.assertEqual(review_dir.stat().st_mode & 0o777, 0o755)
        os.chmod(review_dir, 0o700)

        state_path = self.root / PRIVATE_REVIEW_STATE
        os.chmod(state_path, 0o644)
        widened_state = candidate_preview(self.root, result.proposal_id)
        self.assertFalse(widened_state.ok)
        self.assertIn("not private", widened_state.reason)
        self.assertEqual(state_path.stat().st_mode & 0o777, 0o644)
        self.assertEqual(state_path.read_bytes(), state_before)
        os.chmod(state_path, 0o600)

        candidate_file = self.candidate_path(result.proposal_id)
        os.chmod(candidate_file, 0o644)
        widened_candidate = candidate_preview(self.root, result.proposal_id)
        self.assertFalse(widened_candidate.ok)
        self.assertEqual(widened_candidate.reason, "candidate is not private")
        self.assertEqual(candidate_file.stat().st_mode & 0o777, 0o644)
        self.assertEqual(candidate_file.read_bytes(), CANDIDATE)
        os.chmod(candidate_file, 0o600)

        lock = self.root / PRIVATE_REVIEW_LOCK
        os.chmod(lock, 0o644)
        widened_lock = self.attempt_approve(result.proposal_id)
        self.assertFalse(widened_lock.ok)
        self.assertEqual(widened_lock.reason, "review lock is not private")
        self.assertEqual(lock.stat().st_mode & 0o777, 0o644)
        os.chmod(lock, 0o600)

        os.chmod(self.root / ".projectbrain-private/inbox/staging", 0o755)
        source_unsafe = self.attempt_approve(result.proposal_id)
        self.assertFalse(source_unsafe.ok)
        self.assertIn("not private", source_unsafe.reason)
        os.chmod(self.root / ".projectbrain-private/inbox/staging", 0o700)
        self.assertEqual(staged_file.read_bytes(), RAW_TEXT.encode())

        subprocess.run(
            ["git", "add", "-f", PRIVATE_REVIEW_STATE],
            cwd=self.root,
            check=True,
        )
        tracked = self.attempt_approve(result.proposal_id)
        self.assertFalse(tracked.ok)
        self.assertIn("tracked", tracked.reason)
        tracked_file = self.root / PRIVATE_REVIEW_STATE
        self.assertIn(
            PRIVATE_REVIEW_STATE,
            subprocess.run(
                ["git", "ls-files", "--", PRIVATE_REVIEW_STATE],
                cwd=self.root,
                text=True,
                capture_output=True,
                check=True,
            ).stdout,
        )
        tracked_file.write_bytes(state_before)
        os.chmod(tracked_file, 0o600)

    def test_candidate_file_input_is_bounded_untracked_and_not_symlinked(
        self,
    ) -> None:
        candidate = self.write_bytes("drafts/candidate.txt", CANDIDATE)
        loaded = load_candidate_file(self.root, "drafts/candidate.txt")
        self.assertTrue(loaded.ok, loaded.reason)
        self.assertEqual(loaded.read_candidate(), CANDIDATE)
        self.assert_content_free(loaded)
        self.assertEqual(candidate.read_bytes(), CANDIDATE)

        subprocess.run(
            ["git", "add", "--", "drafts/candidate.txt"],
            cwd=self.root,
            check=True,
        )
        tracked = load_candidate_file(self.root, "drafts/candidate.txt")
        self.assertFalse(tracked.ok)
        self.assertEqual(tracked.reason, "candidate file is tracked by Git")

        symlink = self.root / "drafts/link.txt"
        symlink.symlink_to(candidate)
        linked = load_candidate_file(self.root, "drafts/link.txt")
        self.assertFalse(linked.ok)
        self.assertEqual(linked.reason, "candidate file is a symlink")
        self.assertFalse(linked.ok)

        for path in (
            "../escape.txt", "/tmp/escape.txt", ".git/config", "", ".", "./",
        ):
            with self.subTest(path=path):
                unsafe = load_candidate_file(self.root, path)
                self.assertFalse(unsafe.ok)
                self.assert_content_free(unsafe)

        untracked = self.write_bytes("drafts/other.txt", CANDIDATE)
        with patch.object(sensitivity_review, "MAX_CANDIDATE_BYTES", 4):
            oversized = load_candidate_file(
                self.root, "drafts/other.txt"
            )
        self.assertFalse(oversized.ok)
        self.assertEqual(oversized.reason, "candidate exceeds size limit")
        self.assertEqual(untracked.read_bytes(), CANDIDATE)

        stream = load_candidate_stream(io.BytesIO(CANDIDATE))
        self.assertTrue(stream.ok, stream.reason)
        self.assertEqual(stream.read_candidate(), CANDIDATE)
        self.assertNotIn(SENTINEL, repr(stream))
        self.assertNotIn(SENTINEL, json.dumps(stream.manifest()))
        with patch.object(sensitivity_review, "MAX_CANDIDATE_BYTES", 4):
            over_stream = load_candidate_stream(io.BytesIO(b"12345"))
        self.assertFalse(over_stream.ok)
        self.assertEqual(over_stream.reason, "candidate exceeds size limit")

    def test_crash_after_candidate_store_reuses_exact_bytes_without_overwrite(
        self,
    ) -> None:
        _source, item, _staged = self.make_source()
        with patch.object(
            sensitivity_review,
            "_write_state",
            side_effect=sensitivity_review._BlockedError(
                "review update failed"
            ),
        ):
            failed = self.propose(item)
        self.assertFalse(failed.ok)
        self.assertEqual(failed.reason, "review update failed")
        candidates = list(
            (self.root / PRIVATE_REVIEW_CANDIDATES_DIR).iterdir()
        )
        self.assertEqual(len(candidates), 1)
        candidate_file = candidates[0]
        self.assertEqual(candidate_file.read_bytes(), CANDIDATE)
        self.assertEqual(candidate_file.stat().st_mode & 0o777, 0o600)
        self.assertFalse((self.root / PRIVATE_REVIEW_STATE).exists())
        before = candidate_file.stat()
        retried = self.propose(item)
        self.assertTrue(retried.ok, retried.manifest())
        self.assertEqual(
            candidate_file.name,
            f"{retried.proposal_id}.candidate",
        )
        self.assertTrue(retried.changed)
        after = candidate_file.stat()
        self.assertEqual(
            (before.st_dev, before.st_ino), (after.st_dev, after.st_ino)
        )
        self.assertEqual(candidate_file.read_bytes(), CANDIDATE)

    def test_partial_candidate_and_write_failures_are_preserved_for_review(
        self,
    ) -> None:
        _source, item, _staged = self.make_source()
        _source2, item2, _staged2 = self.make_source(
            "knowledge/inbox/second.txt", "second synthetic raw\n"
        )
        first = self.propose(item)
        self.assertTrue(first.ok)
        assert first.proposal_id is not None
        state_before = (self.root / PRIVATE_REVIEW_STATE).read_bytes()

        other_candidate = b"# another exact candidate\n"
        other_id = sensitivity_review.proposal_id_for(
            source_id=item2.input_id,
            source_digest=item2.digest,
            knowledge_path="knowledge",
            destination="knowledge/concepts/shared.md",
            expected_destination_state=ABSENT,
            candidate_digest=hashlib.sha256(other_candidate).hexdigest(),
            candidate_size=len(other_candidate),
        )
        planted = self.candidate_path(other_id)
        planted.write_bytes(CANDIDATE[:5])
        os.chmod(planted, 0o600)
        before_plant = planted.read_bytes()
        blocked = propose_review(
            self.root,
            item2.input_id,
            item2.digest,
            other_candidate,
            destination="knowledge/concepts/shared.md",
            expected_destination_state=ABSENT,
        )
        self.assertFalse(blocked.ok)
        self.assertIn("candidate", blocked.reason)
        self.assertEqual(planted.read_bytes(), before_plant)
        self.assertEqual(
            (self.root / PRIVATE_REVIEW_STATE).read_bytes(), state_before
        )

        def partial_write(fd: int, data: bytes) -> None:
            os.write(fd, data[:3])
            raise OSError("simulated short write")

        new_candidate = b"# new candidate bytes\n"
        new_id = sensitivity_review.proposal_id_for(
            source_id=item.input_id,
            source_digest=item.digest,
            knowledge_path="knowledge",
            destination="knowledge/concepts/shared.md",
            expected_destination_state=ABSENT,
            candidate_digest=hashlib.sha256(new_candidate).hexdigest(),
            candidate_size=len(new_candidate),
        )
        with patch(
            "projectbrain.ingestion._write_all", side_effect=partial_write
        ):
            failed_write = self.propose(item, new_candidate)
        self.assertFalse(failed_write.ok)
        self.assertIn("operator review required", failed_write.reason)
        partial_file = self.candidate_path(new_id)
        self.assertTrue(partial_file.exists())
        self.assertEqual(partial_file.read_bytes()[:3], b"# n")
        self.assertEqual(
            (self.root / PRIVATE_REVIEW_STATE).read_bytes(), state_before
        )
        self.assert_state_content_free()

    def test_state_limits_and_decision_write_failure_leave_old_state(
        self,
    ) -> None:
        _source, item, _staged = self.make_source()
        with patch.object(sensitivity_review, "MAX_RECORDS", 1):
            first = self.propose(item)
            self.assertTrue(first.ok, first.manifest())
            second = self.propose(item, b"# second candidate\n")
        self.assertFalse(second.ok)
        self.assertEqual(second.reason, "review record limit reached")
        assert first.proposal_id is not None
        state = json.loads(
            (self.root / PRIVATE_REVIEW_STATE).read_text(encoding="utf-8")
        )
        self.assertEqual(len(state["records"]), 1)

        before = (self.root / PRIVATE_REVIEW_STATE).read_bytes()
        with patch.object(
            sensitivity_review,
            "_write_state",
            side_effect=sensitivity_review._BlockedError(
                "review update failed"
            ),
        ):
            failed = self.attempt_approve(first.proposal_id)
        self.assertFalse(failed.ok)
        self.assertEqual(failed.reason, "review update failed")
        self.assertEqual(
            (self.root / PRIVATE_REVIEW_STATE).read_bytes(), before
        )
        retried = self.approve(first.proposal_id)
        self.assertTrue(retried.ok, retried.manifest())
        state = json.loads(
            (self.root / PRIVATE_REVIEW_STATE).read_text(encoding="utf-8")
        )
        self.assertIs(state["records"][0]["review"]["approved"], True)

        _source2, item2, _staged2 = self.make_source(
            "knowledge/inbox/third.txt", "third synthetic raw\n"
        )
        with patch.object(sensitivity_review, "MAX_STATE_BYTES", 10):
            oversized = self.propose(item2)
        self.assertFalse(oversized.ok)
        self.assertEqual(oversized.reason, "review storage is too large")
        self.assertEqual(
            len(
                json.loads(
                    (self.root / PRIVATE_REVIEW_STATE).read_text(
                        encoding="utf-8"
                    )
                )["records"]
            ),
            1,
        )
        retried_state = self.propose(item2)
        self.assertTrue(retried_state.ok, retried_state.manifest())
        assert retried_state.proposal_id is not None
        self.assertEqual(
            self.candidate_path(retried_state.proposal_id).read_bytes(),
            CANDIDATE,
        )
        self.assert_state_content_free()

    def test_lock_failure_and_directory_widening_fail_closed(self) -> None:
        _source, item, _staged = self.make_source()
        with patch(
            "projectbrain.sensitivity_review.fcntl.flock",
            side_effect=OSError("lock failure"),
        ):
            locked = self.propose(item)
        self.assertFalse(locked.ok)
        self.assertEqual(locked.reason, "review lock failed")
        self.assertFalse((self.root / PRIVATE_REVIEW_STATE).exists())

        candidate_dir = self.root / PRIVATE_REVIEW_CANDIDATES_DIR
        real_write_all = ingestion._write_all

        def widen_after_write(fd: int, data: bytes) -> None:
            real_write_all(fd, data)
            if candidate_dir.exists():
                os.chmod(candidate_dir, 0o755)

        with patch(
            "projectbrain.ingestion._write_all",
            side_effect=widen_after_write,
        ):
            widened = self.propose(item)
        self.assertFalse(widened.ok)
        self.assertIn("not private", widened.reason)
        self.assertEqual(candidate_dir.stat().st_mode & 0o777, 0o755)
        self.assertFalse((self.root / PRIVATE_REVIEW_STATE).exists())
        os.chmod(candidate_dir, 0o700)


    def test_state_temp_identity_content_and_cleanup_are_verified(self) -> None:
        _source, item, _staged = self.make_source()
        real_read = ingestion._read_private_entry
        for mode in ("content", "identity", "permission"):
            with self.subTest(mode=mode):

                def tamper_temp(
                    parent_fd: int,
                    name: str,
                    max_bytes: int,
                    target_mode: str = mode,
                ):
                    data, identity, error = real_read(
                        parent_fd, name, max_bytes
                    )
                    if (
                        name.startswith(".review-")
                        and name.endswith(".tmp")
                        and not error
                        and data is not None
                    ):
                        if target_mode == "content":
                            return data + b" ", identity, error
                        if target_mode == "identity" and identity is not None:
                            return data, (identity[0], identity[1] + 1), error
                        return data, identity, "not private"
                    return data, identity, error

                with patch(
                    "projectbrain.sensitivity_review.ingestion._read_private_entry",
                    side_effect=tamper_temp,
                ):
                    failed = self.propose(item)
                self.assertFalse(failed.ok)
                self.assertEqual(
                    failed.reason, "review update verification failed"
                )
                self.assertFalse(
                    (self.root / PRIVATE_REVIEW_STATE).exists()
                )
                self.assertEqual(
                    list(
                        (self.root / PRIVATE_REVIEW_DIR).glob(".review-*.tmp")
                    ),
                    [],
                )
                self.assertEqual(
                    len(list((self.root / PRIVATE_REVIEW_CANDIDATES_DIR).iterdir())),
                    1,
                )
        retried = self.propose(item)
        self.assertTrue(retried.ok, retried.manifest())

    def test_post_replace_fsync_failure_is_recovery_required(self) -> None:
        _source, item, _staged = self.make_source()
        real_replace = os.replace
        real_fsync = os.fsync
        after_replace = False

        def replace(*args: object, **kwargs: object):
            nonlocal after_replace
            result = real_replace(*args, **kwargs)
            after_replace = True
            return result

        def fsync(fd: int) -> None:
            if after_replace and stat.S_ISDIR(os.fstat(fd).st_mode):
                raise OSError(errno.EIO, "simulated directory fsync failure")
            real_fsync(fd)

        with (
            patch(
                "projectbrain.sensitivity_review.os.replace",
                side_effect=replace,
            ),
            patch(
                "projectbrain.sensitivity_review.os.fsync",
                side_effect=fsync,
            ),
        ):
            result = self.propose(item)
        self.assertFalse(result.ok)
        self.assertTrue(result.recovery_required)
        self.assertEqual(result.status, RECOVERY_REQUIRED_STATUS)
        self.assertEqual(result.reason, REASON_RECOVERY_REQUIRED)
        self.assert_content_free(result)
        state = json.loads(
            (self.root / PRIVATE_REVIEW_STATE).read_text(encoding="utf-8")
        )
        self.assertEqual(len(state["records"]), 1)
        retried = self.propose(item)
        self.assertTrue(retried.ok, retried.manifest())
        self.assertFalse(retried.changed)

    def test_decision_post_replace_fsync_failure_requires_recovery(self) -> None:
        _source, item, _staged = self.make_source()
        proposed = self.propose(item)
        assert proposed.proposal_id is not None
        real_replace = os.replace
        real_fsync = os.fsync
        after_replace = False

        def replace(*args: object, **kwargs: object):
            nonlocal after_replace
            result = real_replace(*args, **kwargs)
            after_replace = True
            return result

        def fsync(fd: int) -> None:
            if after_replace and stat.S_ISDIR(os.fstat(fd).st_mode):
                raise OSError(errno.EIO, "simulated directory fsync failure")
            real_fsync(fd)

        with (
            patch(
                "projectbrain.sensitivity_review.os.replace",
                side_effect=replace,
            ),
            patch(
                "projectbrain.sensitivity_review.os.fsync",
                side_effect=fsync,
            ),
        ):
            decided = self.attempt_approve(proposed.proposal_id)
        self.assertFalse(decided.ok)
        self.assertTrue(decided.recovery_required)
        self.assertEqual(decided.status, RECOVERY_REQUIRED_STATUS)
        self.assertEqual(decided.reason, REASON_RECOVERY_REQUIRED)
        state = json.loads(
            (self.root / PRIVATE_REVIEW_STATE).read_text(encoding="utf-8")
        )
        self.assertIs(state["records"][0]["review"]["approved"], True)
        retried = self.approve(proposed.proposal_id)
        self.assertTrue(retried.ok)
        self.assertEqual(retried.status, "approved")
        self.assertFalse(retried.changed)

    def test_post_replace_permission_and_git_chain_failures_recover(self) -> None:
        _source, item, _staged = self.make_source()
        real_replace = os.replace
        state_path = self.root / PRIVATE_REVIEW_STATE

        def widen_state(*args: object, **kwargs: object):
            result = real_replace(*args, **kwargs)
            os.chmod(state_path, 0o644)
            return result

        with patch(
            "projectbrain.sensitivity_review.os.replace",
            side_effect=widen_state,
        ):
            widened = self.propose(item)
        self.assertFalse(widened.ok)
        self.assertEqual(widened.status, RECOVERY_REQUIRED_STATUS)
        self.assertEqual(widened.reason, REASON_RECOVERY_REQUIRED)
        self.assertEqual(state_path.stat().st_mode & 0o777, 0o644)
        os.chmod(state_path, 0o600)

        _source2, item2, _staged2 = self.make_source(
            "knowledge/inbox/chain.txt", "chain raw\n"
        )

        def widen_review_dir(*args: object, **kwargs: object):
            result = real_replace(*args, **kwargs)
            os.chmod(self.root / PRIVATE_REVIEW_DIR, 0o755)
            return result

        with patch(
            "projectbrain.sensitivity_review.os.replace",
            side_effect=widen_review_dir,
        ):
            chain_failed = self.propose(item2)
        self.assertFalse(chain_failed.ok)
        self.assertEqual(chain_failed.status, RECOVERY_REQUIRED_STATUS)
        self.assertEqual(chain_failed.reason, REASON_RECOVERY_REQUIRED)
        self.assertEqual(
            (self.root / PRIVATE_REVIEW_DIR).stat().st_mode & 0o777, 0o755
        )
        os.chmod(self.root / PRIVATE_REVIEW_DIR, 0o700)

        _source_identity, item_identity, _staged_identity = self.make_source(
            "knowledge/inbox/identity.txt", "identity raw\n"
        )

        def replace_identity(*args: object, **kwargs: object):
            result = real_replace(*args, **kwargs)
            data = state_path.read_bytes()
            state_path.unlink()
            state_path.write_bytes(data)
            os.chmod(state_path, 0o600)
            return result

        with patch(
            "projectbrain.sensitivity_review.os.replace",
            side_effect=replace_identity,
        ):
            replaced = self.propose(item_identity)
        self.assertFalse(replaced.ok)
        self.assertEqual(replaced.status, RECOVERY_REQUIRED_STATUS)
        self.assertEqual(replaced.reason, REASON_RECOVERY_REQUIRED)

        _source3, item3, _staged3 = self.make_source(
            "knowledge/inbox/tracked.txt", "tracked raw\n"
        )

        def track_state(*args: object, **kwargs: object):
            result = real_replace(*args, **kwargs)
            subprocess.run(
                ["git", "add", "-f", PRIVATE_REVIEW_STATE],
                cwd=self.root,
                check=True,
            )
            return result

        with patch(
            "projectbrain.sensitivity_review.os.replace",
            side_effect=track_state,
        ):
            git_failed = self.propose(item3)
        self.assertFalse(git_failed.ok)
        self.assertEqual(git_failed.status, RECOVERY_REQUIRED_STATUS)
        self.assertEqual(git_failed.reason, REASON_RECOVERY_REQUIRED)
        self.assertIn(
            PRIVATE_REVIEW_STATE,
            subprocess.run(
                ["git", "ls-files", "--", PRIVATE_REVIEW_STATE],
                cwd=self.root,
                text=True,
                capture_output=True,
                check=True,
            ).stdout,
        )
        self.assertEqual(state_path.stat().st_mode & 0o777, 0o600)

    def test_candidate_directory_fsync_failure_is_preserved_and_retried(
        self,
    ) -> None:
        _source, item, _staged = self.make_source()
        candidate_dir = self.root / PRIVATE_REVIEW_CANDIDATES_DIR
        real_fsync = os.fsync

        def fail_candidate_dir(fd: int) -> None:
            info = os.fstat(fd)
            if stat.S_ISDIR(info.st_mode) and candidate_dir.exists():
                current = candidate_dir.stat()
                if (info.st_dev, info.st_ino) == (
                    current.st_dev,
                    current.st_ino,
                ):
                    raise OSError(errno.EIO, "simulated candidate fsync")
            real_fsync(fd)

        with patch(
            "projectbrain.sensitivity_review.os.fsync",
            side_effect=fail_candidate_dir,
        ):
            failed = self.propose(item)
        self.assertFalse(failed.ok)
        self.assertEqual(
            failed.reason,
            "candidate directory sync failed; operator review required",
        )
        self.assertFalse((self.root / PRIVATE_REVIEW_STATE).exists())
        candidates = list(candidate_dir.iterdir())
        self.assertEqual(len(candidates), 1)
        candidate_file = candidates[0]
        self.assertEqual(candidate_file.read_bytes(), CANDIDATE)
        self.assertEqual(candidate_file.stat().st_mode & 0o777, 0o600)
        before = candidate_file.stat()
        retried = self.propose(item)
        self.assertTrue(retried.ok, retried.manifest())
        after = candidate_file.stat()
        self.assertEqual(
            (before.st_dev, before.st_ino), (after.st_dev, after.st_ino)
        )

    def test_first_use_review_chain_fsyncs_parent_directories(self) -> None:
        _source, item, _staged = self.make_source()
        inbox_dir = self.root / f"{PRIVATE_DIR}/inbox"
        review_dir = self.root / PRIVATE_REVIEW_DIR
        candidates_dir = self.root / PRIVATE_REVIEW_CANDIDATES_DIR
        self.assertTrue(inbox_dir.is_dir())
        self.assertFalse(review_dir.exists())
        real_fsync = os.fsync
        synced_directories: set[tuple[int, int]] = set()

        def record_fsync(fd: int) -> None:
            info = os.fstat(fd)
            if stat.S_ISDIR(info.st_mode):
                synced_directories.add((info.st_dev, info.st_ino))
            real_fsync(fd)

        with patch(
            "projectbrain.sensitivity_review.os.fsync",
            side_effect=record_fsync,
        ):
            result = self.propose(item)
        self.assertTrue(result.ok, result.manifest())
        for directory in (inbox_dir, review_dir, candidates_dir):
            info = directory.stat()
            self.assertIn((info.st_dev, info.st_ino), synced_directories)
        self.assertEqual(review_dir.stat().st_mode & 0o777, 0o700)
        self.assertEqual(candidates_dir.stat().st_mode & 0o777, 0o700)

    def test_injected_review_parent_fsync_failure_fails_recovery_and_retries(
        self,
    ) -> None:
        _source, item, _staged = self.make_source()
        inbox_dir = self.root / f"{PRIVATE_DIR}/inbox"
        review_dir = self.root / PRIVATE_REVIEW_DIR
        inbox_inode = inbox_dir.stat()
        real_fsync = os.fsync

        def fail_inbox_parent(fd: int) -> None:
            info = os.fstat(fd)
            if stat.S_ISDIR(info.st_mode) and (
                info.st_dev,
                info.st_ino,
            ) == (inbox_inode.st_dev, inbox_inode.st_ino):
                raise OSError(errno.EIO, "simulated inbox fsync failure")
            real_fsync(fd)

        with patch(
            "projectbrain.sensitivity_review.os.fsync",
            side_effect=fail_inbox_parent,
        ):
            failed = self.propose(item)
        self.assertFalse(failed.ok)
        self.assertTrue(failed.recovery_required)
        self.assertEqual(failed.status, RECOVERY_REQUIRED_STATUS)
        self.assertEqual(failed.reason, REASON_DIRECTORY_SYNC_REQUIRED)
        self.assert_content_free(failed)
        self.assertTrue(review_dir.is_dir())
        self.assertEqual(review_dir.stat().st_mode & 0o777, 0o700)
        self.assertFalse((self.root / PRIVATE_REVIEW_STATE).exists())
        self.assertFalse((self.root / PRIVATE_REVIEW_CANDIDATES_DIR).exists())
        retried = self.propose(item)
        self.assertTrue(retried.ok, retried.manifest())
        self.assertTrue((self.root / PRIVATE_REVIEW_STATE).is_file())

    def test_durable_chain_walk_fsyncs_every_parent_entry(self) -> None:
        chain_root = self.base / "durable-chain"
        chain_root.mkdir()
        real_fsync = os.fsync
        synced: set[tuple[int, int]] = set()

        def record_fsync(fd: int) -> None:
            info = os.fstat(fd)
            if stat.S_ISDIR(info.st_mode):
                synced.add((info.st_dev, info.st_ino))
            real_fsync(fd)

        with patch(
            "projectbrain.sensitivity_review.os.fsync",
            side_effect=record_fsync,
        ):
            parent_fd, identities, error = (
                sensitivity_review._walk_chain_durable(
                    chain_root, ("one", "two", "three")
                )
            )
        self.assertEqual(error, "")
        self.assertIsNotNone(parent_fd)
        assert parent_fd is not None
        os.close(parent_fd)
        self.assertEqual(len(identities), 3)
        for directory in (
            chain_root,
            chain_root / "one",
            chain_root / "one/two",
        ):
            info = directory.stat()
            self.assertIn((info.st_dev, info.st_ino), synced)
            if directory != chain_root:
                self.assertEqual(info.st_mode & 0o777, 0o700)

        fail_root = self.base / "durable-fail"
        fail_root.mkdir()
        fail_inode = fail_root.stat()

        def fail_parent(fd: int) -> None:
            info = os.fstat(fd)
            if (info.st_dev, info.st_ino) == (
                fail_inode.st_dev,
                fail_inode.st_ino,
            ):
                raise OSError(errno.EIO, "simulated parent fsync")
            real_fsync(fd)

        with (
            patch(
                "projectbrain.sensitivity_review.os.fsync",
                side_effect=fail_parent,
            ),
            self.assertRaises(sensitivity_review._RecoveryRequired),
        ):
            sensitivity_review._walk_chain_durable(
                fail_root, ("first", "second")
            )
        self.assertTrue((fail_root / "first").is_dir())
        self.assertFalse((fail_root / "first/second").exists())
        retry_fd, retry_ids, retry_error = (
            sensitivity_review._walk_chain_durable(
                fail_root, ("first", "second")
            )
        )
        self.assertEqual(retry_error, "")
        assert retry_fd is not None
        os.close(retry_fd)
        self.assertEqual(len(retry_ids), 2)

    def test_candidate_and_state_directories_are_fsynced(self) -> None:
        _source, item, _staged = self.make_source()
        real_fsync = os.fsync
        synced_directories: set[tuple[int, int]] = set()

        def record_fsync(fd: int) -> None:
            info = os.fstat(fd)
            if stat.S_ISDIR(info.st_mode):
                synced_directories.add((info.st_dev, info.st_ino))
            real_fsync(fd)

        with patch(
            "projectbrain.sensitivity_review.os.fsync",
            side_effect=record_fsync,
        ):
            result = self.propose(item)
        self.assertTrue(result.ok, result.manifest())
        for directory in (
            self.root / PRIVATE_REVIEW_DIR,
            self.root / PRIVATE_REVIEW_CANDIDATES_DIR,
        ):
            info = directory.stat()
            self.assertIn((info.st_dev, info.st_ino), synced_directories)

class StateMigrationTests(ReviewCase):
    def test_version_one_opaque_token_state_requires_explicit_migration(
        self,
    ) -> None:
        _source, item, _staged = self.make_source()
        old_record = {
            "proposal_id": "rewrite-" + "a" * 64,
            "source_id": item.input_id,
            "source_digest": item.digest,
            "destination": "shared-shelf",
            "expected_destination_state": ABSENT.manifest(),
            "candidate_digest": hashlib.sha256(CANDIDATE).hexdigest(),
            "candidate_size": len(CANDIDATE),
            "review": None,
        }
        old_state = (
            json.dumps(
                {"version": 1, "records": [old_record]},
                sort_keys=True,
                separators=(",", ":"),
            )
            + "\n"
        ).encode("utf-8")
        state_path = self.root / PRIVATE_REVIEW_STATE
        self.write_private(PRIVATE_REVIEW_STATE, old_state)
        self.assertEqual(state_path.read_bytes(), old_state)
        preview = candidate_preview(self.root, old_record["proposal_id"])
        self.assertFalse(preview.ok)
        self.assertEqual(preview.reason, REASON_STATE_MIGRATION)
        self.assert_content_free(preview)
        verification = verify_approval_record(
            self.root,
            old_record["proposal_id"],
            current_source=SourceVersion(item.input_id, item.digest),
            current_candidate=CANDIDATE,
            current_destination="knowledge/concepts/shared.md",
            current_destination_state=ABSENT,
        )
        self.assertFalse(verification.ok)
        self.assertEqual(verification.reason, REASON_STATE_MIGRATION)
        blocked = self.propose(item)
        self.assertFalse(blocked.ok)
        self.assertEqual(blocked.reason, REASON_STATE_MIGRATION)
        self.assertEqual(state_path.read_bytes(), old_state)
        self.assertNotIn(
            b"knowledge/concepts/shared.md", state_path.read_bytes()
        )

        v2_record = {
            key: value
            for key, value in old_record.items()
            if key != "knowledge_path"
        }
        v2_state = (
            json.dumps(
                {"version": 2, "records": [v2_record]},
                sort_keys=True,
                separators=(",", ":"),
            )
            + "\n"
        ).encode("utf-8")
        self.write_private(PRIVATE_REVIEW_STATE, v2_state)
        malformed = candidate_preview(self.root, old_record["proposal_id"])
        self.assertFalse(malformed.ok)
        self.assertEqual(malformed.reason, "review storage is malformed")


class CliTests(ReviewCase):
    def test_cli_review_flow_keeps_candidate_only_in_private_storage_and_preview(
        self,
    ) -> None:
        source, item, staged = self.make_source()
        candidate_data = (
            f"# Generic outcome\n\n{SENTINEL} \x1b[31mexact\x1b[0m wording\n"
        ).encode()
        candidate_file = self.write_bytes(
            "drafts/candidate.md", candidate_data
        )
        raw_before = source.read_bytes()
        journal_before = (
            self.root / inbox_journal.PRIVATE_JOURNAL_FILE
        ).read_bytes()

        code, out, err = self.cli(
            "review", "propose", item.input_id, item.digest,
            "--destination", "knowledge/concepts/shared.md",
            "--expected-destination", "absent",
            "--candidate-file", "drafts/candidate.md",
        )
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["status"], "proposed")
        self.assertFalse(payload["published"])
        self.assertNotIn(SENTINEL, out)
        self.assertNotIn(SENTINEL, err)
        proposal_id = str(payload["proposal_id"])
        self.assertEqual(
            self.candidate_path(proposal_id).read_bytes(), candidate_data
        )
        self.assertEqual(candidate_file.read_bytes(), candidate_data)
        self.assertNotIn(SENTINEL, err)

        code, out, err = self.cli("review", "preview", proposal_id)
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("interactive terminal", err)
        self.assertNotIn(SENTINEL, err)

        with patch(
            "projectbrain.cli.interactive_terminal", return_value=True
        ):
            code, out, err = self.cli("review", "preview", proposal_id)
        self.assertEqual(code, 0, err)
        self.assertIn(SENTINEL, out)
        self.assertIn("\\n", out)
        self.assertIn("\\u001b[31m", out)
        self.assertNotIn("\x1b", out)
        self.assertNotIn("\n", out)
        self.assertEqual(err, "")
        self.assert_no_source_output(out)
        self.assert_no_source_output(err)

        code, out, err = self.cli("review", "approve", proposal_id)
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("interactive terminal", err)
        self.assertNotIn(SENTINEL, err)

        with (
            patch(
                "projectbrain.cli.interactive_terminal", return_value=True
            ),
            patch("projectbrain.cli.confirm", return_value=False),
        ):
            code, out, err = self.cli("review", "approve", proposal_id)
        self.assertEqual(code, 0, err)
        self.assertIn("Cancelled.", out)
        self.assertIn("Approval binding", out)
        self.assertIn("CANDIDATE PREVIEW BEGIN", out)
        self.assertIn(SENTINEL, out)
        self.assertIn("\\u001b[31m", out)
        self.assertNotIn("\x1b", out)
        self.assert_no_source_output(out)
        self.assert_no_source_output(err)
        state = json.loads(
            (self.root / PRIVATE_REVIEW_STATE).read_text(encoding="utf-8")
        )
        self.assertIsNone(state["records"][0]["review"])

        with (
            patch(
                "projectbrain.cli.interactive_terminal", return_value=True
            ),
            patch("projectbrain.cli.confirm", return_value=True),
        ):
            code, out, err = self.cli("review", "approve", proposal_id)
        self.assertEqual(code, 0, err)
        self.assertIn("Approval binding", out)
        self.assertIn("CANDIDATE PREVIEW BEGIN", out)
        self.assertIn(SENTINEL, out)
        json_start = out.index('{\n  "ok":')
        approved = json.loads(out[json_start:])
        self.assertTrue(approved["approved"])
        self.assertFalse(approved["published"])
        self.assertFalse(approved["authenticated"])
        self.assertNotIn(SENTINEL, out[json_start:])
        self.assertNotIn(SENTINEL, err)
        self.assert_no_source_output(out)
        self.assert_no_source_output(err)
        self.assertNotIn(
            SENTINEL,
            (self.root / PRIVATE_REVIEW_STATE).read_text(encoding="utf-8"),
        )
        self.assert_state_content_free()
        verification = verify_approval_record(
            self.root,
            proposal_id,
            current_source=SourceVersion(item.input_id, item.digest),
            current_candidate=candidate_data,
            current_destination="knowledge/concepts/shared.md",
            current_destination_state=ABSENT,
        )
        self.assertTrue(verification.matched, verification.reason)
        self.assertEqual(source.read_bytes(), raw_before)
        self.assertEqual(
            (self.root / inbox_journal.PRIVATE_JOURNAL_FILE).read_bytes(),
            journal_before,
        )
        self.assertEqual(
            (self.root / staged.staged_path).stat().st_mode & 0o777, 0o600
        )
        self.assertFalse((self.root / PRIVATE_ARCHIVE_DIR).exists())

    def test_cli_approval_renders_binding_and_candidate_before_confirm(
        self,
    ) -> None:
        _source, item, _staged = self.make_source()
        proposed = self.propose(item)
        assert proposed.proposal_id is not None
        out, err = io.StringIO(), io.StringIO()
        seen: dict[str, object] = {}

        def confirm_after_preview(question: str) -> bool:
            seen["question"] = question
            seen["output"] = out.getvalue()
            state = json.loads(
                (self.root / PRIVATE_REVIEW_STATE).read_text(encoding="utf-8")
            )
            seen["review"] = state["records"][0]["review"]
            with (
                open(self.root / PRIVATE_REVIEW_LOCK, "rb") as probe,
                self.assertRaises(BlockingIOError),
            ):
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True

        with (
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
            patch(
                "projectbrain.cli.interactive_terminal", return_value=True
            ),
            patch(
                "projectbrain.cli.confirm",
                side_effect=confirm_after_preview,
            ),
        ):
            code = main(
                ["--root", str(self.root), "review", "approve", proposed.proposal_id]
            )
        self.assertEqual(code, 0, err.getvalue())
        output_at_confirm = str(seen["output"])
        self.assertIn("Approval binding", output_at_confirm)
        self.assertIn("CANDIDATE PREVIEW BEGIN", output_at_confirm)
        self.assertIn(SENTINEL, output_at_confirm)
        self.assertIn("\\n", output_at_confirm)
        self.assertIn(proposed.proposal_id, output_at_confirm)
        self.assertIsNone(seen["review"])
        self.assertIn("Approve this exact candidate and binding?", str(seen["question"]))
        self.assertTrue(
            output_at_confirm.startswith(
                render_approval_binding(proposed.proposal)
            )
        )
        self.assert_no_source_output(output_at_confirm)
        self.assert_no_source_output(err.getvalue())
        final_output = out.getvalue()
        json_start = final_output.index('{\n  "ok":')
        payload = json.loads(final_output[json_start:])
        self.assertTrue(payload["approved"])
        self.assertFalse(payload["authenticated"])
        self.assertNotIn(SENTINEL, final_output[json_start:])
        state = json.loads(
            (self.root / PRIVATE_REVIEW_STATE).read_text(encoding="utf-8")
        )
        self.assertIsNotNone(state["records"][0]["review"])
        self.assert_state_content_free()

    def test_cli_reject_validates_arguments_and_stdin_proposal(self) -> None:
        _source, item, _staged = self.make_source()
        self.write_bytes("drafts/candidate.md", CANDIDATE)
        self.write_bytes("knowledge/concepts/shared.md", PRESENT_BYTES)
        with patch("sys.stdin", io.BytesIO(CANDIDATE)):
            code, out, err = self.cli(
                "review", "propose", item.input_id, item.digest,
                "--destination", "knowledge/concepts/shared.md",
                "--expected-destination", "present",
                "--expected-destination-digest", PRESENT.digest,
                "--expected-destination-size", str(PRESENT.size),
                "--candidate-stdin",
            )
        self.assertEqual(code, 0, err)
        proposed = json.loads(out)
        self.assertTrue(proposed["ok"])
        self.assertNotIn(SENTINEL, out)
        proposal_id = str(proposed["proposal_id"])
        code, out, err = self.cli("review", "reject", proposal_id)
        self.assertEqual(code, 0, err)
        rejected = json.loads(out)
        self.assertEqual(rejected["status"], "rejected")
        self.assertTrue(rejected["rejected"])
        self.assertNotIn(SENTINEL, out)
        self.assertNotIn(SENTINEL, err)

        code, _out, err = self.cli(
            "review", "propose", item.input_id, item.digest,
            "--destination", "knowledge/concepts/shared.md",
            "--expected-destination", "absent",
            "--expected-destination-digest", "0" * 64,
            "--candidate-file", "drafts/candidate.md",
        )
        self.assertEqual(code, 1)
        self.assertIn("must not include", err)
        self.assertNotIn(SENTINEL, err)
        code, _out, err = self.cli(
            "review", "propose", item.input_id, item.digest,
            "--destination", "knowledge/concepts/shared.md",
            "--expected-destination", "present",
            "--candidate-file", "drafts/candidate.md",
        )
        self.assertEqual(code, 1)
        self.assertIn("requires digest and size", err)
        code, _out, err = self.cli(
            "review", "propose", item.input_id, item.digest,
            "--destination", "bad destination",
            "--expected-destination", "absent",
            "--candidate-file", "drafts/candidate.md",
        )
        self.assertEqual(code, 1)
        self.assertEqual(err.strip(), "pb: the destination is invalid")
        self.assertNotIn(SENTINEL, err)

    def test_cli_errors_are_content_free_and_unknown_actions_refused(
        self,
    ) -> None:
        self.write(".gitignore", f"{PRIVATE_DIR}/\n")
        self.write_bytes("drafts/candidate.md", CANDIDATE)
        code, out, err = self.cli("review")
        self.assertEqual(code, 1)
        self.assertIn("review needs an action", err)
        self.assertEqual(out, "")
        code, out, err = self.cli("review", "preview", f"{SENTINEL}-bad")
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertNotIn(SENTINEL, err)
        self.assertFalse((self.root / PRIVATE_DIR).exists())

        _source, item, _staged = self.make_source()
        code, _out, err = self.cli(
            "review", "propose", item.input_id, item.digest,
            "--destination", "knowledge/concepts/shared.md",
            "--expected-destination", "absent",
            "--candidate-file", ".",
        )
        self.assertEqual(code, 1)
        self.assertEqual(err.strip(), "pb: candidate path is unsafe")
        self.assertNotIn(SENTINEL, err)
        self.assertFalse((self.root / PRIVATE_REVIEW_STATE).exists())

        code, _out, err = self.cli(
            "review", "propose", "bad id", "0" * 64,
            "--destination", "knowledge/concepts/shared.md",
            "--expected-destination", "absent",
            "--candidate-file", "drafts/candidate.md",
        )
        self.assertEqual(code, 1)
        self.assertEqual(err.strip(), "pb: invalid input id")
        self.assertNotIn(SENTINEL, err)
        self.assertFalse((self.root / PRIVATE_REVIEW_DIR).exists())


if __name__ == "__main__":
    unittest.main()

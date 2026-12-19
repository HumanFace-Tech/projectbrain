"""Synthetic tests for recoverable archival and approved publication (2.2).

Every fixture is synthetic. No model, profile, network or real user data is
used. Raw and staged synthetic inputs are preserved by every scenario.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import inspect
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from projectbrain import (
    inbox_journal,
    ingestion,
    repository,
    sensitivity_lint,
    sensitivity_publish,
    sensitivity_review,
    validation,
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
from projectbrain.sensitivity_approval import DestinationState
from projectbrain.sensitivity_publish import (
    PHASE_PUBLISHED,
    PHASE_PUBLISHING,
    PRIVATE_PUBLISH_STATE,
    RECOVERY_REQUIRED_STATUS,
    publish_approved,
    recover_publications,
)
from projectbrain.sensitivity_review import (
    PRIVATE_REVIEW_CANDIDATES_DIR,
    PRIVATE_REVIEW_STATE,
    approve_review,
    propose_review,
)

RAW_SENTINEL = "SYNTHETIC-RAW-SOURCE-SENTINEL"
CANDIDATE_SENTINEL = "SYNTHETIC-REVIEW-SENTINEL"
RAW_TEXT = f"{RAW_SENTINEL} raw private meeting notes\n"
CANDIDATE = (
    "---\n"
    "id: generic-consequence\n"
    "title: Generic consequence\n"
    "type: concept\n"
    "status: current\n"
    "---\n\n"
    f"{CANDIDATE_SENTINEL} approved wording.\n"
).encode()
ABSENT = DestinationState.absent()
PRESENT_PAGE = (
    b"---\n"
    b"id: existing-page\n"
    b"title: Existing page\n"
    b"type: concept\n"
    b"status: current\n"
    b"---\n\n"
    b"existing shelf bytes\n"
)
PRESENT = DestinationState.present(
    hashlib.sha256(PRESENT_PAGE).hexdigest(), len(PRESENT_PAGE)
)
DESTINATION = "knowledge/concepts/generic.md"


class PublishCase(unittest.TestCase):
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
        self, text: str = RAW_TEXT, relative: str = "knowledge/inbox/meeting.txt"
    ):
        source = self.write(relative, text)
        scan = classify_inbox(self.root, Config())
        item = next(
            record for record in scan.inputs if record.path == relative
        )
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

    def make_approved(
        self,
        *,
        destination: str = DESTINATION,
        state: DestinationState = ABSENT,
        candidate: bytes = CANDIDATE,
        raw_text: str = RAW_TEXT,
        source_path: str = "knowledge/inbox/meeting.txt",
        approve: bool = True,
    ):
        source, item, staged = self.make_source(raw_text, source_path)
        proposed = propose_review(
            self.root,
            item.input_id,
            item.digest,
            candidate,
            destination=destination,
            expected_destination_state=state,
        )
        self.assertTrue(proposed.ok, proposed.manifest())
        assert proposed.proposal is not None
        proposal_id = proposed.proposal.proposal_id
        if approve:
            approved = approve_review(
                self.root,
                proposal_id,
                confirm=lambda _proposal, _candidate: True,
            )
            self.assertTrue(approved.ok, approved.manifest())
            self.assertTrue(approved.approved, approved.manifest())
        return source, item, staged, proposal_id

    def publish_state(self) -> dict[str, object]:
        return json.loads(
            (self.root / PRIVATE_PUBLISH_STATE).read_text(encoding="utf-8")
        )

    def publish_record(self, proposal_id: str) -> dict[str, object]:
        records = self.publish_state()["records"]
        assert isinstance(records, list)
        return next(
            record
            for record in records
            if record["proposal_id"] == proposal_id
        )

    def assert_content_free(self, value: object) -> None:
        for sentinel in (RAW_SENTINEL, CANDIDATE_SENTINEL):
            self.assertNotIn(sentinel, repr(value))
            manifest = getattr(value, "manifest", None)
            if callable(manifest):
                rendered = json.dumps(manifest(), sort_keys=True)
                self.assertNotIn(sentinel, rendered)
                self.assertNotIn(sentinel, repr(manifest()))

    def assert_state_content_free(self) -> None:
        text = (self.root / PRIVATE_PUBLISH_STATE).read_text(
            encoding="utf-8"
        )
        self.assertNotIn(RAW_SENTINEL, text)
        self.assertNotIn(CANDIDATE_SENTINEL, text)
        review_state = self.root / PRIVATE_REVIEW_STATE
        if review_state.exists():
            review_text = review_state.read_text(encoding="utf-8")
            self.assertNotIn(RAW_SENTINEL, review_text)
            self.assertNotIn(CANDIDATE_SENTINEL, review_text)

    def archive_file_for(self, staged, item) -> Path:
        relative = ingestion.archive_relative_path(
            item.input_id, item.digest, ".txt"
        )
        return self.root / relative

    def cli(self, *args: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = main(["--root", str(self.root), *args])
            except SystemExit as exc:
                code = int(exc.code or 0)
        return code, out.getvalue(), err.getvalue()


class PublishSuccessTests(PublishCase):
    def test_absent_publish_archives_raw_and_preserves_all_artifacts(
        self,
    ) -> None:
        source, item, staged, proposal_id = self.make_approved()
        archive = self.archive_file_for(staged, item)
        raw_before = source.read_bytes()
        staged_before = (self.root / staged.staged_path).read_bytes()
        candidate_before = (
            self.root
            / PRIVATE_REVIEW_CANDIDATES_DIR
            / f"{proposal_id}.candidate"
        ).read_bytes()
        journal_before = (
            self.root / inbox_journal.PRIVATE_JOURNAL_FILE
        ).read_bytes()
        result = publish_approved(self.root, proposal_id)
        self.assertTrue(result.ok, result.manifest())
        self.assertTrue(result.published)
        self.assertEqual(result.status, "published")
        self.assertTrue(result.changed)
        self.assertFalse(result.safety_verified)
        self.assertFalse(result.generic_rewrite_verified)
        self.assertFalse(result.authenticated)
        self.assert_content_free(result)
        destination = self.root / DESTINATION
        self.assertEqual(destination.read_bytes(), CANDIDATE)
        self.assertEqual(archive.read_bytes(), raw_before)
        self.assertEqual(archive.stat().st_mode & 0o777, 0o600)
        self.assertEqual(source.read_bytes(), raw_before)
        self.assertEqual(
            (self.root / staged.staged_path).read_bytes(), staged_before
        )
        self.assertEqual(
            (
                self.root
                / PRIVATE_REVIEW_CANDIDATES_DIR
                / f"{proposal_id}.candidate"
            ).read_bytes(),
            candidate_before,
        )
        self.assertEqual(
            (self.root / inbox_journal.PRIVATE_JOURNAL_FILE).read_bytes(),
            journal_before,
        )
        journal_records = inbox_journal.journal_records_readonly(self.root)
        record = next(
            r for r in journal_records if r.input_id == item.input_id
        )
        self.assertEqual(record.state, "pending")
        state = self.publish_state()
        self.assertEqual(state["version"], 2)
        publish_record = state["records"][0]
        self.assertEqual(publish_record["phase"], PHASE_PUBLISHED)
        self.assertEqual(publish_record["destination"], DESTINATION)
        self.assertEqual(publish_record["archive_size"], len(raw_before))
        self.assert_state_content_free()
        repeat = publish_approved(self.root, proposal_id)
        self.assertTrue(repeat.ok, repeat.manifest())
        self.assertFalse(repeat.changed)
        self.assertEqual(repeat.status, "published")
        self.assert_content_free(repeat)

    def test_present_publish_replaces_only_exact_expected_content(
        self,
    ) -> None:
        self.write_bytes(DESTINATION, PRESENT_PAGE)
        source, item, staged, proposal_id = self.make_approved(
            state=PRESENT
        )
        result = publish_approved(self.root, proposal_id)
        self.assertTrue(result.ok, result.manifest())
        self.assertEqual(
            (self.root / DESTINATION).read_bytes(), CANDIDATE
        )
        self.assertEqual(
            (self.root / DESTINATION).stat().st_mode & 0o777,
            sensitivity_publish._published_file_mode(),
        )
        archive = self.archive_file_for(staged, item)
        self.assertEqual(archive.read_bytes(), source.read_bytes())
        self.assert_state_content_free()

    def test_concurrent_destination_edit_blocks_the_replace(self) -> None:
        self.write_bytes(DESTINATION, PRESENT_PAGE)
        _source, _item, _staged, proposal_id = self.make_approved(
            state=PRESENT
        )
        edited = b"concurrent human edit\n"
        real_dirs_unchanged = sensitivity_review._destination_dirs_unchanged
        edited_already: list[int] = []

        def edit_during_publication(worktree, parts, identities, count):
            frames = [frame.function for frame in inspect.stack()]
            if "_write_shelf_candidate" in frames and not edited_already:
                (self.root / DESTINATION).write_bytes(edited)
                edited_already.append(1)
            return real_dirs_unchanged(worktree, parts, identities, count)

        with patch(
            "projectbrain.sensitivity_review._destination_dirs_unchanged",
            side_effect=edit_during_publication,
        ):
            result = publish_approved(self.root, proposal_id)
        self.assertEqual(result.status, RECOVERY_REQUIRED_STATUS)
        self.assertIn("destination changed during publication", result.reason)
        self.assertEqual((self.root / DESTINATION).read_bytes(), edited)
        self.assertEqual(
            list(
                (self.root / "knowledge").rglob(".projectbrain-publish-*")
            ),
            [],
        )
        self.assertEqual(
            self.publish_record(proposal_id)["phase"], PHASE_PUBLISHING
        )

    def test_publication_temp_never_appears_in_the_shared_tree(self) -> None:
        _source, _item, _staged, proposal_id = self.make_approved()
        seen: list[str] = []
        real_write = sensitivity_publish._write_shelf_candidate

        def write_and_scan(worktree, record, candidate, private_fd):
            seen.extend(
                path.name
                for path in (self.root / "knowledge").rglob("*")
                if ".projectbrain-publish-" in path.name
            )
            error = real_write(worktree, record, candidate, private_fd)
            seen.extend(
                path.name
                for path in (self.root / "knowledge").rglob("*")
                if ".projectbrain-publish-" in path.name
            )
            return error

        with patch(
            "projectbrain.sensitivity_publish._write_shelf_candidate",
            side_effect=write_and_scan,
        ):
            result = publish_approved(self.root, proposal_id)
        self.assertTrue(result.ok, result.manifest())
        self.assertEqual(seen, [])
        self.assertEqual(
            list(
                (self.root / "knowledge").rglob(".projectbrain-publish-*")
            ),
            [],
        )
        self.assertEqual((self.root / DESTINATION).read_bytes(), CANDIDATE)

    def test_exact_existing_archive_is_reused_without_overwrite(self) -> None:
        source, item, _staged, proposal_id = self.make_approved()
        archive = self.write_private(
            ingestion.archive_relative_path(
                item.input_id, item.digest, ".txt"
            ),
            source.read_bytes(),
        )
        before_identity = (archive.stat().st_dev, archive.stat().st_ino)
        result = publish_approved(self.root, proposal_id)
        self.assertTrue(result.ok, result.manifest())
        self.assertEqual(
            (archive.stat().st_dev, archive.stat().st_ino),
            before_identity,
        )
        self.assertEqual(archive.read_bytes(), source.read_bytes())
        self.assertEqual(
            (self.root / DESTINATION).read_bytes(), CANDIDATE
        )


class PublishRejectionTests(PublishCase):
    def test_unapproved_and_rejected_proposals_do_not_publish_or_archive(
        self,
    ) -> None:
        source, _item, staged, proposal_id = self.make_approved(
            approve=False
        )
        result = publish_approved(self.root, proposal_id)
        self.assertFalse(result.ok)
        self.assertEqual(result.status, "blocked")
        self.assertFalse((self.root / DESTINATION).exists())
        self.assertFalse((self.root / PRIVATE_ARCHIVE_DIR).exists())
        self.assertTrue(source.exists())
        self.assertTrue((self.root / staged.staged_path).exists())
        rejected_destination = "knowledge/concepts/rejected.md"
        rejected_source, _rejected_item, rejected_staged, rejected_id = (
            self.make_approved(
                destination=rejected_destination,
                source_path="knowledge/inbox/rejected.txt",
                approve=False,
            )
        )
        rejected_source_a = rejected_source.read_bytes()
        decision = sensitivity_review.review_decision(
            self.root, rejected_id, approved=False
        )
        self.assertTrue(decision.ok, decision.manifest())
        rejected = publish_approved(self.root, rejected_id)
        self.assertFalse(rejected.ok)
        self.assertEqual(rejected.status, "blocked")
        self.assertFalse((self.root / DESTINATION).exists())
        self.assertFalse((self.root / rejected_destination).exists())
        self.assertFalse((self.root / PRIVATE_ARCHIVE_DIR).exists())
        self.assertEqual(
            rejected_source.read_bytes(), rejected_source_a
        )
        self.assertTrue(
            (self.root / rejected_staged.staged_path).exists()
        )
        self.assert_content_free(rejected)

    def test_changed_destination_staged_source_candidate_and_base_refused(
        self,
    ) -> None:
        self.write_bytes(DESTINATION, PRESENT_PAGE)
        _source, _item, _staged, proposal_id = self.make_approved(
            state=PRESENT
        )
        changed = b"unrelated edit after approval\n"
        (self.root / DESTINATION).write_bytes(changed)
        result = publish_approved(self.root, proposal_id)
        self.assertFalse(result.ok)
        self.assertEqual((self.root / DESTINATION).read_bytes(), changed)
        self.assertFalse((self.root / PRIVATE_ARCHIVE_DIR).exists())

        staged_destination = "knowledge/concepts/staged-change.md"
        source, _item, staged, proposal_id = self.make_approved(
            destination=staged_destination,
            source_path="knowledge/inbox/staged-change.txt",
        )
        staged_file = self.root / staged.staged_path
        data = bytearray(staged_file.read_bytes())
        data[0] ^= 0x20
        os.chmod(staged_file, 0o600)
        staged_file.write_bytes(bytes(data))
        result = publish_approved(self.root, proposal_id)
        self.assertFalse(result.ok)
        self.assertFalse((self.root / staged_destination).exists())
        self.assertTrue(staged_file.exists())
        self.assertTrue(source.exists())

        candidate_destination = "knowledge/concepts/candidate-change.md"
        _source, _item, _staged, proposal_id = self.make_approved(
            destination=candidate_destination,
            source_path="knowledge/inbox/candidate-change.txt",
        )
        candidate_file = (
            self.root
            / PRIVATE_REVIEW_CANDIDATES_DIR
            / f"{proposal_id}.candidate"
        )
        candidate_file.write_bytes(CANDIDATE + b"tampered\n")
        result = publish_approved(self.root, proposal_id)
        self.assertFalse(result.ok)
        self.assertFalse((self.root / candidate_destination).exists())
        self.assertTrue(candidate_file.exists())

        base_destination = "knowledge/concepts/base-change.md"
        source, _item, _staged, proposal_id = self.make_approved(
            destination=base_destination,
            source_path="knowledge/inbox/base-change.txt",
        )
        save_config(self.root, Config(knowledge_path="shelves"))
        result = publish_approved(self.root, proposal_id)
        self.assertFalse(result.ok)
        self.assertFalse((self.root / base_destination).exists())
        self.assertTrue(source.exists())

    def test_absent_destination_appearing_or_unsafe_path_blocks(self) -> None:
        _source, _item, _staged, proposal_id = self.make_approved()
        appeared = self.write_bytes(
            DESTINATION, b"unrelated content appeared\n"
        )
        result = publish_approved(self.root, proposal_id)
        self.assertFalse(result.ok)
        self.assertEqual(
            appeared.read_bytes(), b"unrelated content appeared\n"
        )
        self.assertFalse((self.root / PRIVATE_ARCHIVE_DIR).exists())

        symlink_destination = "knowledge/concepts/symlink.md"
        _source, _item, _staged, proposal_id = self.make_approved(
            destination=symlink_destination,
            source_path="knowledge/inbox/symlink.md.txt",
        )
        destination = self.root / symlink_destination
        destination.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(self.base / "outside.md", destination)
        result = publish_approved(self.root, proposal_id)
        self.assertFalse(result.ok)
        self.assertTrue(destination.is_symlink())
        self.assertEqual(
            result.reason, "destination is a symlink"
        )

    def test_archive_destination_is_never_overwritten(self) -> None:
        source, item, staged, proposal_id = self.make_approved()
        archive = self.write_private(
            ingestion.archive_relative_path(
                item.input_id, item.digest, ".txt"
            ),
            b"unrelated existing archive bytes\n",
        )
        result = publish_approved(self.root, proposal_id)
        self.assertFalse(result.ok)
        self.assertIn("archive destination already exists", result.reason)
        self.assertEqual(
            archive.read_bytes(), b"unrelated existing archive bytes\n"
        )
        self.assertFalse((self.root / DESTINATION).exists())
        self.assertTrue(source.exists())
        self.assertTrue((self.root / staged.staged_path).exists())


class PublishLintTests(PublishCase):
    def test_name_evaluation_and_archive_overlap_fail_closed(
        self,
    ) -> None:
        name_candidate = (
            b"# Note\n\nAlice was consistently underperforming.\n"
        )
        source, _item, _staged, proposal_id = self.make_approved(
            candidate=name_candidate
        )
        result = publish_approved(self.root, proposal_id)
        self.assertFalse(result.ok)
        self.assertEqual(
            result.reason, sensitivity_lint.NAME_EVALUATION_REASON
        )
        self.assertNotIn("Alice", repr(result))
        self.assertNotIn("underperforming", result.reason)
        self.assertFalse((self.root / DESTINATION).exists())
        self.assertTrue(source.exists())

        long_raw = (
            "synthetic raw private meeting notes "
            + "abcdefghij" * 12
            + "\n"
        )
        overlap_candidate = (
            b"# Note\n\n"
            + (("abcdefghij" * 12) + "\n").encode()
        )
        source, _item, _staged, proposal_id = self.make_approved(
            raw_text=long_raw, candidate=overlap_candidate
        )
        result = publish_approved(self.root, proposal_id)
        self.assertFalse(result.ok)
        self.assertEqual(
            result.reason, sensitivity_lint.PRIVATE_OVERLAP_REASON
        )
        self.assertNotIn("abcdefghij", result.reason)
        self.assertFalse((self.root / DESTINATION).exists())
        self.assertTrue(source.exists())

    def test_incomplete_archive_and_validation_failures_block_before_shelf(
        self,
    ) -> None:
        source, _item, staged, proposal_id = self.make_approved()
        scanner = sensitivity_lint.PrivateArchiveScanner(
            "private archive is unavailable; comparison incomplete"
        )
        with patch(
            "projectbrain.sensitivity_lint.scan_private_archive",
            return_value=scanner,
        ):
            result = publish_approved(self.root, proposal_id)
        self.assertFalse(result.ok)
        self.assertIn("comparison incomplete", result.reason)
        self.assertFalse((self.root / DESTINATION).exists())
        self.assert_state_record_absent_or_blocked()

        with patch(
            "projectbrain.validation.validate",
            side_effect=OSError("synthetic unavailable"),
        ):
            result = publish_approved(self.root, proposal_id)
        self.assertFalse(result.ok)
        self.assertEqual(result.reason, "structural lint unavailable")
        self.assertFalse((self.root / DESTINATION).exists())

        with patch(
            "projectbrain.validation.validate",
            return_value=[validation.Issue("knowledge/x.md", "synthetic")],
        ):
            result = publish_approved(self.root, proposal_id)
        self.assertFalse(result.ok)
        self.assertEqual(result.reason, "structural lint failed")
        self.assertFalse((self.root / DESTINATION).exists())
        self.assertTrue(source.exists())
        self.assertTrue((self.root / staged.staged_path).exists())

    def assert_state_record_absent_or_blocked(self) -> None:
        state_path = self.root / PRIVATE_PUBLISH_STATE
        if not state_path.exists():
            return
        records = self.publish_state()["records"]
        self.assertTrue(all(record["phase"] != PHASE_PUBLISHED for record in records))


class PublishLockTests(PublishCase):
    def test_curation_lock_and_review_lock_are_shared_and_fail_closed(
        self,
    ) -> None:
        source, _item, staged, proposal_id = self.make_approved()
        with repository.curation_lock(self.root):
            blocked = publish_approved(self.root, proposal_id)
        self.assertFalse(blocked.ok)
        self.assertIn("curation already locked", blocked.reason)
        self.assertFalse((self.root / DESTINATION).exists())
        self.assertFalse((self.root / PRIVATE_ARCHIVE_DIR).exists())
        self.assertTrue(source.exists())
        self.assertTrue((self.root / staged.staged_path).exists())

        observed: dict[str, object] = {}
        real_write = sensitivity_publish._write_shelf_candidate

        def write_while_locked(worktree, record, candidate, private_fd):
            self.assertTrue(
                (self.root / repository.CURATION_LOCK).is_file()
            )
            with (
                open(
                    self.root / sensitivity_review.PRIVATE_REVIEW_LOCK, "rb"
                ) as probe,
                self.assertRaises(BlockingIOError),
            ):
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            observed["probed"] = True
            return real_write(worktree, record, candidate, private_fd)

        held_destination = "knowledge/concepts/lock-held.md"
        _source, _item, _staged, proposal_id = self.make_approved(
            destination=held_destination,
            source_path="knowledge/inbox/lock-held.txt",
        )
        with patch(
            "projectbrain.sensitivity_publish._write_shelf_candidate",
            side_effect=write_while_locked,
        ):
            result = publish_approved(self.root, proposal_id)
        self.assertTrue(result.ok, result.manifest())
        self.assertTrue(observed.get("probed"))
        self.assertEqual(
            (self.root / held_destination).read_bytes(), CANDIDATE
        )

        # The curation lock is actually held during the shelf write.
        lock_destination = "knowledge/concepts/lock-present.md"
        _source, _item, _staged, proposal_id = self.make_approved(
            destination=lock_destination,
            source_path="knowledge/inbox/lock-present.txt",
        )
        observed2: list[bool] = []
        real_write2 = sensitivity_publish._write_shelf_candidate

        def check_lock_present(worktree, record, candidate, private_fd):
            (self.root / repository.CURATION_LOCK).stat()
            observed2.append(True)
            return real_write2(worktree, record, candidate, private_fd)

        with patch(
            "projectbrain.sensitivity_publish._write_shelf_candidate",
            side_effect=check_lock_present,
        ):
            result = publish_approved(self.root, proposal_id)
        self.assertTrue(result.ok, result.manifest())
        self.assertEqual(observed2, [True])

        # A review-lock failure refuses cleanly before shelf or archive.
        review_destination = "knowledge/concepts/review-lock.md"
        source, _item, staged, proposal_id = self.make_approved(
            destination=review_destination,
            source_path="knowledge/inbox/review-lock.txt",
        )
        with patch(
            "projectbrain.sensitivity_review.fcntl.flock",
            side_effect=OSError("synthetic lock failure"),
        ):
            failed = publish_approved(self.root, proposal_id)
        self.assertFalse(failed.ok)
        self.assertEqual(failed.status, "blocked")
        self.assertIn("review lock failed", failed.reason)
        self.assertFalse((self.root / review_destination).exists())
        self.assertTrue(source.exists())
        self.assertTrue((self.root / staged.staged_path).exists())


class PublishRecoveryTests(PublishCase):
    def test_interrupted_before_shelf_write_resumes_deterministically(
        self,
    ) -> None:
        source, item, staged, proposal_id = self.make_approved()
        with patch(
            "projectbrain.sensitivity_publish._write_shelf_candidate",
            return_value="simulated interruption; recovery required",
        ):
            interrupted = publish_approved(self.root, proposal_id)
        self.assertFalse(interrupted.ok)
        self.assertEqual(interrupted.status, RECOVERY_REQUIRED_STATUS)
        self.assertTrue(interrupted.recovery_required)
        self.assert_content_free(interrupted)
        self.assertEqual(
            self.publish_state()["records"][0]["phase"], PHASE_PUBLISHING
        )
        self.assertFalse((self.root / DESTINATION).exists())
        archive = self.archive_file_for(staged, item)
        self.assertEqual(archive.read_bytes(), source.read_bytes())
        self.assertTrue(source.exists())
        self.assertTrue((self.root / staged.staged_path).exists())

        recovered = publish_approved(self.root, proposal_id)
        self.assertTrue(recovered.ok, recovered.manifest())
        self.assertTrue(recovered.published)
        self.assertEqual(
            (self.root / DESTINATION).read_bytes(), CANDIDATE
        )
        self.assertEqual(
            self.publish_state()["records"][0]["phase"], PHASE_PUBLISHED
        )
        self.assertEqual(recover_publications(self.root), ())

    def test_interrupted_after_shelf_write_finalizes_without_rewriting(
        self,
    ) -> None:
        source, _item, staged, proposal_id = self.make_approved()
        real_save = sensitivity_publish._save_publish_record

        def fail_after_shelf(root, record, *, expect_existing):
            if expect_existing is not None:
                raise sensitivity_publish._RecoveryRequired(
                    "simulated interruption after shelf write"
                )
            return real_save(
                root, record, expect_existing=expect_existing
            )

        with patch(
            "projectbrain.sensitivity_publish._save_publish_record",
            side_effect=fail_after_shelf,
        ):
            interrupted = publish_approved(self.root, proposal_id)
        self.assertEqual(interrupted.status, RECOVERY_REQUIRED_STATUS)
        destination = self.root / DESTINATION
        self.assertEqual(destination.read_bytes(), CANDIDATE)
        first_identity = (destination.stat().st_ino, destination.stat().st_mtime_ns)
        self.assertEqual(
            self.publish_state()["records"][0]["phase"], PHASE_PUBLISHING
        )
        recovered = publish_approved(self.root, proposal_id)
        self.assertTrue(recovered.ok, recovered.manifest())
        self.assertTrue(recovered.published)
        self.assertEqual(destination.read_bytes(), CANDIDATE)
        self.assertEqual(
            (destination.stat().st_ino, destination.stat().st_mtime_ns),
            first_identity,
        )
        self.assertEqual(
            self.publish_state()["records"][0]["phase"], PHASE_PUBLISHED
        )
        self.assertTrue(source.exists())
        self.assertTrue((self.root / staged.staged_path).exists())

    def test_exact_temp_is_reused_and_partial_temp_is_preserved(self) -> None:
        _source, _item, _staged, proposal_id = self.make_approved()

        def create_temp_then_interrupt(worktree, record, candidate, private_fd):
            destination_parts = tuple(record.destination.split("/"))
            knowledge_parts = tuple(record.knowledge_path.split("/"))
            parent_fd, _ids, _reached, error = (
                sensitivity_publish._open_shelf_parent(
                    worktree,
                    destination_parts[:-1],
                    len(knowledge_parts),
                    create=True,
                )
            )
            self.assertEqual(error, "")
            assert parent_fd is not None
            try:
                _identity, temp_error = (
                    sensitivity_publish._prepare_publish_temp(
                        private_fd, record.temp_name, candidate
                    )
                )
                self.assertEqual(temp_error, "")
            finally:
                os.close(parent_fd)
            return "interrupted with exact temporary; recovery required"

        with patch(
            "projectbrain.sensitivity_publish._write_shelf_candidate",
            side_effect=create_temp_then_interrupt,
        ):
            interrupted = publish_approved(self.root, proposal_id)
        self.assertEqual(interrupted.status, RECOVERY_REQUIRED_STATUS)
        temp_name = self.publish_record(proposal_id)["temp_name"]
        review_dir = self.root / sensitivity_review.PRIVATE_REVIEW_DIR
        temp_file = review_dir / temp_name
        self.assertEqual(temp_file.read_bytes(), CANDIDATE)
        self.assertEqual(temp_file.stat().st_mode & 0o077, 0)
        self.assertFalse(
            ((self.root / DESTINATION).parent / temp_name).exists()
        )
        recovered = publish_approved(self.root, proposal_id)
        self.assertTrue(recovered.ok, recovered.manifest())
        self.assertFalse(temp_file.exists())
        self.assertEqual((self.root / DESTINATION).read_bytes(), CANDIDATE)

        partial_destination = "knowledge/concepts/partial.md"
        source, _item, staged, proposal_id = self.make_approved(
            destination=partial_destination,
            source_path="knowledge/inbox/partial.txt",
        )
        with patch(
            "projectbrain.sensitivity_publish._write_shelf_candidate",
            return_value="interrupted before temp; recovery required",
        ):
            interrupted = publish_approved(self.root, proposal_id)
        self.assertEqual(interrupted.status, RECOVERY_REQUIRED_STATUS)
        temp_name = self.publish_record(proposal_id)["temp_name"]
        destination = self.root / partial_destination
        temp_file = review_dir / temp_name
        temp_file.write_bytes(CANDIDATE[:10])
        os.chmod(temp_file, 0o600)
        blocked = publish_approved(self.root, proposal_id)
        self.assertEqual(blocked.status, RECOVERY_REQUIRED_STATUS)
        self.assertIn("partial publication temporary", blocked.reason)
        self.assertEqual(temp_file.read_bytes(), CANDIDATE[:10])
        self.assertFalse(destination.exists())
        self.assertTrue(source.exists())
        self.assertTrue((self.root / staged.staged_path).exists())

    def test_linked_temporary_is_recovered_and_uncertain_destination_blocks(
        self,
    ) -> None:
        source, _item, staged, proposal_id = self.make_approved()

        def link_then_interrupt(worktree, record, candidate, private_fd):
            destination_parts = tuple(record.destination.split("/"))
            knowledge_parts = tuple(record.knowledge_path.split("/"))
            parent_fd, _ids, _reached, error = (
                sensitivity_publish._open_shelf_parent(
                    worktree,
                    destination_parts[:-1],
                    len(knowledge_parts),
                    create=True,
                )
            )
            self.assertEqual(error, "")
            assert parent_fd is not None
            try:
                _identity, temp_error = (
                    sensitivity_publish._prepare_publish_temp(
                        private_fd, record.temp_name, candidate
                    )
                )
                self.assertEqual(temp_error, "")
                os.link(
                    record.temp_name,
                    destination_parts[-1],
                    src_dir_fd=private_fd,
                    dst_dir_fd=parent_fd,
                    follow_symlinks=False,
                )
            finally:
                os.close(parent_fd)
            return "interrupted after link; recovery required"

        with patch(
            "projectbrain.sensitivity_publish._write_shelf_candidate",
            side_effect=link_then_interrupt,
        ):
            interrupted = publish_approved(self.root, proposal_id)
        self.assertEqual(interrupted.status, RECOVERY_REQUIRED_STATUS)
        destination = self.root / DESTINATION
        temp_name = self.publish_record(proposal_id)["temp_name"]
        temp_file = self.root / sensitivity_review.PRIVATE_REVIEW_DIR / temp_name
        self.assertEqual(destination.read_bytes(), CANDIDATE)
        self.assertEqual(destination.stat().st_nlink, 2)
        self.assertEqual(temp_file.stat().st_nlink, 2)
        recovered = publish_approved(self.root, proposal_id)
        self.assertTrue(recovered.ok, recovered.manifest())
        self.assertEqual(destination.read_bytes(), CANDIDATE)
        self.assertEqual(destination.stat().st_nlink, 1)
        self.assertFalse(temp_file.exists())
        self.assertEqual(
            self.publish_record(proposal_id)["phase"], PHASE_PUBLISHED
        )
        self.assertTrue(source.exists())
        self.assertTrue((self.root / staged.staged_path).exists())

        uncertain_destination = "knowledge/concepts/uncertain.md"
        source, _item, staged, proposal_id = self.make_approved(
            destination=uncertain_destination,
            source_path="knowledge/inbox/uncertain.txt",
        )
        with patch(
            "projectbrain.sensitivity_publish._write_shelf_candidate",
            return_value="interrupted; recovery required",
        ):
            publish_approved(self.root, proposal_id)
        unrelated = self.write_bytes(
            uncertain_destination, b"unrelated destination content\n"
        )
        uncertain = publish_approved(self.root, proposal_id)
        self.assertEqual(uncertain.status, RECOVERY_REQUIRED_STATUS)
        self.assertEqual(
            unrelated.read_bytes(), b"unrelated destination content\n"
        )
        self.assert_content_free(uncertain)
        self.assertTrue(source.exists())
        self.assertTrue((self.root / staged.staged_path).exists())

    def test_existing_candidate_destination_verifies_recorded_temp(self) -> None:
        _source, _item, _staged, proposal_id = self.make_approved()

        def leave_candidate_and_partial_temp(
            worktree, record, candidate, private_fd
        ):
            self.write_bytes(DESTINATION, candidate)
            temp_file = (
                self.root
                / sensitivity_review.PRIVATE_REVIEW_DIR
                / record.temp_name
            )
            temp_file.write_bytes(candidate[:10])
            os.chmod(temp_file, 0o600)
            return "interrupted with partial temporary; recovery required"

        with patch(
            "projectbrain.sensitivity_publish._write_shelf_candidate",
            side_effect=leave_candidate_and_partial_temp,
        ):
            interrupted = publish_approved(self.root, proposal_id)
        self.assertEqual(interrupted.status, RECOVERY_REQUIRED_STATUS)
        destination = self.root / DESTINATION
        temp_name = self.publish_record(proposal_id)["temp_name"]
        temp_file = self.root / sensitivity_review.PRIVATE_REVIEW_DIR / temp_name
        self.assertEqual(destination.read_bytes(), CANDIDATE)
        self.assertEqual(temp_file.read_bytes(), CANDIDATE[:10])
        blocked = publish_approved(self.root, proposal_id)
        self.assertEqual(blocked.status, RECOVERY_REQUIRED_STATUS)
        self.assertIn("temporary file is partial or mismatched", blocked.reason)
        self.assertEqual(destination.read_bytes(), CANDIDATE)
        self.assertEqual(temp_file.read_bytes(), CANDIDATE[:10])
        self.assertEqual(
            self.publish_record(proposal_id)["phase"], PHASE_PUBLISHING
        )
        self.assert_content_free(blocked)

    def test_unsupported_publish_state_version_fails_closed(self) -> None:
        source, _item, _staged, proposal_id = self.make_approved()
        state_path = self.write_private(
            PRIVATE_PUBLISH_STATE,
            b'{"version":3,"records":[]}\n',
        )
        result = publish_approved(self.root, proposal_id)
        self.assertFalse(result.ok)
        self.assertEqual(result.status, "blocked")
        self.assertIn("publication storage version is unsupported", result.reason)
        self.assertEqual(state_path.read_bytes(), b'{"version":3,"records":[]}\n')
        self.assertFalse((self.root / DESTINATION).exists())
        self.assertTrue(source.exists())

    def test_version_one_publish_state_is_refused(self) -> None:
        source, _item, _staged, proposal_id = self.make_approved()
        state_path = self.write_private(
            PRIVATE_PUBLISH_STATE,
            b'{"version":1,"records":[]}\n',
        )
        result = publish_approved(self.root, proposal_id)
        self.assertFalse(result.ok)
        self.assertEqual(result.status, "blocked")
        self.assertIn("publication storage version is unsupported", result.reason)
        self.assertEqual(state_path.read_bytes(), b'{"version":1,"records":[]}\n')
        self.assertFalse((self.root / DESTINATION).exists())
        self.assertTrue(source.exists())

    def test_archive_failure_blocks_before_publication_intent(self) -> None:
        source, _item, staged, proposal_id = self.make_approved()
        with patch(
            "projectbrain.sensitivity_publish._ensure_archive",
            return_value="archive destination already exists",
        ):
            result = publish_approved(self.root, proposal_id)
        self.assertFalse(result.ok)
        self.assertEqual(result.status, "blocked")
        self.assertFalse((self.root / PRIVATE_PUBLISH_STATE).exists())
        self.assertFalse((self.root / DESTINATION).exists())
        self.assertTrue(source.exists())
        self.assertTrue((self.root / staged.staged_path).exists())


class PublishCliTests(PublishCase):
    def test_cli_publish_and_recover_are_content_free(self) -> None:
        _source, _item, _staged, proposal_id = self.make_approved()
        code, out, err = self.cli("review", "publish", proposal_id)
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["status"], "published")
        self.assertNotIn(RAW_SENTINEL, out)
        self.assertNotIn(CANDIDATE_SENTINEL, out)
        self.assertNotIn(RAW_SENTINEL, err)
        self.assertNotIn(CANDIDATE_SENTINEL, err)
        self.assertEqual(
            (self.root / DESTINATION).read_bytes(), CANDIDATE
        )
        code, out, err = self.cli("review", "recover")
        self.assertEqual(code, 0, err)
        recovered = json.loads(out)
        self.assertEqual(recovered["recovered"], [])
        self.assertNotIn(CANDIDATE_SENTINEL, out)

        source, _item, staged, proposal_id = self.make_approved(
            destination="knowledge/concepts/recovered.md"
        )
        with patch(
            "projectbrain.sensitivity_publish._write_shelf_candidate",
            return_value="simulated interruption; recovery required",
        ):
            code, out, err = self.cli("review", "publish", proposal_id)
        self.assertEqual(code, 1)
        self.assertIn("recovery required", err)
        self.assertNotIn(CANDIDATE_SENTINEL, err)
        self.assertNotIn(RAW_SENTINEL, err)
        code, out, err = self.cli("review", "recover")
        self.assertEqual(code, 0, err)
        recovered = json.loads(out)
        self.assertEqual(len(recovered["recovered"]), 1)
        self.assertTrue(recovered["recovered"][0]["ok"])
        self.assertEqual(
            recovered["recovered"][0]["status"], "published"
        )
        self.assertNotIn(CANDIDATE_SENTINEL, out)
        self.assertNotIn(RAW_SENTINEL, out)
        self.assertEqual(
            (self.root / "knowledge/concepts/recovered.md").read_bytes(),
            CANDIDATE,
        )
        self.assertTrue(source.exists())
        self.assertTrue((self.root / staged.staged_path).exists())

    def test_cli_invalid_proposal_and_recovery_never_echo_content(self) -> None:
        source, _item, staged, _proposal_id = self.make_approved()
        code, out, err = self.cli(
            "review", "publish", f"{CANDIDATE_SENTINEL}-invalid"
        )
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("invalid proposal id", err)
        self.assertNotIn(CANDIDATE_SENTINEL, err)
        self.assertNotIn(RAW_SENTINEL, err)
        self.assertTrue(source.exists())
        self.assertTrue((self.root / staged.staged_path).exists())


if __name__ == "__main__":
    unittest.main()

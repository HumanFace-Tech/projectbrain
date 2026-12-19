"""Additive sensitivity scanner and explicit private-intake primitive tests.

These tests verify standalone helpers only. They do not assert or change any
behavior of the existing capture, inbox classification, curation, or manual
receipt paths; a compatibility test confirms those paths remain unchanged.
All data is synthetic; no model, profile, or network is used.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from projectbrain import ingestion, sensitivity
from projectbrain.cli import main
from projectbrain.curation import pending_inbox
from projectbrain.ingestion import (
    PRIVATE_STAGING_DIR,
    classify_inbox,
    staged_relative_path,
    store_private_intake,
)
from projectbrain.repository import Config, capture, initialize

SENTINEL = "SYNTHETIC-PRIVATE-SENTINEL"


class PrivateIntakeCase(unittest.TestCase):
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
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(["--root", str(self.root), *args])
        return code, out.getvalue(), err.getvalue()

    def assert_content_free(self, value: object) -> None:
        text = repr(value)
        self.assertNotIn(SENTINEL, text)
        manifest = getattr(value, "manifest", None)
        if callable(manifest):
            self.assertNotIn(SENTINEL, json.dumps(manifest(), sort_keys=True))


class SensitivityScannerTests(PrivateIntakeCase):
    def test_required_categories_and_name_evaluation_are_detected(self) -> None:
        cases = (
            ("personnel_performance",
             "Jordan Smith received a poor performance review."),
            ("compensation", "Her salary and bonus were reduced."),
            ("legal", "Legal counsel advised a settlement."),
            ("health", "Medical leave followed a diagnosis."),
            ("credentials_secrets", "Rotate the API key and password."),
            ("customer_personal_data",
             "Customer email alice@example.com was exported."),
            ("name_evaluation", "Alice Johnson is underperforming this quarter."),
            ("confidentiality", "This note is confidential and off the record."),
        )
        for category, text in cases:
            with self.subTest(category=category):
                value = f"{SENTINEL} {text}"
                result = sensitivity.assess_text(value)
                self.assertTrue(result.held)
                self.assertTrue(result.requires_review)
                self.assertEqual(result.reason, sensitivity.SENSITIVE_REASON)
                self.assertIn(category, result.categories)
                self.assertFalse(result.uncertain)
                self.assertFalse(result.manifest()["authorized"])
                self.assert_content_free(result)

    def test_no_match_is_still_unreviewed_and_never_authorizes(self) -> None:
        for text in (
            "Alice Johnson shipped the parser update.",
            "Approved summary about parser design.",
            "Pending evidence for the release note.",
        ):
            with self.subTest(text=text):
                result = sensitivity.assess_text(text)
                self.assertTrue(result.held)
                self.assertTrue(result.requires_review)
                self.assertEqual(result.reason, sensitivity.UNREVIEWED_REASON)
                self.assertEqual(result.categories, ())
                self.assertFalse(result.uncertain)
                self.assertFalse(result.manifest()["authorized"])

    def test_decoded_multiline_fields_are_scanned_individually(self) -> None:
        decoded = sensitivity.assess_fields(["Alice\nJohnson is lazy"])
        self.assertTrue(decoded.held)
        self.assertEqual(decoded.reason, sensitivity.SENSITIVE_REASON)
        self.assertIn("name_evaluation", decoded.categories)

        escaped_only = sensitivity.assess_fields(["Alice\\nJohnson is lazy"])
        self.assertTrue(escaped_only.held)
        self.assertEqual(escaped_only.reason, sensitivity.UNREVIEWED_REASON)

    def test_uncertain_or_failed_scan_is_fixed_and_content_free(self) -> None:
        marked = sensitivity.assess_text(
            f"{SENTINEL} not sure if this is sensitive"
        )
        self.assertTrue(marked.held)
        self.assertTrue(marked.uncertain)
        self.assertTrue(marked.requires_review)
        self.assertEqual(marked.reason, sensitivity.UNCERTAIN_REASON)
        self.assert_content_free(marked)

        self.assertTrue(sensitivity.assess_text(None).uncertain)
        with patch.object(sensitivity, "MAX_SCAN_CHARS", 4):
            bounded = sensitivity.assess_text("longer than four")
        self.assertTrue(bounded.held)
        self.assertTrue(bounded.uncertain)

        self.assertTrue(sensitivity.assess_fields([123]).uncertain)
        with patch.object(
            sensitivity, "_name_evaluation", side_effect=RuntimeError("boom")
        ):
            failed = sensitivity.assess_fields(["plain text"])
        self.assertTrue(failed.held)
        self.assertTrue(failed.uncertain)
        self.assertEqual(failed.reason, sensitivity.UNCERTAIN_REASON)
        self.assertNotIn("boom", repr(failed))
        self.assertNotIn("Traceback", repr(failed))

    def test_field_limits_mappings_iteration_errors_and_mixed_uncertainty(
        self,
    ) -> None:
        mapping = sensitivity.assess_fields({"password": "value"})
        self.assertTrue(mapping.held)
        self.assertTrue(mapping.uncertain)
        self.assertEqual(mapping.categories, ())
        self.assertEqual(mapping.reason, sensitivity.UNCERTAIN_REASON)

        mixed = sensitivity.assess_fields(["password", 123])
        self.assertTrue(mixed.held)
        self.assertTrue(mixed.uncertain)
        self.assertEqual(mixed.reason, sensitivity.UNCERTAIN_REASON)
        self.assertIn("credentials_secrets", mixed.categories)
        self.assertFalse(mixed.manifest()["authorized"])

        single_mixed = sensitivity.assess_text(
            "password but not sure if this is sensitive"
        )
        self.assertTrue(single_mixed.uncertain)
        self.assertEqual(single_mixed.reason, sensitivity.UNCERTAIN_REASON)
        self.assertIn("credentials_secrets", single_mixed.categories)

        def infinite_fields():
            while True:
                yield "password"

        with patch.object(sensitivity, "MAX_FIELDS", 2):
            limited_count = sensitivity.assess_fields(infinite_fields())
        self.assertTrue(limited_count.uncertain)
        self.assertEqual(limited_count.reason, sensitivity.UNCERTAIN_REASON)

        with patch.object(sensitivity, "MAX_TOTAL_FIELD_CHARS", 5):
            limited_total = sensitivity.assess_fields(["abc", "def"])
        self.assertTrue(limited_total.uncertain)
        self.assertEqual(limited_total.reason, sensitivity.UNCERTAIN_REASON)

        with patch.object(sensitivity, "MAX_SCAN_CHARS", 3):
            limited_field = sensitivity.assess_fields(["long"])
        self.assertTrue(limited_field.uncertain)

        def failing_fields():
            yield "password"
            raise RuntimeError("boom-secret")

        iteration_failure = sensitivity.assess_fields(failing_fields())
        self.assertTrue(iteration_failure.held)
        self.assertTrue(iteration_failure.uncertain)
        self.assertEqual(iteration_failure.reason, sensitivity.UNCERTAIN_REASON)
        self.assertIn("credentials_secrets", iteration_failure.categories)
        self.assertNotIn("boom-secret", repr(iteration_failure))

        class BadIterable:
            def __iter__(self):
                raise RuntimeError("boom-secret")

        bad_iter = sensitivity.assess_fields(BadIterable())
        self.assertTrue(bad_iter.held)
        self.assertTrue(bad_iter.uncertain)
        self.assertEqual(bad_iter.reason, sensitivity.UNCERTAIN_REASON)
        self.assertNotIn("boom-secret", repr(bad_iter))


class PrivateIntakeTests(PrivateIntakeCase):
    def test_exact_original_bytes_are_retained_privately_with_mode_0600(
        self,
    ) -> None:
        data = (
            b"\xff\x00" + SENTINEL.encode() + b"\r\nsecond line\nno-normalize\n"
        )
        result = store_private_intake(
            self.root, Config(), "intake-1", data, suffix=".txt"
        )
        self.assertTrue(result.ok, result)
        self.assertIsNone(result.source_path)
        assert result.staged_path is not None
        self.assertTrue(result.staged_path.startswith(PRIVATE_STAGING_DIR))
        target = self.root / result.staged_path
        self.assertEqual(target.read_bytes(), data)
        self.assertEqual(target.stat().st_mode & 0o777, 0o600)
        self.assert_content_free(result)
        self.assertEqual(self.shared_inbox_names(), ["SCHEMA.md"])

        before = target.stat()
        repeated = store_private_intake(
            self.root, Config(), "intake-1", data, suffix=".txt"
        )
        self.assertTrue(repeated.ok, repeated)
        self.assertEqual(repeated.staged_path, result.staged_path)
        after = target.stat()
        self.assertEqual((before.st_dev, before.st_ino),
                         (after.st_dev, after.st_ino))
        self.assertEqual(target.read_bytes(), data)

    def test_different_content_uses_new_digest_path_without_overwrite(
        self,
    ) -> None:
        first_bytes = b"first exact bytes\n"
        second_bytes = b"second exact bytes\n"
        first = store_private_intake(
            self.root, Config(), "intake-2", first_bytes, suffix=".txt"
        )
        second = store_private_intake(
            self.root, Config(), "intake-2", second_bytes, suffix=".txt"
        )
        self.assertTrue(first.ok and second.ok)
        assert first.staged_path and second.staged_path
        self.assertNotEqual(first.staged_path, second.staged_path)
        self.assertEqual((self.root / first.staged_path).read_bytes(), first_bytes)
        self.assertEqual((self.root / second.staged_path).read_bytes(), second_bytes)

    def test_rejects_invalid_input_metadata_and_non_bytes(self) -> None:
        for input_id in ("", "../escape", "bad/id", "-option", "a" * 129):
            with self.subTest(input_id=input_id):
                blocked = store_private_intake(
                    self.root, Config(), input_id, b"bytes\n"
                )
                self.assertFalse(blocked.ok)
        for data in ("text", bytearray(b"bytes"), None):
            with self.subTest(data=type(data).__name__):
                blocked = store_private_intake(
                    self.root, Config(), "intake-3", data  # type: ignore[arg-type]
                )
                self.assertFalse(blocked.ok)
                self.assertIn("input bytes are unavailable", blocked.reason)
        for suffix in ("../x", ".json", ""):
            with self.subTest(suffix=suffix):
                blocked = store_private_intake(
                    self.root, Config(), "intake-3", b"bytes\n", suffix=suffix
                )
                self.assertFalse(blocked.ok)
                self.assertIn("unsupported file type", blocked.reason)
        self.assertFalse((self.root / ".projectbrain-private").exists())

    def test_unsafe_ignore_symlink_and_permissions_fail_closed(self) -> None:
        self.write(".gitignore", "unrelated-pattern\n")
        not_ignored = store_private_intake(
            self.root, Config(), "intake-4", b"exact bytes\n"
        )
        self.assertFalse(not_ignored.ok)
        self.assertIn("not ignored by Git", not_ignored.reason)
        self.assertNotIn(SENTINEL, not_ignored.reason)
        self.assertFalse((self.root / ".projectbrain-private").exists())

        self.write(".gitignore", ".projectbrain-private/\n")
        outside = self.base / "outside-private"
        outside.mkdir()
        (self.root / ".projectbrain-private").symlink_to(
            outside, target_is_directory=True
        )
        symlinked = store_private_intake(
            self.root, Config(), "intake-4", b"exact bytes\n"
        )
        self.assertFalse(symlinked.ok)
        self.assertIn("symlink", symlinked.reason)
        self.assertEqual(list(outside.iterdir()), [])

        (self.root / ".projectbrain-private").unlink()
        private_root = self.root / ".projectbrain-private"
        private_root.mkdir()
        os.chmod(private_root, 0o755)
        permissive = store_private_intake(
            self.root, Config(), "intake-4", b"exact bytes\n"
        )
        self.assertFalse(permissive.ok)
        self.assertIn("not private", permissive.reason)
        self.assertEqual(private_root.stat().st_mode & 0o777, 0o755)
        self.assertEqual(list(private_root.iterdir()), [])

    def test_post_write_permission_widening_and_directory_change_fail_closed(
        self,
    ) -> None:
        data = b"exact bytes\n"
        digest = hashlib.sha256(data).hexdigest()
        target = self.root / staged_relative_path(
            "intake-perm", digest, ".txt"
        )
        real_read_fd = ingestion._read_fd

        def widen_after_read(fd: int, max_bytes: int) -> bytes:
            result = real_read_fd(fd, max_bytes)
            if target.exists():
                os.chmod(target, 0o644)
            return result

        with patch("projectbrain.ingestion._read_fd", side_effect=widen_after_read):
            widened = store_private_intake(
                self.root, Config(), "intake-perm", data, suffix=".txt"
            )
        self.assertFalse(widened.ok)
        self.assertIn("not private", widened.reason)
        self.assertIn("operator review required", widened.reason)
        self.assertEqual(target.stat().st_mode & 0o777, 0o644)
        self.assertEqual(target.read_bytes(), data)

        digest2 = hashlib.sha256(b"directory bytes\n").hexdigest()
        target2 = self.root / staged_relative_path(
            "intake-dir", digest2, ".txt"
        )
        staging_dir = self.root / PRIVATE_STAGING_DIR
        real_write_all = ingestion._write_all

        def widen_directory(fd: int, raw: bytes) -> None:
            real_write_all(fd, raw)
            if staging_dir.exists():
                os.chmod(staging_dir, 0o755)

        with patch("projectbrain.ingestion._write_all", side_effect=widen_directory):
            directory_changed = store_private_intake(
                self.root, Config(), "intake-dir", b"directory bytes\n", suffix=".txt"
            )
        self.assertFalse(directory_changed.ok)
        self.assertIn("private directory is not private", directory_changed.reason)
        self.assertIn("operator review required", directory_changed.reason)
        self.assertEqual(target2.read_bytes(), b"directory bytes\n")
        self.assertEqual(staging_dir.stat().st_mode & 0o777, 0o755)

    def test_failed_destinations_preserve_bytes_and_never_unlink(self) -> None:
        partial_data = b"partial write bytes\n"
        partial_digest = hashlib.sha256(partial_data).hexdigest()
        partial_target = self.root / staged_relative_path(
            "intake-partial", partial_digest, ".txt"
        )

        def partial_then_fail(fd: int, raw: bytes) -> None:
            os.write(fd, b"partial")
            raise OSError("disk full")

        with patch(
            "projectbrain.ingestion._write_all", side_effect=partial_then_fail
        ), patch(
            "projectbrain.ingestion.os.unlink",
            side_effect=AssertionError("must not unlink"),
        ):
            partial = store_private_intake(
                self.root, Config(), "intake-partial", partial_data, suffix=".txt"
            )
        self.assertFalse(partial.ok)
        self.assertIn("private intake write failed", partial.reason)
        self.assertIn("operator review required", partial.reason)
        self.assertEqual(partial_target.read_bytes(), b"partial")
        self.assertEqual(partial_target.stat().st_mode & 0o777, 0o600)

        full_data = b"full write bytes\n"
        full_digest = hashlib.sha256(full_data).hexdigest()
        full_target = self.root / staged_relative_path(
            "intake-full", full_digest, ".txt"
        )
        real_write_all = ingestion._write_all

        def full_then_fail(fd: int, raw: bytes) -> None:
            real_write_all(fd, raw)
            raise OSError("disk full")

        with patch(
            "projectbrain.ingestion._write_all", side_effect=full_then_fail
        ), patch(
            "projectbrain.ingestion.os.unlink",
            side_effect=AssertionError("must not unlink"),
        ):
            full = store_private_intake(
                self.root, Config(), "intake-full", full_data, suffix=".txt"
            )
        self.assertFalse(full.ok)
        self.assertIn("private intake write failed", full.reason)
        self.assertIn("operator review required", full.reason)
        self.assertEqual(full_target.read_bytes(), full_data)

        replace_data = b"replace failure bytes\n"
        replace_digest = hashlib.sha256(replace_data).hexdigest()
        replace_target = self.root / staged_relative_path(
            "intake-replace", replace_digest, ".txt"
        )
        unrelated = b"UNRELATED-FILE-\xff\n"

        def replace_then_fail(fd: int, raw: bytes) -> None:
            os.rename(replace_target, replace_target.with_name("replaced-old.txt"))
            replace_target.write_bytes(unrelated)
            raise OSError("disk full")

        with patch(
            "projectbrain.ingestion._write_all", side_effect=replace_then_fail
        ), patch(
            "projectbrain.ingestion.os.unlink",
            side_effect=AssertionError("must not unlink"),
        ):
            replaced = store_private_intake(
                self.root, Config(), "intake-replace", replace_data, suffix=".txt"
            )
        self.assertFalse(replaced.ok)
        self.assertIn("private intake write failed", replaced.reason)
        self.assertIn("operator review required", replaced.reason)
        self.assertEqual(replace_target.read_bytes(), unrelated)

    def test_replacement_during_git_checks_fails_without_unlink_both_branches(
        self,
    ) -> None:
        create_data = b"create branch bytes\n"
        create_digest = hashlib.sha256(create_data).hexdigest()
        create_target = self.root / staged_relative_path(
            "intake-create-git", create_digest, ".txt"
        )
        create_unrelated = b"CREATE-UNRELATED-\xff\n"
        create_replaced = False
        real_git_run = ingestion._git_preflight_run

        def replace_during_create_git(args: list[str], cwd: Path):
            nonlocal create_replaced
            proc = real_git_run(args, cwd)
            if not create_replaced and create_target.exists():
                os.rename(
                    create_target,
                    create_target.with_name("create-replaced-old.txt"),
                )
                create_target.write_bytes(create_unrelated)
                create_replaced = True
            return proc

        with patch(
            "projectbrain.ingestion._git_preflight_run",
            side_effect=replace_during_create_git,
        ):
            created = store_private_intake(
                self.root, Config(), "intake-create-git", create_data, suffix=".txt"
            )
        self.assertTrue(create_replaced)
        self.assertFalse(created.ok)
        self.assertIn("operator review required", created.reason)
        self.assertEqual(create_target.read_bytes(), create_unrelated)

        reuse_data = b"reuse branch exact bytes\n"
        reuse_digest = hashlib.sha256(reuse_data).hexdigest()
        reuse_target = self.root / staged_relative_path(
            "intake-reuse-git", reuse_digest, ".txt"
        )
        first = store_private_intake(
            self.root, Config(), "intake-reuse-git", reuse_data, suffix=".txt"
        )
        self.assertTrue(first.ok, first)
        original_inode = reuse_target.stat().st_ino
        armed = False
        reuse_replaced = False
        real_inspect = ingestion._inspect_private_intake_copy
        real_git_run = ingestion._git_preflight_run

        def arm_after_pin(*args: object, **kwargs: object):
            nonlocal armed
            result = real_inspect(*args, **kwargs)
            if result[0]:
                armed = True
            return result

        def replace_during_reuse_git(args: list[str], cwd: Path):
            nonlocal reuse_replaced
            proc = real_git_run(args, cwd)
            if armed and not reuse_replaced and reuse_target.exists():
                os.rename(
                    reuse_target,
                    reuse_target.with_name("reuse-replaced-old.txt"),
                )
                reuse_target.write_bytes(reuse_data)
                os.chmod(reuse_target, 0o600)
                reuse_replaced = True
            return proc

        with patch(
            "projectbrain.ingestion._inspect_private_intake_copy",
            side_effect=arm_after_pin,
        ), patch(
            "projectbrain.ingestion._git_preflight_run",
            side_effect=replace_during_reuse_git,
        ):
            reused = store_private_intake(
                self.root, Config(), "intake-reuse-git", reuse_data, suffix=".txt"
            )
        self.assertTrue(reuse_replaced)
        self.assertNotEqual(reuse_target.stat().st_ino, original_inode)
        self.assertFalse(reused.ok)
        self.assertIn("changed during verification", reused.reason)
        self.assertIn("operator review required", reused.reason)
        self.assertEqual(reuse_target.read_bytes(), reuse_data)

    def test_no_subprocess_runs_after_final_verification(self) -> None:
        data = b"ordering bytes\n"
        verify_started = False
        real_verify = ingestion._verify_private_intake_copy
        real_git_run = ingestion._git_preflight_run

        def mark_verify(*args: object, **kwargs: object):
            nonlocal verify_started
            verify_started = True
            return real_verify(*args, **kwargs)

        def forbid_git(args: list[str], cwd: Path):
            if verify_started:
                raise AssertionError("subprocess ran after final verification")
            return real_git_run(args, cwd)

        with patch(
            "projectbrain.ingestion._verify_private_intake_copy",
            side_effect=mark_verify,
        ), patch(
            "projectbrain.ingestion._git_preflight_run",
            side_effect=forbid_git,
        ):
            create = store_private_intake(
                self.root, Config(), "intake-order", data, suffix=".txt"
            )
            self.assertTrue(create.ok, create)
            verify_started = False
            reuse = store_private_intake(
                self.root, Config(), "intake-order", data, suffix=".txt"
            )
            self.assertTrue(reuse.ok, reuse)

    def test_tracked_private_storage_and_tampered_destination_fail_closed(
        self,
    ) -> None:
        stored = store_private_intake(
            self.root, Config(), "intake-5", b"exact bytes\n", suffix=".txt"
        )
        self.assertTrue(stored.ok, stored)
        assert stored.staged_path is not None
        target = self.root / stored.staged_path

        os.chmod(target, 0o644)
        permissive_copy = store_private_intake(
            self.root, Config(), "intake-5", b"exact bytes\n", suffix=".txt"
        )
        self.assertFalse(permissive_copy.ok)
        self.assertIn("not private", permissive_copy.reason)
        self.assertEqual(target.stat().st_mode & 0o777, 0o644)
        self.assertEqual(target.read_bytes(), b"exact bytes\n")
        os.chmod(target, 0o600)

        target.write_bytes(b"tampered\n")
        tampered = store_private_intake(
            self.root, Config(), "intake-5", b"exact bytes\n", suffix=".txt"
        )
        self.assertFalse(tampered.ok)
        self.assertIn("different version", tampered.reason)
        self.assertEqual(target.read_bytes(), b"tampered\n")

        target.unlink()
        outside_file = self.write("outside.txt", "OUTSIDE-SENTINEL\n")
        target.symlink_to(outside_file)
        linked = store_private_intake(
            self.root, Config(), "intake-5", b"exact bytes\n", suffix=".txt"
        )
        self.assertFalse(linked.ok)
        self.assertIn("symlink", linked.reason)
        self.assertEqual(outside_file.read_text(encoding="utf-8"), "OUTSIDE-SENTINEL\n")

        target.unlink()
        tracked_file = self.root / PRIVATE_STAGING_DIR / "tracked-private.txt"
        tracked_file.parent.mkdir(parents=True, exist_ok=True)
        tracked_file.write_bytes(b"tracked\n")
        subprocess.run(
            ["git", "add", "-f", tracked_file.relative_to(self.root).as_posix()],
            cwd=self.root,
            check=True,
        )
        tracked = store_private_intake(
            self.root, Config(), "intake-6", b"another exact bytes\n"
        )
        self.assertFalse(tracked.ok)
        self.assertIn("tracked by Git", tracked.reason)

    def shared_inbox_names(self) -> list[str]:
        return sorted(
            path.name for path in (self.root / "knowledge/inbox").iterdir()
        )


class ExistingBehaviorCompatibilityTests(PrivateIntakeCase):
    def test_capture_and_manual_pending_receipt_behavior_is_unchanged(self) -> None:
        receipt = capture(self.root, "Approved summary", [])
        self.assertEqual(receipt.parent, self.root / "knowledge/inbox")
        relative = receipt.relative_to(self.root).as_posix()
        item = next(
            record for record in classify_inbox(self.root, Config()).inputs
            if record.path == relative
        )
        self.assertEqual((item.kind, item.status), ("receipt", "pending"))
        self.assertTrue(item.eligible_for_model)
        self.assertIn(relative, pending_inbox(self.root, Config()))

        manual_path = self.write(
            "knowledge/inbox/capture-77777777-7777-4777-8777-777777777777.md",
            "---\n"
            "id: capture-77777777-7777-4777-8777-777777777777\n"
            "title: Manual\n"
            "type: capture\n"
            "status: pending\n"
            "---\n\n"
            "Alice Johnson is lazy and this manual text stays pending.\n",
        )
        manual_relative = manual_path.relative_to(self.root).as_posix()
        manual = next(
            record for record in classify_inbox(self.root, Config()).inputs
            if record.path == manual_relative
        )
        self.assertEqual(manual.status, "pending")
        self.assertTrue(manual.eligible_for_model)
        self.assertIn(manual_relative, pending_inbox(self.root, Config()))

    def test_private_intake_does_not_alter_shared_inbox_or_capture(self) -> None:
        stored = store_private_intake(
            self.root, Config(), "intake-7", b"private exact bytes\n", suffix=".txt"
        )
        self.assertTrue(stored.ok, stored)
        receipt = capture(self.root, "Approved summary", [])
        self.assertEqual(receipt.parent, self.root / "knowledge/inbox")
        self.assertEqual(pending_inbox(self.root, Config()),
                         [receipt.relative_to(self.root).as_posix()])
        code, out, err = self.cli("lint")
        self.assertEqual(code, 0, out + err)


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

import contextlib
import errno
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

from projectbrain import ingestion
from projectbrain.ingestion import (
    LOCAL_DESTINATION,
    PRIVATE_ARCHIVE_DIR,
    PRIVATE_DIR,
    PRIVATE_STAGING_DIR,
    InboxInput,
    InputApproval,
    StagingResult,
    classify_inbox,
    preflight_archive,
    preflight_private_storage,
    preflight_raw_access,
    raw_input_id,
    stage_raw_input,
)
from projectbrain.repository import Config, capture, initialize

SENTINEL = "RAW-PRIVATE-SENTINEL"


class PrivateStagingCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.root = self.base / "repo"
        self.root.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        self.write(".gitignore", ".projectbrain-private/\n")
        initialize(self.root, Config())

    def write(self, relative: str, text: str, root: Path | None = None) -> Path:
        target = (root or self.root) / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        return target

    def private_dir(self, relative: str) -> Path:
        """Create a private directory chain with private modes."""
        target = self.root / relative
        target.mkdir(parents=True, exist_ok=True)
        for path in (target, *target.parents):
            if path == self.root:
                break
            os.chmod(path, 0o700)
        return target

    def private_file(self, relative: str, data: bytes) -> Path:
        """Create one private file inside a private directory chain."""
        target = self.private_dir(str(Path(relative).parent))
        file_path = target / Path(relative).name
        file_path.write_bytes(data)
        os.chmod(file_path, 0o600)
        return file_path

    def write_bytes(self, relative: str, data: bytes) -> Path:
        target = self.root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        return target

    def git(self, *args: str, check: bool = True) -> str:
        result = subprocess.run(
            ["git", *args], check=False, cwd=self.root, text=True, capture_output=True
        )
        if check and result.returncode != 0:
            raise AssertionError(result.stderr)
        return result.stdout.strip()

    def make_item(self, relative: str, text: str = SENTINEL + " minutes\n") -> tuple[Path, InboxInput]:
        path = self.write(relative, text)
        scan = classify_inbox(self.root, Config())
        item = next(record for record in scan.inputs if record.path == relative)
        self.assertEqual(item.kind, "raw")
        self.assertEqual(item.status, "pending")
        return path, item

    def local_approval(self, item: InboxInput) -> InputApproval:
        assert item.input_id is not None and item.digest is not None
        return InputApproval(item.input_id, item.digest, LOCAL_DESTINATION)

    def staged(self, relative: str = "knowledge/inbox/meeting.txt") -> StagingResult:
        _, item = self.make_item(relative)
        result = stage_raw_input(
            self.root, Config(), item, approvals=[self.local_approval(item)]
        )
        self.assertTrue(result.ok, result)
        return result

    def assert_content_free(self, value: object) -> None:
        text = repr(value)
        self.assertNotIn(SENTINEL, text)
        manifest = getattr(value, "manifest", None)
        if callable(manifest):
            self.assertNotIn(SENTINEL, json.dumps(manifest(), sort_keys=True))


class StoragePreflightTests(PrivateStagingCase):
    def test_storage_preflight_requires_ignore_and_untracked_paths(self) -> None:
        self.write(".gitignore", "unrelated-pattern\n")
        blocked = preflight_private_storage(self.root)
        self.assertFalse(blocked.ok)
        self.assertIn("not ignored", blocked.reason)
        self.assert_content_free(blocked)

        self.write(".gitignore", ".projectbrain-private/\n")
        ok = preflight_private_storage(self.root)
        self.assertTrue(ok.ok, ok)
        self.assertEqual(ok.staging_dir, PRIVATE_STAGING_DIR)
        self.assertEqual(ok.archive_dir, PRIVATE_ARCHIVE_DIR)

        for bad in (
            "../outside",
            "/tmp/outside",
            "docs/private",
            ".projectbrain-private/../escape",
        ):
            result = preflight_private_storage(self.root, staging_dir=bad)
            self.assertFalse(result.ok, bad)
            self.assertIn("not contained", result.reason)

        tracked = self.write(".projectbrain-private/inbox/raw.md", "TRACKED-SENTINEL")
        self.git("add", "-f", ".projectbrain-private/inbox/raw.md")
        tracked_result = preflight_private_storage(self.root)
        self.assertFalse(tracked_result.ok)
        self.assertIn("tracked", tracked_result.reason)
        self.assertIn(
            ".projectbrain-private/inbox/raw.md",
            self.git("ls-files", "--", ".projectbrain-private"),
        )
        self.assertEqual(tracked.read_text(encoding="utf-8"), "TRACKED-SENTINEL")

    def test_the_not_ignored_reason_names_the_exact_rule_and_changes_nothing(
        self,
    ) -> None:
        self.write(".gitignore", "unrelated-pattern\n")
        before = (self.root / ".gitignore").read_text(encoding="utf-8")

        blocked = preflight_private_storage(self.root)
        self.assertFalse(blocked.ok)
        self.assertIn("not ignored by Git", blocked.reason)
        self.assertIn(".projectbrain-private/", blocked.reason)
        self.assert_content_free(blocked)

        _path, item = self.make_item("knowledge/inbox/meeting.txt")
        staged = stage_raw_input(
            self.root, Config(), item, approvals=[self.local_approval(item)]
        )
        self.assertFalse(staged.ok)
        self.assertIn("not ignored by Git", staged.reason)
        self.assertIn(".projectbrain-private/", staged.reason)
        self.assert_content_free(staged)

        # The toolkit never edits an ignore rule on the operator's behalf.
        self.assertEqual(
            (self.root / ".gitignore").read_text(encoding="utf-8"), before
        )
        self.assertFalse((self.root / PRIVATE_STAGING_DIR).exists())

    def test_symlink_private_root_is_blocked_without_following(self) -> None:
        outside = self.base / "outside-private"
        outside.mkdir()
        (outside / "secret.txt").write_text("OUTSIDE-PRIVATE-SENTINEL\n", encoding="utf-8")
        (self.root / PRIVATE_DIR).symlink_to(outside, target_is_directory=True)
        result = preflight_private_storage(self.root)
        self.assertFalse(result.ok)
        self.assertIn("symlink", result.reason)
        self.assertFalse((outside / "staging").exists())
        self.assert_content_free(result)

    def test_git_and_platform_failures_fail_closed(self) -> None:
        with (
            patch("projectbrain.ingestion._secure_io_supported", return_value=False),
            patch(
                "projectbrain.ingestion._git_preflight_run",
                side_effect=AssertionError("must not call git"),
            ),
        ):
            unsupported = preflight_private_storage(self.root)
        self.assertFalse(unsupported.ok)
        self.assertIn("unsupported", unsupported.reason)

        with patch(
            "projectbrain.ingestion.subprocess.run",
            side_effect=subprocess.TimeoutExpired(cmd="git", timeout=1),
        ):
            timed_out = preflight_private_storage(self.root)
        self.assertFalse(timed_out.ok)
        self.assertIn("timed out", timed_out.reason)

        with patch("projectbrain.ingestion.subprocess.run", side_effect=FileNotFoundError()):
            missing = preflight_private_storage(self.root)
        self.assertFalse(missing.ok)
        self.assertIn("not found", missing.reason)


class StagingTests(PrivateStagingCase):
    def test_stage_requires_local_approval_and_verifies_exact_version(self) -> None:
        raw, item = self.make_item("knowledge/inbox/meeting.txt")
        self.assertIsNotNone(item.input_id)
        self.assertIsNotNone(item.digest)
        self.assertIsNotNone(item.size)

        missing = stage_raw_input(self.root, Config(), item)
        self.assertFalse(missing.ok)
        self.assertIn("local processing not approved", missing.reason)
        self.assertFalse((self.root / PRIVATE_DIR).exists())
        self.assert_content_free(missing)

        wrong_id = InputApproval("raw-wrong", item.digest, LOCAL_DESTINATION)
        wrong_digest = InputApproval(item.input_id, "0" * 64, LOCAL_DESTINATION)
        wrong_destination = InputApproval(item.input_id, item.digest, "https://api.invalid")
        for approval in (wrong_id, wrong_digest, wrong_destination):
            blocked = stage_raw_input(
                self.root, Config(), item, approvals=[approval]
            )
            self.assertFalse(blocked.ok, approval)
            self.assertIn("not approved", blocked.reason)

        stale = stage_raw_input(
            self.root, Config(), item, approvals=[self.local_approval(item)],
            expected_digest="1" * 64,
        )
        self.assertFalse(stale.ok)
        self.assertIn("digest changed", stale.reason)

        stream = io.StringIO()
        with contextlib.redirect_stdout(stream), contextlib.redirect_stderr(stream):
            result = stage_raw_input(
                self.root, Config(), item, approvals=[self.local_approval(item)]
            )
        self.assertTrue(result.ok, result)
        self.assertEqual(stream.getvalue(), "")
        self.assertEqual(result.status, "staged")
        self.assertEqual(result.input_id, item.input_id)
        self.assertEqual(result.digest, item.digest)
        self.assertEqual(result.size, item.size)
        self.assertEqual(result.source_path, "knowledge/inbox/meeting.txt")
        self.assertEqual(
            result.staged_path,
            f"{PRIVATE_STAGING_DIR}/{item.input_id}-{item.digest}.txt"
        )
        staged = self.root / result.staged_path
        self.assertTrue(staged.is_file())
        self.assertEqual(staged.read_text(encoding="utf-8"), raw.read_text(encoding="utf-8"))
        self.assertEqual(staged.stat().st_mode & 0o777, 0o600)
        self.assertEqual(raw.read_text(encoding="utf-8"), SENTINEL + " minutes\n")
        self.assert_content_free(result)
        self.assertNotIn(SENTINEL, json.dumps(result.manifest(), sort_keys=True))

        collision = stage_raw_input(
            self.root, Config(), item, approvals=[self.local_approval(item)]
        )
        self.assertTrue(collision.ok, collision)
        self.assertEqual(collision.staged_path, result.staged_path)
        self.assertEqual(staged.read_text(encoding="utf-8"), SENTINEL + " minutes\n")

    def test_stage_blocks_changed_oversized_outside_tracked_and_symlinked_sources(self) -> None:
        raw, item = self.make_item("knowledge/inbox/changed.txt", "first version\n")
        raw.write_text("second version\n", encoding="utf-8")
        changed = stage_raw_input(
            self.root, Config(), item, approvals=[self.local_approval(item)]
        )
        self.assertFalse(changed.ok)
        self.assertIn("digest changed", changed.reason)

        _, big = self.make_item("knowledge/inbox/big.txt", "x" * 64)
        with patch("projectbrain.ingestion.MAX_INPUT_BYTES", 8):
            oversized = stage_raw_input(
                self.root, Config(), big, approvals=[self.local_approval(big)]
            )
        self.assertFalse(oversized.ok)
        self.assertIn("exceeds size limit", oversized.reason)

        outside_inbox = self.write("README.md", SENTINEL + "\n")
        data = outside_inbox.read_bytes()
        manual = InboxInput(
            "README.md", "raw", "pending", raw_input_id("README.md"),
            hashlib.sha256(data).hexdigest(), "", len(data),
        )
        outside = stage_raw_input(
            self.root, Config(), manual, approvals=[self.local_approval(manual)]
        )
        self.assertFalse(outside.ok)
        self.assertIn("outside the configured inbox", outside.reason)

        tracked_path, tracked = self.make_item(
            "knowledge/inbox/tracked.txt", "TRACKED-RAW-SENTINEL\n"
        )
        receipt = capture(self.root, "Tracked receipt", [])
        receipt_before = receipt.read_bytes()
        self.git("add", "knowledge/inbox/tracked.txt", receipt.relative_to(self.root).as_posix())
        blocked = stage_raw_input(
            self.root, Config(), tracked, approvals=[self.local_approval(tracked)]
        )
        self.assertFalse(blocked.ok)
        self.assertIn("input path is tracked", blocked.reason)
        self.assertIn(
            "knowledge/inbox/tracked.txt",
            self.git("ls-files", "--", "knowledge/inbox/tracked.txt"),
        )
        self.assertTrue(tracked_path.exists())
        self.assertEqual(tracked_path.read_text(encoding="utf-8"), "TRACKED-RAW-SENTINEL\n")
        self.assertEqual(receipt.read_bytes(), receipt_before)
        self.assertIn(
            receipt.relative_to(self.root).as_posix(),
            self.git("ls-files", "--", receipt.relative_to(self.root).as_posix()),
        )
        self.assert_content_free(blocked)

        linked_raw, linked = self.make_item("knowledge/inbox/linked.txt", "linked\n")
        outside_file = self.write("outside-secret.txt", "OUTSIDE-LINK-SENTINEL\n")
        linked_raw.unlink()
        linked_raw.symlink_to(outside_file)
        symlinked = stage_raw_input(
            self.root, Config(), linked, approvals=[self.local_approval(linked)]
        )
        self.assertFalse(symlinked.ok)
        self.assertIn("unsafe", symlinked.reason)
        self.assertNotIn(
            f"{PRIVATE_STAGING_DIR}/{linked.input_id}-{linked.digest}.txt",
            self.git("status", "--porcelain"),
        )

    def test_permission_denial_and_partial_write_cleanup_allow_retry(self) -> None:
        _, item = self.make_item("knowledge/inbox/retry.txt", SENTINEL + " retry\n")
        approval = self.local_approval(item)
        staged_rel = f"{PRIVATE_STAGING_DIR}/{item.input_id}-{item.digest}.txt"
        real_open = os.open

        def denied(name: object, flags: int, mode: int = 0o777, *, dir_fd: int | None = None):
            if name == f"{item.input_id}-{item.digest}.txt" and dir_fd is not None:
                raise PermissionError(errno.EACCES, "denied")
            kwargs = {"dir_fd": dir_fd} if dir_fd is not None else {}
            if flags & os.O_CREAT:
                return real_open(name, flags, mode, **kwargs)
            return real_open(name, flags, **kwargs)

        with (
            patch("projectbrain.ingestion._secure_io_supported", return_value=True),
            patch("projectbrain.ingestion.os.open", side_effect=denied),
        ):
            denied_result = stage_raw_input(
                self.root, Config(), item, approvals=[approval]
            )
        self.assertFalse(denied_result.ok)
        self.assertIn("inaccessible", denied_result.reason)
        self.assertFalse((self.root / staged_rel).exists())

        real_write = os.write
        calls = {"count": 0}

        def partial_write(fd: int, data: object) -> int:
            calls["count"] += 1
            if calls["count"] == 1:
                return real_write(fd, bytes(data)[:4])
            raise OSError(errno.EIO, "injected write failure")

        stream = io.StringIO()
        with (
            patch("projectbrain.ingestion.os.write", side_effect=partial_write),
            contextlib.redirect_stdout(stream),
            contextlib.redirect_stderr(stream),
        ):
            failed = stage_raw_input(
                self.root, Config(), item, approvals=[approval]
            )
        self.assertFalse(failed.ok)
        self.assertIn("staging write failed", failed.reason)
        self.assertEqual(stream.getvalue(), "")
        self.assertFalse((self.root / staged_rel).exists())
        self.assertEqual(
            (self.root / "knowledge/inbox/retry.txt").read_text(encoding="utf-8"),
            SENTINEL + " retry\n",
        )
        self.assert_content_free(failed)

        retried = stage_raw_input(self.root, Config(), item, approvals=[approval])
        self.assertTrue(retried.ok, retried)
        self.assertEqual(
            (self.root / staged_rel).read_text(encoding="utf-8"),
            SENTINEL + " retry\n",
        )

    def test_staging_directory_swap_race_blocks_before_writing(self) -> None:
        _, item = self.make_item("knowledge/inbox/race.txt", SENTINEL + " race\n")
        approval = self.local_approval(item)
        outside = self.base / "outside-race"
        outside.mkdir()
        (outside / "kept.txt").write_text("OUTSIDE-RACE-SENTINEL\n", encoding="utf-8")
        staging_parts = tuple(PRIVATE_STAGING_DIR.split("/"))
        real_walk = ingestion._walk_chain
        swapped = {"done": False}

        def swap_after_open(root: Path, parts: tuple[str, ...], *, create: bool = False):
            fd, identities, error = real_walk(root, parts, create=create)
            if create and parts == staging_parts and not swapped["done"]:
                swapped["done"] = True
                staging = self.root / PRIVATE_STAGING_DIR
                renamed = self.root / (PRIVATE_STAGING_DIR + "-real")
                staging.rename(renamed)
                staging.symlink_to(outside, target_is_directory=True)
            return fd, identities, error

        with patch("projectbrain.ingestion._walk_chain", side_effect=swap_after_open):
            blocked = stage_raw_input(
                self.root, Config(), item, approvals=[approval]
            )
        self.assertTrue(swapped["done"])
        self.assertFalse(blocked.ok)
        self.assertIn("symlink", blocked.reason)
        self.assertEqual(list(outside.iterdir()), [outside / "kept.txt"])
        self.assertEqual(
            (self.root / "knowledge/inbox/race.txt").read_text(encoding="utf-8"),
            SENTINEL + " race\n",
        )
        renamed = self.root / (PRIVATE_STAGING_DIR + "-real")
        self.assertFalse((renamed / f"{item.input_id}-{item.digest}.txt").exists())


class StagingRetryTests(PrivateStagingCase):
    def test_retry_reuses_the_exact_staged_copy_without_rewriting_it(self) -> None:
        _, item = self.make_item("knowledge/inbox/retry.txt", SENTINEL + " retry\n")
        approval = self.local_approval(item)
        first = stage_raw_input(self.root, Config(), item, approvals=[approval])
        self.assertTrue(first.ok, first)
        assert first.staged_path is not None
        staged = self.root / first.staged_path
        before = staged.stat()
        before_bytes = staged.read_bytes()

        second = stage_raw_input(self.root, Config(), item, approvals=[approval])
        self.assertTrue(second.ok, second)
        self.assertEqual(second.staged_path, first.staged_path)
        self.assertEqual(second.digest, item.digest)
        self.assertEqual(second.size, item.size)
        self.assertEqual(second.source_path, first.source_path)

        after = staged.stat()
        self.assertEqual(after.st_ino, before.st_ino)
        self.assertEqual(after.st_mtime_ns, before.st_mtime_ns)
        self.assertEqual(after.st_mode & 0o777, 0o600)
        self.assertEqual(staged.read_bytes(), before_bytes)
        self.assertEqual(
            (self.root / "knowledge/inbox/retry.txt").read_text(encoding="utf-8"),
            SENTINEL + " retry\n",
        )
        staging_dir = self.root / PRIVATE_STAGING_DIR
        self.assertEqual(
            sorted(entry.name for entry in staging_dir.iterdir()),
            [Path(first.staged_path).name],
        )
        self.assert_content_free(second)

    def test_retry_refuses_a_tampered_staged_copy_and_never_overwrites_it(self) -> None:
        _, item = self.make_item(
            "knowledge/inbox/tampered.txt", SENTINEL + " original\n"
        )
        approval = self.local_approval(item)
        first = stage_raw_input(self.root, Config(), item, approvals=[approval])
        self.assertTrue(first.ok, first)
        assert first.staged_path is not None
        staged = self.root / first.staged_path
        staged.write_text("TAMPERED-STAGING\n", encoding="utf-8")
        tampered_inode = staged.stat().st_ino

        blocked = stage_raw_input(self.root, Config(), item, approvals=[approval])
        self.assertFalse(blocked.ok)
        self.assertIn("different version", blocked.reason)
        self.assertEqual(staged.read_text(encoding="utf-8"), "TAMPERED-STAGING\n")
        self.assertEqual(staged.stat().st_ino, tampered_inode)
        self.assertEqual(
            (self.root / "knowledge/inbox/tampered.txt").read_text(encoding="utf-8"),
            SENTINEL + " original\n",
        )
        self.assert_content_free(blocked)

    def test_retry_refuses_symlinked_and_non_regular_staged_copies(self) -> None:
        _, item = self.make_item("knowledge/inbox/linked.txt", SENTINEL + " linked\n")
        approval = self.local_approval(item)
        first = stage_raw_input(self.root, Config(), item, approvals=[approval])
        self.assertTrue(first.ok, first)
        assert first.staged_path is not None
        staged = self.root / first.staged_path
        outside = self.base / "outside-staged"
        outside.mkdir()
        secret = outside / "secret.txt"
        secret.write_text("OUTSIDE-STAGED-SENTINEL\n", encoding="utf-8")
        staged.unlink()
        staged.symlink_to(secret)

        linked = stage_raw_input(self.root, Config(), item, approvals=[approval])
        self.assertFalse(linked.ok)
        self.assertIn("symlink", linked.reason)
        self.assertEqual(
            secret.read_text(encoding="utf-8"), "OUTSIDE-STAGED-SENTINEL\n"
        )
        self.assertTrue(staged.is_symlink())
        self.assert_content_free(linked)

        staged.unlink()
        staged.mkdir()
        directory = stage_raw_input(self.root, Config(), item, approvals=[approval])
        self.assertFalse(directory.ok)
        self.assertIn("regular file", directory.reason)
        self.assertTrue(staged.is_dir())
        self.assert_content_free(directory)

    def test_retry_refuses_a_copy_whose_mode_widens_during_the_read(self) -> None:
        _, item = self.make_item(
            "knowledge/inbox/widened.txt", SENTINEL + " widened\n"
        )
        approval = self.local_approval(item)
        first = stage_raw_input(self.root, Config(), item, approvals=[approval])
        self.assertTrue(first.ok, first)
        assert first.staged_path is not None
        staged = self.root / first.staged_path
        staged_name = staged.name
        inode = staged.stat().st_ino
        content = staged.read_bytes()
        real_read = ingestion._read_entry_bytes

        def widen_after_read(
            parent_fd: int, name: str, max_bytes: int
        ) -> tuple[bytes | None, str]:
            data, error = real_read(parent_fd, name, max_bytes)
            if name == staged_name:
                os.chmod(staged, 0o644)
            return data, error

        with patch(
            "projectbrain.ingestion._read_entry_bytes",
            side_effect=widen_after_read,
        ):
            blocked = stage_raw_input(
                self.root, Config(), item, approvals=[approval]
            )
        self.assertFalse(blocked.ok)
        self.assertIn("not private", blocked.reason)
        # The copy is left as it is: the CLI never repairs or overwrites it.
        self.assertEqual(stat.S_IMODE(staged.stat().st_mode), 0o644)
        self.assertEqual(staged.stat().st_ino, inode)
        self.assertEqual(staged.read_bytes(), content)
        self.assert_content_free(blocked)

    def test_retry_refuses_a_swapped_private_path(self) -> None:
        _, item = self.make_item("knowledge/inbox/raced.txt", SENTINEL + " race\n")
        approval = self.local_approval(item)
        first = stage_raw_input(self.root, Config(), item, approvals=[approval])
        self.assertTrue(first.ok, first)
        outside = self.base / "outside-raced"
        outside.mkdir()
        (outside / "kept.txt").write_text("OUTSIDE-RACED-SENTINEL\n", encoding="utf-8")
        real_verify = ingestion._verify_chain_identities
        calls = {"count": 0}

        def swap_on_second(
            root: Path,
            parts: tuple[str, ...],
            expected: tuple[tuple[int, int], ...],
        ) -> tuple[bool, str]:
            calls["count"] += 1
            if calls["count"] == 2:
                staging = self.root / PRIVATE_STAGING_DIR
                renamed = self.root / (PRIVATE_STAGING_DIR + "-real")
                staging.rename(renamed)
                staging.symlink_to(outside, target_is_directory=True)
            return real_verify(root, parts, expected)

        with patch(
            "projectbrain.ingestion._verify_chain_identities",
            side_effect=swap_on_second,
        ):
            blocked = stage_raw_input(
                self.root, Config(), item, approvals=[approval]
            )
        self.assertEqual(calls["count"], 2)
        self.assertFalse(blocked.ok)
        self.assertIn("symlink", blocked.reason)
        self.assertEqual(
            sorted(entry.name for entry in outside.iterdir()), ["kept.txt"]
        )
        self.assert_content_free(blocked)


class LegacyStagingTests(PrivateStagingCase):
    """A pre-versioning private copy is reused as strictly as a canonical one."""

    def staging_dir(self) -> Path:
        return self.private_dir(PRIVATE_STAGING_DIR)

    def legacy_copy(
        self, item: InboxInput, data: bytes, mode: int = 0o600
    ) -> Path:
        assert item.input_id is not None
        target = self.staging_dir() / f"{item.input_id}.txt"
        target.write_bytes(data)
        os.chmod(target, mode)
        return target

    def canonical_copy(
        self, item: InboxInput, data: bytes, mode: int = 0o600
    ) -> Path:
        assert item.input_id is not None and item.digest is not None
        target = self.staging_dir() / f"{item.input_id}-{item.digest}.txt"
        target.write_bytes(data)
        os.chmod(target, mode)
        return target

    def test_canonical_copy_is_preferred_over_a_legacy_copy(self) -> None:
        path, item = self.make_item(
            "knowledge/inbox/both.txt", SENTINEL + " both\n"
        )
        approval = self.local_approval(item)
        content = path.read_bytes()
        legacy = self.legacy_copy(item, content)
        canonical = self.canonical_copy(item, content)
        legacy_inode = legacy.stat().st_ino
        canonical_inode = canonical.stat().st_ino

        result = stage_raw_input(self.root, Config(), item, approvals=[approval])
        self.assertTrue(result.ok, result)
        assert result.staged_path is not None
        self.assertEqual(
            result.staged_path,
            f"{PRIVATE_STAGING_DIR}/{item.input_id}-{item.digest}.txt",
        )
        self.assertEqual(legacy.stat().st_ino, legacy_inode)
        self.assertEqual(canonical.stat().st_ino, canonical_inode)
        self.assertEqual(legacy.read_bytes(), content)
        self.assertEqual(canonical.read_bytes(), content)
        self.assertEqual(
            sorted(entry.name for entry in self.staging_dir().iterdir()),
            sorted([legacy.name, canonical.name]),
        )
        self.assert_content_free(result)

    def test_legacy_copy_is_reused_only_when_it_holds_the_exact_version(self) -> None:
        path, item = self.make_item(
            "knowledge/inbox/legacy.txt", SENTINEL + " legacy\n"
        )
        approval = self.local_approval(item)
        content = path.read_bytes()
        legacy = self.legacy_copy(item, content)
        legacy_inode = legacy.stat().st_ino

        reused = stage_raw_input(self.root, Config(), item, approvals=[approval])
        self.assertTrue(reused.ok, reused)
        self.assertEqual(
            reused.staged_path, f"{PRIVATE_STAGING_DIR}/{item.input_id}.txt"
        )
        self.assertEqual(legacy.stat().st_ino, legacy_inode)
        self.assertEqual(legacy.read_bytes(), content)
        self.assertEqual(
            sorted(entry.name for entry in self.staging_dir().iterdir()),
            [legacy.name],
        )

    def test_stale_legacy_copy_does_not_block_a_new_version(self) -> None:
        path, item = self.make_item(
            "knowledge/inbox/stale.txt", SENTINEL + " current\n"
        )
        approval = self.local_approval(item)
        legacy = self.legacy_copy(item, b"OLDER VERSION\n")
        legacy_inode = legacy.stat().st_ino

        result = stage_raw_input(self.root, Config(), item, approvals=[approval])
        self.assertTrue(result.ok, result)
        assert result.staged_path is not None
        self.assertEqual(
            result.staged_path,
            f"{PRIVATE_STAGING_DIR}/{item.input_id}-{item.digest}.txt",
        )
        self.assertEqual(legacy.stat().st_ino, legacy_inode)
        self.assertEqual(legacy.read_bytes(), b"OLDER VERSION\n")
        canonical = self.root / result.staged_path
        self.assertEqual(canonical.read_bytes(), path.read_bytes())
        self.assertEqual(stat.S_IMODE(canonical.stat().st_mode), 0o600)

    def test_legacy_copy_holding_an_older_prefix_version_is_not_misclassified(
        self,
    ) -> None:
        path, item = self.make_item(
            "knowledge/inbox/appended.txt", SENTINEL + " first\n"
        )
        approval = self.local_approval(item)
        older = SENTINEL.encode("utf-8")
        legacy = self.legacy_copy(item, older)
        legacy_inode = legacy.stat().st_ino

        result = stage_raw_input(self.root, Config(), item, approvals=[approval])
        self.assertTrue(result.ok, result)
        assert result.staged_path is not None
        self.assertEqual(
            result.staged_path,
            f"{PRIVATE_STAGING_DIR}/{item.input_id}-{item.digest}.txt",
        )
        self.assertEqual(legacy.stat().st_ino, legacy_inode)
        self.assertEqual(legacy.read_bytes(), older)
        self.assertEqual(
            (self.root / result.staged_path).read_bytes(), path.read_bytes()
        )

    def test_permissive_copies_are_refused_and_never_chmod_ed(self) -> None:
        path, item = self.make_item(
            "knowledge/inbox/permissive.txt", SENTINEL + " open\n"
        )
        approval = self.local_approval(item)
        content = path.read_bytes()
        legacy = self.legacy_copy(item, content, mode=0o644)

        blocked = stage_raw_input(self.root, Config(), item, approvals=[approval])
        self.assertFalse(blocked.ok)
        self.assertIn("not private", blocked.reason)
        self.assertEqual(stat.S_IMODE(legacy.stat().st_mode), 0o644)
        self.assertEqual(legacy.read_bytes(), content)
        self.assert_content_free(blocked)

        legacy.unlink()
        canonical = self.canonical_copy(item, content, mode=0o640)
        blocked_canonical = stage_raw_input(
            self.root, Config(), item, approvals=[approval]
        )
        self.assertFalse(blocked_canonical.ok)
        self.assertIn("not private", blocked_canonical.reason)
        self.assertEqual(stat.S_IMODE(canonical.stat().st_mode), 0o640)
        self.assertEqual(canonical.read_bytes(), content)

    def test_interrupted_partial_copy_is_reported_and_never_deleted(self) -> None:
        path, item = self.make_item(
            "knowledge/inbox/partial.txt", SENTINEL + " partial\n"
        )
        approval = self.local_approval(item)
        content = path.read_bytes()
        partial = content[: len(content) // 2]
        canonical = self.canonical_copy(item, partial)
        inode = canonical.stat().st_ino

        blocked = stage_raw_input(self.root, Config(), item, approvals=[approval])
        self.assertFalse(blocked.ok)
        self.assertIn("interrupted partial copy", blocked.reason)
        self.assertEqual(canonical.stat().st_ino, inode)
        self.assertEqual(canonical.read_bytes(), partial)
        self.assertEqual(path.read_bytes(), content)
        self.assert_content_free(blocked)

        canonical.unlink()
        legacy = self.legacy_copy(item, partial)
        legacy_inode = legacy.stat().st_ino
        # A legacy name does not pin a version, so a prefix cannot be told
        # apart from an older version. The copy is not reused and stays.
        legacy_result = stage_raw_input(
            self.root, Config(), item, approvals=[approval]
        )
        self.assertTrue(legacy_result.ok, legacy_result)
        assert legacy_result.staged_path is not None
        self.assertEqual(
            legacy_result.staged_path,
            f"{PRIVATE_STAGING_DIR}/{item.input_id}-{item.digest}.txt",
        )
        self.assertEqual(legacy.stat().st_ino, legacy_inode)
        self.assertEqual(legacy.read_bytes(), partial)
        self.assertEqual(
            (self.root / legacy_result.staged_path).read_bytes(), content
        )

    def test_retry_checks_the_git_state_again(self) -> None:
        _, item = self.make_item(
            "knowledge/inbox/tracked-retry.txt", SENTINEL + " git\n"
        )
        approval = self.local_approval(item)
        first = stage_raw_input(self.root, Config(), item, approvals=[approval])
        self.assertTrue(first.ok, first)
        assert first.staged_path is not None
        staged = self.root / first.staged_path
        inode = staged.stat().st_ino
        real_tracked = ingestion._git_tracked
        calls = {"staged": 0}

        def tracked_staged(worktree: Path, relative: str) -> bool:
            # The first check of the staged path is the guard before the copy
            # is written or reused. Only the second one, the recheck that
            # runs on a reuse, reports the path as tracked.
            if relative == first.staged_path:
                calls["staged"] += 1
                if calls["staged"] > 1:
                    return True
            return real_tracked(worktree, relative)

        with patch(
            "projectbrain.ingestion._git_tracked", side_effect=tracked_staged
        ):
            blocked = stage_raw_input(
                self.root, Config(), item, approvals=[approval]
            )
        self.assertFalse(blocked.ok)
        self.assertIn("tracked", blocked.reason)
        self.assertEqual(calls["staged"], 2)
        self.assertTrue(staged.is_file())
        self.assertEqual(staged.stat().st_ino, inode)
        self.assert_content_free(blocked)

    def test_legacy_reuse_detects_a_swapped_private_path(self) -> None:
        path, item = self.make_item(
            "knowledge/inbox/legacy-race.txt", SENTINEL + " race\n"
        )
        approval = self.local_approval(item)
        content = path.read_bytes()
        self.legacy_copy(item, content)
        outside = self.base / "outside-legacy"
        outside.mkdir()
        (outside / "kept.txt").write_text(
            "OUTSIDE-LEGACY-SENTINEL\n", encoding="utf-8"
        )
        real_verify = ingestion._verify_chain_identities
        calls = {"count": 0}

        def swap_on_second(
            root: Path,
            parts: tuple[str, ...],
            expected: tuple[tuple[int, int], ...],
        ) -> tuple[bool, str]:
            calls["count"] += 1
            if calls["count"] == 2:
                staging = self.root / PRIVATE_STAGING_DIR
                renamed = self.root / (PRIVATE_STAGING_DIR + "-real")
                staging.rename(renamed)
                staging.symlink_to(outside, target_is_directory=True)
            return real_verify(root, parts, expected)

        with patch(
            "projectbrain.ingestion._verify_chain_identities",
            side_effect=swap_on_second,
        ):
            blocked = stage_raw_input(
                self.root, Config(), item, approvals=[approval]
            )
        self.assertEqual(calls["count"], 2)
        self.assertFalse(blocked.ok)
        self.assertIn("symlink", blocked.reason)
        self.assertEqual(
            sorted(entry.name for entry in outside.iterdir()), ["kept.txt"]
        )
        self.assertEqual(path.read_bytes(), content)
        self.assert_content_free(blocked)


class ArchivePreflightTests(PrivateStagingCase):
    def test_archive_preflight_default_collision_containment_delete_and_bounds(self) -> None:
        result = self.staged()
        self.assertTrue(result.input_id is not None)
        preflight = preflight_archive(self.root, result)
        self.assertTrue(preflight.ok, preflight)
        self.assertEqual(preflight.action, "archive")
        expected = f"{PRIVATE_ARCHIVE_DIR}/{result.input_id}-{result.digest}.txt"
        self.assertEqual(preflight.archive_path, expected)
        self.assertFalse((self.root / expected).exists())
        self.assertTrue((self.root / result.staged_path).exists())
        self.assert_content_free(preflight)
        self.assertNotIn(SENTINEL, json.dumps(preflight.manifest(), sort_keys=True))

        collision = self.write(expected, "EXISTING-ARCHIVE-SENTINEL\n")
        collided = preflight_archive(self.root, result)
        self.assertFalse(collided.ok)
        self.assertIn("already exists", collided.reason)
        self.assertEqual(collision.read_text(encoding="utf-8"), "EXISTING-ARCHIVE-SENTINEL\n")
        self.assertTrue((self.root / result.staged_path).exists())
        collision.unlink()

        for outside in (
            "../escape.txt",
            "/tmp/escape.txt",
            "docs/archive.txt",
            ".projectbrain-private/../escape.txt",
        ):
            blocked = preflight_archive(self.root, result, archive_path=outside)
            self.assertFalse(blocked.ok, outside)
            self.assertIn("outside the private root", blocked.reason)
        self.assertFalse((self.base / "escape.txt").exists())
        self.assertFalse((self.root / "docs/archive.txt").exists())

        delete = preflight_archive(self.root, result, delete_opt_in=True)
        self.assertFalse(delete.ok)
        self.assertIn("deletion is not supported", delete.reason)
        self.assertTrue((self.root / result.staged_path).exists())
        self.assertTrue((self.root / result.source_path).exists())
        self.assertFalse((self.root / expected).exists())

        with patch("projectbrain.ingestion.MAX_INPUT_BYTES", 4):
            bounded = preflight_archive(self.root, result)
        self.assertFalse(bounded.ok)
        self.assertIn("exceeds size limit", bounded.reason)

    def test_archive_preflight_blocks_changed_staged_tamper_and_ignore_changes(self) -> None:
        result = self.staged("knowledge/inbox/archive.txt")
        staged = self.root / result.staged_path
        staged.write_text("TAMPERED-ARCHIVE-SOURCE\n", encoding="utf-8")
        changed = preflight_archive(self.root, result)
        self.assertFalse(changed.ok)
        self.assertIn("digest changed", changed.reason)
        self.assertFalse((self.root / PRIVATE_ARCHIVE_DIR).exists())
        self.assert_content_free(changed)

        result2 = self.staged("knowledge/inbox/archive-two.txt")
        self.write(".gitignore", "unrelated-pattern\n")
        not_ignored = preflight_archive(self.root, result2)
        self.assertFalse(not_ignored.ok)
        self.assertIn("not ignored", not_ignored.reason)
        self.assertFalse((self.root / PRIVATE_ARCHIVE_DIR).exists())

        forged = StagingResult(
            "staged", "../bad", result2.digest, result2.size,
            result2.source_path, "docs/private/file.txt",
        )
        self.assertFalse(preflight_archive(self.root, forged).ok)
        self.assertFalse(preflight_archive(self.root, result2, archive_path="docs/x.txt").ok)

        not_staged = StagingResult(
            "blocked", result2.input_id, result2.digest, result2.size,
            result2.source_path, None, "blocked",
        )
        self.assertFalse(preflight_archive(self.root, not_staged).ok)

    def test_archive_preflight_blocks_staged_symlink_and_archive_dir_swap(self) -> None:
        result = self.staged()
        outside = self.base / "outside-archive"
        outside.mkdir()
        secret = outside / "secret.txt"
        secret.write_text("OUTSIDE-ARCHIVE-SENTINEL\n", encoding="utf-8")
        staged_path = self.root / result.staged_path
        staged_path.unlink()
        staged_path.symlink_to(secret)
        linked = preflight_archive(self.root, result)
        self.assertFalse(linked.ok)
        self.assertIn("missing or unsafe", linked.reason)
        self.assertNotIn("OUTSIDE-ARCHIVE-SENTINEL", repr(linked))
        self.assert_content_free(linked)
        self.assertFalse((self.root / PRIVATE_ARCHIVE_DIR).exists())

        result2 = self.staged("knowledge/inbox/second.txt")
        archive_dir = self.root / PRIVATE_ARCHIVE_DIR
        target_rel = f"{PRIVATE_ARCHIVE_DIR}/{result2.input_id}-{result2.digest}.txt"
        real_ignored = ingestion._git_ignored
        swapped = {"done": False}

        def swap_during_git(worktree: Path, relative: str) -> bool:
            result = real_ignored(worktree, relative)
            if relative == target_rel and not swapped["done"]:
                swapped["done"] = True
                archive_dir.mkdir(parents=True)
                archive_dir.rename(archive_dir.with_name("archive-real"))
                archive_dir.symlink_to(outside, target_is_directory=True)
            return result

        with patch("projectbrain.ingestion._git_ignored", side_effect=swap_during_git):
            raced = preflight_archive(self.root, result2)
        self.assertTrue(swapped["done"])
        self.assertFalse(raced.ok)
        self.assertIn("symlink", raced.reason)
        self.assertEqual(list(outside.iterdir()), [secret])
        self.assertTrue((self.root / result2.staged_path).exists())
        self.assert_content_free(raced)

    def test_archive_preflight_refuses_a_widened_staged_copy(self) -> None:
        result = self.staged("knowledge/inbox/widened-archive.txt")
        staged_path = self.root / result.staged_path
        content = staged_path.read_bytes()
        os.chmod(staged_path, 0o644)
        inode = staged_path.stat().st_ino

        preflight = preflight_archive(self.root, result)
        self.assertFalse(preflight.ok)
        self.assertIn("not private", preflight.reason)
        self.assertFalse((self.root / PRIVATE_ARCHIVE_DIR).exists())
        # The untrusted copy is never repaired, overwritten or removed.
        self.assertEqual(stat.S_IMODE(staged_path.stat().st_mode), 0o644)
        self.assertEqual(staged_path.stat().st_ino, inode)
        self.assertEqual(staged_path.read_bytes(), content)
        self.assertTrue((self.root / result.source_path).exists())
        self.assert_content_free(preflight)

    def test_archive_preflight_refuses_a_copy_widened_during_the_read(self) -> None:
        result = self.staged("knowledge/inbox/widened-read.txt")
        staged_path = self.root / result.staged_path
        content = staged_path.read_bytes()
        identity = (staged_path.stat().st_dev, staged_path.stat().st_ino)
        real_read_fd = ingestion._read_fd

        def widen_after_read(fd: int, max_bytes: int) -> bytes:
            data = real_read_fd(fd, max_bytes)
            info = os.fstat(fd)
            if (info.st_dev, info.st_ino) == identity:
                os.chmod(staged_path, 0o644)
            return data

        with patch(
            "projectbrain.ingestion._read_fd", side_effect=widen_after_read
        ):
            preflight = preflight_archive(self.root, result)
        self.assertFalse(preflight.ok)
        self.assertIn("not private", preflight.reason)
        self.assertFalse((self.root / PRIVATE_ARCHIVE_DIR).exists())
        self.assertEqual(stat.S_IMODE(staged_path.stat().st_mode), 0o644)
        self.assertEqual(staged_path.read_bytes(), content)
        self.assertTrue((self.root / result.source_path).exists())
        self.assert_content_free(preflight)

    def test_archive_preflight_refuses_a_copy_swapped_during_the_read(self) -> None:
        result = self.staged("knowledge/inbox/swapped-read.txt")
        staged_path = self.root / result.staged_path
        content = staged_path.read_bytes()
        identity = (staged_path.stat().st_dev, staged_path.stat().st_ino)
        real_read_fd = ingestion._read_fd

        def replace_after_read(fd: int, max_bytes: int) -> bytes:
            data = real_read_fd(fd, max_bytes)
            info = os.fstat(fd)
            if (info.st_dev, info.st_ino) == identity:
                replacement = staged_path.with_name(staged_path.name + ".swap")
                replacement.write_bytes(content)
                os.chmod(replacement, 0o600)
                os.replace(replacement, staged_path)
            return data

        with patch(
            "projectbrain.ingestion._read_fd", side_effect=replace_after_read
        ):
            preflight = preflight_archive(self.root, result)
        self.assertFalse(preflight.ok)
        self.assertIn("changed", preflight.reason)
        self.assertFalse((self.root / PRIVATE_ARCHIVE_DIR).exists())
        self.assertEqual(staged_path.read_bytes(), content)
        self.assertTrue((self.root / result.source_path).exists())
        self.assert_content_free(preflight)


class PrivateDirectoryModeTests(PrivateStagingCase):
    """An existing private directory is used only when it is private."""

    def test_staging_refuses_a_group_readable_staging_directory(self) -> None:
        _, item = self.make_item("knowledge/inbox/mode.txt", SENTINEL + " mode\n")
        staging = self.private_dir(PRIVATE_STAGING_DIR)
        os.chmod(staging, 0o755)

        blocked = stage_raw_input(
            self.root, Config(), item, approvals=[self.local_approval(item)]
        )
        self.assertFalse(blocked.ok)
        self.assertIn("not private", blocked.reason)
        # The mode of an existing private directory is never changed.
        self.assertEqual(stat.S_IMODE(staging.stat().st_mode), 0o755)
        self.assertEqual(list(staging.iterdir()), [])
        self.assertEqual(
            (self.root / "knowledge/inbox/mode.txt").read_text(encoding="utf-8"),
            SENTINEL + " mode\n",
        )
        self.assert_content_free(blocked)

    def test_staging_refuses_a_group_readable_private_root(self) -> None:
        _, item = self.make_item("knowledge/inbox/root.txt", SENTINEL + " root\n")
        private_root = self.root / PRIVATE_DIR
        private_root.mkdir(exist_ok=True)
        os.chmod(private_root, 0o755)

        blocked = stage_raw_input(
            self.root, Config(), item, approvals=[self.local_approval(item)]
        )
        self.assertFalse(blocked.ok)
        self.assertIn("not private", blocked.reason)
        self.assertEqual(stat.S_IMODE(private_root.stat().st_mode), 0o755)
        self.assertFalse((private_root / "inbox").exists())
        self.assert_content_free(blocked)


class ConsentTests(PrivateStagingCase):
    def test_endpoint_and_local_approvals_are_per_input_and_destination(self) -> None:
        _, item = self.make_item("knowledge/inbox/consent.txt")
        self.assertIsNotNone(item.input_id)
        self.assertIsNotNone(item.digest)

        for destination in (None, "", "   ", "bad\x1bendpoint", "x" * 600):
            unknown = preflight_raw_access(item, destination=destination)
            self.assertFalse(unknown.approved, destination)
            self.assertEqual(unknown.reason, "destination unknown")
            self.assert_content_free(unknown)

        remote = "https://approved.invalid/local-model"
        missing = preflight_raw_access(item, destination=remote)
        self.assertFalse(missing.approved)
        self.assertEqual(missing.reason, "destination not approved")

        wrong = [
            InputApproval("raw-other", item.digest, remote),
            InputApproval(item.input_id, "0" * 64, remote),
            InputApproval(item.input_id, item.digest, "https://other.invalid"),
        ]
        for approval in wrong:
            decision = preflight_raw_access(
                item, destination=remote, approvals=[approval]
            )
            self.assertFalse(decision.approved, approval)
            self.assertEqual(decision.reason, "destination not approved")

        approved = preflight_raw_access(
            item,
            destination=remote,
            approvals=[InputApproval(item.input_id, item.digest, remote)],
        )
        self.assertTrue(approved.approved)
        self.assertEqual(approved.destination, remote)
        self.assert_content_free(approved)

        local_missing = preflight_raw_access(item, destination=LOCAL_DESTINATION)
        self.assertFalse(local_missing.approved)
        self.assertEqual(local_missing.reason, "local processing not approved")
        local_ok = preflight_raw_access(
            item,
            destination=LOCAL_DESTINATION,
            approvals=[self.local_approval(item)],
        )
        self.assertTrue(local_ok.approved)

        stale = preflight_raw_access(
            item,
            destination=remote,
            approvals=[InputApproval(item.input_id, item.digest, remote)],
            expected_digest="2" * 64,
        )
        self.assertFalse(stale.approved)
        self.assertEqual(stale.reason, "input digest changed since selection")

        blocked_item = InboxInput("knowledge/inbox/x.txt", "raw", "blocked", None, None)
        blocked = preflight_raw_access(blocked_item, destination=remote)
        self.assertFalse(blocked.approved)
        self.assertEqual(blocked.reason, "input is blocked")
        no_digest = InboxInput("knowledge/inbox/x.txt", "raw", "pending", "raw-id", None)
        unavailable = preflight_raw_access(no_digest, destination=remote)
        self.assertFalse(unavailable.approved)
        self.assertEqual(unavailable.reason, "input identity is unavailable")


if __name__ == "__main__":
    unittest.main()

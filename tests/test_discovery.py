from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from dataclasses import asdict
from pathlib import Path
from unittest.mock import patch

from projectbrain import discovery
from projectbrain.discovery import (
    BLOCKED_ALIAS_REASON,
    MAX_FILE_BYTES,
    artifact_category,
    discover_candidates,
    discover_eligible_files,
)
from projectbrain.errors import ProjectBrainError

GIT_IDENTITY = ("-c", "user.name=Test", "-c", "user.email=test@example.invalid")


class DiscoveryCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.root = self.fresh_repo("repo")

    def fresh_repo(self, name: str) -> Path:
        repo = self.base / name
        repo.mkdir(parents=True)
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        return repo

    def write(self, path: str, text: str = "content", root: Path | None = None) -> Path:
        target = (root or self.root) / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        return target

    def git(self, *args: str, root: Path | None = None) -> str:
        result = subprocess.run(["git", *args], cwd=root or self.root,
                                text=True, capture_output=True, check=True)
        return result.stdout.strip()

    def commit(self) -> None:
        self.git(*GIT_IDENTITY, "commit", "-qm", "fixture")

    def scan(self, root: Path | None = None,
             knowledge_path: str | None = None) -> discovery.DiscoveryMap:
        return discover_candidates(root or self.root, knowledge_path)

    def classes(self, result: discovery.DiscoveryMap, path: str) -> tuple[str, ...]:
        for candidate in result.candidates:
            if candidate.path == path:
                return candidate.classes
        return ()

    def candidate(self, result: discovery.DiscoveryMap, path: str) -> discovery.Candidate:
        for candidate in result.candidates:
            if candidate.path == path:
                return candidate
        self.fail(f"no candidate for {path}")

    def folder(self, result: discovery.DiscoveryMap, path: str) -> discovery.FolderScan:
        for scan in result.folders:
            if scan.path == path:
                return scan
        self.fail(f"no folder scan for {path}")

    def require_permissions(self) -> None:
        if os.geteuid() == 0:
            self.skipTest("permission denials are not enforced for root")

    def deny(self, path: Path) -> None:
        path.chmod(0)
        restore = 0o755 if path.is_dir() else 0o644
        self.addCleanup(path.chmod, restore)


class CandidateTests(DiscoveryCase):
    def test_root_documents_and_conventions_are_candidates(self) -> None:
        self.write("README.md")
        self.write("AGENTS.md")
        self.write("CLAUDE.md")
        self.write("PLAN.md")
        self.write("TASKS.md")
        self.write("adr-001-storage.md")
        self.write("notes/readme.md")
        self.write("notes/code.py")
        self.write("docs/architecture.md")
        self.write("docs/example.py")
        self.write("openspec/specs/auth/spec.md")
        result = self.scan()
        categories = {c.path: c.category for c in result.candidates}
        self.assertEqual(categories["README.md"], "readme")
        self.assertEqual(categories["AGENTS.md"], "agents")
        self.assertEqual(categories["CLAUDE.md"], "claude")
        self.assertEqual(categories["PLAN.md"], "plan")
        self.assertEqual(categories["TASKS.md"], "tasks")
        self.assertEqual(categories["adr-001-storage.md"], "adr")
        self.assertIn("convention", self.classes(result, "docs"))
        self.assertNotIn("density", self.classes(result, "docs"))
        self.assertIn("convention", self.classes(result, "openspec"))
        self.assertIn("density", self.classes(result, "openspec"))
        self.assertNotIn("notes", categories)
        self.assertTrue(result.complete)
        self.assertEqual(result.reason, "")
        self.assertFalse(result.truncated)

    def test_document_categories_use_name_tokens(self) -> None:
        for name, category in (("README.md", "readme"), ("AGENTS.md", "agents"),
                               ("CLAUDE.md", "claude"), ("PLAN.md", "plan"),
                               ("ROADMAP.md", "plan"), ("TASKS.md", "tasks"),
                               ("storage-adr.md", "adr"), ("decision-record.md", "decision"),
                               ("spec-001-auth.md", "spec"), ("special.md", "document")):
            with self.subTest(name=name):
                self.write(name)
                result = self.scan()
                categories = {c.path: c.category for c in result.candidates}
                self.assertEqual(categories[name], category)

    def test_density_is_strictly_above_eighty_percent(self) -> None:
        for index in range(4):
            self.write(f"notes/doc-{index}.md")
        self.write("notes/code.py")
        for index in range(5):
            self.write(f"guides/doc-{index}.md")
        self.write("guides/code.py")
        result = self.scan()
        notes = self.folder(result, "notes")
        self.assertEqual((notes.numerator, notes.denominator), (4, 5))
        self.assertEqual(notes.ratio, 0.8)
        self.assertEqual(notes.state, "complete")
        self.assertEqual(self.classes(result, "notes"), ())
        guides = self.folder(result, "guides")
        self.assertEqual((guides.numerator, guides.denominator), (5, 6))
        self.assertEqual(self.classes(result, "guides"), ("density",))

    def test_density_counts_nested_files_and_non_text_denominator(self) -> None:
        self.write("notes/top.md")
        self.write("notes/nested/deep.md")
        self.write("notes/nested/deep.py")
        self.write("notes/image.png", "binary")
        result = self.scan()
        notes = self.folder(result, "notes")
        self.assertEqual((notes.numerator, notes.denominator), (2, 4))
        self.assertEqual(self.classes(result, "notes"), ())

    def test_empty_denominator_is_unknown_not_below_threshold(self) -> None:
        self.write("notes/.env")
        result = self.scan()
        notes = self.folder(result, "notes")
        self.assertEqual(notes.state, "unknown")
        self.assertEqual(notes.reason, "no eligible files")
        self.assertIsNone(notes.ratio)
        self.assertEqual(self.classes(result, "notes"), ())

    def test_ignore_rules_exclude_files_and_folders(self) -> None:
        self.write(".gitignore", "ignored-folder/\n*.draft\n")
        self.write("notes/keep.md")
        self.write("notes/skip.draft")
        self.write("ignored-folder/hidden.md")
        result = self.scan()
        notes = self.folder(result, "notes")
        self.assertEqual((notes.numerator, notes.denominator), (1, 1))
        self.assertNotIn("ignored-folder", [f.path for f in result.folders])
        self.assertEqual(result.exclusions.get("ignored"), 2)

    def test_generated_vendor_dependency_secret_and_private_exclusions(self) -> None:
        for folder in ("out", "public", ".next", "node_modules", "vendor",
                       "dependencies", "secrets", ".projectbrain-private"):
            self.write(f"{folder}/note.md")
        result = self.scan()
        self.assertEqual(result.candidates, ())
        self.assertEqual(result.folders, ())
        self.assertEqual(result.exclusions["generated"], 3)
        self.assertEqual(result.exclusions["dependency"], 2)
        self.assertEqual(result.exclusions["vendor"], 1)
        self.assertEqual(result.exclusions["secret"], 1)
        self.assertEqual(result.exclusions["private"], 1)

    def test_private_inbox_content_is_never_read(self) -> None:
        sentinel = "RAW-SENTINEL-PRIVATE-INBOX"
        self.write(".projectbrain-private/inbox/raw.md", sentinel)
        self.write("README.md", "# Readme")
        result = self.scan()
        self.assertNotIn(sentinel, json.dumps(asdict(result)))
        self.assertNotIn(".projectbrain-private", [c.path for c in result.candidates])
        self.assertEqual(result.exclusions["private"], 1)

    def test_root_symlink_to_canonical_contained_document_is_allowed(self) -> None:
        self.write("notes/authoritative.md")
        self.write("AGENTS.md", "# Agent guidance\n")
        (self.root / "CLAUDE.md").symlink_to("AGENTS.md")
        (self.root / "AGENTS.md").unlink()
        (self.root / "AGENTS.md").symlink_to("notes/authoritative.md")
        result = self.scan()
        agents = self.candidate(result, "AGENTS.md")
        self.assertEqual(agents.state, "candidate")
        self.assertEqual(agents.resolved, "notes/authoritative.md")
        claude = self.candidate(result, "CLAUDE.md")
        self.assertEqual(claude.state, "candidate")
        self.assertEqual(claude.resolved, "notes/authoritative.md")
        self.assertTrue((self.root / "AGENTS.md").is_symlink())

    def test_root_symlink_outside_scan_root_is_blocked(self) -> None:
        self.write("README.md", "# Repo\n")
        self.write("sub/docs/guide.md")
        (self.root / "sub/AGENTS.md").symlink_to("../README.md")
        (self.root / "sub/CLAUDE.md").symlink_to("docs/guide.md")
        result = self.scan(self.root / "sub")
        blocked = self.candidate(result, "AGENTS.md")
        self.assertEqual(blocked.state, "blocked")
        self.assertIsNone(blocked.resolved)
        self.assertEqual(blocked.reason, BLOCKED_ALIAS_REASON)
        allowed = self.candidate(result, "CLAUDE.md")
        self.assertEqual(allowed.state, "candidate")
        self.assertEqual(allowed.resolved, "docs/guide.md")

    def test_root_symlink_never_exposes_nonpublic_targets(self) -> None:
        cases = {
            "outside-repository": lambda repo: (
                self.write("outside.md", "OUTSIDE-SENTINEL", root=self.base),
                (repo / "AGENTS.md").symlink_to(self.base / "outside.md")),
            "secret-name": lambda repo: (
                self.write("credentials.md", "SECRET-SENTINEL", root=repo),
                (repo / "AGENTS.md").symlink_to("credentials.md")),
            "secret-folder": lambda repo: (
                self.write("secrets/page.md", "SECRET-SENTINEL", root=repo),
                (repo / "AGENTS.md").symlink_to("secrets/page.md")),
            "private-staging": lambda repo: (
                self.write(".projectbrain-private/inbox/raw.md", "RAW-SENTINEL", root=repo),
                (repo / "AGENTS.md").symlink_to(".projectbrain-private/inbox/raw.md")),
            "generated": lambda repo: (
                self.write("out/page.md", "GENERATED-SENTINEL", root=repo),
                (repo / "AGENTS.md").symlink_to("out/page.md")),
            "dependency": lambda repo: (
                self.write("node_modules/pkg/README.md", "DEP-SENTINEL", root=repo),
                (repo / "AGENTS.md").symlink_to("node_modules/pkg/README.md")),
            "vendor": lambda repo: (
                self.write("vendor/page.md", "VENDOR-SENTINEL", root=repo),
                (repo / "AGENTS.md").symlink_to("vendor/page.md")),
            "ignored": lambda repo: (
                self.write(".gitignore", "ignored/\n", root=repo),
                self.write("ignored/page.md", "IGNORED-SENTINEL", root=repo),
                (repo / "AGENTS.md").symlink_to("ignored/page.md")),
            "oversized": lambda repo: (
                self.write("notes/big.md", "x" * (MAX_FILE_BYTES + 1), root=repo),
                (repo / "AGENTS.md").symlink_to("notes/big.md")),
            "non-document": lambda repo: (
                self.write("notes/impl.py", "IMPL-SENTINEL", root=repo),
                (repo / "AGENTS.md").symlink_to("notes/impl.py")),
            "dangling": lambda repo: (
                (repo / "AGENTS.md").symlink_to("missing.md")),
            "directory-target": lambda repo: (
                self.write("notes/page.md", root=repo),
                (repo / "AGENTS.md").symlink_to("notes")),
            "symlink-loop": lambda repo: (
                (repo / "AGENTS.md").symlink_to("loop.md"),
                (repo / "loop.md").symlink_to("AGENTS.md")),
        }
        for name, setup in cases.items():
            with self.subTest(name=name):
                repo = self.fresh_repo(name)
                setup(repo)
                result = discover_candidates(repo)
                blocked = self.candidate(result, "AGENTS.md")
                self.assertEqual(blocked.state, "blocked")
                self.assertIsNone(blocked.resolved)
                self.assertEqual(blocked.reason, BLOCKED_ALIAS_REASON)
                text = json.dumps(asdict(result))
                for sentinel in ("SENTINEL",):
                    self.assertNotIn(sentinel, text)
                self.assertTrue((repo / "AGENTS.md").is_symlink())

    def test_root_symlink_to_unreadable_target_is_blocked(self) -> None:
        self.require_permissions()
        self.write("notes/hidden.md", "UNREADABLE-SENTINEL")
        self.deny(self.root / "notes/hidden.md")
        (self.root / "AGENTS.md").symlink_to("notes/hidden.md")
        result = self.scan()
        blocked = self.candidate(result, "AGENTS.md")
        self.assertEqual(blocked.state, "blocked")
        self.assertIsNone(blocked.resolved)
        self.assertEqual(blocked.reason, BLOCKED_ALIAS_REASON)
        self.assertNotIn("UNREADABLE-SENTINEL", json.dumps(asdict(result)))

    def test_root_symlink_itself_ignored_is_blocked(self) -> None:
        self.write(".gitignore", "AGENTS.md\n")
        self.write("notes/authoritative.md")
        (self.root / "AGENTS.md").symlink_to("notes/authoritative.md")
        result = self.scan()
        blocked = self.candidate(result, "AGENTS.md")
        self.assertEqual(blocked.state, "blocked")
        self.assertIsNone(blocked.resolved)

    def test_nested_symlink_alias_to_private_file_is_never_followed(self) -> None:
        self.write(".projectbrain-private/inbox/raw.md", "RAW-SENTINEL")
        (self.root / "notes").mkdir()
        (self.root / "notes/alias.md").symlink_to("../.projectbrain-private/inbox/raw.md")
        result = self.scan()
        notes = self.folder(result, "notes")
        self.assertEqual((notes.numerator, notes.denominator), (0, 0))
        self.assertEqual(result.exclusions["symlink"], 1)
        self.assertNotIn("RAW-SENTINEL", json.dumps(asdict(result)))

    def test_symlinked_directories_are_not_followed(self) -> None:
        outside = self.base / "outside"
        outside.mkdir()
        (outside / "note.md").write_text("OUTSIDE-SENTINEL", encoding="utf-8")
        (self.root / "linked").symlink_to(outside, target_is_directory=True)
        result = self.scan()
        self.assertEqual(result.candidates, ())
        self.assertEqual(result.exclusions["symlink"], 1)
        self.assertNotIn("OUTSIDE-SENTINEL", json.dumps(asdict(result)))

    def test_truncated_scan_is_unknown_and_yields_no_density_candidate(self) -> None:
        for index in range(6):
            self.write(f"notes/doc-{index}.md")
        with patch("projectbrain.discovery.MAX_SCAN_ENTRIES", 3):
            result = self.scan()
        self.assertTrue(result.truncated)
        self.assertFalse(result.complete)
        self.assertEqual(result.reason, "scan truncated")
        self.assertEqual(self.classes(result, "notes"), ())
        for scan in result.folders:
            self.assertEqual(scan.state, "unknown")
            self.assertEqual(scan.reason, "scan truncated")

    def test_oversized_files_count_in_the_denominator_only(self) -> None:
        self.write("notes/small.md")
        self.write("notes/large.md", "x" * (MAX_FILE_BYTES + 1))
        result = self.scan()
        notes = self.folder(result, "notes")
        self.assertEqual((notes.numerator, notes.denominator), (1, 2))
        self.assertEqual(result.exclusions["oversized"], 1)

    def test_unreadable_file_makes_the_folder_unknown(self) -> None:
        self.require_permissions()
        self.write("notes/a.md")
        self.write("notes/b.md")
        self.deny(self.root / "notes/a.md")
        result = self.scan()
        notes = self.folder(result, "notes")
        self.assertEqual(notes.state, "unknown")
        self.assertEqual(notes.reason, "inaccessible")
        self.assertEqual(result.unreadable, ("notes/a.md",))
        self.assertFalse(result.complete)
        self.assertEqual(result.reason, "inaccessible entries")

    def test_unreadable_directory_marks_the_scan_incomplete(self) -> None:
        self.require_permissions()
        self.write("notes/a.md")
        self.write("notes/locked/page.md")
        self.deny(self.root / "notes/locked")
        result = self.scan()
        notes = self.folder(result, "notes")
        self.assertEqual(notes.state, "unknown")
        self.assertEqual(notes.reason, "inaccessible")
        self.assertEqual(result.unreadable, ("notes/locked",))
        self.assertFalse(result.complete)

    def test_inaccessible_root_reports_reason(self) -> None:
        self.require_permissions()
        self.write("README.md")
        self.deny(self.root)
        result = self.scan()
        self.assertEqual(result.reason, "root inaccessible")
        self.assertEqual(result.candidates, ())
        self.assertEqual(result.folders, ())
        self.assertEqual(result.unreadable, (".",))
        self.assertFalse(result.complete)

    def test_javascript_under_docs_is_not_documentation(self) -> None:
        self.assertEqual(artifact_category("docs/example.js"), "source")
        self.assertEqual(artifact_category("docs/guide.md"), "document")
        self.assertEqual(artifact_category("src/main.py"), "source")
        self.assertIsNone(artifact_category("Makefile"))
        self.write("notes/guide.md")
        self.write("notes/example.js")
        result = self.scan()
        notes = self.folder(result, "notes")
        self.assertEqual((notes.numerator, notes.denominator), (1, 2))
        self.assertEqual(self.classes(result, "notes"), ())

    def test_no_candidate_means_no_broad_fallback(self) -> None:
        self.write("src/main.py")
        result = self.scan()
        self.assertEqual(result.candidates, ())
        self.assertNotIn("src", [c.path for c in result.candidates])
        self.assertTrue(result.complete)

    def test_scan_is_reproducible(self) -> None:
        self.write("README.md")
        self.write("notes/a.md")
        self.write("notes/b.py")
        self.assertEqual(repr(self.scan()), repr(self.scan()))

    def test_non_git_directory_is_rejected(self) -> None:
        plain = self.base / "plain"
        plain.mkdir()
        with self.assertRaises(ProjectBrainError):
            discover_candidates(plain)


class IgnoreTests(DiscoveryCase):
    def test_nested_gitignore_info_exclude_and_tracked_files(self) -> None:
        self.write(".gitignore", "*.log\nignored/\n")
        self.write("sub/.gitignore", "local.md\n")
        self.write(".git/info/exclude", "excluded.md\n")
        self.write("notes/keep.md")
        self.write("notes/tracked.log")
        self.write("notes/untracked.log")
        self.write("sub/local.md")
        self.write("excluded.md")
        self.write("ignored/page.md")
        self.git("add", "-f", "notes/tracked.log")
        self.commit()
        result = self.scan()
        notes = self.folder(result, "notes")
        self.assertEqual((notes.numerator, notes.denominator), (1, 2))
        self.assertEqual(notes.ratio, 0.5)
        self.assertEqual(result.exclusions["ignored"], 4)

    def test_ignored_and_generated_bulk_does_not_consume_the_budget(self) -> None:
        self.write(".gitignore", "bulk/\n")
        for index in range(50):
            self.write(f"bulk/file-{index:02d}.md")
        for index in range(10):
            self.write(f"node_modules/pkg/file-{index}.md")
        for index in range(10):
            self.write(f"build/out-{index}.md")
        self.write("notes/a.md")
        self.write("notes/b.md")
        with patch("projectbrain.discovery.MAX_SCAN_ENTRIES", 10):
            result = self.scan()
        self.assertFalse(result.truncated)
        self.assertTrue(result.complete)
        notes = self.folder(result, "notes")
        self.assertEqual((notes.numerator, notes.denominator), (2, 2))
        self.assertEqual(self.classes(result, "notes"), ("density",))

    def test_ignore_checks_are_batched_per_level(self) -> None:
        self.write("README.md")
        for index in range(12):
            self.write(f"folder-{index:02d}/page.md")
        real_run = subprocess.run
        calls: list[list[str]] = []

        def counting_run(argv, *args, **kwargs):
            if "check-ignore" in argv:
                calls.append(list(argv))
            return real_run(argv, *args, **kwargs)

        with patch("projectbrain.discovery.subprocess.run", counting_run):
            result = self.scan()
        self.assertEqual(len(calls), 2)
        self.assertTrue(result.complete)

    def test_git_timeout_raises(self) -> None:
        self.write("README.md")
        original = subprocess.run

        def timeout(argv, *args, **kwargs):
            if "check-ignore" in argv:
                raise subprocess.TimeoutExpired(argv, discovery.GIT_TIMEOUT_SECONDS)
            return original(argv, *args, **kwargs)

        with patch("projectbrain.discovery.subprocess.run", timeout), \
                self.assertRaisesRegex(ProjectBrainError, "timed out"):
            self.scan()


class BoundsTests(DiscoveryCase):
    def test_reported_bounds_match_the_scanner_limits(self) -> None:
        result = self.scan()
        self.assertEqual(result.bounds, {
            "entries": discovery.MAX_SCAN_ENTRIES,
            "depth": discovery.MAX_SCAN_DEPTH,
            "file_bytes": discovery.MAX_FILE_BYTES,
        })

    def test_depth_limit_truncates_the_scan(self) -> None:
        self.write("notes/level-one/level-two/level-three/doc.md")
        with patch("projectbrain.discovery.MAX_SCAN_DEPTH", 1):
            result = self.scan()
        self.assertTrue(result.truncated)
        self.assertFalse(result.complete)

    def test_private_staging_is_excluded_from_every_folder(self) -> None:
        self.write(".projectbrain-private/inbox/receipt.md")
        self.write("notes/a.md")
        result = self.scan()
        notes = self.folder(result, "notes")
        self.assertEqual((notes.numerator, notes.denominator), (1, 1))



class SourceMapIntegrationTests(DiscoveryCase):
    def test_configured_knowledge_path_and_inbox_are_pruned(self) -> None:
        self.write("README.md", "# Readme\n")
        self.write("knowledge/index.md", "# Knowledge\n")
        self.write("knowledge/inbox/capture.md", "# Capture\n")
        result = self.scan(knowledge_path="knowledge")
        self.assertNotIn("knowledge", [folder.path for folder in result.folders])
        self.assertNotIn("knowledge", [candidate.path for candidate in result.candidates])
        self.assertEqual([document.path for document in result.documents], ["README.md"])
        self.assertEqual(result.exclusions["knowledge"], 1)

        nested = self.fresh_repo("nested-knowledge")
        self.write("docs/guide.md", root=nested)
        self.write("docs/code.py", root=nested)
        self.write("docs/brain/page.md", root=nested)
        self.write("docs/brain/inbox/capture.md", root=nested)
        nested_result = self.scan(nested, knowledge_path="docs/brain")
        docs = self.folder(nested_result, "docs")
        self.assertEqual((docs.numerator, docs.denominator), (1, 2))
        self.assertIn("convention", self.classes(nested_result, "docs"))
        self.assertEqual([document.path for document in nested_result.documents],
                         ["docs/guide.md"])
        self.assertEqual(nested_result.exclusions["knowledge"], 1)

    def test_private_staging_and_knowledge_aliases_are_blocked(self) -> None:
        self.write("knowledge/private.md", "KNOWLEDGE-SENTINEL")
        self.write(".projectbrain-private/inbox/raw.md", "RAW-SENTINEL")
        (self.root / "AGENTS.md").symlink_to("knowledge/private.md")
        (self.root / "CLAUDE.md").symlink_to(".projectbrain-private/inbox/raw.md")
        result = self.scan(knowledge_path="knowledge")
        for name in ("AGENTS.md", "CLAUDE.md"):
            candidate = self.candidate(result, name)
            self.assertEqual(candidate.state, "blocked")
            self.assertIsNone(candidate.resolved)
            self.assertEqual(candidate.reason, BLOCKED_ALIAS_REASON)
        self.assertEqual(set(result.unassessed), {"AGENTS.md", "CLAUDE.md"})
        self.assertEqual(result.documents, ())
        text = json.dumps(asdict(result))
        self.assertNotIn("RAW-SENTINEL", text)
        self.assertNotIn("KNOWLEDGE-SENTINEL", text)
        self.assertNotIn("knowledge/private.md", text)
        self.assertNotIn(".projectbrain-private", text)

    def test_documents_are_explicit_bounded_eligible_markdown_and_text(self) -> None:
        self.write(".gitignore", "docs/ignored.md\n")
        self.write("README.md", "# Readme\n")
        self.write("docs/guide.md", "# Guide\n")
        self.write("docs/nested/note.txt", "note\n")
        self.write("docs/code.py", "pass\n")
        self.write("docs/ignored.md", "ignored\n")
        self.write("docs/.env", "SECRET")
        self.write("docs/large.md", "x" * (MAX_FILE_BYTES + 1))
        self.write("node_modules/pkg/readme.md", "dependency\n")
        (self.root / "docs/alias.md").symlink_to("guide.md")
        result = self.scan(knowledge_path="knowledge")
        self.assertEqual(
            [document.path for document in result.documents],
            ["README.md", "docs/guide.md", "docs/nested/note.txt"],
        )
        self.assertNotIn("docs", [document.path for document in result.documents])
        self.assertTrue(result.complete)
        self.assertIn("convention", self.classes(result, "docs"))

    def test_blocked_and_unknown_candidates_are_unassessed(self) -> None:
        self.write("outside.md", "OUTSIDE", root=self.base)
        self.write("specs/code.py", "pass\n")
        (self.root / "AGENTS.md").symlink_to(self.base / "outside.md")
        result = self.scan(knowledge_path="knowledge")
        self.assertEqual(self.candidate(result, "AGENTS.md").state, "blocked")
        self.assertIn("AGENTS.md", result.unassessed)
        self.assertIn("specs", result.unassessed)
        self.assertEqual(result.documents, ())

    def test_eligible_files_are_bounded_and_private_safe_for_full_mode(self) -> None:
        self.write(".gitignore", "ignored/\n")
        self.write("README.md", "# Readme\n")
        self.write("docs/guide.md", "# Guide\n")
        self.write("src/main.py", "pass\n")
        self.write("src/oversized.py", "x" * (MAX_FILE_BYTES + 1))
        self.write("docs/oversized.md", "x" * (MAX_FILE_BYTES + 1))
        self.write("knowledge/page.md", "knowledge\n")
        self.write(".projectbrain-private/inbox/raw.md", "RAW\n")
        self.write("secrets/token.md", "secret\n")
        self.write(".env", "secret\n")
        self.write("ignored/code.py", "ignored\n")
        self.write("src/.projectbrain-curation-stale.json", "{}\n")
        (self.root / "src/escape.py").symlink_to(self.base / "outside.py")
        files, result = discover_eligible_files(self.root, "knowledge")
        self.assertEqual(files, (".gitignore", "README.md", "docs/guide.md", "src/main.py"))
        self.assertEqual(result.exclusions["oversized"], 2)
        self.assertTrue(result.complete)


if __name__ == "__main__":
    unittest.main()

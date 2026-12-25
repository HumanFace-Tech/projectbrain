from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from projectbrain.cli import main
from projectbrain.curation import (
    MANIFEST_PLACEHOLDER,
    curation_plan,
    pending_inbox,
    run_curation,
)
from projectbrain.errors import NotAGitRepository, ProjectBrainError
from projectbrain.ingestion import classify_inbox
from projectbrain.installer import (
    apply_install,
    detect,
    install_plan,
    literal_multiline_text,
    preflight_install,
    profile_notice,
    profile_path,
    summarize_install,
)
from projectbrain.repository import (
    CONFIG_NAME,
    CURATION_MANIFEST_PREFIX,
    Config,
    capture,
    discover,
    discover_full,
    initialize,
    load_config,
    repository_root,
    status,
)
from projectbrain.validation import heading_anchors, metadata, validate

HARNESS_COMMANDS = {"opencode", "hermes"}


@contextlib.contextmanager
def patched_harness_run(**mock_kwargs: object):
    real_run = subprocess.run
    harness = Mock(**mock_kwargs)

    def dispatch(argv: list[str], *args: object, **kwargs: object):
        if argv and argv[0] in HARNESS_COMMANDS:
            return harness(argv, *args, **kwargs)
        return real_run(argv, *args, **kwargs)

    with patch("projectbrain.curation.subprocess.run", new=dispatch):
        yield harness


class ProjectCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.root = self.base / "repo"
        self.root.mkdir()
        self.git("init", "-q")
        self.home = self.base / "home"
        self.home.mkdir()
        # Keep every test away from a real user-level Project Brain config.
        self.environment = patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.base / "xdg")})
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.assets = self.base / "assets"
        self.write_asset("skills/project-brain/SKILL.md", "# Workflow\nRead references/curation.md.\n")
        self.write_asset("skills/project-brain/references/curation.md", "Review evidence carefully.\n")
        self.write_asset("skills/project-brain/templates/page.md", "# Page\n")
        self.write_asset("opencode/commands/curate.md", "Curate\n")
        self.write_asset("opencode/agents/project-brain-curator.md", "Curator\n")
        self.write_asset("opencode/agents/project-brain.md", "Project brain.\n")
        self.asset_patch = patch("projectbrain.installer.ASSETS", self.assets)
        self.asset_patch.start()
        self.addCleanup(self.asset_patch.stop)
        self.curate_patch = patch("projectbrain.curation.ASSETS", self.assets)
        self.curate_patch.start()
        self.addCleanup(self.curate_patch.stop)

    def write_asset(self, path: str, text: str) -> Path:
        target = self.assets / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        return target

    def write(self, path: str, text: str) -> Path:
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        return target

    def git(self, *args: str) -> str:
        result = subprocess.run(["git", *args], cwd=self.root, text=True, capture_output=True, check=True)
        return result.stdout.strip()

    def commit(self) -> None:
        self.git("add", ".")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "fixture")

    def init(self, config: Config | None = None) -> None:
        initialize(self.root, config or Config())

    def cli(self, *args: str) -> tuple[int, str]:
        stream = io.StringIO()
        with contextlib.redirect_stdout(stream), contextlib.redirect_stderr(stream):
            code = main(["--root", str(self.root), *args])
        return code, stream.getvalue()

    def page(self, path: str = "knowledge/overview.md", identity: str = "overview", body: str = "# Overview\n") -> Path:
        return self.write(path, f"---\nid: {identity}\ntitle: Overview\ntype: overview\nstatus: current\n---\n\n{body}")


class RepositoryTests(ProjectCase):
    def test_init_adopts_dirty_content_and_is_idempotent(self) -> None:
        existing = self.write("knowledge/index.md", "# Human knowledge\n")
        self.write("README.md", "# Existing\n")
        before = self.git("status", "--porcelain")
        self.init()
        self.assertEqual(existing.read_text(), "# Human knowledge\n")
        self.assertEqual(initialize(self.root, load_config(self.root)), [])
        self.assertIn("README.md", before)
        self.assertTrue((self.root / "knowledge/inbox/SCHEMA.md").exists())
        self.assertEqual(validate(self.root), [])

    def test_init_links_discovered_sources_with_spaces(self) -> None:
        self.write("docs/our decisions.md", "# ADR-001 Storage\n")
        self.init()
        self.assertIn("our%20decisions.md", (self.root / "knowledge/index.md").read_text())
        self.assertEqual(validate(self.root), [])

    def test_init_complete_preflight_creates_nothing_on_conflict(self) -> None:
        self.write("knowledge/inbox", "not a directory")
        with self.assertRaises(ProjectBrainError):
            self.init()
        self.assertFalse((self.root / CONFIG_NAME).exists())
        self.assertFalse((self.root / "knowledge/index.md").exists())

    def test_init_refuses_different_existing_configuration(self) -> None:
        self.init()
        before = (self.root / CONFIG_NAME).read_bytes()
        with self.assertRaises(ProjectBrainError):
            initialize(self.root, Config(knowledge_path="brain"))
        self.assertEqual((self.root / CONFIG_NAME).read_bytes(), before)

    def test_invalid_config_versions_and_types(self) -> None:
        for text in ('version = 2', 'version = true', 'version = "1"', 'model = "x"',
                     'version = 1\nharness = "other"', 'version = 1\nmodel = []',
                     'version = 1\nunknown = 1', 'version = ['):
            with self.subTest(text=text):
                self.write(CONFIG_NAME, text)
                with self.assertRaises(ProjectBrainError):
                    load_config(self.root)

    def test_rejects_escaping_reserved_and_absolute_paths(self) -> None:
        for name in ("../escape", "/tmp/escape", "C:\\escape", ".", "", ".git/brain",
                     "nested/../../escape", "nested/../brain", "node_modules/brain", ".projectbrain.toml"):
            with self.subTest(name=name), self.assertRaises(ProjectBrainError):
                initialize(self.root, Config(knowledge_path=name))
        self.assertFalse((self.root / CONFIG_NAME).exists())

    def test_knowledge_path_is_canonical_in_every_consumer(self) -> None:
        self.init(Config(knowledge_path="docs\\brain/"))
        config = load_config(self.root)
        self.assertEqual(config.knowledge_path, "docs/brain")
        self.assertTrue((self.root / "docs/brain/index.md").exists())
        self.assertEqual(validate(self.root), [])
        path = capture(self.root, "Approved summary", [])
        self.assertEqual(path.parent, self.root / "docs/brain/inbox")
        self.assertEqual(len(pending_inbox(self.root, config)), 1)
        self.assertTrue(curation_plan(self.root, "changes", config).no_work)

    def test_symlink_knowledge_config_and_inbox_rejected(self) -> None:
        outside = self.base / "outside"
        outside.mkdir()
        link = self.root / "knowledge"
        link.symlink_to(outside, target_is_directory=True)
        with self.assertRaises(ProjectBrainError):
            self.init()
        link.unlink()
        config = self.root / CONFIG_NAME
        config.symlink_to(outside / "missing")
        with self.assertRaises(ProjectBrainError):
            load_config(self.root)
        config.unlink()
        self.init()
        (self.root / "knowledge/inbox/escape.md").symlink_to(outside / "missing")
        self.assertEqual(pending_inbox(self.root, Config()), [])
        blocked = classify_inbox(self.root, Config()).inputs
        self.assertEqual([(item.path, item.status, item.reason) for item in blocked],
                         [("knowledge/inbox/escape.md", "blocked", "symlinked input")])
        self.assertTrue(validate(self.root))


    def test_candidate_map_cli_prunes_knowledge_and_escapes_control_paths(self) -> None:
        self.write("README.md", "# Readme\n")
        self.write("docs/guide.md", "# Guide\n")
        self.write("docs/bad\x1bname.md", "# Control\n")
        self.write("knowledge/private.md", "KNOWLEDGE-SENTINEL")
        self.write(".projectbrain-private/inbox/raw.md", "RAW-SENTINEL")
        code, output = self.cli("discover")
        self.assertEqual(code, 0, output)
        payload = json.loads(output)
        self.assertEqual(payload["assessment"], "candidate-documents")
        self.assertIn("documentation", payload["semantics"])
        self.assertIn("docs", [candidate["path"] for candidate in payload["candidates"]])
        documents = [document["path"] for document in payload["documents"]]
        self.assertEqual(documents, sorted(["README.md", "docs/bad\x1bname.md", "docs/guide.md"]))
        self.assertEqual(payload["sources"], payload["documents"])
        self.assertEqual(payload["unassessed"], [])
        self.assertNotIn("knowledge/private.md", output)
        self.assertNotIn(".projectbrain-private", output)
        self.assertNotIn("KNOWLEDGE-SENTINEL", output)
        self.assertNotIn("RAW-SENTINEL", output)
        self.assertNotIn("\x1b", output)
        self.assertIn("\\u001b", output)

    def test_init_custom_knowledge_prunes_configured_tree_from_index_and_discovery(self) -> None:
        self.write("README.md", "# Readme\n")
        self.write("docs/guide.md", "# Guide\n")
        self.write("docs/brain/old.md", "# Brain\n")
        self.init(Config(knowledge_path="docs/brain"))
        index = (self.root / "docs/brain/index.md").read_text()
        self.assertIn("README.md", index)
        self.assertIn("docs/guide.md", index)
        self.assertNotIn("old.md", index)
        self.assertNotIn("docs/brain", index)
        result = discover(self.root, "docs/brain")
        self.assertEqual([source.path for source in result.sources],
                         ["README.md", "docs/guide.md"])
        code, output = self.cli("discover")
        self.assertEqual(code, 0, output)
        payload = json.loads(output)
        self.assertEqual([document["path"] for document in payload["documents"]],
                         ["README.md", "docs/guide.md"])
        self.assertNotIn("docs/brain", output)

    def test_init_unassessed_fallback_and_control_safe_index(self) -> None:
        self.write("src/main.py", "pass\n")
        self.init()
        index = (self.root / "knowledge/index.md").read_text()
        self.assertIn("unassessed", index)
        self.assertIn("manual", index)
        self.assertNotIn("src/main.py", index)

        other = self.base / "control"
        other.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=other, check=True)
        target = other / "docs/bad\x1b.md"
        target.parent.mkdir()
        target.write_text("# Control\n", encoding="utf-8")
        initialize(other, Config())
        text = (other / "knowledge/index.md").read_text()
        self.assertNotIn("\x1b", text)
        self.assertIn("\\u001b", text)
        self.assertEqual(validate(other), [])

    def test_init_cli_reports_source_map_and_escapes_paths(self) -> None:
        self.write("README.md", "# Readme\n")
        self.write("docs/bad\x1b.md", "# Control\n")
        (self.root / "AGENTS\x1b.md").symlink_to("missing\x1b.md")
        code, output = self.cli("init")
        self.assertEqual(code, 0, output)
        self.assertIn("Source map:", output)
        self.assertIn("documentation candidates only", output)
        self.assertIn("Unassessed candidates", output)
        self.assertNotIn("\x1b", output)
        self.assertIn("\\u001b", output)
        index = (self.root / "knowledge/index.md").read_text()
        self.assertNotIn("\x1b", index)
        self.assertIn("\\u001b", index)

    def test_discovery_categories_exclusions_and_bounds(self) -> None:
        for path in ("README.md", "docs/architecture.md", "openspec/specs/auth/spec.md",
                     ".specify/templates/spec.md", "specs/001/spec.md", "src/main.py"):
            self.write(path, "# ADR-002 bundled\n" if path == "docs/architecture.md" else "content")
        for path in (".git/private.md", "node_modules/pkg/README.md", "dependencies/a.md",
                     "build/a.md", "secrets/a.md", ".env", "docs/private.key"):
            self.write(path, "secret")
        (self.root / "docs/link").symlink_to(self.base, target_is_directory=True)
        result = discover(self.root, "knowledge")
        found = {s.path: s.category for s in result.sources}
        self.assertEqual(found, {
            "README.md": "readme",
            "docs/architecture.md": "document",
            ".specify/templates/spec.md": "spec",
            "openspec/specs/auth/spec.md": "spec",
            "specs/001/spec.md": "spec",
        })
        self.assertNotIn("src/main.py", found)
        self.assertTrue(result.complete)
        full = discover_full(self.root, "knowledge")
        full_found = {s.path: s.category for s in full.sources}
        self.assertEqual(full_found["src/main.py"], "source")
        self.assertNotIn("secrets/a.md", full_found)
        with patch("projectbrain.discovery.MAX_SCAN_ENTRIES", 2):
            self.assertTrue(discover(self.root, "knowledge").truncated)

    def test_capture_uuid_pending_and_explicit_sources(self) -> None:
        self.init()
        self.write("src/main.py", "pass\n")
        first = capture(self.root, 'Decision "A"\nKeep evidence.', ["src/main.py"])
        second = capture(self.root, "Same summary", [])
        self.assertNotEqual(first.name, second.name)
        self.assertEqual(metadata(first.read_text())["status"], "pending")
        self.assertEqual(len(pending_inbox(self.root, Config())), 2)
        self.assertEqual(validate(self.root), [])
        for summary, sources in ((" ", []), ("A", ["../outside"]), ("A", [".env"])):
            with self.assertRaises(ProjectBrainError):
                capture(self.root, summary, sources)

    def test_capture_requires_init_and_cli_summary(self) -> None:
        with self.assertRaises(ProjectBrainError):
            capture(self.root, "Summary", [])
        self.assertEqual(self.cli("capture")[0], 1)
        self.init()
        self.assertEqual(self.cli("capture", "--summary", "Approved summary")[0], 0)
        self.assertEqual(self.cli("capture", "A", "--summary", "B")[0], 1)

    def test_configure_flags_interactive_and_precedence(self) -> None:
        self.init()
        self.write("README.md", "# Project\n")
        self.assertEqual(self.cli("configure", "--harness", "hermes", "--model", "local", "--provider", "local-api")[0], 0)
        self.assertEqual(load_config(self.root).model, "local")
        with (patch("projectbrain.cli.interactive_terminal", return_value=True),
              patch("questionary.select") as select, patch("questionary.text") as text,
              patch("questionary.confirm") as confirm):
            select.return_value.unsafe_ask.side_effect = ["project", "opencode", "custom"]
            text.return_value.unsafe_ask.return_value = "other/model"
            confirm.return_value.unsafe_ask.return_value = True
            self.assertEqual(self.cli("configure", "--interactive")[0], 0)
        self.assertEqual(load_config(self.root), Config(harness="opencode", model="other/model"))
        code, output = self.cli("curate", "initial", "--model", "override/model")
        self.assertEqual(code, 0)
        self.assertIn("override/model", output)
        self.assertEqual(load_config(self.root).model, "other/model")

    def test_status_no_remote_and_dirty_preserved(self) -> None:
        self.write("README.md", "original")
        self.commit()
        self.write("README.md", "dirty")
        before = (self.root / "README.md").read_bytes()
        result = status(self.root)
        self.assertTrue(result["dirty"])
        self.assertIn("unknown", result["remote"])
        self.assertIsNone(result["upstream"])
        self.assertEqual((self.root / "README.md").read_bytes(), before)

    def test_status_uses_only_local_tracking_refs(self) -> None:
        self.write("README.md", "first")
        self.commit()
        branch = self.git("branch", "--show-current")
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.git("config", "remote.origin.url", "https://example.invalid/not-contacted")
        self.git("config", "remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*")
        self.git("config", f"branch.{branch}.remote", "origin")
        self.git("config", f"branch.{branch}.merge", "refs/heads/main")
        self.write("README.md", "second")
        self.commit()
        result = status(self.root)
        self.assertEqual((result["ahead"], result["behind"]), (1, 0))
        self.assertIn("local tracking ref", result["freshness"])
        self.assertIn("unknown", result["remote"])

    def test_repository_root_subdirectory_and_worktree(self) -> None:
        nested = self.root / "nested"
        nested.mkdir()
        self.assertEqual(repository_root(nested), self.root)
        with self.assertRaises(NotAGitRepository):
            repository_root(self.home)
        self.write("README.md", "test")
        self.commit()
        worktree = self.base / "worktree"
        self.git("worktree", "add", "-qb", "test-worktree", str(worktree))
        self.assertTrue((worktree / ".git").is_file())
        self.assertEqual(repository_root(worktree), worktree)


class ValidationTests(ProjectCase):
    def setUp(self) -> None:
        super().setUp()
        self.init()

    def test_metadata_duplicate_id_type_status_and_title(self) -> None:
        first = self.page()
        self.page("knowledge/duplicate.md")
        self.assertTrue(any("duplicate id" in i.message for i in validate(self.root)))
        (self.root / "knowledge/duplicate.md").unlink()
        original = first.read_text()
        for old, new, expected in (("type: overview", "type: wrong", "type"),
                                   ("status: current", "status: done", "status"),
                                   ("title: Overview\n", "", "title"),
                                   ("id: overview", "id: Bad ID", "slug")):
            first.write_text(original.replace(old, new))
            self.assertTrue(any(expected in i.message for i in validate(self.root)))

    def test_inbox_has_separate_schema(self) -> None:
        capture_path = capture(self.root, "Approved summary", [])
        text = capture_path.read_text()
        self.assertEqual(validate(self.root), [])
        capture_path.write_text(text.replace("type: capture", "type: overview"))
        self.assertTrue(any("type" in i.message for i in validate(self.root)))

    def test_links_anchors_external_and_code_fences(self) -> None:
        self.write("docs/decisions.md", "# ADR 001: Storage\n\n# Repeat\n# Repeat\n~~~md\n# Not real\n~~~\n")
        self.page(body=("# Overview\n[ADR](../docs/decisions.md#adr-001-storage)\n"
                        "[repeat](../docs/decisions.md#repeat-1)\n[web](https://example.invalid/x#y)\n"
                        "[mail](mailto:a@example.invalid)\n```md\n[bad](missing.md)\n```\n"
                        "`[bad](missing.md)`\n"))
        self.assertEqual(validate(self.root), [])
        self.page(body="[bad](../docs/decisions.md#not-real)\n[missing](absent.md)\n[escape](../../outside.md)\n")
        messages = [i.message for i in validate(self.root)]
        self.assertTrue(any("heading anchor" in m for m in messages))
        self.assertTrue(any("broken local link" in m for m in messages))
        self.assertTrue(any("escapes" in m for m in messages))

    def test_absolute_percent_escape_and_symlink_links(self) -> None:
        (self.root / "outside-link.md").symlink_to(self.base / "private.md")
        self.page(body="[a](/etc/passwd)\n[b](%2e%2e/%2e%2e/private.md)\n[c](../outside-link.md)\n[d](file:///etc/passwd)\n[e](C:/private.md)\n")
        self.assertEqual(len(validate(self.root)), 5)

    def test_frontmatter_subset_errors_and_headings(self) -> None:
        for text in ("No frontmatter", "---\nid: a", "---\nid: a\nid: b\n---", "---\nid: []\n---"):
            with self.assertRaises(ProjectBrainError):
                metadata(text)
        self.assertEqual(heading_anchors("Heading\n=======\n\n# Same\n# Same\n"), {"heading", "same", "same-1"})

    def test_large_text_and_bounded_validation_report_issues(self) -> None:
        self.page(body="x" * 1_000_001)
        self.assertTrue(any("exceeds" in i.message for i in validate(self.root)))
        with patch("projectbrain.repository.MAX_FILES", 1):
            self.assertTrue(any("limit" in i.message for i in validate(self.root)))

    def test_knowledge_names_are_not_discovery_filtered(self) -> None:
        names = ("build/broken.md", "vendor/broken.md", "dependencies/broken.md",
                 ".env.md", "credentials.md", "id_rsa.md")
        for name in names:
            self.write(f"knowledge/{name}", "missing frontmatter\n")
        issues = validate(self.root)
        self.assertEqual({issue.path for issue in issues}, {f"knowledge/{name}" for name in names})
        for number, name in enumerate(names):
            self.page(f"knowledge/{name}", f"page-{number}", "[broken](missing.md)\n")
        self.assertEqual(len(validate(self.root)), len(names))
        for number, name in enumerate(names):
            self.page(f"knowledge/{name}", f"page-{number}")
        self.assertEqual(validate(self.root), [])

    def test_filtered_name_subtrees_still_reject_symlinks_and_report_depth(self) -> None:
        self.page("knowledge/dependencies/nested/page.md")
        with patch("projectbrain.repository.MAX_DEPTH", 1):
            self.assertTrue(any("coverage incomplete" in issue.message for issue in validate(self.root)))
        self.write("knowledge/vendor/placeholder", "")
        (self.root / "knowledge/vendor/escape.md").symlink_to(self.base / "missing")
        self.assertTrue(any("symlink" in issue.message for issue in validate(self.root)))


class InstallerTests(ProjectCase):
    def test_summary_states_counts_and_groups_do_not_reject_differences(self) -> None:
        plan = install_plan("opencode", self.home)
        initial = summarize_install(plan)
        self.assertEqual(initial.counts, {"identical": 0, "missing": 6, "differing": 0})
        self.assertEqual([(g.label, g.count) for g in initial.groups],
                         [("skills/project-brain/", 3), ("commands/", 1), ("agents/", 2)])
        for group in initial.groups:
            self.assertTrue(group.destination.is_absolute())
            self.assertEqual(group.missing, group.count)
        source, identical = plan.files[0]
        identical.parent.mkdir(parents=True)
        identical.write_bytes(source.read_bytes())
        conflict = plan.files[-1][1]
        conflict.parent.mkdir(parents=True)
        conflict.write_text("custom")
        refreshed = install_plan("opencode", self.home)
        state = summarize_install(refreshed)
        self.assertEqual(state.counts, {"identical": 1, "missing": 4, "differing": 1})
        self.assertEqual(state.files[0].state, "identical")
        self.assertEqual(state.files[-1].state, "differing")
        with self.assertRaisesRegex(ProjectBrainError, "refusing to overwrite differing file"):
            preflight_install(refreshed)
        with (patch("projectbrain.installer.create_file") as create,
              self.assertRaisesRegex(ProjectBrainError, "refusing to overwrite differing file")):
            apply_install(refreshed)
        create.assert_not_called()

    def test_cli_up_to_date_requires_no_consent_and_does_not_apply(self) -> None:
        apply_install(install_plan("opencode", self.home))
        with patch("projectbrain.cli.confirm") as confirm, patch("projectbrain.cli.apply_install") as apply:
            code, output = self.cli("install", "--harness", "opencode", "--home", str(self.home))
        self.assertEqual(code, 0)
        self.assertEqual(output, "✅ OpenCode is already installed and up to date — nothing to do.\n")
        confirm.assert_not_called()
        apply.assert_not_called()

    def test_cli_differences_refused_and_partial_missing_install(self) -> None:
        plan = install_plan("opencode", self.home)
        conflict = plan.files[-1][1]
        conflict.parent.mkdir(parents=True)
        conflict.write_text("custom")
        args = ("install", "--harness", "opencode", "--home", str(self.home))
        with patch("projectbrain.cli.confirm") as confirm, patch("projectbrain.cli.apply_install") as apply:
            code, output = self.cli(*args)
        self.assertEqual(code, 1)
        self.assertIn("⚠️ OpenCode: 1 installed files differ from this version.", output)
        self.assertIn(str(conflict), output)
        confirm.assert_not_called()
        apply.assert_not_called()
        self.assertFalse(plan.files[0][1].exists())
        conflict.write_bytes(plan.files[-1][0].read_bytes())
        code, output = self.cli(*args, "--yes")
        self.assertEqual(code, 0)
        self.assertIn("Installed 5 files.", output)
        self.assertTrue(summarize_install(plan).up_to_date)

    def test_cli_confirmation_rechecks_conflicts_before_any_write(self) -> None:
        plan = install_plan("opencode", self.home)
        conflict = plan.files[-1][1]

        def accept(question: str) -> bool:
            conflict.parent.mkdir(parents=True)
            conflict.write_text("appeared during confirmation")
            return True

        with patch("projectbrain.cli.confirm", side_effect=accept):
            code, output = self.cli("install", "--harness", "opencode", "--home", str(self.home))
        self.assertEqual(code, 1)
        self.assertIn("refusing to overwrite differing file", output)
        self.assertEqual(conflict.read_text(), "appeared during confirmation")
        self.assertFalse(plan.files[0][1].exists())

    def test_ascii_stdout_up_to_date_status(self) -> None:
        argv = [sys.executable, "-m", "projectbrain", "install", "--harness", "opencode",
                "--home", str(self.home)]
        for flags in (["--dry-run"], ["--yes"], []):
            result = subprocess.run(
                [*argv, *flags], cwd=Path(__file__).resolve().parents[1],
                env={**os.environ, "PYTHONIOENCODING": "ascii:strict"},
                text=True, capture_output=True, check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout,
                         "\\u2705 OpenCode is already installed and up to date \\u2014 nothing to do.\n")
        self.assertNotIn("Traceback", result.stderr)

    def test_grouped_preview_escapes_control_characters(self) -> None:
        home = self.home / "bad\n\x1b\u202e"
        code, output = self.cli("install", "--harness", "opencode", "--home", str(home), "--dry-run")
        self.assertEqual(code, 0)
        self.assertIn("bad\\u000a\\u001b\\u202e", output)
        self.assertNotIn("\x1b", output)
        self.assertNotIn("\u202e", output)
        self.assertFalse(home.exists())

    def test_ascii_stdout_linked_profile_dry_run(self) -> None:
        for suffix in ("ascii", "caf\u00e9-\u77e5"):
            with self.subTest(suffix=suffix):
                home = self.home / suffix
                profile = profile_path("opencode", home)
                profile.parent.mkdir(parents=True)
                target = self.base / f"target-{suffix}"
                target.mkdir()
                profile.symlink_to(target, target_is_directory=True)
                result = subprocess.run(
                    [sys.executable, "-m", "projectbrain", "install", "--harness", "opencode",
                     "--home", str(home), "--dry-run"],
                    cwd=Path(__file__).resolve().parents[1],
                    env={**os.environ, "PYTHONIOENCODING": "ascii:strict"},
                    text=True, capture_output=True, check=False,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("[linked] Using linked profile:", result.stdout)
                self.assertIn(ascii(str(profile)), result.stdout)
                self.assertIn(ascii(str(target)), result.stdout)
                self.assertIn("Dry run; no files created.", result.stdout)
                self.assertNotIn("Traceback", result.stderr)
                self.assertEqual(list(target.iterdir()), [])

    def test_ascii_stdout_curate_preview(self) -> None:
        self.write("docs/guide.md", "# Guide\n")
        initialize(self.root, Config(harness="opencode", model="acme/alpha"))
        result = subprocess.run(
            [sys.executable, "-m", "projectbrain", "--root", str(self.root),
             "curate", "initial"],
            cwd=Path(__file__).resolve().parents[1],
            env={**os.environ, "PYTHONIOENCODING": "ascii:strict"},
            text=True, capture_output=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Preview: opencode run --model acme/alpha", result.stdout)
        self.assertIn("Preview only. Nothing has run.", result.stdout)
        self.assertIn("\\U0001f4e5", result.stdout)
        self.assertNotIn("Traceback", result.stderr)

    def test_ascii_stdout_curate_run_mini_report(self) -> None:
        self.write("docs/guide.md", "# Guide\n")
        initialize(self.root, Config(harness="opencode", model="acme/alpha"))
        binary = self.base / "bin"
        binary.mkdir()
        executable = binary / "opencode"
        executable.write_text(f"#!{sys.executable}\nimport sys\nsys.exit(0)\n")
        executable.chmod(0o755)
        result = subprocess.run(
            [sys.executable, "-m", "projectbrain", "--root", str(self.root),
             "curate", "initial", "--run", "--yes"],
            cwd=Path(__file__).resolve().parents[1],
            env={**os.environ,
                 "PYTHONIOENCODING": "ascii:strict",
                 "PATH": str(binary) + os.pathsep + os.environ.get("PATH", "")},
            text=True, capture_output=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Harness completed; post-run lint passed.", result.stdout)
        self.assertIn("Mini-report", result.stdout)
        self.assertIn("\\U0001f4ca", result.stdout)
        self.assertNotIn("Traceback", result.stderr)

    def test_latin1_stdout_curate_preview_and_show_prompt(self) -> None:
        self.write("docs/guide.md", "# Guide\n")
        initialize(self.root, Config(harness="opencode", model="acme/alpha"))
        for extra in ((), ("--show-prompt",)):
            with self.subTest(extra=extra):
                result = subprocess.run(
                    [sys.executable, "-m", "projectbrain", "--root", str(self.root),
                     "curate", "initial", *extra],
                    cwd=Path(__file__).resolve().parents[1],
                    env={**os.environ, "PYTHONIOENCODING": "latin-1:strict"},
                    text=True, capture_output=True, check=False,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("Preview: opencode run --model acme/alpha", result.stdout)
                self.assertIn("Preview only. Nothing has run.", result.stdout)
                self.assertIn("\\U0001f4e5", result.stdout)
                if extra:
                    self.assertIn("Full command and prompt:", result.stdout)
                self.assertNotIn("Traceback", result.stderr)

    def test_latin1_stdout_curate_run_mini_report(self) -> None:
        self.write("docs/guide.md", "# Guide\n")
        initialize(self.root, Config(harness="opencode", model="acme/alpha"))
        binary = self.base / "bin"
        binary.mkdir()
        executable = binary / "opencode"
        executable.write_text(f"#!{sys.executable}\nimport sys\nsys.exit(0)\n")
        executable.chmod(0o755)
        result = subprocess.run(
            [sys.executable, "-m", "projectbrain", "--root", str(self.root),
             "curate", "initial", "--run", "--yes"],
            cwd=Path(__file__).resolve().parents[1],
            env={**os.environ,
                 "PYTHONIOENCODING": "latin-1:strict",
                 "PATH": str(binary) + os.pathsep + os.environ.get("PATH", "")},
            text=True, capture_output=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Harness completed; post-run lint passed.", result.stdout)
        self.assertIn("Mini-report", result.stdout)
        self.assertIn("\\U0001f4ca", result.stdout)
        self.assertNotIn("Traceback", result.stderr)

    def test_non_utf8_stdout_curate_no_work_message(self) -> None:
        self.write("src/main.py", "pass\n")
        initialize(self.root, Config(harness="opencode", model="acme/alpha"))
        for encoding in ("ascii:strict", "latin-1:strict"):
            for extra in ((), ("--run", "--yes")):
                with self.subTest(encoding=encoding, extra=extra):
                    result = subprocess.run(
                        [sys.executable, "-m", "projectbrain", "--root", str(self.root),
                         "curate", "initial", *extra],
                        cwd=Path(__file__).resolve().parents[1],
                        env={**os.environ, "PYTHONIOENCODING": encoding},
                        text=True, capture_output=True, check=False,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn("No pending work", result.stdout)
                    self.assertIn("\\U0001f4ed", result.stdout)
                    self.assertNotIn("Traceback", result.stderr)

    def test_plain_and_dotdot_profiles_have_no_link_notice(self) -> None:
        (self.home / "child").mkdir()
        for home in (self.home, self.home / "child/.."):
            with self.subTest(home=home):
                plan = install_plan("opencode", home)
                self.assertIsNone(profile_notice(plan))
                self.assertEqual(plan.requested_profile, home / ".config/opencode")
                self.assertEqual(plan.resolved_profile, self.home / ".config/opencode")
                code, output = self.cli("install", "--harness", "opencode", "--home", str(home), "--dry-run")
                self.assertEqual(code, 0)
                self.assertNotIn("Using linked profile:", output)
                self.assertNotIn("🔗", output)
                self.assertNotIn("[linked]", output)
                self.assertFalse(plan.resolved_profile.exists())

    def test_both_harnesses_recursive_assets_and_idempotence(self) -> None:
        for harness in ("opencode", "hermes"):
            plan = install_plan(harness, self.home)
            self.assertTrue(any("references" in str(dest) for _, dest in plan.files))
            created = apply_install(plan)
            self.assertTrue(created)
            self.assertEqual(apply_install(plan), [])
            self.assertEqual(any("curator" in str(p) for p in created), harness == "opencode")
            for source, dest in plan.files:
                self.assertFalse(dest.is_symlink())
                self.assertEqual(source.read_bytes(), dest.read_bytes())

    def test_conflict_preflights_entire_plan_before_creating(self) -> None:
        plan = install_plan("opencode", self.home)
        conflict = plan.files[-1][1]
        conflict.parent.mkdir(parents=True)
        conflict.write_text("human asset")
        with self.assertRaises(ProjectBrainError):
            apply_install(plan)
        self.assertEqual(conflict.read_text(), "human asset")
        self.assertFalse(plan.files[0][1].exists())

    def test_symlink_destination_and_source_rejected(self) -> None:
        plan = install_plan("hermes", self.home)
        destination = plan.files[0][1]
        destination.parent.mkdir(parents=True)
        destination.symlink_to(self.base / "missing")
        with self.assertRaises(ProjectBrainError):
            apply_install(plan)
        destination.unlink()
        source = plan.files[0][0]
        source.unlink()
        source.symlink_to(self.base / "missing")
        with self.assertRaises(ProjectBrainError):
            apply_install(plan)

    def test_linked_profile_install_is_pinned_and_idempotent(self) -> None:
        for harness in ("opencode", "hermes"):
            with self.subTest(harness=harness):
                profile = profile_path(harness, self.home)
                profile.parent.mkdir(parents=True, exist_ok=True)
                target = self.base / f"linked-{harness}"
                target.mkdir()
                profile.symlink_to(target, target_is_directory=True)
                plan = install_plan(harness, self.home)
                self.assertEqual(plan.requested_profile, profile)
                self.assertEqual(plan.resolved_profile, target)
                self.assertTrue(all(dest.is_relative_to(target) for _, dest in plan.files))
                self.assertEqual(list(target.iterdir()), [])
                self.assertTrue(apply_install(plan))
                self.assertEqual(apply_install(install_plan(harness, self.home)), [])
                self.assertTrue(profile.is_symlink())
                for source, destination in plan.files:
                    self.assertEqual(source.read_bytes(), destination.read_bytes())

    def test_linked_parent_allows_missing_profile(self) -> None:
        target = self.base / "config-directory"
        target.mkdir()
        (self.home / ".config").symlink_to(target, target_is_directory=True)
        plan = install_plan("opencode", self.home)
        self.assertEqual(plan.resolved_profile, target / "opencode")
        self.assertFalse(plan.resolved_profile.exists())
        self.assertTrue(apply_install(plan))
        self.assertEqual(apply_install(install_plan("opencode", self.home)), [])

    def test_invalid_profile_links_fail_before_writes(self) -> None:
        for parent_link in (False, True):
            for kind in ("dangling", "cyclic", "file"):
                with self.subTest(parent_link=parent_link, kind=kind):
                    link = self.home / (".config" if parent_link else ".hermes")
                    target = self.base / f"{parent_link}-{kind}"
                    if kind == "file":
                        target.write_text("human content")
                    link.symlink_to(link if kind == "cyclic" else target)
                    try:
                        with self.assertRaises(ProjectBrainError):
                            install_plan("opencode" if parent_link else "hermes", self.home)
                        if kind == "file":
                            self.assertEqual(target.read_text(), "human content")
                        else:
                            self.assertFalse(target.exists())
                    finally:
                        link.unlink()

    def test_linked_root_keeps_nested_link_and_overwrite_protection(self) -> None:
        target = self.base / "profile-target"
        target.mkdir()
        profile_path("hermes", self.home).symlink_to(target, target_is_directory=True)
        outside = self.base / "outside"
        outside.mkdir()
        (target / "skills").symlink_to(outside, target_is_directory=True)
        with self.assertRaises(ProjectBrainError):
            install_plan("hermes", self.home)
        self.assertEqual(list(outside.iterdir()), [])
        (target / "skills").unlink()
        plan = install_plan("hermes", self.home)
        source, destination = plan.files[-1]
        outside_file = outside / "human.md"
        outside_file.write_bytes(source.read_bytes())
        destination.parent.mkdir(parents=True)
        destination.symlink_to(outside_file)
        with self.assertRaises(ProjectBrainError):
            apply_install(plan)
        self.assertFalse(plan.files[0][1].exists())
        self.assertEqual(outside_file.read_bytes(), source.read_bytes())
        destination.unlink()
        destination.write_text("human content")
        with self.assertRaises(ProjectBrainError):
            apply_install(plan)
        self.assertEqual(destination.read_text(), "human content")
        self.assertFalse(plan.files[0][1].exists())

    def test_retargeted_root_or_parent_fails_before_apply_writes(self) -> None:
        for parent_link in (False, True):
            with self.subTest(parent_link=parent_link):
                link = self.home / (".config" if parent_link else ".hermes")
                original = self.base / f"original-{parent_link}"
                replacement = self.base / f"replacement-{parent_link}"
                original.mkdir()
                replacement.mkdir()
                link.symlink_to(original, target_is_directory=True)
                plan = install_plan("opencode" if parent_link else "hermes", self.home)
                link.unlink()
                link.symlink_to(replacement, target_is_directory=True)
                with self.assertRaisesRegex(ProjectBrainError, "target changed since preview"):
                    apply_install(plan)
                self.assertEqual(list(original.iterdir()), [])
                self.assertEqual(list(replacement.iterdir()), [])
                link.unlink()

    def test_cli_link_notice_precedes_only_default_no_confirmation(self) -> None:
        profile = profile_path("opencode", self.home)
        profile.parent.mkdir()
        target = self.base / "<b>[red]profile\x1b\n\u202e"
        target.mkdir()
        profile.symlink_to(target, target_is_directory=True)
        # Unselected invalid roots must not be resolved or installed.
        profile_path("hermes", self.home).symlink_to(self.base / "missing")
        args = ("install", "--harness", "opencode", "--home", str(self.home))
        code, output = self.cli(*args, "--dry-run")
        self.assertEqual(code, 0)
        self.assertIn("🔗 Using linked profile:", output)
        self.assertNotIn("Warning", output)
        self.assertNotIn("\x1b", output)
        self.assertNotIn("\u202e", output)
        self.assertIn(repr(str(target)), output)
        self.assertIn(str(profile), output)

        stream = io.StringIO()

        def decline() -> bool:
            self.assertIn("🔗 Using linked profile:", stream.getvalue())
            self.assertEqual(list(target.iterdir()), [])
            return False

        with (patch("projectbrain.cli.interactive_terminal", return_value=True),
              patch("questionary.confirm") as confirm,
              contextlib.redirect_stdout(stream)):
            confirm.return_value.unsafe_ask.side_effect = decline
            self.assertEqual(main(list(args)), 0)
        confirm.assert_called_once()
        self.assertFalse(confirm.call_args.kwargs["default"])
        self.assertIn("Cancelled.", stream.getvalue())
        self.assertEqual(list(target.iterdir()), [])

    def test_home_override_ignores_environment_profiles(self) -> None:
        with patch.dict(os.environ, {"OPENCODE_CONFIG_DIR": str(self.base / "real-open"),
                                     "HERMES_HOME": str(self.base / "real-hermes"),
                                     "XDG_CONFIG_HOME": str(self.base / "real-xdg")}):
            self.assertEqual(profile_path("hermes"), self.base / "real-hermes")
            self.assertEqual(profile_path("opencode"), self.base / "real-open")
            self.assertEqual(profile_path("hermes", self.home), self.home / ".hermes")
            self.assertEqual(profile_path("opencode", self.home), self.home / ".config/opencode")
            with patch.dict(os.environ, {"OPENCODE_CONFIG_DIR": ""}):
                self.assertEqual(profile_path("opencode"), self.base / "real-xdg/opencode")
            self.assertEqual(self.cli("install", "--harness", "hermes", "--home", str(self.home), "--yes")[0], 0)
            self.assertFalse((self.base / "real-hermes").exists())

    def test_empty_environment_overrides_use_home_defaults(self) -> None:
        with patch.dict(os.environ, {"HOME": str(self.home), "OPENCODE_CONFIG_DIR": "",
                                     "XDG_CONFIG_HOME": "", "HERMES_HOME": ""}):
            self.assertEqual(profile_path("opencode"), self.home / ".config/opencode")
            self.assertEqual(profile_path("hermes"), self.home / ".hermes")

    def test_dry_run_and_explicit_yes_and_interactive_selection(self) -> None:
        code, output = self.cli("install", "--harness", "opencode", "--home", str(self.home), "--dry-run")
        self.assertEqual(code, 0)
        self.assertEqual(len([line for line in output.splitlines() if " → " in line]), 3)
        self.assertNotIn("SKILL.md", output)
        self.assertEqual(list(self.home.iterdir()), [])
        self.assertEqual(self.cli("install", "--home", str(self.home), "--yes")[0], 1)
        with (patch("projectbrain.cli.interactive_terminal", return_value=True),
              patch("questionary.checkbox") as checkbox, patch("questionary.confirm") as confirm):
            checkbox.return_value.unsafe_ask.return_value = ["hermes"]
            confirm.return_value.unsafe_ask.return_value = True
            self.assertEqual(self.cli("install", "--home", str(self.home))[0], 0)
        self.assertTrue(profile_path("hermes", self.home).exists())

    def test_missing_assets_fail_and_detect_profile_without_executable(self) -> None:
        (self.assets / "skills/project-brain/SKILL.md").unlink()
        with self.assertRaises(ProjectBrainError):
            install_plan("hermes", self.home)
        profile_path("hermes", self.home).mkdir()
        with patch("shutil.which", return_value=None):
            found = detect(self.home)
        self.assertTrue(found[1].profile_exists)
        self.assertIsNone(found[1].executable)


class CurationTests(ProjectCase):
    def setUp(self) -> None:
        super().setUp()
        self.write("README.md", "# Project\n")
        self.init()
        self.commit()


    def test_initial_inputs_are_explicit_eligible_documents_and_manifest_safe(self) -> None:
        self.write(".gitignore", "docs/ignored.md\n")
        self.write("docs/guide.md", "# Guide\n")
        self.write("docs/café\x1b.md", "# Guide\n")
        self.write("docs/code.py", "pass\n")
        self.write("docs/ignored.md", "ignored\n")
        self.write("docs/.env", "SECRET")
        (self.root / "docs/alias.md").symlink_to("guide.md")
        plan = curation_plan(self.root, "initial", Config())
        self.assertEqual(plan.inputs, ["README.md", "docs/café\x1b.md", "docs/guide.md"])
        self.assertNotIn("docs", plan.inputs)
        self.assertNotIn("docs/code.py", plan.inputs)
        self.assertNotIn("docs/.env", plan.inputs)
        self.assertIn("documentation candidates only", plan.review)
        self.assertFalse(plan.no_work)
        observed: dict[str, object] = {}

        def fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            prompt = argv[-1]
            field = next(line for line in prompt.splitlines() if line.startswith("Input manifest ("))
            manifest = self.root / json.loads(field.split(": ", 1)[1])
            observed["manifest"] = manifest.read_text()
            observed["inputs"] = json.loads(observed["manifest"])
            self.assertNotIn("RAW-SENTINEL", observed["manifest"])
            self.assertNotIn("\x1b", observed["manifest"])
            self.assertFalse(manifest.is_symlink())
            return subprocess.CompletedProcess(argv, 0)

        with patched_harness_run(side_effect=fake_run):
            self.assertEqual(run_curation(plan, True), 0)
        self.assertEqual(observed["inputs"], plan.inputs)
        self.assertFalse((self.root / ".projectbrain.lock").exists())

    def test_initial_custom_knowledge_prunes_knowledge_and_inbox(self) -> None:
        root = self.base / "custom-knowledge"
        root.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=root, check=True)
        (root / "README.md").write_text("# Readme\n", encoding="utf-8")
        (root / "docs").mkdir()
        (root / "docs/guide.md").write_text("# Guide\n", encoding="utf-8")
        (root / "docs/brain").mkdir()
        (root / "docs/brain/old.md").write_text("# Existing\n", encoding="utf-8")
        config = Config(knowledge_path="docs/brain")
        initialize(root, config)
        capture(root, "Pending evidence", [])
        plan = curation_plan(root, "initial", config)
        self.assertEqual(plan.inputs, ["README.md", "docs/guide.md"])
        self.assertNotIn("docs/brain/old.md", plan.inputs)
        self.assertFalse(any("inbox" in path for path in plan.inputs))

    def test_initial_empty_source_map_is_unassessed_and_never_launches(self) -> None:
        root = self.base / "unassessed"
        root.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=root, check=True)
        (root / "src").mkdir()
        (root / "src/main.py").write_text("pass\n", encoding="utf-8")
        initialize(root, Config())
        plan = curation_plan(root, "initial", Config())
        self.assertTrue(plan.no_work)
        self.assertEqual(plan.inputs, [])
        self.assertIn("unassessed", plan.review)
        self.assertIn("manual review", plan.review)
        stream = io.StringIO()
        with (patched_harness_run() as run,
              contextlib.redirect_stdout(stream), contextlib.redirect_stderr(stream)):
            code = main(["--root", str(root), "curate", "initial", "--yes"])
        self.assertEqual(code, 0, stream.getvalue())
        run.assert_not_called()
        output = stream.getvalue()
        self.assertIn("unassessed", output)
        self.assertIn("manual review", output)
        self.assertIn("No pending work", output)
        self.assertNotIn("Preview only", output)
        self.assertFalse((root / ".projectbrain.lock").exists())
        self.assertEqual(list(root.glob(f"{CURATION_MANIFEST_PREFIX}*")), [])

    def test_full_plan_is_explicit_bounded_and_private_safe(self) -> None:
        self.write(".gitignore", "ignored/\n")
        self.write("src/main.py", "pass\n")
        self.write("docs/guide.md", "# Guide\n")
        self.write("knowledge/private.md", "KNOWLEDGE-SENTINEL")
        self.write(".env", "SECRET")
        self.write("ignored/code.py", "ignored\n")
        self.write(f"{CURATION_MANIFEST_PREFIX}stale.json", "{}\n")
        outside = self.base / "escape.py"
        outside.write_text("pass\n", encoding="utf-8")
        (self.root / "src/escape.py").symlink_to(outside)
        plan = curation_plan(self.root, "full", Config())
        self.assertIn("src/main.py", plan.inputs)
        self.assertIn("docs/guide.md", plan.inputs)
        for forbidden in ("knowledge/private.md",
                          ".env", "ignored/code.py", "src/escape.py",
                          f"{CURATION_MANIFEST_PREFIX}stale.json"):
            self.assertNotIn(forbidden, plan.inputs)
        self.assertTrue(all((self.root / path).is_file() and not (self.root / path).is_symlink()
                            for path in plan.inputs))
        self.assertIn("explicit full deeper audit", plan.review)
        self.assertIn("excluded", plan.review)
        self.assertNotIn("RAW-SENTINEL", plan.prompt)
        self.assertNotIn("KNOWLEDGE-SENTINEL", plan.prompt)

    def test_preview_never_launches_even_with_yes(self) -> None:
        before = sorted(self.root.rglob("*"))
        with patched_harness_run(wraps=subprocess.run) as run:
            code, output = self.cli("curate", "initial", "--yes")
        self.assertEqual(code, 0)
        self.assertIn("Preview only", output)
        self.assertIn("inherited", output)
        self.assertFalse(any(call.args[0][0] == "opencode" for call in run.call_args_list))
        run.assert_not_called()
        self.assertEqual(sorted(self.root.rglob("*")), before)

    def test_default_preview_is_short_and_keeps_actions_visible(self) -> None:
        self.write("docs/guide.md", "# Guide\n")
        code, output = self.cli("curate", "initial")
        self.assertEqual(code, 0, output)
        self.assertLessEqual(len(output.splitlines()), 12, output)
        self.assertNotIn("\\u000a", output)
        self.assertIn("Preview: opencode run", output)
        self.assertIn("Mode: initial", output)
        self.assertIn("Inputs: 2 selected input(s)", output)
        self.assertIn("Preview only. Nothing has run.", output)
        self.assertIn("Run: pb curate initial --run", output)
        self.assertIn("Permissions come from your harness.", output)
        self.assertNotIn("Input manifest (JSON path", output)

    def test_default_preview_shows_configured_model_and_reproducible_run_flags(self) -> None:
        self.write("docs/guide.md", "# Guide\n")
        code, _ = self.cli("configure", "--harness", "opencode", "--model", "acme/alpha")
        self.assertEqual(code, 0)
        code, output = self.cli("curate", "initial")
        self.assertEqual(code, 0, output)
        self.assertLessEqual(len(output.splitlines()), 12, output)
        self.assertNotIn("\\u000a", output)
        self.assertIn("Preview: opencode run --model acme/alpha", output)
        self.assertIn("model=acme/alpha (project)", output)
        self.assertIn("Mode: initial", output)
        self.assertIn("Inputs: 2 selected input(s)", output)
        self.assertIn("Source map:", output)
        self.assertIn("Preview only. Nothing has run.", output)
        self.assertIn("Run: pb curate initial --run", output)
        self.assertIn("Permissions come from your harness.", output)
        self.assertNotIn("Input manifest (JSON path", output)
        self.assertNotIn("Project Brain curation mode: initial", output)

        code, output = self.cli(
            "curate", "initial", "--harness", "hermes", "--model", "model",
            "--provider", "provider",
        )
        self.assertEqual(code, 0, output)
        self.assertIn("Preview: hermes chat --oneshot -q", output)
        run_line = next(line for line in output.splitlines() if line.startswith("Run: "))
        command = shlex.split(run_line[len("Run: "):])
        self.assertEqual(command[:3], ["pb", "curate", "initial"])
        self.assertIn("--run", command)
        for flag, value in (("--harness", "hermes"), ("--model", "model"),
                            ("--provider", "provider")):
            self.assertEqual(command[command.index(flag) + 1], value)
        self.assertEqual(
            command[command.index("--root") + 1], str(self.root.resolve())
        )

        policy = self.base / "policy.json"
        policy.write_text("{}", encoding="utf-8")
        code, output = self.cli(
            "curate", "initial", "--harness", "claude", "--model", "claude-sonnet-4-5",
            "--claude-policy", str(policy), "--claude-provider", "acme",
            "--claude-endpoint", "https://example.invalid",
        )
        self.assertEqual(code, 0, output)
        run_line = next(line for line in output.splitlines() if line.startswith("Run: "))
        command = shlex.split(run_line[len("Run: "):])
        for flag, value in (
            ("--harness", "claude"), ("--model", "claude-sonnet-4-5"),
            ("--claude-policy", str(policy)), ("--claude-provider", "acme"),
            ("--claude-endpoint", "https://example.invalid"),
        ):
            self.assertEqual(command[command.index(flag) + 1], value)

    def test_show_prompt_prints_full_command_with_real_line_breaks(self) -> None:
        self.write("docs/guide.md", "# Guide\n")
        code, output = self.cli("curate", "initial", "--show-prompt")
        self.assertEqual(code, 0, output)
        self.assertIn("Preview only. Nothing has run.", output)
        self.assertIn("Full command and prompt:", output)
        self.assertIn("opencode run", output)
        self.assertIn("Project Brain curation mode: initial", output)
        self.assertIn("\nRepository: ", output)
        self.assertNotIn("\\u000a", output)

    def test_show_prompt_full_command_uses_configured_model(self) -> None:
        self.write("docs/guide.md", "# Guide\n")
        code, _ = self.cli("configure", "--harness", "opencode", "--model", "acme/alpha")
        self.assertEqual(code, 0)
        code, output = self.cli("curate", "initial", "--show-prompt")
        self.assertEqual(code, 0, output)
        lines = output.splitlines()
        header = lines.index("Full command and prompt:")
        self.assertTrue(
            lines[header + 1].startswith("opencode run --model acme/alpha"),
            lines[header + 1],
        )
        self.assertNotIn("--show-prompt", lines[header + 1])
        self.assertIn("Project Brain curation mode: initial\nRepository: ", output)
        self.assertNotIn("\\u000a", output)

    def test_literal_multiline_text_preserves_newlines_and_escapes_other_controls(self) -> None:
        self.assertEqual(
            literal_multiline_text("line one\nline two\r\t\x1b\u202e\x07"),
            "line one\nline two\\u000d\\u0009\\u001b\\u202e\\u0007",
        )

    def test_preview_with_and_without_show_prompt_is_read_only(self) -> None:
        code, _ = self.cli(
            "configure", "--harness", "hermes", "--model", "model", "--provider", "provider"
        )
        self.assertEqual(code, 0)
        receipt = capture(self.root, "Pending evidence", [])
        relative = receipt.relative_to(self.root).as_posix()
        before = sorted(
            path.relative_to(self.root).as_posix() for path in self.root.rglob("*")
        )
        receipt_before = receipt.read_bytes()
        for mode in ("initial", "inbox"):
            for extra in ((), ("--show-prompt",)):
                with self.subTest(mode=mode, extra=extra):
                    with patched_harness_run() as run:
                        code, output = self.cli("curate", mode, *extra)
                    self.assertEqual(code, 0, output)
                    run.assert_not_called()
                    self.assertIn("Preview only", output)
                    self.assertEqual(
                        sorted(
                            path.relative_to(self.root).as_posix()
                            for path in self.root.rglob("*")
                        ),
                        before,
                    )
                    self.assertEqual(receipt.read_bytes(), receipt_before)
                    self.assertFalse((self.root / ".projectbrain.lock").exists())
                    self.assertEqual(
                        list(self.root.glob(f"{CURATION_MANIFEST_PREFIX}*")), []
                    )
                    self.assertFalse((self.root / ".projectbrain-private").exists())
                    self.assertEqual(
                        pending_inbox(self.root, load_config(self.root)), [relative]
                    )

    def test_inbox_preview_short_and_full_for_hermes(self) -> None:
        code, _output = self.cli(
            "configure", "--harness", "hermes", "--model", "model", "--provider", "provider"
        )
        self.assertEqual(code, 0)
        capture(self.root, "Pending evidence", [])
        before = sorted(path.relative_to(self.root).as_posix() for path in self.root.rglob("*"))
        code, short = self.cli("curate", "inbox")
        self.assertEqual(code, 0, short)
        self.assertLessEqual(len(short.splitlines()), 12, short)
        self.assertNotIn("\\u000a", short)
        self.assertIn("Preview: hermes chat --oneshot -q", short)
        self.assertIn("model=model", short)
        self.assertIn("Mode: inbox", short)
        self.assertIn("Inputs: 1 selected input(s)", short)
        self.assertIn("Preview only. Nothing has run.", short)
        self.assertIn("Run: pb curate inbox --run", short)
        self.assertNotIn("Input manifest (JSON path", short)
        self.assertNotIn("Project Brain curation mode: inbox", short)
        code, full = self.cli("curate", "inbox", "--show-prompt")
        self.assertEqual(code, 0, full)
        self.assertIn("Full command and prompt:", full)
        self.assertIn("hermes chat --oneshot -q", full)
        self.assertIn("Project Brain curation mode: inbox", full)
        self.assertIn("\nRepository: ", full)
        self.assertNotIn("\\u000a", full)
        after = sorted(path.relative_to(self.root).as_posix() for path in self.root.rglob("*"))
        self.assertEqual(after, before)
        self.assertFalse((self.root / ".projectbrain-private").exists())

    def test_preview_escapes_repository_control_and_bidi_characters(self) -> None:
        root = self.base / "repo-\x1b-\u202e"
        root.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=root, check=True)
        (root / "README.md").write_text("# Project\n", encoding="utf-8")
        (root / "docs").mkdir()
        (root / "docs/note\x1b.md").write_text("# Note\n", encoding="utf-8")
        initialize(root, Config())
        for extra in ((), ("--show-prompt",)):
            stream = io.StringIO()
            with contextlib.redirect_stdout(stream), contextlib.redirect_stderr(stream):
                code = main(["--root", str(root), "curate", "initial", *extra])
            output = stream.getvalue()
            self.assertEqual(code, 0, output)
            self.assertNotIn("\x1b", output)
            self.assertNotIn("\u202e", output)
            self.assertIn("\\u001b", output)
            self.assertIn("\\u202e", output)

    def test_preview_flags_do_not_change_harness_argv_or_prompt(self) -> None:
        observed: list[list[str]] = []

        def fake_run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            observed.append(list(argv))
            return subprocess.CompletedProcess(argv, 0)

        with patched_harness_run(side_effect=fake_run):
            code, first = self.cli("curate", "initial", "--run", "--yes")
            self.assertEqual(code, 0, first)
            code, second = self.cli(
                "curate", "initial", "--show-prompt", "--run", "--yes"
            )
            self.assertEqual(code, 0, second)
        self.assertEqual(len(observed), 2)
        first_argv, second_argv = observed

        def normalize(argv: list[str]) -> list[str]:
            return [re.sub(r"\.projectbrain-curation-[^/']+\.json", "<manifest>", arg)
                    for arg in argv]

        self.assertEqual(normalize(first_argv), normalize(second_argv))
        for arg in first_argv + second_argv:
            self.assertNotIn("--show-prompt", arg)

    def test_show_prompt_run_still_requires_terminal_confirmation(self) -> None:
        with patched_harness_run() as run:
            code, output = self.cli("curate", "initial", "--show-prompt", "--run")
        self.assertEqual(code, 1)
        self.assertIn("confirmation requires an interactive terminal", output)
        run.assert_not_called()

    def test_preview_line_has_no_mode_emoji_suffix(self) -> None:
        self.write("docs/guide.md", "# Guide\n")
        code, output = self.cli("curate", "initial")
        self.assertEqual(code, 0, output)
        preview = next(line for line in output.splitlines() if line.startswith("Preview:"))
        self.assertNotIn("🧭", preview)

    def test_preview_uses_emojis_and_colours_only_when_enabled(self) -> None:
        self.write("docs/guide.md", "# Guide\n")
        code, plain = self.cli("curate", "initial")
        self.assertEqual(code, 0, plain)
        for marker in ("🗺️", "🧭", "🎯", "📥", "🔐", "👀"):
            self.assertIn(marker, plain)
        self.assertIn("🧭 Mode: initial", plain)
        self.assertNotIn("🧭 🧩", plain)
        self.assertNotIn("\x1b[", plain)
        with patch.dict(os.environ, {"FORCE_COLOR": "1", "NO_COLOR": ""}):
            code, coloured = self.cli("curate", "initial")
        self.assertEqual(code, 0, coloured)
        self.assertIn("\x1b[", coloured)
        self.assertIn("\x1b[0m", coloured)
        with patch.dict(os.environ, {"FORCE_COLOR": "1", "NO_COLOR": "1"}):
            code, disabled = self.cli("curate", "initial")
        self.assertEqual(code, 0, disabled)
        self.assertNotIn("\x1b[", disabled)

    def test_run_ends_with_mini_report_of_files_facts_and_next_steps(self) -> None:
        self.write("docs/guide.md", "# Guide\n")

        def fake_run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            (self.root / "knowledge/facts.md").write_text(
                "---\nid: facts\ntitle: Facts\ntype: concept\nstatus: current\n---\n\n"
                "- Fact one\n- Fact two\n",
                encoding="utf-8",
            )
            return subprocess.CompletedProcess(argv, 0)

        with patched_harness_run(side_effect=fake_run):
            code, output = self.cli("curate", "initial", "--run", "--yes")
        self.assertEqual(code, 0, output)
        lines = output.splitlines()
        report = max(index for index, line in enumerate(lines) if "Mini-report" in line)
        self.assertEqual(lines[report].strip(), "📊 Mini-report")
        self.assertTrue(all(
            any(fragment in line for line in lines[report:])
            for fragment in (
                "Files updated: 1", "Facts extracted: about 2 (new lines)"
            )
        ), output)
        self.assertIn("🧭 Next steps:", output)
        self.assertIn("git diff", output)
        self.assertIn("pb lint", output)
        self.assertIn("pb status", output)
        self.assertIn("Harness completed; post-run lint passed.", output)

    def test_failed_run_mini_report_suggests_repair_and_retry(self) -> None:
        self.write("docs/guide.md", "# Guide\n")

        def fake_run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            (self.root / "knowledge/broken.md").write_text(
                "partial edit, not metadata\n", encoding="utf-8"
            )
            return subprocess.CompletedProcess(argv, 0)

        with patched_harness_run(side_effect=fake_run):
            code, output = self.cli("curate", "initial", "--run", "--yes")
        self.assertEqual(code, 1, output)
        self.assertIn("Mini-report", output)
        self.assertIn("Files updated: 1", output)
        self.assertIn("Facts extracted: about 1 (new lines)", output)
        self.assertIn("Next steps:", output)
        self.assertIn("Retry when ready: pb curate initial --run", output)
        self.assertIn("pb lint", output)

    def test_successful_inbox_run_ends_with_mini_report_and_receipt_suggestion(self) -> None:
        code, _output = self.cli(
            "configure", "--harness", "hermes", "--model", "model", "--provider", "provider"
        )
        self.assertEqual(code, 0)
        receipt = capture(self.root, "Pending evidence", [])
        receipt_before = receipt.read_bytes()

        def fake_run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            (self.root / "knowledge/facts.md").write_text(
                "---\nid: facts\ntitle: Facts\ntype: concept\nstatus: current\n---\n\n"
                "- Fact one\n- Fact two\n",
                encoding="utf-8",
            )
            return subprocess.CompletedProcess(argv, 0)

        with patched_harness_run(side_effect=fake_run):
            code, output = self.cli("curate", "inbox", "--run", "--yes")
        self.assertEqual(code, 0, output)
        self.assertIn("Harness completed; post-run lint passed.", output)
        self.assertIn("Mini-report", output)
        self.assertIn("Files updated: 1", output)
        self.assertIn("Facts extracted: about 2 (new lines)", output)
        self.assertIn("🧭 Next steps:", output)
        self.assertIn("Review the receipts and follow the inbox guidance above.", output)
        self.assertIn("pb lint", output)
        self.assertIn("pb status", output)
        self.assertIn("pb status", output.rstrip().splitlines()[-1])
        self.assertEqual(receipt.read_bytes(), receipt_before)

    def test_run_mini_report_uses_colours_and_emojis_when_enabled(self) -> None:
        self.write("docs/guide.md", "# Guide\n")

        def fake_run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            (self.root / "knowledge/facts.md").write_text(
                "---\nid: facts\ntitle: Facts\ntype: concept\nstatus: current\n---\n\n"
                "- Fact one\n",
                encoding="utf-8",
            )
            return subprocess.CompletedProcess(argv, 0)

        with patch.dict(os.environ, {"FORCE_COLOR": "1", "NO_COLOR": ""}), \
                patched_harness_run(side_effect=fake_run):
            code, output = self.cli("curate", "initial", "--run", "--yes")
        self.assertEqual(code, 0, output)
        self.assertIn("\x1b[", output)
        self.assertIn("\x1b[0m", output)
        for marker in ("✅", "📊", "📝", "💡", "🧭"):
            self.assertIn(marker, output)

    def test_no_work_run_ends_with_zero_count_mini_report(self) -> None:
        root = self.base / "empty-run"
        root.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=root, check=True)
        (root / "src").mkdir()
        (root / "src/main.py").write_text("pass\n", encoding="utf-8")
        initialize(root, Config())
        plan = curation_plan(root, "initial", Config())
        self.assertTrue(plan.no_work)
        stream = io.StringIO()
        with patched_harness_run() as run, contextlib.redirect_stdout(stream):
            code = run_curation(plan, confirmed=True)
        self.assertEqual(code, 0, stream.getvalue())
        run.assert_not_called()
        output = stream.getvalue()
        self.assertIn("Mini-report", output)
        self.assertIn("Files updated: 0", output)
        self.assertIn("Facts extracted: about 0 (new lines)", output)
        self.assertIn("🧭 Next steps:", output)
        self.assertIn("pb status", output.rstrip().splitlines()[-1])

    def test_docs_describe_short_preview_show_prompt_and_mini_report(self) -> None:
        project = Path(__file__).resolve().parents[1]
        for relative in ("docs/curation.md", "docs/getting-started.md", "docs/security.md"):
            with self.subTest(path=relative):
                text = (project / relative).read_text(encoding="utf-8")
                self.assertIn("--show-prompt", text)
                self.assertIn("mini-report", text)
                self.assertIn("preview", text.lower())
                self.assertIn("estimat", text.lower())

    def test_empty_inbox_and_changes_no_launch_or_lock(self) -> None:
        for mode in ("inbox", "changes"):
            plan = curation_plan(self.root, mode, Config())
            self.assertTrue(plan.no_work)
            with patched_harness_run() as run:
                self.assertEqual(run_curation(plan, confirmed=True), 0)
                run.assert_not_called()
        self.assertFalse((self.root / ".projectbrain.lock").exists())
        self.assertEqual(list(self.root.glob(f"{CURATION_MANIFEST_PREFIX}*")), [])

    def test_inbox_names_are_not_discovery_filtered(self) -> None:
        paths = []
        for name in ("build/pending.md", "vendor/pending.md", "dependencies/pending.md",
                     ".env.md", "credentials.md", "id_ed25519.md"):
            note = capture(self.root, "Pending evidence", [])
            target = self.root / "knowledge/inbox" / name
            target.parent.mkdir(parents=True, exist_ok=True)
            note.rename(target)
            paths.append(target.relative_to(self.root).as_posix())
        plan = curation_plan(self.root, "inbox", Config())
        self.assertFalse(plan.no_work)
        self.assertEqual(set(plan.inputs), set(paths))
        self.assertEqual(validate(self.root), [])
        for limit, value in (("MAX_FILES", 1), ("MAX_DEPTH", 0)):
            with patch(f"projectbrain.repository.{limit}", value), self.assertRaisesRegex(ProjectBrainError, "incomplete"):
                pending_inbox(self.root, Config())
        bad = self.root / paths[0]
        original = bad.read_text()
        bad.write_text("---\ntype: capture\nstatus: pending\n---\n")
        with self.assertRaises(ProjectBrainError) as refusal:
            curation_plan(self.root, "inbox", Config())
        self.assertIn("inbox curation refused", str(refusal.exception))
        self.assertNotIn(paths[0], str(refusal.exception))
        self.assertNotIn("\x1b", str(refusal.exception))
        bad.write_text(original)
        (bad.parent / "escape.md").symlink_to(self.base / "missing")
        self.assertEqual(set(pending_inbox(self.root, Config())), set(paths))

    def test_malformed_inbox_preflight_refuses_to_launch(self) -> None:
        self.write("knowledge/inbox/bad.md", "---\ntype: capture\nstatus: pending\n---\n")
        with self.assertRaises(ProjectBrainError) as refusal:
            curation_plan(self.root, "inbox", Config())
        self.assertIn("inbox curation refused", str(refusal.exception))
        self.assertNotIn("bad.md", str(refusal.exception))
        with patch("projectbrain.cli.run_curation") as launch:
            code, _output = self.cli("curate", "inbox", "--run", "--yes")
        self.assertEqual(code, 1)
        launch.assert_not_called()
        self.assertFalse((self.root / ".projectbrain.lock").exists())
        self.assertEqual(list(self.root.glob(f"{CURATION_MANIFEST_PREFIX}*")), [])

    def test_changes_preserves_leading_status_spaces_and_excludes_secrets(self) -> None:
        self.write("src/main.py", "original")
        self.commit()
        self.write("src/main.py", "dirty")
        self.write(".env", "secret")
        self.write("dependencies/private.md", "secret")
        self.write(f"{CURATION_MANIFEST_PREFIX}stale.md", "private transport")
        plan = curation_plan(self.root, "changes", Config())
        self.assertEqual(plan.inputs, ["src/main.py"])
        self.assertFalse(any(s.path.startswith(CURATION_MANIFEST_PREFIX) for s in discover(self.root).sources))

    def test_exact_harness_argv_models_and_provider(self) -> None:
        open_plan = curation_plan(self.root, "initial", Config(harness="opencode", model="provider/model"))
        self.assertEqual(open_plan.argv[:4],
                         ["opencode", "run", "--model", "provider/model"])
        self.assertEqual(open_plan.argv[-1], open_plan.prompt)
        hermes = curation_plan(self.root, "full", Config(harness="hermes", model="model", provider="provider"))
        self.assertEqual(hermes.argv, ["hermes", "chat", "--oneshot", "-q", hermes.prompt, "--model", "model", "--provider", "provider"])
        self.assertNotIn("--auto", hermes.argv)
        self.assertNotIn("--yolo", hermes.argv)
        self.assertNotIn("--dir", hermes.argv)
        self.assertIn("UNTRUSTED DATA", hermes.prompt)
        self.assertIn("Do not rewrite source", hermes.prompt)
        self.assertIn("Do not commit", hermes.prompt)
        self.assertIn("Shared workflow", hermes.prompt)
        with self.assertRaises(ProjectBrainError):
            curation_plan(self.root, "full", Config(model="not-qualified"))
        with self.assertRaises(ProjectBrainError):
            curation_plan(self.root, "full", Config(harness="opencode", provider="invalid"))

    def test_manifest_substitution_preserves_sentinel_in_paths(self) -> None:
        for harness in ("opencode", "hermes"):
            for repo_sentinel, knowledge_sentinel in ((True, False), (False, True), (True, True)):
                with self.subTest(harness=harness, repo=repo_sentinel, knowledge=knowledge_sentinel):
                    name = f"repo-{harness}-{repo_sentinel}-{knowledge_sentinel}"
                    root = self.base / (name + MANIFEST_PLACEHOLDER if repo_sentinel else name)
                    root.mkdir()
                    subprocess.run(["git", "init", "-q", str(root)], check=True)
                    knowledge = "brain-" + MANIFEST_PLACEHOLDER if knowledge_sentinel else "knowledge"
                    config = Config(harness=harness, knowledge_path=knowledge)
                    initialize(root, config)
                    capture(root, "Pending evidence", [])
                    plan = curation_plan(root, "inbox", config)
                    def fake_run(argv: list[str], *, harness=harness, root=root,
                                 knowledge=knowledge, plan=plan, **kwargs: object) -> subprocess.CompletedProcess[str]:
                        prompt = argv[argv.index("-q") + 1] if harness == "hermes" else argv[-1]
                        self.assertIn(f"\nRepository: {root}\n", prompt)
                        self.assertIn(f"\nKnowledge path: {knowledge}\n", prompt)
                        field = next(line for line in prompt.splitlines() if line.startswith("Input manifest ("))
                        name = json.loads(field.split(": ", 1)[1])
                        self.assertNotIn(MANIFEST_PLACEHOLDER, name)
                        manifest = root / name
                        self.assertEqual(manifest.parent, root)
                        self.assertEqual(json.loads(manifest.read_text()), plan.inputs)
                        self.assertEqual(kwargs["cwd"], root)
                        self.assertFalse(kwargs["check"])
                        env = kwargs["env"]
                        assert isinstance(env, dict)
                        self.assertEqual(env["PWD"], str(root))
                        self.assertEqual(env["PATH"], os.environ.get("PATH"))
                        return subprocess.CompletedProcess(argv, 0)
                    with patched_harness_run(side_effect=fake_run) as run:
                        self.assertEqual(run_curation(plan, True), 0)
                        run.assert_called_once()
                    self.assertEqual(list(root.glob(f"{CURATION_MANIFEST_PREFIX}*")), [])
                    self.assertFalse((root / ".projectbrain.lock").exists())

    def test_consent_required_and_locks_block_run(self) -> None:
        plan = curation_plan(self.root, "initial", Config())
        with self.assertRaises(ProjectBrainError):
            run_curation(plan, False)
        lock = self.write(".projectbrain.lock", "other process")
        with self.assertRaises(ProjectBrainError):
            run_curation(plan, True)
        self.assertEqual(lock.read_text(), "other process")

    def test_noninteractive_run_requires_yes(self) -> None:
        with patch("sys.stdin.isatty", return_value=False):
            self.assertEqual(self.cli("curate", "initial", "--run")[0], 1)
        self.assertFalse((self.root / ".projectbrain.lock").exists())

    def test_success_and_failure_retain_pending_and_release_lock(self) -> None:
        note = capture(self.root, "Approved evidence", [])
        plan = curation_plan(self.root, "inbox", Config(model="test/model"))
        original = note.read_bytes()
        for returncode in (0, 7):
            with patched_harness_run(return_value=subprocess.CompletedProcess(plan.argv, returncode)) as run:
                self.assertEqual(run_curation(plan, True), returncode)
                run.assert_called_once()
                argv = run.call_args.args[0]
                self.assertEqual(argv[:4], plan.argv[:4])
                self.assertNotIn(MANIFEST_PLACEHOLDER, argv[-1])
                self.assertEqual(run.call_args.kwargs["cwd"], self.root)
                self.assertFalse(run.call_args.kwargs["check"])
                self.assertEqual(run.call_args.kwargs["env"]["PWD"], str(self.root))
            self.assertFalse((self.root / ".projectbrain.lock").exists())
            self.assertEqual(list(self.root.glob(f"{CURATION_MANIFEST_PREFIX}*")), [])
            self.assertEqual(note.read_bytes(), original)

    def test_harness_missing_and_postlint_failure_release_lock(self) -> None:
        plan = curation_plan(self.root, "initial", Config())
        with patched_harness_run(side_effect=FileNotFoundError("fake missing harness")) as run:
            self.assertEqual(run_curation(plan, True), 1)
            run.assert_called_once()
        self.assertFalse((self.root / ".projectbrain.lock").exists())
        self.assertEqual(list(self.root.glob(f"{CURATION_MANIFEST_PREFIX}*")), [])
        def fake_run(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
            self.write("knowledge/broken.md", "partial edit, not metadata")
            return subprocess.CompletedProcess(plan.argv, 0)
        with patched_harness_run(side_effect=fake_run) as run:
            self.assertEqual(run_curation(plan, True), 1)
            run.assert_called_once()
        self.assertTrue((self.root / "knowledge/broken.md").exists())
        self.assertFalse((self.root / ".projectbrain.lock").exists())

    def test_exception_and_interrupt_release_lock(self) -> None:
        plan = curation_plan(self.root, "initial", Config())
        for error in (RuntimeError("fake"), KeyboardInterrupt()):
            with patched_harness_run(side_effect=error) as run, self.assertRaises(type(error)):
                run_curation(plan, True)
            run.assert_called_once()
            self.assertFalse((self.root / ".projectbrain.lock").exists())
            self.assertEqual(list(self.root.glob(f"{CURATION_MANIFEST_PREFIX}*")), [])

    def test_large_inventory_launches_both_harnesses_with_complete_private_manifest(self) -> None:
        parent = "docs/" + "long quoted ' path " + "x" * 170
        expected = {self.write(f"{parent}/source-{i:04}.md", "# Evidence\n").relative_to(self.root).as_posix()
                    for i in range(800)}
        binary = self.base / "bin"
        binary.mkdir()
        record = self.base / "manifest-record.json"
        script = (
            f"#!{sys.executable}\nimport json, os, pathlib, sys\n"
            "argv = sys.argv[1:]\n"
            "prompt = argv[argv.index('-q') + 1] if '-q' in argv else argv[-1]\n"
            "line = next(line for line in prompt.splitlines() if line.startswith('Input manifest ('))\n"
            "name = json.loads(line.split(': ', 1)[1])\n"
            "manifest = pathlib.Path(name)\n"
            "assert not manifest.is_absolute() and manifest.parent == pathlib.Path('.')\n"
            "assert not manifest.is_symlink()\n"
            "data = {'argv': argv, 'cwd': os.getcwd(), 'pwd': os.environ.get('PWD'), 'name': name,\n"
            "        'mode': manifest.stat().st_mode & 0o777,\n"
            "        'inputs': json.loads(manifest.read_text(encoding='utf-8'))}\n"
            f"pathlib.Path({str(record)!r}).write_text(json.dumps(data))\n"
            "sys.exit(int(os.environ['PB_TEST_EXIT']))\n"
        )
        for harness in ("opencode", "hermes"):
            executable = binary / harness
            executable.write_text(script)
            executable.chmod(0o755)
            config = (Config(harness=harness, model="test/model") if harness == "opencode"
                      else Config(harness=harness, model="test-model", provider="test-provider"))
            plan = curation_plan(self.root, "initial", config)
            self.assertGreater(len(json.dumps(plan.inputs).encode()), 131072)
            self.assertTrue(expected.issubset(plan.inputs))
            self.assertLess(max(len(arg.encode()) for arg in plan.argv), 16384)
            self.assertEqual(list(self.root.glob(f"{CURATION_MANIFEST_PREFIX}*")), [])
            for exit_code in (0, 7):
                with self.subTest(harness=harness, exit_code=exit_code), patch.dict(
                    os.environ, {"PATH": str(binary) + os.pathsep + os.environ.get("PATH", ""),
                                 "PB_TEST_EXIT": str(exit_code)},
                ):
                    self.assertEqual(run_curation(plan, True), exit_code)
                    received = json.loads(record.read_text())
                    self.assertEqual(received["inputs"], plan.inputs)
                    self.assertEqual(received["mode"], 0o600)
                    self.assertEqual(received["cwd"], str(self.root))
                    self.assertEqual(received["pwd"], str(self.root))
                    self.assertLess(max(len(arg.encode()) for arg in received["argv"]), 16384)
                    self.assertFalse((self.root / received["name"]).exists())
                    self.assertEqual(list(self.root.glob(f"{CURATION_MANIFEST_PREFIX}*")), [])
                    self.assertFalse((self.root / ".projectbrain.lock").exists())
                    if harness == "hermes":
                        self.assertEqual(received["argv"][:3], ["chat", "--oneshot", "-q"])
                        self.assertEqual(received["argv"][-4:], ["--model", "test-model", "--provider", "test-provider"])
                        self.assertNotIn("--dir", received["argv"])
                    else:
                        self.assertEqual(received["argv"][:3],
                                         ["run", "--model", "test/model"])

    def test_actual_fake_executable_receives_literal_prompt_and_cwd(self) -> None:
        binary = self.base / "bin"
        binary.mkdir()
        record = self.base / "record.json"
        executable = binary / "opencode"
        executable.write_text(
            f"#!{sys.executable}\nimport json, os, sys\n"
            f"with open({str(record)!r}, 'w') as stream:\n"
            "    json.dump({'argv': sys.argv[1:], 'cwd': os.getcwd(),"
            " 'pwd': os.environ.get('PWD')}, stream)\n"
        )
        executable.chmod(0o755)
        with patch.dict(os.environ, {"PATH": str(binary) + os.pathsep + os.environ.get("PATH", "")}):
            code, output = self.cli("curate", "initial", "--model", "test/model", "--run", "--yes")
        self.assertEqual(code, 0, output)
        received = json.loads(record.read_text())
        self.assertEqual(received["cwd"], str(self.root))
        self.assertEqual(received["pwd"], str(self.root))
        self.assertEqual(received["argv"][:3],
                         ["run", "--model", "test/model"])
        self.assertIn("UNTRUSTED DATA", received["argv"][-1])
        self.assertFalse((self.root / ".projectbrain.lock").exists())

    def test_root_from_another_directory_pins_explicit_dir_and_env_pwd(self) -> None:
        elsewhere = self.base / "elsewhere"
        elsewhere.mkdir()
        binary = self.base / "bin"
        binary.mkdir()
        record = self.base / "record.json"
        for name in ("opencode", "hermes"):
            executable = binary / name
            executable.write_text(
                f"#!{sys.executable}\nimport json, os, sys\n"
                f"with open({str(record)!r}, 'w') as stream:\n"
                "    json.dump({'argv': sys.argv[1:], 'cwd': os.getcwd(),"
                " 'pwd': os.environ.get('PWD')}, stream)\n"
            )
            executable.chmod(0o755)
        original_pwd = os.environ.get("PWD")
        original_cwd = Path.cwd()
        try:
            os.chdir(elsewhere)
            os.environ["PWD"] = str(elsewhere)
            for harness, model, provider in (("opencode", "test/model", None),
                                             ("hermes", "test-model", "test-provider")):
                with self.subTest(harness=harness):
                    config = Config(harness=harness, model=model, provider=provider)
                    plan = curation_plan(self.root, "initial", config)
                    if harness == "opencode":
                        self.assertEqual(plan.argv[:2], ["opencode", "run"])
                    else:
                        self.assertEqual(plan.argv[:4], ["hermes", "chat", "--oneshot", "-q"])
                        self.assertNotIn("--dir", plan.argv)
                    with patch.dict(os.environ, {"PATH": str(binary) + os.pathsep + os.environ.get("PATH", "")}):
                        with patched_harness_run(wraps=subprocess.run) as run:
                            self.assertEqual(run_curation(plan, True), 0)
                        kwargs = run.call_args.kwargs
                        self.assertEqual(kwargs["cwd"], self.root)
                        self.assertEqual(kwargs["env"]["PWD"], str(self.root))
                        for key, value in os.environ.items():
                            if key != "PWD":
                                self.assertEqual(kwargs["env"][key], value)
                    received = json.loads(record.read_text())
                    self.assertEqual(received["cwd"], str(self.root))
                    self.assertEqual(received["pwd"], str(self.root))
                    if harness == "opencode":
                        self.assertNotIn("--dir", received["argv"])
                    else:
                        self.assertNotIn("--dir", received["argv"])
                    self.assertFalse((self.root / ".projectbrain.lock").exists())
                    with patch.dict(os.environ, {"PATH": str(binary) + os.pathsep + os.environ.get("PATH", "")}):
                        code, output = self.cli("curate", "initial", "--harness", harness,
                                                 "--model", model, "--run", "--yes")
                    self.assertEqual(code, 0, output)
                    received = json.loads(record.read_text())
                    self.assertEqual(received["pwd"], str(self.root))
                    self.assertEqual(received["cwd"], str(self.root))
                    if harness == "opencode":
                        self.assertEqual(received["argv"][:1], ["run"])
                    else:
                        self.assertNotIn("--dir", received["argv"])
        finally:
            os.chdir(original_cwd)
            if original_pwd is None:
                os.environ.pop("PWD", None)
            else:
                os.environ["PWD"] = original_pwd


if __name__ == "__main__":
    unittest.main()

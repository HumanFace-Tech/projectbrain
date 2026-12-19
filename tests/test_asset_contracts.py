"""Contracts for the real bundled harness assets.

The installer tests in ``test_projectbrain.py`` replace the asset tree with
patched fixtures. These contracts describe what operators actually install, so
they read the packaged files under ``projectbrain/assets`` directly.
"""

from __future__ import annotations

import json
import re
import tempfile
import tomllib
import unittest
from pathlib import Path

from projectbrain import installer
from projectbrain.validation import STATUSES, TYPES, validate

ASSETS = Path(installer.ASSETS)
CURATOR = ASSETS / "opencode" / "agents" / "project-brain-curator.md"
COMMAND = ASSETS / "opencode" / "commands" / "curate.md"
SKILL = ASSETS / "skills" / "project-brain" / "SKILL.md"
LINTING = ASSETS / "skills" / "project-brain" / "references" / "linting.md"
INGESTION = ASSETS / "skills" / "project-brain" / "references" / "ingestion.md"
PROVENANCE = ASSETS / "skills" / "project-brain" / "references" / "provenance.md"
LINKING = ASSETS / "skills" / "project-brain" / "references" / "linking.md"
SOURCE_CATALOG = ASSETS / "skills" / "project-brain" / "templates" / "source-catalog.md"
CLAUDE_SKILL = ASSETS / "claude" / "skills" / "curate" / "SKILL.md"
CLAUDE_CURATOR = ASSETS / "claude" / "agents" / "project-brain-curator.md"

FRONTMATTER_LINE = re.compile(r"([A-Za-z0-9_.-]+):\s*(.*)")


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def normalized(text: str) -> str:
    """Collapse whitespace so assertions ignore line wrapping."""
    return re.sub(r"\s+", " ", text).strip()


def paragraphs(text: str) -> list[str]:
    return [normalized(part) for part in re.split(r"\n[ \t]*\n", text) if part.strip()]


def scalar(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value.startswith('"') and value.endswith('"'):
        return str(json.loads(value))
    if len(value) >= 2 and value.startswith("'") and value.endswith("'"):
        return value[1:-1].replace("''", "'")
    return value


def frontmatter(text: str) -> dict[str, object]:
    """Parse the flat and one-level-nested frontmatter used by the bundled assets."""
    lines = text.splitlines()
    assert lines and lines[0] == "---", "missing frontmatter block"
    values: dict[str, object] = {}
    parent: str | None = None
    item: dict[str, object] | None = None
    for line in lines[1:]:
        if line == "---":
            return values
        if not line.strip():
            continue
        indented = line[:1].isspace()
        if indented:
            assert parent is not None, f"nested frontmatter without a parent key: {line!r}"
            stripped = line.strip()
            if stripped.startswith("- "):
                block = values[parent]
                if block == {}:
                    block = []
                    values[parent] = block
                assert isinstance(block, list), f"frontmatter key {parent!r} is not a list"
                item = {}
                block.append(item)
                match = FRONTMATTER_LINE.fullmatch(stripped[2:])
                assert match, f"unsupported frontmatter list item: {line!r}"
                key, value = match.groups()
                item[key] = scalar(value)
                continue
            match = FRONTMATTER_LINE.fullmatch(stripped)
            assert match, f"unsupported frontmatter line: {line!r}"
            key, value = match.groups()
            block = values[parent]
            if isinstance(block, list):
                assert item is not None, f"frontmatter list item without a start: {line!r}"
                item[key] = scalar(value)
                continue
            assert isinstance(block, dict), f"frontmatter key {parent!r} is not a mapping"
            block[key] = scalar(value)
            continue
        match = FRONTMATTER_LINE.fullmatch(line)
        assert match, f"unsupported frontmatter line: {line!r}"
        key, value = match.groups()
        if value == "":
            values[key] = {}
            parent = key
            item = None
        else:
            values[key] = scalar(value)
            parent = None
            item = None
    raise AssertionError("unclosed frontmatter block")


def curator_permissions() -> list[dict[str, object]]:
    block = frontmatter(read(CURATOR)).get("permissions")
    assert isinstance(block, list), "curator frontmatter has no permissions list"
    assert all(isinstance(rule, dict) for rule in block)
    return block


class BundledAssetTests(unittest.TestCase):
    def test_contracts_read_the_real_bundle_not_a_fixture(self) -> None:
        for relative in (
            "skills/project-brain/SKILL.md",
            "skills/project-brain/references/curation.md",
            "skills/project-brain/references/ingestion.md",
            "skills/project-brain/references/provenance.md",
            "skills/project-brain/references/linking.md",
            "skills/project-brain/references/linting.md",
            "skills/project-brain/templates/concept.md",
            "skills/project-brain/templates/source-catalog.md",
            "opencode/commands/curate.md",
            "opencode/agents/project-brain.md",
            "opencode/agents/project-brain-curator.md",
            "claude/skills/curate/SKILL.md",
            "claude/agents/project-brain-curator.md",
        ):
            self.assertTrue((ASSETS / relative).is_file(), f"missing bundled asset: {relative}")

    def test_skill_declares_its_name(self) -> None:
        self.assertIn("name: project-brain", read(SKILL))


class CuratorPermissionTests(unittest.TestCase):
    def test_structural_and_web_denies_are_retained(self) -> None:
        permission = curator_permissions()
        rules = {
            (rule.get("action"), rule.get("resource")): rule.get("effect")
            for rule in permission
        }
        for action in ("subagent", "question", "webfetch", "websearch"):
            self.assertEqual(
                rules.get((action, "*")), "deny", f"{action} must stay denied"
            )
        self.assertNotIn("permission", frontmatter(read(CURATOR)))

    def test_no_shell_or_external_directory_override(self) -> None:
        text = read(CURATOR)
        front = frontmatter(text)
        actions = {rule.get("action") for rule in curator_permissions()}
        for key in ("bash", "shell", "external_directory"):
            self.assertNotIn(key, actions, f"{key} must not be overridden")
            self.assertNotIn(key, front, f"{key} must not appear in frontmatter")
        self.assertNotRegex(text, r"(?im)^[ \t]*(bash|shell|external_directory)[ \t]*:")

    def test_no_blanket_allow(self) -> None:
        text = read(CURATOR)
        for rule in curator_permissions():
            self.assertNotEqual(
                rule.get("effect"), "allow", "rules must not be blanket-allowed"
            )
        self.assertNotRegex(text, r"(?im)^[ \t]*permissions?[ \t]*:[ \t]*allow\b")

    def test_denied_tools_are_not_worked_around(self) -> None:
        body = normalized(read(CURATOR).split("---", 2)[-1])
        self.assertIn("Never bypass, work around, or re-request a denied", body)


class ClaudeAssetContractTests(unittest.TestCase):
    def test_thin_skill_declares_its_name_and_delegates_to_the_curator(self) -> None:
        text = read(CLAUDE_SKILL)
        front = frontmatter(text)
        self.assertEqual(front.get("name"), "curate")
        self.assertTrue(front.get("description"))
        body = normalized(text).lower()
        self.assertIn("project-brain-curator", body)
        self.assertIn("shared `project-brain` skill", body)
        self.assertIn("do not duplicate", body)
        self.assertIn("$arguments", body)

    def test_curator_frontmatter_matches_the_claude_agent_shape(self) -> None:
        front = frontmatter(read(CLAUDE_CURATOR))
        self.assertEqual(front.get("name"), "project-brain-curator")
        self.assertTrue(front.get("description"))
        tools = front.get("tools")
        self.assertIsInstance(tools, str)
        parsed_tools = [tool.strip() for tool in tools.split(",")]
        self.assertEqual(
            parsed_tools,
            ["Read", "Glob", "Grep", "Edit", "Write", "Bash"],
        )
        self.assertEqual(front.get("skills"), "[project-brain]")

    def test_native_route_states_its_limits_without_a_sandbox_or_guard_claim(self) -> None:
        skill = normalized(read(CLAUDE_SKILL)).lower()
        curator = normalized(read(CLAUDE_CURATOR)).lower()
        self.assertIn("runs no project brain cli guard, lock", skill)
        self.assertIn("no project brain cli guard or lock", curator)
        for text in (skill, curator):
            with self.subTest(asset="claude"):
                self.assertIn("not a sandbox", text)
                self.assertIn("not inherently protected", text)
                self.assertIn("raw drops", text)
                self.assertIn("private", text)
                self.assertIn("report the count of blocked inputs without file names", text)

    def test_claude_assets_are_covered_by_package_data(self) -> None:
        project = Path(__file__).resolve().parents[1]
        config = tomllib.loads((project / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertIn("assets/**/*", config["tool"]["setuptools"]["package-data"]["projectbrain"])
        package = ASSETS.parent
        packaged = {
            path.relative_to(package).as_posix()
            for path in package.glob("assets/**/*")
            if path.is_file()
        }
        for asset in (CLAUDE_SKILL, CLAUDE_CURATOR):
            with self.subTest(asset=asset.name):
                self.assertIn(asset.relative_to(package).as_posix(), packaged)


class SharedWorkflowContractTests(unittest.TestCase):
    def test_skill_and_command_state_the_empty_inbox_rule(self) -> None:
        for name, path in (("skill", SKILL), ("command", COMMAND)):
            text = normalized(read(path))
            with self.subTest(asset=name):
                self.assertIn(
                    "empty inbox with permitted reads or globbing of the configured inbox path",
                    text,
                )
                self.assertIn("empty inbox means no work", text)
                self.assertIn("make no edits", text)

    def test_skill_and_command_state_the_blocked_validation_rule(self) -> None:
        for name, path in (("skill", SKILL), ("command", COMMAND)):
            text = normalized(read(path)).lower()
            with self.subTest(asset=name):
                self.assertIn("lint tooling is denied or unavailable", text)
                self.assertIn("report exactly what stayed unchecked", text)
                self.assertIn("do not fall back to a shell workaround for the denied command", text)
                self.assertIn("do not hide the blocked validation", text)


class LintFallbackContractTests(unittest.TestCase):
    def setUp(self) -> None:
        self.paragraphs = paragraphs(read(LINTING))

    def fallback_paragraph(self) -> str:
        matches = [part for part in self.paragraphs if "python -m projectbrain lint" in part]
        self.assertEqual(len(matches), 1, "the module fallback must be stated exactly once")
        return matches[0]

    def test_module_fallback_requires_a_missing_executable(self) -> None:
        paragraph = self.fallback_paragraph()
        self.assertIn("pb lint --root .", paragraph)
        self.assertIn("only when", paragraph)
        self.assertIn("missing", paragraph)

    def test_module_fallback_must_not_bypass_a_denied_command(self) -> None:
        paragraph = self.fallback_paragraph().lower()
        self.assertIn("never", paragraph)
        self.assertIn("denied", paragraph)
        self.assertIn("bypass", paragraph)

    def test_lint_results_are_still_recorded(self) -> None:
        text = normalized(read(LINTING)).lower()
        self.assertIn("record exit status and findings", text)
        self.assertIn("do not substitute a promise to lint", text)


class SourceCatalogSchemaTests(unittest.TestCase):
    """The bundled catalog template must produce a lint-clean record."""

    def record_block(self) -> tuple[dict[str, str], str]:
        text = read(SOURCE_CATALOG)
        blocks = re.findall(r"```yaml\n(.*?)```", text, re.DOTALL)
        self.assertEqual(len(blocks), 1, "the template declares one record block")
        fields: dict[str, str] = {}
        for line in blocks[0].splitlines():
            if not line.strip():
                continue
            key, separator, value = line.partition(":")
            self.assertTrue(separator, f"record line is not a field: {line!r}")
            fields[key.strip()] = value.strip()
        body = text.split("```", 2)[2]
        return fields, body

    def test_template_declares_the_lint_required_fields(self) -> None:
        fields, _body = self.record_block()
        for key in ("id", "title", "type", "status"):
            self.assertIn(key, fields)
        self.assertIn(fields["type"], TYPES)
        self.assertIn(fields["status"], STATUSES)

    def test_a_record_built_from_the_template_passes_structural_lint(self) -> None:
        fields, body = self.record_block()
        values = {
            "id": "source-catalog-record-01",
            "title": "Reviewed source record",
            "type": fields["type"],
            "status": fields["status"],
            "kind": "meeting",
            "date": "unknown",
            "participants": fields["participants"],
            "summary": "Sanitized summary of the reviewed evidence.",
        }
        front = "".join(f"{key}: {values[key]}\n" for key in fields)
        record = f"---\n{front}---\n{body}"
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            catalog = root / "knowledge" / "sources"
            catalog.mkdir(parents=True)
            (catalog / "record.md").write_text(record, encoding="utf-8")
            self.assertEqual(validate(root), [])


class SourceCatalogContractTests(unittest.TestCase):
    def test_template_defines_versioned_sanitized_records(self) -> None:
        text = normalized(read(SOURCE_CATALOG)).lower()
        for field in ("id:", "kind:", "date:", "participants:", "summary:", "status:"):
            with self.subTest(field=field):
                self.assertIn(field, text)
        self.assertIn("one sanitized record for reviewed evidence", text)
        self.assertIn("participants: unknown", text)
        self.assertIn("sanitized-stable-catalog-id", text)
        self.assertIn("keep intake identity, content digests, and version transitions in private lifecycle state", text)
        self.assertNotIn("digest:", text)
        self.assertNotIn("stable-intake-id", text)

    def test_claim_anchors_and_evidence_reconciliation_are_defined(self) -> None:
        catalog = normalized(read(SOURCE_CATALOG)).lower()
        ingestion = normalized(read(INGESTION)).lower()
        provenance = normalized(read(PROVENANCE)).lower()
        for text, phrase in (
            (catalog, "stable, record-local heading"),
            (catalog, "keep contradictory claims as separate anchored claims"),
            (catalog, "verified newer evidence covers the same scope"),
            (ingestion, "do not use line numbers"),
            (ingestion, "do not use a duplicate summary as independent confirmation"),
            (provenance, "mark an earlier claim stale only when verified newer evidence"),
        ):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, text)

    def test_catalog_guidance_rejects_raw_text_and_fabricated_provenance(self) -> None:
        catalog = normalized(read(SOURCE_CATALOG)).lower()
        ingestion = normalized(read(INGESTION)).lower()
        provenance = normalized(read(PROVENANCE)).lower()
        linking = normalized(read(LINKING)).lower()
        for text, phrase in (
            (catalog, "do not include intake identifiers, content digests, raw paths"),
            (provenance, "do not fill missing provenance with plausible dates"),
            (ingestion, "omit transcript text, quotations, private details"),
            (provenance, "this guidance does not prove that every record is free of verbatim source text"),
            (linking, "keep private intake identity and content digests out of public catalog records and citations"),
        ):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, text)
        self.assertIn("unknown participants remain unknown", ingestion)
        self.assertIn("do not guess participants", provenance)
        self.assertIn("private lifecycle metadata establishes identity", ingestion)


if __name__ == "__main__":
    unittest.main()

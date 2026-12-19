"""Role contracts for the bundled OpenCode agent assets.

The primary Project Brain agent handles read-only knowledge queries and approved
session capture. The curator is a separate explicit subagent worker used by the
direct ``/curate`` command target, manual CLI curation, or explicit invocation.
These tests read packaged assets only and make no harness, profile, model, or
network calls.
"""

from __future__ import annotations

import json
import re
import tomllib
import unittest
from pathlib import Path

import projectbrain

ASSETS = Path(projectbrain.__file__).parent / "assets"
PRIMARY = ASSETS / "opencode" / "agents" / "project-brain.md"
CURATOR = ASSETS / "opencode" / "agents" / "project-brain-curator.md"
COMMAND = ASSETS / "opencode" / "commands" / "curate.md"

FRONTMATTER_LINE = re.compile(r"([A-Za-z0-9_.-]+):\s*(.*)")


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def normalized(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().lower()


def scalar(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value.startswith('"') and value.endswith('"'):
        return str(json.loads(value))
    if len(value) >= 2 and value.startswith("'") and value.endswith("'"):
        return value[1:-1].replace("''", "'")
    return value


def frontmatter(text: str) -> dict[str, object]:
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
            assert parent is not None, f"nested frontmatter without a parent: {line!r}"
            stripped = line.strip()
            if stripped.startswith("- "):
                block = values[parent]
                if block == {}:
                    block = []
                    values[parent] = block
                assert isinstance(block, list), f"{parent!r} is not a list"
                item = {}
                block.append(item)
                match = FRONTMATTER_LINE.fullmatch(stripped[2:])
                assert match, f"unsupported list item: {line!r}"
                key, value = match.groups()
                item[key] = scalar(value)
                continue
            match = FRONTMATTER_LINE.fullmatch(stripped)
            assert match, f"unsupported frontmatter line: {line!r}"
            key, value = match.groups()
            block = values[parent]
            if isinstance(block, list):
                assert item is not None, f"list field without an item: {line!r}"
                item[key] = scalar(value)
                continue
            assert isinstance(block, dict), f"{parent!r} is not a mapping"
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


def permission_rules(path: Path) -> list[dict[str, object]]:
    block = frontmatter(read(path)).get("permissions")
    assert isinstance(block, list), f"{path.name} has no permissions list"
    assert all(isinstance(rule, dict) for rule in block)
    return block


class OpenCodeRoleAssetTests(unittest.TestCase):
    def test_role_assets_exist_at_packaged_paths(self) -> None:
        self.assertTrue(PRIMARY.is_file(), "missing primary agent asset")
        self.assertTrue(CURATOR.is_file(), "missing curator agent asset")
        self.assertEqual(
            PRIMARY.relative_to(ASSETS).as_posix(),
            "opencode/agents/project-brain.md",
        )
        self.assertEqual(
            CURATOR.relative_to(ASSETS).as_posix(),
            "opencode/agents/project-brain-curator.md",
        )

    def test_roles_use_explicit_v2_modes_and_keep_model_selection_native(self) -> None:
        primary = frontmatter(read(PRIMARY))
        curator = frontmatter(read(CURATOR))
        self.assertEqual(primary.get("mode"), "primary")
        self.assertEqual(curator.get("mode"), "subagent")
        for name, front in (("primary", primary), ("curator", curator)):
            with self.subTest(agent=name):
                self.assertTrue(front.get("description"))
                self.assertNotIn("permission", front)
                self.assertNotIn("model", front)
                self.assertNotIn("variant", front)
        for path in (PRIMARY, CURATOR):
            with self.subTest(asset=path.name):
                self.assertNotIn("--model", read(path))

    def test_permissions_use_ordered_action_resource_effect_rules(self) -> None:
        for path in (PRIMARY, CURATOR):
            with self.subTest(asset=path.name):
                rules = permission_rules(path)
                self.assertTrue(rules)
                for rule in rules:
                    self.assertEqual(
                        set(rule), {"action", "resource", "effect"}
                    )
                    self.assertTrue(rule["action"])
                    self.assertEqual(rule["resource"], "*")
                    self.assertIn(rule["effect"], {"allow", "ask", "deny"})
                    self.assertNotEqual(rule["effect"], "allow")

    def test_curator_denies_nested_agents_questions_and_web(self) -> None:
        rules = {
            rule["action"]: rule["effect"] for rule in permission_rules(CURATOR)
        }
        for action in ("subagent", "question", "webfetch", "websearch"):
            self.assertEqual(rules.get(action), "deny", f"{action} must stay denied")

    def test_primary_denies_worker_dispatch_and_web(self) -> None:
        rules = {
            rule["action"]: rule["effect"] for rule in permission_rules(PRIMARY)
        }
        for action in ("subagent", "webfetch", "websearch"):
            self.assertEqual(rules.get(action), "deny", f"{action} must stay denied")

    def test_no_shell_or_external_directory_override(self) -> None:
        for path in (PRIMARY, CURATOR):
            with self.subTest(asset=path.name):
                text = read(path)
                actions = {rule["action"] for rule in permission_rules(path)}
                self.assertFalse(
                    actions & {"bash", "shell", "external_directory"}
                )
                self.assertNotRegex(
                    text, r"(?im)^[ \t]*(?:bash|shell|external_directory)[ \t]*:"
                )

    def test_curate_command_retains_direct_curator_target(self) -> None:
        command = frontmatter(read(COMMAND))
        self.assertEqual(command.get("agent"), "project-brain-curator")
        self.assertIn("$ARGUMENTS", read(COMMAND))

    def test_manual_routes_and_no_automatic_dispatch_are_explicit(self) -> None:
        primary = normalized(read(PRIMARY))
        curator = normalized(read(CURATOR))
        for name, text in (("primary", primary), ("curator", curator)):
            with self.subTest(agent=name):
                self.assertIn("hermes uses its native `/project-brain mode`", text)
                self.assertIn("pb curate", text)
                self.assertIn("capture", text)
                self.assertIn("dispatch", text)
                self.assertIn("not a sandbox", text)
        self.assertIn(
            "capture alone does not run curation, edit canonical knowledge, "
            "launch an agent, dispatch the curator worker",
            primary,
        )
        self.assertIn("capture never dispatches it automatically", curator)
        self.assertIn("explicit subagent worker", curator)
        self.assertIn("/curate", primary)

    def test_native_limits_state_inherited_access_without_a_sandbox_claim(self) -> None:
        for path in (PRIMARY, CURATOR):
            text = normalized(read(path))
            with self.subTest(asset=path.name):
                self.assertIn("inherits the host permission policy", text)
                self.assertIn("inherited permissions are not a sandbox", text)
                self.assertIn("raw drops, private staged copies, and archived copies", text)
                self.assertIn("report the count of blocked inputs without file names", text)
                self.assertIn("runs no cli guard or lock", text)
                self.assertIn("does not classify the inbox", text)
                self.assertIn("does not check for private storage", text)
                self.assertIn("unguarded and operator-managed", text)
                self.assertIn("never bypass, work around, or re-request a denied", text)
                self.assertIn(
                    "material that appears after any check is still readable, "
                    "so no check here is a boundary",
                    text,
                )

    def test_package_data_covers_the_primary_and_curator_assets(self) -> None:
        project = Path(__file__).resolve().parents[1]
        config = tomllib.loads((project / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertIn("assets/**/*", config["tool"]["setuptools"]["package-data"]["projectbrain"])
        package = ASSETS.parent
        packaged = {
            path.relative_to(package).as_posix()
            for path in package.glob("assets/**/*")
            if path.is_file()
        }
        for asset in (PRIMARY, CURATOR):
            self.assertIn(asset.relative_to(package).as_posix(), packaged)


if __name__ == "__main__":
    unittest.main()

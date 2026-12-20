from __future__ import annotations

import contextlib
import io
from pathlib import Path
from unittest.mock import patch

from test_projectbrain import ProjectCase

from projectbrain import prompts
from projectbrain.cli import parser
from projectbrain.onboarding import guidance_text


class OnboardingSnippetCase(ProjectCase):
    def setUp(self) -> None:
        super().setUp()
        self.agents = self.write("AGENTS.md", "keep project agents\n")
        self.claude_target = self.base / "claude-target.md"
        self.claude_target.write_text("keep claude target\n", encoding="utf-8")
        self.claude = self.root / "CLAUDE.md"
        self.claude.symlink_to(self.claude_target)
        self.home_agents = self.home / "AGENTS.md"
        self.home_agents.write_text("keep home agents\n", encoding="utf-8")
        self.home_claude_target = self.base / "home-claude-target.md"
        self.home_claude_target.write_text("keep home target\n", encoding="utf-8")
        self.home_claude = self.home / "CLAUDE.md"
        self.home_claude.symlink_to(self.home_claude_target)

    def add_claude_assets(self) -> None:
        self.write_asset("claude/skills/curate/SKILL.md", "Curate from Claude Code.\n")
        self.write_asset("claude/agents/project-brain-curator.md", "Claude curator.\n")

    def instruction_state(self) -> dict[str, object]:
        return {
            "agents": self.agents.read_bytes(),
            "claude_is_symlink": self.claude.is_symlink(),
            "claude_link": str(self.claude.readlink()),
            "claude_target": self.claude_target.read_bytes(),
            "home_agents": self.home_agents.read_bytes(),
            "home_claude_is_symlink": self.home_claude.is_symlink(),
            "home_claude_link": str(self.home_claude.readlink()),
            "home_claude_target": self.home_claude_target.read_bytes(),
        }

    def assert_instructions_unchanged(self) -> None:
        self.assertEqual(self.agents.read_text(encoding="utf-8"), "keep project agents\n")
        self.assertTrue(self.claude.is_symlink())
        self.assertEqual(self.claude.readlink(), self.claude_target)
        self.assertEqual(self.claude_target.read_text(encoding="utf-8"), "keep claude target\n")
        self.assertEqual(self.home_agents.read_text(encoding="utf-8"), "keep home agents\n")
        self.assertTrue(self.home_claude.is_symlink())
        self.assertEqual(self.home_claude.readlink(), self.home_claude_target)
        self.assertEqual(
            self.home_claude_target.read_text(encoding="utf-8"),
            "keep home target\n",
        )


class GuidanceTextTests(OnboardingSnippetCase):
    def test_guidance_is_conditional_scoped_and_never_promises_worker(self) -> None:
        text = guidance_text()
        self.assertIn("copy if useful", text)
        self.assertIn("no AGENTS.md, CLAUDE.md, or symlink was changed", text)
        self.assertIn("documented operator opt-in", text)
        self.assertIn("scoped, non-sensitive receipts", text)
        self.assertIn("ask before sensitive, uncertain, or out-of-scope content", text)
        self.assertIn("Receipt opt-in", text)
        self.assertIn("worker opt-in", text)
        self.assertIn("capture alone neither dispatches nor authorizes curation", text)
        self.assertIn("automatic worker dispatch is unavailable", text)
        self.assertIn("Manual fallback", text)
        self.assertIn("pb curate inbox", text)
        self.assertIn("pb --root . curate inbox", text)
        self.assertIn("--run", text)

    def test_guidance_commands_match_the_parser(self) -> None:
        default_root = parser().parse_args(["curate", "inbox"])
        self.assertEqual(default_root.mode, "inbox")
        self.assertFalse(default_root.run)
        global_root = parser().parse_args(["--root", ".", "curate", "inbox"])
        self.assertEqual(global_root.root, Path("."))
        self.assertEqual(global_root.command, "curate")
        self.assertEqual(global_root.mode, "inbox")
        self.assertFalse(global_root.run)
        run = parser().parse_args(["--root", ".", "curate", "inbox", "--run"])
        self.assertTrue(run.run)


class CliOnboardingSnippetTests(OnboardingSnippetCase):
    def install(self, *extra: str) -> tuple[int, str]:
        return self.cli(
            "install", "--harness", "opencode", "--home", str(self.home), *extra
        )

    def test_explicit_install_shows_shared_guidance_without_touching_instructions(self) -> None:
        state = self.instruction_state()
        code, output = self.install("--yes")
        self.assertEqual(code, 0, output)
        self.assertIn("Installed", output)
        self.assertIn(guidance_text(), output)
        self.assertEqual(self.instruction_state(), state)
        self.assert_instructions_unchanged()

    def test_explicit_install_dry_run_and_cancel_show_no_guidance(self) -> None:
        state = self.instruction_state()
        code, output = self.install("--dry-run")
        self.assertEqual(code, 0, output)
        self.assertNotIn("Optional Project Brain guidance", output)
        self.assertNotIn(guidance_text(), output)
        self.assertFalse((self.home / ".config/opencode").exists())
        self.assertEqual(self.instruction_state(), state)

        with patch("projectbrain.cli.confirm", return_value=False):
            code, output = self.install()
        self.assertEqual(code, 0, output)
        self.assertIn("Cancelled.", output)
        self.assertNotIn(guidance_text(), output)
        self.assertFalse((self.home / ".config/opencode").exists())
        self.assertEqual(self.instruction_state(), state)

    def test_explicit_install_up_to_date_is_a_no_op_without_guidance(self) -> None:
        self.assertEqual(self.install("--yes")[0], 0)
        profile = self.home / ".config/opencode"
        before = {
            path: (path.read_bytes(), path.stat().st_mtime_ns)
            for path in profile.rglob("*")
            if path.is_file()
        }
        state = self.instruction_state()
        code, output = self.install("--yes")
        self.assertEqual(code, 0, output)
        self.assertIn("already installed and up to date", output)
        self.assertNotIn(guidance_text(), output)
        self.assertEqual(
            before,
            {
                path: (path.read_bytes(), path.stat().st_mtime_ns)
                for path in profile.rglob("*")
                if path.is_file()
            },
        )
        self.assertEqual(self.instruction_state(), state)

    def test_explicit_claude_dry_run_shows_no_notice(self) -> None:
        self.add_claude_assets()
        code, output = self.cli(
            "install", "--harness", "claude", "--home", str(self.home), "--dry-run"
        )
        self.assertEqual(code, 0, output)
        self.assertIn("Dry run; no files created.", output)
        self.assertNotIn("Native Claude Code: /curate.", output)
        self.assertNotIn("Claude Code CLI curation runs only with an approved --claude-policy binding", output)
        self.assertFalse((self.home / ".claude").exists())

    def test_explicit_init_shows_guidance_without_touching_instructions(self) -> None:
        state = self.instruction_state()
        code, output = self.cli("init")
        self.assertEqual(code, 0, output)
        self.assertIn("Initialized/adopted", output)
        self.assertIn(guidance_text(), output)
        self.assertEqual(self.instruction_state(), state)
        self.assert_instructions_unchanged()


class WizardOnboardingSnippetTests(OnboardingSnippetCase):
    def setUp(self) -> None:
        super().setUp()
        self.output = io.StringIO()
        self.redirect = contextlib.redirect_stdout(self.output)
        self.redirect.__enter__()
        self.addCleanup(self.redirect.__exit__, None, None, None)
        self.select = self.start_prompt("select")
        self.checkbox = self.start_prompt("checkbox")
        self.text = self.start_prompt("text")
        self.confirm = self.start_prompt("confirm")
        self.confirm.return_value.unsafe_ask.return_value = False
        self.catalog = patch(
            "projectbrain.prompts.advertised_models",
            side_effect=AssertionError("unexpected catalog read"),
        )
        self.catalog.start()
        self.addCleanup(self.catalog.stop)

    def start_prompt(self, name: str):
        patcher = patch(f"questionary.{name}")
        result = patcher.start()
        self.addCleanup(patcher.stop)
        return result

    def clear_output(self) -> None:
        self.output.seek(0)
        self.output.truncate(0)

    def test_wizard_install_shows_guidance_and_cancel_and_no_op_do_not(self) -> None:
        state = self.instruction_state()
        self.checkbox.return_value.unsafe_ask.return_value = ["opencode"]
        self.confirm.return_value.unsafe_ask.return_value = False
        self.assertEqual(prompts.install(self.home), 0)
        self.assertIn("Cancelled.", self.output.getvalue())
        self.assertNotIn(guidance_text(), self.output.getvalue())
        self.assertFalse((self.home / ".config/opencode").exists())
        self.assertEqual(self.instruction_state(), state)

        self.clear_output()
        self.confirm.return_value.unsafe_ask.return_value = True
        self.assertEqual(prompts.install(self.home), 0)
        self.assertIn(guidance_text(), self.output.getvalue())
        self.assertNotIn("Native Claude Code: /curate.", self.output.getvalue())
        self.assertEqual(self.instruction_state(), state)
        self.assert_instructions_unchanged()

        profile = self.home / ".config/opencode"
        before = {
            path: (path.read_bytes(), path.stat().st_mtime_ns)
            for path in profile.rglob("*")
            if path.is_file()
        }
        self.clear_output()
        self.confirm.reset_mock()
        self.assertEqual(prompts.install(self.home), 0)
        self.assertIn("already installed and up to date", self.output.getvalue())
        self.assertNotIn(guidance_text(), self.output.getvalue())
        self.confirm.assert_not_called()
        self.assertEqual(
            before,
            {
                path: (path.read_bytes(), path.stat().st_mtime_ns)
                for path in profile.rglob("*")
                if path.is_file()
            },
        )

    def test_wizard_claude_install_prints_notice_only_after_installing(self) -> None:
        self.add_claude_assets()
        state = self.instruction_state()
        self.checkbox.return_value.unsafe_ask.return_value = ["claude"]
        self.confirm.return_value.unsafe_ask.return_value = False
        self.assertEqual(prompts.install(self.home), 0)
        output = self.output.getvalue()
        self.assertIn("Cancelled.", output)
        self.assertNotIn("Native Claude Code: /curate.", output)
        self.assertNotIn("Claude Code CLI curation runs only with an approved --claude-policy binding", output)
        self.assertFalse((self.home / ".claude").exists())
        self.assertEqual(self.instruction_state(), state)

        self.clear_output()
        self.confirm.return_value.unsafe_ask.return_value = True
        self.assertEqual(prompts.install(self.home), 0)
        output = self.output.getvalue()
        self.assertIn("Native Claude Code: /curate.", output)
        self.assertIn("Claude Code CLI curation runs only with an approved --claude-policy "
                      "binding; no harness is launched without it.", output)
        self.assertIn("Select your model in Claude Code before native curation.", output)
        self.assertIn(guidance_text(), output)
        self.assertTrue((self.home / ".claude/skills/curate/SKILL.md").is_file())
        self.assertEqual(self.instruction_state(), state)
        self.assert_instructions_unchanged()

        self.clear_output()
        self.confirm.reset_mock()
        self.assertEqual(prompts.install(self.home), 0)
        output = self.output.getvalue()
        self.assertIn("already installed and up to date", output)
        self.assertNotIn("Native Claude Code: /curate.", output)
        self.assertNotIn("Claude Code CLI curation runs only with an approved --claude-policy binding", output)
        self.assertNotIn(guidance_text(), output)
        self.confirm.assert_not_called()

    def test_wizard_claude_conflict_prints_no_notice(self) -> None:
        self.add_claude_assets()
        profile = self.home / ".claude"
        conflict = profile / "skills/curate/SKILL.md"
        conflict.parent.mkdir(parents=True)
        conflict.write_text("hand-made skill\n", encoding="utf-8")
        self.checkbox.return_value.unsafe_ask.return_value = ["claude"]
        self.confirm.return_value.unsafe_ask.return_value = True
        self.assertEqual(prompts.install(self.home), 1)
        output = self.output.getvalue()
        self.assertIn("Refusing to overwrite differing files", output)
        self.assertNotIn("Native Claude Code: /curate.", output)
        self.assertNotIn("Claude Code CLI curation runs only with an approved --claude-policy binding", output)
        self.assertEqual({path for path in profile.rglob("*") if path.is_file()}, {conflict})
        self.confirm.assert_not_called()

    def test_wizard_mixed_selection_keeps_guidance_and_adds_claude_notice(self) -> None:
        self.add_claude_assets()
        self.checkbox.return_value.unsafe_ask.return_value = ["opencode", "claude"]
        self.confirm.return_value.unsafe_ask.return_value = True
        self.assertEqual(prompts.install(self.home), 0)
        output = self.output.getvalue()
        self.assertIn(guidance_text(), output)
        self.assertIn("Native Claude Code: /curate.", output)
        self.assertIn("Claude Code CLI curation runs only with an approved --claude-policy binding", output)
        self.assertTrue((self.home / ".config/opencode/commands/curate.md").is_file())
        self.assertTrue((self.home / ".claude/skills/curate/SKILL.md").is_file())

    def test_wizard_init_shows_guidance_only_after_success(self) -> None:
        state = self.instruction_state()
        self.text.return_value.unsafe_ask.return_value = "knowledge"
        self.select.return_value.unsafe_ask.side_effect = ["keep", "inherit"]
        self.assertEqual(prompts.init(self.root), 0)
        self.assertIn("Cancelled.", self.output.getvalue())
        self.assertNotIn(guidance_text(), self.output.getvalue())
        self.assertFalse((self.root / "knowledge").exists())
        self.assertEqual(self.instruction_state(), state)

        self.clear_output()
        self.select.return_value.unsafe_ask.side_effect = ["keep", "inherit"]
        self.confirm.return_value.unsafe_ask.return_value = True
        self.assertEqual(prompts.init(self.root), 0)
        self.assertIn("Initialized/adopted", self.output.getvalue())
        self.assertIn(guidance_text(), self.output.getvalue())
        self.assertTrue((self.root / "knowledge/index.md").is_file())
        self.assertEqual(self.instruction_state(), state)
        self.assert_instructions_unchanged()

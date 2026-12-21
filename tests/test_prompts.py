from __future__ import annotations

import asyncio
import builtins
import contextlib
import io
import json
import os
import re
import stat
import sys
import unittest
from unittest.mock import patch

import questionary
from prompt_toolkit.data_structures import Size
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from prompt_toolkit.output.plain_text import PlainTextOutput
from prompt_toolkit.output.vt100 import Vt100_Output
from test_projectbrain import ProjectCase

from projectbrain import prompts
from projectbrain.cli import main, prompt_module
from projectbrain.curation import CLAUDE_CURATION_UNAVAILABLE
from projectbrain.errors import ProjectBrainError
from projectbrain.global_config import (
    Selection,
    UserDefaults,
    load_user_defaults,
    save_user_defaults,
)
from projectbrain.installer import apply_install, install_plan, profile_path
from projectbrain.model_catalog import (
    REASON_AVAILABLE,
    REASON_MISSING,
    ModelCatalog,
)
from projectbrain.repository import CONFIG_NAME, Config, check_config, load_config


class TtyBuffer(io.StringIO):
    """A StringIO that reports itself as a terminal."""

    def isatty(self) -> bool:
        return True


class PromptKeyboardTests(unittest.TestCase):
    def test_real_select_checkbox_confirm_and_cancel(self) -> None:
        with create_pipe_input() as pipe:
            pipe.send_text("\x1b[B\r")
            self.assertEqual(questionary.select("Choose", choices=["one", "two"],
                                                input=pipe, output=DummyOutput()).unsafe_ask(), "two")
            pipe.send_text(" \x1b[B \r")
            self.assertEqual(questionary.checkbox("Choose", choices=["one", "two"],
                                                  input=pipe, output=DummyOutput()).unsafe_ask(), ["one", "two"])
            pipe.send_text("\r")
            self.assertFalse(questionary.confirm("Continue?", default=False,
                                                 input=pipe, output=DummyOutput()).unsafe_ask())
            pipe.send_text("\x03")
            with self.assertRaises(KeyboardInterrupt):
                questionary.select("Choose", choices=["one"], input=pipe,
                                   output=DummyOutput()).unsafe_ask()

    def test_real_inline_output_does_not_enter_alternate_screen(self) -> None:
        stream = io.StringIO()
        output = Vt100_Output(stream, lambda: Size(rows=24, columns=80), term="xterm", enable_cpr=False)
        with create_pipe_input() as pipe:
            pipe.send_text("\x1b[B\r")
            self.assertEqual(questionary.select("Choose", choices=["one", "two"], input=pipe,
                                                output=output).unsafe_ask(), "two")
            pipe.send_text(" \r")
            self.assertEqual(questionary.checkbox("Integrations", choices=["one", "two"], input=pipe,
                                                  output=output).unsafe_ask(), ["one"])
        self.assertIn("Choose", stream.getvalue())
        self.assertNotIn("\x1b[?1049", stream.getvalue())
        self.assertNotIn("\x1b[?1047", stream.getvalue())
        self.assertNotIn("\x1b[?47", stream.getvalue())

    def test_no_color_and_literal_text(self) -> None:
        with patch.dict(os.environ, {"NO_COLOR": "1"}), patch("sys.stdout.isatty", return_value=True):
            self.assertTrue(prompts.no_color())
            self.assertTrue(all(value == "noinherit" for _, value in prompts.style().style_rules))
            with create_pipe_input() as pipe:
                question = questionary.select("Choose", choices=["one"], input=pipe,
                                              output=DummyOutput(), style=prompts.style())
                for token in ("qmark", "question", "answer", "highlighted", "selected"):
                    attrs = question.application.style.get_attrs_for_style_str(f"class:{token}")
                    self.assertFalse(attrs.color)
                    self.assertFalse(attrs.bgcolor)
                    self.assertFalse(attrs.bold)
            stream = io.StringIO()
            with contextlib.redirect_stdout(stream):
                prompts.section("<b>[red]literal</b>\x1b[2J")
                prompts.summary([("Path", "<b>file</b>\n\r\x1b[31m\u202e")])
            self.assertNotIn("\x1b", stream.getvalue())
            self.assertIn("<b>[red]literal</b>\\u001b[2J", stream.getvalue())
            self.assertIn("\\u000a\\u000d\\u001b[31m\\u202e", stream.getvalue())
        with patch.dict(os.environ, {"NO_COLOR": ""}), patch("sys.stdout.isatty", return_value=True):
            self.assertFalse(prompts.no_color())
            self.assertFalse(any(value == "noinherit" for _, value in prompts.style().style_rules))
            self.assertEqual(prompts.style().style_rules[0], ("qmark", "fg:#008787"))
        with patch("sys.stdout.isatty", return_value=False):
            self.assertTrue(all(value == "noinherit" for _, value in prompts.style().style_rules))

    def test_real_nonterminal_prompt_output_has_no_escapes(self) -> None:
        stream = io.StringIO()
        with create_pipe_input() as pipe, patch("sys.stdout.isatty", return_value=False):
            pipe.send_text("\r")
            questionary.select("Choose", choices=["<b>literal</b>"], style=prompts.style(),
                               input=pipe, output=PlainTextOutput(stream)).unsafe_ask()
        self.assertNotIn("\x1b", stream.getvalue())
        self.assertIn("<b>literal</b>", stream.getvalue())

    def test_heading_passes_literal_formatted_tuples(self) -> None:
        with (patch.dict(os.environ, {}, clear=True), patch("sys.stdout.isatty", return_value=True),
              patch("projectbrain.prompts.print_formatted_text") as output):
            prompts.section("<b>literal</b>\x1b")
        self.assertIn("<b>literal</b>\\u001b", output.call_args.args[0][0][1])

    def test_real_pipe_confirm_waits_for_enter_after_yes(self) -> None:
        stream = io.StringIO()
        output = Vt100_Output(stream, lambda: Size(rows=24, columns=80), term="xterm", enable_cpr=False)
        build = questionary.confirm
        with create_pipe_input() as pipe:
            def build_question(message, **kwargs):
                question = build(message, input=pipe, output=output, **kwargs)

                def unsafe_ask(*args, **kwargs):
                    async def scenario():
                        task = asyncio.ensure_future(question.unsafe_ask_async())
                        for _ in range(100):
                            if "Continue" in stream.getvalue():
                                break
                            await asyncio.sleep(0.05)
                        self.assertIn("Continue", stream.getvalue())
                        pipe.send_text("y")
                        done, _ = await asyncio.wait({task}, timeout=1)
                        self.assertFalse(done)
                        pipe.send_text("\r")
                        return await asyncio.wait_for(task, timeout=5)

                    return asyncio.run(scenario())

                question.unsafe_ask = unsafe_ask
                return question

            with patch("questionary.confirm", side_effect=build_question):
                self.assertTrue(prompts.confirm("Continue?"))
        self.assertIn("Yes", stream.getvalue())

    def test_missing_dependency_has_friendly_error(self) -> None:
        original = builtins.__import__

        def missing(name, *args, **kwargs):
            if name == "" and "prompts" in args[2]:
                raise ModuleNotFoundError("missing", name="questionary")
            return original(name, *args, **kwargs)

        with (patch("builtins.__import__", side_effect=missing),
              self.assertRaisesRegex(ProjectBrainError, "Questionary 2.1.1")):
            prompt_module()


class PromptFlowTests(ProjectCase):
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
        # These flows never choose the advertised picker, so no catalog read
        # may reach a real OpenCode installation.
        catalog = patch("projectbrain.prompts.advertised_models",
                        side_effect=AssertionError("unexpected catalog read"))
        catalog.start()
        self.addCleanup(catalog.stop)

    def start_prompt(self, name):
        patcher = patch(f"questionary.{name}")
        result = patcher.start()
        self.addCleanup(patcher.stop)
        return result

    def test_ask_text_escaped_default_returns_raw_unicode_path(self) -> None:
        default = "notes\u202e\u200b"
        self.text.return_value.unsafe_ask.return_value = prompts.literal(default)
        self.assertEqual(prompts.ask_text("Knowledge path", default), default)
        self.assertEqual(self.text.call_args.kwargs["default"], "notes\\u202e\\u200b")
        self.text.return_value.unsafe_ask.return_value = "typed"
        self.assertEqual(prompts.ask_text("Knowledge path", default), "typed")

    def test_init_with_existing_config_preserves_bytes_and_asks_no_text_or_select(self) -> None:
        self.init(Config(harness="hermes", model="local", provider="local-api"))
        before = (self.root / CONFIG_NAME).read_bytes()
        self.confirm.return_value.unsafe_ask.return_value = True
        self.assertEqual(prompts.init(self.root), 0)
        self.text.assert_not_called()
        self.select.assert_not_called()
        self.assertEqual((self.root / CONFIG_NAME).read_bytes(), before)
        self.assertEqual(load_config(self.root),
                         Config(harness="hermes", model="local", provider="local-api"))

    def test_install_both_preflight_and_idempotence(self) -> None:
        self.checkbox.return_value.unsafe_ask.return_value = ["opencode", "hermes"]
        self.confirm.return_value.unsafe_ask.return_value = True
        self.assertEqual(prompts.install(self.home), 0)
        for harness in ("opencode", "hermes"):
            for source, destination in install_plan(harness, self.home).files:
                self.assertEqual(source.read_bytes(), destination.read_bytes())
        self.assertFalse(self.confirm.call_args.kwargs["default"])
        self.confirm.reset_mock()
        with patch("projectbrain.prompts.apply_install") as apply:
            self.assertEqual(prompts.install(self.home), 0)
        apply.assert_not_called()
        self.confirm.assert_not_called()
        self.assertIn("✅ OpenCode is already installed and up to date — nothing to do.",
                      self.output.getvalue())
        self.assertIn("✅ Hermes is already installed and up to date — nothing to do.",
                      self.output.getvalue())

    def test_second_install_conflict_refused_while_first_installs(self) -> None:
        plan = install_plan("hermes", self.home)
        conflict = plan.files[-1][1]
        conflict.parent.mkdir(parents=True)
        conflict.write_text("human content")
        self.checkbox.return_value.unsafe_ask.return_value = ["opencode", "hermes"]
        self.confirm.return_value.unsafe_ask.return_value = True
        self.assertEqual(prompts.install(self.home), 1)
        self.assertTrue(profile_path("opencode", self.home).exists())
        self.assertEqual(conflict.read_text(), "human content")
        self.assertEqual(list(profile_path("hermes", self.home).rglob("*.md")), [conflict])
        self.assertIn("⚠️ Hermes: 1 installed files differ from this version.", self.output.getvalue())
        self.confirm.assert_called_once()

    def test_differing_only_never_confirms_or_writes(self) -> None:
        plan = install_plan("opencode", self.home)
        conflict = plan.files[-1][1]
        conflict.parent.mkdir(parents=True)
        conflict.write_text("custom")
        self.checkbox.return_value.unsafe_ask.return_value = ["opencode"]
        with patch("projectbrain.prompts.apply_install") as apply:
            self.assertEqual(prompts.install(self.home), 1)
        self.confirm.assert_not_called()
        apply.assert_not_called()
        self.assertEqual(conflict.read_text(), "custom")
        self.assertFalse(plan.files[0][1].exists())

    def test_fresh_preview_groups_instead_of_listing_files(self) -> None:
        self.checkbox.return_value.unsafe_ask.return_value = ["opencode"]
        prompts.install(self.home)
        lines = [line for line in self.output.getvalue().splitlines() if " → " in line]
        self.assertEqual(len(lines), 3)
        self.assertLess(len(lines), len(install_plan("opencode", self.home).files))
        self.assertTrue(lines[0].startswith("  skills/project-brain/ → "))
        self.assertIn("(3 files)", lines[0])
        self.assertNotIn("SKILL.md", self.output.getvalue())

    def test_linked_profile_notice_before_single_confirmation_and_decline(self) -> None:
        profile = profile_path("opencode", self.home)
        profile.parent.mkdir()
        target = self.base / "<b>[red]profile\x1b\n\u202e"
        target.mkdir()
        profile.symlink_to(target, target_is_directory=True)
        profile_path("hermes", self.home).symlink_to(self.base / "missing")
        self.checkbox.return_value.unsafe_ask.return_value = ["opencode"]

        def decline() -> bool:
            text = self.output.getvalue()
            self.assertIn("🔗 Using linked profile:", text)
            self.assertIn(str(profile), text)
            self.assertIn(repr(str(target)), text)
            self.assertNotIn("Warning", text)
            self.assertNotIn("\x1b", text)
            self.assertNotIn("\u202e", text)
            self.assertEqual(list(target.iterdir()), [])
            return False

        self.confirm.return_value.unsafe_ask.side_effect = decline
        self.assertEqual(prompts.install(self.home), 0)
        self.confirm.assert_called_once()
        self.assertFalse(self.confirm.call_args.kwargs["default"])
        self.assertEqual(list(target.iterdir()), [])
        self.select.assert_not_called()
        self.text.assert_not_called()

    def test_linked_profile_retargeted_during_confirmation_fails_closed(self) -> None:
        profile = profile_path("hermes", self.home)
        original = self.base / "original-profile"
        replacement = self.base / "replacement-profile"
        original.mkdir()
        replacement.mkdir()
        profile.symlink_to(original, target_is_directory=True)
        self.checkbox.return_value.unsafe_ask.return_value = ["hermes"]

        def accept() -> bool:
            profile.unlink()
            profile.symlink_to(replacement, target_is_directory=True)
            return True

        self.confirm.return_value.unsafe_ask.side_effect = accept
        with self.assertRaisesRegex(ProjectBrainError, "target changed since preview"):
            prompts.install(self.home)
        self.assertEqual(list(original.iterdir()), [])
        self.assertEqual(list(replacement.iterdir()), [])

    def test_plain_dotdot_profile_has_no_link_notice(self) -> None:
        (self.home / "child").mkdir()
        self.checkbox.return_value.unsafe_ask.return_value = ["opencode"]
        self.assertEqual(prompts.install(self.home / "child/.."), 0)
        self.assertNotIn("Using linked profile:", self.output.getvalue())
        self.assertFalse(profile_path("opencode", self.home).exists())

    def test_install_declined_empty_and_interrupted_create_nothing(self) -> None:
        self.checkbox.return_value.unsafe_ask.return_value = ["opencode", "hermes"]
        prompts.install(self.home)
        self.assertEqual(list(self.home.iterdir()), [])
        self.checkbox.return_value.unsafe_ask.return_value = []
        prompts.install(self.home)
        self.confirm.return_value.unsafe_ask.side_effect = EOFError
        self.checkbox.return_value.unsafe_ask.return_value = ["hermes"]
        with self.assertRaises(EOFError):
            prompts.install(self.home)
        self.assertEqual(list(self.home.iterdir()), [])

    def test_detection_choices_truthful_and_literal(self) -> None:
        self.checkbox.return_value.unsafe_ask.return_value = []
        with patch("shutil.which", return_value=None):
            prompts.install(self.home)
        for choice in self.checkbox.call_args.kwargs["choices"]:
            self.assertIn("⬜", choice.title)
            self.assertIn("not found (manual install)", choice.title)
            self.assertNotIn(str(self.home), choice.title)
            self.assertIn(str(self.home), choice.description)

    def test_choice_labels_follow_installed_state(self) -> None:
        self.checkbox.return_value.unsafe_ask.return_value = []
        with patch("shutil.which", return_value="/fake/bin/opencode"):
            prompts.install(self.home)
        choice = self.checkbox.call_args.kwargs["choices"][0]
        self.assertEqual(choice.title, "📦 OpenCode — ready to install (6 files)")
        plan = install_plan("opencode", self.home)
        apply_install(plan)
        prompts.install(self.home)
        choice = self.checkbox.call_args.kwargs["choices"][0]
        self.assertEqual(choice.title, "✅ OpenCode — already installed and up to date")
        for _, path in plan.files[:2]:
            path.write_text("custom")
        prompts.install(self.home)
        choice = self.checkbox.call_args.kwargs["choices"][0]
        self.assertEqual(choice.title, "⚠️ OpenCode — 2 files differ from this version")
        self.assertNotIn(str(self.home), choice.title)

    def test_configure_review_then_save_clears_provider(self) -> None:
        self.init(Config(harness="hermes", model="local", provider="local-api"))
        before = (self.root / CONFIG_NAME).read_bytes()
        self.select.return_value.unsafe_ask.side_effect = ["project", "opencode", "custom"]
        self.text.return_value.unsafe_ask.return_value = "provider/model"

        def accept():
            self.assertEqual((self.root / CONFIG_NAME).read_bytes(), before)
            self.assertIn("Hermes provider will be cleared", self.output.getvalue())
            return True

        self.confirm.return_value.unsafe_ask.side_effect = accept
        prompts.configure(self.root)
        self.assertEqual(load_config(self.root), Config(harness="opencode", model="provider/model"))
        self.assertIn("provider/model", self.output.getvalue())
        harness = self.select.call_args_list[1]
        self.assertEqual(harness.kwargs["default"], "keep")
        self.assertIn("Keep hermes for this scope", harness.kwargs["choices"][0].title)

    def test_configure_declined_or_cancelled_preserves_bytes(self) -> None:
        self.init(Config(harness="hermes", model="local", provider="local-api"))
        before = (self.root / CONFIG_NAME).read_bytes()
        for cancel in (False, KeyboardInterrupt, EOFError):
            self.select.return_value.unsafe_ask.side_effect = ["project", "opencode", "inherit"]
            if cancel:
                self.confirm.return_value.unsafe_ask.side_effect = cancel
                with self.assertRaises(cancel):
                    prompts.configure(self.root)
            else:
                prompts.configure(self.root)
            self.assertEqual((self.root / CONFIG_NAME).read_bytes(), before)

    def test_custom_model_and_hermes_provider_validation_before_save(self) -> None:
        self.init()
        before = (self.root / CONFIG_NAME).read_bytes()
        self.select.return_value.unsafe_ask.side_effect = ["project", "opencode", "custom"]
        self.text.return_value.unsafe_ask.return_value = "invalid"
        with self.assertRaisesRegex(ProjectBrainError, "provider/model"):
            prompts.configure(self.root)
        self.confirm.assert_not_called()
        self.assertEqual((self.root / CONFIG_NAME).read_bytes(), before)
        self.assertEqual(self.cli("configure", "--harness", "opencode", "--model", "invalid")[0], 1)
        self.assertEqual((self.root / CONFIG_NAME).read_bytes(), before)
        self.select.return_value.unsafe_ask.side_effect = ["project", "hermes", "custom"]
        self.text.return_value.unsafe_ask.side_effect = ["local-model", "local-provider"]
        self.confirm.return_value.unsafe_ask.return_value = True
        prompts.configure(self.root)
        self.assertEqual(load_config(self.root), Config(harness="hermes", model="local-model", provider="local-provider"))

    def test_default_harness_and_inherited_model_remain_unset(self) -> None:
        self.init()
        self.select.return_value.unsafe_ask.side_effect = ["project", "keep", "inherit"]
        self.confirm.return_value.unsafe_ask.return_value = True
        prompts.configure(self.root)
        self.assertEqual(load_config(self.root), Config())
        harness = self.select.call_args_list[1]
        self.assertEqual(harness.kwargs["default"], "keep")
        self.assertIn("No harness override in this scope", harness.kwargs["choices"][0].title)
        self.assertIn("provider, cost and endpoint unknown", self.output.getvalue())

    def test_menu_init_can_choose_project_and_knowledge_path(self) -> None:
        self.select.return_value.unsafe_ask.side_effect = ["init", "hermes", "inherit"]
        self.text.return_value.unsafe_ask.side_effect = [str(self.root), "notes", ""]
        self.confirm.return_value.unsafe_ask.return_value = True
        prompts.menu(self.base)
        self.assertEqual(load_config(self.root), Config(knowledge_path="notes", harness="hermes"))
        self.assertTrue((self.root / "notes/index.md").exists())

    def test_menu_outside_git_does_not_initialize_git(self) -> None:
        self.select.return_value.unsafe_ask.return_value = "init"
        self.text.return_value.unsafe_ask.return_value = str(self.base)
        with self.assertRaises(ProjectBrainError):
            prompts.menu(self.base)
        self.assertFalse((self.base / ".git").exists())

    def test_init_declined_creates_nothing(self) -> None:
        self.text.return_value.unsafe_ask.return_value = "notes"
        self.select.return_value.unsafe_ask.side_effect = ["keep", "inherit"]
        prompts.init(self.root)
        self.assertFalse((self.root / CONFIG_NAME).exists())
        self.assertFalse((self.root / "notes").exists())

    def test_curation_empty_or_declined_never_launches(self) -> None:
        self.init()
        with patch("projectbrain.prompts.run_curation") as run:
            self.select.return_value.unsafe_ask.return_value = "inbox"
            prompts.curate(self.root)
            self.confirm.assert_not_called()
            self.select.return_value.unsafe_ask.return_value = "initial"
            prompts.curate(self.root)
            run.assert_not_called()
        self.assertIn("No pending work", self.output.getvalue())
        self.assertIn("Input paths", self.output.getvalue())
        self.assertNotIn("opencode run", self.output.getvalue())
        self.assertNotIn("PROJECT_BRAIN_INPUT_MANIFEST", self.output.getvalue())

    def test_curation_confirm_launches_backend_without_autoapproval(self) -> None:
        self.init(Config(harness="hermes", model="local", provider="local-api"))
        self.write("README.md", "# Project\n")
        self.select.return_value.unsafe_ask.return_value = "full"
        self.confirm.return_value.unsafe_ask.return_value = True
        with patch("projectbrain.prompts.run_curation", return_value=7) as run:
            self.assertEqual(prompts.curate(self.root), 7)
        self.assertEqual(run.call_args.kwargs, {"confirmed": True})
        self.assertEqual(run.call_args.args[0].argv[:3], ["hermes", "chat", "--oneshot"])
        self.assertNotIn("--yes", run.call_args.args[0].argv)
        self.assertIn("local-api", self.output.getvalue())


    def test_init_preview_shows_source_map_and_unassessed_state(self) -> None:
        self.write("src/main.py", "pass\n")
        self.text.return_value.unsafe_ask.return_value = "knowledge"
        self.select.return_value.unsafe_ask.side_effect = ["keep", "inherit"]
        prompts.init(self.root)
        self.assertIn("Source map", self.output.getvalue())
        self.assertIn("documentation candidates only", self.output.getvalue())
        self.assertIn("unassessed", self.output.getvalue())
        self.assertIn("manual review", self.output.getvalue())
        self.assertFalse((self.root / CONFIG_NAME).exists())

    def test_curation_preview_shows_candidate_semantics_without_launch(self) -> None:
        self.init()
        self.write("README.md", "# Project\n")
        self.write("docs/guide.md", "# Guide\n")
        self.select.return_value.unsafe_ask.return_value = "initial"
        with patch("projectbrain.prompts.run_curation") as run:
            prompts.curate(self.root)
        run.assert_not_called()
        self.assertIn("Source map:", self.output.getvalue())
        self.assertIn("documentation candidates only", self.output.getvalue())
        self.assertIn("Input paths", self.output.getvalue())
        self.assertNotIn("opencode run", self.output.getvalue())

    def test_capture_optional_sources_preview_and_confirmation(self) -> None:
        self.init()
        self.text.return_value.unsafe_ask.side_effect = ["Approved <b>literal</b>\x1b", ""]
        prompts.capture_note(self.root)
        self.assertEqual(list((self.root / "knowledge/inbox").glob("capture-*.md")), [])
        self.assertIn("Approved <b>literal</b>\\u001b", self.output.getvalue())
        self.write("README.md", "# Project\n")
        self.text.return_value.unsafe_ask.side_effect = ["Approved summary", "README.md", ""]
        self.confirm.return_value.unsafe_ask.return_value = True
        prompts.capture_note(self.root)
        notes = list((self.root / "knowledge/inbox").glob("capture-*.md"))
        self.assertEqual(len(notes), 1)
        self.assertIn("README.md", notes[0].read_text())

    def test_inspect_human_facts_cli_status_still_json(self) -> None:
        self.init()
        prompts.inspect(self.root)
        self.assertIn("Working tree", self.output.getvalue())
        self.assertIn("no commits", self.output.getvalue())
        self.assertNotIn('"dirty":', self.output.getvalue())
        self.assertIn('"dirty": true', self.cli("status")[1])

    def test_noargs_terminal_dispatch_and_nonterminal_help(self) -> None:
        with patch("projectbrain.prompts.menu", return_value=0) as menu:
            with patch("sys.stdin.isatty", return_value=True), patch("sys.stdout.isatty", return_value=True):
                self.assertEqual(main(["--root", str(self.root)]), 0)
            menu.assert_called_once_with(self.root)
            menu.reset_mock()
            with patch("sys.stdin.isatty", return_value=False):
                code, output = self.cli()
            self.assertEqual(code, 0)
            self.assertIn("usage: pb", output)
            self.assertNotIn("\x1b", output)
            menu.assert_not_called()

    def test_explicit_exit_and_cli_interrupt_return_codes(self) -> None:
        self.select.return_value.unsafe_ask.return_value = "exit"
        self.assertEqual(prompts.menu(self.base), 0)
        self.text.assert_not_called()
        for error in (KeyboardInterrupt, EOFError):
            with (patch("sys.stdin.isatty", return_value=True), patch("sys.stdout.isatty", return_value=True),
                  patch("projectbrain.prompts.menu", side_effect=error),
                  contextlib.redirect_stderr(self.output)):
                code = main(["--root", str(self.root)])
                self.assertEqual(code, 130)
                self.assertIn("cancelled", self.output.getvalue())

    def test_explicit_preview_and_config_flags_do_not_prompt(self) -> None:
        self.init()
        self.assertEqual(self.cli("configure", "--harness", "opencode", "--model", "test/model")[0], 0)
        self.assertEqual(self.cli("curate", "initial")[0], 0)
        self.select.assert_not_called()
        self.confirm.assert_not_called()
        self.assertEqual(main(["--root", str(self.root), "status"]), 0)

    def test_redirected_stdout_blocks_install_configure_and_confirm(self) -> None:
        self.init()
        before = (self.root / CONFIG_NAME).read_bytes()
        with patch("sys.stdin.isatty", return_value=True):
            code, output = self.cli("install")
            self.assertEqual(code, 1)
            self.assertIn("interactive terminal", output)
            code, output = self.cli("configure", "--interactive")
            self.assertEqual(code, 1)
            self.assertIn("interactive terminal", output)
            code, output = self.cli("install", "--harness", "opencode", "--home", str(self.home))
            self.assertEqual(code, 1)
            self.assertIn("confirmation requires an interactive terminal", output)
        self.select.assert_not_called()
        self.text.assert_not_called()
        self.checkbox.assert_not_called()
        self.confirm.assert_not_called()
        self.assertEqual(list(self.home.iterdir()), [])
        self.assertEqual((self.root / CONFIG_NAME).read_bytes(), before)
        self.checkbox.return_value.unsafe_ask.return_value = ["hermes"]
        with patch("sys.stdout", TtyBuffer()), patch("sys.stdin.isatty", return_value=True):
            self.assertEqual(main(["--root", str(self.root), "install", "--home", str(self.home)]), 0)
        self.checkbox.assert_called()
        self.confirm.assert_called()

    def test_check_config_rejects_del_zwsp_and_bidi_in_model_and_provider(self) -> None:
        for character, name in (("\x7f", "U+007F"), ("\u200b", "U+200B"), ("\u202e", "U+202E")):
            with self.subTest(character=name):
                with self.assertRaisesRegex(ProjectBrainError, re.escape(name)):
                    check_config(self.root, Config(harness="opencode", model=f"provider{character}model"))
                with self.assertRaisesRegex(ProjectBrainError, re.escape(name)):
                    check_config(self.root, Config(harness="hermes", model="local-model",
                                                  provider=f"prov{character}vider"))
        self.assertEqual(check_config(self.root, Config(harness="opencode", model="provider/model")).model,
                         "provider/model")

    def test_error_paths_are_literal_and_control_safe(self) -> None:
        with patch("projectbrain.cli.repository_root", side_effect=ProjectBrainError("bad <b>path</b>\x1b[2J\u202e")):
            code, output = self.cli("status")
        self.assertEqual(code, 1)
        self.assertNotIn("\x1b", output)
        self.assertIn("bad <b>path</b>\\u001b[2J\\u202e", output)


class AdvertisedModelPickerTests(ProjectCase):
    """The advertised picker runs against fake catalogs and a fake executable."""

    def setUp(self) -> None:
        super().setUp()
        self.output = io.StringIO()
        self.redirect = contextlib.redirect_stdout(self.output)
        self.redirect.__enter__()
        self.addCleanup(self.redirect.__exit__, None, None, None)
        self.select = self.start_prompt("select")
        self.text = self.start_prompt("text")
        self.confirm = self.start_prompt("confirm")
        self.confirm.return_value.unsafe_ask.return_value = True

    def start_prompt(self, name):
        patcher = patch(f"questionary.{name}")
        result = patcher.start()
        self.addCleanup(patcher.stop)
        return result

    def fake_catalog(self, models=(), *, reason=REASON_AVAILABLE, filtered=0) -> ModelCatalog:
        return ModelCatalog(bool(models), tuple(models), reason, status=0, filtered=filtered)

    def model_menu(self) -> list:
        return self.select.call_args_list[2].kwargs["choices"]

    def test_advertised_model_is_selected_exactly_and_saved(self) -> None:
        self.init()
        catalog = self.fake_catalog(("anthropic/claude-sonnet-4-5", "openai/gpt-4o"))
        with patch("projectbrain.prompts.advertised_models", return_value=catalog) as read:
            self.select.return_value.unsafe_ask.side_effect = [
                "project", "opencode", "advertised", "anthropic/claude-sonnet-4-5",
            ]
            self.assertEqual(prompts.configure(self.root), 0)
        read.assert_called_once_with()
        self.assertEqual(load_config(self.root),
                         Config(harness="opencode", model="anthropic/claude-sonnet-4-5"))
        self.assertIn("anthropic/claude-sonnet-4-5", self.output.getvalue())
        self.assertIn("Advertised OpenCode models: 2 available.", self.output.getvalue())

    def test_catalog_is_not_read_before_the_advertised_action_is_chosen(self) -> None:
        self.init()
        with patch("projectbrain.prompts.advertised_models") as read:
            self.select.return_value.unsafe_ask.side_effect = ["project", "opencode", "inherit"]
            self.assertEqual(prompts.configure(self.root), 0)
        read.assert_not_called()
        self.assertEqual(load_config(self.root), Config(harness="opencode"))
        self.assertEqual([choice.value for choice in self.model_menu()],
                         ["inherit", "advertised", "custom"])

    def test_hermes_never_offers_or_reads_the_catalog(self) -> None:
        self.init()
        with patch("projectbrain.prompts.advertised_models") as read:
            self.select.return_value.unsafe_ask.side_effect = ["project", "hermes", "custom"]
            self.text.return_value.unsafe_ask.side_effect = ["local-model", ""]
            self.assertEqual(prompts.configure(self.root), 0)
        read.assert_not_called()
        self.assertEqual([choice.value for choice in self.model_menu()], ["inherit", "custom"])
        self.assertEqual(load_config(self.root), Config(harness="hermes", model="local-model"))

    def test_inherited_hermes_never_offers_opencode_models(self) -> None:
        self.init()
        user_path = self.root / "fake-home" / ".config" / "projectbrain" / "config.toml"
        save_user_defaults(user_path, UserDefaults(harness="hermes"))
        with patch("projectbrain.prompts.advertised_models") as read:
            self.select.return_value.unsafe_ask.side_effect = ["project", "keep", "custom"]
            self.text.return_value.unsafe_ask.side_effect = ["local-model", ""]
            self.assertEqual(prompts.configure(self.root, user_path=user_path), 0)
        read.assert_not_called()
        self.assertEqual([choice.value for choice in self.model_menu()], ["inherit", "custom"])
        self.assertEqual(load_config(self.root), Config(harness="hermes", model="local-model"))

    def test_unavailable_catalog_keeps_manual_entry_and_names_the_reason(self) -> None:
        self.init()
        catalog = self.fake_catalog(reason=REASON_MISSING)
        with patch("projectbrain.prompts.advertised_models", return_value=catalog):
            self.select.return_value.unsafe_ask.side_effect = ["project", "opencode", "advertised"]
            self.text.return_value.unsafe_ask.return_value = "provider/model"
            self.assertEqual(prompts.configure(self.root), 0)
        self.assertEqual(load_config(self.root), Config(harness="opencode", model="provider/model"))
        self.assertIn("Advertised OpenCode models are unavailable", self.output.getvalue())
        self.assertIn(REASON_MISSING, self.output.getvalue())
        self.assertIn("cannot verify", self.output.getvalue())
        self.assertIn("not verified", self.output.getvalue())

    def test_filtered_catalog_reports_ignored_lines_and_keeps_manual_choice(self) -> None:
        self.init()
        catalog = self.fake_catalog(("provider/model",), filtered=3)
        with patch("projectbrain.prompts.advertised_models", return_value=catalog):
            self.select.return_value.unsafe_ask.side_effect = [
                "project", "opencode", "advertised", "provider/model",
            ]
            self.assertEqual(prompts.configure(self.root), 0)
        self.assertEqual(load_config(self.root), Config(harness="opencode", model="provider/model"))
        self.assertIn("3 advertised line(s) were not valid model IDs and were ignored.",
                      self.output.getvalue())
        advertised = self.select.call_args_list[3].kwargs["choices"]
        self.assertEqual([choice.value for choice in advertised], ["provider/model", "manual-entry"])
        manual = next(choice for choice in advertised if choice.value == "manual-entry")
        self.assertIn("not verified", manual.title)

    def test_manual_choice_is_labeled_unverified(self) -> None:
        self.init()
        with patch("projectbrain.prompts.advertised_models"):
            self.select.return_value.unsafe_ask.side_effect = ["project", "opencode", "custom"]
            self.text.return_value.unsafe_ask.return_value = "provider/model"
            self.assertEqual(prompts.configure(self.root), 0)
        custom = next(choice for choice in self.model_menu() if choice.value == "custom")
        self.assertIn("not verified", custom.title)

    def test_cancelled_advertised_picker_writes_nothing(self) -> None:
        self.init()
        before = (self.root / CONFIG_NAME).read_bytes()
        catalog = self.fake_catalog(("provider/model",))
        with patch("projectbrain.prompts.advertised_models", return_value=catalog):
            self.select.return_value.unsafe_ask.side_effect = [
                "project", "opencode", "advertised", None,
            ]
            with self.assertRaises(KeyboardInterrupt):
                prompts.configure(self.root)
        self.confirm.assert_not_called()
        self.assertEqual((self.root / CONFIG_NAME).read_bytes(), before)

    def test_fake_executable_supplies_the_advertised_ids(self) -> None:
        self.init()
        bin_directory = self.base / "bin"
        bin_directory.mkdir()
        record = self.base / "record.json"
        executable = bin_directory / "opencode"
        executable.write_text(
            f"#!{sys.executable}\n"
            "import json, pathlib, sys\n"
            f"pathlib.Path({str(record)!r}).write_text(json.dumps(sys.argv[1:]))\n"
            "sys.stdout.write('fake/provider-model\\nother/model\\n')\n",
            encoding="utf-8",
        )
        executable.chmod(executable.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        with patch.dict(os.environ, {"PATH": str(bin_directory)}):
            self.select.return_value.unsafe_ask.side_effect = [
                "project", "opencode", "advertised", "fake/provider-model",
            ]
            self.assertEqual(prompts.configure(self.root), 0)
        self.assertEqual(load_config(self.root),
                         Config(harness="opencode", model="fake/provider-model"))
        self.assertEqual(json.loads(record.read_text()), ["models"])

    def test_noninteractive_configure_never_reads_the_catalog(self) -> None:
        self.init()
        with patch("projectbrain.prompts.advertised_models") as read:
            code, _ = self.cli("configure", "--harness", "opencode", "--model", "provider/model")
        self.assertEqual(code, 0)
        read.assert_not_called()
        self.assertEqual(load_config(self.root),
                         Config(harness="opencode", model="provider/model"))

    def test_selected_model_reaches_the_cli_subprocess_exactly(self) -> None:
        self.init()
        self.write("README.md", "# Project\n")
        catalog = self.fake_catalog(("openrouter/Anthropic/claude-3.5-sonnet",))
        with patch("projectbrain.prompts.advertised_models", return_value=catalog):
            self.select.return_value.unsafe_ask.side_effect = [
                "project", "opencode", "advertised", "openrouter/Anthropic/claude-3.5-sonnet",
            ]
            self.assertEqual(prompts.configure(self.root), 0)
        code, output = self.cli("curate", "initial")
        self.assertEqual(code, 0)
        self.assertIn(
            "Preview: opencode run --model openrouter/Anthropic/claude-3.5-sonnet",
            output,
        )

    def test_user_scope_stores_the_advertised_model_outside_the_repository(self) -> None:
        self.init()
        before = (self.root / CONFIG_NAME).read_bytes()
        path = self.base / "user-config.toml"
        catalog = self.fake_catalog(("provider/model",))
        with patch("projectbrain.prompts.advertised_models", return_value=catalog):
            self.select.return_value.unsafe_ask.side_effect = [
                "user", "opencode", "advertised", "provider/model",
            ]
            self.assertEqual(prompts.configure(self.root, user_path=path), 0)
        self.assertEqual(path.read_text(),
                         'version = 1\nharness = "opencode"\nmodel = "provider/model"\n')
        self.assertEqual((self.root / CONFIG_NAME).read_bytes(), before)

    def test_cancelled_setup_creates_no_files(self) -> None:
        self.text.return_value.unsafe_ask.return_value = "knowledge"
        self.select.return_value.unsafe_ask.side_effect = ["keep", None]
        with self.assertRaises(KeyboardInterrupt):
            prompts.init(self.root)
        self.assertFalse((self.root / CONFIG_NAME).exists())
        self.assertFalse((self.root / "knowledge").exists())

    def test_project_hermes_is_not_rebound_when_a_model_is_chosen(self) -> None:
        self.init(Config(harness="hermes", model="local-model", provider="local-api"))
        with patch("projectbrain.prompts.advertised_models") as read:
            self.select.return_value.unsafe_ask.side_effect = ["project", "keep", "custom"]
            self.text.return_value.unsafe_ask.side_effect = ["other-model", "other-api"]
            self.confirm.return_value.unsafe_ask.return_value = True
            self.assertEqual(prompts.configure(self.root), 0)
        read.assert_not_called()
        self.assertEqual([choice.value for choice in self.model_menu()], ["inherit", "custom"])
        self.assertEqual(load_config(self.root),
                         Config(harness="hermes", model="other-model", provider="other-api"))

    def test_user_scope_hermes_is_not_rebound_when_a_model_is_chosen(self) -> None:
        path = self.base / "user-config.toml"
        save_user_defaults(path, UserDefaults(harness="hermes", model="local-model",
                                               provider="local-api"))
        with patch("projectbrain.prompts.advertised_models") as read:
            self.select.return_value.unsafe_ask.side_effect = ["user", "keep", "custom"]
            self.text.return_value.unsafe_ask.side_effect = ["other-model", "other-api"]
            self.confirm.return_value.unsafe_ask.return_value = True
            self.assertEqual(prompts.configure(
                self.root, user_defaults=load_user_defaults(path), user_path=path), 0)
        read.assert_not_called()
        self.assertEqual(load_user_defaults(path),
                         UserDefaults(harness="hermes", model="other-model", provider="other-api"))

    def test_inherited_hermes_with_an_inherited_model_leaves_the_scope_unset(self) -> None:
        self.init()
        user_path = self.base / "user" / "config.toml"
        save_user_defaults(user_path, UserDefaults(harness="hermes", model="user-model",
                                                   provider="user-api"))
        self.select.return_value.unsafe_ask.side_effect = ["project", "keep", "inherit"]
        self.text.return_value.unsafe_ask.return_value = ""
        self.confirm.return_value.unsafe_ask.return_value = True
        self.assertEqual(prompts.configure(self.root, user_path=user_path), 0)
        self.assertEqual(load_config(self.root), Config())
        self.assertEqual(load_user_defaults(user_path).model, "user-model")

    def test_clearing_the_harness_override_names_the_inherited_harness(self) -> None:
        self.init(Config(harness="opencode", model="provider/model"))
        user_path = self.base / "user" / "config.toml"
        save_user_defaults(user_path, UserDefaults(harness="hermes"))
        self.select.return_value.unsafe_ask.side_effect = ["project", "clear", "inherit"]
        self.text.return_value.unsafe_ask.return_value = ""
        self.confirm.return_value.unsafe_ask.return_value = True
        self.assertEqual(prompts.configure(self.root, user_path=user_path), 0)
        choices = self.select.call_args_list[1].kwargs["choices"]
        clear = next(choice for choice in choices if choice.value == "clear")
        self.assertIn("Clear this scope's harness override; inherit hermes", clear.title)
        self.assertEqual(load_config(self.root), Config())

    def test_declining_the_provider_removal_writes_nothing(self) -> None:
        self.init(Config(harness="hermes", model="local", provider="local-api"))
        before = (self.root / CONFIG_NAME).read_bytes()
        self.select.return_value.unsafe_ask.side_effect = ["project", "opencode", "inherit"]
        self.confirm.return_value.unsafe_ask.return_value = False
        self.assertEqual(prompts.configure(self.root), 0)
        self.assertIn("Hermes provider will be cleared", self.output.getvalue())
        self.assertEqual((self.root / CONFIG_NAME).read_bytes(), before)

    def test_cancelled_prompt_exits_130_and_writes_nothing(self) -> None:
        self.init()
        before = (self.root / CONFIG_NAME).read_bytes()
        self.select.return_value.unsafe_ask.side_effect = ["project", "opencode", None]
        with patch("projectbrain.cli.interactive_terminal", return_value=True):
            code, output = self.cli("configure", "--interactive")
        self.assertEqual(code, 130, output)
        self.assertIn("cancelled", output)
        self.assertEqual((self.root / CONFIG_NAME).read_bytes(), before)


class DirectPromptHelperTests(ProjectCase):
    """Direct unit tests for the public prompts.py helpers."""

    def setUp(self) -> None:
        super().setUp()
        self.output = io.StringIO()
        self.redirect = contextlib.redirect_stdout(self.output)
        self.redirect.__enter__()
        self.addCleanup(self.redirect.__exit__, None, None, None)
        self.select = self.start_prompt("select")
        self.text = self.start_prompt("text")
        self.confirm = self.start_prompt("confirm")
        self.confirm.return_value.unsafe_ask.return_value = False
        catalog = patch("projectbrain.prompts.advertised_models",
                        side_effect=AssertionError("unexpected catalog read"))
        catalog.start()
        self.addCleanup(catalog.stop)

    def start_prompt(self, name):
        patcher = patch(f"questionary.{name}")
        result = patcher.start()
        self.addCleanup(patcher.stop)
        return result

    def fake_catalog(self, models=(), *, reason=REASON_AVAILABLE, filtered=0) -> ModelCatalog:
        return ModelCatalog(bool(models), tuple(models), reason, status=0, filtered=filtered)

    def test_effective_selection_prefers_project_file_then_user_defaults(self) -> None:
        missing = self.base / "missing-user.toml"
        config = Config(harness="hermes", model="local", provider="local-api")
        self.assertEqual(
            prompts.effective_selection(config, user_path=missing),
            Selection(harness="hermes", model="local", provider="local-api",
                      harness_source="project", model_source="project",
                      provider_source="project"),
        )
        user_path = self.base / "user-config.toml"
        save_user_defaults(user_path,
                           UserDefaults(harness="hermes", model="user-model", provider="user-api"))
        self.assertEqual(
            prompts.effective_selection(Config(), user_path=user_path),
            Selection(harness="hermes", model="user-model", provider="user-api",
                      harness_source="user", model_source="user", provider_source="user"),
        )

    def test_lower_selection_uses_only_user_defaults(self) -> None:
        missing = self.base / "missing-user.toml"
        self.assertEqual(prompts.lower_selection(missing), Selection())
        user_path = self.base / "user-config.toml"
        save_user_defaults(user_path,
                           UserDefaults(harness="hermes", model="user-model", provider="user-api"))
        self.assertEqual(
            prompts.lower_selection(user_path),
            Selection(harness="hermes", model="user-model", provider="user-api",
                      harness_source="user", model_source="user", provider_source="user"),
        )

    def test_harness_label_names_default_or_harness(self) -> None:
        self.assertEqual(prompts.harness_label(None), "the harness default (OpenCode)")
        self.assertEqual(prompts.harness_label("hermes"), "hermes")

    def test_harness_choices_keep_and_clear_titles(self) -> None:
        inherited = prompts.harness_choices(None, Selection(harness="hermes"))
        self.assertIn("inherit hermes", inherited[0].title)
        self.assertEqual(inherited[0].value, prompts.HARNESS_KEEP)
        self.assertNotIn(prompts.HARNESS_CLEAR, [choice.value for choice in inherited])

        scoped = prompts.harness_choices("hermes", Selection())
        self.assertIn("Keep hermes for this scope", [choice.title for choice in scoped])
        self.assertEqual(scoped[-1].value, prompts.HARNESS_CLEAR)
        self.assertIn("inherit the harness default (OpenCode)", scoped[-1].title)

    def test_choose_harness_returns_override_and_effective_harness(self) -> None:
        self.select.return_value.unsafe_ask.return_value = "keep"
        self.assertEqual(prompts.choose_harness(None, Selection()), (None, "opencode"))
        self.select.return_value.unsafe_ask.return_value = "hermes"
        self.assertEqual(prompts.choose_harness(None, Selection()), ("hermes", "hermes"))
        self.select.return_value.unsafe_ask.return_value = "clear"
        self.assertEqual(
            prompts.choose_harness("hermes", Selection(harness="opencode")),
            (None, "opencode"),
        )
        self.select.return_value.unsafe_ask.return_value = None
        with self.assertRaises(prompts.Cancelled):
            prompts.choose_harness(None, Selection())

    def test_model_choices_depend_on_next_harness(self) -> None:
        opencode = prompts.model_choices("opencode")
        self.assertEqual([choice.value for choice in opencode],
                         ["inherit", "advertised", "custom"])
        for harness in ("hermes", "claude"):
            with self.subTest(harness=harness):
                self.assertEqual([choice.value for choice in prompts.model_choices(harness)],
                                 ["inherit", "custom"])

    def test_advertised_model_choices_lists_catalog_and_manual_entry(self) -> None:
        catalog = self.fake_catalog(("provider/model",))
        choices = prompts.advertised_model_choices(catalog)
        self.assertEqual([choice.value for choice in choices],
                         ["provider/model", "manual-entry"])
        manual = next(choice for choice in choices if choice.value == "manual-entry")
        self.assertIn("not verified", manual.title)

    def test_ask_manual_model_strips_value_and_rejects_blank(self) -> None:
        with patch("projectbrain.prompts.ask_text", return_value="  provider/model  ") as ask:
            self.assertEqual(prompts.ask_manual_model("old/model"), "provider/model")
        ask.assert_called_once()
        self.assertEqual(ask.call_args.args[1], "old/model")
        self.assertIn("was not verified", self.output.getvalue())
        with patch("projectbrain.prompts.ask_text", return_value="   "):
            self.assertIsNone(prompts.ask_manual_model(None))

    def test_choose_advertised_model_selects_manual_or_raises_on_cancel(self) -> None:
        catalog = self.fake_catalog(("provider/model",))
        with patch("projectbrain.prompts.advertised_models", return_value=catalog):
            self.select.return_value.unsafe_ask.return_value = "provider/model"
            self.assertEqual(prompts.choose_advertised_model(None), "provider/model")
            self.select.return_value.unsafe_ask.return_value = "manual-entry"
            self.text.return_value.unsafe_ask.return_value = "typed/model"
            self.assertEqual(prompts.choose_advertised_model(None), "typed/model")
            self.select.return_value.unsafe_ask.return_value = None
            with self.assertRaises(prompts.Cancelled):
                prompts.choose_advertised_model(None)

        unavailable = self.fake_catalog(reason=REASON_MISSING)
        self.select.reset_mock()
        self.output.seek(0)
        self.output.truncate(0)
        with patch("projectbrain.prompts.advertised_models", return_value=unavailable):
            self.text.return_value.unsafe_ask.return_value = "typed/model"
            self.assertEqual(prompts.choose_advertised_model(None), "typed/model")
        self.select.assert_not_called()
        self.assertIn("Advertised OpenCode models are unavailable", self.output.getvalue())
        self.assertIn(REASON_MISSING, self.output.getvalue())

    def test_choose_model_paths_and_cancellation(self) -> None:
        self.select.return_value.unsafe_ask.return_value = "inherit"
        self.assertIsNone(prompts.choose_model("opencode", Config()))
        self.select.return_value.unsafe_ask.return_value = "advertised"
        with patch("projectbrain.prompts.choose_advertised_model",
                   return_value="provider/model") as advertised:
            self.assertEqual(prompts.choose_model("opencode", Config(model="old/model")),
                             "provider/model")
        advertised.assert_called_once_with("old/model")
        self.select.return_value.unsafe_ask.return_value = "custom"
        self.text.return_value.unsafe_ask.return_value = "claude-model"
        self.assertEqual(prompts.choose_model("claude", Config()), "claude-model")
        self.assertIn("bare Claude model name", self.text.call_args.args[0])
        self.text.return_value.unsafe_ask.return_value = "   "
        self.assertIsNone(prompts.choose_model("claude", Config()))
        self.select.return_value.unsafe_ask.return_value = None
        with self.assertRaises(prompts.Cancelled):
            prompts.choose_model("opencode", Config())

    def test_choose_provider_only_prompts_for_hermes(self) -> None:
        self.assertIsNone(prompts.choose_provider("opencode", "scope-api", "user-api"))
        self.text.assert_not_called()

        self.text.return_value.unsafe_ask.return_value = "  local-api  "
        self.assertEqual(prompts.choose_provider("hermes", None, "user-api"), "local-api")
        self.assertIn("inherited: user-api", self.output.getvalue())

        self.text.return_value.unsafe_ask.return_value = "   "
        self.assertIsNone(prompts.choose_provider("hermes", "scope-api", None))
        self.assertIn("Hermes provider in this scope: scope-api", self.output.getvalue())
        self.assertEqual(self.text.call_args.kwargs["default"], "scope-api")

    def test_settings_keep_or_inherit_returns_unchanged_config(self) -> None:
        self.select.return_value.unsafe_ask.side_effect = ["keep", "inherit"]
        self.assertEqual(prompts.settings(self.root, Config()), Config())

    def test_settings_clears_provider_when_switching_to_opencode(self) -> None:
        config = Config(harness="hermes", model="local", provider="local-api")
        self.select.return_value.unsafe_ask.side_effect = ["opencode", "inherit"]
        self.confirm.return_value.unsafe_ask.return_value = False
        self.assertIsNone(prompts.settings(self.root, config))
        self.assertIn("Hermes provider will be cleared", self.output.getvalue())
        self.select.return_value.unsafe_ask.side_effect = ["opencode", "inherit"]
        self.confirm.return_value.unsafe_ask.return_value = True
        self.assertEqual(prompts.settings(self.root, config), Config(harness="opencode"))

    def test_settings_pins_inherited_hermes_when_a_model_is_chosen(self) -> None:
        self.select.return_value.unsafe_ask.side_effect = ["keep", "custom"]
        self.text.return_value.unsafe_ask.side_effect = ["local-model", ""]
        self.assertEqual(
            prompts.settings(self.root, Config(), lower=Selection(harness="hermes")),
            Config(harness="hermes", model="local-model"),
        )

    def test_settings_prints_claude_curation_notice(self) -> None:
        self.select.return_value.unsafe_ask.side_effect = ["claude", "inherit"]
        self.assertEqual(prompts.settings(self.root, Config()), Config(harness="claude"))
        self.assertIn(CLAUDE_CURATION_UNAVAILABLE, self.output.getvalue())

    def test_choose_scope_accepts_project_or_user_and_rejects_other(self) -> None:
        self.select.return_value.unsafe_ask.return_value = "project"
        self.assertEqual(prompts.choose_scope(), "project")
        self.select.return_value.unsafe_ask.return_value = "user"
        self.assertEqual(prompts.choose_scope(), "user")
        for answer in (None, "unknown"):
            self.select.return_value.unsafe_ask.return_value = answer
            with self.assertRaises(prompts.Cancelled):
                prompts.choose_scope()

    def test_review_settings_with_default_and_explicit_selection(self) -> None:
        prompts.review_settings(self.root, Config())
        output = self.output.getvalue()
        self.assertIn("harness default (OpenCode)", output)
        self.assertIn("inherited; provider, cost and endpoint unknown", output)
        output = io.StringIO()
        selection = Selection(harness="hermes", model="local-model", provider="local-api",
                              harness_source="project", model_source="project",
                              provider_source="user")
        with contextlib.redirect_stdout(output):
            prompts.review_settings(self.root, Config(), selection)
        rendered = output.getvalue()
        self.assertIn("hermes (project)", rendered)
        self.assertIn("local-model (project)", rendered)
        self.assertIn("local-api (user)", rendered)


class RealCancellationTests(ProjectCase):
    """Ctrl+C and EOF in the real prompts end the run with status 130."""

    def run_configure(self, keys: list[str]) -> tuple[int, str]:
        """Drive the real prompts, one key per question."""
        stream = io.StringIO()
        build_select = questionary.select
        build_text = questionary.text
        pending = list(keys)

        with create_pipe_input() as pipe:
            def answer(question):
                pipe.send_text(pending.pop(0))
                return question

            def build_select_question(message, **kwargs):
                return answer(build_select(message, input=pipe, output=DummyOutput(), **kwargs))

            def build_text_question(message, **kwargs):
                return answer(build_text(message, input=pipe, output=DummyOutput(), **kwargs))

            with (patch("questionary.select", side_effect=build_select_question),
                  patch("questionary.text", side_effect=build_text_question),
                  patch("projectbrain.cli.interactive_terminal", return_value=True),
                  contextlib.redirect_stdout(stream), contextlib.redirect_stderr(stream)):
                code = main(["--root", str(self.root), "configure"])
        return code, stream.getvalue()

    def test_ctrl_c_in_the_model_picker_exits_130_and_writes_nothing(self) -> None:
        self.init()
        before = (self.root / CONFIG_NAME).read_bytes()
        code, output = self.run_configure(["\r", "\x1b[B\r", "\x03"])
        self.assertEqual(code, 130, output)
        self.assertIn("cancelled", output)
        self.assertEqual((self.root / CONFIG_NAME).read_bytes(), before)

    def test_eof_in_the_provider_prompt_exits_130_and_writes_nothing(self) -> None:
        self.init()
        before = (self.root / CONFIG_NAME).read_bytes()
        code, output = self.run_configure(["\r", "\x1b[B\x1b[B\r", "\r", "\x04"])
        self.assertEqual(code, 130, output)
        self.assertIn("cancelled", output)
        self.assertEqual((self.root / CONFIG_NAME).read_bytes(), before)

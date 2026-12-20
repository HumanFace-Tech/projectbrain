"""Offline tests for Claude harness selection, precedence, and refusal.

Every case uses a synthetic temporary repository and fake homes only. No test
launches Claude, reads a real profile or credentials, contacts a network
endpoint, or makes a model call.
"""

from __future__ import annotations

import contextlib
import io
import os
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

from test_projectbrain import ProjectCase

from projectbrain import prompts
from projectbrain.cli import parser
from projectbrain.curation import curation_plan
from projectbrain.errors import ProjectBrainError
from projectbrain.global_config import (
    Layer,
    UserDefaults,
    global_config_path,
    load_user_defaults,
    resolve_selection,
    save_user_defaults,
)
from projectbrain.repository import (
    CONFIG_NAME,
    CURATION_MANIFEST_PREFIX,
    Config,
    check_config,
    check_selection,
    load_config,
)


class ClaudeSelectionValidationTests(ProjectCase):
    def test_claude_accepts_a_bare_model_and_no_provider(self) -> None:
        self.assertEqual(
            check_selection("claude", "claude-sonnet-4-5", None),
            ("claude", "claude-sonnet-4-5", None),
        )
        self.assertEqual(check_selection("claude", None, None), ("claude", None, None))
        self.assertEqual(
            check_config(self.root, Config(harness="claude", model="claude-sonnet-4-5")),
            Config(harness="claude", model="claude-sonnet-4-5"),
        )

    def test_claude_rejects_a_hermes_provider(self) -> None:
        for provider in ("anthropic", "local"):
            with self.subTest(provider=provider):
                with self.assertRaisesRegex(ProjectBrainError, "provider is Hermes-only"):
                    check_selection("claude", "claude-sonnet-4-5", provider)
                with self.assertRaisesRegex(ProjectBrainError, "provider is Hermes-only"):
                    check_config(
                        self.root,
                        Config(harness="claude", model="claude-sonnet-4-5", provider=provider),
                    )

    def test_claude_model_must_be_a_bare_name_not_a_provider_pair(self) -> None:
        for model in (
            "anthropic/claude-sonnet-4-5",
            "claude sonnet",
            "vendor/claude",
            "claude-sonnet-4-5;rm",
        ):
            with self.subTest(model=model):
                with self.assertRaisesRegex(ProjectBrainError, "bare model name"):
                    check_selection("claude", model, None)
                with self.assertRaisesRegex(ProjectBrainError, "bare model name"):
                    check_config(self.root, Config(harness="claude", model=model))

    def test_opencode_and_hermes_validation_behavior_is_preserved(self) -> None:
        with self.assertRaisesRegex(ProjectBrainError, "OpenCode model requires provider/model"):
            check_selection("opencode", "claude-sonnet-4-5", None)
        with self.assertRaisesRegex(ProjectBrainError, "OpenCode model requires provider/model"):
            check_selection(None, "claude-sonnet-4-5", None)
        self.assertEqual(
            check_selection("opencode", "provider/model", None),
            ("opencode", "provider/model", None),
        )
        self.assertEqual(
            check_selection("hermes", "local-model", "local-provider"),
            ("hermes", "local-model", "local-provider"),
        )
        with self.assertRaisesRegex(ProjectBrainError, "provider is Hermes-only"):
            check_selection("opencode", "provider/model", "local-provider")

    def test_unknown_harness_fails_explicitly(self) -> None:
        for harness in ("other", "Claude", "claude-code", "opencode2"):
            with self.subTest(harness=harness):
                with self.assertRaisesRegex(
                    ProjectBrainError, "harness must be opencode, hermes, or claude"
                ):
                    check_selection(harness, None, None)
                with self.assertRaisesRegex(
                    ProjectBrainError, "harness must be opencode, hermes, or claude"
                ):
                    check_config(self.root, Config(harness=harness))

    def test_unknown_harness_in_a_config_file_is_reported(self) -> None:
        self.init()
        (self.root / CONFIG_NAME).write_text(
            'version = 1\nharness = "mystery"\n', encoding="utf-8"
        )
        with self.assertRaisesRegex(
            ProjectBrainError, "harness must be opencode, hermes, or claude"
        ):
            load_config(self.root)
        code, output = self.cli("curate", "initial")
        self.assertEqual(code, 1, output)
        self.assertIn("harness must be opencode, hermes, or claude", output)

    def test_selection_cli_accepts_claude_and_still_rejects_unknown_harness(self) -> None:
        for command in ("init", "configure", "curate"):
            with self.subTest(command=command):
                args = parser().parse_args([command, "--harness", "claude"])
                self.assertEqual(args.harness, "claude")
        stream = io.StringIO()
        with contextlib.redirect_stderr(stream), self.assertRaises(SystemExit):
            parser().parse_args(["configure", "--harness", "mystery"])
        self.assertIn("invalid choice", stream.getvalue())


class ClaudePrecedenceTests(ProjectCase):
    def test_resolve_selection_rejects_an_unknown_harness_explicitly(self) -> None:
        with self.assertRaisesRegex(
            ProjectBrainError, "harness must be opencode, hermes, or claude"
        ):
            resolve_selection(Layer(harness="other"), Layer(), Layer())

    def test_cli_claude_selection_winning_drops_project_and_user_values(self) -> None:
        chosen = resolve_selection(
            Layer(harness="claude", model="claude-opus-4-1"),
            Layer(harness="hermes", model="project-model", provider="project-api"),
            Layer(harness="claude", model="claude-sonnet-4-5"),
        )
        self.assertEqual(
            (chosen.harness, chosen.model, chosen.provider),
            ("claude", "claude-opus-4-1", None),
        )
        self.assertEqual(
            (chosen.harness_source, chosen.model_source, chosen.provider_source),
            ("cli", "cli", "default"),
        )

    def test_project_claude_does_not_inherit_user_hermes_values(self) -> None:
        chosen = resolve_selection(
            Layer(),
            Layer(harness="claude"),
            Layer(harness="hermes", model="user-model", provider="user-api"),
        )
        self.assertEqual(
            (chosen.harness, chosen.model, chosen.provider),
            ("claude", None, None),
        )
        self.assertEqual(
            (chosen.harness_source, chosen.model_source, chosen.provider_source),
            ("project", "default", "default"),
        )

    def test_user_claude_default_applies_when_higher_layers_select_nothing(self) -> None:
        chosen = resolve_selection(
            Layer(),
            Layer(),
            Layer(harness="claude", model="claude-sonnet-4-5"),
        )
        self.assertEqual(
            (chosen.harness, chosen.model, chosen.provider),
            ("claude", "claude-sonnet-4-5", None),
        )
        self.assertEqual(
            (chosen.harness_source, chosen.model_source),
            ("user", "user"),
        )

    def test_higher_opencode_selection_ignores_a_user_claude_default(self) -> None:
        chosen = resolve_selection(
            Layer(),
            Layer(harness="opencode", model="project/model"),
            Layer(harness="claude", model="claude-sonnet-4-5"),
        )
        self.assertEqual(
            (chosen.harness, chosen.model, chosen.provider),
            ("opencode", "project/model", None),
        )
        self.assertEqual(chosen.model_source, "project")

    def test_project_model_only_still_implies_opencode_against_user_claude(self) -> None:
        chosen = resolve_selection(
            Layer(),
            Layer(model="project/model"),
            Layer(harness="claude", model="claude-sonnet-4-5"),
        )
        self.assertEqual(
            (chosen.harness, chosen.model, chosen.provider),
            ("opencode", "project/model", None),
        )
        self.assertEqual(chosen.harness_source, "project")

    def test_cli_model_only_uses_the_effective_claude_harness(self) -> None:
        chosen = resolve_selection(
            Layer(model="claude-haiku-4-5"),
            Layer(harness="claude"),
            Layer(),
        )
        self.assertEqual(
            (chosen.harness, chosen.model, chosen.provider),
            ("claude", "claude-haiku-4-5", None),
        )
        self.assertEqual(
            (chosen.harness_source, chosen.model_source),
            ("project", "cli"),
        )
        self.assertEqual(
            check_selection(chosen.harness, chosen.model, chosen.provider),
            ("claude", "claude-haiku-4-5", None),
        )

    def test_cli_configure_saves_claude_selection_and_reports_sources(self) -> None:
        self.init()
        code, output = self.cli(
            "configure", "--harness", "claude", "--model", "claude-sonnet-4-5"
        )
        self.assertEqual(code, 0, output)
        self.assertEqual(
            load_config(self.root),
            Config(harness="claude", model="claude-sonnet-4-5"),
        )
        self.assertIn("harness=claude (project)", output)
        self.assertIn("model=claude-sonnet-4-5 (project)", output)
        self.assertIn("Claude Code CLI curation requires", output)
        self.assertIn("No harness was launched", output)

    def test_cli_configure_user_scope_claude_warns_effective_selection(self) -> None:
        self.init()
        code, output = self.cli(
            "configure", "--scope", "user",
            "--harness", "claude", "--model", "claude-sonnet-4-5",
        )
        self.assertEqual(code, 0, output)
        self.assertIn("harness=claude (user)", output)
        self.assertIn("Claude Code CLI curation requires", output)

    def test_cli_configure_rejects_invalid_claude_models_without_writing(self) -> None:
        self.init()
        before = (self.root / CONFIG_NAME).read_bytes()
        for args in (
            ("configure", "--harness", "claude", "--model", "anthropic/claude-sonnet-4-5"),
            ("configure", "--harness", "claude", "--provider", "anthropic"),
        ):
            with self.subTest(args=args):
                code, output = self.cli(*args)
                self.assertEqual(code, 1, output)
                self.assertEqual((self.root / CONFIG_NAME).read_bytes(), before)

    def test_user_defaults_accept_claude_bare_and_reject_invalid_entries(self) -> None:
        path = global_config_path(self.home)
        save_user_defaults(
            path, UserDefaults(harness="claude", model="claude-sonnet-4-5")
        )
        self.assertEqual(
            load_user_defaults(path),
            UserDefaults(harness="claude", model="claude-sonnet-4-5"),
        )
        for invalid in (
            UserDefaults(harness="claude", model="anthropic/claude-sonnet-4-5"),
            UserDefaults(harness="claude", model="claude-sonnet-4-5", provider="anthropic"),
            UserDefaults(harness="other"),
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ProjectBrainError):
                save_user_defaults(self.base / "invalid-user" / "config.toml", invalid)


class ClaudeDispatchRefusalTests(ProjectCase):
    def fake_claude(self) -> tuple[Path, Path]:
        binary = self.base / "bin"
        binary.mkdir()
        marker = self.base / "claude-called"
        executable = binary / "claude"
        executable.write_text(
            f"#!/bin/sh\necho called > {marker}\n", encoding="utf-8"
        )
        executable.chmod(0o755)
        return binary, marker

    def test_curation_plan_for_claude_uses_headless_flags_and_guard(self) -> None:
        self.init(Config(harness="claude", model="claude-sonnet-4-5"))
        self.write("README.md", "# Project\n")
        with patch("projectbrain.curation._model_run_guard") as guard:
            plan = curation_plan(
                self.root,
                "initial",
                Config(harness="claude", model="claude-sonnet-4-5"),
            )
        guard.assert_called_once()
        self.assertEqual(plan.harness, "claude")
        self.assertEqual(plan.argv[0], "claude")
        self.assertIn("--bare", plan.argv)
        self.assertIn("--model", plan.argv)
        self.assertEqual(plan.argv[plan.argv.index("--model") + 1], "claude-sonnet-4-5")
        self.assertIn("Bash,Read,Edit", plan.argv)
        self.assertIn("dontAsk", plan.argv)
        self.assertIn("json", plan.argv)

    def test_curation_plan_for_claude_without_model_is_a_preview_only(self) -> None:
        self.init(Config(harness="claude"))
        plan = curation_plan(self.root, "initial", Config(harness="claude"))
        self.assertTrue(plan.no_work)
        self.assertTrue(plan.inherited_model)
        self.assertEqual(plan.argv[0], "claude")
        self.assertNotIn("--model", plan.argv)

    def test_curation_plan_unknown_harness_never_falls_through(self) -> None:
        self.init()
        with self.assertRaisesRegex(
            ProjectBrainError, "harness must be opencode, hermes, or claude"
        ):
            curation_plan(self.root, "initial", Config(harness="other"))

    def test_cli_preview_and_run_refuse_claude_without_prompt_or_dispatch(self) -> None:
        self.init(Config(harness="claude", model="claude-sonnet-4-5"))
        self.write("README.md", "# Project\n")
        binary, marker = self.fake_claude()
        claude_config = self.base / "claude-config"
        environment = {
            "PATH": str(binary) + os.pathsep + os.environ.get("PATH", ""),
            "CLAUDE_CONFIG_DIR": str(claude_config),
        }
        real_run = subprocess.run

        def guarded_run(argv: object, *args: object, **kwargs: object):
            if argv and str(argv[0]) == "claude":
                raise AssertionError("dispatched")
            return real_run(argv, *args, **kwargs)

        with patch.dict(os.environ, environment):
            for args, expected, code_expected in (
                (("curate", "initial"), "Preview only", 0),
                (
                    ("curate", "initial", "--run", "--yes"),
                    "Claude run requires --claude-policy",
                    1,
                ),
                (
                    ("curate", "initial", "--run"),
                    "confirmation requires an interactive terminal",
                    1,
                ),
            ):
                with (
                    self.subTest(args=args),
                    patch("projectbrain.cli.run_curation") as run,
                    patch(
                        "projectbrain.curation.subprocess.run",
                        side_effect=guarded_run,
                    ) as spawn,
                ):
                    code, output = self.cli(*args)
                    self.assertEqual(code, code_expected, output)
                    self.assertIn(expected, output)
                    run.assert_not_called()
                    for call in spawn.call_args_list:
                        called_argv = call.args[0] if call.args else []
                        self.assertNotEqual(
                            called_argv[0] if called_argv else None, "claude"
                        )
                    self.assertFalse(marker.exists())
                    self.assertFalse((self.root / ".projectbrain.lock").exists())
                    self.assertEqual(
                        list(self.root.glob(f"{CURATION_MANIFEST_PREFIX}*")), []
                    )
                    self.assertFalse(claude_config.exists())

    def test_cli_init_claude_next_steps_do_not_recommend_opencode(self) -> None:
        self.write("README.md", "# Project\n")
        code, output = self.cli(
            "init", "--harness", "claude", "--model", "claude-sonnet-4-5"
        )
        self.assertEqual(code, 0, output)
        self.assertIn("Claude Code CLI curation requires", output)
        self.assertNotIn("opencode", output.lower())

    def test_cli_claude_flag_refusal_overrides_default_saved_config(self) -> None:
        self.init()
        before = (self.root / CONFIG_NAME).read_bytes()
        self.write("README.md", "# Project\n")
        code, output = self.cli(
            "curate",
            "initial",
            "--harness",
            "claude",
            "--model",
            "claude-sonnet-4-5",
            "--run",
            "--yes",
        )
        self.assertEqual(code, 1, output)
        self.assertIn("Claude run requires --claude-policy", output)
        self.assertEqual((self.root / CONFIG_NAME).read_bytes(), before)
        self.assertEqual(load_config(self.root), Config())
        self.assertFalse((self.root / ".projectbrain.lock").exists())
        self.assertEqual(list(self.root.glob(f"{CURATION_MANIFEST_PREFIX}*")), [])


class ClaudeWizardTests(ProjectCase):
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
        catalog = patch(
            "projectbrain.prompts.advertised_models",
            side_effect=AssertionError("unexpected catalog read"),
        )
        catalog.start()
        self.addCleanup(catalog.stop)

    def start_prompt(self, name: str):
        patcher = patch(f"questionary.{name}")
        result = patcher.start()
        self.addCleanup(patcher.stop)
        return result

    def test_harness_choices_include_claude_code(self) -> None:
        choices = prompts.harness_choices(None, prompts.Selection())
        claude = [choice for choice in choices if choice.value == "claude"]
        self.assertEqual(len(claude), 1)
        self.assertIn("Claude Code", claude[0].title)

    def test_configure_selects_claude_bare_model_without_reading_catalog(self) -> None:
        self.init()
        self.select.return_value.unsafe_ask.side_effect = ["project", "claude", "custom"]
        self.text.return_value.unsafe_ask.return_value = "claude-sonnet-4-5"
        self.confirm.return_value.unsafe_ask.return_value = True
        self.assertEqual(prompts.configure(self.root), 0)
        self.assertEqual(
            load_config(self.root),
            Config(harness="claude", model="claude-sonnet-4-5"),
        )
        self.assertIn("requires --claude-policy", self.output.getvalue())
        self.assertIn("bare Claude model name", self.text.call_args.args[0])
        self.assertEqual(
            [choice.value for choice in prompts.model_choices("claude")],
            ["inherit", "custom"],
        )

    def test_configure_rejects_qualified_claude_model_before_save(self) -> None:
        self.init()
        before = (self.root / CONFIG_NAME).read_bytes()
        self.select.return_value.unsafe_ask.side_effect = ["project", "claude", "custom"]
        self.text.return_value.unsafe_ask.return_value = "anthropic/claude-sonnet-4-5"
        with self.assertRaisesRegex(ProjectBrainError, "bare model name"):
            prompts.configure(self.root)
        self.confirm.assert_not_called()
        self.assertEqual((self.root / CONFIG_NAME).read_bytes(), before)

    def test_inherited_claude_model_pins_the_harness_in_this_scope(self) -> None:
        self.init()
        user_path = self.base / "user" / "config.toml"
        save_user_defaults(user_path, UserDefaults(harness="claude"))
        self.select.return_value.unsafe_ask.side_effect = ["project", "keep", "custom"]
        self.text.return_value.unsafe_ask.return_value = "claude-opus-4-1"
        self.confirm.return_value.unsafe_ask.return_value = True
        self.assertEqual(prompts.configure(self.root, user_path=user_path), 0)
        self.assertEqual(
            load_config(self.root),
            Config(harness="claude", model="claude-opus-4-1"),
        )

    def test_switching_from_hermes_to_claude_asks_before_clearing_provider(self) -> None:
        self.init(Config(harness="hermes", model="local", provider="local-api"))
        before = (self.root / CONFIG_NAME).read_bytes()
        self.select.return_value.unsafe_ask.side_effect = ["project", "claude"]
        self.confirm.return_value.unsafe_ask.return_value = False
        self.assertEqual(prompts.configure(self.root), 0)
        self.assertIn("Hermes provider will be cleared for Claude Code", self.output.getvalue())
        self.assertEqual((self.root / CONFIG_NAME).read_bytes(), before)

    def test_switching_from_hermes_to_claude_clears_provider_after_confirmation(self) -> None:
        self.init(Config(harness="hermes", model="local", provider="local-api"))
        self.select.return_value.unsafe_ask.side_effect = ["project", "claude", "custom"]
        self.text.return_value.unsafe_ask.return_value = "claude-sonnet-4-5"
        self.confirm.return_value.unsafe_ask.side_effect = [True, True]
        self.assertEqual(prompts.configure(self.root), 0)
        self.assertEqual(
            load_config(self.root),
            Config(harness="claude", model="claude-sonnet-4-5"),
        )

    def test_curate_wizard_refuses_claude_before_asking_mode_or_run(self) -> None:
        self.init(Config(harness="claude", model="claude-sonnet-4-5"))
        self.write("README.md", "# Project\n")
        with (
            patch("projectbrain.prompts.run_curation") as run,
            self.assertRaisesRegex(ProjectBrainError, "requires --claude-policy"),
        ):
            prompts.curate(self.root)
        self.select.assert_not_called()
        self.confirm.assert_not_called()
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()

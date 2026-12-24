from __future__ import annotations

import unittest
from unittest.mock import patch

from test_projectbrain import ProjectCase

from projectbrain.errors import ProjectBrainError
from projectbrain.global_config import (
    Layer,
    UserDefaults,
    global_config_path,
    load_user_defaults,
    resolve_selection,
    save_user_defaults,
)
from projectbrain.repository import CONFIG_NAME, Config, load_config


class GlobalConfigTests(ProjectCase):
    """PB-015: user-level Project Brain defaults and settings precedence."""

    def setUp(self) -> None:
        super().setUp()
        self.user_path = global_config_path()

    def write_user(self, text: str):
        path = global_config_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def selection(self, cli: Layer | None = None, project: Layer | None = None,
                  user: Layer | None = None) -> tuple:
        return resolve_selection(cli or Layer(), project or Layer(), user or Layer())

    def test_precedence_matrix_cli_project_user_and_harness_default(self) -> None:
        cli = Layer(harness="opencode", model="cli/model")
        project = Layer(harness="hermes", model="project/model", provider="project-api")
        user = Layer(harness="hermes", model="user/model", provider="user-api")
        chosen = self.selection(cli, project, user)
        self.assertEqual((chosen.harness, chosen.model, chosen.provider),
                         ("opencode", "cli/model", None))
        self.assertEqual((chosen.harness_source, chosen.model_source), ("cli", "cli"))
        chosen = self.selection(project=project, user=user)
        self.assertEqual((chosen.harness, chosen.model, chosen.provider),
                         ("hermes", "project/model", "project-api"))
        self.assertEqual((chosen.harness_source, chosen.model_source), ("project", "project"))
        chosen = self.selection(user=user)
        self.assertEqual((chosen.harness, chosen.model, chosen.provider),
                         ("hermes", "user/model", "user-api"))
        self.assertEqual((chosen.harness_source, chosen.model_source), ("user", "user"))
        chosen = self.selection()
        self.assertEqual((chosen.harness, chosen.model, chosen.provider), (None, None, None))
        self.assertEqual(chosen.harness_source, "default")
        self.assertEqual(chosen.model_source, "default")

    def test_project_opencode_selection_does_not_leak_user_hermes_values(self) -> None:
        chosen = self.selection(project=Layer(harness="opencode"),
                                 user=Layer(harness="hermes", model="local-model",
                                            provider="local-api"))
        self.assertEqual(chosen.harness, "opencode")
        self.assertIsNone(chosen.model)
        self.assertIsNone(chosen.provider)

    def test_same_harness_user_default_still_applies(self) -> None:
        chosen = self.selection(project=Layer(harness="opencode"),
                                 user=Layer(harness="opencode", model="user/model"))
        self.assertEqual((chosen.harness, chosen.model), ("opencode", "user/model"))
        self.assertEqual(chosen.model_source, "user")

    def test_absent_user_config_means_no_shared_default(self) -> None:
        self.assertFalse(self.user_path.exists())
        self.assertIsNone(load_user_defaults(self.user_path))
        chosen = self.selection(project=Layer(harness="opencode"), user=Layer())
        self.assertEqual((chosen.harness, chosen.model), ("opencode", None))

    def test_existing_v1_project_config_loads_unchanged(self) -> None:
        self.init(Config(harness="opencode", model="project/model"))
        before = (self.root / CONFIG_NAME).read_bytes()
        config = load_config(self.root)
        chosen = self.selection(project=Layer.from_config(config))
        self.assertEqual((chosen.harness, chosen.model), ("opencode", "project/model"))
        self.assertEqual((self.root / CONFIG_NAME).read_bytes(), before)
        self.assertFalse(self.user_path.exists())
        self.assertEqual(sorted(p.name for p in self.root.iterdir() if p.name != ".git"),
                         [CONFIG_NAME, "knowledge"])

    def test_malformed_and_unknown_user_config_fail_safely(self) -> None:
        for text in ("version = 1\nharness = ", "version = 2\n", "version = 1\nunknown = 1",
                     'model = "user/model"\n', 'version = 1\nmodel = []\n'):
            with self.subTest(text=text):
                path = self.write_user(text)
                before = path.read_bytes()
                code, output = self.cli("curate", "initial")
                self.assertEqual(code, 1)
                self.assertIn("pb:", output)
                self.assertEqual(path.read_bytes(), before)

    def test_user_scope_save_is_private_and_leaves_the_repository_untouched(self) -> None:
        code, output = self.cli("configure", "--scope", "user",
                                 "--harness", "opencode", "--model", "user/model")
        self.assertEqual(code, 0, output)
        self.assertTrue(self.user_path.exists())
        self.assertEqual(self.user_path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.user_path.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.user_path.read_text(),
                         'version = 1\nharness = "opencode"\nmodel = "user/model"\n')
        self.assertFalse((self.root / CONFIG_NAME).exists())

    def test_user_scope_save_creates_no_native_harness_configuration(self) -> None:
        code, output = self.cli("configure", "--scope", "user", "--harness", "opencode")
        self.assertEqual(code, 0, output)
        xdg = self.user_path.parent.parent
        self.assertEqual(sorted(p.relative_to(xdg).as_posix() for p in xdg.rglob("*")),
                         ["projectbrain", "projectbrain/config.toml"])

    def test_project_scope_leaves_the_user_file_untouched(self) -> None:
        path = self.write_user('version = 1\nmodel = "user/model"\n')
        before = path.read_bytes()
        self.init()
        code, output = self.cli("configure", "--harness", "opencode", "--model", "project/model")
        self.assertEqual(code, 0, output)
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(load_config(self.root).model, "project/model")

    def test_user_scope_leaves_the_project_file_untouched(self) -> None:
        self.init(Config(harness="hermes", model="local", provider="local-api"))
        before = (self.root / CONFIG_NAME).read_bytes()
        code, output = self.cli("configure", "--scope", "user", "--harness", "opencode")
        self.assertEqual(code, 0, output)
        self.assertEqual((self.root / CONFIG_NAME).read_bytes(), before)
        self.assertEqual(load_user_defaults(self.user_path), UserDefaults(harness="opencode"))

    def test_user_defaults_are_not_copied_into_the_tracked_project_file(self) -> None:
        self.write_user('version = 1\nharness = "hermes"\nmodel = "user-model"\n'
                        'provider = "user-api"\n')
        self.init()
        text = (self.root / CONFIG_NAME).read_text()
        self.assertNotIn("hermes", text)
        self.assertNotIn("user-model", text)
        self.assertNotIn("user-api", text)

    def test_curate_uses_the_user_default_model_when_the_project_has_none(self) -> None:
        self.init()
        self.write("README.md", "# Project\n")
        self.write_user('version = 1\nharness = "opencode"\nmodel = "user/model"\n')
        code, output = self.cli("curate", "initial")
        self.assertEqual(code, 0, output)
        self.assertIn("model=user/model (user)", output)
        self.assertNotIn("--model user/model", output)
        code, output = self.cli("curate", "initial", "--show-prompt")
        self.assertEqual(code, 0, output)
        self.assertIn("--model user/model", output)

    def test_cli_model_only_override_uses_the_effective_harness(self) -> None:
        self.init()
        self.write("README.md", "# Project\n")
        self.write_user('version = 1\nharness = "hermes"\nmodel = "user-model"\n'
                        'provider = "user-api"\n')
        code, output = self.cli("curate", "initial", "--model", "cli-model")
        self.assertEqual(code, 0, output)
        self.assertNotIn("--model cli-model", output)
        code, output = self.cli(
            "curate", "initial", "--model", "cli-model", "--show-prompt")
        self.assertEqual(code, 0, output)
        self.assertIn("--model cli-model", output)
        self.assertIn("--provider user-api", output)

    def test_cli_model_override_is_validated_against_the_effective_harness(self) -> None:
        self.init()
        code, output = self.cli("curate", "initial", "--model", "not-qualified")
        self.assertEqual(code, 1)
        self.assertIn("provider/model", output)

    def test_cancelled_user_save_preserves_previous_bytes(self) -> None:
        path = self.write_user('version = 1\nmodel = "user/model"\n')
        before = path.read_bytes()
        with (patch("projectbrain.cli.interactive_terminal", return_value=True),
              patch("questionary.select") as select, patch("questionary.text") as text,
              patch("questionary.confirm") as confirm):
            select.return_value.unsafe_ask.side_effect = ["user", "opencode", "custom"]
            text.return_value.unsafe_ask.return_value = "other/model"
            confirm.return_value.unsafe_ask.return_value = False
            code, output = self.cli("configure", "--interactive")
        self.assertEqual(code, 0, output)
        self.assertIn("Cancelled.", output)
        self.assertEqual(path.read_bytes(), before)

    def test_failed_user_save_preserves_previous_bytes(self) -> None:
        path = self.write_user('version = 1\nmodel = "user/model"\n')
        before = path.read_bytes()
        with (patch("projectbrain.global_config.tempfile.mkstemp", side_effect=OSError("no space")),
              self.assertRaises(OSError)):
            save_user_defaults(path, UserDefaults(model="other/model"))
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(sorted(p.name for p in path.parent.iterdir()), [path.name])

    def test_interactive_user_scope_writes_only_the_user_file(self) -> None:
        self.init()
        before = (self.root / CONFIG_NAME).read_bytes()
        with (patch("projectbrain.cli.interactive_terminal", return_value=True),
              patch("questionary.select") as select, patch("questionary.text") as text,
              patch("questionary.confirm") as confirm):
            select.return_value.unsafe_ask.side_effect = ["user", "opencode", "custom"]
            text.return_value.unsafe_ask.return_value = "user/model"
            confirm.return_value.unsafe_ask.return_value = True
            code, output = self.cli("configure", "--interactive")
        self.assertEqual(code, 0, output)
        self.assertEqual((self.root / CONFIG_NAME).read_bytes(), before)
        self.assertEqual(load_user_defaults(self.user_path),
                         UserDefaults(harness="opencode", model="user/model"))

    def test_interactive_project_scope_does_not_copy_user_defaults(self) -> None:
        self.write_user('version = 1\nharness = "hermes"\nmodel = "user-model"\n'
                        'provider = "user-api"\n')
        self.init()
        with (patch("projectbrain.cli.interactive_terminal", return_value=True),
              patch("questionary.select") as select, patch("questionary.text") as text,
              patch("questionary.confirm") as confirm):
            select.return_value.unsafe_ask.side_effect = ["project", "keep", "inherit"]
            text.return_value.unsafe_ask.return_value = ""
            confirm.return_value.unsafe_ask.return_value = True
            code, output = self.cli("configure", "--interactive")
        self.assertEqual(code, 0, output)
        self.assertEqual(load_config(self.root), Config())
        self.assertEqual(load_user_defaults(self.user_path).model, "user-model")

    def test_cancelled_scope_selection_writes_nothing(self) -> None:
        self.init()
        before = (self.root / CONFIG_NAME).read_bytes()
        with (patch("projectbrain.cli.interactive_terminal", return_value=True),
              patch("questionary.select") as select):
            select.return_value.unsafe_ask.return_value = None
            code, output = self.cli("configure", "--interactive")
        self.assertEqual(code, 130, output)
        self.assertIn("cancelled", output)
        self.assertEqual((self.root / CONFIG_NAME).read_bytes(), before)
        self.assertFalse(self.user_path.exists())

    def test_removing_the_user_file_restores_the_previous_selection(self) -> None:
        self.init()
        chosen = self.selection(project=Layer.from_config(load_config(self.root)))
        self.assertIsNone(chosen.model)
        self.write_user('version = 1\nmodel = "user/model"\n')
        chosen = self.selection(project=Layer.from_config(load_config(self.root)),
                                 user=Layer(model="user/model"))
        self.assertEqual(chosen.model, "user/model")
        self.user_path.unlink()
        chosen = self.selection(project=Layer.from_config(load_config(self.root)))
        self.assertIsNone(chosen.model)

    def test_user_config_rejects_an_invalid_selection(self) -> None:
        for defaults in (UserDefaults(model="not-qualified"),
                         UserDefaults(harness="other"),
                         UserDefaults(harness="opencode", provider="api"),
                         UserDefaults(version=2)):
            with self.subTest(defaults=defaults), self.assertRaises(ProjectBrainError):
                save_user_defaults(self.user_path, defaults)
        self.assertFalse(self.user_path.exists())

    def test_conflicting_user_config_target_is_refused(self) -> None:
        target = self.base / "other.toml"
        target.write_text('version = 1\nmodel = "other/model"\n', encoding="utf-8")
        self.user_path.parent.mkdir(parents=True, exist_ok=True)
        self.user_path.symlink_to(target)
        with self.assertRaises(ProjectBrainError):
            save_user_defaults(self.user_path, UserDefaults(model="user/model"))
        self.assertEqual(target.read_text(), 'version = 1\nmodel = "other/model"\n')
        self.assertTrue(self.user_path.is_symlink())

    def test_user_config_path_uses_xdg_and_an_explicit_home(self) -> None:
        self.assertEqual(self.user_path,
                         self.base / "xdg" / "projectbrain" / "config.toml")
        self.assertEqual(global_config_path(self.home),
                         self.home / ".config" / "projectbrain" / "config.toml")

    def test_explicit_home_ignores_the_xdg_override_for_reads_and_writes(self) -> None:
        self.init()
        self.write("README.md", "# Project\n")
        code, output = self.cli("configure", "--scope", "user", "--home", str(self.home),
                                 "--harness", "opencode", "--model", "user/model")
        self.assertEqual(code, 0, output)
        self.assertEqual(global_config_path(self.home),
                         self.home / ".config" / "projectbrain" / "config.toml")
        self.assertFalse(self.user_path.exists())
        code, output = self.cli("curate", "initial", "--home", str(self.home))
        self.assertEqual(code, 0, output)
        self.assertNotIn("--model user/model", output)
        code, output = self.cli(
            "curate", "initial", "--home", str(self.home), "--show-prompt")
        self.assertEqual(code, 0, output)
        self.assertIn("--model user/model", output)

    def test_stored_model_without_a_harness_implies_opencode(self) -> None:
        self.init(Config(model="project/model"))
        user = Layer(harness="hermes", model="user-model", provider="user-api")
        chosen = self.selection(project=Layer.from_config(load_config(self.root)), user=user)
        self.assertEqual(chosen.harness, "opencode")
        self.assertEqual(chosen.harness_source, "project")
        self.assertEqual(chosen.model, "project/model")
        self.assertIsNone(chosen.provider)

    def test_project_model_only_is_not_hijacked_by_a_lower_user_hermes_default(self) -> None:
        self.init(Config(model="project/model"))
        self.write("README.md", "# Project\n")
        self.write_user('version = 1\nharness = "hermes"\nmodel = "user-model"\n'
                        'provider = "user-api"\n')
        code, output = self.cli("curate", "initial")
        self.assertEqual(code, 0, output)
        self.assertNotIn("--model project/model", output)
        self.assertNotIn("--provider", output)
        self.assertIn("harness=opencode (project)", output)
        code, output = self.cli("curate", "initial", "--show-prompt")
        self.assertEqual(code, 0, output)
        self.assertIn("--model project/model", output)
        self.assertNotIn("--provider", output)

    def test_user_model_only_default_implies_opencode(self) -> None:
        self.write_user('version = 1\nmodel = "user/model"\n')
        chosen = self.selection(user=Layer(model="user/model"))
        self.assertEqual(chosen.harness, "opencode")
        self.assertEqual(chosen.harness_source, "user")
        self.assertEqual(chosen.model, "user/model")

    def test_cli_model_only_still_uses_the_effective_harness(self) -> None:
        self.init()
        self.write("README.md", "# Project\n")
        self.write_user('version = 1\nharness = "hermes"\nmodel = "user-model"\n'
                        'provider = "user-api"\n')
        code, output = self.cli("curate", "initial", "--model", "cli-model")
        self.assertEqual(code, 0, output)
        self.assertNotIn("--model cli-model", output)
        code, output = self.cli(
            "curate", "initial", "--model", "cli-model", "--show-prompt")
        self.assertEqual(code, 0, output)
        self.assertIn("--model cli-model", output)
        self.assertIn("--provider user-api", output)

    def test_cli_model_only_is_validated_against_an_implied_opencode_harness(self) -> None:
        self.init(Config(model="project/model"))
        code, output = self.cli("curate", "initial", "--model", "cli-model")
        self.assertEqual(code, 1)
        self.assertIn("provider/model", output)

    def test_symlinked_user_config_is_refused_on_load_and_save(self) -> None:
        target = self.base / "other.toml"
        target.write_text('version = 1\nmodel = "other/model"\n', encoding="utf-8")
        self.user_path.parent.mkdir(parents=True, exist_ok=True)
        self.user_path.symlink_to(target)
        with self.assertRaises(ProjectBrainError):
            load_user_defaults(self.user_path)
        with self.assertRaises(ProjectBrainError):
            save_user_defaults(self.user_path, UserDefaults(model="user/model"))
        self.assertEqual(target.read_text(), 'version = 1\nmodel = "other/model"\n')

    def test_symlinked_user_config_directory_is_refused(self) -> None:
        outside = self.base / "outside"
        outside.mkdir()
        directory = self.base / "linked-config"
        directory.symlink_to(outside, target_is_directory=True)
        path = directory / "projectbrain" / "config.toml"
        with self.assertRaises(ProjectBrainError):
            load_user_defaults(path)
        with self.assertRaises(ProjectBrainError):
            save_user_defaults(path, UserDefaults(model="user/model"))
        self.assertEqual(list(outside.iterdir()), [])

    def test_interactive_configure_reads_the_isolated_home_for_the_effective_display(self) -> None:
        self.init()
        self.write_user('version = 1\nharness = "hermes"\nmodel = "xdg-model"\n')
        isolated = self.home / "isolated"
        target = isolated / ".config" / "projectbrain"
        target.mkdir(parents=True)
        (target / "config.toml").write_text('version = 1\nharness = "opencode"\n'
                                            'model = "isolated/model"\n', encoding="utf-8")
        with (patch("projectbrain.cli.interactive_terminal", return_value=True),
              patch("questionary.select") as select, patch("questionary.confirm") as confirm):
            select.return_value.unsafe_ask.side_effect = ["project", "keep", "inherit"]
            confirm.return_value.unsafe_ask.return_value = True
            code, output = self.cli("configure", "--interactive", "--home", str(isolated))
        self.assertEqual(code, 0, output)
        self.assertIn("isolated/model", output)
        self.assertNotIn("xdg-model", output)

    def test_effective_selection_after_a_project_save_is_not_stale(self) -> None:
        self.init()
        self.write_user('version = 1\nharness = "hermes"\nmodel = "user-model"\n')
        code, output = self.cli("configure", "--harness", "opencode", "--model", "project/model")
        self.assertEqual(code, 0, output)
        self.assertIn("harness=opencode (project)", output)
        self.assertIn("model=project/model (project)", output)
        self.assertNotIn("(cli)", output)

    def test_effective_selection_after_a_user_save_is_not_stale(self) -> None:
        self.init()
        self.write_user('version = 1\nharness = "hermes"\nmodel = "user-model"\n')
        code, output = self.cli("configure", "--scope", "user",
                                 "--harness", "opencode", "--model", "user/model")
        self.assertEqual(code, 0, output)
        self.assertIn("harness=opencode (user)", output)
        self.assertIn("model=user/model (user)", output)

    def test_interactive_user_scope_reports_the_effective_selection_after_the_save(self) -> None:
        self.init()
        with (patch("projectbrain.cli.interactive_terminal", return_value=True),
              patch("questionary.select") as select, patch("questionary.text") as text,
              patch("questionary.confirm") as confirm):
            select.return_value.unsafe_ask.side_effect = ["user", "opencode", "custom"]
            text.return_value.unsafe_ask.return_value = "user/model"
            confirm.return_value.unsafe_ask.return_value = True
            code, output = self.cli("configure", "--interactive")
        self.assertEqual(code, 0, output)
        self.assertIn("Effective harness", output)
        self.assertIn("opencode (user)", output)

    def test_malformed_user_config_names_the_file_and_home_is_an_escape_hatch(self) -> None:
        self.init()
        path = self.write_user("version = 1\nharness = ")
        before = path.read_bytes()
        code, output = self.cli("curate", "initial")
        self.assertEqual(code, 1)
        self.assertIn(str(path), output)
        self.assertEqual(path.read_bytes(), before)
        code, output = self.cli("curate", "initial", "--home", str(self.home))
        self.assertEqual(code, 0, output)

    def test_explicit_flags_are_the_user_decision_without_a_second_prompt(self) -> None:
        self.init()
        with (patch("questionary.select") as select, patch("questionary.confirm") as confirm,
              patch("projectbrain.prompts.questionary.select") as prompt_select,
              patch("projectbrain.prompts.questionary.confirm") as prompt_confirm):
            code, output = self.cli("configure", "--harness", "opencode", "--model", "project/model")
        self.assertEqual(code, 0, output)
        select.assert_not_called()
        confirm.assert_not_called()
        prompt_select.assert_not_called()
        prompt_confirm.assert_not_called()


if __name__ == "__main__":
    unittest.main()

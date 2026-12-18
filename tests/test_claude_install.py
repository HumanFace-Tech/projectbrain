"""Claude Code native asset installation in disposable fake homes only."""

from __future__ import annotations

import contextlib
import io
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from projectbrain.cli import main, parser
from projectbrain.errors import ProjectBrainError
from projectbrain.installer import (
    ASSETS,
    apply_install,
    detect,
    install_plan,
    profile_path,
    summarize_install,
)

SHARED_SKILL = ASSETS / "skills" / "project-brain"


def shared_relative_files() -> list[Path]:
    return [
        Path("skills/project-brain") / path.relative_to(SHARED_SKILL)
        for path in sorted(SHARED_SKILL.rglob("*"))
        if path.is_file()
    ]


def claude_relative_files() -> list[Path]:
    return [
        *shared_relative_files(),
        Path("skills/curate/SKILL.md"),
        Path("agents/project-brain-curator.md"),
    ]


class ClaudeInstallCase(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(prefix="pb-claude-install-")
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.home = self.base / "home"
        self.home.mkdir()
        # Every test resolves HOME and the Claude override inside the temp tree.
        self.environment = patch.dict(os.environ, {
            "HOME": str(self.home),
            "CLAUDE_CONFIG_DIR": "",
            "XDG_CONFIG_HOME": str(self.base / "xdg"),
        })
        self.environment.start()
        self.addCleanup(self.environment.stop)

    def cli(self, *args: str) -> tuple[int, str]:
        stream = io.StringIO()
        with contextlib.redirect_stdout(stream), contextlib.redirect_stderr(stream):
            code = main(list(args))
        return code, stream.getvalue()

    def test_plan_targets_three_native_assets_and_dry_run_writes_nothing(self) -> None:
        profile = self.home / ".claude"
        plan = install_plan("claude", self.home)
        self.assertEqual(plan.harness, "claude")
        self.assertEqual(plan.requested_profile, profile)
        self.assertEqual(plan.resolved_profile, profile)
        destinations = {destination for _source, destination in plan.files}
        self.assertEqual(destinations, {profile / relative for relative in claude_relative_files()})

        summary = summarize_install(plan)
        self.assertEqual(summary.counts, {
            "identical": 0,
            "missing": len(claude_relative_files()),
            "differing": 0,
        })
        self.assertEqual(
            [(group.label, group.count) for group in summary.groups],
            [("skills/project-brain/", len(shared_relative_files())),
             ("skills/curate/", 1),
             ("agents/", 1)],
        )

        code, output = self.cli(
            "install", "--harness", "claude", "--home", str(self.home), "--dry-run"
        )
        self.assertEqual(code, 0, output)
        self.assertIn("Dry run; no files created.", output)
        self.assertNotIn("SKILL.md", output)
        self.assertEqual(list(self.home.iterdir()), [])
        self.assertFalse(profile.exists())

    def test_fake_home_install_is_idempotent_and_preserves_unrelated_files(self) -> None:
        profile = self.home / ".claude"
        profile.mkdir()
        settings = profile / "settings.json"
        settings.write_text('{"keep": true}\n', encoding="utf-8")
        os.chmod(settings, 0o600)
        unrelated = profile / "notes.md"
        unrelated.write_text("human notes\n", encoding="utf-8")

        code, output = self.cli(
            "install", "--harness", "claude", "--home", str(self.home), "--yes"
        )
        self.assertEqual(code, 0, output)
        self.assertIn(f"Installed {len(claude_relative_files())} files.", output)
        self.assertIn("Native Claude Code: /curate.", output)
        self.assertEqual(settings.read_text(encoding="utf-8"), '{"keep": true}\n')
        self.assertEqual(settings.stat().st_mode & 0o777, 0o600)
        self.assertEqual(unrelated.read_text(encoding="utf-8"), "human notes\n")
        for source, destination in install_plan("claude", self.home).files:
            self.assertFalse(destination.is_symlink())
            self.assertEqual(destination.read_bytes(), source.read_bytes())
        self.assertEqual(
            {path for path in profile.rglob("*") if path.is_file()},
            {profile / relative for relative in claude_relative_files()} | {settings, unrelated},
        )

        state = {
            path: (path.read_bytes(), path.stat().st_mtime_ns)
            for path in (profile / relative for relative in claude_relative_files())
        }
        self.assertEqual(apply_install(install_plan("claude", self.home)), [])
        code, output = self.cli(
            "install", "--harness", "claude", "--home", str(self.home), "--yes"
        )
        self.assertEqual(code, 0, output)
        self.assertEqual(
            output,
            "✅ Claude Code is already installed and up to date — nothing to do.\n",
        )
        self.assertEqual(state, {
            path: (path.read_bytes(), path.stat().st_mtime_ns)
            for path in (profile / relative for relative in claude_relative_files())
        })

    def test_explicit_home_ignores_environment_and_never_targets_ambient_profile(self) -> None:
        ambient_claude = self.base / "ambient-claude"
        ambient_home = self.base / "ambient-home"
        ambient_home.mkdir()
        with patch.dict(os.environ, {
            "CLAUDE_CONFIG_DIR": str(ambient_claude),
            "HOME": str(ambient_home),
        }):
            self.assertEqual(profile_path("claude", self.home), self.home / ".claude")
            plan = install_plan("claude", self.home)
            self.assertEqual(plan.requested_profile, self.home / ".claude")
            self.assertEqual(plan.resolved_profile, self.home / ".claude")
            code, output = self.cli(
                "install", "--harness", "claude", "--home", str(self.home), "--yes"
            )
        self.assertEqual(code, 0, output)
        self.assertFalse(ambient_claude.exists())
        self.assertFalse((ambient_home / ".claude").exists())
        profile = self.home / ".claude"
        for relative in claude_relative_files():
            self.assertTrue((profile / relative).is_file(), relative)

    def test_environment_override_and_default_profile_without_home(self) -> None:
        custom = self.base / "custom-claude"
        with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(custom)}):
            self.assertEqual(profile_path("claude"), custom.absolute())
            code, output = self.cli("install", "--harness", "claude", "--yes")
        self.assertEqual(code, 0, output)
        for relative in claude_relative_files():
            self.assertTrue((custom / relative).is_file(), relative)
        self.assertFalse((self.home / ".claude").exists())

        with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": ""}):
            self.assertEqual(profile_path("claude"), self.home / ".claude")

    def test_relative_environment_override_fails_closed(self) -> None:
        relative = "relative-claude-config"
        target = Path.cwd() / relative
        self.assertFalse(target.exists())
        with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": relative}):
            with self.assertRaisesRegex(ProjectBrainError, "absolute path"):
                profile_path("claude")
            with self.assertRaisesRegex(ProjectBrainError, "absolute path"):
                install_plan("claude")
            code, output = self.cli("install", "--harness", "claude", "--yes")
        self.assertEqual(code, 1)
        self.assertIn("absolute path", output)
        self.assertFalse(target.exists())
        self.assertEqual(list(self.home.iterdir()), [])

    def test_conflicting_asset_is_refused_without_writes(self) -> None:
        profile = self.home / ".claude"
        conflict = profile / "skills/curate/SKILL.md"
        conflict.parent.mkdir(parents=True)
        conflict.write_text("hand-made skill\n", encoding="utf-8")
        plan = install_plan("claude", self.home)
        summary = summarize_install(plan)
        self.assertEqual(summary.counts, {
            "identical": 0,
            "missing": len(claude_relative_files()) - 1,
            "differing": 1,
        })

        code, output = self.cli(
            "install", "--harness", "claude", "--home", str(self.home), "--dry-run"
        )
        self.assertEqual(code, 0, output)
        self.assertIn("⚠️ Claude Code: 1 installed files differ from this version.", output)
        self.assertIn(str(conflict), output)
        self.assertIn(
            "Refusing to overwrite differing files; no files will be written for this harness.",
            output,
        )

        code, output = self.cli(
            "install", "--harness", "claude", "--home", str(self.home), "--yes"
        )
        self.assertEqual(code, 1)
        self.assertIn("Refusing to overwrite differing files", output)
        self.assertEqual(conflict.read_text(encoding="utf-8"), "hand-made skill\n")
        self.assertEqual({path for path in profile.rglob("*") if path.is_file()}, {conflict})
        with self.assertRaisesRegex(ProjectBrainError, "refusing to overwrite differing file"):
            apply_install(plan)

    def test_destination_symlinks_are_rejected_without_writes(self) -> None:
        outside = self.base / "outside"
        outside.mkdir()
        outside_file = outside / "curator.md"
        outside_file.write_text("outside\n", encoding="utf-8")
        profile = self.home / ".claude"
        (profile / "agents").mkdir(parents=True)
        (profile / "agents/project-brain-curator.md").symlink_to(outside_file)
        with self.assertRaisesRegex(ProjectBrainError, "symlink is unsafe"):
            install_plan("claude", self.home)
        self.assertFalse((profile / "skills").exists())
        self.assertEqual(outside_file.read_text(encoding="utf-8"), "outside\n")

        (profile / "agents/project-brain-curator.md").unlink()
        (profile / "skills").symlink_to(outside, target_is_directory=True)
        with self.assertRaisesRegex(ProjectBrainError, "symlink is unsafe"):
            install_plan("claude", self.home)
        self.assertEqual({path.name for path in outside.iterdir()}, {"curator.md"})

    def test_invalid_profile_link_fails_before_writes(self) -> None:
        link = self.home / ".claude"
        link.symlink_to(self.base / "missing")
        with self.assertRaises(ProjectBrainError):
            install_plan("claude", self.home)
        self.assertFalse((self.base / "missing").exists())

    def test_linked_profile_is_pinned_noticeable_and_idempotent(self) -> None:
        profile = self.home / ".claude"
        target = self.base / "linked-claude"
        target.mkdir()
        profile.symlink_to(target, target_is_directory=True)
        plan = install_plan("claude", self.home)
        self.assertEqual(plan.requested_profile, profile)
        self.assertEqual(plan.resolved_profile, target)
        self.assertTrue(all(destination.is_relative_to(target) for _source, destination in plan.files))
        code, output = self.cli(
            "install", "--harness", "claude", "--home", str(self.home), "--dry-run"
        )
        self.assertEqual(code, 0, output)
        self.assertIn("Using linked profile:", output)
        self.assertEqual(list(target.iterdir()), [])
        self.assertTrue(apply_install(plan))
        self.assertEqual(apply_install(install_plan("claude", self.home)), [])
        self.assertTrue(profile.is_symlink())

    def test_existing_harness_plans_remain_distinct(self) -> None:
        shared = set(shared_relative_files())
        hermes_profile = self.home / ".hermes"
        hermes = install_plan("hermes", self.home)
        self.assertEqual(
            {destination for _source, destination in hermes.files},
            {hermes_profile / relative for relative in shared},
        )
        opencode_profile = self.home / ".config/opencode"
        opencode = install_plan("opencode", self.home)
        self.assertEqual(
            {destination for _source, destination in opencode.files},
            {opencode_profile / relative for relative in shared} | {
                opencode_profile / "commands/curate.md",
                opencode_profile / "agents/project-brain-curator.md",
            },
        )
        claude_profile = self.home / ".claude"
        claude = install_plan("claude", self.home)
        claude_destinations = {destination for _source, destination in claude.files}
        self.assertEqual(
            claude_destinations,
            {claude_profile / relative for relative in claude_relative_files()},
        )
        self.assertNotIn(claude_profile / "commands/curate.md", claude_destinations)

    def test_install_choice_does_not_expand_selection_cli(self) -> None:
        self.assertEqual(
            parser().parse_args(["install", "--harness", "claude"]).harness, "claude"
        )
        for command in ("init", "configure", "curate"):
            with self.subTest(command=command):
                stream = io.StringIO()
                with contextlib.redirect_stderr(stream), self.assertRaises(SystemExit):
                    parser().parse_args([command, "--harness", "claude"])
                self.assertIn("invalid choice", stream.getvalue())


    def test_relative_claude_override_isolated_in_detect_and_wizard(self) -> None:
        relative = "relative-claude-config"
        target = Path.cwd() / relative
        self.assertFalse(target.exists())
        with patch.dict(os.environ, {
            "HOME": str(self.home),
            "CLAUDE_CONFIG_DIR": relative,
            "XDG_CONFIG_HOME": str(self.base / "xdg"),
            "OPENCODE_CONFIG_DIR": "",
            "HERMES_HOME": "",
        }), patch(
            "shutil.which",
            side_effect=lambda name: "/fake/claude" if name == "claude" else None,
        ):
            found = {item.harness: item for item in detect()}
            self.assertEqual(set(found), {"opencode", "hermes", "claude"})
            claude = found["claude"]
            self.assertIsNotNone(claude.profile_error)
            self.assertIn("absolute path", claude.profile_error)
            self.assertEqual(claude.profile, Path(relative))
            self.assertFalse(claude.profile_exists)
            self.assertFalse((self.home / ".claude").exists())

            with (
                patch("projectbrain.cli.interactive_terminal", return_value=True),
                patch("questionary.checkbox") as checkbox,
                patch("questionary.confirm") as confirm,
            ):
                checkbox.return_value.unsafe_ask.return_value = ["opencode", "hermes"]
                confirm.return_value.unsafe_ask.return_value = True
                code, output = self.cli("install")
            self.assertEqual(code, 0, output)
            titles = [choice.title for choice in checkbox.call_args.kwargs["choices"]]
            self.assertTrue(
                any(
                    "Claude Code" in title and "profile cannot be inspected" in title
                    for title in titles
                ),
                titles,
            )
            for harness in ("opencode", "hermes"):
                plan = install_plan(harness)
                for source, destination in plan.files:
                    self.assertEqual(destination.read_bytes(), source.read_bytes())
        self.assertFalse((self.home / ".claude").exists())
        self.assertFalse(target.exists())

    def test_restrictive_umask_new_profile_is_private(self) -> None:
        plan = install_plan("claude", self.home)
        previous = os.umask(0o777)
        try:
            created = apply_install(plan)
            observed = os.umask(0o777)
        finally:
            os.umask(previous)
        self.assertEqual(observed, 0o777)
        profile = self.home / ".claude"
        self.assertEqual(stat.S_IMODE(profile.stat().st_mode), 0o700)
        for item in profile.rglob("*"):
            mode = stat.S_IMODE(item.lstat().st_mode)
            if item.is_dir():
                self.assertEqual(mode, 0o700, item)
            else:
                self.assertEqual(mode, 0o600, item)
        self.assertEqual(len(created), len(claude_relative_files()))

    def test_restrictive_umask_preserves_preexisting_entries(self) -> None:
        home = self.base / "home-preexisting"
        home.mkdir()
        profile = home / ".claude"
        profile.mkdir(mode=0o755)
        os.chmod(profile, 0o755)
        skills = profile / "skills"
        skills.mkdir(mode=0o755)
        os.chmod(skills, 0o755)
        keep = skills / "keep.md"
        keep.write_text("human notes\n", encoding="utf-8")
        os.chmod(keep, 0o644)
        plan = install_plan("claude", home)
        previous = os.umask(0o777)
        try:
            apply_install(plan)
            observed = os.umask(0o777)
        finally:
            os.umask(previous)
        self.assertEqual(observed, 0o777)
        self.assertEqual(stat.S_IMODE(profile.stat().st_mode), 0o755)
        self.assertEqual(stat.S_IMODE(skills.stat().st_mode), 0o755)
        self.assertEqual(stat.S_IMODE(keep.stat().st_mode), 0o644)
        self.assertEqual(keep.read_text(encoding="utf-8"), "human notes\n")
        self.assertEqual(
            stat.S_IMODE((profile / "agents").stat().st_mode), 0o700
        )
        for _source, destination in install_plan("claude", home).files:
            self.assertEqual(stat.S_IMODE(destination.stat().st_mode), 0o600)

    def test_opencode_and_hermes_install_keep_existing_permission_behavior(self) -> None:
        home = self.base / "legacy-home"
        home.mkdir()
        previous = os.umask(0o022)
        try:
            for harness in ("opencode", "hermes"):
                apply_install(install_plan(harness, home))
            observed = os.umask(0o022)
        finally:
            os.umask(previous)
        self.assertEqual(observed, 0o022)
        for harness in ("opencode", "hermes"):
            profile = profile_path(harness, home)
            self.assertEqual(stat.S_IMODE(profile.stat().st_mode), 0o755)
            for item in profile.rglob("*"):
                mode = stat.S_IMODE(item.lstat().st_mode)
                if item.is_dir():
                    self.assertEqual(mode, 0o755, item)
                else:
                    self.assertEqual(mode, 0o644, item)

if __name__ == "__main__":
    unittest.main()

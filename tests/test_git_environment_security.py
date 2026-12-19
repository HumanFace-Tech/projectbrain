"""Tests for the Git environment that the shared Git commands run with.

The environment of the process that runs the CLI may point Git at another
repository, inject configuration values into every Git command, or name a
program that Git executes. The shared Git commands must ignore all of that,
must not change the process environment, and must not run a hook that a
global or repository configuration names.

Every fixture here is synthetic: temporary repositories, temporary marker
scripts and temporary configuration files. Nothing in this module reaches
the network, a model or a real profile.
"""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from projectbrain import discovery, errors, ingestion, repository
from projectbrain.errors import ProjectBrainError, git_environment, git_run
from projectbrain.ingestion import preflight_private_storage


class GitEnvironmentSecurityCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.home = self.base / "home"
        self.home.mkdir()
        environment = patch.dict(
            os.environ,
            {"HOME": str(self.home), "XDG_CONFIG_HOME": str(self.base / "xdg")},
        )
        environment.start()
        self.addCleanup(environment.stop)
        self.marker = self.base / "marker"
        self.first = self.repository("first")
        self.second = self.repository("second")

    def repository(self, name: str) -> Path:
        path = self.base / name
        path.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=path, check=True)
        (path / "tracked.txt").write_text("one\n", encoding="utf-8")
        self.git("add", "tracked.txt", cwd=path)
        self.git(
            "-c", "user.name=Test",
            "-c", "user.email=test@example.invalid",
            "commit", "-qm", "fixture",
            cwd=path,
        )
        return path

    def git(self, *args: str, cwd: Path | None = None) -> str:
        result = subprocess.run(
            ["git", *args],
            cwd=str(cwd or self.first),
            text=True,
            capture_output=True,
            check=True,
        )
        return result.stdout.strip()

    def marker_script(self, name: str) -> Path:
        """Write an executable script that records that it was run."""
        script = self.base / name
        script.write_text(
            "#!/bin/sh\n"
            f"printf ran > '{self.marker}'\n"
            "exit 0\n",
            encoding="utf-8",
        )
        script.chmod(0o755)
        return script

    def hook_runs(self, argv: list[str], cwd: Path) -> bool:
        """Run a plain Git command and report whether the hook was run."""
        self.clear_marker()
        subprocess.run(argv, cwd=str(cwd), check=True, capture_output=True)
        ran = self.marker.exists()
        self.clear_marker()
        return ran

    def clear_marker(self) -> None:
        if self.marker.exists():
            self.marker.unlink()


class EnvironmentFilteringTests(GitEnvironmentSecurityCase):
    def test_configuration_injection_variables_are_removed(self) -> None:
        injected = {
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "core.fsmonitor",
            "GIT_CONFIG_VALUE_0": "/bin/false",
            "GIT_CONFIG_PARAMETERS": "'core.fsmonitor=/bin/false'",
            "GIT_CONFIG_GLOBAL": str(self.base / "global-config"),
            "GIT_CONFIG_SYSTEM": str(self.base / "system-config"),
            "GIT_CONFIG_NOSYSTEM": "1",
        }
        with patch.dict(os.environ, injected):
            environment = git_environment()
        for name in injected:
            self.assertNotIn(name, environment)

    def test_credential_helpers_are_removed(self) -> None:
        helpers = {
            "GIT_ASKPASS": "/bin/true",
            "SSH_ASKPASS": "/bin/true",
        }
        with patch.dict(os.environ, helpers):
            environment = git_environment()
        for name in helpers:
            self.assertNotIn(name, environment)

    def test_repository_redirection_is_removed(self) -> None:
        redirection = {
            "GIT_DIR": str(self.second / ".git"),
            "GIT_WORK_TREE": str(self.second),
            "GIT_INDEX_FILE": str(self.second / ".git" / "index"),
            "GIT_OBJECT_DIRECTORY": str(self.second / ".git" / "objects"),
            "GIT_COMMON_DIR": str(self.second / ".git"),
        }
        with patch.dict(os.environ, redirection):
            environment = git_environment()
        for name in redirection:
            self.assertNotIn(name, environment)

    def test_the_process_environment_is_not_changed(self) -> None:
        with patch.dict(os.environ, {"GIT_DIR": str(self.second / ".git")}):
            before = dict(os.environ)
            git_environment()
            git_run(["rev-parse", "--show-toplevel"], self.first)
            discovery.discover_candidates(self.first)
            self.assertEqual(dict(os.environ), before)

    def test_global_configuration_stays_in_effect(self) -> None:
        (self.home / ".gitconfig").write_text(
            "[user]\n\tname = Global Name\n", encoding="utf-8"
        )
        code, out, _ = git_run(["config", "user.name"], self.first)
        self.assertEqual(code, 0)
        self.assertEqual(out, "Global Name")


class StatusPathTests(GitEnvironmentSecurityCase):
    def test_status_path_does_not_run_the_configured_fsmonitor_hook(self) -> None:
        script = self.marker_script("repo-fsmonitor.sh")
        self.git("config", "core.fsmonitor", str(script), cwd=self.first)
        self.assertTrue(
            self.hook_runs(["git", "status", "--porcelain"], self.first),
            "the fixture does not run the hook, so the test proves nothing",
        )
        code, _out, _ = git_run(["status", "--porcelain"], self.first)
        self.assertEqual(code, 0)
        self.assertFalse(
            self.marker.exists(), "the shared status path ran the hook"
        )

    def test_status_path_does_not_run_a_hook_named_by_global_configuration(
        self,
    ) -> None:
        script = self.marker_script("global-fsmonitor.sh")
        (self.home / ".gitconfig").write_text(
            f"[core]\n\tfsmonitor = {script}\n", encoding="utf-8"
        )
        self.assertTrue(
            self.hook_runs(["git", "status", "--porcelain"], self.first),
            "the fixture does not run the hook, so the test proves nothing",
        )
        code, _out, _ = git_run(["status", "--porcelain"], self.first)
        self.assertEqual(code, 0)
        self.assertFalse(
            self.marker.exists(), "the shared status path ran the hook"
        )

    def test_status_path_ignores_injected_configuration(self) -> None:
        script = self.marker_script("injected-fsmonitor.sh")
        injected = {
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "core.fsmonitor",
            "GIT_CONFIG_VALUE_0": str(script),
            "GIT_CONFIG_PARAMETERS": f"'core.fsmonitor={script}'",
        }
        with patch.dict(os.environ, injected):
            self.assertTrue(
                self.hook_runs(["git", "status", "--porcelain"], self.first),
                "the injection does not run the hook, so the test proves nothing",
            )
            code, _out, _ = git_run(["status", "--porcelain"], self.first)
        self.assertEqual(code, 0)
        self.assertFalse(
            self.marker.exists(), "the shared status path ran the injected hook"
        )

    def test_status_path_does_not_run_a_hook_named_after_the_disabled_value(
        self,
    ) -> None:
        # Git 2.35.1 and earlier read the boolean values of core.fsmonitor
        # as hook pathnames, so a hook named after the value would run.
        hook = self.first / ".git" / "hooks" / "false"
        hook.parent.mkdir(parents=True, exist_ok=True)
        hook.write_text(
            "#!/bin/sh\n"
            f"printf ran > '{self.marker}'\n"
            "exit 0\n",
            encoding="utf-8",
        )
        hook.chmod(0o755)
        code, _out, _ = git_run(["status", "--porcelain"], self.first)
        self.assertEqual(code, 0)
        self.assertFalse(
            self.marker.exists(), "the shared status path ran the hook"
        )

    def test_status_path_still_reports_the_working_tree(self) -> None:
        (self.first / "untracked.txt").write_text("new\n", encoding="utf-8")
        code, out, _ = git_run(["status", "--porcelain"], self.first)
        self.assertEqual(code, 0)
        self.assertIn("untracked.txt", out)

    def test_repository_status_does_not_run_the_configured_fsmonitor_hook(
        self,
    ) -> None:
        script = self.marker_script("status-fsmonitor.sh")
        self.git("config", "core.fsmonitor", str(script), cwd=self.first)
        self.assertTrue(
            self.hook_runs(["git", "status", "--porcelain"], self.first),
            "the fixture does not run the hook, so the test proves nothing",
        )
        result = repository.status(self.first)
        self.assertFalse(result["dirty"])
        self.assertFalse(
            self.marker.exists(), "the status path ran the hook"
        )


class SharedCommandLineTests(GitEnvironmentSecurityCase):
    def test_the_shared_command_line_disables_fsmonitor_for_every_git_version(
        self,
    ) -> None:
        commands: list[list[str]] = []
        real_run = subprocess.run

        def spy(command, *args, **kwargs):
            commands.append(list(command))
            return real_run(command, *args, **kwargs)

        with patch.object(errors.subprocess, "run", spy):
            code, _out, _ = git_run(["status", "--porcelain"], self.first)
        self.assertEqual(code, 0)
        self.assertTrue(commands)
        for command in commands:
            self.assertIn("core.fsmonitor=", command)
            self.assertNotIn("core.fsmonitor=false", command)


class DivergentRepositoryTests(GitEnvironmentSecurityCase):
    def redirection(self) -> dict[str, str]:
        return {
            "GIT_DIR": str(self.first / ".git"),
            "GIT_WORK_TREE": str(self.first),
        }

    def test_discovery_uses_the_ignore_rules_of_the_scanned_repository(
        self,
    ) -> None:
        (self.first / ".gitignore").write_text("notes/\n", encoding="utf-8")
        for repository_root in (self.first, self.second):
            (repository_root / "notes").mkdir()
            (repository_root / "notes" / "page.md").write_text(
                "page\n", encoding="utf-8"
            )
        with patch.dict(os.environ, self.redirection()):
            result = discovery.discover_candidates(self.second)
        self.assertNotIn("ignored", result.exclusions)
        self.assertIn(
            "notes/page.md",
            [document.path for document in result.documents],
        )

    def test_private_storage_is_checked_in_the_repository_that_contains_it(
        self,
    ) -> None:
        (self.first / ".gitignore").write_text(
            ".projectbrain-private/\n", encoding="utf-8"
        )
        (self.first / ".projectbrain-private").mkdir()
        (self.second / ".projectbrain-private").mkdir()
        with patch.dict(os.environ, self.redirection()):
            storage = preflight_private_storage(self.second)
        self.assertFalse(storage.ok)
        self.assertIn("not ignored", storage.reason)


class RobustnessTests(GitEnvironmentSecurityCase):
    def test_non_utf8_output_is_reported_instead_of_raising(self) -> None:
        (self.first / os.fsdecode(b"invalid-\xff-name.txt")).write_bytes(b"x\n")
        code, out, _ = git_run(["status", "--porcelain=v1", "-z"], self.first)
        self.assertEqual(code, 0)
        self.assertIn("\udcff", out)

    def test_a_hanging_git_command_fails_with_a_controlled_error(self) -> None:
        fake = self.base / "bin"
        fake.mkdir()
        script = fake / "git"
        script.write_text("#!/bin/sh\nexec sleep 5\n", encoding="utf-8")
        script.chmod(0o755)
        path = f"{fake}{os.pathsep}{os.environ['PATH']}"
        with (
            patch.dict(os.environ, {"PATH": path}),
            patch.object(errors, "GIT_TIMEOUT_SECONDS", 0.5),
            self.assertRaisesRegex(ProjectBrainError, "timed out"),
        ):
            git_run(["status", "--porcelain"], self.first)

    def test_a_hanging_discovery_git_command_fails_with_a_controlled_error(
        self,
    ) -> None:
        fake = self.base / "bin"
        fake.mkdir()
        script = fake / "git"
        script.write_text("#!/bin/sh\nexec sleep 5\n", encoding="utf-8")
        script.chmod(0o755)
        path = f"{fake}{os.pathsep}{os.environ['PATH']}"
        with (
            patch.dict(os.environ, {"PATH": path}),
            patch.object(discovery, "GIT_TIMEOUT_SECONDS", 0.5),
            self.assertRaisesRegex(ProjectBrainError, "timed out"),
        ):
            discovery.discover_candidates(self.first)

    def test_the_ingestion_environment_matches_the_shared_environment(self) -> None:
        self.assertEqual(ingestion.git_environment(), git_environment())


if __name__ == "__main__":
    unittest.main()

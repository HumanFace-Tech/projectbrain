"""Tests for the error classes and Git helpers in projectbrain.errors."""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from projectbrain import errors
from projectbrain.errors import (
    NotAGitRepository,
    ProjectBrainError,
    _contains,
    git_environment,
    git_root,
    git_run,
)


class ErrorClassTests(unittest.TestCase):
    def test_project_brain_error_default_construction(self) -> None:
        error = ProjectBrainError()
        self.assertEqual(str(error), "")
        self.assertEqual(error.args, ())

    def test_project_brain_error_single_message(self) -> None:
        error = ProjectBrainError("boom")
        self.assertEqual(str(error), "boom")
        self.assertEqual(error.args, ("boom",))

    def test_project_brain_error_multiple_arguments(self) -> None:
        error = ProjectBrainError("a", 1)
        self.assertEqual(str(error), "('a', 1)")
        self.assertEqual(error.args, ("a", 1))

    def test_project_brain_error_is_caught_as_itself_and_exception(self) -> None:
        with self.assertRaises(ProjectBrainError) as context:
            raise ProjectBrainError("failure")
        self.assertEqual(str(context.exception), "failure")

        with self.assertRaises(Exception) as context:
            raise ProjectBrainError("ordinary failure")
        self.assertIsInstance(context.exception, ProjectBrainError)

    def test_not_a_git_repository_construction_and_inheritance(self) -> None:
        error = NotAGitRepository("not inside")
        self.assertEqual(str(error), "not inside")
        self.assertEqual(error.args, ("not inside",))
        self.assertIsInstance(error, NotAGitRepository)
        self.assertIsInstance(error, ProjectBrainError)
        self.assertIsInstance(error, Exception)
        self.assertTrue(issubclass(NotAGitRepository, ProjectBrainError))

    def test_not_a_git_repository_is_caught_as_project_brain_error(self) -> None:
        with self.assertRaises(ProjectBrainError) as context:
            raise NotAGitRepository("not inside")
        self.assertIsInstance(context.exception, NotAGitRepository)
        self.assertEqual(str(context.exception), "not inside")

    def test_exports_and_default_timeout(self) -> None:
        self.assertEqual(
            errors.__all__,
            [
                "GIT_TIMEOUT_SECONDS",
                "NotAGitRepository",
                "ProjectBrainError",
                "git_environment",
                "git_root",
                "git_run",
            ],
        )
        self.assertEqual(errors.GIT_TIMEOUT_SECONDS, 15.0)


class GitEnvironmentTests(unittest.TestCase):
    def test_all_redirection_variables_are_removed(self) -> None:
        injected = {name: "ambient" for name in errors._GIT_REDIRECT_VARS}
        injected["SAFE_VALUE"] = "keep"
        with patch.dict(os.environ, injected, clear=True):
            environment = git_environment()
        for name in errors._GIT_REDIRECT_VARS:
            with self.subTest(name=name):
                self.assertNotIn(name, environment)
        self.assertEqual(environment["SAFE_VALUE"], "keep")

    def test_configuration_variables_are_removed(self) -> None:
        injected = {
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "core.fsmonitor",
            "GIT_CONFIG_VALUE_0": "/bin/false",
            "GIT_CONFIG_PARAMETERS": "'core.fsmonitor=/bin/false'",
            "GIT_CONFIG_GLOBAL": "/tmp/global-config",
            "GIT_CONFIG_SYSTEM": "/tmp/system-config",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_ANYTHING": "value",
        }
        with patch.dict(os.environ, injected, clear=True):
            environment = git_environment()
        for name in injected:
            with self.subTest(name=name):
                self.assertNotIn(name, environment)

    def test_forced_values_override_ambient_environment(self) -> None:
        injected = {
            "GIT_OPTIONAL_LOCKS": "1",
            "GIT_TERMINAL_PROMPT": "1",
            "LC_ALL": "fr_FR",
        }
        with patch.dict(os.environ, injected, clear=True):
            environment = git_environment()
        self.assertEqual(environment["GIT_OPTIONAL_LOCKS"], "0")
        self.assertEqual(environment["GIT_TERMINAL_PROMPT"], "0")
        self.assertEqual(environment["LC_ALL"], "C")

    def test_unrelated_variables_are_preserved_without_mutating_process_env(
        self,
    ) -> None:
        injected = {
            "GIT_DIR": "/tmp/other/.git",
            "GIT_CONFIG_COUNT": "1",
            "SAFE_VALUE": "keep",
            "LC_ALL": "fr_FR",
        }
        with patch.dict(os.environ, injected, clear=True):
            before = dict(os.environ)
            environment = git_environment()
            self.assertEqual(dict(os.environ), before)
        self.assertEqual(environment["SAFE_VALUE"], "keep")
        self.assertNotIn("GIT_DIR", environment)
        self.assertNotIn("GIT_CONFIG_COUNT", environment)


class GitRunTests(unittest.TestCase):
    def test_success_builds_command_and_returns_trimmed_output(self) -> None:
        fake = subprocess.CompletedProcess(
            args=["git"],
            returncode=3,
            stdout="line\n\n",
            stderr=" warning \n",
        )
        environment = {"GIT_OPTIONAL_LOCKS": "0", "SAFE_VALUE": "keep"}
        cwd = Path("/tmp/repo")
        with (
            patch.object(
                errors, "git_environment", return_value=environment
            ) as environment_mock,
            patch.object(
                errors.subprocess, "run", return_value=fake
            ) as run_mock,
        ):
            result = git_run(["status", "--porcelain"], cwd)
        self.assertEqual(result, (3, "line", "warning"))
        environment_mock.assert_called_once_with()
        run_mock.assert_called_once_with(
            ["git", "-c", "core.fsmonitor=", "status", "--porcelain"],
            cwd="/tmp/repo",
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="surrogateescape",
            check=False,
            timeout=errors.GIT_TIMEOUT_SECONDS,
            env=environment,
        )

    def test_missing_git_executable_is_translated_with_cause(self) -> None:
        failure = FileNotFoundError("git")
        with patch.object(errors.subprocess, "run", side_effect=failure):
            with self.assertRaises(ProjectBrainError) as context:
                git_run([], Path("/tmp"))
        self.assertEqual(
            str(context.exception), "git executable not found on PATH"
        )
        self.assertIs(context.exception.__cause__, failure)

    def test_timeout_message_uses_first_argument_or_command(self) -> None:
        cases = (
            (
                ["status", "--porcelain"],
                "git status timed out after 0.5s",
            ),
            ([], "git command timed out after 0.5s"),
        )
        for args, expected in cases:
            with self.subTest(args=args):
                failure = subprocess.TimeoutExpired(["git", *args], 0.5)
                with (
                    patch.object(errors, "GIT_TIMEOUT_SECONDS", 0.5),
                    patch.object(
                        errors.subprocess, "run", side_effect=failure
                    ),
                ):
                    with self.assertRaises(ProjectBrainError) as context:
                        git_run(args, Path("/tmp"))
                self.assertEqual(str(context.exception), expected)
                self.assertIs(context.exception.__cause__, failure)

    def test_other_os_error_is_translated_with_cause(self) -> None:
        failure = OSError("denied")
        with patch.object(errors.subprocess, "run", side_effect=failure):
            with self.assertRaises(ProjectBrainError) as context:
                git_run(["status"], Path("/tmp"))
        self.assertEqual(str(context.exception), "git command failed")
        self.assertIs(context.exception.__cause__, failure)


class GitRootTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)

    def test_missing_path_raises_without_running_git(self) -> None:
        start = self.base / "missing-path"
        with patch.object(errors, "git_run") as run_mock:
            with self.assertRaises(NotAGitRepository) as context:
                git_root(start)
            run_mock.assert_not_called()
        self.assertEqual(
            str(context.exception), f"path does not exist: {start}"
        )

    def test_expanduser_failure_becomes_not_a_git_repository(self) -> None:
        start = Path("~/missing-path")
        failure = RuntimeError("no home")
        with patch.object(Path, "expanduser", side_effect=failure):
            with self.assertRaises(NotAGitRepository) as context:
                git_root(start)
        self.assertEqual(
            str(context.exception), f"path does not exist: {start}"
        )
        self.assertIs(context.exception.__cause__, failure)

    def test_failed_or_empty_rev_parse_is_not_a_repository(self) -> None:
        start = self.base / "existing"
        start.mkdir()
        for result in ((128, "", "fatal"), (0, "", "")):
            with self.subTest(result=result):
                with patch.object(errors, "git_run", return_value=result):
                    with self.assertRaises(
                        NotAGitRepository
                    ) as context:
                        git_root(start)
                self.assertEqual(
                    str(context.exception),
                    f"not inside a Git repository: {start}",
                )

    def test_root_not_containing_path_is_rejected(self) -> None:
        start = self.base / "elsewhere"
        start.mkdir()
        reported_root = self.base / "repo"
        with patch.object(
            errors, "git_run", return_value=(0, str(reported_root), "")
        ):
            with self.assertRaises(NotAGitRepository) as context:
                git_root(start)
        self.assertEqual(
            str(context.exception),
            f"path is not inside the Git repository it resolves to: {start}",
        )

    def test_changed_root_on_second_lookup_is_rejected(self) -> None:
        start = self.base / "repo"
        start.mkdir()
        other = self.base / "other"
        responses = [(0, str(start), ""), (0, str(other), "")]
        with patch.object(errors, "git_run", side_effect=responses):
            with self.assertRaises(NotAGitRepository) as context:
                git_root(start)
        self.assertEqual(
            str(context.exception),
            f"Git repository changed while it was inspected: {start}",
        )

    def test_resolves_directory_file_and_symlinked_entry(self) -> None:
        repo = self.base / "repo"
        repo.mkdir()
        file_path = repo / "file.txt"
        file_path.write_text("data\n", encoding="utf-8")
        link = self.base / "repo-link"
        link.symlink_to(repo)
        resolved_repo = Path(os.path.realpath(repo))
        for start in (repo, file_path, link):
            with self.subTest(start=start):
                with patch.object(
                    errors,
                    "git_run",
                    return_value=(0, str(repo), ""),
                ) as run_mock:
                    result = git_root(start)
                self.assertEqual(result, resolved_repo)
                self.assertEqual(run_mock.call_count, 2)
                run_mock.assert_any_call(
                    ["rev-parse", "--show-toplevel"], resolved_repo
                )


class ContainsTests(unittest.TestCase):
    def test_root_itself_and_nested_descendant_are_contained(self) -> None:
        root = Path("/a/b")
        self.assertTrue(_contains(root, Path("/a/b")))
        self.assertTrue(_contains(root, Path("/a/b/c/d")))

    def test_shared_prefix_sibling_and_unrelated_path_are_not_contained(
        self,
    ) -> None:
        root = Path("/a/b")
        self.assertFalse(_contains(root, Path("/a/b-other")))
        self.assertFalse(_contains(root, Path("/x/y")))


if __name__ == "__main__":
    unittest.main()

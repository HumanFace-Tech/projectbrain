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
    def test_project_brain_error_carries_its_message(self) -> None:
        self.assertEqual(str(ProjectBrainError("boom")), "boom")

    def test_not_a_git_repository_is_caught_as_a_project_brain_error(self) -> None:
        with self.assertRaises(ProjectBrainError) as context:
            raise NotAGitRepository("not inside")
        self.assertEqual(str(context.exception), "not inside")


class GitEnvironmentTests(unittest.TestCase):
    def test_repository_redirection_variables_are_removed(self) -> None:
        redirected = {
            "GIT_ALTERNATE_OBJECT_DIRECTORIES": "/tmp/objects",
            "GIT_CEILING_DIRECTORIES": "/tmp",
            "GIT_COMMON_DIR": "/tmp/repo/.git",
            "GIT_DIR": "/tmp/repo/.git",
            "GIT_DISCOVERY_ACROSS_FILESYSTEM": "1",
            "GIT_EXEC_PATH": "/tmp/bin",
            "GIT_GRAFT_FILE": "/tmp/graft",
            "GIT_INDEX_FILE": "/tmp/repo/.git/index",
            "GIT_NAMESPACE": "secret",
            "GIT_NO_REPLACE_OBJECTS": "1",
            "GIT_OBJECT_DIRECTORY": "/tmp/repo/.git/objects",
            "GIT_REPLACE_REF_BASE": "refs/replace/",
            "GIT_SHALLOW_FILE": "/tmp/shallow",
            "GIT_WORK_TREE": "/tmp/repo",
        }
        for name in errors._GIT_REDIRECT_VARS:
            redirected.setdefault(name, "ambient")
        with patch.dict(os.environ, redirected, clear=True):
            environment = git_environment()
        for name in redirected:
            with self.subTest(name=name):
                self.assertNotIn(name, environment)

    def test_forced_values_override_the_ambient_environment(self) -> None:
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

    def test_unrelated_variables_are_preserved(self) -> None:
        with patch.dict(os.environ, {"SAFE_VALUE": "keep"}, clear=True):
            environment = git_environment()
        self.assertEqual(environment["SAFE_VALUE"], "keep")


class GitRunTests(unittest.TestCase):
    def test_returns_the_exit_code_and_the_trimmed_output(self) -> None:
        fake = subprocess.CompletedProcess(
            args=["git"],
            returncode=3,
            stdout="line\n\n",
            stderr=" warning \n",
        )
        environment = {"GIT_OPTIONAL_LOCKS": "0", "SAFE_VALUE": "keep"}
        with (
            patch.object(
                errors, "git_environment", return_value=environment
            ) as environment_mock,
            patch.object(
                errors.subprocess, "run", return_value=fake
            ) as run_mock,
        ):
            result = git_run(["status", "--porcelain"], Path("/tmp/repo"))
        self.assertEqual(result, (3, "line", "warning"))
        environment_mock.assert_called_once_with()
        command = run_mock.call_args.args[0]
        self.assertEqual(command[0], "git")
        self.assertEqual(command[-2:], ["status", "--porcelain"])
        self.assertEqual(run_mock.call_args.kwargs["cwd"], "/tmp/repo")
        self.assertEqual(run_mock.call_args.kwargs["env"], environment)

    def test_missing_git_executable_is_translated_with_cause(self) -> None:
        failure = FileNotFoundError("git")
        with (
            patch.object(errors.subprocess, "run", side_effect=failure),
            self.assertRaises(ProjectBrainError) as context,
        ):
            git_run([], Path("/tmp"))
        self.assertEqual(
            str(context.exception), "git executable not found on PATH"
        )
        self.assertIs(context.exception.__cause__, failure)

    def test_timeout_names_the_command_that_timed_out(self) -> None:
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
                    self.assertRaises(ProjectBrainError) as context,
                ):
                    git_run(args, Path("/tmp"))
                self.assertEqual(str(context.exception), expected)
                self.assertIs(context.exception.__cause__, failure)

    def test_other_os_error_is_translated_with_cause(self) -> None:
        failure = OSError("denied")
        with (
            patch.object(errors.subprocess, "run", side_effect=failure),
            self.assertRaises(ProjectBrainError) as context,
        ):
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
        with (
            patch.object(errors, "git_run") as run_mock,
            self.assertRaises(NotAGitRepository) as context,
        ):
            git_root(start)
        run_mock.assert_not_called()
        self.assertEqual(
            str(context.exception), f"path does not exist: {start}"
        )

    def test_expanduser_failure_becomes_not_a_git_repository(self) -> None:
        start = Path("~/missing-path")
        failure = RuntimeError("no home")
        with (
            patch.object(Path, "expanduser", side_effect=failure),
            self.assertRaises(NotAGitRepository) as context,
        ):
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
                with (
                    patch.object(errors, "git_run", return_value=result),
                    self.assertRaises(NotAGitRepository) as context,
                ):
                    git_root(start)
                self.assertEqual(
                    str(context.exception),
                    f"not inside a Git repository: {start}",
                )

    def test_root_not_containing_path_is_rejected(self) -> None:
        start = self.base / "elsewhere"
        start.mkdir()
        reported_root = self.base / "repo"
        with (
            patch.object(
                errors, "git_run", return_value=(0, str(reported_root), "")
            ),
            self.assertRaises(NotAGitRepository) as context,
        ):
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
        with (
            patch.object(errors, "git_run", side_effect=responses),
            self.assertRaises(NotAGitRepository) as context,
        ):
            git_root(start)
        self.assertEqual(
            str(context.exception),
            f"Git repository changed while it was inspected: {start}",
        )


class ContainsTests(unittest.TestCase):
    def test_only_the_root_itself_and_its_descendants_are_contained(self) -> None:
        root = Path("/a/b")
        self.assertTrue(_contains(root, Path("/a/b")))
        self.assertTrue(_contains(root, Path("/a/b/c/d")))
        self.assertFalse(_contains(root, Path("/a/b-other")))
        self.assertFalse(_contains(root, Path("/x/y")))


if __name__ == "__main__":
    unittest.main()

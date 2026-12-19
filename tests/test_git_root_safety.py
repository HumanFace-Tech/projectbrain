"""Tests for the Git root lookup under ambient repository redirection.

The lookup has to answer one question: which repository contains the path
the caller asked about. The environment of the process that runs the CLI
may point Git at a different repository, and the answer must not follow that
pointer.
"""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from projectbrain import errors, ingestion
from projectbrain.errors import NotAGitRepository, git_environment, git_root, git_run
from projectbrain.ingestion import preflight_private_storage
from projectbrain.repository import repository_root


class GitRootSafetyCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.home = self.base / "home"
        self.home.mkdir()
        self.environment = patch.dict(
            os.environ,
            {
                "HOME": str(self.home),
                "XDG_CONFIG_HOME": str(self.base / "xdg"),
            },
        )
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.first = self.repository("first")
        self.second = self.repository("second")

    def repository(self, name: str) -> Path:
        path = self.base / name
        path.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=path, check=True)
        (path / "tracked.txt").write_text("one\n", encoding="utf-8")
        return path

    def redirection(self) -> dict[str, str]:
        return {
            "GIT_DIR": str(self.second / ".git"),
            "GIT_WORK_TREE": str(self.second),
        }


class GitRootLookupTests(GitRootSafetyCase):
    def test_root_is_the_repository_that_contains_the_requested_path(self) -> None:
        with patch.dict(os.environ, self.redirection()):
            root = git_root(self.first)
            self.assertEqual(root, Path(os.path.realpath(self.first)))
            self.assertEqual(os.environ["GIT_DIR"], str(self.second / ".git"))

    def test_root_resolves_a_subdirectory_and_a_file(self) -> None:
        nested = self.first / "docs"
        nested.mkdir()
        expected = Path(os.path.realpath(self.first))
        self.assertEqual(git_root(nested), expected)
        self.assertEqual(git_root(self.first / "tracked.txt"), expected)

    def test_repository_root_helper_is_not_redirected(self) -> None:
        with patch.dict(os.environ, self.redirection()):
            root = repository_root(self.first)
        self.assertEqual(root, Path(os.path.realpath(self.first)))

    def test_root_refuses_a_path_that_resolves_outside_the_repository(self) -> None:
        escape = self.first / "escape.txt"
        escape.symlink_to(self.second / "tracked.txt")
        with self.assertRaises(NotAGitRepository):
            git_root(escape)

    def test_root_refuses_a_repository_that_changes_while_it_is_inspected(self) -> None:
        answers = [str(self.first), str(self.second)]

        def fake_run(args: list[str], cwd: Path) -> tuple[int, str, str]:
            return 0, answers.pop(0), ""

        with (
            patch.object(errors, "git_run", side_effect=fake_run),
            self.assertRaises(NotAGitRepository),
        ):
            git_root(self.first)
        self.assertEqual(answers, [])

    def test_root_refuses_a_path_that_does_not_exist(self) -> None:
        with self.assertRaises(NotAGitRepository):
            git_root(self.first / "missing")

    def test_root_refuses_a_path_outside_any_repository(self) -> None:
        outside = self.base / "outside"
        outside.mkdir()
        with self.assertRaises(NotAGitRepository):
            git_root(outside)

    def test_root_resolves_a_symlinked_entry_before_it_probes(self) -> None:
        link = self.first / "linked"
        link.symlink_to(self.second)
        self.assertEqual(git_root(link), Path(os.path.realpath(self.second)))

    def test_root_resolves_a_symlinked_file_inside_the_repository(self) -> None:
        nested = self.first / "nested"
        nested.mkdir()
        (nested / "tracked.txt").write_text("two\n", encoding="utf-8")
        link = self.first / "linked.txt"
        link.symlink_to(nested / "tracked.txt")
        self.assertEqual(git_root(link), Path(os.path.realpath(self.first)))

    def test_root_refuses_a_path_whose_home_directory_is_unknown(self) -> None:
        with (
            patch("pathlib.Path.expanduser", side_effect=RuntimeError("no home")),
            self.assertRaises(NotAGitRepository),
        ):
            git_root(self.first)

    def test_root_ignores_configuration_injection(self) -> None:
        injected = {
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "core.fsmonitor",
            "GIT_CONFIG_VALUE_0": "/bin/false",
            "GIT_CONFIG_PARAMETERS": "'core.fsmonitor=/bin/false'",
        }
        with patch.dict(os.environ, injected):
            root = git_root(self.first)
        self.assertEqual(root, Path(os.path.realpath(self.first)))

    def test_git_run_ignores_ambient_repository_redirection(self) -> None:
        with patch.dict(os.environ, self.redirection()):
            code, out, _ = git_run(["rev-parse", "--show-toplevel"], self.first)
        self.assertEqual(code, 0)
        self.assertEqual(Path(os.path.realpath(out)), Path(os.path.realpath(self.first)))


class SharedGitEnvironmentTests(GitRootSafetyCase):
    def test_environment_drops_redirection_without_changing_the_process(self) -> None:
        redirected = {
            "GIT_DIR": str(self.second / ".git"),
            "GIT_WORK_TREE": str(self.second),
            "GIT_INDEX_FILE": str(self.second / ".git" / "index"),
            "GIT_OBJECT_DIRECTORY": str(self.second / ".git" / "objects"),
            "GIT_COMMON_DIR": str(self.second / ".git"),
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "core.fsmonitor",
            "GIT_CONFIG_VALUE_0": "/bin/false",
        }
        with patch.dict(os.environ, redirected):
            environment = git_environment()
            for name in redirected:
                self.assertNotIn(name, environment)
            self.assertEqual(os.environ["GIT_DIR"], redirected["GIT_DIR"])
        self.assertIn("PATH", environment)
        self.assertEqual(environment["GIT_OPTIONAL_LOCKS"], "0")
        self.assertNotIn("GIT_DIR", os.environ)

    def test_ingestion_uses_the_shared_environment(self) -> None:
        self.assertEqual(ingestion.git_environment(), git_environment())

    def test_global_and_system_configuration_stay_in_effect(self) -> None:
        environment = git_environment()
        self.assertNotIn("GIT_CONFIG_NOSYSTEM", environment)
        self.assertNotIn("GIT_CONFIG_SYSTEM", environment)
        self.assertNotIn("GIT_CONFIG_GLOBAL", environment)

    def test_global_excludes_are_preserved(self) -> None:
        excludes = self.base / "global-excludes"
        excludes.write_text(".projectbrain-private/\n", encoding="utf-8")
        (self.home / ".gitconfig").write_text(
            f"[core]\n\texcludesFile = {excludes}\n", encoding="utf-8"
        )
        (self.first / ".projectbrain-private").mkdir()

        with patch.dict(os.environ, self.redirection()):
            storage = preflight_private_storage(self.first)
        self.assertTrue(storage.ok, storage.reason)


if __name__ == "__main__":
    unittest.main()

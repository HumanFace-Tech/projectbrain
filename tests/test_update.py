"""Offline tests for `pb update` using a fake uv executable and temporary homes."""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from projectbrain import __version__
from projectbrain.cli import main
from projectbrain.updater import UPSTREAM_SOURCE

FAKE_UV = f"#!{sys.executable}\n" + '''\
import json
import os
import sys
from pathlib import Path

log = Path(os.environ["PB_FAKE_UV_LOG"])
with log.open("a", encoding="utf-8") as stream:
    stream.write(json.dumps(sys.argv[1:]) + "\\n")
code = int(os.environ.get("PB_FAKE_UV_EXIT", "0"))
if code:
    print("fake uv failed", file=sys.stderr)
raise SystemExit(code)
'''


class UpdateTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.home = self.base / "home"
        self.home.mkdir()
        self.prefix = self.base / "prefix"
        self.prefix.mkdir()
        self.receipt = self.prefix / "uv-receipt.toml"
        self.receipt.write_text("[tool]\nrequirements = []\n", encoding="utf-8")
        self.bin_dir = self.base / "bin"
        self.bin_dir.mkdir()
        self.uv = self.bin_dir / "uv"
        self.uv.write_text(FAKE_UV, encoding="utf-8")
        self.uv.chmod(0o755)
        self.log = self.base / "uv.log"
        environment = patch.dict(os.environ, {
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.base / "xdg"),
            "PATH": str(self.bin_dir),
            "PB_FAKE_UV_LOG": str(self.log),
            "PB_FAKE_UV_EXIT": "0",
        })
        environment.start()
        self.addCleanup(environment.stop)
        prefix = patch("projectbrain.updater.sys.prefix", str(self.prefix))
        prefix.start()
        self.addCleanup(prefix.stop)

    def cli(self, *args: str) -> tuple[int, str]:
        stream = io.StringIO()
        with contextlib.redirect_stdout(stream), contextlib.redirect_stderr(stream):
            code = main(list(args))
        return code, stream.getvalue()

    def logged_calls(self) -> list[list[str]]:
        if not self.log.exists():
            return []
        return [
            json.loads(line)
            for line in self.log.read_text(encoding="utf-8").splitlines()
            if line
        ]

    def test_help_lists_update_and_options(self) -> None:
        for args, expected in (
            (("--help",), ("update",)),
            (("update", "--help"), ("--source", "--dry-run", "--yes")),
        ):
            with self.subTest(args=args):
                stream = io.StringIO()
                with contextlib.redirect_stdout(stream), self.assertRaises(SystemExit) as caught:
                    main(list(args))
                self.assertEqual(caught.exception.code, 0)
                for value in expected:
                    self.assertIn(value, stream.getvalue())

    def test_dry_run_previews_without_invoking_uv(self) -> None:
        code, output = self.cli("update", "--dry-run")
        self.assertEqual(code, 0, output)
        self.assertIn(__version__, output)
        self.assertIn(UPSTREAM_SOURCE, output)
        self.assertIn("uv tool install --force --reinstall", output)
        self.assertIn(UPSTREAM_SOURCE, output)
        self.assertIn("Dry run; nothing changed.", output)
        self.assertEqual(self.logged_calls(), [])

    def test_yes_invokes_uv_once_with_default_source(self) -> None:
        code, output = self.cli("update", "--yes")
        self.assertEqual(code, 0, output)
        self.assertEqual(
            self.logged_calls(),
            [["tool", "install", "--force", "--reinstall", UPSTREAM_SOURCE]],
        )
        self.assertIn("Update command completed", output)
        self.assertIn("harness profile assets are unchanged", output)
        self.assertIn("pb install", output)

    def test_source_override_is_passed_as_one_argv_element(self) -> None:
        source = "git+https://example.invalid/fork@v2"
        code, output = self.cli("update", "--yes", "--source", source)
        self.assertEqual(code, 0, output)
        self.assertEqual(
            self.logged_calls(),
            [["tool", "install", "--force", "--reinstall", source]],
        )

    def test_non_uv_install_is_refused_without_running_uv(self) -> None:
        self.receipt.unlink()
        code, output = self.cli("update", "--dry-run")
        self.assertEqual(code, 1, output)
        self.assertIn("not a uv tool", output)
        self.assertEqual(self.logged_calls(), [])
        self.assertFalse(self.log.exists())

    def test_missing_uv_fails_without_prompting(self) -> None:
        empty_bin = self.base / "empty-bin"
        empty_bin.mkdir()
        with patch.dict(os.environ, {"PATH": str(empty_bin)}):
            code, output = self.cli("update", "--yes")
        self.assertEqual(code, 1, output)
        self.assertIn("uv executable not found on PATH", output)
        self.assertEqual(self.logged_calls(), [])
        self.assertFalse(self.log.exists())

    def test_non_zero_uv_exit_is_reported_as_failure(self) -> None:
        with patch.dict(os.environ, {"PB_FAKE_UV_EXIT": "3"}):
            code, output = self.cli("update", "--yes")
        self.assertEqual(code, 1, output)
        self.assertIn("exit code 3", output)
        self.assertNotIn("Update command completed", output)
        self.assertEqual(len(self.logged_calls()), 1)

    def test_non_interactive_without_yes_requires_explicit_confirmation(self) -> None:
        code, output = self.cli("update")
        self.assertEqual(code, 1, output)
        self.assertIn("confirmation requires an interactive terminal", output)
        self.assertEqual(self.logged_calls(), [])
        self.assertFalse(self.log.exists())

    def test_declining_confirmation_cancels_without_running_uv(self) -> None:
        with patch("projectbrain.cli.confirm", return_value=False) as confirm:
            code, output = self.cli("update")
        confirm.assert_called_once_with("Update Project Brain now?")
        self.assertEqual(code, 0, output)
        self.assertIn("Cancelled.", output)
        self.assertEqual(self.logged_calls(), [])
        self.assertFalse(self.log.exists())

    def test_source_control_characters_are_escaped(self) -> None:
        source = "bad\n\x1b[31m"
        code, output = self.cli("update", "--dry-run", "--source", source)
        self.assertEqual(code, 0, output)
        self.assertNotIn("\x1b", output)
        self.assertIn("Target source: bad\\u000a\\u001b[31m", output)
        self.assertNotIn("bad\n\x1b", output)

    def test_dry_run_works_outside_a_git_repository(self) -> None:
        empty = self.base / "empty"
        empty.mkdir()
        previous = Path.cwd()
        os.chdir(empty)
        self.addCleanup(os.chdir, previous)
        code, output = self.cli("update", "--dry-run")
        self.assertEqual(code, 0, output)
        self.assertIn("Dry run; nothing changed.", output)
        self.assertEqual(self.logged_calls(), [])

    def test_ascii_stdout_escapes_non_utf8_source_safely(self) -> None:
        wrapper = io.TextIOWrapper(
            io.BytesIO(), encoding="ascii", errors="strict", write_through=True
        )
        with contextlib.redirect_stdout(wrapper):
            code = main([
                "update", "--dry-run",
                "--source", "git+https://example.invalid/caf\u00e9@v1",
            ])
        wrapper.flush()
        output = wrapper.buffer.getvalue().decode("ascii")
        self.assertEqual(code, 0, output)
        self.assertIn("caf\\xe9@v1", output)
        self.assertNotIn("Traceback", output)
        wrapper.close()

    def test_update_leaves_project_and_profile_files_unchanged(self) -> None:
        repo = self.base / "repo"
        repo.mkdir()
        (repo / ".projectbrain.toml").write_text("knowledge_path = \"knowledge\"\n")
        (repo / "knowledge").mkdir()
        (repo / "knowledge/overview.md").write_text("# Overview\n", encoding="utf-8")
        profile = self.home / ".config/opencode/skills/project-brain"
        profile.mkdir(parents=True)
        (profile / "SKILL.md").write_text("# Installed\n", encoding="utf-8")
        before = sorted(
            (path.relative_to(self.base).as_posix(), path.read_bytes())
            for path in self.base.rglob("*")
            if path.is_file() and path != self.log
        )
        previous = Path.cwd()
        os.chdir(repo)
        self.addCleanup(os.chdir, previous)
        code, output = self.cli("update", "--yes")
        self.assertEqual(code, 0, output)
        after = sorted(
            (path.relative_to(self.base).as_posix(), path.read_bytes())
            for path in self.base.rglob("*")
            if path.is_file() and path != self.log
        )
        self.assertEqual(before, after)

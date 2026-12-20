"""Offline CLI tests for the Claude pre-dispatch standing-policy check.

Every case uses a synthetic temporary repository, fake home and environment
only. No test launches Claude, reads a real profile or credentials, contacts a
network endpoint, or makes a model call.
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

from test_projectbrain import ProjectCase

from projectbrain import cli
from projectbrain.curation import CLAUDE_CURATION_UNAVAILABLE
from projectbrain.repository import CURATION_MANIFEST_PREFIX
from projectbrain.run_history import read_run_history

POLICY_MODEL = "claude-sonnet-4-5"
POLICY_PROVIDER = "anthropic"
POLICY_ENDPOINT = "https://api.example.com/v1"


class ClaudePolicyCliCase(ProjectCase):
    def write_policy(
        self,
        records: list[dict[str, object]] | None = None,
        name: str = "policy.json",
    ) -> Path:
        if records is None:
            records = [{
                "model": POLICY_MODEL,
                "provider": POLICY_PROVIDER,
                "endpoint": POLICY_ENDPOINT,
                "project": os.path.realpath(self.root),
            }]
        path = self.base / name
        path.write_text(
            json.dumps({"version": 1, "records": records}),
            encoding="utf-8",
        )
        return path

    def claude_flags(self, policy: Path) -> list[str]:
        return [
            "--claude-policy", str(policy),
            "--claude-provider", POLICY_PROVIDER,
            "--claude-endpoint", POLICY_ENDPOINT,
        ]

    def fake_claude(self) -> tuple[Path, Path]:
        binary = self.base / "bin"
        binary.mkdir(exist_ok=True)
        marker = self.base / "claude-called"
        executable = binary / "claude"
        executable.write_text(
            f"#!/bin/sh\necho called > {marker}\n",
            encoding="utf-8",
        )
        executable.chmod(0o755)
        return binary, marker

    def history_path(self) -> Path:
        git_dir = self.git("rev-parse", "--absolute-git-dir")
        return (
            Path(os.path.realpath(git_dir)) / "projectbrain" / "run-history.json"
        )

    def assert_run_history_unchanged(
        self,
        expected: tuple[
            bytes,
            dict[str, object],
            tuple[int, int, int],
        ] | None = None,
    ) -> None:
        history = read_run_history(self.root)
        self.assertTrue(history.available, history.reason)
        path = self.history_path()
        if expected is None:
            self.assertFalse(path.parent.exists())
            self.assertFalse((path.parent / "run-history.lock").exists())
            self.assertFalse(path.exists())
            self.assertIsNone(history.latest_attempt)
            self.assertIsNone(history.latest_success)
            self.assertIsNone(history.latest_partial)
            self.assertEqual(
                history.outcome_counts,
                {"success": 0, "partial": 0, "failure": 0, "cancelled": 0},
            )
            self.assertEqual(history.samples, ())
            return
        expected_bytes, expected_manifest, expected_stat = expected
        stat = path.stat()
        self.assertEqual(
            (stat.st_ino, stat.st_mtime_ns, stat.st_mode),
            expected_stat,
        )
        self.assertEqual(path.read_bytes(), expected_bytes)
        self.assertEqual(history.manifest(), expected_manifest)

    @contextlib.contextmanager
    def offline_claude(self):
        binary, marker = self.fake_claude()
        claude_config = self.base / "claude-config"
        environment = {
            "PATH": str(binary) + os.pathsep + os.environ.get("PATH", ""),
            "CLAUDE_CONFIG_DIR": str(claude_config),
            "HOME": str(self.home),
        }
        real_run = subprocess.run

        def guarded_run(argv: object, *args: object, **kwargs: object):
            if argv and str(argv[0]) in {"claude", "opencode", "hermes"}:
                raise AssertionError("harness launched")
            return real_run(argv, *args, **kwargs)

        with (
            patch.dict(os.environ, environment),
            patch("projectbrain.cli.run_curation") as run,
            patch(
                "projectbrain.cli.confirm",
                side_effect=AssertionError("prompted"),
            ),
            patch(
                "projectbrain.cli.prompt_module",
                side_effect=AssertionError("prompted"),
            ),
            patch(
                "projectbrain.curation.subprocess.run",
                side_effect=guarded_run,
            ) as spawn,
        ):
            run.return_value = 0
            yield marker, claude_config, run, spawn

    def assert_no_harness_spawned(self, spawn: object) -> None:
        for call in spawn.call_args_list:
            argv = call.args[0] if call.args else []
            self.assertNotIn(
                argv[0] if argv else None, {"claude", "opencode", "hermes"}
            )

    def assert_no_side_effects(
        self,
        marker: Path,
        claude_config: Path,
        run: object,
        spawn: object,
        history: tuple[
            bytes,
            dict[str, object],
            tuple[int, int, int],
        ] | None = None,
    ) -> None:
        run.assert_not_called()
        self.assertFalse(marker.exists())
        self.assertFalse((self.root / ".projectbrain.lock").exists())
        self.assertEqual(
            list(self.root.glob(f"{CURATION_MANIFEST_PREFIX}*")), []
        )
        self.assertFalse(claude_config.exists())
        self.assert_run_history_unchanged(history)


class ClaudePolicyPreDispatchTests(ClaudePolicyCliCase):
    def test_matching_policy_reaches_dispatch_without_launching_outside_the_route(self) -> None:
        self.init()
        self.write("README.md", "# Project\n")
        policy = self.write_policy()

        with self.offline_claude() as (marker, claude_config, run, spawn):
            code, output = self.cli(
                "curate", "initial",
                "--harness", "claude", "--model", POLICY_MODEL,
                *self.claude_flags(policy),
                "--run", "--yes",
            )

        self.assertEqual(code, 0, output)
        self.assertNotIn(CLAUDE_CURATION_UNAVAILABLE, output)
        self.assertEqual(run.call_count, 1)
        self.assertIsNotNone(run.call_args.kwargs.get("claude_binding"))
        self.assertFalse(marker.exists())
        self.assertFalse((self.root / ".projectbrain.lock").exists())
        self.assertEqual(
            list(self.root.glob(f"{CURATION_MANIFEST_PREFIX}*")), []
        )
        self.assertFalse(claude_config.exists())
        self.assert_no_harness_spawned(spawn)

    def test_matching_config_model_and_project_reaches_dispatch(self) -> None:
        from projectbrain.repository import Config

        self.init(Config(harness="claude", model=POLICY_MODEL))
        self.write("README.md", "# Project\n")
        policy = self.write_policy()

        with self.offline_claude() as (marker, claude_config, run, spawn):
            code, output = self.cli(
                "curate", "initial",
                *self.claude_flags(policy),
                "--run", "--yes",
            )

        self.assertEqual(code, 0, output)
        self.assertNotIn(CLAUDE_CURATION_UNAVAILABLE, output)
        self.assertEqual(run.call_count, 1)
        self.assertFalse(marker.exists())
        self.assertFalse((self.root / ".projectbrain.lock").exists())
        self.assertEqual(
            list(self.root.glob(f"{CURATION_MANIFEST_PREFIX}*")), []
        )
        self.assertFalse(claude_config.exists())
        self.assert_no_harness_spawned(spawn)

    def test_missing_policy_flags_refuse_before_dispatch(self) -> None:
        self.init()
        self.write("README.md", "# Project\n")
        policy = self.write_policy()

        cases = (
            [],
            ["--claude-policy", str(policy)],
            ["--claude-provider", POLICY_PROVIDER],
            ["--claude-endpoint", POLICY_ENDPOINT],
            [
                "--claude-policy", str(policy),
                "--claude-provider", POLICY_PROVIDER,
            ],
        )
        with self.offline_claude() as (marker, claude_config, run, spawn):
            for flags in cases:
                with self.subTest(flags=flags):
                    code, output = self.cli(
                        "curate", "initial",
                        "--harness", "claude", "--model", POLICY_MODEL,
                        *flags,
                        "--run", "--yes",
                    )
                    self.assertEqual(code, 1, output)
                    self.assertIn(
                        "Claude run requires --claude-policy", output
                    )
            self.assert_no_side_effects(marker, claude_config, run, spawn)

    def test_inherited_model_refuses_before_dispatch(self) -> None:
        from projectbrain.repository import Config

        self.init(Config(harness="claude"))
        self.write("README.md", "# Project\n")
        policy = self.write_policy()

        with self.offline_claude() as (marker, claude_config, run, spawn):
            code, output = self.cli(
                "curate", "initial",
                *self.claude_flags(policy),
                "--run", "--yes",
            )

        self.assertEqual(code, 1, output)
        self.assertIn(
            "Claude run requires an explicitly selected model "
            "(no inherited/default model)",
            output,
        )
        self.assert_no_side_effects(marker, claude_config, run, spawn)

    def test_invalid_secret_bearing_inputs_are_not_echoed(self) -> None:
        self.init()
        self.write("README.md", "# Project\n")
        endpoint_secret = "SENTINEL-ENDPOINT-TOKEN-6f1c"
        policy_secret = "SENTINEL-POLICY-TOKEN-93ad"
        endpoint = f"https://user:{endpoint_secret}@api.example.com/v1"
        missing_policy = self.base / f"{policy_secret}-missing.json"

        with self.offline_claude() as (marker, claude_config, run, spawn):
            code, output = self.cli(
                "curate", "initial",
                "--harness", "claude", "--model", POLICY_MODEL,
                "--claude-policy", str(missing_policy),
                "--claude-provider", POLICY_PROVIDER,
                "--claude-endpoint", endpoint,
                "--run", "--yes",
            )
            self.assertEqual(code, 1, output)
            self.assertIn("standing policy does not exist", output)
            self.assertNotIn(endpoint_secret, output)
            self.assertNotIn(policy_secret, output)

            policy = self.write_policy(name=f"{policy_secret}.json")
            code, output = self.cli(
                "curate", "initial",
                "--harness", "claude", "--model", POLICY_MODEL,
                "--claude-policy", str(policy),
                "--claude-provider", POLICY_PROVIDER,
                "--claude-endpoint", endpoint,
                "--run", "--yes",
            )
            self.assertEqual(code, 1, output)
            self.assertIn("standing policy endpoint is unsafe", output)
            self.assertNotIn(endpoint_secret, output)
            self.assertNotIn(policy_secret, output)
            self.assert_no_side_effects(marker, claude_config, run, spawn)

    def test_malformed_policy_refuses_before_dispatch(self) -> None:
        self.init()
        self.write("README.md", "# Project\n")
        policy = self.base / "malformed.json"
        policy.write_text('{"version": 1,', encoding="utf-8")

        with self.offline_claude() as (marker, claude_config, run, spawn):
            code, output = self.cli(
                "curate", "initial",
                "--harness", "claude", "--model", POLICY_MODEL,
                *self.claude_flags(policy),
                "--run", "--yes",
            )

        self.assertEqual(code, 1, output)
        self.assertIn("malformed JSON", output)
        self.assert_no_side_effects(marker, claude_config, run, spawn)

    def test_exact_tuple_mismatch_refuses_before_dispatch(self) -> None:
        self.init()
        self.write("README.md", "# Project\n")
        project = os.path.realpath(self.root)
        policy = self.write_policy([
            {
                "model": POLICY_MODEL,
                "provider": POLICY_PROVIDER,
                "endpoint": POLICY_ENDPOINT,
                "project": project,
            },
            {
                "model": "claude-opus-4-5",
                "provider": "bedrock",
                "endpoint": "https://bedrock.example.com/v1",
                "project": project,
            },
        ])
        mismatches = (
            ("claude-opus-4-5", POLICY_PROVIDER, POLICY_ENDPOINT),
            (POLICY_MODEL, "bedrock", POLICY_ENDPOINT),
            (POLICY_MODEL, POLICY_PROVIDER, "https://other.example.com/v1"),
            (POLICY_MODEL, "bedrock", POLICY_ENDPOINT),
        )
        with self.offline_claude() as (marker, claude_config, run, spawn):
            for model, provider, endpoint in mismatches:
                with self.subTest(model=model, provider=provider, endpoint=endpoint):
                    code, output = self.cli(
                        "curate", "initial",
                        "--harness", "claude", "--model", model,
                        "--claude-policy", str(policy),
                        "--claude-provider", provider,
                        "--claude-endpoint", endpoint,
                        "--run", "--yes",
                    )
                    self.assertEqual(code, 1, output)
                    self.assertIn("requested binding is not present", output)
            self.assert_no_side_effects(marker, claude_config, run, spawn)

    def test_project_scope_mismatch_refuses_before_dispatch(self) -> None:
        self.init()
        self.write("README.md", "# Project\n")
        policy = self.write_policy([{
            "model": POLICY_MODEL,
            "provider": POLICY_PROVIDER,
            "endpoint": POLICY_ENDPOINT,
            "project": os.path.realpath(self.base / "other-project"),
        }])

        with self.offline_claude() as (marker, claude_config, run, spawn):
            code, output = self.cli(
                "curate", "initial",
                "--harness", "claude", "--model", POLICY_MODEL,
                *self.claude_flags(policy),
                "--run", "--yes",
            )

        self.assertEqual(code, 1, output)
        self.assertIn("requested binding is not present", output)
        self.assert_no_side_effects(marker, claude_config, run, spawn)

    def test_project_path_with_spaces_scoped_and_unscoped_match(self) -> None:
        self.root = self.base / "project with spaces"
        self.root.mkdir()
        self.git("init", "-q")
        self.init()
        self.write("README.md", "# Project\n")
        scoped = self.write_policy(name="spaced-scoped.json")
        unscoped = self.write_policy([{
            "model": POLICY_MODEL,
            "provider": POLICY_PROVIDER,
            "endpoint": POLICY_ENDPOINT,
        }], name="spaced-unscoped.json")

        with self.offline_claude() as (marker, claude_config, run, spawn):
            for policy in (scoped, unscoped):
                with self.subTest(policy=policy.name):
                    code, output = self.cli(
                        "curate", "initial",
                        "--harness", "claude", "--model", POLICY_MODEL,
                        *self.claude_flags(policy),
                        "--run", "--yes",
                    )
                    self.assertEqual(code, 0, output)
                    self.assertNotIn("standing policy", output)
                    self.assertNotIn(CLAUDE_CURATION_UNAVAILABLE, output)
            self.assertEqual(run.call_count, 2)
            self.assertFalse(marker.exists())
            self.assertFalse(claude_config.exists())
            self.assert_no_harness_spawned(spawn)

    def test_project_control_and_noncanonical_values_refuse(self) -> None:
        self.root = self.base / "project with spaces"
        self.root.mkdir()
        self.git("init", "-q")
        self.init()
        self.write("README.md", "# Project\n")
        project = os.path.realpath(self.root)
        bad_projects = (
            project + "\x00",
            project + "\n",
            project + "/../project with spaces",
            project.replace("project with spaces", "project with spaces\\x"),
        )
        policies = [
            self.write_policy([{
                "model": POLICY_MODEL,
                "provider": POLICY_PROVIDER,
                "endpoint": POLICY_ENDPOINT,
                "project": bad,
            }], name=f"bad-project-{index}.json")
            for index, bad in enumerate(bad_projects)
        ]
        with self.offline_claude() as (marker, claude_config, run, spawn):
            for policy in policies:
                with self.subTest(policy=policy.name):
                    code, output = self.cli(
                        "curate", "initial",
                        "--harness", "claude", "--model", POLICY_MODEL,
                        *self.claude_flags(policy),
                        "--run", "--yes",
                    )
                    self.assertEqual(code, 1, output)
                    self.assertIn("standing policy project is invalid", output)
                    self.assertNotIn(project, output)
            self.assert_no_side_effects(marker, claude_config, run, spawn)

    def test_changed_and_replaced_policy_refuses_before_unavailable(self) -> None:
        self.init()
        self.write("README.md", "# Project\n")
        real_prepare = cli.prepare_binding

        def change_after_prepare(policy_object: object, requested: object):
            prepared = real_prepare(policy_object, requested)
            policy.write_text(policy.read_text(encoding="utf-8") + " ",
                              encoding="utf-8")
            return prepared

        def replace_after_prepare(policy_object: object, requested: object):
            prepared = real_prepare(policy_object, requested)
            replacement = policy.with_name("replacement.json")
            replacement.write_bytes(policy.read_bytes())
            os.replace(replacement, policy)
            return prepared

        for name, mutate in (
            ("changed", change_after_prepare),
            ("replaced", replace_after_prepare),
        ):
            with self.subTest(name=name), self.offline_claude() as (
                marker, claude_config, run, spawn
            ):
                policy = self.write_policy(name=f"{name}.json")
                with patch(
                    "projectbrain.cli.prepare_binding", side_effect=mutate
                ) as prepare:
                    code, output = self.cli(
                        "curate", "initial",
                        "--harness", "claude", "--model", POLICY_MODEL,
                        *self.claude_flags(policy),
                        "--run", "--yes",
                    )
                prepare.assert_called_once()
                self.assertEqual(code, 1, output)
                self.assertIn("standing policy changed since it was pinned", output)
                self.assertNotIn(CLAUDE_CURATION_UNAVAILABLE, output)
                self.assert_no_side_effects(marker, claude_config, run, spawn)

    def test_refusals_leave_preexisting_run_history_unchanged(self) -> None:
        self.init()
        self.write("README.md", "# Project\n")
        record = {
            "run_id": "run-" + "0123456789abcdef" * 2,
            "outcome": "success",
            "scope": "initial",
            "started_at_ms": 1_700_000_000_000,
            "ended_at_ms": 1_700_000_000_042,
            "duration_ms": 42,
            "input_count": 1,
        }
        payload = {
            "version": 1,
            "latest_attempt": record,
            "latest_success": record,
            "latest_partial": None,
            "outcome_counts": {
                "success": 1,
                "partial": 0,
                "failure": 0,
                "cancelled": 0,
            },
            "samples": [{
                "scope": "initial",
                "input_count": 1,
                "duration_ms": 42,
            }],
        }
        synthetic_bytes = (
            json.dumps(payload, indent=2) + "\n"
        ).encode("utf-8")
        history_path = self.history_path()
        history_path.parent.mkdir(mode=0o700, exist_ok=True)
        history_path.parent.chmod(0o700)
        history_path.write_bytes(synthetic_bytes)
        history_path.chmod(0o600)
        before = read_run_history(self.root)
        self.assertTrue(before.available, before.reason)
        self.assertIsNotNone(before.latest_attempt)
        history_stat = history_path.stat()
        baseline = (
            synthetic_bytes,
            before.manifest(),
            (
                history_stat.st_ino,
                history_stat.st_mtime_ns,
                history_stat.st_mode,
            ),
        )
        policy = self.write_policy()
        real_prepare = cli.prepare_binding

        def change_after_prepare(policy_object: object, requested: object):
            prepared = real_prepare(policy_object, requested)
            policy.write_text(
                policy.read_text(encoding="utf-8") + " ",
                encoding="utf-8",
            )
            return prepared

        with self.offline_claude() as (marker, claude_config, run, spawn):
            code, output = self.cli(
                "curate", "initial",
                "--harness", "claude", "--model", POLICY_MODEL,
                *self.claude_flags(policy),
                "--run", "--yes",
            )
            self.assertEqual(code, 0, output)
            self.assertNotIn(CLAUDE_CURATION_UNAVAILABLE, output)
            self.assertEqual(run.call_count, 1)
            run.reset_mock()
            self.assert_run_history_unchanged(baseline)
            self.assertFalse(marker.exists())
            self.assertFalse((self.root / ".projectbrain.lock").exists())
            self.assert_no_harness_spawned(spawn)

            code, output = self.cli(
                "curate", "initial",
                "--harness", "claude", "--model", POLICY_MODEL,
                "--run", "--yes",
            )
            self.assertEqual(code, 1, output)
            self.assertIn("Claude run requires --claude-policy", output)
            self.assert_no_side_effects(
                marker, claude_config, run, spawn, baseline
            )

            with patch(
                "projectbrain.cli.prepare_binding",
                side_effect=change_after_prepare,
            ):
                code, output = self.cli(
                    "curate", "initial",
                    "--harness", "claude", "--model", POLICY_MODEL,
                    *self.claude_flags(policy),
                    "--run", "--yes",
                )
            self.assertEqual(code, 1, output)
            self.assertIn(
                "standing policy changed since it was pinned", output
            )
            self.assert_no_side_effects(
                marker, claude_config, run, spawn, baseline
            )


class ClaudeOptionHarnessValidationTests(ClaudePolicyCliCase):
    def test_claude_only_options_refuse_for_other_harnesses(self) -> None:
        self.init()
        self.write("README.md", "# Project\n")
        policy = self.write_policy()
        options = (
            ("--claude-policy", str(policy)),
            ("--claude-provider", POLICY_PROVIDER),
            ("--claude-endpoint", POLICY_ENDPOINT),
        )
        with self.offline_claude() as (marker, claude_config, run, spawn):
            for harness in ((), ("--harness", "opencode"), ("--harness", "hermes")):
                for flag, value in options:
                    args = ("curate", "initial", *harness, flag, value)
                    with self.subTest(args=args):
                        code, output = self.cli(*args)
                        self.assertEqual(code, 1, output)
                        self.assertIn(
                            "Claude policy options require --harness claude",
                            output,
                        )
            self.assert_no_side_effects(marker, claude_config, run, spawn)


if __name__ == "__main__":
    unittest.main()

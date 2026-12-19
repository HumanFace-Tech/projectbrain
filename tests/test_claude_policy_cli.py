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
            yield marker, claude_config, run, spawn

    def assert_no_side_effects(
        self,
        marker: Path,
        claude_config: Path,
        run: object,
        spawn: object,
    ) -> None:
        run.assert_not_called()
        self.assertFalse(marker.exists())
        self.assertFalse((self.root / ".projectbrain.lock").exists())
        self.assertEqual(
            list(self.root.glob(f"{CURATION_MANIFEST_PREFIX}*")), []
        )
        self.assertFalse(claude_config.exists())


class ClaudePolicyPreDispatchTests(ClaudePolicyCliCase):
    def test_matching_policy_still_refuses_unavailable_without_side_effects(self) -> None:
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

        self.assertEqual(code, 1, output)
        self.assertIn(CLAUDE_CURATION_UNAVAILABLE, output)
        self.assertNotIn("authorized", output.lower())
        self.assert_no_side_effects(marker, claude_config, run, spawn)

    def test_matching_config_model_and_project_is_accepted_before_refusal(self) -> None:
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

        self.assertEqual(code, 1, output)
        self.assertIn(CLAUDE_CURATION_UNAVAILABLE, output)
        self.assert_no_side_effects(marker, claude_config, run, spawn)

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

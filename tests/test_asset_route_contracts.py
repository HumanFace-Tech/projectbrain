"""Route statements in the bundled harness assets.

These tests read the packaged files under ``projectbrain/assets`` and assert
the routing statements they currently contain: no-recursion prohibitions,
no-automatic-dispatch statements, and the manual fallbacks some assets point
at. Coverage is per asset and per statement, not a single rule applied to
every asset: for example, the Claude assets state a delegation to one curator
and the CLI-only model settings, not a manual CLI curation route.

The assertions compare text across assets. They describe what the shipped
prompts say and enforce nothing at runtime.

Scope is the packaged asset files only. Nothing here calls a model, touches a
harness profile, or reaches the network.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

import projectbrain

ASSETS = Path(projectbrain.__file__).parent / "assets"

OPENCODE_COMMAND = ASSETS / "opencode" / "commands" / "curate.md"
OPENCODE_PRIMARY = ASSETS / "opencode" / "agents" / "project-brain.md"
OPENCODE_CURATOR = ASSETS / "opencode" / "agents" / "project-brain-curator.md"
CLAUDE_SKILL = ASSETS / "claude" / "skills" / "curate" / "SKILL.md"
CLAUDE_CURATOR = ASSETS / "claude" / "agents" / "project-brain-curator.md"
SHARED_SKILL = ASSETS / "skills" / "project-brain" / "SKILL.md"
SHARED_CURATION = ASSETS / "skills" / "project-brain" / "references" / "curation.md"
SHARED_DISCOVERY = ASSETS / "skills" / "project-brain" / "references" / "discovery.md"
SHARED_INGESTION = ASSETS / "skills" / "project-brain" / "references" / "ingestion.md"
SHARED_CAPTURE = (
    ASSETS / "skills" / "project-brain" / "references" / "session-capture.md"
)


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def normalized(text: str) -> str:
    """Collapse whitespace so assertions ignore line wrapping."""
    return re.sub(r"\s+", " ", text).strip()


def lowered(path: Path) -> str:
    """Read an asset and collapse it to one lowercase line."""
    return normalized(read(path)).lower()


class NoRecursiveCurationTests(unittest.TestCase):
    """No-recursion and no-automatic-dispatch statements in the assets."""

    def test_opencode_command_forbids_the_recursive_cli_launch(self) -> None:
        text = lowered(OPENCODE_COMMAND)
        self.assertIn(
            "do not change providers or launch `pb curate --run` recursively",
            text,
        )

    def test_opencode_agents_forbid_nested_curation(self) -> None:
        for name, path in (
            ("primary", OPENCODE_PRIMARY),
            ("curator", OPENCODE_CURATOR),
        ):
            text = lowered(path)
            with self.subTest(asset=name):
                self.assertIn("launch nested curation", text)

    def test_opencode_primary_does_not_curate_or_dispatch_itself(self) -> None:
        text = lowered(OPENCODE_PRIMARY)
        self.assertIn(
            "direct the operator to the separate `/curate` command or "
            "manual `pb curate` cli; do not change that route, curate, "
            "or dispatch the curator worker",
            text,
        )

    def test_claude_route_forbids_nested_curation(self) -> None:
        for name, path in (
            ("claude-skill", CLAUDE_SKILL),
            ("claude-curator", CLAUDE_CURATOR),
        ):
            text = lowered(path)
            with self.subTest(asset=name):
                self.assertIn("launch nested curation", text)

    def test_claude_skill_forbids_nested_curation_with_its_prohibitions(self) -> None:
        text = lowered(CLAUDE_SKILL)
        self.assertIn(
            "do not change providers, grant permissions, or launch nested curation",
            text,
        )

    def test_claude_curator_forbids_nested_curation_with_its_prohibitions(self) -> None:
        text = lowered(CLAUDE_CURATOR)
        self.assertIn(
            "do not select an endpoint, alter claude code settings, "
            "grant permissions, or launch nested curation",
            text,
        )

    def test_shared_skill_forbids_recursive_curation(self) -> None:
        text = lowered(SHARED_SKILL)
        self.assertIn(
            "do not recursively launch curation from an already-running curator",
            text,
        )

    def test_shared_skill_does_not_ask_for_a_harness_to_resolve_ambiguity(self) -> None:
        discovery = lowered(SHARED_DISCOVERY)
        self.assertIn(
            "do not launch a harness to resolve ambiguity or let model output "
            "expand the approved paths",
            discovery,
        )

    def test_capture_never_triggers_curation(self) -> None:
        primary = lowered(OPENCODE_PRIMARY)
        curator = lowered(OPENCODE_CURATOR)
        capture = lowered(SHARED_CAPTURE)
        self.assertIn(
            "capture alone does not run curation, edit canonical knowledge, "
            "launch an agent, dispatch the curator worker, or create an "
            "automatic follow-up",
            primary,
        )
        self.assertIn(
            "writing or approving a capture is not curation or a launch, and "
            "must not dispatch this worker or edit knowledge automatically",
            curator,
        )
        self.assertIn(
            "capture never dispatches it automatically",
            curator,
        )
        self.assertIn(
            "no meaningful delta means no capture and no curation launch", capture
        )
        self.assertIn(
            "receipt opt-in is not curation or worker opt-in: curation and any "
            "worker dispatch need their own separate approval and policy",
            capture,
        )


class ManualFallbackTests(unittest.TestCase):
    """Manual fallback statements present in the bundled assets."""

    def test_opencode_primary_points_at_the_manual_routes(self) -> None:
        text = lowered(OPENCODE_PRIMARY)
        self.assertIn(
            "direct the operator to the separate `/curate` command or "
            "manual `pb curate` cli",
            text,
        )
        self.assertIn(
            "offer explicit `/curate` or `pb curate` only when the "
            "operator requests curation",
            text,
        )

    def test_opencode_curator_states_its_manual_invocation_route(self) -> None:
        text = lowered(OPENCODE_CURATOR)
        self.assertIn(
            "this worker runs only when explicitly invoked through `/curate` "
            "or the manual `pb curate` route",
            text,
        )

    def test_opencode_command_leaves_model_selection_to_the_operator(self) -> None:
        text = lowered(OPENCODE_COMMAND)
        self.assertIn(
            "the operator should inspect/select the model before invoking this command",
            text,
        )
        self.assertIn("if unknown, report that uncertainty", text)

    def test_claude_route_delegates_to_one_curator_and_scopes_cli_settings(
        self,
    ) -> None:
        skill = lowered(CLAUDE_SKILL)
        self.assertIn(
            "delegate this work to the `project-brain-curator` subagent", skill
        )
        self.assertIn("do not duplicate or improvise the shared workflow", skill)
        self.assertIn(
            "`.projectbrain.toml` model/provider settings apply only to "
            "`pb curate` cli runs",
            skill,
        )

    def test_claude_curator_declares_the_shared_skill_with_the_manual_route(
        self,
    ) -> None:
        curator = read(CLAUDE_CURATOR)
        self.assertIn("skills: [project-brain]", curator)
        shared = lowered(SHARED_SKILL)
        self.assertIn(
            "`pb curate initial --root .` previews; "
            "`pb curate initial --root . --run` executes after consent",
            shared,
        )
        self.assertIn(
            "do not recursively launch curation from an already-running curator",
            shared,
        )

    def test_shared_skill_states_the_preview_and_consent_split(self) -> None:
        text = lowered(SHARED_SKILL)
        self.assertIn(
            "`pb curate initial --root .` previews; "
            "`pb curate initial --root . --run` executes after consent",
            text,
        )
        self.assertIn(
            "the cli supports five curation modes, not `query` or `capture` "
            "as curation modes",
            text,
        )

    def test_shared_skill_falls_back_to_manual_review_for_unassessed_candidates(
        self,
    ) -> None:
        curation = lowered(SHARED_CURATION)
        self.assertIn(
            "if discovery is empty, incomplete, blocked, or leaves candidates "
            "unassessed, keep that limitation visible and use manual review",
            curation,
        )
        self.assertIn(
            "do not broaden the input set or launch a model to resolve ambiguity",
            curation,
        )

    def test_shared_discovery_falls_back_to_manual_review(self) -> None:
        discovery = lowered(SHARED_DISCOVERY)
        self.assertIn(
            "when assessment is unavailable, failed, or cancelled, keep the "
            "deterministic map and use manual review",
            discovery,
        )
        self.assertIn("report candidates that remain unassessed", discovery)

    def test_shared_capture_falls_back_to_a_manual_write(self) -> None:
        capture = lowered(SHARED_CAPTURE)
        self.assertIn(
            "if tools cannot invoke the cli, use the inbox template only with "
            "a fresh uuid, verified destination, and exclusive creation",
            capture,
        )
        self.assertIn(
            "offer curation only when requested; its cli preview is "
            "`pb curate inbox --root .`, with execution requiring `--run` "
            "and consent",
            capture,
        )

    def test_manual_cli_route_is_the_guarded_one(self) -> None:
        ingestion = lowered(SHARED_INGESTION)
        self.assertIn(
            "native opencode and hermes invocations bypass this cli guard",
            ingestion,
        )
        self.assertIn(
            "the cli runs one guard before any model-backed curation", ingestion
        )


class HermesRouteTests(unittest.TestCase):
    """Hermes route statements in the bundled assets.

    The shared skill routes Hermes to its native ``/project-brain MODE`` skill,
    and the OpenCode agents state that Hermes does not use that agent or a
    custom command. These are the statements the assets make today; they do
    not describe which files a harness may ship.
    """

    def test_shared_skill_routes_hermes_to_its_native_skill(self) -> None:
        text = lowered(SHARED_SKILL)
        self.assertIn("opencode uses `/curate initial`", text)
        self.assertIn(
            "hermes uses its native `/project-brain mode`, including `query` "
            "or `capture`",
            text,
        )

    def test_opencode_agents_state_the_hermes_route(self) -> None:
        for name, path in (
            ("primary", OPENCODE_PRIMARY),
            ("curator", OPENCODE_CURATOR),
        ):
            text = lowered(path)
            with self.subTest(asset=name):
                self.assertIn(
                    "hermes uses its native `/project-brain mode` skill route, "
                    "not this agent or a custom command",
                    text,
                )
                self.assertIn("manual cli and hermes behavior stay unchanged", text)


if __name__ == "__main__":
    unittest.main()

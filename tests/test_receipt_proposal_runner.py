"""Offline tests for the synthetic fake receipt proposal runner.

Every case that starts a child runs the fixed fake executable inside
bubblewrap on a disposable synthetic repository. No model, provider, profile,
journal, acknowledgement, archive or host network is involved.

A case that needs the sandbox or the sealed snapshot is skipped when the host
cannot provide it. Setting ``PB_REQUIRE_SANDBOX=1`` turns those skips into
failures.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any
from unittest.mock import patch

import isolated_receipt_runner as runner

from projectbrain import approved_snapshot
from projectbrain.context_snapshot import ApprovedContextFile
from projectbrain.ingestion import UniquenessEvidence
from projectbrain.isolated_curation import DestinationDecision, ModelDecision
from projectbrain.receipt_snapshot import ApprovedReceipt
from projectbrain.repository import Config, initialize

RECEIPT_ID = "capture-deadbeef-0000-4000-8000-000000000000"
MARKER = "synthetic-payload-marker-4f2c"
BODY = f"Approved synthetic receipt body.\n{MARKER}\n"
DESTINATION = DestinationDecision("fake-destination")
MODEL = ModelDecision("fake-model")

RUNTIME = runner.detect_runtime()
AVAILABLE, UNAVAILABLE_REASON = runner.sandbox_available(RUNTIME)
SEALS_SUPPORTED = approved_snapshot.memfd_supported()


def receipt_text(body: str = BODY) -> str:
    """Return the text of one synthetic pending receipt."""
    return (
        "---\n"
        f"id: {RECEIPT_ID}\n"
        'title: "Reviewed receipt"\n'
        "type: capture\n"
        "status: pending\n"
        "---\n\n"
        f"{body}"
    )


PAGE_ONE = (
    "---\n"
    "id: context-page-one\n"
    'title: "Reviewed context page one"\n'
    "type: concept\n"
    "status: current\n"
    "---\n\n"
    "Approved context body for the reviewer.\n"
)
PAGE_TWO = PAGE_ONE.replace("context-page-one", "context-page-two").replace(
    "context page one", "context page two"
)
CONTEXT_ONE = "knowledge/context-page-one.md"
CONTEXT_TWO = "knowledge/context-page-two.md"


def output_source(text: str) -> str:
    """Return a fake executable that writes one fixed output and settles."""
    quoted = text.replace("'", "'\\''")
    return (
        "#!/bin/bash\nset -u\n"
        f"printf '%s\\n' '{quoted}'\n"
        "read -t 0.3 _ < /dev/zero || true\n"
    )


def result_json(
    *,
    target_id: str,
    base_digest: str,
    receipt_id: str = RECEIPT_ID,
    receipt_digest: str,
    content: str = runner.FIXTURE_CONTENT,
) -> str:
    """Return one one-proposal curation result as JSON text."""
    return json.dumps(
        {
            "proposals": [
                {
                    "target_id": target_id,
                    "base_digest": base_digest,
                    "content": content,
                    "citations": [
                        {
                            "receipt_id": receipt_id,
                            "receipt_digest": receipt_digest,
                        }
                    ],
                }
            ]
        }
    )


def sealed_descriptors() -> list[str]:
    """Return the descriptors that hold a sealed snapshot or manifest."""
    found: list[str] = []
    for entry in os.listdir("/proc/self/fd"):
        try:
            target = os.readlink(f"/proc/self/fd/{entry}")
        except OSError:
            continue
        if (
            approved_snapshot.SNAPSHOT_MEMFD_NAME in target
            or runner.MANIFEST_MEMFD_NAME in target
            or runner.INSTRUCTION_MEMFD_NAME in target
        ):
            found.append(entry)
    return sorted(found)


def open_descriptors() -> set[str]:
    """Return the descriptors this process holds."""
    return set(os.listdir("/proc/self/fd"))


def sandbox_required() -> bool:
    """Report whether a missing sandbox must fail a case instead of skipping."""
    return os.environ.get("PB_REQUIRE_SANDBOX", "").strip() == "1"


class _ReachingListener:
    """A host listener that reports a connection the sandbox made."""

    def __init__(self) -> None:
        self.port = 1
        self.connections = 0

    def count_pending(self) -> None:
        self.connections = 1

    def close(self) -> None:
        return


class RunnerCase(unittest.TestCase):
    """A disposable synthetic repository with one approved receipt."""

    def setUp(self) -> None:
        self.base = Path(tempfile.mkdtemp(prefix="pb-proposal-runner-"))
        self.addCleanup(shutil.rmtree, self.base, ignore_errors=True)
        self.root = self.base / "repo"
        self.root.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        initialize(self.root, Config())
        self.inbox = self.root / "knowledge" / "inbox"
        self.relative = f"knowledge/inbox/{RECEIPT_ID}.md"
        self.receipt = self.inbox / f"{RECEIPT_ID}.md"
        self.receipt.write_text(receipt_text(), encoding="utf-8")
        self.data = self.receipt.read_bytes()
        self.digest = hashlib.sha256(self.data).hexdigest()
        self.raw = self.inbox / "notes.md"
        self.raw.write_text("synthetic raw drop\n", encoding="utf-8")
        self.private = (
            self.root / ".projectbrain-private" / "inbox" / "staging" / "secret.md"
        )
        self.private.parent.mkdir(parents=True)
        self.private.write_text("private bytes\n", encoding="utf-8")
        self.home = self.base / "home"
        self.profile = self.home / ".config" / "opencode" / "opencode.json"
        self.profile.parent.mkdir(parents=True)
        self.profile.write_text('{"provider": "synthetic"}\n', encoding="utf-8")

    def approval(self) -> ApprovedReceipt:
        """Return the approval of the synthetic receipt."""
        return ApprovedReceipt(
            self.relative,
            RECEIPT_ID,
            self.digest,
            len(self.data),
            UniquenessEvidence(RECEIPT_ID, 1, self.digest, True),
        )

    def context_page(
        self, relative: str, text: str = PAGE_ONE
    ) -> ApprovedContextFile:
        """Write one canonical knowledge page and return its approval."""
        target = self.root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        data = target.read_bytes()
        return ApprovedContextFile(relative, hashlib.sha256(data).hexdigest(), len(data))

    def echo(self, manifest: bytes) -> str:
        """Confirm one manifest the way an operator would."""
        return runner.confirmation_digest(manifest)

    def require(self, condition: bool, message: str) -> None:
        """Skip the case, or fail it when the sandbox is required."""
        if condition:
            return
        if sandbox_required():
            self.fail(f"{message}; PB_REQUIRE_SANDBOX=1 forbids skipping the case")
        self.skipTest(f"{message}; the case is skipped")

    def detected_runtime(self) -> runner.SandboxRuntime:
        """Return the detected runtime, or skip the case without one."""
        runtime = runner.detect_runtime()
        if runtime is None:
            self.require(False, "the sandbox runtime is unavailable")
        assert runtime is not None
        return runtime

    def no_sandbox(self) -> AbstractContextManager[object]:
        """Fail the case when the runner starts a sandbox."""
        return patch.object(
            runner,
            "_start_process",
            side_effect=AssertionError("a sandbox was started"),
        )

    def run_proposal(
        self,
        *,
        contexts: tuple[ApprovedContextFile, ...] = (),
        targets: tuple[runner.TargetBinding, ...] = (),
        confirm: Callable[[bytes], str | None] | None = None,
        config: runner.ReceiptProposalConfig | None = None,
        receipt: ApprovedReceipt | None = None,
        runtime: runner.SandboxRuntime | None = None,
        destination: DestinationDecision = DESTINATION,
        model: ModelDecision = MODEL,
    ) -> runner.ReceiptProposalOutcome:
        """Run one proposal with the given inputs."""
        return runner.run_receipt_proposal(
            self.root,
            receipt=receipt if receipt is not None else self.approval(),
            contexts=contexts,
            targets=targets,
            destination=destination,
            model=model,
            confirm=confirm if confirm is not None else self.echo,
            config=config,
            runtime=runtime,
        )

    def repo_state(self) -> dict[str, str]:
        """Return the digest of every file of the repository."""
        state: dict[str, str] = {}
        for path in sorted(self.root.rglob("*")):
            if not path.is_file() or ".git" in path.parts:
                continue
            state[path.relative_to(self.root).as_posix()] = hashlib.sha256(
                path.read_bytes()
            ).hexdigest()
        return state


class SealedCase(RunnerCase):
    """A case that needs the sealed snapshot primitive of the host."""

    def setUp(self) -> None:
        super().setUp()
        self.require(
            SEALS_SUPPORTED, "sealed snapshots are unsupported on this platform"
        )


class SandboxCase(SealedCase):
    """A case that needs a working sandbox runtime."""

    def setUp(self) -> None:
        super().setUp()
        self.require(
            AVAILABLE, f"the sandbox runtime is unavailable ({UNAVAILABLE_REASON})"
        )


class GateTests(RunnerCase):
    """The gate that turns a missing sandbox into a skip or a failure."""

    def test_a_missing_sandbox_is_skipped_by_default(self) -> None:
        with patch.dict(os.environ, clear=False):
            os.environ.pop("PB_REQUIRE_SANDBOX", None)
            with self.assertRaises(unittest.SkipTest):
                RunnerCase.require(self, False, "the sandbox runtime is unavailable")

    def test_a_missing_sandbox_fails_when_it_is_required(self) -> None:
        with patch.dict(os.environ, {"PB_REQUIRE_SANDBOX": "1"}), self.assertRaises(
            AssertionError
        ):
            RunnerCase.require(self, False, "the sandbox runtime is unavailable")


class RoundTripTests(SandboxCase):
    """One approved receipt and context round trip to a validated proposal."""

    def test_the_run_produces_a_validated_proposal(self) -> None:
        context = self.context_page(CONTEXT_ONE)
        outcome = self.run_proposal(
            contexts=(context,),
            targets=(runner.TargetBinding("tgt-page-one", 0),),
        )
        self.assertEqual(outcome.status, "ok", outcome.reason)
        self.assertTrue(outcome.ok)
        self.assertEqual(outcome.cleanup, runner.CLEANUP_OBSERVED_CLEAR)
        self.assertFalse(outcome.timed_out)
        self.assertEqual(outcome.target_ids, ("tgt-page-one",))
        self.assertEqual(len(outcome.proposals), 1)
        proposal = outcome.proposals[0]
        self.assertEqual(proposal.target_id, "tgt-page-one")
        self.assertEqual(proposal.base_digest, context.digest)
        self.assertEqual(proposal.content, runner.FIXTURE_CONTENT)
        self.assertEqual(len(proposal.citations), 1)
        self.assertEqual(proposal.citations[0].receipt_id, RECEIPT_ID)
        self.assertEqual(proposal.citations[0].receipt_digest, self.digest)

    def test_the_receipt_content_never_reaches_the_outcome(self) -> None:
        context = self.context_page(CONTEXT_ONE)
        outcome = self.run_proposal(
            contexts=(context,),
            targets=(runner.TargetBinding("tgt-page-one", 0),),
        )
        self.assertEqual(outcome.status, "ok", outcome.reason)
        self.assertNotIn(MARKER, repr(outcome))
        self.assertNotIn(BODY.strip(), repr(outcome))
        self.assertNotIn("Approved context body", repr(outcome))
        self.assertNotIn("Approved context body", repr(outcome.manifest()))

    def test_the_sealed_resources_are_closed_when_the_run_is_over(self) -> None:
        context = self.context_page(CONTEXT_ONE)
        outcome = self.run_proposal(
            contexts=(context,),
            targets=(runner.TargetBinding("tgt-page-one", 0),),
        )
        self.assertEqual(outcome.status, "ok", outcome.reason)
        self.assertEqual(sealed_descriptors(), [])

    def test_the_outcome_carries_no_raw_handle(self) -> None:
        context = self.context_page(CONTEXT_ONE)
        outcome = self.run_proposal(
            contexts=(context,),
            targets=(runner.TargetBinding("tgt-page-one", 0),),
        )
        self.assertEqual(outcome.status, "ok", outcome.reason)
        fields = set(outcome.__dataclass_fields__)
        self.assertNotIn("sealed_handles", fields)
        self.assertNotIn("snapshot", repr(outcome))
        self.assertNotIn("ApprovedSnapshot", repr(outcome))

    def test_the_sandbox_reaches_no_host_path(self) -> None:
        context = self.context_page(CONTEXT_ONE)
        config = runner.ReceiptProposalConfig(
            read_paths=(
                str(self.raw),
                str(self.private),
                str(self.profile),
                str(self.root),
                str(Path.home()),
            )
        )
        outcome = self.run_proposal(
            contexts=(context,),
            targets=(runner.TargetBinding("tgt-page-one", 0),),
            config=config,
        )
        self.assertEqual(outcome.status, "ok", outcome.reason)

    def test_a_reachable_host_path_is_refused(self) -> None:
        context = self.context_page(CONTEXT_ONE)
        config = runner.ReceiptProposalConfig(read_paths=("/bin/bash",))
        outcome = self.run_proposal(
            contexts=(context,),
            targets=(runner.TargetBinding("tgt-page-one", 0),),
            config=config,
        )
        self.assertEqual(outcome.status, "failed")
        self.assertEqual(outcome.reason, runner.REASON_CHILD_FAILED)
        self.assertEqual(outcome.returncode, 7)
        self.assertEqual(outcome.proposals, ())

    def test_the_command_mounts_no_host_directory(self) -> None:
        runtime = self.detected_runtime()
        script = self.base / "runner.sh"
        script.write_text(runner._script_source(), encoding="utf-8")
        argv = runner.build_runner_argv(
            runtime,
            script=script,
            manifest_fd=40,
            manifest_digest=self.digest,
            resources=(("receipt", "res-0-abc", 41, self.digest),),
            targets=(("tgt-page-one", "res-0-abc", self.digest),),
            receipt_id=RECEIPT_ID,
            receipt_digest=self.digest,
        )
        joined = " ".join(argv)
        self.assertNotIn(str(self.root), joined)
        self.assertNotIn(str(self.home), joined)
        self.assertNotIn(str(Path.home()), joined)
        self.assertNotIn(MARKER, joined)
        self.assertNotIn(BODY.strip(), joined)
        sources = [
            argv[index + 1] for index, item in enumerate(argv) if item == "--ro-bind"
        ]
        approved = {str(source) for source, _ in runtime.files}
        self.assertTrue(set(sources) <= approved | {str(script)})

    def test_the_repository_and_inbox_are_unchanged(self) -> None:
        context = self.context_page(CONTEXT_ONE)
        before_repo = self.repo_state()
        before_inbox = sorted(path.name for path in self.inbox.iterdir())
        outcome = self.run_proposal(
            contexts=(context,),
            targets=(runner.TargetBinding("tgt-page-one", 0),),
        )
        self.assertEqual(outcome.status, "ok", outcome.reason)
        self.assertEqual(self.repo_state(), before_repo)
        self.assertEqual(sorted(path.name for path in self.inbox.iterdir()), before_inbox)
        names = [
            path.name.lower()
            for path in self.root.rglob("*")
            if path.is_file() and ".git" not in path.parts
        ]
        for name in names:
            self.assertNotIn("journal", name)
            self.assertNotIn("ack", name)
            self.assertNotIn("archive", name)

    def test_the_outcome_carries_no_apply_or_acknowledgement(self) -> None:
        context = self.context_page(CONTEXT_ONE)
        outcome = self.run_proposal(
            contexts=(context,),
            targets=(runner.TargetBinding("tgt-page-one", 0),),
        )
        self.assertEqual(outcome.status, "ok", outcome.reason)
        fields = set(outcome.__dataclass_fields__)
        for name in (
            "applied",
            "acknowledged",
            "journaled",
            "archived",
            "dispatch_ready",
        ):
            self.assertNotIn(name, fields)


class ManifestTests(SandboxCase):
    """The manifest and confirmation bind the exact run."""

    def manifest_of(self, **kwargs: Any) -> dict[str, Any]:
        seen: list[bytes] = []

        def confirm(manifest: bytes) -> str:
            seen.append(manifest)
            return runner.confirmation_digest(manifest)

        context = self.context_page(CONTEXT_ONE)
        outcome = self.run_proposal(
            contexts=(context,),
            targets=(runner.TargetBinding("tgt-page-one", 0),),
            confirm=confirm,
            **kwargs,
        )
        self.assertEqual(outcome.status, "ok", outcome.reason)
        self.assertEqual(len(seen), 1)
        return json.loads(seen[0].decode("utf-8"))

    def test_the_manifest_binds_destination_model_and_limits(self) -> None:
        config = runner.ReceiptProposalConfig(
            max_bytes=4096, max_items=4, max_output_bytes=2048, timeout=12.0
        )
        manifest = self.manifest_of(config=config)
        self.assertEqual(manifest["version"], runner.RUNNER_VERSION)
        self.assertEqual(manifest["backend"], runner.BACKEND_ID)
        self.assertEqual(manifest["destination"], "fake-destination")
        self.assertEqual(manifest["model"], "fake-model")
        self.assertEqual(manifest["attempt"], 1)
        self.assertIs(manifest["network"], False)
        self.assertEqual(
            manifest["limits"],
            {
                "input": {"max_bytes": 4096, "max_items": 4},
                "output": {"max_bytes": 2048},
                "timeout_ms": 12000,
            },
        )

    def test_the_manifest_pins_fixture_instruction_and_receipt(self) -> None:
        manifest = self.manifest_of()
        self.assertEqual(manifest["fixture_digest"], runner.FIXTURE_DIGEST)
        self.assertEqual(manifest["instruction_digest"], runner.INSTRUCTION_DIGEST)
        self.assertEqual(
            manifest["receipt"],
            {
                "receipt_id": RECEIPT_ID,
                "resource_id": manifest["resources"][0]["id"],
                "digest": self.digest,
                "size": len(self.data),
            },
        )
        self.assertEqual(
            [item["kind"] for item in manifest["resources"]],
            ["receipt", "context"],
        )
        self.assertEqual(manifest["resources"][1]["digest"], manifest["targets"][0]["base_digest"])
        self.assertEqual(
            manifest["targets"][0]["resource_id"], manifest["resources"][1]["id"]
        )

    def test_the_manifest_carries_no_path_or_content(self) -> None:
        seen: list[bytes] = []

        def confirm(manifest: bytes) -> str:
            seen.append(manifest)
            return runner.confirmation_digest(manifest)

        context = self.context_page(CONTEXT_ONE)
        outcome = self.run_proposal(
            contexts=(context,),
            targets=(runner.TargetBinding("tgt-page-one", 0),),
            confirm=confirm,
        )
        self.assertEqual(outcome.status, "ok", outcome.reason)
        text = seen[0].decode("utf-8")
        self.assertNotIn(str(self.root), text)
        self.assertNotIn(str(self.home), text)
        self.assertNotIn("context-page-one.md", text)
        self.assertNotIn(MARKER, text)
        self.assertNotIn("Approved context body", text)

    def test_the_manifest_bytes_are_canonical(self) -> None:
        seen: list[bytes] = []

        def confirm(manifest: bytes) -> str:
            seen.append(manifest)
            return runner.confirmation_digest(manifest)

        context = self.context_page(CONTEXT_ONE)
        outcome = self.run_proposal(
            contexts=(context,),
            targets=(runner.TargetBinding("tgt-page-one", 0),),
            confirm=confirm,
        )
        self.assertEqual(outcome.status, "ok", outcome.reason)
        document = json.loads(seen[0].decode("utf-8"))
        self.assertEqual(runner.canonical_manifest_bytes(document), seen[0])
        self.assertEqual(hashlib.sha256(seen[0]).hexdigest(), outcome.manifest_digest)


class ConfirmationTests(SandboxCase):
    """The confirmation has to echo the exact manifest it was shown."""

    def test_a_confirmation_without_the_domain_is_refused(self) -> None:
        context = self.context_page(CONTEXT_ONE)

        def confirm(manifest: bytes) -> str:
            return hashlib.sha256(manifest).hexdigest()

        with self.no_sandbox():
            outcome = self.run_proposal(
                contexts=(context,),
                targets=(runner.TargetBinding("tgt-page-one", 0),),
                confirm=confirm,
            )
        self.assertEqual(outcome.status, "refused")
        self.assertEqual(outcome.reason, runner.REASON_CONFIRM_MISMATCH)

    def test_a_confirmation_of_a_mutated_destination_is_refused(self) -> None:
        context = self.context_page(CONTEXT_ONE)

        def confirm(manifest: bytes) -> str:
            mutated = manifest.replace(
                b'"destination":"fake-destination"',
                b'"destination":"other-destination"',
            )
            self.assertNotEqual(mutated, manifest)
            return runner.confirmation_digest(mutated)

        with self.no_sandbox():
            outcome = self.run_proposal(
                contexts=(context,),
                targets=(runner.TargetBinding("tgt-page-one", 0),),
                confirm=confirm,
            )
        self.assertEqual(outcome.status, "refused")
        self.assertEqual(outcome.reason, runner.REASON_CONFIRM_MISMATCH)

    def test_a_declined_confirmation_is_refused(self) -> None:
        context = self.context_page(CONTEXT_ONE)

        def confirm(manifest: bytes) -> None:
            return None

        with self.no_sandbox():
            outcome = self.run_proposal(
                contexts=(context,),
                targets=(runner.TargetBinding("tgt-page-one", 0),),
                confirm=confirm,
            )
        self.assertEqual(outcome.status, "refused")
        self.assertEqual(outcome.reason, runner.REASON_CONFIRM_DECLINED)

    def test_a_cancelled_confirmation_is_refused(self) -> None:
        context = self.context_page(CONTEXT_ONE)

        def confirm(manifest: bytes) -> str:
            raise runner.ConfirmationCancelled()

        with self.no_sandbox():
            outcome = self.run_proposal(
                contexts=(context,),
                targets=(runner.TargetBinding("tgt-page-one", 0),),
                confirm=confirm,
            )
        self.assertEqual(outcome.status, "refused")
        self.assertEqual(outcome.reason, runner.REASON_CONFIRM_CANCELLED)

    def test_a_failing_confirmation_is_refused_without_its_message(self) -> None:
        context = self.context_page(CONTEXT_ONE)

        def confirm(manifest: bytes) -> str:
            raise RuntimeError("the operator panel failed")

        with self.no_sandbox():
            outcome = self.run_proposal(
                contexts=(context,),
                targets=(runner.TargetBinding("tgt-page-one", 0),),
                confirm=confirm,
            )
        self.assertEqual(outcome.status, "refused")
        self.assertEqual(outcome.reason, runner.REASON_CONFIRM_FAILED)
        self.assertNotIn("the operator panel failed", repr(outcome))


class IdentityAndLimitTests(SandboxCase):
    """The identities, bindings and limits fail closed."""

    def test_two_context_pages_with_the_same_bytes_stay_two_resources(self) -> None:
        first = self.context_page(CONTEXT_ONE, PAGE_ONE)
        second = self.context_page(CONTEXT_TWO, PAGE_ONE)
        self.assertEqual(first.digest, second.digest)
        outcome = self.run_proposal(
            contexts=(first, second),
            targets=(
                runner.TargetBinding("tgt-page-one", 0),
                runner.TargetBinding("tgt-page-two", 1),
            ),
        )
        self.assertEqual(outcome.status, "ok", outcome.reason)
        self.assertEqual(len(set(outcome.resource_ids)), 3)
        self.assertEqual(
            {proposal.target_id for proposal in outcome.proposals},
            {"tgt-page-one", "tgt-page-two"},
        )

    def test_a_duplicated_output_target_is_refused(self) -> None:
        context = self.context_page(CONTEXT_ONE)
        with self.no_sandbox():
            outcome = self.run_proposal(
                contexts=(context,),
                targets=(
                    runner.TargetBinding("tgt-page-one", 0),
                    runner.TargetBinding("tgt-page-one", 0),
                ),
            )
        self.assertEqual(outcome.status, "refused")
        self.assertEqual(outcome.reason, runner.REASON_TARGET_DUPLICATE)

    def test_a_target_that_binds_to_no_context_page_is_refused(self) -> None:
        with self.no_sandbox():
            outcome = self.run_proposal(
                targets=(runner.TargetBinding("tgt-page-one", 0),)
            )
        self.assertEqual(outcome.status, "refused")
        self.assertEqual(outcome.reason, runner.REASON_TARGET_BINDING)

    def test_invalid_configuration_is_refused_before_capture(self) -> None:
        context = self.context_page(CONTEXT_ONE)
        cases = (
            (runner.ReceiptProposalConfig(attempts=2), runner.REASON_ATTEMPTS),
            (runner.ReceiptProposalConfig(attempts=True), runner.REASON_ATTEMPTS),
            (runner.ReceiptProposalConfig(network=True), runner.REASON_NETWORK),
            (
                runner.ReceiptProposalConfig(max_output_bytes=-1),
                runner.REASON_LIMIT,
            ),
            (
                runner.ReceiptProposalConfig(max_output_bytes=runner.MAX_RUN_OUTPUT_BYTES + 1),
                runner.REASON_LIMIT,
            ),
            (runner.ReceiptProposalConfig(timeout=0.0), runner.REASON_TIMEOUT_INVALID),
            (runner.ReceiptProposalConfig(timeout=float("nan")), runner.REASON_TIMEOUT_INVALID),
            (
                runner.ReceiptProposalConfig(read_paths=("/tmp\0bad",)),
                runner.REASON_READ_PATH,
            ),
            (
                runner.ReceiptProposalConfig(read_paths=None),  # type: ignore[arg-type]
                runner.REASON_READ_PATH,
            ),
        )
        for config, reason in cases:
            with self.subTest(reason=reason), self.no_sandbox(), patch(
                "projectbrain.approved_snapshot._read_approved",
                side_effect=AssertionError("the repository was opened"),
            ):
                outcome = self.run_proposal(
                    contexts=(context,),
                    targets=(runner.TargetBinding("tgt-page-one", 0),),
                    config=config,
                )
                self.assertEqual(outcome.status, "refused")
                self.assertEqual(outcome.reason, reason)

    def test_more_than_two_context_pages_are_refused(self) -> None:
        context = self.context_page(CONTEXT_ONE)
        with self.no_sandbox():
            outcome = self.run_proposal(
                contexts=(context, context, context),
                targets=(runner.TargetBinding("tgt-page-one", 0),),
            )
        self.assertEqual(outcome.status, "refused")
        self.assertEqual(outcome.reason, runner.REASON_TOO_MANY_CONTEXTS)

    def test_a_run_without_targets_is_refused(self) -> None:
        with self.no_sandbox():
            outcome = self.run_proposal()
        self.assertEqual(outcome.status, "refused")
        self.assertEqual(outcome.reason, runner.REASON_NO_TARGETS)

    def test_an_endless_context_iterable_is_capped_at_the_limit(self) -> None:
        context = self.context_page(CONTEXT_ONE)
        consumed = 0

        def endless_contexts() -> Iterator[ApprovedContextFile]:
            nonlocal consumed
            while True:
                consumed += 1
                yield context

        with self.no_sandbox():
            outcome = self.run_proposal(
                contexts=endless_contexts(),  # type: ignore[arg-type]
                targets=(runner.TargetBinding("tgt-page-one", 0),),
            )
        self.assertEqual(outcome.status, "refused")
        self.assertEqual(outcome.reason, runner.REASON_TOO_MANY_CONTEXTS)
        self.assertEqual(consumed, runner.MAX_RUN_CONTEXTS + 1)

    def test_an_endless_target_iterable_is_capped_at_the_limit(self) -> None:
        context = self.context_page(CONTEXT_ONE)
        consumed = 0

        def endless_targets() -> Iterator[runner.TargetBinding]:
            nonlocal consumed
            while True:
                consumed += 1
                yield runner.TargetBinding(f"tgt-{consumed}", 0)

        with self.no_sandbox():
            outcome = self.run_proposal(
                contexts=(context,),
                targets=endless_targets(),  # type: ignore[arg-type]
            )
        self.assertEqual(outcome.status, "refused")
        self.assertEqual(outcome.reason, runner.REASON_TOO_MANY_TARGETS)
        self.assertEqual(consumed, runner.MAX_RUN_TARGETS + 1)

    def test_a_run_that_exceeds_the_byte_limit_is_refused(self) -> None:
        context = self.context_page(CONTEXT_ONE)
        config = runner.ReceiptProposalConfig(max_bytes=1)
        with self.no_sandbox():
            outcome = self.run_proposal(
                contexts=(context,),
                targets=(runner.TargetBinding("tgt-page-one", 0),),
                config=config,
            )
        self.assertEqual(outcome.status, "refused")
        self.assertEqual(outcome.reason, runner.REASON_BYTES)
        self.assertEqual(sealed_descriptors(), [])


class FailureTests(SandboxCase):
    """Runtime and output failures close without proposals."""

    def _output(self, text: str) -> runner.ReceiptProposalOutcome:
        context = self.context_page(CONTEXT_ONE)
        with patch.object(runner, "FAKE_SCRIPT_SOURCE", output_source(text)):
            return self.run_proposal(
                contexts=(context,),
                targets=(runner.TargetBinding("tgt-page-one", 0),),
            )

    def test_a_malformed_result_is_refused(self) -> None:
        outcome = self._output("broken")
        self.assertEqual(outcome.status, "failed")
        self.assertEqual(outcome.reason, "malformed result")
        self.assertEqual(outcome.proposals, ())

    def test_a_result_with_an_unknown_target_is_refused(self) -> None:
        context = self.context_page(CONTEXT_ONE)
        text = result_json(
            target_id="tgt-unknown",
            base_digest=context.digest,
            receipt_digest=self.digest,
        )
        outcome = self._output(text)
        self.assertEqual(outcome.status, "failed")
        self.assertEqual(outcome.reason, "result names an unknown output target")

    def test_a_result_with_another_base_digest_is_refused(self) -> None:
        text = result_json(
            target_id="tgt-page-one",
            base_digest="0" * 64,
            receipt_digest=self.digest,
        )
        outcome = self._output(text)
        self.assertEqual(outcome.status, "failed")
        self.assertEqual(outcome.reason, "result does not match the approved target digest")

    def test_a_result_with_another_citation_version_is_refused(self) -> None:
        context = self.context_page(CONTEXT_ONE)
        text = result_json(
            target_id="tgt-page-one",
            base_digest=context.digest,
            receipt_digest="0" * 64,
        )
        outcome = self._output(text)
        self.assertEqual(outcome.status, "failed")
        self.assertEqual(
            outcome.reason,
            "result cites a receipt version that does not match the allowlist",
        )

    def test_a_result_with_unknown_receipt_is_refused(self) -> None:
        context = self.context_page(CONTEXT_ONE)
        text = result_json(
            target_id="tgt-page-one",
            base_digest=context.digest,
            receipt_id="capture-other",
            receipt_digest=self.digest,
        )
        outcome = self._output(text)
        self.assertEqual(outcome.status, "failed")
        self.assertEqual(outcome.reason, "result cites an unknown receipt")

    def test_a_result_with_another_content_is_refused(self) -> None:
        context = self.context_page(CONTEXT_ONE)
        text = result_json(
            target_id="tgt-page-one",
            base_digest=context.digest,
            receipt_digest=self.digest,
            content="another body",
        )
        outcome = self._output(text)
        self.assertEqual(outcome.status, "failed")
        self.assertEqual(outcome.reason, runner.REASON_FIXTURE)

    def test_a_result_without_every_target_is_refused(self) -> None:
        outcome = self._output('{"proposals":[]}')
        self.assertEqual(outcome.status, "failed")
        self.assertEqual(outcome.reason, runner.REASON_COUNT)

    def test_an_output_that_exceeds_the_output_limit_is_refused(self) -> None:
        context = self.context_page(CONTEXT_ONE)
        config = runner.ReceiptProposalConfig(max_output_bytes=1)
        outcome = self.run_proposal(
            contexts=(context,),
            targets=(runner.TargetBinding("tgt-page-one", 0),),
            config=config,
        )
        self.assertEqual(outcome.status, "failed")
        self.assertEqual(outcome.reason, runner.REASON_OUTPUT_LARGE)
        self.assertEqual(outcome.proposals, ())

    def test_a_receipt_that_no_longer_matches_is_refused(self) -> None:
        context = self.context_page(CONTEXT_ONE)
        self.receipt.write_text(receipt_text("A different body.\n"), encoding="utf-8")
        with self.no_sandbox():
            outcome = self.run_proposal(
                contexts=(context,),
                targets=(runner.TargetBinding("tgt-page-one", 0),),
            )
        self.assertEqual(outcome.status, "refused")
        self.assertEqual(outcome.proposals, ())

    def test_a_context_page_that_no_longer_matches_is_refused(self) -> None:
        context = self.context_page(CONTEXT_ONE)
        (self.root / CONTEXT_ONE).write_text(PAGE_TWO, encoding="utf-8")
        with self.no_sandbox():
            outcome = self.run_proposal(
                contexts=(context,),
                targets=(runner.TargetBinding("tgt-page-one", 0),),
            )
        self.assertEqual(outcome.status, "refused")
        self.assertEqual(outcome.proposals, ())

    def test_a_missing_runtime_is_reported_as_unavailable(self) -> None:
        context = self.context_page(CONTEXT_ONE)
        with self.no_sandbox(), patch.object(
            runner, "detect_runtime", return_value=None
        ):
            outcome = self.run_proposal(
                contexts=(context,),
                targets=(runner.TargetBinding("tgt-page-one", 0),),
            )
        self.assertEqual(outcome.status, "unavailable")
        self.assertEqual(outcome.reason, runner.REASON_RUNTIME_UNAVAILABLE)

    def test_missing_namespaces_are_reported_as_unavailable(self) -> None:
        context = self.context_page(CONTEXT_ONE)
        with self.no_sandbox(), patch.object(
            runner,
            "sandbox_available",
            return_value=(False, "the sandbox namespaces are unavailable"),
        ):
            outcome = self.run_proposal(
                contexts=(context,),
                targets=(runner.TargetBinding("tgt-page-one", 0),),
            )
        self.assertEqual(outcome.status, "unavailable")
        self.assertEqual(outcome.reason, "the sandbox namespaces are unavailable")

    def test_a_runtime_that_is_not_the_approved_one_is_refused(self) -> None:
        context = self.context_page(CONTEXT_ONE)
        runtime = runner.SandboxRuntime(bwrap="/nonexistent/bwrap", files=())
        with self.no_sandbox():
            outcome = self.run_proposal(
                contexts=(context,),
                targets=(runner.TargetBinding("tgt-page-one", 0),),
                runtime=runtime,
            )
        self.assertEqual(outcome.status, "refused")
        self.assertEqual(outcome.reason, runner.REASON_RUNTIME)

    def test_a_runtime_that_binds_a_host_directory_is_refused(self) -> None:
        context = self.context_page(CONTEXT_ONE)
        detected = self.detected_runtime()
        runtime = runner.SandboxRuntime(
            bwrap=detected.bwrap,
            files=detected.files + ((Path("/etc"), "/etc"),),
        )
        with self.no_sandbox():
            outcome = self.run_proposal(
                contexts=(context,),
                targets=(runner.TargetBinding("tgt-page-one", 0),),
                runtime=runtime,
            )
        self.assertEqual(outcome.status, "refused")
        self.assertEqual(outcome.reason, runner.REASON_RUNTIME)

    def test_a_sandbox_that_reached_the_host_loopback_is_refused(self) -> None:
        context = self.context_page(CONTEXT_ONE)
        with patch.object(runner, "_HostListener", _ReachingListener):
            outcome = self.run_proposal(
                contexts=(context,),
                targets=(runner.TargetBinding("tgt-page-one", 0),),
            )
        self.assertEqual(outcome.status, "refused")
        self.assertEqual(outcome.reason, runner.REASON_HOST_CONNECTION)
        self.assertEqual(outcome.proposals, ())

    def test_an_approval_that_is_not_an_approval_fails_closed(self) -> None:
        with self.no_sandbox(), patch(
            "projectbrain.approved_snapshot._read_approved",
            side_effect=AssertionError("the repository was opened"),
        ):
            for value in (None, "approved", {"path": "knowledge/inbox"}, 42):
                with self.subTest(value=value), self.assertRaises(TypeError):
                    runner.run_receipt_proposal(
                        self.root,
                        receipt=value,  # type: ignore[arg-type]
                        destination=DESTINATION,
                        model=MODEL,
                        confirm=self.echo,
                    )

    def test_a_bad_destination_or_model_is_a_caller_error(self) -> None:
        with self.no_sandbox(), self.assertRaises(TypeError):
            runner.run_receipt_proposal(
                self.root,
                receipt=self.approval(),
                destination="fake-destination",  # type: ignore[arg-type]
                model=MODEL,
                confirm=self.echo,
            )
        with self.no_sandbox(), self.assertRaises(TypeError):
            runner.run_receipt_proposal(
                self.root,
                receipt=self.approval(),
                destination=DESTINATION,
                model="fake-model",  # type: ignore[arg-type]
                confirm=self.echo,
            )


class CleanupTests(SandboxCase):
    """Timeout, teardown and descriptor cleanup fail closed."""

    def test_a_timeout_stops_the_sandbox(self) -> None:
        context = self.context_page(CONTEXT_ONE)
        stalled = runner.FAKE_SCRIPT_SOURCE.replace('stall="0"', 'stall="60"', 1)
        config = runner.ReceiptProposalConfig(timeout=2.0)
        with patch.object(runner, "FAKE_SCRIPT_SOURCE", stalled):
            outcome = self.run_proposal(
                contexts=(context,),
                targets=(runner.TargetBinding("tgt-page-one", 0),),
                config=config,
            )
        self.assertEqual(outcome.status, "timed_out")
        self.assertEqual(outcome.reason, runner.REASON_TIMEOUT)
        self.assertTrue(outcome.timed_out)
        self.assertEqual(outcome.cleanup, runner.CLEANUP_OBSERVED_CLEAR)
        self.assertEqual(outcome.proposals, ())
        self.assertEqual(sealed_descriptors(), [])

    def test_a_survivor_refuses_the_run(self) -> None:
        context = self.context_page(CONTEXT_ONE)
        with patch.object(runner, "process_state", return_value="alive"):
            outcome = self.run_proposal(
                contexts=(context,),
                targets=(runner.TargetBinding("tgt-page-one", 0),),
            )
        self.assertEqual(outcome.status, "failed")
        self.assertEqual(outcome.reason, runner.REASON_SURVIVOR)
        self.assertEqual(outcome.cleanup, runner.CLEANUP_SURVIVOR_OBSERVED)
        self.assertEqual(outcome.proposals, ())

    def test_an_unobservable_teardown_refuses_the_run(self) -> None:
        context = self.context_page(CONTEXT_ONE)
        with patch.object(runner, "namespace_identity", return_value=""):
            outcome = self.run_proposal(
                contexts=(context,),
                targets=(runner.TargetBinding("tgt-page-one", 0),),
            )
        self.assertEqual(outcome.status, "refused")
        self.assertEqual(outcome.reason, runner.REASON_CLEANUP_UNKNOWN)
        self.assertEqual(outcome.cleanup, runner.CLEANUP_UNKNOWN)
        self.assertEqual(outcome.proposals, ())

    def test_every_run_closes_the_descriptors_it_opened(self) -> None:
        context = self.context_page(CONTEXT_ONE)
        before = open_descriptors()
        outcomes: list[runner.ReceiptProposalOutcome] = []

        def record(outcome: runner.ReceiptProposalOutcome) -> None:
            outcomes.append(outcome)
            self.assertEqual(open_descriptors(), before)
            self.assertEqual(sealed_descriptors(), [])

        context_approval = context

        def run(**kwargs: object) -> None:
            def confirm(manifest: bytes) -> str | None:
                return self.echo(manifest)

            if "confirm" not in kwargs:
                kwargs["confirm"] = confirm
            record(
                self.run_proposal(
                    contexts=(context_approval,),
                    targets=(runner.TargetBinding("tgt-page-one", 0),),
                    **kwargs,  # type: ignore[arg-type]
                )
            )

        run(confirm=lambda manifest: None)
        run(confirm=lambda manifest: "0" * 64)
        run(config=runner.ReceiptProposalConfig(max_bytes=1))
        run()
        self.assertTrue(outcomes)
        self.assertTrue(any(outcome.status == "ok" for outcome in outcomes))
        for outcome in outcomes:
            self.assertNotIn(MARKER, repr(outcome))

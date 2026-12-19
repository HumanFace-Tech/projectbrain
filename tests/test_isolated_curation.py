"""Synthetic tests for the prepared curation run contract.

Every test uses synthetic identifiers, synthetic bytes and synthetic
decisions. No harness, model, profile, network or real project is involved,
and nothing is dispatched.
"""

from __future__ import annotations

import ast
import dataclasses
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from collections.abc import Iterable, Iterator
from pathlib import Path
from unittest.mock import patch

from projectbrain import approved_snapshot, isolated_curation
from projectbrain.approved_snapshot import ApprovedSnapshot
from projectbrain.context_snapshot import (
    ApprovedContextFile,
    capture_approved_context,
)
from projectbrain.curation_result import AllowedTarget
from projectbrain.ingestion import UniquenessEvidence
from projectbrain.isolated_curation import (
    MAX_PREPARED_BYTES,
    MAX_PREPARED_CONTEXTS,
    MAX_PREPARED_ITEMS,
    MAX_PREPARED_RECEIPTS,
    MAX_PREPARED_TARGETS,
    REASON_CONSENT_BYTES,
    REASON_CONSENT_ITEMS,
    REASON_CONSENT_MISSING,
    REASON_CONSENT_REFUSED,
    REASON_CONSENT_SCOPE,
    REASON_CONTEXT_TARGET,
    REASON_DESCRIPTOR_CLOSED,
    REASON_DESCRIPTOR_INVALID,
    REASON_DESCRIPTOR_MISMATCH,
    REASON_DESTINATION,
    REASON_DIGEST,
    REASON_DISPATCH_READY,
    REASON_DISPATCH_UNAVAILABLE,
    REASON_DUPLICATE_CONTEXT,
    REASON_DUPLICATE_RECEIPT,
    REASON_DUPLICATE_TARGET,
    REASON_MODEL,
    REASON_RECEIPT_ID,
    REASON_SIZE,
    REASON_TARGET_CONTEXT,
    REASON_TOO_MANY_BYTES,
    REASON_TOO_MANY_CONTEXTS,
    REASON_TOO_MANY_ITEMS,
    REASON_TOO_MANY_RECEIPTS,
    REASON_TOO_MANY_TARGETS,
    ConsentDecision,
    DestinationDecision,
    ExecutionOutcome,
    ModelDecision,
    PreparedContextFile,
    PreparedReceipt,
    PreparedRunOutcome,
    SealedContextFile,
    SealedReceipt,
    execute_prepared_run,
    prepare_curation_run,
)
from projectbrain.receipt_snapshot import (
    ApprovedReceipt,
    capture_approved_receipt,
)
from projectbrain.repository import Config, initialize

RECEIPT_ID = "capture-deadbeef-0000-4000-8000-000000000000"
OTHER_RECEIPT_ID = "capture-deadbeef-0000-4000-8000-000000000001"
RECEIPT_BODY = b"RECEIPT-BODY-MARKER approved summary body.\n"
CONTEXT_BODY = b"CONTEXT-BODY-MARKER canonical page body.\n"
RECEIPT_PATH = f"knowledge/inbox/{RECEIPT_ID}.md"
CONTEXT_PATH = "knowledge/page-one.md"
TARGET_ID = "page-one"
DESTINATION = "local"
MODEL = "test-model"

FIXED_REASONS = frozenset({
    REASON_CONSENT_BYTES,
    REASON_CONSENT_ITEMS,
    REASON_CONSENT_MISSING,
    REASON_CONSENT_REFUSED,
    REASON_CONSENT_SCOPE,
    REASON_CONTEXT_TARGET,
    REASON_DESCRIPTOR_CLOSED,
    REASON_DESCRIPTOR_INVALID,
    REASON_DESCRIPTOR_MISMATCH,
    REASON_DESTINATION,
    REASON_DIGEST,
    REASON_DISPATCH_READY,
    REASON_DUPLICATE_CONTEXT,
    REASON_DUPLICATE_RECEIPT,
    REASON_DUPLICATE_TARGET,
    REASON_MODEL,
    REASON_RECEIPT_ID,
    REASON_SIZE,
    REASON_TARGET_CONTEXT,
    REASON_TOO_MANY_BYTES,
    REASON_TOO_MANY_CONTEXTS,
    REASON_TOO_MANY_ITEMS,
    REASON_TOO_MANY_RECEIPTS,
    REASON_TOO_MANY_TARGETS,
})


def setUpModule() -> None:
    if not approved_snapshot.memfd_supported():
        raise unittest.SkipTest(
            "sealed memory snapshots are unavailable on this platform"
        )


def digest_of(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sealed_handle(path: str, data: bytes) -> ApprovedSnapshot:
    """Return a sealed handle that holds the given synthetic bytes."""
    fd = approved_snapshot.sealed_bytes_fd(data)
    return ApprovedSnapshot(path, digest_of(data), len(data), 0, 0, fd)


def sealed_receipt(
    receipt_id: str = RECEIPT_ID,
    body: bytes = RECEIPT_BODY,
    path: str = RECEIPT_PATH,
) -> SealedReceipt:
    """Return a descriptor of one sealed receipt version."""
    handle = sealed_handle(path, body)
    return SealedReceipt(receipt_id, digest_of(body), len(body), handle)


def sealed_context(
    body: bytes = CONTEXT_BODY,
    path: str = CONTEXT_PATH,
) -> SealedContextFile:
    """Return a descriptor of one sealed canonical knowledge page."""
    handle = sealed_handle(path, body)
    return SealedContextFile(digest_of(body), len(body), handle)


def consent(
    approved: bool = True,
    destination: str = DESTINATION,
    model: str = MODEL,
    max_items: int = 64,
    max_bytes: int = 1_000_000,
) -> ConsentDecision:
    return ConsentDecision(approved, destination, model, max_items, max_bytes)


def valid_inputs() -> tuple[SealedReceipt, SealedContextFile, AllowedTarget]:
    """Return one receipt, one context file and the matching output target."""
    receipt = sealed_receipt()
    context = sealed_context()
    target = AllowedTarget(TARGET_ID, context.digest)
    return receipt, context, target


def prepare(
    receipts: list[SealedReceipt] | None = None,
    contexts: list[SealedContextFile] | None = None,
    targets: list[AllowedTarget] | None = None,
    *,
    destination: DestinationDecision | None = None,
    model: ModelDecision | None = None,
    approval: ConsentDecision | None = None,
) -> PreparedRunOutcome:
    """Prepare a run from the given parts, with valid defaults."""
    receipt, context, target = valid_inputs()
    return prepare_curation_run(
        receipts if receipts is not None else [receipt],
        contexts if contexts is not None else [context],
        targets if targets is not None else [target],
        destination=(
            destination if destination is not None
            else DestinationDecision(DESTINATION)
        ),
        model=model if model is not None else ModelDecision(MODEL),
        consent=approval if approval is not None else consent(),
    )


def counted_iterable(
    items: Iterable[object], consumed: list[object]
) -> Iterator[object]:
    for item in items:
        consumed.append(item)
        yield item


def endless_iterable(item: object, consumed: list[object]) -> Iterator[object]:
    while True:
        consumed.append(item)
        yield item


class DispatchReadyReceipt(SealedReceipt):
    """A receipt descriptor that wrongly claims to be dispatch ready."""

    @property
    def dispatch_ready(self) -> bool:
        return True


class PreparedRunAssemblyTests(unittest.TestCase):
    def test_a_complete_run_is_prepared(self) -> None:
        receipt, context, target = valid_inputs()
        outcome = prepare_curation_run(
            [receipt],
            [context],
            [target],
            destination=DestinationDecision(DESTINATION),
            model=ModelDecision(MODEL),
            consent=consent(),
        )
        self.assertTrue(outcome.ok)
        self.assertFalse(outcome.blocked)
        self.assertEqual(outcome.reason, "")
        self.assertIsNotNone(outcome.run)
        run = outcome.run
        assert run is not None
        self.assertEqual(
            run.receipts,
            (
                PreparedReceipt(
                    RECEIPT_ID, digest_of(RECEIPT_BODY), len(RECEIPT_BODY)
                ),
            ),
        )
        self.assertEqual(
            run.contexts,
            (
                PreparedContextFile(
                    TARGET_ID, digest_of(CONTEXT_BODY), len(CONTEXT_BODY)
                ),
            ),
        )
        self.assertEqual(run.targets, (target,))
        self.assertEqual(run.destination, DESTINATION)
        self.assertEqual(run.model, MODEL)
        self.assertEqual(run.total_items, 3)
        self.assertEqual(run.total_bytes, len(RECEIPT_BODY) + len(CONTEXT_BODY))
        self.assertEqual(len(run.content_digest), 64)

    def test_the_run_holds_no_path(self) -> None:
        outcome = prepare()
        run = outcome.run
        assert run is not None
        body = json.dumps(run.manifest(), sort_keys=True)
        self.assertNotIn("/", body)
        self.assertNotIn("..", body)
        self.assertNotIn(RECEIPT_PATH, repr(run))
        self.assertNotIn(CONTEXT_PATH, repr(run))
        for name in dir(run):
            self.assertNotIn("path", name.casefold())

    def test_the_run_holds_no_handle(self) -> None:
        outcome = prepare()
        run = outcome.run
        assert run is not None
        body = repr(run)
        self.assertNotIn("ApprovedSnapshot", body)
        self.assertNotIn("fileno", body)

    def test_the_run_is_immutable(self) -> None:
        outcome = prepare()
        run = outcome.run
        assert run is not None
        with self.assertRaises(dataclasses.FrozenInstanceError):
            run.destination = "elsewhere"  # type: ignore[misc]
        with self.assertRaises(dataclasses.FrozenInstanceError):
            run.receipts[0].digest = digest_of(b"other")  # type: ignore[misc]
        with self.assertRaises(dataclasses.FrozenInstanceError):
            run.contexts[0].size = 1  # type: ignore[misc]

    def test_a_prepared_run_is_never_dispatch_ready(self) -> None:
        outcome = prepare()
        run = outcome.run
        assert run is not None
        self.assertFalse(outcome.dispatch_ready)
        self.assertFalse(run.dispatch_ready)

    def test_preparation_is_deterministic(self) -> None:
        first = prepare()
        second = prepare()
        self.assertEqual(first, second)
        assert first.run is not None
        assert second.run is not None
        self.assertEqual(first.run.content_digest, second.run.content_digest)

    def test_a_refused_outcome_carries_no_run(self) -> None:
        outcome = prepare_curation_run(
            [],
            [],
            [],
            destination=DestinationDecision(DESTINATION),
            model=ModelDecision(MODEL),
            consent=None,
        )
        self.assertFalse(outcome.ok)
        self.assertTrue(outcome.blocked)
        self.assertIsNone(outcome.run)
        self.assertIsNone(outcome.manifest()["run"])

    def test_preparation_does_not_close_a_borrowed_handle(self) -> None:
        receipt, context, target = valid_inputs()
        outcome = prepare([receipt], [context], [target])
        self.assertTrue(outcome.ok)
        assert receipt.snapshot.sealed
        assert context.snapshot.sealed


class SealedDescriptorTests(unittest.TestCase):
    def test_a_closed_descriptor_is_refused(self) -> None:
        receipt, context, target = valid_inputs()
        receipt.snapshot.close()
        outcome = prepare([receipt], [context], [target])
        self.assertEqual(outcome.reason, REASON_DESCRIPTOR_CLOSED)

    def test_a_descriptor_without_a_sealed_handle_is_refused(self) -> None:
        receipt, context, target = valid_inputs()
        broken = SealedReceipt(RECEIPT_ID, receipt.digest, receipt.size, object())
        outcome = prepare([broken], [context], [target])
        self.assertEqual(outcome.reason, REASON_DESCRIPTOR_INVALID)

    def test_a_descriptor_that_claims_dispatch_readiness_is_refused(self) -> None:
        receipt, context, target = valid_inputs()
        claimed = DispatchReadyReceipt(
            RECEIPT_ID, receipt.digest, receipt.size, receipt.snapshot
        )
        outcome = prepare([claimed], [context], [target])
        self.assertEqual(outcome.reason, REASON_DISPATCH_READY)

    def test_a_descriptor_that_reports_another_identity_is_refused(self) -> None:
        receipt, context, target = valid_inputs()
        mismatched = SealedReceipt(
            RECEIPT_ID, digest_of(b"another version"), receipt.size,
            receipt.snapshot,
        )
        outcome = prepare([mismatched], [context], [target])
        self.assertEqual(outcome.reason, REASON_DESCRIPTOR_MISMATCH)

    def test_a_descriptor_that_reports_another_size_is_refused(self) -> None:
        receipt, context, target = valid_inputs()
        mismatched = SealedReceipt(
            RECEIPT_ID, receipt.digest, receipt.size + 1, receipt.snapshot
        )
        outcome = prepare([mismatched], [context], [target])
        self.assertEqual(outcome.reason, REASON_DESCRIPTOR_MISMATCH)

    def test_a_part_that_is_not_a_descriptor_is_a_caller_error(self) -> None:
        receipt, context, target = valid_inputs()
        with self.assertRaises(TypeError):
            prepare([object()], [context], [target])  # type: ignore[list-item]
        with self.assertRaises(TypeError):
            prepare([receipt], [context], [object()])  # type: ignore[list-item]

    def test_an_invalid_receipt_id_is_refused(self) -> None:
        receipt, context, target = valid_inputs()
        invalid = SealedReceipt(
            "not-a-receipt-id", receipt.digest, receipt.size, receipt.snapshot
        )
        outcome = prepare([invalid], [context], [target])
        self.assertEqual(outcome.reason, REASON_RECEIPT_ID)

    def test_an_invalid_digest_is_refused(self) -> None:
        receipt, context, target = valid_inputs()
        invalid = SealedReceipt(
            RECEIPT_ID, "not-a-digest", receipt.size, receipt.snapshot
        )
        outcome = prepare([invalid], [context], [target])
        self.assertEqual(outcome.reason, REASON_DIGEST)

    def test_an_invalid_size_is_refused(self) -> None:
        receipt, context, target = valid_inputs()
        invalid = SealedReceipt(
            RECEIPT_ID, receipt.digest, -1, receipt.snapshot
        )
        outcome = prepare([invalid], [context], [target])
        self.assertEqual(outcome.reason, REASON_SIZE)


class DuplicateAndMismatchTests(unittest.TestCase):
    def test_the_same_receipt_twice_is_refused(self) -> None:
        receipt, context, target = valid_inputs()
        outcome = prepare([receipt, receipt], [context], [target])
        self.assertEqual(outcome.reason, REASON_DUPLICATE_RECEIPT)

    def test_two_receipts_with_the_same_id_are_refused(self) -> None:
        receipt, context, target = valid_inputs()
        other = sealed_receipt(OTHER_RECEIPT_ID, b"another body\n")
        clash = SealedReceipt(RECEIPT_ID, other.digest, other.size, other.snapshot)
        outcome = prepare([receipt, clash], [context], [target])
        self.assertEqual(outcome.reason, REASON_DUPLICATE_RECEIPT)

    def test_the_same_context_file_twice_is_refused(self) -> None:
        receipt, context, target = valid_inputs()
        outcome = prepare([receipt], [context, context], [target])
        self.assertEqual(outcome.reason, REASON_DUPLICATE_CONTEXT)

    def test_the_same_output_target_twice_is_refused(self) -> None:
        receipt, context, target = valid_inputs()
        outcome = prepare([receipt], [context], [target, target])
        self.assertEqual(outcome.reason, REASON_DUPLICATE_TARGET)

    def test_a_context_file_without_a_target_is_refused(self) -> None:
        receipt, context, _target = valid_inputs()
        other = AllowedTarget("other", digest_of(b"another page\n"))
        outcome = prepare([receipt], [context], [other])
        self.assertEqual(outcome.reason, REASON_CONTEXT_TARGET)

    def test_a_context_file_that_matches_two_targets_is_refused(self) -> None:
        receipt, context, target = valid_inputs()
        twin = AllowedTarget("page-two", context.digest)
        outcome = prepare([receipt], [context], [target, twin])
        self.assertEqual(outcome.reason, REASON_CONTEXT_TARGET)

    def test_an_output_target_without_a_context_file_is_refused(self) -> None:
        receipt, context, target = valid_inputs()
        extra = AllowedTarget("page-two", digest_of(b"another page\n"))
        outcome = prepare([receipt], [context], [target, extra])
        self.assertEqual(outcome.reason, REASON_TARGET_CONTEXT)


class LimitTests(unittest.TestCase):
    def test_the_documented_limits_are_the_module_limits(self) -> None:
        self.assertEqual(MAX_PREPARED_RECEIPTS, 256)
        self.assertEqual(MAX_PREPARED_CONTEXTS, 256)
        self.assertEqual(MAX_PREPARED_TARGETS, 256)
        self.assertEqual(MAX_PREPARED_ITEMS, 512)
        self.assertEqual(MAX_PREPARED_BYTES, 1_048_576)

    def test_too_many_receipts_are_refused(self) -> None:
        receipt, context, target = valid_inputs()
        with patch.object(isolated_curation, "MAX_PREPARED_RECEIPTS", 1):
            outcome = prepare([receipt, receipt], [context], [target])
        self.assertEqual(outcome.reason, REASON_TOO_MANY_RECEIPTS)

    def test_too_many_context_files_are_refused(self) -> None:
        receipt, context, target = valid_inputs()
        with patch.object(isolated_curation, "MAX_PREPARED_CONTEXTS", 0):
            outcome = prepare([receipt], [context], [target])
        self.assertEqual(outcome.reason, REASON_TOO_MANY_CONTEXTS)

    def test_too_many_output_targets_are_refused(self) -> None:
        receipt, context, target = valid_inputs()
        with patch.object(isolated_curation, "MAX_PREPARED_TARGETS", 0):
            outcome = prepare([receipt], [context], [target])
        self.assertEqual(outcome.reason, REASON_TOO_MANY_TARGETS)

    def test_too_many_items_are_refused(self) -> None:
        receipt, context, target = valid_inputs()
        with patch.object(isolated_curation, "MAX_PREPARED_ITEMS", 2):
            outcome = prepare([receipt], [context], [target])
        self.assertEqual(outcome.reason, REASON_TOO_MANY_ITEMS)

    def test_too_many_bytes_are_refused(self) -> None:
        receipt, context, target = valid_inputs()
        with patch.object(isolated_curation, "MAX_PREPARED_BYTES", 1):
            outcome = prepare([receipt], [context], [target])
        self.assertEqual(outcome.reason, REASON_TOO_MANY_BYTES)

    def test_a_consent_that_covers_too_few_items_is_refused(self) -> None:
        outcome = prepare(approval=consent(max_items=2))
        self.assertEqual(outcome.reason, REASON_CONSENT_ITEMS)

    def test_a_consent_that_covers_too_few_bytes_is_refused(self) -> None:
        outcome = prepare(approval=consent(max_bytes=1))
        self.assertEqual(outcome.reason, REASON_CONSENT_BYTES)

    def test_an_infinite_receipt_iterable_is_consumed_only_to_the_limit(
        self,
    ) -> None:
        receipt, context, target = valid_inputs()
        receipt_consumed: list[object] = []
        context_consumed: list[object] = []
        target_consumed: list[object] = []
        with patch.object(isolated_curation, "MAX_PREPARED_RECEIPTS", 2):
            outcome = prepare_curation_run(
                endless_iterable(receipt, receipt_consumed),  # type: ignore[arg-type]
                counted_iterable([context], context_consumed),  # type: ignore[arg-type]
                counted_iterable([target], target_consumed),  # type: ignore[arg-type]
                destination=DestinationDecision(DESTINATION),
                model=ModelDecision(MODEL),
                consent=consent(),
            )
        self.assertEqual(outcome.reason, REASON_TOO_MANY_RECEIPTS)
        self.assertEqual(len(receipt_consumed), 3)
        self.assertEqual(context_consumed, [])
        self.assertEqual(target_consumed, [])

    def test_an_infinite_context_iterable_is_consumed_only_to_the_limit(
        self,
    ) -> None:
        receipt, context, target = valid_inputs()
        receipt_consumed: list[object] = []
        context_consumed: list[object] = []
        target_consumed: list[object] = []
        with patch.object(isolated_curation, "MAX_PREPARED_CONTEXTS", 2):
            outcome = prepare_curation_run(
                counted_iterable([receipt], receipt_consumed),  # type: ignore[arg-type]
                endless_iterable(context, context_consumed),  # type: ignore[arg-type]
                counted_iterable([target], target_consumed),  # type: ignore[arg-type]
                destination=DestinationDecision(DESTINATION),
                model=ModelDecision(MODEL),
                consent=consent(),
            )
        self.assertEqual(outcome.reason, REASON_TOO_MANY_CONTEXTS)
        self.assertEqual(len(receipt_consumed), 1)
        self.assertEqual(len(context_consumed), 3)
        self.assertEqual(target_consumed, [])

    def test_an_infinite_target_iterable_is_consumed_only_to_the_limit(
        self,
    ) -> None:
        receipt, context, target = valid_inputs()
        receipt_consumed: list[object] = []
        context_consumed: list[object] = []
        target_consumed: list[object] = []
        with patch.object(isolated_curation, "MAX_PREPARED_TARGETS", 2):
            outcome = prepare_curation_run(
                counted_iterable([receipt], receipt_consumed),  # type: ignore[arg-type]
                counted_iterable([context], context_consumed),  # type: ignore[arg-type]
                endless_iterable(target, target_consumed),  # type: ignore[arg-type]
                destination=DestinationDecision(DESTINATION),
                model=ModelDecision(MODEL),
                consent=consent(),
            )
        self.assertEqual(outcome.reason, REASON_TOO_MANY_TARGETS)
        self.assertEqual(len(receipt_consumed), 1)
        self.assertEqual(len(context_consumed), 1)
        self.assertEqual(len(target_consumed), 3)

    def test_counting_iterables_at_the_limit_are_accepted(self) -> None:
        receipt, context, target = valid_inputs()
        receipt_consumed: list[object] = []
        context_consumed: list[object] = []
        target_consumed: list[object] = []
        with patch.object(isolated_curation, "MAX_PREPARED_RECEIPTS", 1), \
                patch.object(isolated_curation, "MAX_PREPARED_CONTEXTS", 1), \
                patch.object(isolated_curation, "MAX_PREPARED_TARGETS", 1):
            outcome = prepare_curation_run(
                counted_iterable([receipt], receipt_consumed),  # type: ignore[arg-type]
                counted_iterable([context], context_consumed),  # type: ignore[arg-type]
                counted_iterable([target], target_consumed),  # type: ignore[arg-type]
                destination=DestinationDecision(DESTINATION),
                model=ModelDecision(MODEL),
                consent=consent(),
            )
        self.assertTrue(outcome.ok)
        self.assertEqual(len(receipt_consumed), 1)
        self.assertEqual(len(context_consumed), 1)
        self.assertEqual(len(target_consumed), 1)


class ConsentTests(unittest.TestCase):
    def test_a_run_without_consent_is_refused(self) -> None:
        receipt, context, target = valid_inputs()
        outcome = prepare_curation_run(
            [receipt],
            [context],
            [target],
            destination=DestinationDecision(DESTINATION),
            model=ModelDecision(MODEL),
            consent=None,
        )
        self.assertEqual(outcome.reason, REASON_CONSENT_MISSING)

    def test_a_consent_that_is_not_approved_is_refused(self) -> None:
        outcome = prepare(approval=consent(approved=False))
        self.assertEqual(outcome.reason, REASON_CONSENT_REFUSED)

    def test_a_consent_for_another_destination_is_refused(self) -> None:
        outcome = prepare(approval=consent(destination="elsewhere"))
        self.assertEqual(outcome.reason, REASON_CONSENT_SCOPE)

    def test_a_consent_for_another_model_is_refused(self) -> None:
        outcome = prepare(approval=consent(model="other-model"))
        self.assertEqual(outcome.reason, REASON_CONSENT_SCOPE)

    def test_a_missing_destination_is_refused(self) -> None:
        receipt, context, target = valid_inputs()
        outcome = prepare_curation_run(
            [receipt],
            [context],
            [target],
            destination=None,
            model=ModelDecision(MODEL),
            consent=consent(),
        )
        self.assertEqual(outcome.reason, REASON_DESTINATION)

    def test_a_missing_model_is_refused(self) -> None:
        receipt, context, target = valid_inputs()
        outcome = prepare_curation_run(
            [receipt],
            [context],
            [target],
            destination=DestinationDecision(DESTINATION),
            model=None,
            consent=consent(),
        )
        self.assertEqual(outcome.reason, REASON_MODEL)

    def test_a_capture_is_not_consent(self) -> None:
        """A sealed capture never becomes an authorization."""
        receipt, context, target = valid_inputs()
        outcome = prepare_curation_run(
            [receipt],
            [context],
            [target],
            destination=DestinationDecision(DESTINATION),
            model=ModelDecision(MODEL),
            consent=None,
        )
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.reason, REASON_CONSENT_MISSING)
        self.assertFalse(outcome.dispatch_ready)
        self.assertFalse(hasattr(receipt, "dispatch_ready"))

    def test_a_decision_that_is_not_a_token_is_refused(self) -> None:
        with self.assertRaises(ValueError):
            DestinationDecision("knowledge/other")
        with self.assertRaises(ValueError):
            ModelDecision("../../bin/model")
        with self.assertRaises(ValueError):
            ConsentDecision(True, "local", "model", -1, 0)


class NoSideEffectTests(unittest.TestCase):
    def _refuse(self, *args: object, **kwargs: object) -> object:
        raise AssertionError("the prepared run must not touch the host")

    def test_preparation_reads_no_file(self) -> None:
        receipt, context, target = valid_inputs()
        with patch("builtins.open", side_effect=self._refuse), \
                patch("os.open", side_effect=self._refuse), \
                patch("os.stat", side_effect=self._refuse), \
                patch("os.listdir", side_effect=self._refuse), \
                patch("os.scandir", side_effect=self._refuse):
            outcome = prepare_curation_run(
                [receipt],
                [context],
                [target],
                destination=DestinationDecision(DESTINATION),
                model=ModelDecision(MODEL),
                consent=consent(),
            )
        self.assertTrue(outcome.ok)

    def test_preparation_starts_no_process_and_opens_no_socket(self) -> None:
        receipt, context, target = valid_inputs()
        with patch("subprocess.Popen", side_effect=self._refuse), \
                patch("subprocess.run", side_effect=self._refuse), \
                patch("socket.socket", side_effect=self._refuse), \
                patch("socket.create_connection", side_effect=self._refuse):
            outcome = prepare_curation_run(
                [receipt],
                [context],
                [target],
                destination=DestinationDecision(DESTINATION),
                model=ModelDecision(MODEL),
                consent=consent(),
            )
        self.assertTrue(outcome.ok)

    def test_execution_starts_no_process_and_opens_no_socket(self) -> None:
        outcome = prepare()
        with patch("subprocess.Popen", side_effect=self._refuse), \
                patch("subprocess.run", side_effect=self._refuse), \
                patch("socket.socket", side_effect=self._refuse), \
                patch("socket.create_connection", side_effect=self._refuse):
            result = execute_prepared_run(outcome.run)
        self.assertTrue(result.unavailable)
        self.assertFalse(result.dispatched)

    def test_preparation_creates_no_file(self) -> None:
        base = Path(tempfile.mkdtemp(prefix="pb-isolated-curation-"))
        self.addCleanup(shutil.rmtree, base, ignore_errors=True)
        previous = Path.cwd()
        os.chdir(base)
        self.addCleanup(os.chdir, previous)
        before = sorted(os.listdir(base))
        outcome = prepare()
        self.assertTrue(outcome.ok)
        self.assertEqual(sorted(os.listdir(base)), before)

    def test_the_module_imports_no_host_interface(self) -> None:
        source = Path(isolated_curation.__file__).read_text(encoding="utf-8")
        tree = ast.parse(source)
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
        forbidden = {"os", "pathlib", "subprocess", "shutil", "socket", "urllib",
                     "http", "requests", "tempfile", "sqlite3"}
        self.assertEqual(imported & forbidden, set())

    def test_the_module_calls_no_host_interface(self) -> None:
        source = Path(isolated_curation.__file__).read_text(encoding="utf-8")
        tree = ast.parse(source)
        called: set[str] = set()
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            target = node.func
            if isinstance(target, ast.Name):
                called.add(target.id)
            elif isinstance(target, ast.Attribute):
                if (
                    target.attr == "compile"
                    and isinstance(target.value, ast.Name)
                    and target.value.id == "re"
                ):
                    continue
                called.add(target.attr)
        forbidden = {"open", "exec", "eval", "compile", "__import__", "system",
                     "run", "Popen", "check_call", "check_output", "urlopen"}
        self.assertEqual(called & forbidden, set())

    def test_the_module_reaches_no_side_effect_module(self) -> None:
        source = Path(isolated_curation.__file__).read_text(encoding="utf-8")
        tree = ast.parse(source)
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
        forbidden = {"inbox_journal", "inference_broker", "curation", "cli",
                     "repository"}
        self.assertEqual(imported & forbidden, set())

    def test_the_module_exposes_no_apply_or_acknowledge_api(self) -> None:
        names = [name for name in dir(isolated_curation) if not name.startswith("_")]
        for name in names:
            lowered = name.casefold()
            self.assertNotIn("acknowledge", lowered)
            self.assertNotIn("apply", lowered)
            self.assertNotIn("journal", lowered)
            self.assertNotIn("archive", lowered)
            self.assertNotIn("commit", lowered)

    def test_the_module_exposes_only_the_documented_api(self) -> None:
        self.assertEqual(
            sorted(isolated_curation.__all__),
            sorted([
                "MAX_PREPARED_BYTES",
                "MAX_PREPARED_CONTEXTS",
                "MAX_PREPARED_ITEMS",
                "MAX_PREPARED_RECEIPTS",
                "MAX_PREPARED_TARGETS",
                "REASON_CONSENT_BYTES",
                "REASON_CONSENT_ITEMS",
                "REASON_CONSENT_MISSING",
                "REASON_CONSENT_REFUSED",
                "REASON_CONSENT_SCOPE",
                "REASON_CONTEXT_TARGET",
                "REASON_DESCRIPTOR_CLOSED",
                "REASON_DESCRIPTOR_INVALID",
                "REASON_DESCRIPTOR_MISMATCH",
                "REASON_DESTINATION",
                "REASON_DIGEST",
                "REASON_DISPATCH_READY",
                "REASON_DISPATCH_UNAVAILABLE",
                "REASON_DUPLICATE_CONTEXT",
                "REASON_DUPLICATE_RECEIPT",
                "REASON_DUPLICATE_TARGET",
                "REASON_MODEL",
                "REASON_RECEIPT_ID",
                "REASON_SIZE",
                "REASON_TARGET_CONTEXT",
                "REASON_TOO_MANY_BYTES",
                "REASON_TOO_MANY_CONTEXTS",
                "REASON_TOO_MANY_ITEMS",
                "REASON_TOO_MANY_RECEIPTS",
                "REASON_TOO_MANY_TARGETS",
                "ConsentDecision",
                "DestinationDecision",
                "ExecutionOutcome",
                "ModelDecision",
                "PreparedContextFile",
                "PreparedReceipt",
                "PreparedRun",
                "PreparedRunOutcome",
                "SealedContextFile",
                "SealedReceipt",
                "execute_prepared_run",
                "prepare_curation_run",
            ]),
        )


class LeakTests(unittest.TestCase):
    def test_a_refusal_carries_a_fixed_reason(self) -> None:
        outcome = prepare(approval=consent(approved=False))
        self.assertIn(outcome.reason, FIXED_REASONS)

    def test_a_refusal_carries_no_payload(self) -> None:
        receipt, context, target = valid_inputs()
        broken = SealedReceipt(
            RECEIPT_ID, digest_of(b"another version"), receipt.size,
            receipt.snapshot,
        )
        outcome = prepare([broken], [context], [target])
        body = json.dumps(outcome.manifest(), sort_keys=True)
        self.assertNotIn("RECEIPT-BODY-MARKER", body)
        self.assertNotIn("CONTEXT-BODY-MARKER", body)
        self.assertNotIn(RECEIPT_PATH, body)
        self.assertNotIn(CONTEXT_PATH, body)
        self.assertNotIn(RECEIPT_ID, body)
        self.assertNotIn("another version", body)

    def test_a_prepared_manifest_carries_no_payload(self) -> None:
        outcome = prepare()
        run = outcome.run
        assert run is not None
        body = json.dumps(run.manifest(), sort_keys=True)
        self.assertNotIn("RECEIPT-BODY-MARKER", body)
        self.assertNotIn("CONTEXT-BODY-MARKER", body)

    def test_an_exception_carries_no_payload(self) -> None:
        with self.assertRaises(TypeError) as caught:
            prepare_curation_run(
                [],
                [],
                [],
                destination=DestinationDecision(DESTINATION),
                model=ModelDecision(MODEL),
                consent=object(),  # type: ignore[arg-type]
            )
        self.assertNotIn("RECEIPT-BODY-MARKER", str(caught.exception))


class ExecutionTests(unittest.TestCase):
    def test_every_attempt_to_execute_is_unavailable(self) -> None:
        outcome = prepare()
        run = outcome.run
        assert run is not None
        expected = ExecutionOutcome("unavailable", REASON_DISPATCH_UNAVAILABLE)
        self.assertEqual(execute_prepared_run(run), expected)
        self.assertEqual(execute_prepared_run(None), expected)
        self.assertEqual(execute_prepared_run(object()), expected)

    def test_the_execution_outcome_is_fixed(self) -> None:
        result = execute_prepared_run()
        self.assertEqual(result.status, "unavailable")
        self.assertEqual(result.reason, REASON_DISPATCH_UNAVAILABLE)
        self.assertTrue(result.unavailable)
        self.assertFalse(result.dispatched)

    def test_a_prepared_run_is_still_not_dispatch_ready(self) -> None:
        outcome = prepare()
        run = outcome.run
        assert run is not None
        result = execute_prepared_run(run)
        self.assertFalse(result.dispatched)
        self.assertFalse(run.dispatch_ready)
        self.assertFalse(outcome.dispatch_ready)


class RealCaptureTests(unittest.TestCase):
    """A prepared run composes the outcomes of the real capture primitives.

    The repository is disposable and synthetic. The host, not the prepared
    run module, bridges a capture result into a descriptor. No harness,
    model, profile or network is involved.
    """

    def setUp(self) -> None:
        self.base = Path(tempfile.mkdtemp(prefix="pb-isolated-curation-repo-"))
        self.addCleanup(shutil.rmtree, self.base, ignore_errors=True)
        self.root = self.base / "repo"
        self.root.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        initialize(self.root, Config())
        self.handles: list[ApprovedSnapshot] = []
        self.addCleanup(self._close_handles)

    def _close_handles(self) -> None:
        for handle in self.handles:
            handle.close()
        self.handles.clear()

    def write(self, relative: str, text: str) -> Path:
        target = self.root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        return target

    def test_a_run_composes_real_capture_outcomes(self) -> None:
        receipt_text = (
            "---\n"
            f"id: {RECEIPT_ID}\n"
            'title: "Reviewed receipt"\n'
            "type: capture\n"
            "status: pending\n"
            "---\n\n"
            "Approved summary body.\n"
        )
        self.write(f"knowledge/inbox/{RECEIPT_ID}.md", receipt_text)
        context_text = (
            "---\n"
            "id: page-one\n"
            'title: "Page One"\n'
            "type: decision-index\n"
            "status: current\n"
            "---\n\n"
            "Canonical page body.\n"
        )
        self.write(CONTEXT_PATH, context_text)

        receipt_bytes = (self.root / f"knowledge/inbox/{RECEIPT_ID}.md").read_bytes()
        receipt_digest = digest_of(receipt_bytes)
        receipt_outcome = capture_approved_receipt(
            self.root,
            ApprovedReceipt(
                f"knowledge/inbox/{RECEIPT_ID}.md",
                RECEIPT_ID,
                receipt_digest,
                len(receipt_bytes),
                UniquenessEvidence(RECEIPT_ID, 1, receipt_digest, True),
            ),
        )
        self.assertTrue(receipt_outcome.sealed)
        assert receipt_outcome.snapshot is not None
        self.handles.append(receipt_outcome.snapshot)

        context_bytes = (self.root / CONTEXT_PATH).read_bytes()
        context_outcome = capture_approved_context(
            self.root,
            ApprovedContextFile(
                CONTEXT_PATH, digest_of(context_bytes), len(context_bytes)
            ),
        )
        self.assertTrue(context_outcome.sealed)
        assert context_outcome.snapshot is not None
        self.handles.append(context_outcome.snapshot)

        receipt = SealedReceipt(
            receipt_outcome.receipt_id or "",
            receipt_outcome.digest or "",
            receipt_outcome.size or 0,
            receipt_outcome.snapshot,
        )
        context = SealedContextFile(
            context_outcome.digest or "",
            context_outcome.size or 0,
            context_outcome.snapshot,
        )
        target = AllowedTarget(TARGET_ID, context.digest)
        outcome = prepare_curation_run(
            [receipt],
            [context],
            [target],
            destination=DestinationDecision(DESTINATION),
            model=ModelDecision(MODEL),
            consent=consent(),
        )
        self.assertTrue(outcome.ok, outcome.reason)
        run = outcome.run
        assert run is not None
        self.assertEqual(run.receipts[0].receipt_id, RECEIPT_ID)
        self.assertEqual(run.contexts[0].target_id, TARGET_ID)
        self.assertEqual(run.total_bytes, len(receipt_bytes) + len(context_bytes))
        body = json.dumps(run.manifest(), sort_keys=True)
        self.assertNotIn("knowledge/inbox", body)
        self.assertNotIn("Approved summary body", body)
        self.assertNotIn("Canonical page body", body)

    def test_a_closed_capture_is_refused(self) -> None:
        receipt, context, target = valid_inputs()
        receipt.snapshot.close()
        outcome = prepare([receipt], [context], [target])
        self.assertEqual(outcome.reason, REASON_DESCRIPTOR_CLOSED)


if __name__ == "__main__":
    unittest.main()

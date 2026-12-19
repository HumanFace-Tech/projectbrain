"""Tests for the pure bounded worker admission evaluator.

Every fact is synthetic and supplied in memory. No worker, harness, model,
profile, network, repository, lock file, or real inbox is involved.
"""

from __future__ import annotations

import ast
import dataclasses
import hashlib
import json
import unittest
from pathlib import Path

from projectbrain import worker_admission
from projectbrain.worker_admission import (
    DEFAULT_COOLDOWN_SECONDS,
    DEFAULT_DEADLINE_SECONDS,
    DEFAULT_MAX_ESTIMATED_TOKENS,
    DEFAULT_MAX_INPUT_BYTES,
    DEFAULT_MAX_INPUTS,
    DEFAULT_MIN_PENDING_RECEIPTS,
    DEFAULT_QUIET_SECONDS,
    LOCK_BUSY,
    LOCK_FREE,
    LOCK_UNKNOWN,
    MAX_RECEIPT_FACTS,
    REASON_BUDGET,
    REASON_CANCELLED,
    REASON_COOLDOWN,
    REASON_INSUFFICIENT_RECEIPTS,
    REASON_LOCK_BUSY,
    REASON_LOCK_UNKNOWN,
    REASON_MALFORMED_FACTS,
    REASON_NOT_QUIET,
    REASON_OPT_IN_DISABLED,
    REASON_ROUTE_UNAVAILABLE,
    REASON_TOO_MANY_FACTS,
    ROUTE_UNAVAILABLE,
    ROUTE_VERIFIED_ASYNC,
    STATE_PENDING,
    AdmissionDecision,
    AdmissionFacts,
    AdmissionPolicy,
    ReceiptFact,
    SelectedInput,
    evaluate_worker_admission,
)

NOW = 10_000
QUIET_CAPTURE = NOW - DEFAULT_QUIET_SECONDS - 100
SENTINEL = "SECRET-PATH-CONTENT-SENTINEL"

FIXED_REASONS = frozenset({
    REASON_BUDGET,
    REASON_CANCELLED,
    REASON_COOLDOWN,
    REASON_INSUFFICIENT_RECEIPTS,
    REASON_LOCK_BUSY,
    REASON_LOCK_UNKNOWN,
    REASON_MALFORMED_FACTS,
    REASON_NOT_QUIET,
    REASON_OPT_IN_DISABLED,
    REASON_ROUTE_UNAVAILABLE,
    REASON_TOO_MANY_FACTS,
})


def digest_for(label: str) -> str:
    return hashlib.sha256(label.encode("utf-8")).hexdigest()


def receipt(
    index: int,
    *,
    state: str = STATE_PENDING,
    captured: int = QUIET_CAPTURE,
    size: int = 100,
    tokens: int = 20,
    input_id: str | None = None,
    digest: str | None = None,
) -> ReceiptFact:
    return ReceiptFact(
        input_id=f"receipt-{index:02d}" if input_id is None else input_id,
        digest=digest_for(f"receipt-{index:02d}") if digest is None else digest,
        state=state,
        captured_at_seconds=captured,
        size_bytes=size,
        estimated_tokens=tokens,
    )


def receipts(count: int = 5, **kwargs: object) -> tuple[ReceiptFact, ...]:
    return tuple(receipt(index, **kwargs) for index in range(count))


def enabled_facts(
    items: tuple[ReceiptFact, ...] | None = None,
    **overrides: object,
) -> AdmissionFacts:
    values: dict[str, object] = {
        "now_seconds": NOW,
        "last_attempt_at_seconds": None,
        "receipts": receipts() if items is None else items,
        "opt_in": True,
        "route_support": ROUTE_VERIFIED_ASYNC,
        "lock_state": LOCK_FREE,
        "cancelled": False,
        "policy": AdmissionPolicy(),
    }
    values.update(overrides)
    return AdmissionFacts(**values)


class DefaultsAndGateTests(unittest.TestCase):
    def assert_refused(
        self, decision: AdmissionDecision, reason: str
    ) -> None:
        self.assertFalse(decision.admitted)
        self.assertTrue(decision.blocked)
        self.assertEqual(decision.reason, reason)
        self.assertEqual(decision.selected, ())
        self.assertEqual(decision.total_bytes, 0)
        self.assertEqual(decision.estimated_tokens, 0)
        self.assertEqual(decision.deadline_seconds, 0)
        self.assertEqual(decision.remaining_pending, 0)
        self.assertFalse(decision.execution_authorization)
        self.assertIn(decision.reason, FIXED_REASONS)
        self.assertIs(decision.manifest()["execution_authorization"], False)

    def test_default_policy_matches_the_lifecycle_contract(self) -> None:
        policy = AdmissionPolicy()
        self.assertEqual(
            policy.min_pending_receipts, DEFAULT_MIN_PENDING_RECEIPTS
        )
        self.assertEqual(policy.min_pending_receipts, 5)
        self.assertEqual(policy.quiet_seconds, DEFAULT_QUIET_SECONDS)
        self.assertEqual(policy.quiet_seconds, 30)
        self.assertEqual(policy.cooldown_seconds, DEFAULT_COOLDOWN_SECONDS)
        self.assertEqual(policy.cooldown_seconds, 300)
        self.assertEqual(policy.max_inputs, DEFAULT_MAX_INPUTS)
        self.assertEqual(policy.max_inputs, 20)
        self.assertEqual(policy.max_input_bytes, DEFAULT_MAX_INPUT_BYTES)
        self.assertEqual(policy.max_input_bytes, 131_072)
        self.assertEqual(
            policy.max_estimated_tokens, DEFAULT_MAX_ESTIMATED_TOKENS
        )
        self.assertEqual(policy.max_estimated_tokens, 32_000)
        self.assertEqual(policy.deadline_seconds, DEFAULT_DEADLINE_SECONDS)
        self.assertEqual(policy.deadline_seconds, 600)

    def test_empty_default_facts_fail_closed(self) -> None:
        decision = evaluate_worker_admission(AdmissionFacts())
        self.assert_refused(decision, REASON_OPT_IN_DISABLED)

    def test_opt_in_defaults_off(self) -> None:
        facts = enabled_facts(opt_in=False)
        self.assert_refused(
            evaluate_worker_admission(facts), REASON_OPT_IN_DISABLED
        )

    def test_verified_async_route_defaults_unavailable(self) -> None:
        facts = enabled_facts(route_support=ROUTE_UNAVAILABLE)
        self.assert_refused(
            evaluate_worker_admission(facts), REASON_ROUTE_UNAVAILABLE
        )
        default_route = AdmissionFacts(opt_in=True)
        self.assertEqual(default_route.route_support, ROUTE_UNAVAILABLE)
        self.assert_refused(
            evaluate_worker_admission(default_route), REASON_ROUTE_UNAVAILABLE
        )

    def test_route_string_is_host_asserted_not_verified_capability(self) -> None:
        decision = evaluate_worker_admission(
            enabled_facts(route_support=ROUTE_VERIFIED_ASYNC)
        )
        self.assertTrue(decision.admitted)
        self.assertIs(decision.execution_authorization, False)
        self.assertIs(decision.manifest()["execution_authorization"], False)
        self.assertNotIn("route", json.dumps(decision.manifest()))
        for value in ("verified", "verified_async", "async", "yes"):
            with self.subTest(route_support=value):
                refused = evaluate_worker_admission(
                    enabled_facts(route_support=value)
                )
                self.assert_refused(refused, REASON_MALFORMED_FACTS)

    def test_unknown_lock_state_fails_closed(self) -> None:
        self.assertEqual(AdmissionFacts().lock_state, LOCK_UNKNOWN)
        facts = enabled_facts(lock_state=LOCK_UNKNOWN)
        self.assert_refused(
            evaluate_worker_admission(facts), REASON_LOCK_UNKNOWN
        )

    def test_busy_lock_fails_closed(self) -> None:
        facts = enabled_facts(lock_state=LOCK_BUSY)
        self.assert_refused(evaluate_worker_admission(facts), REASON_LOCK_BUSY)

    def test_cancellation_fails_closed(self) -> None:
        facts = enabled_facts(cancelled=True)
        self.assert_refused(
            evaluate_worker_admission(facts), REASON_CANCELLED
        )

    def test_an_otherwise_valid_facts_set_is_admitted(self) -> None:
        decision = evaluate_worker_admission(enabled_facts())
        self.assertTrue(decision.admitted)
        self.assertFalse(decision.blocked)
        self.assertEqual(decision.reason, "")
        self.assertEqual(len(decision.selected), 5)
        self.assertEqual(decision.deadline_seconds, 600)
        self.assertEqual(decision.remaining_pending, 0)
        self.assertFalse(decision.execution_authorization)
        self.assertIs(decision.manifest()["execution_authorization"], False)

    def test_cancellation_wins_over_other_missing_conditions(self) -> None:
        facts = enabled_facts(opt_in=False, cancelled=True)
        self.assert_refused(
            evaluate_worker_admission(facts), REASON_CANCELLED
        )


class ThresholdAndStateTests(unittest.TestCase):
    def test_threshold_five_is_inclusive(self) -> None:
        four = evaluate_worker_admission(enabled_facts(receipts(4)))
        self.assertFalse(four.admitted)
        self.assertEqual(four.reason, REASON_INSUFFICIENT_RECEIPTS)
        five = evaluate_worker_admission(enabled_facts(receipts(5)))
        self.assertTrue(five.admitted)
        self.assertEqual(len(five.selected), 5)

    def test_non_pending_states_are_not_counted(self) -> None:
        items = receipts(4) + (receipt(4, state="archived"),)
        decision = evaluate_worker_admission(enabled_facts(items))
        self.assertFalse(decision.admitted)
        self.assertEqual(decision.reason, REASON_INSUFFICIENT_RECEIPTS)

    def test_only_pending_versions_are_selected(self) -> None:
        items = receipts(5) + (
            receipt(5, state="blocked"),
            receipt(6, state="processing"),
            receipt(7, state="unresolved"),
            receipt(8, state="acknowledged"),
            receipt(9, state="archived"),
        )
        decision = evaluate_worker_admission(enabled_facts(items))
        self.assertTrue(decision.admitted)
        self.assertEqual(
            [item.input_id for item in decision.selected],
            [f"receipt-{index:02d}" for index in range(5)],
        )
        self.assertEqual(decision.remaining_pending, 0)

    def test_distinct_versions_of_one_receipt_id_count_separately(self) -> None:
        items = tuple(
            receipt(index, input_id="receipt-shared")
            for index in range(5)
        )
        decision = evaluate_worker_admission(enabled_facts(items))
        self.assertTrue(decision.admitted)
        self.assertEqual(len(decision.selected), 5)

    def test_duplicate_input_version_facts_fail_closed(self) -> None:
        duplicate = receipt(0)
        decision = evaluate_worker_admission(
            enabled_facts(receipts(4) + (duplicate,))
        )
        self.assertFalse(decision.admitted)
        self.assertEqual(decision.reason, REASON_MALFORMED_FACTS)


class TimingTests(unittest.TestCase):
    def test_quiet_period_thirty_seconds_is_inclusive(self) -> None:
        exact_items = tuple(
            receipt(index, captured=NOW - 30) for index in range(5)
        )
        decision = evaluate_worker_admission(enabled_facts(exact_items))
        self.assertTrue(decision.admitted)

        too_recent = tuple(
            receipt(index, captured=NOW - 29) for index in range(5)
        )
        refused = evaluate_worker_admission(enabled_facts(too_recent))
        self.assertFalse(refused.admitted)
        self.assertEqual(refused.reason, REASON_NOT_QUIET)

    def test_quiet_uses_the_latest_supplied_capture_time(self) -> None:
        items = receipts(5) + (
            receipt(5, state="blocked", captured=NOW - 29),
        )
        decision = evaluate_worker_admission(enabled_facts(items))
        self.assertFalse(decision.admitted)
        self.assertEqual(decision.reason, REASON_NOT_QUIET)

    def test_cooldown_five_minutes_is_inclusive(self) -> None:
        at_boundary = enabled_facts(last_attempt_at_seconds=NOW - 300)
        decision = evaluate_worker_admission(at_boundary)
        self.assertTrue(decision.admitted)

        inside = enabled_facts(last_attempt_at_seconds=NOW - 299)
        refused = evaluate_worker_admission(inside)
        self.assertFalse(refused.admitted)
        self.assertEqual(refused.reason, REASON_COOLDOWN)

    def test_no_observed_attempt_means_no_cooldown(self) -> None:
        decision = evaluate_worker_admission(
            enabled_facts(last_attempt_at_seconds=None)
        )
        self.assertTrue(decision.admitted)

    def test_future_timestamps_fail_closed(self) -> None:
        future_capture = receipts(4) + (
            receipt(4, captured=NOW + 1),
        )
        for facts in (
            enabled_facts(future_capture),
            enabled_facts(last_attempt_at_seconds=NOW + 1),
        ):
            decision = evaluate_worker_admission(facts)
            self.assertFalse(decision.admitted)
            self.assertEqual(decision.reason, REASON_MALFORMED_FACTS)


class BudgetSelectionTests(unittest.TestCase):
    def test_twenty_inputs_are_admitted_and_the_rest_remain_pending(self) -> None:
        items = tuple(
            receipt(index, captured=QUIET_CAPTURE + index)
            for index in range(21)
        )
        decision = evaluate_worker_admission(enabled_facts(items))
        self.assertTrue(decision.admitted)
        self.assertEqual(len(decision.selected), 20)
        self.assertEqual(
            [item.input_id for item in decision.selected],
            [f"receipt-{index:02d}" for index in range(20)],
        )
        self.assertEqual(decision.remaining_pending, 1)
        self.assertTrue(all(item.state == STATE_PENDING for item in items))

    def test_selection_order_is_deterministic(self) -> None:
        items = tuple(
            receipt(index, captured=QUIET_CAPTURE + (4 - index))
            for index in range(5)
        )
        forward = evaluate_worker_admission(enabled_facts(items))
        backward = evaluate_worker_admission(enabled_facts(tuple(reversed(items))))
        self.assertTrue(forward.admitted)
        self.assertEqual(forward, backward)
        self.assertEqual(
            [item.input_id for item in forward.selected],
            [f"receipt-{index:02d}" for index in range(4, -1, -1)],
        )

    def test_byte_budget_128_kib_is_inclusive(self) -> None:
        sizes = (26216, 26214, 26214, 26214, 26214)
        self.assertEqual(sum(sizes), DEFAULT_MAX_INPUT_BYTES)
        items = tuple(
            receipt(index, size=size, tokens=1)
            for index, size in enumerate(sizes)
        )
        admitted = evaluate_worker_admission(enabled_facts(items))
        self.assertTrue(admitted.admitted)
        self.assertEqual(admitted.total_bytes, 131_072)
        self.assertEqual(len(admitted.selected), 5)

        over = tuple(
            receipt(
                index,
                size=size + (1 if index == 4 else 0),
                tokens=1,
            )
            for index, size in enumerate(sizes)
        )
        refused = evaluate_worker_admission(enabled_facts(over))
        self.assertFalse(refused.admitted)
        self.assertEqual(refused.reason, REASON_BUDGET)
        self.assertEqual(refused.selected, ())

    def test_token_budget_32000_is_inclusive(self) -> None:
        tokens = (6400, 6400, 6400, 6400, 6400)
        self.assertEqual(sum(tokens), DEFAULT_MAX_ESTIMATED_TOKENS)
        items = tuple(
            receipt(index, size=1, tokens=count)
            for index, count in enumerate(tokens)
        )
        admitted = evaluate_worker_admission(enabled_facts(items))
        self.assertTrue(admitted.admitted)
        self.assertEqual(admitted.estimated_tokens, 32_000)

        over = tuple(
            receipt(
                index,
                size=1,
                tokens=count + (1 if index == 4 else 0),
            )
            for index, count in enumerate(tokens)
        )
        refused = evaluate_worker_admission(enabled_facts(over))
        self.assertFalse(refused.admitted)
        self.assertEqual(refused.reason, REASON_BUDGET)

    def test_an_oversized_early_input_is_skipped_for_later_inputs(self) -> None:
        items = (receipt(0, size=131_073, tokens=1),) + tuple(
            receipt(index, size=100, tokens=1) for index in range(1, 6)
        )
        decision = evaluate_worker_admission(enabled_facts(items))
        self.assertTrue(decision.admitted)
        self.assertEqual(
            [item.input_id for item in decision.selected],
            [f"receipt-{index:02d}" for index in range(1, 6)],
        )
        self.assertEqual(decision.remaining_pending, 1)

    def test_thresholds_are_tunable_defaults_not_hard_limits(self) -> None:
        raised = AdmissionPolicy(
            min_pending_receipts=6,
            quiet_seconds=120,
            cooldown_seconds=900,
        )
        five = evaluate_worker_admission(
            enabled_facts(receipts(5), policy=raised)
        )
        self.assertFalse(five.admitted)
        self.assertEqual(five.reason, REASON_INSUFFICIENT_RECEIPTS)
        self.assertEqual(five.remaining_pending, 0)

        admitted = evaluate_worker_admission(
            enabled_facts(receipts(6), policy=raised)
        )
        self.assertTrue(admitted.admitted)
        self.assertEqual(len(admitted.selected), 6)

        not_quiet = tuple(
            receipt(index, captured=NOW - 60) for index in range(6)
        )
        refused_quiet = evaluate_worker_admission(
            enabled_facts(not_quiet, policy=raised)
        )
        self.assertEqual(refused_quiet.reason, REASON_NOT_QUIET)

        refused_cooldown = evaluate_worker_admission(
            enabled_facts(
                receipts(6),
                last_attempt_at_seconds=NOW - 600,
                policy=raised,
            )
        )
        self.assertEqual(refused_cooldown.reason, REASON_COOLDOWN)

    def test_policy_can_tighten_bounds_but_not_widen_them(self) -> None:
        tighter = AdmissionPolicy(
            min_pending_receipts=5,
            max_inputs=5,
            max_input_bytes=500,
            max_estimated_tokens=100,
            deadline_seconds=60,
        )
        decision = evaluate_worker_admission(
            enabled_facts(policy=tighter)
        )
        self.assertTrue(decision.admitted)
        self.assertEqual(decision.deadline_seconds, 60)

        for policy in (
            AdmissionPolicy(max_inputs=21),
            AdmissionPolicy(max_input_bytes=131_073),
            AdmissionPolicy(max_estimated_tokens=32_001),
            AdmissionPolicy(deadline_seconds=601),
            AdmissionPolicy(min_pending_receipts=6, max_inputs=5),
            AdmissionPolicy(min_pending_receipts=0),
            AdmissionPolicy(max_inputs=0),
            AdmissionPolicy(deadline_seconds=0),
        ):
            with self.subTest(policy=policy):
                refused = evaluate_worker_admission(
                    enabled_facts(policy=policy)
                )
                self.assertFalse(refused.admitted)
                self.assertEqual(refused.reason, REASON_MALFORMED_FACTS)


class MalformedFactsTests(unittest.TestCase):
    def assert_malformed(self, facts: object) -> AdmissionDecision:
        decision = evaluate_worker_admission(facts)  # type: ignore[arg-type]
        self.assertFalse(decision.admitted)
        self.assertEqual(decision.reason, REASON_MALFORMED_FACTS)
        self.assertEqual(decision.selected, ())
        self.assertNotIn(SENTINEL, decision.reason)
        self.assertNotIn(SENTINEL, repr(decision))
        self.assertNotIn(SENTINEL, json.dumps(decision.manifest()))
        return decision

    def test_wrong_facts_object_fails_closed(self) -> None:
        self.assert_malformed(object())
        self.assert_malformed(None)

    def test_non_tuple_receipts_fail_closed(self) -> None:
        facts = dataclasses.replace(enabled_facts(), receipts=list(receipts()))
        self.assert_malformed(facts)

    def test_invalid_field_types_fail_closed(self) -> None:
        cases = (
            enabled_facts(opt_in=1),
            enabled_facts(cancelled="no"),
            enabled_facts(now_seconds=True),
            enabled_facts(now_seconds=-1),
            enabled_facts(now_seconds=253_402_300_800_000),
            enabled_facts(last_attempt_at_seconds=False),
            enabled_facts(last_attempt_at_seconds=-1),
            enabled_facts(route_support=SENTINEL),
            enabled_facts(lock_state=SENTINEL),
            enabled_facts(policy=object()),
        )
        for facts in cases:
            with self.subTest(facts=repr(facts)[:80]):
                self.assert_malformed(facts)

    def test_invalid_policy_values_fail_closed(self) -> None:
        for policy in (
            AdmissionPolicy(min_pending_receipts=True),
            AdmissionPolicy(quiet_seconds=-1),
            AdmissionPolicy(cooldown_seconds=False),
            AdmissionPolicy(max_input_bytes=0),
            AdmissionPolicy(max_estimated_tokens="32000"),
            AdmissionPolicy(deadline_seconds=None),
        ):
            with self.subTest(policy=policy):
                self.assert_malformed(enabled_facts(policy=policy))

    def test_malformed_receipt_facts_fail_closed(self) -> None:
        base = receipt(0)
        cases = (
            ("object", object()),
            (
                "path-shape-id",
                dataclasses.replace(base, input_id=f"../{SENTINEL}"),
            ),
            ("bad-digest", dataclasses.replace(base, digest="not-a-digest")),
            ("uppercase-digest", dataclasses.replace(base, digest="A" * 64)),
            ("unknown-state", dataclasses.replace(base, state="mystery")),
            ("state-not-text", dataclasses.replace(base, state=None)),
            ("id-not-text", dataclasses.replace(base, input_id=None)),
            ("digest-not-text", dataclasses.replace(base, digest=None)),
            (
                "future-captured",
                dataclasses.replace(base, captured_at_seconds=NOW + 1),
            ),
            (
                "bool-size",
                dataclasses.replace(base, size_bytes=True),
            ),
            (
                "negative-size",
                dataclasses.replace(base, size_bytes=-1),
            ),
            (
                "oversized-size",
                dataclasses.replace(base, size_bytes=1_000_000_001),
            ),
            (
                "bool-tokens",
                dataclasses.replace(base, estimated_tokens=False),
            ),
            (
                "negative-tokens",
                dataclasses.replace(base, estimated_tokens=-1),
            ),
            (
                "oversized-tokens",
                dataclasses.replace(base, estimated_tokens=1_000_000_001),
            ),
        )
        for label, broken in cases:
            with self.subTest(label=label):
                self.assert_malformed(enabled_facts((broken,) + receipts(4)[1:]))

    def test_too_many_facts_fail_closed(self) -> None:
        items = tuple(
            receipt(index) for index in range(MAX_RECEIPT_FACTS + 1)
        )
        decision = evaluate_worker_admission(enabled_facts(items))
        self.assertFalse(decision.admitted)
        self.assertEqual(decision.reason, REASON_TOO_MANY_FACTS)
        self.assertEqual(decision.selected, ())

    def test_refusal_never_echoes_identifiers_or_content(self) -> None:
        bad_id = f"../../{SENTINEL}.md"
        facts = enabled_facts(
            receipts(4) + (receipt(4, input_id=bad_id),)
        )
        decision = self.assert_malformed(facts)
        self.assertIn(decision.reason, FIXED_REASONS)


class ImmutabilityAndSideEffectTests(unittest.TestCase):
    def test_facts_and_decisions_are_immutable(self) -> None:
        facts = enabled_facts()
        decision = evaluate_worker_admission(facts)
        with self.assertRaises(dataclasses.FrozenInstanceError):
            facts.opt_in = False  # type: ignore[misc]
        with self.assertRaises(dataclasses.FrozenInstanceError):
            facts.receipts[0].state = "archived"  # type: ignore[misc]
        with self.assertRaises(dataclasses.FrozenInstanceError):
            facts.policy.quiet_seconds = 0  # type: ignore[misc]
        with self.assertRaises(dataclasses.FrozenInstanceError):
            decision.admitted = False  # type: ignore[misc]
        with self.assertRaises(dataclasses.FrozenInstanceError):
            decision.selected[0].input_id = "other"  # type: ignore[misc]

    def test_evaluation_does_not_mutate_facts_and_is_deterministic(self) -> None:
        facts = enabled_facts(receipts(8))
        before = repr(facts)
        first = evaluate_worker_admission(facts)
        second = evaluate_worker_admission(facts)
        self.assertEqual(first, second)
        self.assertEqual(repr(facts), before)
        self.assertTrue(all(item.state == STATE_PENDING for item in facts.receipts))

    def test_selected_and_decision_manifests_are_content_free_and_stable(self) -> None:
        decision = evaluate_worker_admission(enabled_facts())
        manifest = decision.manifest()
        self.assertEqual(
            set(manifest),
            {
                "admitted",
                "reason",
                "selected",
                "input_count",
                "total_bytes",
                "estimated_tokens",
                "deadline_seconds",
                "remaining_pending",
                "execution_authorization",
            },
        )
        self.assertEqual(manifest["input_count"], 5)
        for entry in manifest["selected"]:
            self.assertEqual(
                set(entry),
                {
                    "input_id",
                    "digest",
                    "captured_at_seconds",
                    "size_bytes",
                    "estimated_tokens",
                },
            )
        self.assertNotIn("path", json.dumps(manifest))
        self.assertNotIn("content", json.dumps(manifest))
        self.assertNotIn(SENTINEL, json.dumps(manifest))
        self.assertIs(manifest["execution_authorization"], False)

    def test_admission_evaluation_is_not_execution_authorization(self) -> None:
        admitted = evaluate_worker_admission(enabled_facts())
        refused = evaluate_worker_admission(enabled_facts(cancelled=True))
        for decision in (admitted, refused):
            self.assertIs(decision.execution_authorization, False)
            self.assertIs(decision.manifest()["execution_authorization"], False)
        self.assertTrue(admitted.admitted)
        self.assertIs(admitted.manifest()["admitted"], True)
        self.assertIsInstance(admitted.selected[0], SelectedInput)

    def test_module_imports_no_host_interface(self) -> None:
        source = Path(worker_admission.__file__).read_text(encoding="utf-8")
        tree = ast.parse(source)
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
        forbidden = {
            "os",
            "pathlib",
            "subprocess",
            "shutil",
            "socket",
            "urllib",
            "http",
            "requests",
            "tempfile",
            "sqlite3",
            "time",
            "datetime",
            "threading",
            "asyncio",
            "multiprocessing",
            "signal",
            "uuid",
            "random",
            "secrets",
            "fcntl",
            "projectbrain",
        }
        self.assertEqual(imported & forbidden, set())

    def test_module_calls_no_host_interface(self) -> None:
        source = Path(worker_admission.__file__).read_text(encoding="utf-8")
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
        forbidden = {
            "open",
            "exec",
            "eval",
            "compile",
            "__import__",
            "system",
            "run",
            "Popen",
            "check_call",
            "check_output",
            "urlopen",
            "socket",
            "time",
            "sleep",
            "mkdir",
            "unlink",
            "remove",
        }
        self.assertEqual(called & forbidden, set())


if __name__ == "__main__":
    unittest.main()

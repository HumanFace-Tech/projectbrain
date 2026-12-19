"""Synthetic tests for private rewrite proposal and approval primitives.

All values are synthetic and no model, harness, profile, network, filesystem
or publication path is used.
"""

from __future__ import annotations

import ast
import dataclasses
import hashlib
import json
import unittest
from pathlib import Path
from unittest.mock import patch

from projectbrain import sensitivity_approval
from projectbrain.sensitivity_approval import (
    DESTINATION_ABSENT,
    DESTINATION_PRESENT,
    REASON_APPROVAL_CANDIDATE,
    REASON_APPROVAL_DESTINATION,
    REASON_APPROVAL_DESTINATION_STATE,
    REASON_APPROVAL_KNOWLEDGE_PATH,
    REASON_APPROVAL_SOURCE,
    REASON_CANDIDATE,
    REASON_CANDIDATE_CHANGED,
    REASON_CANDIDATE_SIZE,
    REASON_CURRENT_CANDIDATE,
    REASON_CURRENT_DESTINATION,
    REASON_CURRENT_DESTINATION_STATE,
    REASON_CURRENT_KNOWLEDGE_PATH,
    REASON_CURRENT_SOURCE,
    REASON_DESTINATION,
    REASON_DESTINATION_CHANGED,
    REASON_DESTINATION_STATE,
    REASON_DESTINATION_STATE_CHANGED,
    REASON_KNOWLEDGE_PATH,
    REASON_KNOWLEDGE_PATH_CHANGED,
    REASON_NOT_APPROVED,
    REASON_PROPOSAL_INVALID,
    REASON_PROPOSAL_TAMPERED,
    REASON_REVIEW_DECISION,
    REASON_REVIEW_INVALID,
    REASON_SOURCE_CHANGED,
    REASON_SOURCE_DIGEST,
    REASON_SOURCE_ID,
    DestinationState,
    RewriteProposal,
    RewriteReview,
    SourceVersion,
    propose_rewrite,
    review_proposal,
    verify_approval,
)

SENTINEL = "SYNTHETIC-REWRITE-SENTINEL"
SOURCE_BYTES = b"synthetic source version\n"
SOURCE_DIGEST = hashlib.sha256(SOURCE_BYTES).hexdigest()
OTHER_DIGEST = hashlib.sha256(b"other synthetic version\n").hexdigest()
CANDIDATE = f"# Generic consequence\n\n{SENTINEL} body.\n".encode()
CANDIDATE_DIGEST = hashlib.sha256(CANDIDATE).hexdigest()
BASE_BYTES = b"synthetic destination base\n"
BASE_STATE = DestinationState.present(
    hashlib.sha256(BASE_BYTES).hexdigest(), len(BASE_BYTES)
)
EMPTY_PRESENT_STATE = DestinationState.present(
    hashlib.sha256(b"").hexdigest(), 0
)


def source(digest: str = SOURCE_DIGEST) -> SourceVersion:
    return SourceVersion("source-1", digest)


def proposal(**overrides: object) -> RewriteProposal:
    fields: dict[str, object] = {
        "source_id": "source-1",
        "source_digest": SOURCE_DIGEST,
        "candidate": CANDIDATE,
        "knowledge_path": "knowledge",
        "destination": "knowledge/concepts/shared.md",
        "expected_destination_state": BASE_STATE,
    }
    fields.update(overrides)
    outcome = propose_rewrite(**fields)  # type: ignore[arg-type]
    assert outcome.ok and outcome.proposal is not None, outcome
    return outcome.proposal


def approved(proposal_value: RewriteProposal | None = None) -> RewriteReview:
    outcome = review_proposal(
        proposal_value or proposal(), approved=True
    )
    assert outcome.approved and outcome.review is not None, outcome
    return outcome.review


class ProposalValidationTests(unittest.TestCase):
    def test_exact_candidate_bytes_are_kept_and_only_reviewable_explicitly(
        self,
    ) -> None:
        data = b"  exact\r\n\xff bytes  "
        value = proposal(candidate=data)
        self.assertEqual(value.read_candidate(), data)
        self.assertEqual(
            value.candidate_digest, hashlib.sha256(data).hexdigest()
        )
        self.assertEqual(value.candidate_size, len(data))
        self.assertEqual(value.source, source())
        self.assertEqual(value.destination, "knowledge/concepts/shared.md")
        self.assertEqual(value.expected_destination_state, BASE_STATE)
        self.assertFalse(value.safety_verified)
        self.assertFalse(value.generic_rewrite_verified)

    def test_empty_candidate_bytes_are_exact(self) -> None:
        value = proposal(candidate=b"")
        self.assertEqual(value.read_candidate(), b"")
        self.assertEqual(value.candidate_size, 0)
        self.assertEqual(
            value.candidate_digest, hashlib.sha256(b"").hexdigest()
        )

    def test_source_identity_and_digest_are_required(self) -> None:
        for source_id in (
            "",
            "source/escape",
            "source id",
            "-leading",
            "a" * 129,
            42,
            None,
        ):
            with self.subTest(source_id=source_id):
                outcome = propose_rewrite(
                    source_id=source_id,  # type: ignore[arg-type]
                    source_digest=SOURCE_DIGEST,
                    candidate=CANDIDATE,
                    knowledge_path="knowledge",
                    destination="knowledge/concepts/shared.md",
                    expected_destination_state=BASE_STATE,
                )
                self.assertTrue(outcome.blocked)
                self.assertEqual(outcome.reason, REASON_SOURCE_ID)
                self.assertIsNone(outcome.proposal)
        for digest in ("0" * 63, SOURCE_DIGEST.upper(), "", None, 1):
            with self.subTest(digest=digest):
                outcome = propose_rewrite(
                    source_id="source-1",
                    source_digest=digest,  # type: ignore[arg-type]
                    candidate=CANDIDATE,
                    knowledge_path="knowledge",
                    destination="knowledge/concepts/shared.md",
                    expected_destination_state=BASE_STATE,
                )
                self.assertTrue(outcome.blocked)
                self.assertEqual(outcome.reason, REASON_SOURCE_DIGEST)

    def test_candidate_must_be_exact_bytes_and_bounded(self) -> None:
        for candidate in ("text", bytearray(b"bytes"), None, memoryview(b"x")):
            with self.subTest(candidate=type(candidate).__name__):
                outcome = propose_rewrite(
                    source_id="source-1",
                    source_digest=SOURCE_DIGEST,
                    candidate=candidate,  # type: ignore[arg-type]
                    knowledge_path="knowledge",
                    destination="knowledge/concepts/shared.md",
                    expected_destination_state=BASE_STATE,
                )
                self.assertTrue(outcome.blocked)
                self.assertEqual(outcome.reason, REASON_CANDIDATE)
        with patch.object(sensitivity_approval, "MAX_CANDIDATE_BYTES", 4):
            over = propose_rewrite(
                source_id="source-1",
                source_digest=SOURCE_DIGEST,
                candidate=b"12345",
                knowledge_path="knowledge",
                destination="knowledge/concepts/shared.md",
                expected_destination_state=BASE_STATE,
            )
            self.assertTrue(over.blocked)
            self.assertEqual(over.reason, REASON_CANDIDATE_SIZE)
            at_limit = propose_rewrite(
                source_id="source-1",
                source_digest=SOURCE_DIGEST,
                candidate=b"1234",
                knowledge_path="knowledge",
                destination="knowledge/concepts/shared.md",
                expected_destination_state=BASE_STATE,
            )
            self.assertTrue(at_limit.ok, at_limit)

    def test_destination_state_is_explicitly_absent_or_present(self) -> None:
        absent = DestinationState.absent()
        self.assertEqual(absent.presence, DESTINATION_ABSENT)
        self.assertIsNone(absent.digest)
        self.assertIsNone(absent.size)
        self.assertEqual(
            absent.manifest(),
            {"presence": DESTINATION_ABSENT, "digest": None, "size": None},
        )
        empty = EMPTY_PRESENT_STATE
        self.assertEqual(empty.presence, DESTINATION_PRESENT)
        self.assertEqual(empty.digest, hashlib.sha256(b"").hexdigest())
        self.assertEqual(empty.size, 0)
        self.assertEqual(
            empty.manifest(),
            {
                "presence": DESTINATION_PRESENT,
                "digest": hashlib.sha256(b"").hexdigest(),
                "size": 0,
            },
        )
        self.assertNotEqual(absent, empty)
        absent_proposal = proposal(expected_destination_state=absent)
        empty_proposal = proposal(expected_destination_state=empty)
        self.assertEqual(absent_proposal.expected_destination_state, absent)
        self.assertEqual(empty_proposal.expected_destination_state, empty)
        self.assertNotEqual(
            absent_proposal.manifest()["expected_destination_state"],
            empty_proposal.manifest()["expected_destination_state"],
        )

    def test_destination_and_expected_state_are_validated(self) -> None:
        for destination in ("", "a/b", "shelf name", "a" * 129, None, 3):
            with self.subTest(destination=destination):
                outcome = propose_rewrite(
                    source_id="source-1",
                    source_digest=SOURCE_DIGEST,
                    candidate=CANDIDATE,
                    knowledge_path="knowledge",
                    destination=destination,  # type: ignore[arg-type]
                    expected_destination_state=BASE_STATE,
                )
                self.assertTrue(outcome.blocked)
                self.assertEqual(outcome.reason, REASON_DESTINATION)
        for state in (
            "shelf base",
            DestinationState.present("bad-digest", 1),
            DestinationState.present(SOURCE_DIGEST, -1),
            DestinationState.present(SOURCE_DIGEST, True),  # type: ignore[arg-type]
            DestinationState.present(SOURCE_DIGEST, "1"),  # type: ignore[arg-type]
            DestinationState(DESTINATION_ABSENT, SOURCE_DIGEST, 0),
            DestinationState(DESTINATION_ABSENT, None, 0),
            DestinationState(DESTINATION_PRESENT),
            DestinationState(DESTINATION_PRESENT, SOURCE_DIGEST, None),
            DestinationState("unknown", None, None),
            None,
        ):
            with self.subTest(state=state):
                outcome = propose_rewrite(
                    source_id="source-1",
                    source_digest=SOURCE_DIGEST,
                    candidate=CANDIDATE,
                    knowledge_path="knowledge",
                    destination="knowledge/concepts/shared.md",
                    expected_destination_state=state,  # type: ignore[arg-type]
                )
                self.assertTrue(outcome.blocked)
                self.assertEqual(outcome.reason, REASON_DESTINATION_STATE)
        with patch.object(sensitivity_approval, "MAX_DESTINATION_BYTES", 4):
            over = propose_rewrite(
                source_id="source-1",
                source_digest=SOURCE_DIGEST,
                candidate=CANDIDATE,
                knowledge_path="knowledge",
                destination="knowledge/concepts/shared.md",
                expected_destination_state=DestinationState.present(
                    SOURCE_DIGEST, 5
                ),
            )
            self.assertTrue(over.blocked)
            self.assertEqual(over.reason, REASON_DESTINATION_STATE)

    def test_destination_binds_a_canonical_safe_knowledge_path(self) -> None:
        invalid = (
            "",
            "knowledge",
            "knowledge/",
            "knowledge/foo",
            "knowledge/foo.txt",
            "knowledge/foo.MD",
            "knowledge/.md",
            "other/foo.md",
            "../knowledge/foo.md",
            "/knowledge/foo.md",
            "knowledge/../knowledge/foo.md",
            "knowledge/./foo.md",
            "knowledge//foo.md",
            "knowledge/concepts/../../foo.md",
            "knowledge\\concepts\\foo.md",
            " knowledge/concepts/foo.md",
            "knowledge/concepts/foo.md ",
            "knowledge/ concepts/foo.md",
            "knowledge/concepts/foo.md/",
            "knowledge/inbox/foo.md",
            "knowledge/Inbox/foo.md",
            "knowledge/.projectbrain-private/foo.md",
            "knowledge/.hidden/foo.md",
            "knowledge/secrets/foo.md",
            "knowledge/secrets.json",
            "knowledge/concepts/credentials.md",
            "knowledge/index.md",
            "knowledge/SCHEMA.md",
            "knowledge/curation-log.md",
            "knowledge/INDEX.md",
            "knowledge/concepts/foo.md\x00",
            "knowledge/concepts/foo\x1b.md",
            "knowledge/concepts/foo\u202e.md",
            "knowledge/concepts/foo\ud800.md",
            None,
            42,
        )
        for destination in invalid:
            with self.subTest(destination=destination):
                outcome = propose_rewrite(
                    source_id="source-1",
                    source_digest=SOURCE_DIGEST,
                    candidate=CANDIDATE,
                    knowledge_path="knowledge",
                    destination=destination,  # type: ignore[arg-type]
                    expected_destination_state=BASE_STATE,
                )
                self.assertTrue(outcome.blocked)
                self.assertEqual(outcome.reason, REASON_DESTINATION)
        for knowledge_path in (
            "",
            "/knowledge",
            "../knowledge",
            "knowledge/",
            "knowledge//concepts",
            "knowledge/./concepts",
            ".projectbrain-private",
            "knowledge/inbox",
            "knowledge/assets",
            "knowledge/secrets",
            "knowledge\\concepts",
            "knowledge\x00",
            "knowledge\u202e",
            None,
            42,
        ):
            with self.subTest(knowledge_path=knowledge_path):
                outcome = propose_rewrite(
                    source_id="source-1",
                    source_digest=SOURCE_DIGEST,
                    candidate=CANDIDATE,
                    knowledge_path=knowledge_path,  # type: ignore[arg-type]
                    destination="knowledge/concepts/shared.md",
                    expected_destination_state=BASE_STATE,
                )
                self.assertTrue(outcome.blocked)
                self.assertEqual(outcome.reason, REASON_KNOWLEDGE_PATH)

    def test_exact_destination_and_knowledge_path_bytes_are_preserved(self) -> None:
        exact_knowledge = "docs/Knowledge"
        exact_destination = "docs/Knowledge/Concepts/Caf\u00e9 Name.md"
        outcome = propose_rewrite(
            source_id="source-1",
            source_digest=SOURCE_DIGEST,
            candidate=CANDIDATE,
            knowledge_path=exact_knowledge,
            destination=exact_destination,
            expected_destination_state=BASE_STATE,
        )
        self.assertTrue(outcome.ok, outcome)
        assert outcome.proposal is not None
        proposal_value = outcome.proposal
        self.assertEqual(proposal_value.knowledge_path, exact_knowledge)
        self.assertEqual(proposal_value.destination, exact_destination)
        review_outcome = review_proposal(proposal_value, approved=True)
        assert review_outcome.review is not None
        self.assertEqual(review_outcome.review.knowledge_path, exact_knowledge)
        self.assertEqual(review_outcome.review.destination, exact_destination)
        self.assertEqual(
            proposal_value.manifest()["knowledge_path"], exact_knowledge
        )
        self.assertEqual(
            review_outcome.review.manifest()["destination"], exact_destination
        )
        self.assertNotEqual(
            proposal_value.destination,
            proposal_value.destination.casefold(),
        )

    def test_source_length_uses_the_max_token_chars_constant(self) -> None:
        with patch.object(sensitivity_approval, "MAX_TOKEN_CHARS", 4):
            accepted = propose_rewrite(
                source_id="abcd",
                source_digest=SOURCE_DIGEST,
                candidate=CANDIDATE,
                knowledge_path="knowledge",
                destination="knowledge/concepts/shared.md",
                expected_destination_state=BASE_STATE,
            )
            self.assertTrue(accepted.ok, accepted)
            long_source = propose_rewrite(
                source_id="abcde",
                source_digest=SOURCE_DIGEST,
                candidate=CANDIDATE,
                knowledge_path="knowledge",
                destination="knowledge/concepts/shared.md",
                expected_destination_state=BASE_STATE,
            )
            self.assertEqual(long_source.reason, REASON_SOURCE_ID)

    def test_direct_construction_validates_with_fixed_reasons(self) -> None:
        with self.assertRaises(ValueError) as invalid:
            RewriteProposal(
                source=SourceVersion("source-1", SOURCE_DIGEST),
                knowledge_path="knowledge",
                destination="knowledge/concepts/shared.md",
                expected_destination_state=BASE_STATE,
                candidate=SENTINEL,  # type: ignore[arg-type]
            )
        self.assertEqual(str(invalid.exception), REASON_CANDIDATE)
        self.assertNotIn(SENTINEL, str(invalid.exception))

    def test_proposal_creation_never_approves_or_verifies_safety(self) -> None:
        for candidate in (
            b"plain consequence without any matched pattern",
            f"Jordan Smith received a poor performance review {SENTINEL}".encode(),
        ):
            with self.subTest(candidate=candidate[:20]):
                outcome = propose_rewrite(
                    source_id="source-1",
                    source_digest=SOURCE_DIGEST,
                    candidate=candidate,
                    knowledge_path="knowledge",
                    destination="knowledge/concepts/shared.md",
                    expected_destination_state=BASE_STATE,
                )
                self.assertEqual(outcome.status, "proposed")
                self.assertTrue(outcome.proposed)
                self.assertFalse(outcome.blocked)
                self.assertEqual(outcome.reason, "")
                self.assertFalse(outcome.safety_verified)
                self.assertFalse(outcome.generic_rewrite_verified)
                manifest = outcome.manifest()
                self.assertFalse(manifest["safety_verified"])
                self.assertFalse(manifest["generic_rewrite_verified"])
                self.assertNotIn("approved", manifest)

    def test_repeated_creation_is_deterministic(self) -> None:
        first = propose_rewrite(
            source_id="source-1",
            source_digest=SOURCE_DIGEST,
            candidate=CANDIDATE,
            knowledge_path="knowledge",
            destination="knowledge/concepts/shared.md",
            expected_destination_state=BASE_STATE,
        )
        second = propose_rewrite(
            source_id="source-1",
            source_digest=SOURCE_DIGEST,
            candidate=CANDIDATE,
            knowledge_path="knowledge",
            destination="knowledge/concepts/shared.md",
            expected_destination_state=BASE_STATE,
        )
        self.assertEqual(first, second)
        self.assertEqual(first.manifest(), second.manifest())


class ReviewTests(unittest.TestCase):
    def test_explicit_approval_records_and_binds_all_values(self) -> None:
        value = proposal()
        outcome = review_proposal(value, approved=True)
        self.assertEqual(outcome.status, "approved")
        self.assertTrue(outcome.approved)
        self.assertTrue(outcome.recorded)
        self.assertFalse(outcome.rejected)
        self.assertFalse(outcome.blocked)
        assert outcome.review is not None
        review = outcome.review
        self.assertIs(review.approved, True)
        self.assertEqual(review.source, value.source)
        self.assertEqual(review.destination, value.destination)
        self.assertEqual(
            review.expected_destination_state,
            value.expected_destination_state,
        )
        self.assertEqual(review.candidate_digest, value.candidate_digest)
        self.assertEqual(review.candidate_size, value.candidate_size)
        self.assertFalse(outcome.safety_verified)
        self.assertFalse(outcome.generic_rewrite_verified)

    def test_review_decision_is_required_and_must_be_boolean(self) -> None:
        with self.assertRaises(TypeError):
            review_proposal(proposal())  # type: ignore[call-arg]
        for decision in (1, 0, "yes", None):
            with self.subTest(decision=decision):
                outcome = review_proposal(
                    proposal(), approved=decision  # type: ignore[arg-type]
                )
                self.assertTrue(outcome.blocked)
                self.assertFalse(outcome.recorded)
                self.assertFalse(outcome.approved)
                self.assertEqual(outcome.reason, REASON_REVIEW_DECISION)
                self.assertIsNone(outcome.review)

    def test_rejection_is_recorded_but_never_authorizes(self) -> None:
        value = proposal()
        outcome = review_proposal(value, approved=False)
        self.assertEqual(outcome.status, "rejected")
        self.assertTrue(outcome.recorded)
        self.assertTrue(outcome.rejected)
        self.assertFalse(outcome.approved)
        assert outcome.review is not None
        self.assertIs(outcome.review.approved, False)
        result = verify_approval(
            outcome.review,
            value,
            current_source=source(),
            current_candidate=CANDIDATE,
            current_knowledge_path="knowledge",
            current_destination="knowledge/concepts/shared.md",
            current_destination_state=BASE_STATE,
        )
        self.assertTrue(result.blocked)
        self.assertEqual(result.reason, REASON_NOT_APPROVED)
        self.assertFalse(result.matched)
        self.assertFalse(result.safety_verified)

    def test_invalid_proposal_or_review_types_are_blocked(self) -> None:
        self.assertEqual(
            review_proposal({}, approved=True).reason, REASON_PROPOSAL_INVALID
        )
        result = verify_approval(
            {"approved": True},
            proposal(),
            current_source=source(),
            current_candidate=CANDIDATE,
            current_knowledge_path="knowledge",
            current_destination="knowledge/concepts/shared.md",
            current_destination_state=BASE_STATE,
        )
        self.assertTrue(result.blocked)
        self.assertEqual(result.reason, REASON_REVIEW_INVALID)


class VerificationTests(unittest.TestCase):
    def test_matching_approval_and_current_state_verify(self) -> None:
        value = proposal()
        review = approved(value)
        result = verify_approval(
            review,
            value,
            current_source=source(),
            current_candidate=CANDIDATE,
            current_knowledge_path="knowledge",
            current_destination="knowledge/concepts/shared.md",
            current_destination_state=BASE_STATE,
        )
        self.assertEqual(result.status, "matched")
        self.assertTrue(result.matched)
        self.assertTrue(result.ok)
        self.assertFalse(result.blocked)
        self.assertEqual(result.reason, "")
        self.assertFalse(result.safety_verified)
        self.assertFalse(result.generic_rewrite_verified)
        manifest = result.manifest()
        self.assertTrue(manifest["matched"])
        self.assertFalse(manifest["safety_verified"])
        self.assertFalse(manifest["generic_rewrite_verified"])

    def test_each_binding_requires_all_current_values(self) -> None:
        value = proposal()
        review = approved(value)
        with self.assertRaises(TypeError):
            verify_approval(review, value)  # type: ignore[call-arg]
        for name in (
            "current_source",
            "current_candidate",
            "current_knowledge_path",
            "current_destination",
            "current_destination_state",
        ):
            kwargs: dict[str, object] = {
                "current_source": source(),
                "current_candidate": CANDIDATE,
                "current_knowledge_path": "knowledge",
                "current_destination": "knowledge/concepts/shared.md",
                "current_destination_state": BASE_STATE,
            }
            kwargs.pop(name)
            with self.subTest(name=name), self.assertRaises(TypeError):
                verify_approval(review, value, **kwargs)  # type: ignore[arg-type]

    def test_tampered_review_bindings_are_refused(self) -> None:
        value = proposal()
        review = approved(value)
        candidates = (
            (dataclasses.replace(review, source=source(OTHER_DIGEST)),
             REASON_APPROVAL_SOURCE),
            (dataclasses.replace(
                review, source=SourceVersion("source-2", SOURCE_DIGEST)),
             REASON_APPROVAL_SOURCE),
            (dataclasses.replace(review, candidate_digest=OTHER_DIGEST),
             REASON_APPROVAL_CANDIDATE),
            (dataclasses.replace(review, candidate_size=review.candidate_size + 1),
             REASON_APPROVAL_CANDIDATE),
            (dataclasses.replace(
                review,
                knowledge_path="shelves",
                destination="shelves/concepts/shared.md",
            ), REASON_APPROVAL_KNOWLEDGE_PATH),
            (dataclasses.replace(review, destination="knowledge/concepts/other.md"),
             REASON_APPROVAL_DESTINATION),
            (dataclasses.replace(
                review,
                expected_destination_state=DestinationState.present(
                    OTHER_DIGEST, 4
                )),
             REASON_APPROVAL_DESTINATION_STATE),
            (dataclasses.replace(
                review, expected_destination_state=DestinationState.absent()),
             REASON_APPROVAL_DESTINATION_STATE),
            (dataclasses.replace(review, approved=False), REASON_NOT_APPROVED),
            (dataclasses.replace(review, approved="yes"), REASON_REVIEW_DECISION),
        )
        for tampered, reason in candidates:
            with self.subTest(reason=reason):
                result = verify_approval(
                    tampered,
                    value,
                    current_source=source(),
                    current_candidate=CANDIDATE,
                    current_knowledge_path="knowledge",
                    current_destination="knowledge/concepts/shared.md",
                    current_destination_state=BASE_STATE,
                )
                self.assertTrue(result.blocked)
                self.assertEqual(result.reason, reason)
                self.assertFalse(result.matched)

    def test_malformed_review_bindings_are_refused(self) -> None:
        value = proposal()
        review = approved(value)
        malformed = (
            dataclasses.replace(review, source=SourceVersion("source-1", "bad")),
            dataclasses.replace(review, knowledge_path="../escape"),
            dataclasses.replace(review, destination="../escape"),
            dataclasses.replace(
                review,
                expected_destination_state=DestinationState.present("bad", 1),
            ),
            dataclasses.replace(review, candidate_digest="bad"),
            dataclasses.replace(review, candidate_size=-1),
            dataclasses.replace(review, candidate_size=True),
        )
        for broken in malformed:
            with self.subTest(broken=broken):
                result = verify_approval(
                    broken,
                    value,
                    current_source=source(),
                    current_candidate=CANDIDATE,
                    current_knowledge_path="knowledge",
                    current_destination="knowledge/concepts/shared.md",
                    current_destination_state=BASE_STATE,
                )
                self.assertTrue(result.blocked)
                self.assertEqual(result.reason, REASON_REVIEW_INVALID)

    def test_changed_proposal_invalidates_an_old_approval(self) -> None:
        original = proposal()
        review = approved(original)
        changed_values = (
            (proposal(source_digest=OTHER_DIGEST), REASON_APPROVAL_SOURCE),
            (proposal(candidate=b"changed candidate"), REASON_APPROVAL_CANDIDATE),
            (
                proposal(
                    knowledge_path="shelves",
                    destination="shelves/concepts/shared.md",
                ),
                REASON_APPROVAL_KNOWLEDGE_PATH,
            ),
            (proposal(destination="knowledge/concepts/other.md"), REASON_APPROVAL_DESTINATION),
            (proposal(expected_destination_state=DestinationState.present(
                OTHER_DIGEST, 3)), REASON_APPROVAL_DESTINATION_STATE),
            (proposal(expected_destination_state=DestinationState.absent()),
             REASON_APPROVAL_DESTINATION_STATE),
        )
        for changed, reason in changed_values:
            with self.subTest(reason=reason):
                result = verify_approval(
                    review,
                    changed,
                    current_source=source(),
                    current_candidate=CANDIDATE,
                    current_knowledge_path="knowledge",
                    current_destination="knowledge/concepts/shared.md",
                    current_destination_state=BASE_STATE,
                )
                self.assertTrue(result.blocked)
                self.assertEqual(result.reason, reason)

    def test_stale_current_source_candidate_destination_or_state_is_refused(
        self,
    ) -> None:
        value = proposal()
        review = approved(value)
        cases = (
            (
                {"current_source": source(OTHER_DIGEST)},
                REASON_SOURCE_CHANGED,
            ),
            (
                {"current_candidate": b"changed candidate bytes"},
                REASON_CANDIDATE_CHANGED,
            ),
            (
                {"current_knowledge_path": "shelves"},
                REASON_KNOWLEDGE_PATH_CHANGED,
            ),
            (
                {"current_knowledge_path": "../escape"},
                REASON_CURRENT_KNOWLEDGE_PATH,
            ),
            (
                {"current_destination": "knowledge/concepts/other.md"},
                REASON_DESTINATION_CHANGED,
            ),
            (
                {
                    "current_destination_state": DestinationState.present(
                        OTHER_DIGEST, BASE_STATE.size
                    )
                },
                REASON_DESTINATION_STATE_CHANGED,
            ),
            (
                {
                    "current_destination_state": DestinationState.present(
                        BASE_STATE.digest, BASE_STATE.size + 1
                    )
                },
                REASON_DESTINATION_STATE_CHANGED,
            ),
            (
                {"current_destination_state": DestinationState.absent()},
                REASON_DESTINATION_STATE_CHANGED,
            ),
        )
        for overrides, reason in cases:
            with self.subTest(reason=reason):
                kwargs: dict[str, object] = {
                    "current_source": source(),
                    "current_candidate": CANDIDATE,
                    "current_knowledge_path": "knowledge",
                    "current_destination": "knowledge/concepts/shared.md",
                    "current_destination_state": BASE_STATE,
                }
                kwargs.update(overrides)
                result = verify_approval(
                    review, value, **kwargs  # type: ignore[arg-type]
                )
                self.assertTrue(result.blocked)
                self.assertEqual(result.reason, reason)

    def test_absent_approval_rejects_an_existing_empty_destination(self) -> None:
        value = proposal(expected_destination_state=DestinationState.absent())
        review = approved(value)
        matched = verify_approval(
            review,
            value,
            current_source=source(),
            current_candidate=CANDIDATE,
            current_knowledge_path="knowledge",
            current_destination="knowledge/concepts/shared.md",
            current_destination_state=DestinationState.absent(),
        )
        self.assertTrue(matched.matched)
        for existing in (
            EMPTY_PRESENT_STATE,
            DestinationState.present(BASE_STATE.digest, 0),
        ):
            with self.subTest(existing=existing):
                result = verify_approval(
                    review,
                    value,
                    current_source=source(),
                    current_candidate=CANDIDATE,
                    current_knowledge_path="knowledge",
                    current_destination="knowledge/concepts/shared.md",
                    current_destination_state=existing,
                )
                self.assertTrue(result.blocked)
                self.assertEqual(
                    result.reason, REASON_DESTINATION_STATE_CHANGED
                )

    def test_present_empty_approval_requires_the_present_empty_state(self) -> None:
        value = proposal(expected_destination_state=EMPTY_PRESENT_STATE)
        review = approved(value)
        matched = verify_approval(
            review,
            value,
            current_source=source(),
            current_candidate=CANDIDATE,
            current_knowledge_path="knowledge",
            current_destination="knowledge/concepts/shared.md",
            current_destination_state=EMPTY_PRESENT_STATE,
        )
        self.assertTrue(matched.matched)
        blocked = verify_approval(
            review,
            value,
            current_source=source(),
            current_candidate=CANDIDATE,
            current_knowledge_path="knowledge",
            current_destination="knowledge/concepts/shared.md",
            current_destination_state=DestinationState.absent(),
        )
        self.assertTrue(blocked.blocked)
        self.assertEqual(blocked.reason, REASON_DESTINATION_STATE_CHANGED)

    def test_review_is_reusable_and_reverted_destination_matches_again(
        self,
    ) -> None:
        value = proposal()
        review = approved(value)
        snapshot = dataclasses.replace(review)
        kwargs: dict[str, object] = {
            "current_source": source(),
            "current_candidate": CANDIDATE,
            "current_knowledge_path": "knowledge",
            "current_destination": "knowledge/concepts/shared.md",
            "current_destination_state": BASE_STATE,
        }
        first = verify_approval(review, value, **kwargs)  # type: ignore[arg-type]
        second = verify_approval(review, value, **kwargs)  # type: ignore[arg-type]
        self.assertTrue(first.matched)
        self.assertEqual(first, second)
        self.assertEqual(review, snapshot)

        changed_destination = {
            **kwargs, "current_destination": "knowledge/concepts/other.md"
        }
        self.assertEqual(
            verify_approval(
                review, value, **changed_destination  # type: ignore[arg-type]
            ).reason,
            REASON_DESTINATION_CHANGED,
        )
        self.assertTrue(
            verify_approval(review, value, **kwargs).matched  # type: ignore[arg-type]
        )

        changed_state = {
            **kwargs, "current_destination_state": EMPTY_PRESENT_STATE
        }
        self.assertEqual(
            verify_approval(
                review, value, **changed_state  # type: ignore[arg-type]
            ).reason,
            REASON_DESTINATION_STATE_CHANGED,
        )
        reverted = verify_approval(review, value, **kwargs)  # type: ignore[arg-type]
        self.assertTrue(reverted.matched)
        self.assertEqual(reverted, first)
        self.assertEqual(review, snapshot)

    def test_invalid_current_values_are_refused_without_leaking(self) -> None:
        value = proposal()
        review = approved(value)
        cases = (
            ({"current_source": "not-a-source"}, REASON_CURRENT_SOURCE),
            (
                {"current_source": SourceVersion("source-1", "bad")},
                REASON_CURRENT_SOURCE,
            ),
            ({"current_candidate": "text"}, REASON_CURRENT_CANDIDATE),
            (
                {"current_candidate": bytearray(CANDIDATE)},
                REASON_CURRENT_CANDIDATE,
            ),
            (
                {"current_knowledge_path": f"../{SENTINEL}"},
                REASON_CURRENT_KNOWLEDGE_PATH,
            ),
            ({"current_destination": f"{SENTINEL}/bad"},
             REASON_CURRENT_DESTINATION),
            (
                {
                    "current_destination_state": DestinationState.present(
                        SOURCE_DIGEST, -1
                    )
                },
                REASON_CURRENT_DESTINATION_STATE,
            ),
            (
                {"current_destination_state": SENTINEL},
                REASON_CURRENT_DESTINATION_STATE,
            ),
        )
        for overrides, reason in cases:
            with self.subTest(reason=reason):
                kwargs: dict[str, object] = {
                    "current_source": source(),
                    "current_candidate": CANDIDATE,
                    "current_knowledge_path": "knowledge",
                    "current_destination": "knowledge/concepts/shared.md",
                    "current_destination_state": BASE_STATE,
                }
                kwargs.update(overrides)
                result = verify_approval(
                    review, value, **kwargs  # type: ignore[arg-type]
                )
                self.assertTrue(result.blocked)
                self.assertEqual(result.reason, reason)
                self.assertNotIn(SENTINEL, repr(result))
                self.assertNotIn(SENTINEL, result.reason)

    def test_tampered_proposal_fields_are_detected(self) -> None:
        value = proposal()
        review = approved(value)
        object.__setattr__(value, "candidate", b"tampered candidate bytes")
        result = verify_approval(
            review,
            value,
            current_source=source(),
            current_candidate=CANDIDATE,
            current_knowledge_path="knowledge",
            current_destination="knowledge/concepts/shared.md",
            current_destination_state=BASE_STATE,
        )
        self.assertTrue(result.blocked)
        self.assertEqual(result.reason, REASON_PROPOSAL_TAMPERED)

        restored = proposal()
        review = approved(restored)
        object.__setattr__(restored, "candidate_size", 1)
        result = verify_approval(
            review,
            restored,
            current_source=source(),
            current_candidate=CANDIDATE,
            current_knowledge_path="knowledge",
            current_destination="knowledge/concepts/shared.md",
            current_destination_state=BASE_STATE,
        )
        self.assertTrue(result.blocked)
        self.assertEqual(result.reason, REASON_PROPOSAL_TAMPERED)
        self.assertEqual(
            review_proposal(restored, approved=True).reason,
            REASON_PROPOSAL_TAMPERED,
        )


class ContentFreeRecordTests(unittest.TestCase):
    def assert_free(self, value: object) -> None:
        rendered = repr(value)
        self.assertNotIn(SENTINEL, rendered)
        manifest = getattr(value, "manifest", None)
        if callable(manifest):
            self.assertNotIn(
                SENTINEL, json.dumps(manifest(), sort_keys=True)
            )

    def test_records_and_errors_never_include_candidate_content(self) -> None:
        outcome = propose_rewrite(
            source_id="source-1",
            source_digest=SOURCE_DIGEST,
            candidate=CANDIDATE,
            knowledge_path="knowledge",
            destination="knowledge/concepts/shared.md",
            expected_destination_state=BASE_STATE,
        )
        self.assert_free(outcome)
        assert outcome.proposal is not None
        self.assert_free(outcome.proposal)
        review_outcome = review_proposal(outcome.proposal, approved=True)
        self.assert_free(review_outcome)
        assert review_outcome.review is not None
        self.assert_free(review_outcome.review)
        verification = verify_approval(
            review_outcome.review,
            outcome.proposal,
            current_source=source(),
            current_candidate=CANDIDATE,
            current_knowledge_path="knowledge",
            current_destination="knowledge/concepts/shared.md",
            current_destination_state=BASE_STATE,
        )
        self.assert_free(verification)
        blocked = propose_rewrite(
            source_id="source-1",
            source_digest=SOURCE_DIGEST,
            candidate=SENTINEL,  # type: ignore[arg-type]
            knowledge_path="knowledge",
            destination="knowledge/concepts/shared.md",
            expected_destination_state=BASE_STATE,
        )
        self.assert_free(blocked)
        self.assertEqual(blocked.reason, REASON_CANDIDATE)

    def test_blocked_outcomes_never_echo_invalid_identifiers(self) -> None:
        blocked = propose_rewrite(
            source_id=f"{SENTINEL} invalid",
            source_digest=SOURCE_DIGEST,
            candidate=CANDIDATE,
            knowledge_path="knowledge",
            destination="knowledge/concepts/shared.md",
            expected_destination_state=BASE_STATE,
        )
        self.assertTrue(blocked.blocked)
        self.assertNotIn(SENTINEL, repr(blocked))
        self.assertNotIn(SENTINEL, json.dumps(blocked.manifest(), sort_keys=True))

    def test_rejected_review_records_an_explicit_false_decision(self) -> None:
        value = proposal()
        self.assertFalse(hasattr(value, "approved"))
        outcome = review_proposal(value, approved=False)
        self.assertTrue(outcome.rejected)
        self.assertFalse(outcome.manifest()["approved"])
        self.assertIs(outcome.manifest()["review"]["approved"], False)


class IsolationTests(unittest.TestCase):
    def test_module_imports_no_host_or_sensitivity_interface(self) -> None:
        source_text = Path(
            sensitivity_approval.__file__
        ).read_text(encoding="utf-8")
        tree = ast.parse(source_text)
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(
                    alias.name.split(".")[0] for alias in node.names
                )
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
            "logging",
            "sensitivity",
            "sensitivity_lint",
            "projectbrain",
        }
        self.assertEqual(imported & forbidden, set())

    def test_module_calls_no_host_interface_or_content_scanner(self) -> None:
        source_text = Path(
            sensitivity_approval.__file__
        ).read_text(encoding="utf-8")
        tree = ast.parse(source_text)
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
            "popen",
            "run",
            "urlopen",
            "connect",
            "assess_text",
            "assess_fields",
            "validate",
            "log",
        }
        self.assertEqual(called & forbidden, set())


if __name__ == "__main__":
    unittest.main()

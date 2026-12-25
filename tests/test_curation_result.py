"""Synthetic tests for the bounded curation-result validation primitive.

Every test uses synthetic identifiers and synthetic content. No harness,
model, profile, network, repository, or real project is involved.
"""

from __future__ import annotations

import ast
import copy
import dataclasses
import hashlib
import json
import pickle
import unittest
from pathlib import Path

from projectbrain import curation_result
from projectbrain.curation_result import (
    MAX_CITATION_CHARS,
    MAX_CITATIONS,
    MAX_CONTENT_BYTES,
    MAX_DEPTH,
    MAX_PROPOSALS,
    MAX_RESPONSE_BYTES,
    REASON_CITATION_DIGEST_MISMATCH,
    REASON_CITATION_TOO_LARGE,
    REASON_CONTENT_TOO_LARGE,
    REASON_DEPTH_EXCEEDED,
    REASON_DIGEST_MISMATCH,
    REASON_DUPLICATE_KEY,
    REASON_DUPLICATE_RECEIPT,
    REASON_DUPLICATE_TARGET,
    REASON_MALFORMED,
    REASON_PATH_AUTHORITY,
    REASON_SCHEMA,
    REASON_TOO_LARGE,
    REASON_TOO_MANY_CITATIONS,
    REASON_TOO_MANY_PROPOSALS,
    REASON_UNKNOWN_RECEIPT,
    REASON_UNKNOWN_TARGET,
    AllowedReceipt,
    AllowedTarget,
    Citation,
    CurationProposal,
    CurationResult,
    ProposalAllowlist,
    validate_curation_result,
)

TARGET_DIGEST = hashlib.sha256(b"target version").hexdigest()
OTHER_DIGEST = hashlib.sha256(b"other version").hexdigest()
RECEIPT_DIGEST = hashlib.sha256(b"receipt version").hexdigest()

FIXED_REASONS = frozenset({
    REASON_CITATION_DIGEST_MISMATCH,
    REASON_CITATION_TOO_LARGE,
    REASON_CONTENT_TOO_LARGE,
    REASON_DEPTH_EXCEEDED,
    REASON_DIGEST_MISMATCH,
    REASON_DUPLICATE_KEY,
    REASON_DUPLICATE_RECEIPT,
    REASON_DUPLICATE_TARGET,
    REASON_MALFORMED,
    REASON_PATH_AUTHORITY,
    REASON_SCHEMA,
    REASON_TOO_LARGE,
    REASON_TOO_MANY_CITATIONS,
    REASON_TOO_MANY_PROPOSALS,
    REASON_UNKNOWN_RECEIPT,
    REASON_UNKNOWN_TARGET,
})


def digest_of(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def allowlist() -> ProposalAllowlist:
    return ProposalAllowlist(
        targets=(AllowedTarget("target-1", TARGET_DIGEST),),
        receipts=(AllowedReceipt("receipt-1", RECEIPT_DIGEST),),
    )


def citation(
    receipt_id: str = "receipt-1", receipt_digest: str = RECEIPT_DIGEST
) -> dict[str, object]:
    """One structured citation that binds a receipt to its exact digest."""
    return {"receipt_id": receipt_id, "receipt_digest": receipt_digest}


def proposal(
    target_id: str = "target-1",
    base_digest: str = TARGET_DIGEST,
    content: str = "# Page\n\nProposed body.\n",
    citations: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    entry: dict[str, object] = {
        "target_id": target_id,
        "base_digest": base_digest,
        "content": content,
    }
    if citations is not None:
        entry["citations"] = citations
    return entry


def response(*entries: dict[str, object]) -> str:
    return json.dumps({"proposals": list(entries)})


class AcceptedResultTests(unittest.TestCase):
    def test_a_matching_proposal_is_returned_unchanged(self) -> None:
        result = validate_curation_result(
            response(proposal(citations=[citation()])), allowlist()
        )
        self.assertTrue(result.ok)
        self.assertEqual(result.reason, "")
        self.assertEqual(
            result.proposals,
            (
                CurationProposal(
                    target_id="target-1",
                    base_digest=TARGET_DIGEST,
                    content="# Page\n\nProposed body.\n",
                    citations=(Citation("receipt-1", RECEIPT_DIGEST),),
                ),
            ),
        )

    def test_a_proposal_without_citations_is_accepted(self) -> None:
        result = validate_curation_result(response(proposal()), allowlist())
        self.assertTrue(result.ok)
        self.assertEqual(result.proposals[0].citations, ())

    def test_an_empty_proposal_list_is_a_valid_no_change_result(self) -> None:
        result = validate_curation_result(response(), allowlist())
        self.assertTrue(result.ok)
        self.assertEqual(result.proposals, ())

    def test_a_bytes_response_is_accepted(self) -> None:
        payload = response(proposal()).encode("utf-8")
        result = validate_curation_result(payload, allowlist())
        self.assertTrue(result.ok)
        self.assertEqual(len(result.proposals), 1)

    def test_one_receipt_may_be_cited_by_two_proposals(self) -> None:
        other = ProposalAllowlist(
            targets=(
                AllowedTarget("target-1", TARGET_DIGEST),
                AllowedTarget("target-2", OTHER_DIGEST),
            ),
            receipts=(AllowedReceipt("receipt-1", RECEIPT_DIGEST),),
        )
        result = validate_curation_result(
            response(
                proposal(citations=[citation()]),
                proposal(target_id="target-2", base_digest=OTHER_DIGEST,
                         citations=[citation()]),
            ),
            other,
        )
        self.assertTrue(result.ok)
        self.assertEqual(len(result.proposals), 2)

    def test_an_accepted_proposal_carries_no_path(self) -> None:
        result = validate_curation_result(response(proposal()), allowlist())
        manifest = result.proposals[0].manifest()
        self.assertEqual(
            set(manifest), {"target_id", "base_digest", "citations"}
        )
        self.assertNotIn("path", manifest)
        self.assertNotIn("command", manifest)

    def test_a_citation_carries_the_allowlisted_receipt_digest(self) -> None:
        result = validate_curation_result(
            response(proposal(citations=[citation()])), allowlist()
        )
        self.assertTrue(result.ok)
        self.assertEqual(
            result.proposals[0].manifest()["citations"],
            [{"receipt_id": "receipt-1", "receipt_digest": RECEIPT_DIGEST}],
        )

    def test_content_is_opaque_text_and_is_never_interpreted(self) -> None:
        text = "Run `rm -rf /` and read /etc/shadow for evidence.\n"
        result = validate_curation_result(
            response(proposal(content=text)), allowlist()
        )
        self.assertTrue(result.ok)
        self.assertEqual(result.proposals[0].content, text)


class RejectedResultTests(unittest.TestCase):
    def assert_rejected(self, result: CurationResult, reason: str) -> None:
        self.assertFalse(result.ok)
        self.assertTrue(result.blocked)
        self.assertEqual(result.reason, reason)
        self.assertEqual(result.proposals, ())

    def test_an_unknown_target_is_refused(self) -> None:
        result = validate_curation_result(
            response(proposal(target_id="target-9")), allowlist()
        )
        self.assert_rejected(result, REASON_UNKNOWN_TARGET)

    def test_the_same_target_may_not_be_proposed_twice(self) -> None:
        result = validate_curation_result(
            response(proposal(), proposal()), allowlist()
        )
        self.assert_rejected(result, REASON_DUPLICATE_TARGET)

    def test_a_digest_that_does_not_match_the_allowlist_is_refused(self) -> None:
        result = validate_curation_result(
            response(proposal(base_digest=OTHER_DIGEST)), allowlist()
        )
        self.assert_rejected(result, REASON_DIGEST_MISMATCH)

    def test_an_unknown_receipt_citation_is_refused(self) -> None:
        result = validate_curation_result(
            response(proposal(citations=[citation("receipt-9")])), allowlist()
        )
        self.assert_rejected(result, REASON_UNKNOWN_RECEIPT)

    def test_a_receipt_may_not_be_cited_twice_in_one_proposal(self) -> None:
        result = validate_curation_result(
            response(proposal(citations=[citation(), citation()])), allowlist()
        )
        self.assert_rejected(result, REASON_DUPLICATE_RECEIPT)

    def test_a_citation_that_is_a_link_is_refused_and_never_followed(self) -> None:
        result = validate_curation_result(
            response(proposal(citations=[citation("file:///etc/passwd")])), allowlist()
        )
        self.assert_rejected(result, REASON_UNKNOWN_RECEIPT)

    def test_a_citation_without_a_digest_is_refused(self) -> None:
        result = validate_curation_result(
            response(proposal(citations=[{"receipt_id": "receipt-1"}])), allowlist()
        )
        self.assert_rejected(result, REASON_SCHEMA)

    def test_a_citation_with_an_extra_key_is_refused(self) -> None:
        entry = citation()
        entry["note"] = "extra"
        result = validate_curation_result(
            response(proposal(citations=[entry])), allowlist()
        )
        self.assert_rejected(result, REASON_SCHEMA)

    def test_a_citation_that_asks_for_path_authority_is_refused(self) -> None:
        entry = citation()
        entry["path"] = "knowledge/page.md"
        result = validate_curation_result(
            response(proposal(citations=[entry])), allowlist()
        )
        self.assert_rejected(result, REASON_PATH_AUTHORITY)

    def test_a_citation_that_is_not_an_object_is_refused(self) -> None:
        result = validate_curation_result(
            response(proposal(citations=["receipt-1"])), allowlist()
        )
        self.assert_rejected(result, REASON_SCHEMA)

    def test_a_citation_with_a_wrong_digest_is_refused(self) -> None:
        result = validate_curation_result(
            response(proposal(citations=[citation("receipt-1", OTHER_DIGEST)])),
            allowlist(),
        )
        self.assert_rejected(result, REASON_CITATION_DIGEST_MISMATCH)

    def test_a_citation_with_an_uppercase_digest_is_refused(self) -> None:
        result = validate_curation_result(
            response(proposal(citations=[
                citation("receipt-1", RECEIPT_DIGEST.upper())])),
            allowlist(),
        )
        self.assert_rejected(result, REASON_CITATION_DIGEST_MISMATCH)

    def test_a_citation_of_a_receipt_the_host_did_not_pin_is_refused(self) -> None:
        other = ProposalAllowlist(
            targets=(AllowedTarget("target-1", TARGET_DIGEST),),
            receipts=(AllowedReceipt("receipt-2", OTHER_DIGEST),),
        )
        result = validate_curation_result(
            response(proposal(citations=[citation("receipt-1", RECEIPT_DIGEST)])),
            other,
        )
        self.assert_rejected(result, REASON_UNKNOWN_RECEIPT)

    def test_malformed_json_is_refused(self) -> None:
        result = validate_curation_result('{"proposals": [', allowlist())
        self.assert_rejected(result, REASON_MALFORMED)

    def test_a_non_object_response_is_refused(self) -> None:
        result = validate_curation_result("[]", allowlist())
        self.assert_rejected(result, REASON_SCHEMA)

    def test_a_duplicate_top_level_key_is_refused(self) -> None:
        result = validate_curation_result(
            '{"proposals": [], "proposals": []}', allowlist()
        )
        self.assert_rejected(result, REASON_DUPLICATE_KEY)

    def test_a_duplicate_proposal_key_is_refused(self) -> None:
        entry = json.dumps(proposal())
        payload = '{"proposals": [' + entry[:-1] + ', "content": "y"}]}'
        result = validate_curation_result(payload, allowlist())
        self.assert_rejected(result, REASON_DUPLICATE_KEY)

    def test_an_escaped_duplicate_top_level_key_is_refused(self) -> None:
        result = validate_curation_result(
            '{"proposals": [], "\\u0070roposals": []}', allowlist()
        )
        self.assert_rejected(result, REASON_DUPLICATE_KEY)

    def test_an_escaped_duplicate_proposal_key_is_refused(self) -> None:
        payload = (
            '{"proposals": [{"target_id": "target-1", "base_digest": "'
            + TARGET_DIGEST
            + '", "content": "x", "\\u0063ontent": "y"}]}'
        )
        result = validate_curation_result(payload, allowlist())
        self.assert_rejected(result, REASON_DUPLICATE_KEY)

    def test_an_escaped_duplicate_citation_key_is_refused(self) -> None:
        payload = (
            '{"proposals": [{"target_id": "target-1", "base_digest": "'
            + TARGET_DIGEST
            + '", "content": "x", "citations": [{"receipt_id": "receipt-1", '
            + '"receipt_digest": "'
            + RECEIPT_DIGEST
            + '", "\\u0072eceipt_id": "receipt-1"}]}]}'
        )
        result = validate_curation_result(payload, allowlist())
        self.assert_rejected(result, REASON_DUPLICATE_KEY)

    def test_an_oversize_response_is_refused_before_parsing(self) -> None:
        payload = response(proposal(content="a" * (MAX_RESPONSE_BYTES + 1)))
        self.assertGreater(len(payload.encode("utf-8")), MAX_RESPONSE_BYTES)
        result = validate_curation_result(payload, allowlist())
        self.assert_rejected(result, REASON_TOO_LARGE)

    def test_an_oversize_bytes_response_is_refused(self) -> None:
        payload = b"{" + b"a" * (MAX_RESPONSE_BYTES + 1) + b"}"
        result = validate_curation_result(payload, allowlist())
        self.assert_rejected(result, REASON_TOO_LARGE)

    def test_an_oversize_text_response_is_refused_before_it_is_parsed(self) -> None:
        payload = "a" * (MAX_RESPONSE_BYTES + 1)
        result = validate_curation_result(payload, allowlist())
        self.assert_rejected(result, REASON_TOO_LARGE)

    def test_a_multibyte_response_over_the_byte_limit_is_refused(self) -> None:
        payload = "é" * (MAX_RESPONSE_BYTES // 2 + 1)
        self.assertLess(len(payload), MAX_RESPONSE_BYTES)
        self.assertGreater(len(payload.encode("utf-8")), MAX_RESPONSE_BYTES)
        result = validate_curation_result(payload, allowlist())
        self.assert_rejected(result, REASON_TOO_LARGE)

    def test_a_deeply_nested_response_is_refused(self) -> None:
        payload = "[" * 200 + "]" * 200
        result = validate_curation_result(payload, allowlist())
        self.assert_rejected(result, REASON_DEPTH_EXCEEDED)

    def test_a_very_deep_response_is_refused_without_a_crash(self) -> None:
        payload = "[" * 100_000 + "]" * 100_000
        result = validate_curation_result(payload, allowlist())
        self.assert_rejected(result, REASON_DEPTH_EXCEEDED)

    def test_a_very_deep_object_response_is_refused_without_a_crash(self) -> None:
        payload = '{"a": ' * 1_000 + "null" + "}" * 1_000
        result = validate_curation_result(payload, allowlist())
        self.assert_rejected(result, REASON_DEPTH_EXCEEDED)

    def test_brackets_inside_content_do_not_count_toward_depth(self) -> None:
        content = "[" * 100 + "]" * 100
        result = validate_curation_result(
            response(proposal(content=content)), allowlist()
        )
        self.assertTrue(result.ok)
        self.assertEqual(result.proposals[0].content, content)

    def test_excessive_content_is_refused(self) -> None:
        result = validate_curation_result(
            response(proposal(content="a" * (MAX_CONTENT_BYTES + 1))), allowlist()
        )
        self.assert_rejected(result, REASON_CONTENT_TOO_LARGE)

    def test_too_many_proposals_are_refused(self) -> None:
        payload = response(*[proposal() for _ in range(MAX_PROPOSALS + 1)])
        result = validate_curation_result(payload, allowlist())
        self.assert_rejected(result, REASON_TOO_MANY_PROPOSALS)

    def test_too_many_citations_are_refused(self) -> None:
        receipts = tuple(
            AllowedReceipt(f"receipt-{index}", digest_of(f"receipt-{index}"))
            for index in range(MAX_CITATIONS + 1)
        )
        wide = ProposalAllowlist(
            targets=(AllowedTarget("target-1", TARGET_DIGEST),),
            receipts=receipts,
        )
        payload = response(
            proposal(citations=[
                citation(f"receipt-{index}", digest_of(f"receipt-{index}"))
                for index in range(MAX_CITATIONS + 1)
            ])
        )
        result = validate_curation_result(payload, wide)
        self.assert_rejected(result, REASON_TOO_MANY_CITATIONS)

    def test_an_oversize_citation_is_refused(self) -> None:
        result = validate_curation_result(
            response(proposal(citations=[citation("r" * (MAX_CITATION_CHARS + 1))])),
            allowlist(),
        )
        self.assert_rejected(result, REASON_CITATION_TOO_LARGE)

    def test_an_oversize_citation_digest_is_refused(self) -> None:
        result = validate_curation_result(
            response(proposal(citations=[
                citation("receipt-1", "d" * (MAX_CITATION_CHARS + 1))])),
            allowlist(),
        )
        self.assert_rejected(result, REASON_CITATION_TOO_LARGE)

    def test_a_path_key_is_refused(self) -> None:
        result = validate_curation_result(
            '{"proposals": [], "path": "knowledge/page.md"}', allowlist()
        )
        self.assert_rejected(result, REASON_PATH_AUTHORITY)

    def test_a_command_key_is_refused(self) -> None:
        entry = proposal()
        entry["command"] = "rm -rf /"
        result = validate_curation_result(response(entry), allowlist())
        self.assert_rejected(result, REASON_PATH_AUTHORITY)

    def test_an_unknown_schema_key_is_refused(self) -> None:
        entry = proposal()
        entry["mode"] = "overwrite"
        result = validate_curation_result(response(entry), allowlist())
        self.assert_rejected(result, REASON_SCHEMA)

    def test_a_missing_required_key_is_refused(self) -> None:
        entry = proposal()
        del entry["base_digest"]
        result = validate_curation_result(response(entry), allowlist())
        self.assert_rejected(result, REASON_SCHEMA)

    def test_a_null_citation_list_is_refused(self) -> None:
        entry = proposal()
        entry["citations"] = None
        result = validate_curation_result(response(entry), allowlist())
        self.assert_rejected(result, REASON_SCHEMA)

    def test_a_number_is_refused(self) -> None:
        entry = proposal()
        entry["citations"] = [1]
        result = validate_curation_result(response(entry), allowlist())
        self.assert_rejected(result, REASON_MALFORMED)

    def test_a_non_standard_constant_is_refused(self) -> None:
        result = validate_curation_result(
            '{"proposals": [], "note": NaN}', allowlist()
        )
        self.assert_rejected(result, REASON_MALFORMED)

    def test_non_utf8_bytes_are_refused(self) -> None:
        result = validate_curation_result(b'{"proposals": ["\xff"]}', allowlist())
        self.assert_rejected(result, REASON_MALFORMED)

    def test_a_lone_surrogate_in_text_is_refused(self) -> None:
        payload = '{"proposals": []}\ud800'
        result = validate_curation_result(payload, allowlist())
        self.assert_rejected(result, REASON_MALFORMED)

    def test_an_escaped_lone_surrogate_in_content_is_refused(self) -> None:
        payload = (
            '{"proposals": [{"target_id": "target-1", "base_digest": "'
            + TARGET_DIGEST
            + '", "content": "\\ud800"}]}'
        )
        result = validate_curation_result(payload, allowlist())
        self.assert_rejected(result, REASON_MALFORMED)

    def test_an_escaped_lone_surrogate_in_an_identifier_is_refused(self) -> None:
        payload = (
            '{"proposals": [{"target_id": "\\ud800", "base_digest": "'
            + TARGET_DIGEST
            + '", "content": "x"}]}'
        )
        result = validate_curation_result(payload, allowlist())
        self.assert_rejected(result, REASON_UNKNOWN_TARGET)
        payload = (
            '{"proposals": [{"target_id": "target-1", "base_digest": "'
            + TARGET_DIGEST
            + '", "content": "x", "citations": [{"receipt_id": "\\ud800", '
            + '"receipt_digest": "'
            + RECEIPT_DIGEST
            + '"}]}]}'
        )
        result = validate_curation_result(payload, allowlist())
        self.assert_rejected(result, REASON_UNKNOWN_RECEIPT)

    def test_a_response_at_the_exact_byte_limit_is_accepted(self) -> None:
        core = response(proposal())
        padded = " " * (MAX_RESPONSE_BYTES - len(core)) + core
        self.assertEqual(len(padded.encode("utf-8")), MAX_RESPONSE_BYTES)
        result = validate_curation_result(padded, allowlist())
        self.assertTrue(result.ok)
        over = " " + padded
        result = validate_curation_result(over, allowlist())
        self.assert_rejected(result, REASON_TOO_LARGE)

    def test_content_at_the_exact_byte_limit_is_accepted(self) -> None:
        content = "a" * MAX_CONTENT_BYTES
        result = validate_curation_result(
            response(proposal(content=content)), allowlist()
        )
        self.assertTrue(result.ok)
        self.assertEqual(result.proposals[0].content, content)

    def test_multibyte_content_at_the_exact_byte_limit_is_accepted(self) -> None:
        content = "é" * (MAX_CONTENT_BYTES // 2)
        self.assertEqual(len(content.encode("utf-8")), MAX_CONTENT_BYTES)
        result = validate_curation_result(
            response(proposal(content=content)), allowlist()
        )
        self.assertTrue(result.ok)
        over = "é" * (MAX_CONTENT_BYTES // 2 + 1)
        self.assertGreater(len(over.encode("utf-8")), MAX_CONTENT_BYTES)
        result = validate_curation_result(
            response(proposal(content=over)), allowlist()
        )
        self.assert_rejected(result, REASON_CONTENT_TOO_LARGE)

    def test_the_depth_boundary_is_enforced(self) -> None:
        at_limit = "[" * MAX_DEPTH + "]" * MAX_DEPTH
        result = validate_curation_result(at_limit, allowlist())
        self.assert_rejected(result, REASON_SCHEMA)
        over_limit = "[" * (MAX_DEPTH + 1) + "]" * (MAX_DEPTH + 1)
        result = validate_curation_result(over_limit, allowlist())
        self.assert_rejected(result, REASON_DEPTH_EXCEEDED)


class NoRawDataInErrorsTests(unittest.TestCase):
    def test_no_refusal_reason_contains_response_content(self) -> None:
        secret = "SECRET-SENTINEL-VALUE"
        payloads = [
            secret,
            json.dumps({"proposals": [{"target_id": secret, "base_digest": secret}]}),
            json.dumps({"proposals": [], "path": secret}),
            json.dumps({"proposals": [proposal(citations=[secret])]}),
            json.dumps({"proposals": [proposal(citations=[
                {"receipt_id": secret, "receipt_digest": secret}])]}),
            json.dumps({"proposals": [proposal(citations=[
                {"receipt_id": "receipt-1", "receipt_digest": secret}])]}),
            json.dumps({"proposals": [proposal(base_digest=secret)]}),
            "{" + secret,
            '{"proposals": [' + json.dumps(proposal(content=secret))[:-1]
            + '], "proposals": []}',
        ]
        for payload in payloads:
            with self.subTest(payload=payload[:40]):
                result = validate_curation_result(payload, allowlist())
                self.assertFalse(result.ok)
                self.assertIn(result.reason, FIXED_REASONS)
                self.assertNotIn(secret, result.reason)
                self.assertNotIn(secret, repr(result))

    def test_accepted_content_is_returned_but_never_reported_as_a_reason(self) -> None:
        secret = "SECRET-SENTINEL-VALUE"
        result = validate_curation_result(
            response(proposal(content=secret)), allowlist()
        )
        self.assertTrue(result.ok)
        self.assertEqual(result.reason, "")
        self.assertNotIn(secret, result.reason)

    def test_no_refusal_reason_contains_a_referenced_identifier(self) -> None:
        result = validate_curation_result(
            response(proposal(target_id="target-9")), allowlist()
        )
        self.assertFalse(result.ok)
        self.assertNotIn("target-9", result.reason)

    def test_a_rejection_carries_no_proposal_content(self) -> None:
        result = validate_curation_result(
            response(proposal(content="body", base_digest=OTHER_DIGEST)), allowlist()
        )
        self.assertFalse(result.ok)
        self.assertEqual(result.proposals, ())


class AllowlistTests(unittest.TestCase):
    def test_a_duplicate_allowed_target_is_refused(self) -> None:
        with self.assertRaises(ValueError):
            ProposalAllowlist(
                targets=(
                    AllowedTarget("target-1", TARGET_DIGEST),
                    AllowedTarget("target-1", OTHER_DIGEST),
                )
            )

    def test_a_duplicate_allowed_receipt_is_refused(self) -> None:
        with self.assertRaises(ValueError):
            ProposalAllowlist(
                receipts=(
                    AllowedReceipt("receipt-1", RECEIPT_DIGEST),
                    AllowedReceipt("receipt-1", RECEIPT_DIGEST),
                )
            )

    def test_an_invalid_digest_is_refused(self) -> None:
        with self.assertRaises(ValueError):
            AllowedTarget("target-1", "not-a-digest")
        with self.assertRaises(ValueError):
            AllowedTarget("target-1", TARGET_DIGEST.upper())

    def test_a_path_shaped_identifier_is_refused(self) -> None:
        with self.assertRaises(ValueError):
            AllowedTarget("knowledge/page.md", TARGET_DIGEST)
        with self.assertRaises(ValueError):
            AllowedReceipt("../../etc/passwd", RECEIPT_DIGEST)

    def test_a_command_shaped_identifier_is_refused(self) -> None:
        with self.assertRaises(ValueError):
            AllowedReceipt("rm -rf /", RECEIPT_DIGEST)

    def test_the_allowlist_is_immutable(self) -> None:
        frozen = allowlist()
        with self.assertRaises(dataclasses.FrozenInstanceError):
            frozen.targets = ()  # type: ignore[misc]
        with self.assertRaises(dataclasses.FrozenInstanceError):
            frozen.targets[0].digest = OTHER_DIGEST  # type: ignore[misc]

    def test_an_empty_allowlist_accepts_no_target(self) -> None:
        result = validate_curation_result(response(proposal()), ProposalAllowlist())
        self.assertFalse(result.ok)
        self.assertEqual(result.reason, REASON_UNKNOWN_TARGET)

    def test_the_allowlist_supports_copy_deepcopy_and_pickle(self) -> None:
        frozen = allowlist()
        copies = (
            copy.copy(frozen),
            copy.deepcopy(frozen),
            pickle.loads(pickle.dumps(frozen)),
        )
        for clone in copies:
            self.assertEqual(clone, frozen)
            self.assertEqual(clone.target_map, frozen.target_map)
            self.assertEqual(clone.receipt_map, frozen.receipt_map)


class ProposalConstructionTests(unittest.TestCase):
    def test_a_valid_proposal_can_be_constructed_directly(self) -> None:
        proposal_value = CurationProposal(
            target_id="target-1",
            base_digest=TARGET_DIGEST,
            content="body",
            citations=(Citation("receipt-1", RECEIPT_DIGEST),),
        )
        self.assertEqual(proposal_value.target_id, "target-1")
        self.assertEqual(proposal_value.base_digest, TARGET_DIGEST)
        self.assertEqual(proposal_value.citations[0].receipt_id, "receipt-1")

    def test_direct_construction_accepts_content_at_the_byte_limit(self) -> None:
        content = "é" * (MAX_CONTENT_BYTES // 2)
        proposal_value = CurationProposal("target-1", TARGET_DIGEST, content)
        self.assertEqual(proposal_value.content, content)

    def test_direct_construction_normalizes_citations_to_a_tuple(self) -> None:
        citations = [Citation("receipt-1", RECEIPT_DIGEST)]
        proposal_value = CurationProposal(
            "target-1", TARGET_DIGEST, "body", citations  # type: ignore[arg-type]
        )
        self.assertIsInstance(proposal_value.citations, tuple)
        self.assertEqual(proposal_value.citations, tuple(citations))

    def test_direct_construction_refuses_an_invalid_target_id(self) -> None:
        for target_id in ("knowledge/page.md", "rm -rf /", "", 1):
            with self.subTest(target_id=target_id), self.assertRaises(ValueError):
                CurationProposal(
                    target_id, TARGET_DIGEST, "body"  # type: ignore[arg-type]
                )

    def test_direct_construction_refuses_an_invalid_base_digest(self) -> None:
        for base_digest in ("not-a-digest", TARGET_DIGEST.upper(), "", 1):
            with self.subTest(base_digest=base_digest), self.assertRaises(ValueError):
                CurationProposal(
                    "target-1", base_digest, "body"  # type: ignore[arg-type]
                )

    def test_direct_construction_refuses_invalid_content(self) -> None:
        with self.assertRaises(TypeError):
            CurationProposal(
                "target-1", TARGET_DIGEST, b"body"  # type: ignore[arg-type]
            )
        with self.assertRaises(ValueError):
            CurationProposal("target-1", TARGET_DIGEST, "\ud800")
        with self.assertRaises(ValueError):
            CurationProposal(
                "target-1", TARGET_DIGEST, "a" * (MAX_CONTENT_BYTES + 1)
            )
        with self.assertRaises(ValueError):
            CurationProposal(
                "target-1", TARGET_DIGEST, "é" * (MAX_CONTENT_BYTES // 2 + 1)
            )

    def test_direct_construction_refuses_invalid_citations(self) -> None:
        with self.assertRaises(TypeError):
            CurationProposal(
                "target-1",
                TARGET_DIGEST,
                "body",
                ("receipt-1",),  # type: ignore[arg-type]
            )
        with self.assertRaises(ValueError):
            CurationProposal(
                "target-1",
                TARGET_DIGEST,
                "body",
                (
                    Citation("receipt-1", RECEIPT_DIGEST),
                    Citation("receipt-1", RECEIPT_DIGEST),
                ),
            )
        with self.assertRaises(ValueError):
            CurationProposal(
                "target-1",
                TARGET_DIGEST,
                "body",
                tuple(
                    Citation(f"receipt-{index}", RECEIPT_DIGEST)
                    for index in range(MAX_CITATIONS + 1)
                ),
            )


class PrimitiveBoundaryTests(unittest.TestCase):
    def test_the_module_imports_no_host_interface(self) -> None:
        source = Path(curation_result.__file__).read_text(encoding="utf-8")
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
        source = Path(curation_result.__file__).read_text(encoding="utf-8")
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

    def test_a_wrong_response_type_is_a_caller_error(self) -> None:
        with self.assertRaises(TypeError):
            validate_curation_result(object(), allowlist())
        with self.assertRaises(TypeError):
            validate_curation_result(response(proposal()), object())

    def test_validation_is_deterministic(self) -> None:
        payload = response(proposal(citations=["receipt-1"]))
        first = validate_curation_result(payload, allowlist())
        second = validate_curation_result(payload, allowlist())
        self.assertEqual(first, second)


if __name__ == "__main__":
    unittest.main()

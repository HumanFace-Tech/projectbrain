"""Bounded validation of one model-produced curation result (PB-011 prerequisite).

The primitive checks one structured model response against a frozen allowlist
that the host issued before the model ran. The allowlist names the output
targets the model is allowed to propose for and the receipt versions it is
allowed to cite, each with the exact digest the host reviewed. A proposal is
accepted only when it names an allowlisted target, echoes that target's exact
digest, and cites only allowlisted receipts.

The primitive is read-only. It never opens a path, never resolves a link,
never runs a command, never calls a model, and never acknowledges, applies,
or archives anything. It returns proposals for a host to review; the host
owns every side effect and the host, not this module, resolves an output
target ID to a path.

The response schema is fixed and small:

    {
      "proposals": [
        {
          "target_id": "<allowlisted output target ID>",
          "base_digest": "<exact digest of that target's current version>",
          "content": "<proposed replacement text>",
          "citations": [
            {
              "receipt_id": "<allowlisted receipt ID>",
              "receipt_digest": "<exact digest of that receipt version>"
            }
          ]
        }
      ]
    }

`citations` is optional and defaults to an empty list. Every other key is
required, and any key outside this schema is refused. A proposal cannot carry
a path or a command: those keys are refused by name, the target is named by
an opaque host-issued ID, and no field of the response is ever interpreted as
a filesystem location or an instruction to execute.

Citations are structured and opaque. A citation names one allowlisted receipt
ID and the exact digest of the receipt version the host pinned, and both are
checked against the allowlist: an unknown receipt ID is refused and a digest
that is not the allowlisted digest of that receipt is refused. A citation is
never parsed as a link, never resolved against the host filesystem, and never
fetched.

The parser is bounded on every axis: total bytes, nesting depth, proposal
count, per-proposal content size, citation count, and citation size. A
response that is malformed, oversized, deeply nested, or that repeats a JSON
key is refused. JSON constants and numbers are refused at parse time, so no
numeric literal can expand the work the parser does. The size of the response
is measured before it is parsed: bytes are measured directly, and a string
whose character count already exceeds the byte limit is refused before it is
encoded. A string within the character limit is encoded once to measure its
UTF-8 size, so the work stays bounded by the limit.

Every refusal carries a fixed reason. No part of the model response, and no
model content, ever appears in a reason, in an exception, or in a returned
value other than an accepted proposal's own content and citations.

What this proves is narrow. It proves that the response matches the schema,
that every reference resolves to an allowlisted identifier, that the echoed
digest matches the digest the host pinned, that every citation names an
allowlisted receipt version and its digest, and that the response stayed
inside the bounds. It does not prove that the content is correct, that the
citations support the content, that the target version on disk still matches
the pinned digest, that the receipt on disk still matches the pinned digest,
or that a model produced the response.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType

__all__ = [
    "MAX_ALLOWED_RECEIPTS",
    "MAX_ALLOWED_TARGETS",
    "MAX_CITATIONS",
    "MAX_CITATION_CHARS",
    "MAX_CONTENT_BYTES",
    "MAX_DEPTH",
    "MAX_PROPOSALS",
    "MAX_RESPONSE_BYTES",
    "REASON_CITATION_DIGEST_MISMATCH",
    "REASON_CITATION_TOO_LARGE",
    "REASON_CONTENT_TOO_LARGE",
    "REASON_DEPTH_EXCEEDED",
    "REASON_DIGEST_MISMATCH",
    "REASON_DUPLICATE_KEY",
    "REASON_DUPLICATE_RECEIPT",
    "REASON_DUPLICATE_TARGET",
    "REASON_MALFORMED",
    "REASON_PATH_AUTHORITY",
    "REASON_SCHEMA",
    "REASON_TOO_LARGE",
    "REASON_TOO_MANY_CITATIONS",
    "REASON_TOO_MANY_PROPOSALS",
    "REASON_UNKNOWN_RECEIPT",
    "REASON_UNKNOWN_TARGET",
    "AllowedReceipt",
    "AllowedTarget",
    "Citation",
    "CurationProposal",
    "CurationResult",
    "ProposalAllowlist",
    "validate_curation_result",
]

MAX_RESPONSE_BYTES = 262_144
MAX_PROPOSALS = 64
MAX_CONTENT_BYTES = 65_536
MAX_CITATIONS = 32
MAX_CITATION_CHARS = 1_024
MAX_DEPTH = 16
MAX_ALLOWED_TARGETS = 256
MAX_ALLOWED_RECEIPTS = 512

REASON_MALFORMED = "malformed result"
REASON_TOO_LARGE = "result exceeds the size limit"
REASON_DUPLICATE_KEY = "result contains a duplicate key"
REASON_DEPTH_EXCEEDED = "result nesting exceeds the depth limit"
REASON_SCHEMA = "result does not match the expected structure"
REASON_PATH_AUTHORITY = "result carries path or command authority"
REASON_TOO_MANY_PROPOSALS = "result exceeds the proposal limit"
REASON_UNKNOWN_TARGET = "result names an unknown output target"
REASON_DUPLICATE_TARGET = "result names the same output target twice"
REASON_DIGEST_MISMATCH = "result does not match the approved target digest"
REASON_UNKNOWN_RECEIPT = "result cites an unknown receipt"
REASON_CITATION_DIGEST_MISMATCH = (
    "result cites a receipt version that does not match the allowlist"
)
REASON_DUPLICATE_RECEIPT = "result cites the same receipt twice"
REASON_TOO_MANY_CITATIONS = "result exceeds the citation limit"
REASON_CONTENT_TOO_LARGE = "result content exceeds the size limit"
REASON_CITATION_TOO_LARGE = "result citation exceeds the size limit"

_STATUS_ACCEPTED = "accepted"
_STATUS_REJECTED = "rejected"

_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_PROPOSAL_KEYS = frozenset({"target_id", "base_digest", "content", "citations"})
_REQUIRED_PROPOSAL_KEYS = frozenset({"target_id", "base_digest", "content"})
_CITATION_KEYS = frozenset({"receipt_id", "receipt_digest"})
_AUTHORITY_KEYS = frozenset({
    "path",
    "paths",
    "file",
    "files",
    "filename",
    "dir",
    "directory",
    "command",
    "commands",
    "cmd",
    "argv",
    "shell",
    "exec",
    "url",
    "uri",
    "link",
})


class _DuplicateKey(Exception):
    """Raised when a JSON object repeats a key."""


def _reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """Refuse any object with a repeated key so a field cannot be ambiguous."""
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise _DuplicateKey
        result[key] = value
    return result


def _reject_number(_token: str) -> object:
    """Refuse every JSON number; the schema carries no numeric field."""
    raise ValueError("numbers are not part of the result schema")


def _reject_constant(_token: str) -> object:
    """Refuse the non-standard JSON constants."""
    raise ValueError("constants are not part of the result schema")


@dataclass(frozen=True)
class AllowedTarget:
    """One output target the host issued, with the exact digest it holds.

    The identifier is opaque and host-issued. It is never a path, and this
    module never turns it into one.
    """

    target_id: str
    digest: str

    def __post_init__(self) -> None:
        if not isinstance(self.target_id, str) or not _ID.fullmatch(self.target_id):
            raise ValueError("target_id must be a short opaque identifier")
        if not isinstance(self.digest, str) or not _DIGEST.fullmatch(self.digest):
            raise ValueError("digest must be a lowercase sha-256 hex digest")


@dataclass(frozen=True)
class AllowedReceipt:
    """One receipt version the host issued, with the exact digest it holds."""

    receipt_id: str
    digest: str

    def __post_init__(self) -> None:
        if not isinstance(self.receipt_id, str) or not _ID.fullmatch(self.receipt_id):
            raise ValueError("receipt_id must be a short opaque identifier")
        if not isinstance(self.digest, str) or not _DIGEST.fullmatch(self.digest):
            raise ValueError("digest must be a lowercase sha-256 hex digest")


@dataclass(frozen=True)
class ProposalAllowlist:
    """The frozen set of identifiers one model response may refer to.

    The allowlist is built by the host before the model runs and is never
    widened by a response. A repeated identifier is a caller error, not a
    model error, so it is refused when the allowlist is built.
    """

    targets: tuple[AllowedTarget, ...] = ()
    receipts: tuple[AllowedReceipt, ...] = ()

    def __post_init__(self) -> None:
        targets = tuple(self.targets)
        receipts = tuple(self.receipts)
        if len(targets) > MAX_ALLOWED_TARGETS:
            raise ValueError("too many allowed output targets")
        if len(receipts) > MAX_ALLOWED_RECEIPTS:
            raise ValueError("too many allowed receipts")
        target_map: dict[str, AllowedTarget] = {}
        for target in targets:
            if not isinstance(target, AllowedTarget):
                raise TypeError("targets must be allowed output targets")
            if target.target_id in target_map:
                raise ValueError("duplicate allowed output target")
            target_map[target.target_id] = target
        receipt_map: dict[str, AllowedReceipt] = {}
        for receipt in receipts:
            if not isinstance(receipt, AllowedReceipt):
                raise TypeError("receipts must be allowed receipts")
            if receipt.receipt_id in receipt_map:
                raise ValueError("duplicate allowed receipt")
            receipt_map[receipt.receipt_id] = receipt
        object.__setattr__(self, "targets", targets)
        object.__setattr__(self, "receipts", receipts)

    @property
    def target_map(self) -> Mapping[str, AllowedTarget]:
        """Return the allowed output targets by identifier."""
        return MappingProxyType({target.target_id: target for target in self.targets})

    @property
    def receipt_map(self) -> Mapping[str, AllowedReceipt]:
        """Return the allowed receipts by identifier."""
        return MappingProxyType(
            {receipt.receipt_id: receipt for receipt in self.receipts}
        )


@dataclass(frozen=True)
class Citation:
    """One cited receipt version, bound to its exact digest.

    The identifier is opaque and host-issued. The digest is the digest the
    host pinned for that receipt version, so a citation cannot silently
    point at a different version of the same receipt.
    """

    receipt_id: str
    receipt_digest: str

    def __post_init__(self) -> None:
        if not isinstance(self.receipt_id, str) or not _ID.fullmatch(self.receipt_id):
            raise ValueError("receipt_id must be a short opaque identifier")
        if not isinstance(self.receipt_digest, str) or not _DIGEST.fullmatch(
            self.receipt_digest
        ):
            raise ValueError("receipt_digest must be a lowercase sha-256 hex digest")

    def manifest(self) -> dict[str, str]:
        """Return the citation without any other content."""
        return {"receipt_id": self.receipt_id, "receipt_digest": self.receipt_digest}


@dataclass(frozen=True)
class CurationProposal:
    """One proposed replacement for one allowlisted output target."""

    target_id: str
    base_digest: str
    content: str
    citations: tuple[Citation, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.target_id, str) or not _ID.fullmatch(self.target_id):
            raise ValueError("target_id must be a short opaque identifier")
        if not isinstance(self.base_digest, str) or not _DIGEST.fullmatch(
            self.base_digest
        ):
            raise ValueError("base_digest must be a lowercase sha-256 hex digest")
        if not isinstance(self.content, str):
            raise TypeError("content must be text")
        try:
            content_size = len(self.content.encode("utf-8"))
        except UnicodeEncodeError:
            raise ValueError("content must be encodable as UTF-8") from None
        if content_size > MAX_CONTENT_BYTES:
            raise ValueError("content exceeds the size limit")
        citations = tuple(self.citations)
        if len(citations) > MAX_CITATIONS:
            raise ValueError("too many citations")
        seen: set[str] = set()
        for citation in citations:
            if not isinstance(citation, Citation):
                raise TypeError("citations must be citations")
            if citation.receipt_id in seen:
                raise ValueError("duplicate citation receipt")
            seen.add(citation.receipt_id)
        object.__setattr__(self, "citations", citations)

    def manifest(self) -> dict[str, object]:
        """Return the proposal without its content."""
        return {
            "target_id": self.target_id,
            "base_digest": self.base_digest,
            "citations": [citation.manifest() for citation in self.citations],
        }


@dataclass(frozen=True)
class CurationResult:
    """The outcome of validating one model response.

    `reason` is a fixed string. It never contains model content, model
    identifiers, or any part of the response.
    """

    status: str
    reason: str = ""
    proposals: tuple[CurationProposal, ...] = ()

    @property
    def ok(self) -> bool:
        return self.status == _STATUS_ACCEPTED

    @property
    def blocked(self) -> bool:
        return not self.ok


def _rejected(reason: str) -> CurationResult:
    return CurationResult(_STATUS_REJECTED, reason, ())


def _decode(raw: object) -> tuple[str | None, str]:
    """Decode the response and measure it, without keeping a second copy."""
    if isinstance(raw, bytes):
        if len(raw) > MAX_RESPONSE_BYTES:
            return None, REASON_TOO_LARGE
        try:
            return raw.decode("utf-8"), ""
        except UnicodeDecodeError:
            return None, REASON_MALFORMED
    if isinstance(raw, str):
        # A UTF-8 encoding is never shorter than the character count, so
        # this cheap check refuses an oversized response before the response
        # is encoded and a second copy of it is made.
        if len(raw) > MAX_RESPONSE_BYTES:
            return None, REASON_TOO_LARGE
        try:
            size = len(raw.encode("utf-8"))
        except UnicodeEncodeError:
            return None, REASON_MALFORMED
        if size > MAX_RESPONSE_BYTES:
            return None, REASON_TOO_LARGE
        return raw, ""
    raise TypeError("the model response must be text or bytes")


def _depth(value: object) -> int:
    """Return the nesting depth of a parsed document without recursing."""
    deepest = 0
    stack: list[tuple[object, int]] = [(value, 1)]
    while stack:
        current, level = stack.pop()
        deepest = max(deepest, level)
        if isinstance(current, dict):
            for item in current.values():
                stack.append((item, level + 1))
        elif isinstance(current, list):
            for item in current:
                stack.append((item, level + 1))
    return deepest


def _exceeds_depth(text: str) -> bool:
    """Report whether JSON container nesting in text exceeds the depth bound."""
    depth = 0
    in_string = False
    escaped = False
    for char in text:
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
        elif char in "[{":
            depth += 1
            if depth > MAX_DEPTH:
                return True
        elif char in "]}" and depth > 0:
            depth -= 1
    return False


def _parse(text: str) -> tuple[object | None, str]:
    """Parse the response under fixed bounds."""
    if _exceeds_depth(text):
        return None, REASON_DEPTH_EXCEEDED
    try:
        document = json.loads(
            text,
            object_pairs_hook=_reject_duplicate_keys,
            parse_int=_reject_number,
            parse_float=_reject_number,
            parse_constant=_reject_constant,
        )
    except _DuplicateKey:
        return None, REASON_DUPLICATE_KEY
    except (json.JSONDecodeError, ValueError, RecursionError, MemoryError):
        # A deeply nested or oversized body can exhaust the parser stack or
        # the allocator. Both are refusals, never a way past the parser.
        return None, REASON_MALFORMED
    if _depth(document) > MAX_DEPTH:
        return None, REASON_DEPTH_EXCEEDED
    return document, ""


def _has_authority_key(keys: frozenset[str]) -> bool:
    """Report whether a key set asks for path or command authority."""
    return any(key.lower() in _AUTHORITY_KEYS for key in keys)


def _check_citations(
    raw: object, allowlist: ProposalAllowlist
) -> tuple[tuple[Citation, ...] | None, str]:
    """Check the citation list against the allowlisted receipt versions."""
    if not isinstance(raw, list):
        return None, REASON_SCHEMA
    if len(raw) > MAX_CITATIONS:
        return None, REASON_TOO_MANY_CITATIONS
    seen: set[str] = set()
    citations: list[Citation] = []
    receipt_map = allowlist.receipt_map
    for item in raw:
        if not isinstance(item, dict):
            return None, REASON_SCHEMA
        if _has_authority_key(frozenset(item)):
            return None, REASON_PATH_AUTHORITY
        if set(item) != _CITATION_KEYS:
            return None, REASON_SCHEMA
        receipt_id = item["receipt_id"]
        receipt_digest = item["receipt_digest"]
        if not isinstance(receipt_id, str) or not isinstance(receipt_digest, str):
            return None, REASON_SCHEMA
        if len(receipt_id) > MAX_CITATION_CHARS:
            return None, REASON_CITATION_TOO_LARGE
        if len(receipt_digest) > MAX_CITATION_CHARS:
            return None, REASON_CITATION_TOO_LARGE
        allowed = receipt_map.get(receipt_id)
        if allowed is None:
            return None, REASON_UNKNOWN_RECEIPT
        if receipt_id in seen:
            return None, REASON_DUPLICATE_RECEIPT
        if receipt_digest != allowed.digest:
            return None, REASON_CITATION_DIGEST_MISMATCH
        seen.add(receipt_id)
        citations.append(Citation(receipt_id, allowed.digest))
    return tuple(citations), ""


def validate_curation_result(
    raw: object,
    allowlist: ProposalAllowlist,
) -> CurationResult:
    """Validate one model response against a frozen allowlist.

    The response is parsed and checked; nothing is opened, resolved, run,
    applied, acknowledged, or archived. The returned proposals are the only
    model content this module hands back, and only when every check passed.
    """
    if not isinstance(allowlist, ProposalAllowlist):
        raise TypeError("allowlist is required")
    text, reason = _decode(raw)
    if reason:
        return _rejected(reason)
    assert text is not None
    document, reason = _parse(text)
    if reason:
        return _rejected(reason)
    if not isinstance(document, dict):
        return _rejected(REASON_SCHEMA)
    if _has_authority_key(frozenset(document)):
        return _rejected(REASON_PATH_AUTHORITY)
    if set(document) != {"proposals"}:
        return _rejected(REASON_SCHEMA)
    entries = document["proposals"]
    if not isinstance(entries, list):
        return _rejected(REASON_SCHEMA)
    if len(entries) > MAX_PROPOSALS:
        return _rejected(REASON_TOO_MANY_PROPOSALS)
    proposals: list[CurationProposal] = []
    seen_targets: set[str] = set()
    target_map = allowlist.target_map
    for entry in entries:
        if not isinstance(entry, dict):
            return _rejected(REASON_SCHEMA)
        if _has_authority_key(frozenset(entry)):
            return _rejected(REASON_PATH_AUTHORITY)
        keys = set(entry)
        if not _REQUIRED_PROPOSAL_KEYS <= keys or not keys <= _PROPOSAL_KEYS:
            return _rejected(REASON_SCHEMA)
        target_id = entry["target_id"]
        base_digest = entry["base_digest"]
        content = entry["content"]
        if not isinstance(target_id, str) or not isinstance(base_digest, str):
            return _rejected(REASON_SCHEMA)
        if not isinstance(content, str):
            return _rejected(REASON_SCHEMA)
        target = target_map.get(target_id)
        if target is None:
            return _rejected(REASON_UNKNOWN_TARGET)
        if target_id in seen_targets:
            return _rejected(REASON_DUPLICATE_TARGET)
        if base_digest != target.digest:
            return _rejected(REASON_DIGEST_MISMATCH)
        try:
            content_size = len(content.encode("utf-8"))
        except UnicodeEncodeError:
            return _rejected(REASON_MALFORMED)
        if content_size > MAX_CONTENT_BYTES:
            return _rejected(REASON_CONTENT_TOO_LARGE)
        if "citations" in entry:
            citations, reason = _check_citations(entry["citations"], allowlist)
        else:
            citations, reason = (), ""
        if reason:
            return _rejected(reason)
        seen_targets.add(target_id)
        proposals.append(
            CurationProposal(
                target_id=target_id,
                base_digest=target.digest,
                content=content,
                citations=citations,
            )
        )
    return CurationResult(_STATUS_ACCEPTED, "", tuple(proposals))

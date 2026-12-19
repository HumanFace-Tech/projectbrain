"""Deterministic private rewrite proposal and explicit review primitives.

This module is an isolated offline state slice for add-sensitivity-gate 2.1.
It models one private rewrite proposal and an explicit human review decision
over that exact proposal. It does not call a model or harness, use a profile,
access the network or filesystem, log anything, or publish or archive content.

What a proposal binds
---------------------

A proposal pins an explicit source version (an opaque source identity and a
lowercase SHA-256 digest), the exact candidate rewrite bytes, the configured
knowledge directory, a canonical repository-relative destination path inside
that directory and the expected destination state. The destination path is
validated without rewriting or normalizing it: aliases, traversal, inbox,
private, root and control paths are refused. The destination state is
explicitly absent or present; a present state carries its exact digest and
byte size, so an absent destination is never conflated with a present
zero-byte destination. Every value is required. The candidate is kept as
immutable bytes without decoding or normalization and is exposed only through
:meth:`RewriteProposal.read_candidate` so a human reviewer can inspect the
exact wording. Operational views (:meth:`RewriteProposal.manifest` and
``repr``) omit the candidate bytes.

An explicit review binds the same values and carries the boolean decision.
Verification checks the record against the proposal and against the caller's
current source, candidate, knowledge directory, destination and destination
state. A changed, missing or tampered binding is refused with a fixed
content-free reason.

Review tuples are reusable deterministic values, not one-use capabilities.
Verification does not consume or mutate a review, so repeated calls with the
same values return the same result, including when a destination changes and
later reverts to the approved state. A publication journal or route must
record consumption itself to prevent replay and handle recovery; this module
has no journal and never marks a review as used.

What this module does not decide
--------------------------------

Nothing here scans candidate content with patterns or treats a pattern
nonmatch as approval or as proof of safety. The primitives do not determine
whether a rewrite is generic, name-free, quote-free, anonymous or safe, and
the proposal, review and verification results carry constant-false
``safety_verified`` and ``generic_rewrite_verified`` properties. Proposal
creation never approves anything; only an explicit boolean review decision
bound to the exact values can match verification. A review record is a caller
assertion, not proof that a human reviewed the content. Storage, archival,
publication, CLI workflow and recovery remain outside this module.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from dataclasses import dataclass, field

__all__ = [
    "DESTINATION_ABSENT",
    "DESTINATION_PRESENT",
    "MAX_CANDIDATE_BYTES",
    "MAX_DESTINATION_BYTES",
    "MAX_TOKEN_CHARS",
    "REASON_APPROVAL_CANDIDATE",
    "REASON_APPROVAL_DESTINATION",
    "REASON_APPROVAL_DESTINATION_STATE",
    "REASON_APPROVAL_KNOWLEDGE_PATH",
    "REASON_APPROVAL_SOURCE",
    "REASON_CANDIDATE",
    "REASON_CANDIDATE_CHANGED",
    "REASON_CANDIDATE_SIZE",
    "REASON_CURRENT_CANDIDATE",
    "REASON_CURRENT_DESTINATION",
    "REASON_CURRENT_DESTINATION_STATE",
    "REASON_CURRENT_KNOWLEDGE_PATH",
    "REASON_CURRENT_SOURCE",
    "REASON_DESTINATION",
    "REASON_DESTINATION_CHANGED",
    "REASON_DESTINATION_STATE",
    "REASON_DESTINATION_STATE_CHANGED",
    "REASON_KNOWLEDGE_PATH",
    "REASON_KNOWLEDGE_PATH_CHANGED",
    "REASON_NOT_APPROVED",
    "REASON_PROPOSAL_INVALID",
    "REASON_PROPOSAL_TAMPERED",
    "REASON_REVIEW_DECISION",
    "REASON_REVIEW_INVALID",
    "REASON_SOURCE_CHANGED",
    "REASON_SOURCE_DIGEST",
    "REASON_SOURCE_ID",
    "REASON_SOURCE_INVALID",
    "DestinationState",
    "ProposalOutcome",
    "ReviewOutcome",
    "RewriteProposal",
    "RewriteReview",
    "SourceVersion",
    "VerificationOutcome",
    "propose_rewrite",
    "review_proposal",
    "verify_approval",
]

MAX_CANDIDATE_BYTES = 1_000_000
MAX_DESTINATION_BYTES = 1_000_000
MAX_TOKEN_CHARS = 128
DESTINATION_ABSENT = "absent"
DESTINATION_PRESENT = "present"

REASON_SOURCE_INVALID = "the source version is invalid"
REASON_SOURCE_ID = "the source identity is invalid"
REASON_SOURCE_DIGEST = "the source digest is invalid"
REASON_CANDIDATE = "the candidate must be exact bytes"
REASON_CANDIDATE_SIZE = "the candidate exceeds the size limit"
REASON_DESTINATION = "the destination is invalid"
REASON_KNOWLEDGE_PATH = "the knowledge path is invalid"
REASON_DESTINATION_STATE = "the expected destination state is invalid"
REASON_PROPOSAL_INVALID = "the rewrite proposal is invalid"
REASON_PROPOSAL_TAMPERED = (
    "the rewrite proposal no longer matches its recorded candidate"
)
REASON_REVIEW_INVALID = "the review record is invalid"
REASON_REVIEW_DECISION = "the review decision must be explicit"
REASON_NOT_APPROVED = "explicit approval was not granted"
REASON_APPROVAL_SOURCE = (
    "the approval does not bind the proposal source version"
)
REASON_APPROVAL_CANDIDATE = "the approval does not bind the proposal candidate"
REASON_APPROVAL_DESTINATION = (
    "the approval does not bind the proposal destination"
)
REASON_APPROVAL_DESTINATION_STATE = (
    "the approval does not bind the expected destination state"
)
REASON_APPROVAL_KNOWLEDGE_PATH = (
    "the approval does not bind the proposal knowledge path"
)
REASON_CURRENT_SOURCE = "the current source version is invalid"
REASON_SOURCE_CHANGED = "the source version changed since approval"
REASON_CURRENT_CANDIDATE = "the current candidate is invalid"
REASON_CANDIDATE_CHANGED = "the candidate bytes changed since approval"
REASON_CURRENT_DESTINATION = "the current destination is invalid"
REASON_DESTINATION_CHANGED = "the destination changed since approval"
REASON_CURRENT_DESTINATION_STATE = "the current destination state is invalid"
REASON_CURRENT_KNOWLEDGE_PATH = "the current knowledge path is invalid"
REASON_KNOWLEDGE_PATH_CHANGED = "the knowledge path changed since approval"
REASON_DESTINATION_STATE_CHANGED = (
    "the destination state changed since approval"
)

_STATUS_PROPOSED = "proposed"
_STATUS_APPROVED = "approved"
_STATUS_REJECTED = "rejected"
_STATUS_MATCHED = "matched"
_STATUS_BLOCKED = "blocked"

_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_EXCLUDED_PARTS = frozenset({
    ".git",
    ".projectbrain-private",
    "node_modules",
    "dependencies",
    "deps",
    "vendor",
    "third_party",
    ".venv",
    "venv",
    "env",
    "__pycache__",
    "build",
    "dist",
    "out",
    "public",
    ".next",
    ".cache",
    "target",
    "coverage",
    ".tox",
    "secrets",
    ".secrets",
    "credentials",
    ".ssh",
    ".aws",
    ".gnupg",
    "inbox",
})
_RESERVED_KNOWLEDGE_PARTS = frozenset({"assets", "license"})
_CONTROL_FILES = frozenset({"index.md", "schema.md", "curation-log.md"})
_SECRET_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".keystore")
_SECRET_NAMES = frozenset({"secrets.json", "secrets.toml", "secrets.yaml", "secrets.yml"})


def _token_reason(value: object, reason: str) -> str:
    if not isinstance(value, str) or len(value) > MAX_TOKEN_CHARS:
        return reason
    if not _TOKEN.fullmatch(value):
        return reason
    return ""


def _secret_component(value: str) -> bool:
    lower = value.lower()
    return (
        lower.startswith((".env", "credentials", "id_rsa", "id_ed25519"))
        or lower.endswith(_SECRET_SUFFIXES)
        or lower in _SECRET_NAMES
    )


def _canonical_parts(value: object) -> tuple[str, ...] | None:
    if not isinstance(value, str) or not value:
        return None
    if value != value.strip() or "\\" in value:
        return None
    if value.startswith("/") or (len(value) > 1 and value[1] == ":"):
        return None
    for character in value:
        category = unicodedata.category(character)
        if category in {"Cc", "Cf", "Cs", "Zl", "Zp"}:
            return None
    parts = tuple(value.split("/"))
    if any(not part or part in {".", ".."} for part in parts):
        return None
    if any(part != part.strip() for part in parts):
        return None
    return parts


def _knowledge_parts(value: object) -> tuple[str, ...] | None:
    parts = _canonical_parts(value)
    if parts is None:
        return None
    for part in parts:
        folded = part.casefold()
        if part.startswith("."):
            return None
        if folded in _EXCLUDED_PARTS or folded in _RESERVED_KNOWLEDGE_PARTS:
            return None
        if _secret_component(part):
            return None
    return parts


def _knowledge_path_reason(value: object) -> str:
    if _knowledge_parts(value) is None:
        return REASON_KNOWLEDGE_PATH
    return ""


def _destination_reason(knowledge_path: object, destination: object) -> str:
    knowledge = _knowledge_parts(knowledge_path)
    if knowledge is None:
        return REASON_KNOWLEDGE_PATH
    parts = _canonical_parts(destination)
    if parts is None:
        return REASON_DESTINATION
    if len(parts) <= len(knowledge) or parts[: len(knowledge)] != knowledge:
        return REASON_DESTINATION
    below = parts[len(knowledge):]
    if not below[-1].endswith(".md"):
        return REASON_DESTINATION
    for part in parts:
        folded = part.casefold()
        if part.startswith("."):
            return REASON_DESTINATION
        if folded in _EXCLUDED_PARTS or _secret_component(part):
            return REASON_DESTINATION
    if len(below) == 1 and below[0].casefold() in _CONTROL_FILES:
        return REASON_DESTINATION
    return ""


def _source_fields_reason(source_id: object, digest: object) -> str:
    reason = _token_reason(source_id, REASON_SOURCE_ID)
    if reason:
        return reason
    if not isinstance(digest, str) or not _SHA256.fullmatch(digest):
        return REASON_SOURCE_DIGEST
    return ""


def _source_reason(source: object) -> str:
    if not isinstance(source, SourceVersion):
        return REASON_SOURCE_INVALID
    return _source_fields_reason(source.source_id, source.digest)


def _destination_state_reason(state: object) -> str:
    if not isinstance(state, DestinationState):
        return REASON_DESTINATION_STATE
    if not isinstance(state.presence, str):
        return REASON_DESTINATION_STATE
    if state.presence == DESTINATION_ABSENT:
        if state.digest is not None or state.size is not None:
            return REASON_DESTINATION_STATE
        return ""
    if state.presence != DESTINATION_PRESENT:
        return REASON_DESTINATION_STATE
    if not isinstance(state.digest, str) or not _SHA256.fullmatch(state.digest):
        return REASON_DESTINATION_STATE
    if isinstance(state.size, bool) or not isinstance(state.size, int):
        return REASON_DESTINATION_STATE
    if state.size < 0 or state.size > MAX_DESTINATION_BYTES:
        return REASON_DESTINATION_STATE
    return ""


def _candidate_reason(candidate: object) -> str:
    if not isinstance(candidate, bytes):
        return REASON_CANDIDATE
    if len(candidate) > MAX_CANDIDATE_BYTES:
        return REASON_CANDIDATE_SIZE
    return ""


@dataclass(frozen=True)
class SourceVersion:
    """One explicitly identified source version.

    The identity is an opaque token and the digest is the lowercase SHA-256
    digest of the reviewed source bytes. Neither is resolved to a path.
    """

    source_id: str
    digest: str

    def manifest(self) -> dict[str, object]:
        return {"source_id": self.source_id, "digest": self.digest}


@dataclass(frozen=True)
class DestinationState:
    """The expected state of a destination before publication.

    The presence is explicitly :data:`DESTINATION_ABSENT` or
    :data:`DESTINATION_PRESENT`. An absent state carries no digest or size,
    while a present state pins the exact digest and byte size, including a
    present empty file. This module never observes or writes a destination;
    the caller supplies the expected and current values explicitly.
    """

    presence: str
    digest: str | None = None
    size: int | None = None

    @classmethod
    def absent(cls) -> DestinationState:
        """Return the explicit state of a destination that does not exist."""
        return cls(DESTINATION_ABSENT, None, None)

    @classmethod
    def present(cls, digest: str, size: int) -> DestinationState:
        """Return the exact state of an existing destination, including empty."""
        return cls(DESTINATION_PRESENT, digest, size)

    def manifest(self) -> dict[str, object]:
        return {
            "presence": self.presence,
            "digest": self.digest,
            "size": self.size,
        }


@dataclass(frozen=True)
class RewriteProposal:
    """One private proposal binding a source version to exact candidate bytes.

    The candidate bytes are omitted from ``repr`` and from :meth:`manifest`.
    A reviewer reads the exact wording only through :meth:`read_candidate`.
    """

    source: SourceVersion
    knowledge_path: str
    destination: str
    expected_destination_state: DestinationState
    candidate: bytes = field(repr=False)
    candidate_digest: str = field(init=False)
    candidate_size: int = field(init=False)

    def __post_init__(self) -> None:
        reason = _source_reason(self.source)
        if reason:
            raise ValueError(reason)
        reason = (
            _knowledge_path_reason(self.knowledge_path)
            or _destination_reason(self.knowledge_path, self.destination)
            or _destination_state_reason(self.expected_destination_state)
            or _candidate_reason(self.candidate)
        )
        if reason:
            raise ValueError(reason)
        object.__setattr__(
            self, "candidate_digest", hashlib.sha256(self.candidate).hexdigest()
        )
        object.__setattr__(self, "candidate_size", len(self.candidate))

    @property
    def safety_verified(self) -> bool:
        return False

    @property
    def generic_rewrite_verified(self) -> bool:
        return False

    def read_candidate(self) -> bytes:
        """Return the exact candidate bytes for human review."""
        return self.candidate

    def manifest(self) -> dict[str, object]:
        return {
            "source": self.source.manifest(),
            "knowledge_path": self.knowledge_path,
            "destination": self.destination,
            "expected_destination_state": (
                self.expected_destination_state.manifest()
            ),
            "candidate_digest": self.candidate_digest,
            "candidate_size": self.candidate_size,
            "safety_verified": self.safety_verified,
            "generic_rewrite_verified": self.generic_rewrite_verified,
        }


@dataclass(frozen=True)
class RewriteReview:
    """One explicit review decision bound to a proposal's exact values.

    The record carries no candidate content. It is a caller assertion of the
    decision, not proof that a human reviewed the wording or that it is safe.
    It is reusable deterministic state: verification never consumes it, and a
    publication journal must record consumption to prevent replay.
    """

    approved: bool
    source: SourceVersion
    knowledge_path: str
    destination: str
    expected_destination_state: DestinationState
    candidate_digest: str
    candidate_size: int

    @property
    def safety_verified(self) -> bool:
        return False

    @property
    def generic_rewrite_verified(self) -> bool:
        return False

    def manifest(self) -> dict[str, object]:
        return {
            "approved": self.approved,
            "source": self.source.manifest(),
            "knowledge_path": self.knowledge_path,
            "destination": self.destination,
            "expected_destination_state": (
                self.expected_destination_state.manifest()
            ),
            "candidate_digest": self.candidate_digest,
            "candidate_size": self.candidate_size,
            "safety_verified": self.safety_verified,
            "generic_rewrite_verified": self.generic_rewrite_verified,
        }


@dataclass(frozen=True)
class ProposalOutcome:
    status: str
    reason: str = ""
    proposal: RewriteProposal | None = None

    @property
    def proposed(self) -> bool:
        return self.status == _STATUS_PROPOSED and self.proposal is not None

    @property
    def ok(self) -> bool:
        return self.proposed

    @property
    def blocked(self) -> bool:
        return not self.ok

    @property
    def safety_verified(self) -> bool:
        return False

    @property
    def generic_rewrite_verified(self) -> bool:
        return False

    def manifest(self) -> dict[str, object]:
        return {
            "status": self.status,
            "reason": self.reason,
            "proposed": self.proposed,
            "safety_verified": self.safety_verified,
            "generic_rewrite_verified": self.generic_rewrite_verified,
            "proposal": self.proposal.manifest() if self.proposal else None,
        }


@dataclass(frozen=True)
class ReviewOutcome:
    status: str
    reason: str = ""
    review: RewriteReview | None = None

    @property
    def recorded(self) -> bool:
        return (
            self.status in {_STATUS_APPROVED, _STATUS_REJECTED}
            and self.review is not None
        )

    @property
    def approved(self) -> bool:
        return (
            self.status == _STATUS_APPROVED
            and self.review is not None
            and self.review.approved is True
        )

    @property
    def rejected(self) -> bool:
        return self.status == _STATUS_REJECTED and self.recorded

    @property
    def blocked(self) -> bool:
        return not self.recorded

    @property
    def safety_verified(self) -> bool:
        return False

    @property
    def generic_rewrite_verified(self) -> bool:
        return False

    def manifest(self) -> dict[str, object]:
        return {
            "status": self.status,
            "reason": self.reason,
            "recorded": self.recorded,
            "approved": self.approved,
            "rejected": self.rejected,
            "safety_verified": self.safety_verified,
            "generic_rewrite_verified": self.generic_rewrite_verified,
            "review": self.review.manifest() if self.review else None,
        }


@dataclass(frozen=True)
class VerificationOutcome:
    status: str
    reason: str = ""

    @property
    def matched(self) -> bool:
        return self.status == _STATUS_MATCHED

    @property
    def ok(self) -> bool:
        return self.matched

    @property
    def blocked(self) -> bool:
        return not self.matched

    @property
    def safety_verified(self) -> bool:
        return False

    @property
    def generic_rewrite_verified(self) -> bool:
        return False

    def manifest(self) -> dict[str, object]:
        return {
            "status": self.status,
            "reason": self.reason,
            "matched": self.matched,
            "safety_verified": self.safety_verified,
            "generic_rewrite_verified": self.generic_rewrite_verified,
        }


def _proposal_blocked(reason: str) -> ProposalOutcome:
    return ProposalOutcome(_STATUS_BLOCKED, reason, None)


def _review_blocked(reason: str) -> ReviewOutcome:
    return ReviewOutcome(_STATUS_BLOCKED, reason, None)


def _verification_blocked(reason: str) -> VerificationOutcome:
    return VerificationOutcome(_STATUS_BLOCKED, reason)


def propose_rewrite(
    *,
    source_id: str,
    source_digest: str,
    candidate: bytes,
    knowledge_path: str,
    destination: str,
    expected_destination_state: DestinationState,
) -> ProposalOutcome:
    """Validate an explicit source, exact candidate and destination binding.

    The result is only a private proposal. It never authorizes anything and
    does not inspect the candidate for sensitivity, generic or name-free
    wording. Invalid values fail closed with a fixed content-free reason.
    """
    reason = (
        _source_fields_reason(source_id, source_digest)
        or _candidate_reason(candidate)
        or _knowledge_path_reason(knowledge_path)
        or _destination_reason(knowledge_path, destination)
        or _destination_state_reason(expected_destination_state)
    )
    if reason:
        return _proposal_blocked(reason)
    proposal = RewriteProposal(
        source=SourceVersion(source_id, source_digest),
        knowledge_path=knowledge_path,
        destination=destination,
        expected_destination_state=expected_destination_state,
        candidate=candidate,
    )
    return ProposalOutcome(_STATUS_PROPOSED, "", proposal)


def _proposal_reason(proposal: object) -> str:
    if not isinstance(proposal, RewriteProposal):
        return REASON_PROPOSAL_INVALID
    reason = (
        _source_reason(proposal.source)
        or _knowledge_path_reason(proposal.knowledge_path)
        or _destination_reason(proposal.knowledge_path, proposal.destination)
        or _destination_state_reason(proposal.expected_destination_state)
        or _candidate_reason(proposal.candidate)
    )
    if reason:
        return REASON_PROPOSAL_INVALID
    if (
        not isinstance(proposal.candidate_digest, str)
        or not _SHA256.fullmatch(proposal.candidate_digest)
        or proposal.candidate_digest
        != hashlib.sha256(proposal.candidate).hexdigest()
    ):
        return REASON_PROPOSAL_TAMPERED
    if (
        isinstance(proposal.candidate_size, bool)
        or not isinstance(proposal.candidate_size, int)
        or proposal.candidate_size != len(proposal.candidate)
    ):
        return REASON_PROPOSAL_TAMPERED
    return ""


def _review_reason(review: object) -> str:
    if not isinstance(review, RewriteReview):
        return REASON_REVIEW_INVALID
    if not isinstance(review.approved, bool):
        return REASON_REVIEW_DECISION
    if (
        _source_reason(review.source)
        or _knowledge_path_reason(review.knowledge_path)
        or _destination_reason(review.knowledge_path, review.destination)
        or _destination_state_reason(review.expected_destination_state)
    ):
        return REASON_REVIEW_INVALID
    if (
        not isinstance(review.candidate_digest, str)
        or not _SHA256.fullmatch(review.candidate_digest)
    ):
        return REASON_REVIEW_INVALID
    if (
        isinstance(review.candidate_size, bool)
        or not isinstance(review.candidate_size, int)
        or review.candidate_size < 0
        or review.candidate_size > MAX_CANDIDATE_BYTES
    ):
        return REASON_REVIEW_INVALID
    return ""


def review_proposal(
    proposal: object,
    *,
    approved: bool,
) -> ReviewOutcome:
    """Record an explicit approve or reject decision for one exact proposal.

    ``approved`` is required and must be a boolean. The decision binds the
    proposal's source version, candidate digest and size, destination and
    expected destination state. A rejection is recorded as a rejected review
    and can never pass :func:`verify_approval`. The resulting record is
    reusable deterministic state; consumption belongs to a publication journal.
    """
    reason = _proposal_reason(proposal)
    if reason:
        return _review_blocked(reason)
    if not isinstance(approved, bool):
        return _review_blocked(REASON_REVIEW_DECISION)
    assert isinstance(proposal, RewriteProposal)
    review = RewriteReview(
        approved=approved,
        source=proposal.source,
        knowledge_path=proposal.knowledge_path,
        destination=proposal.destination,
        expected_destination_state=proposal.expected_destination_state,
        candidate_digest=proposal.candidate_digest,
        candidate_size=proposal.candidate_size,
    )
    status = _STATUS_APPROVED if approved else _STATUS_REJECTED
    return ReviewOutcome(status, "", review)


def _same_source(first: SourceVersion, second: SourceVersion) -> bool:
    return (
        first.source_id == second.source_id and first.digest == second.digest
    )


def _same_state(first: DestinationState, second: DestinationState) -> bool:
    return (
        first.presence == second.presence
        and first.digest == second.digest
        and first.size == second.size
    )


def verify_approval(
    review: object,
    proposal: object,
    *,
    current_source: SourceVersion,
    current_candidate: bytes,
    current_knowledge_path: str,
    current_destination: str,
    current_destination_state: DestinationState,
) -> VerificationOutcome:
    """Check an explicit review against its proposal and current state.

    A matched result means only that the explicit approval record binds the
    exact proposal and that the caller's current source, candidate,
    knowledge directory, destination and destination state still equal that
    binding. It does not
    verify safety, generic or name-free wording, or that publication occurred.
    Verification is deterministic and reusable and never consumes the review:
    repeated calls return the same result, and a destination that changes and
    later reverts to the approved state matches again. A publication journal
    must record consumption and handle recovery itself.
    """
    reason = _proposal_reason(proposal)
    if reason:
        return _verification_blocked(reason)
    assert isinstance(proposal, RewriteProposal)
    reason = _review_reason(review)
    if reason:
        return _verification_blocked(reason)
    assert isinstance(review, RewriteReview)
    if review.approved is not True:
        return _verification_blocked(REASON_NOT_APPROVED)
    if not _same_source(review.source, proposal.source):
        return _verification_blocked(REASON_APPROVAL_SOURCE)
    if (
        review.candidate_digest != proposal.candidate_digest
        or review.candidate_size != proposal.candidate_size
    ):
        return _verification_blocked(REASON_APPROVAL_CANDIDATE)
    if review.knowledge_path != proposal.knowledge_path:
        return _verification_blocked(REASON_APPROVAL_KNOWLEDGE_PATH)
    if review.destination != proposal.destination:
        return _verification_blocked(REASON_APPROVAL_DESTINATION)
    if not _same_state(
        review.expected_destination_state,
        proposal.expected_destination_state,
    ):
        return _verification_blocked(REASON_APPROVAL_DESTINATION_STATE)

    if _source_reason(current_source):
        return _verification_blocked(REASON_CURRENT_SOURCE)
    if not _same_source(current_source, review.source):
        return _verification_blocked(REASON_SOURCE_CHANGED)

    reason = _candidate_reason(current_candidate)
    if reason:
        return _verification_blocked(REASON_CURRENT_CANDIDATE)
    if current_candidate != proposal.candidate:
        return _verification_blocked(REASON_CANDIDATE_CHANGED)

    if _knowledge_path_reason(current_knowledge_path):
        return _verification_blocked(REASON_CURRENT_KNOWLEDGE_PATH)
    if current_knowledge_path != review.knowledge_path:
        return _verification_blocked(REASON_KNOWLEDGE_PATH_CHANGED)
    if _destination_reason(current_knowledge_path, current_destination):
        return _verification_blocked(REASON_CURRENT_DESTINATION)
    if current_destination != review.destination:
        return _verification_blocked(REASON_DESTINATION_CHANGED)

    if _destination_state_reason(current_destination_state):
        return _verification_blocked(REASON_CURRENT_DESTINATION_STATE)
    if not _same_state(
        current_destination_state, review.expected_destination_state
    ):
        return _verification_blocked(REASON_DESTINATION_STATE_CHANGED)

    return VerificationOutcome(_STATUS_MATCHED, "")

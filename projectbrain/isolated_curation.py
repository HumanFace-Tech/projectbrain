"""An immutable prepared curation run that dispatches nothing (PB-011).

This module is a preparatory slice. It assembles the pieces of one curation
run into an immutable, reviewable description and refuses to act on it. It
does not dispatch, launch a harness, call a model, read or write a user
profile, touch the filesystem, journal an input, acknowledge an input, or
apply a proposal. It is the shape of a run, not the run.

What a prepared run holds
-------------------------

A prepared run carries four things and nothing else:

* the identities of the receipt versions that were already sealed,
* the identities of the canonical knowledge pages that were already sealed,
* the output targets the host issued, each with the exact digest it holds,
* the destination, the model and the operator consent that cover the run.

Every identity is a value: an opaque host-issued identifier, a SHA-256
digest and a byte count. There is no path anywhere in a prepared run. A path
names a mutable location, so a path cannot be part of a contract that is
meant to survive the file it was built from, and the host, not this module,
resolves an identifier to a location. The run therefore cannot be used to
reach a file that was not named when it was prepared.

The run does not carry the sealed bytes either. It carries the identity of
the sealed bytes and leaves the descriptors with the host that sealed them.
A sealed descriptor owns a descriptor that can be closed, so holding one
inside an "immutable" contract would either make the contract mutable or
make two owners responsible for one descriptor. Neither is acceptable for a
contract that has to be reviewed and then held still, so the run borrows
nothing: it names the sealed versions and their digests, and a later route
that knows how to hand sealed bytes to a child owns that problem.

The descriptors and the handles they borrow
--------------------------------------------

A host that captured a receipt or a canonical knowledge page describes the
sealed version it got with a :class:`SealedReceipt` or a
:class:`SealedContextFile`. Both name the version and borrow the sealed
handle that holds it.

The handle belongs to the host that sealed it. This module never closes a
handle, never reads its bytes, never copies it into a prepared run and never
writes to it. It only asks the handle whether it is still sealed and whether
it still holds the digest and the size the descriptor names. A handle that
the host closed is refused rather than used, and a descriptor that reports
another identity is refused rather than corrected.

Ownership therefore stays with one actor. The host closes the handle it
sealed, exactly once, and this module has no way to close it. A prepared run
does not depend on the handle afterwards, so a host that closes a handle
after preparing a run invalidates nothing that was prepared.

This module deliberately does not import the capture primitives. Those
primitives are still unintegrated prerequisites, and this module does not
wire them into the product. The host that owns a capture result builds the
descriptor; this module checks the descriptor.

Sealed does not mean authorized
--------------------------------

A sealed receipt proves which bytes were read and that the host attested
the receipt identity as unique at scan time. A sealed context file proves
which bytes were read and that they are the reviewed version of a canonical
knowledge page. Neither proves eligibility, neither proves uniqueness now,
and neither is a consent. Uniqueness evidence is point-in-time and
forgeable, so it is never read as an authorization here.

The authorization for a run is a separate, explicit operator consent that
names the destination, the model and the bounds it covers. A run cannot be
prepared without one, a consent for another destination or another model
does not cover this run, and a consent whose bounds are smaller than the
run does not cover it either. Nothing in this module can turn a capture
result into an approval, and a descriptor that claims to be dispatch ready
is refused rather than believed.

Execution is unavailable
------------------------

:func:`execute_prepared_run` is the only entry point that would dispatch a
run, and it returns the same fixed unavailable result for every input. It
starts no process, opens no socket, reads no file and writes no file. The
route that eventually dispatches a run does not exist yet, and this module
does not pretend otherwise.

What the run does not prove
---------------------------

A prepared run proves that its parts agree with each other: that every
receipt and every context file was sealed, that no identity is used twice,
that every context file is the base version of exactly one output target,
that every output target has a context file, that the run stays inside its
bounds, and that an explicit consent covers it.

It does not prove that the bytes are still the current bytes of the
repository, that the receipt identity is still unique, that the operator
read the content the digest names, that the destination or the model is the
right one, that the model would produce a correct result, or that any
harness boundary holds. A prepared run is a description that a human
reviews; it is not a permit and it is not a result.

Known limits of this slice
---------------------------

* The run is a description without a payload. A later route has to obtain
  the sealed bytes by digest from the host that sealed them, and this module
  does not describe how.
* The context and target pairing is decided by digest. Two output targets
  that hold identical bytes cannot be told apart by content, so a context
  file that matches more than one target is refused.
* The consent is a statement about a run, not a signature over its
  content. Whoever issues it is responsible for reviewing the digests it
  covers.
* Preparation reads nothing, so it can prove that the descriptors it was
  given are sealed and consistent. It cannot prove anything about the
  repository those descriptors were sealed from.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import TypeVar

from .approved_snapshot import ApprovedSnapshot
from .curation_result import AllowedTarget
from .ingestion import RECEIPT_ID

__all__ = [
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
]

MAX_PREPARED_RECEIPTS = 256
MAX_PREPARED_CONTEXTS = 256
MAX_PREPARED_TARGETS = 256
MAX_PREPARED_ITEMS = 512
MAX_PREPARED_BYTES = 1_048_576

REASON_CONSENT_BYTES = "the consent decision does not cover the run size"
REASON_CONSENT_ITEMS = "the consent decision does not cover the run item count"
REASON_CONSENT_MISSING = "the consent decision is missing"
REASON_CONSENT_REFUSED = "the consent decision is not approved"
REASON_CONSENT_SCOPE = "the consent decision does not cover this run"
REASON_CONTEXT_TARGET = "the context file does not match exactly one output target"
REASON_DESCRIPTOR_CLOSED = "the sealed descriptor is closed"
REASON_DESCRIPTOR_INVALID = "the sealed descriptor is invalid"
REASON_DESCRIPTOR_MISMATCH = "the sealed descriptor does not match the reported identity"
REASON_DESTINATION = "the destination decision is invalid"
REASON_DIGEST = "the digest is invalid"
REASON_DISPATCH_READY = "the sealed descriptor claims dispatch readiness"
REASON_DISPATCH_UNAVAILABLE = "the isolated curation route is unavailable"
REASON_DUPLICATE_CONTEXT = "the run contains the same context file twice"
REASON_DUPLICATE_RECEIPT = "the run contains the same receipt twice"
REASON_DUPLICATE_TARGET = "the run contains the same output target twice"
REASON_MODEL = "the model decision is invalid"
REASON_RECEIPT_ID = "the receipt id is invalid"
REASON_SIZE = "the size is invalid"
REASON_TARGET_CONTEXT = "an output target has no context file"
REASON_TOO_MANY_BYTES = "the run exceeds the byte limit"
REASON_TOO_MANY_CONTEXTS = "the run exceeds the context limit"
REASON_TOO_MANY_ITEMS = "the run exceeds the item limit"
REASON_TOO_MANY_RECEIPTS = "the run exceeds the receipt limit"
REASON_TOO_MANY_TARGETS = "the run exceeds the output target limit"

_STATUS_PREPARED = "prepared"
_STATUS_REFUSED = "refused"
_STATUS_UNAVAILABLE = "unavailable"

_DIGEST = re.compile(r"[0-9a-f]{64}")
_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")

_Item = TypeVar("_Item")


def _bounded_items(items: Iterable[_Item], limit: int) -> tuple[_Item, ...] | None:
    """Consume at most limit + 1 items from an iterable."""
    iterator = iter(items)
    bounded: list[_Item] = []
    for _ in range(limit + 1):
        try:
            bounded.append(next(iterator))
        except StopIteration:
            return tuple(bounded)
    return None


def _is_token(value: object) -> bool:
    """Report whether a value is a short opaque identifier.

    A token carries no separator, so it can never name a directory, a file
    or a command. The run only ever holds tokens of this shape.
    """
    return isinstance(value, str) and bool(_TOKEN.fullmatch(value))


def _is_digest(value: object) -> bool:
    """Report whether a value is a lowercase SHA-256 hex digest."""
    return isinstance(value, str) and bool(_DIGEST.fullmatch(value))


def _is_count(value: object) -> bool:
    """Report whether a value is a non-negative integer count."""
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


@dataclass(frozen=True)
class DestinationDecision:
    """Where a dispatched run would deliver its result.

    The destination is an opaque token. It is never a path and never a
    command, and this module never resolves it to one.
    """

    destination: str

    def __post_init__(self) -> None:
        if not _is_token(self.destination):
            raise ValueError("destination must be a short opaque token")


@dataclass(frozen=True)
class ModelDecision:
    """Which model a dispatched run would call.

    The model is an opaque token. This module never contacts a provider and
    never resolves the token to an endpoint.
    """

    model: str

    def __post_init__(self) -> None:
        if not _is_token(self.model):
            raise ValueError("model must be a short opaque token")


@dataclass(frozen=True)
class ConsentDecision:
    """Explicit operator approval for one prepared run.

    The approval names the destination and the model it covers and the
    bounds it authorizes. It is a statement about a run, and it cannot be
    derived from a capture: a sealed receipt, a sealed context file and a
    uniqueness attestation are not consent and cannot produce this object.
    """

    approved: bool
    destination: str
    model: str
    max_items: int
    max_bytes: int

    def __post_init__(self) -> None:
        if not isinstance(self.approved, bool):
            raise TypeError("approved must be a boolean")
        if not _is_token(self.destination):
            raise ValueError("destination must be a short opaque token")
        if not _is_token(self.model):
            raise ValueError("model must be a short opaque token")
        if not _is_count(self.max_items):
            raise ValueError("max_items must be a non-negative count")
        if not _is_count(self.max_bytes):
            raise ValueError("max_bytes must be a non-negative count")


@dataclass(frozen=True)
class SealedReceipt:
    """One already-sealed receipt version.

    The descriptor names the version and borrows the sealed handle that
    holds it. The handle stays with the host that sealed it: this module
    never closes it and never copies it into a prepared run.
    """

    receipt_id: str
    digest: str
    size: int
    snapshot: ApprovedSnapshot


@dataclass(frozen=True)
class SealedContextFile:
    """One already-sealed canonical knowledge page.

    The descriptor names the version and borrows the sealed handle that
    holds it. The page is identified by its digest, because a path names a
    mutable location and cannot be part of a prepared run.
    """

    digest: str
    size: int
    snapshot: ApprovedSnapshot


@dataclass(frozen=True)
class PreparedReceipt:
    """The identity of one already-sealed receipt version."""

    receipt_id: str
    digest: str
    size: int

    def __post_init__(self) -> None:
        if not isinstance(self.receipt_id, str) or not RECEIPT_ID.fullmatch(
            self.receipt_id
        ):
            raise ValueError("receipt_id must be a receipt id")
        if not _is_digest(self.digest):
            raise ValueError("digest must be a lowercase sha-256 hex digest")
        if not _is_count(self.size):
            raise ValueError("size must be a non-negative count")


@dataclass(frozen=True)
class PreparedContextFile:
    """The identity of one already-sealed canonical knowledge page.

    The page is named by the output target it is the base version of, so a
    prepared context file never carries a path.
    """

    target_id: str
    digest: str
    size: int

    def __post_init__(self) -> None:
        if not _is_token(self.target_id):
            raise ValueError("target_id must be a short opaque token")
        if not _is_digest(self.digest):
            raise ValueError("digest must be a lowercase sha-256 hex digest")
        if not _is_count(self.size):
            raise ValueError("size must be a non-negative count")


@dataclass(frozen=True)
class PreparedRun:
    """One immutable description of a curation run.

    Every field is a value. The run holds no path, no descriptor and no
    payload, so it can be reviewed, logged and compared without touching the
    repository it describes.
    """

    receipts: tuple[PreparedReceipt, ...]
    contexts: tuple[PreparedContextFile, ...]
    targets: tuple[AllowedTarget, ...]
    destination: str
    model: str
    total_items: int
    total_bytes: int
    content_digest: str

    def __post_init__(self) -> None:
        if not isinstance(self.receipts, tuple):
            raise TypeError("the run receipts must be a tuple")
        if not isinstance(self.contexts, tuple):
            raise TypeError("the run contexts must be a tuple")
        if not isinstance(self.targets, tuple):
            raise TypeError("the run targets must be a tuple")
        if not _is_token(self.destination):
            raise ValueError("destination must be a short opaque token")
        if not _is_token(self.model):
            raise ValueError("model must be a short opaque token")
        if not _is_count(self.total_items) or not _is_count(self.total_bytes):
            raise ValueError("the run totals must be non-negative counts")
        if not _is_digest(self.content_digest):
            raise ValueError("content_digest must be a sha-256 hex digest")

    @property
    def dispatch_ready(self) -> bool:
        """Report whether the run may be dispatched.

        It never may. A prepared run describes work and authorizes nothing.
        The route that dispatches a run does not exist yet, and the
        execution entry point returns a fixed unavailable result.
        """
        return False

    def manifest(self) -> dict[str, object]:
        """Return the run without any payload."""
        return {
            "receipts": [
                {
                    "receipt_id": receipt.receipt_id,
                    "digest": receipt.digest,
                    "size": receipt.size,
                }
                for receipt in self.receipts
            ],
            "contexts": [
                {
                    "target_id": context.target_id,
                    "digest": context.digest,
                    "size": context.size,
                }
                for context in self.contexts
            ],
            "targets": [
                {"target_id": target.target_id, "digest": target.digest}
                for target in self.targets
            ],
            "destination": self.destination,
            "model": self.model,
            "total_items": self.total_items,
            "total_bytes": self.total_bytes,
            "content_digest": self.content_digest,
        }


@dataclass(frozen=True)
class PreparedRunOutcome:
    """Result of one preparation attempt.

    The only positive status is ``prepared``. Every refusal carries a fixed
    reason that names no receipt, no page, no path and no content.
    """

    status: str
    reason: str = ""
    run: PreparedRun | None = None

    @property
    def ok(self) -> bool:
        return self.status == _STATUS_PREPARED

    @property
    def blocked(self) -> bool:
        return not self.ok

    @property
    def dispatch_ready(self) -> bool:
        """Report whether the run may be dispatched.

        It never may. A prepared run is a description, and the route that
        dispatches a run does not exist yet.
        """
        return False

    def manifest(self) -> dict[str, object]:
        """Return the outcome without any payload."""
        return {
            "status": self.status,
            "reason": self.reason,
            "dispatch_ready": self.dispatch_ready,
            "run": self.run.manifest() if self.run is not None else None,
        }


@dataclass(frozen=True)
class ExecutionOutcome:
    """Result of an attempt to dispatch a prepared run.

    The only possible status is ``unavailable``. There is no path in this
    module that reaches a dispatch.
    """

    status: str
    reason: str = ""

    @property
    def dispatched(self) -> bool:
        """Report whether anything was dispatched. Nothing ever is."""
        return False

    @property
    def unavailable(self) -> bool:
        return self.status == _STATUS_UNAVAILABLE


def _refused(reason: str) -> PreparedRunOutcome:
    return PreparedRunOutcome(_STATUS_REFUSED, reason, None)


def _descriptor_reason(descriptor: SealedReceipt | SealedContextFile) -> str:
    """Report why a sealed descriptor may not enter a prepared run.

    The borrowed handle has to be a sealed snapshot, has to still be open,
    and has to hold the digest and the size the descriptor names. A capture
    result is never an authorization, so a descriptor that claims dispatch
    readiness is refused rather than believed.
    """
    snapshot = descriptor.snapshot
    if not isinstance(snapshot, ApprovedSnapshot):
        return REASON_DESCRIPTOR_INVALID
    if getattr(descriptor, "dispatch_ready", False):
        return REASON_DISPATCH_READY
    if not snapshot.sealed:
        return REASON_DESCRIPTOR_CLOSED
    if not _is_digest(descriptor.digest):
        return REASON_DIGEST
    if not _is_count(descriptor.size):
        return REASON_SIZE
    if snapshot.digest != descriptor.digest or snapshot.size != descriptor.size:
        return REASON_DESCRIPTOR_MISMATCH
    return ""


def prepare_curation_run(
    receipts: Sequence[SealedReceipt],
    contexts: Sequence[SealedContextFile],
    targets: Sequence[AllowedTarget],
    *,
    destination: DestinationDecision | None,
    model: ModelDecision | None,
    consent: ConsentDecision | None,
) -> PreparedRunOutcome:
    """Assemble one immutable curation run from sealed descriptors.

    `receipts` and `contexts` describe versions that are already sealed.
    Each descriptor has to borrow an open sealed handle that holds exactly
    the digest and the size the descriptor names. `targets` are the output
    targets the host issued, each with the exact digest it holds.

    `consent` is mandatory. A run without an explicit operator approval, or
    with an approval that names another destination or another model, or
    with bounds that do not cover the run, is refused. A capture result and
    a uniqueness attestation are not consent and never become consent here.

    Nothing is read, opened, dispatched, journaled, acknowledged or
    applied. The result is a description that a host can review.

    A wrong type is a caller error and raises `TypeError`. A value that is
    well formed but does not fit is refused with a fixed reason.
    """
    if consent is None:
        return _refused(REASON_CONSENT_MISSING)
    if not isinstance(consent, ConsentDecision):
        raise TypeError("consent must be a ConsentDecision")
    if not consent.approved:
        return _refused(REASON_CONSENT_REFUSED)
    if destination is None:
        return _refused(REASON_DESTINATION)
    if not isinstance(destination, DestinationDecision):
        raise TypeError("destination must be a DestinationDecision")
    if model is None:
        return _refused(REASON_MODEL)
    if not isinstance(model, ModelDecision):
        raise TypeError("model must be a ModelDecision")
    if (
        consent.destination != destination.destination
        or consent.model != model.model
    ):
        return _refused(REASON_CONSENT_SCOPE)

    receipt_items = _bounded_items(receipts, MAX_PREPARED_RECEIPTS)
    if receipt_items is None:
        return _refused(REASON_TOO_MANY_RECEIPTS)
    context_items = _bounded_items(contexts, MAX_PREPARED_CONTEXTS)
    if context_items is None:
        return _refused(REASON_TOO_MANY_CONTEXTS)
    target_items = _bounded_items(targets, MAX_PREPARED_TARGETS)
    if target_items is None:
        return _refused(REASON_TOO_MANY_TARGETS)

    prepared_receipts: list[PreparedReceipt] = []
    seen_receipt_ids: set[str] = set()
    total_bytes = 0
    for descriptor in receipt_items:
        if not isinstance(descriptor, SealedReceipt):
            raise TypeError("the receipts must be sealed receipt descriptors")
        reason = _descriptor_reason(descriptor)
        if reason:
            return _refused(reason)
        receipt_id = descriptor.receipt_id
        if not isinstance(receipt_id, str) or not RECEIPT_ID.fullmatch(receipt_id):
            return _refused(REASON_RECEIPT_ID)
        if receipt_id in seen_receipt_ids:
            return _refused(REASON_DUPLICATE_RECEIPT)
        seen_receipt_ids.add(receipt_id)
        prepared_receipts.append(
            PreparedReceipt(receipt_id, descriptor.digest, descriptor.size)
        )
        total_bytes += descriptor.size

    context_parts: list[tuple[str, int]] = []
    seen_context_digests: set[str] = set()
    for descriptor in context_items:
        if not isinstance(descriptor, SealedContextFile):
            raise TypeError("the contexts must be sealed context descriptors")
        reason = _descriptor_reason(descriptor)
        if reason:
            return _refused(reason)
        digest = descriptor.digest
        if digest in seen_context_digests:
            return _refused(REASON_DUPLICATE_CONTEXT)
        seen_context_digests.add(digest)
        context_parts.append((digest, descriptor.size))
        total_bytes += descriptor.size

    prepared_targets: list[AllowedTarget] = []
    seen_target_ids: set[str] = set()
    for target in target_items:
        if not isinstance(target, AllowedTarget):
            raise TypeError("targets must be allowed output targets")
        if target.target_id in seen_target_ids:
            return _refused(REASON_DUPLICATE_TARGET)
        seen_target_ids.add(target.target_id)
        prepared_targets.append(target)

    pairing = _pair_contexts(context_parts, prepared_targets)
    if isinstance(pairing, str):
        return _refused(pairing)
    prepared_contexts = [
        PreparedContextFile(target_id, digest, size)
        for (digest, size), target_id in zip(context_parts, pairing)
    ]

    total_items = (
        len(prepared_receipts) + len(prepared_contexts) + len(prepared_targets)
    )
    if total_items > MAX_PREPARED_ITEMS:
        return _refused(REASON_TOO_MANY_ITEMS)
    if total_bytes > MAX_PREPARED_BYTES:
        return _refused(REASON_TOO_MANY_BYTES)
    if total_items > consent.max_items:
        return _refused(REASON_CONSENT_ITEMS)
    if total_bytes > consent.max_bytes:
        return _refused(REASON_CONSENT_BYTES)

    receipts_tuple = tuple(prepared_receipts)
    contexts_tuple = tuple(prepared_contexts)
    targets_tuple = tuple(prepared_targets)
    content_digest = _content_digest(
        receipts_tuple,
        contexts_tuple,
        targets_tuple,
        destination.destination,
        model.model,
        total_items,
        total_bytes,
    )
    run = PreparedRun(
        receipts=receipts_tuple,
        contexts=contexts_tuple,
        targets=targets_tuple,
        destination=destination.destination,
        model=model.model,
        total_items=total_items,
        total_bytes=total_bytes,
        content_digest=content_digest,
    )
    return PreparedRunOutcome(_STATUS_PREPARED, "", run)


def _pair_contexts(
    context_parts: list[tuple[str, int]],
    targets: list[AllowedTarget],
) -> list[str] | str:
    """Pair every context file with the output target it is the base of.

    A context file is the base version of an output target, so it has to
    match exactly one target digest, and every target has to have a context
    file. The pairing is decided by content, because the run carries no
    path. Two targets that hold identical bytes cannot be told apart, so a
    context file that matches more than one target is refused.
    """
    by_digest: dict[str, list[str]] = {}
    for target in targets:
        by_digest.setdefault(target.digest, []).append(target.target_id)
    pairing: list[str] = []
    for digest, _size in context_parts:
        candidates = by_digest.get(digest, [])
        if len(candidates) != 1:
            return REASON_CONTEXT_TARGET
        pairing.append(candidates[0])
    if len(set(pairing)) != len(targets):
        return REASON_TARGET_CONTEXT
    return pairing


def _content_digest(
    receipts: tuple[PreparedReceipt, ...],
    contexts: tuple[PreparedContextFile, ...],
    targets: tuple[AllowedTarget, ...],
    destination: str,
    model: str,
    total_items: int,
    total_bytes: int,
) -> str:
    """Return a stable digest over the description of a run."""
    encoded = json.dumps(
        {
            "receipts": [
                {
                    "receipt_id": receipt.receipt_id,
                    "digest": receipt.digest,
                    "size": receipt.size,
                }
                for receipt in receipts
            ],
            "contexts": [
                {
                    "target_id": context.target_id,
                    "digest": context.digest,
                    "size": context.size,
                }
                for context in contexts
            ],
            "targets": [
                {"target_id": target.target_id, "digest": target.digest}
                for target in targets
            ],
            "destination": destination,
            "model": model,
            "total_items": total_items,
            "total_bytes": total_bytes,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def execute_prepared_run(run: object = None) -> ExecutionOutcome:
    """Return the fixed unavailable result for every attempt to dispatch.

    The argument is accepted and ignored. No process is started, no socket is
    opened, no file is read and no file is written, and the result is the
    same for every input. The route that dispatches a prepared run does not
    exist yet.
    """
    return ExecutionOutcome(_STATUS_UNAVAILABLE, REASON_DISPATCH_UNAVAILABLE)

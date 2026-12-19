"""Pure bounded admission evaluation for a future background worker (PB-028).

This module is one independently useful primitive for the release 6.3 work. It
does not complete task 6.3: no production worker, asynchronous adapter, shared
project lock, immutable receipt snapshot, dispatch step, or agent workflow is
implemented or wired here. The production worker remains absent.

The evaluator is pure and read-only. It imports no host interface, reads no
clock, filesystem, profile, environment, process table, or durable state,
opens no network connection, launches no process or model, and creates no
timer or lock. Every input is an immutable fact object supplied by the caller,
and every result is an immutable, content-free decision. Evaluating the same
facts always returns the same decision and changes nothing.

Opt-in and route defaults fail closed
-------------------------------------

Worker opt-in defaults off and the verified asynchronous route defaults
unavailable. ``route_support`` is a host-asserted string, not a public switch,
not verified capability, and not proof that a real route, adapter, model
binding, or asynchronous runtime exists. The evaluator only compares the
supplied string with ``ROUTE_VERIFIED_ASYNC``; it never discovers, verifies,
binds, probes, or authorizes a route. Setting that string does not enable
dispatch or make the production worker exist.

An admitted decision is not execution authorization
---------------------------------------------------

``AdmissionDecision.admitted`` means only that the supplied facts satisfied the
pure admission conditions below. It is an evaluation, not a permission, not an
execution authorization, and not a claim that a worker ran. ``admitted`` never
authorizes execution, and ``execution_authorization`` is always false for both
admitted and refused decisions. The host still owns every side effect: taking
the per-project lock, snapshotting inputs, checking route capability and model
binding, dispatching, cancellation, durability, and leaving unselected inputs
pending. This module performs none of them.

Caller-supplied timing is not authoritative
-------------------------------------------

All timestamps, the quiet period observation, and the cooldown observation are
caller-supplied facts. This module reads no clock and starts no timer. The
timestamps and cooldown are non-authoritative: a caller can supply inaccurate
or stale values, and evaluation only compares the numbers it was given. A
successful evaluation does not prove that the real inbox was quiet, that a
real attempt occurred, or that a later dispatch is timely.

Facts and validation
--------------------

``AdmissionFacts`` carries immutable facts: opt-in, route support, lock state,
cancellation, the caller's observation time, the last attempt time, the policy,
and complete receipt version facts. A receipt version fact carries an opaque
identifier, an exact content digest, a lifecycle state, a capture time, its
byte size, and a caller-supplied local estimated token count. It carries no
path, text, summary, prompt, model name, or credential. ``input_id`` is
caller-supplied and must be an opaque identifier, not a path, filename, title,
or other potentially sensitive content; this module checks only its identifier
shape (1 to 128 ASCII characters starting with a letter or digit followed by
letters, digits, ``.``, ``_``, or ``-``) and cannot verify opacity. The caller
owns choosing opaque identifiers and keeping sensitive values out.

Malformed or incomplete facts fail closed with a fixed content-free reason.
Duplicate ``(input_id, digest)`` versions, unknown states, invalid digests,
invalid identifiers, boolean values in numeric fields, negative or oversized
numbers, future timestamps, an invalid policy, a non-tuple collection, or too
many facts are refused without selecting anything. A refused evaluation never
echoes caller values, paths, identifiers, or content in its reason.

Only pending receipt versions are eligible. Other known lifecycle states are
validated but ignored. Valid pending versions are distinct ``(input_id,
digest)`` pairs.

Inclusive thresholds and bounded selection
------------------------------------------

The default policy starts at the lifecycle contract values:

* at least five pending valid receipt versions (inclusive);
* a 30-second quiet period since the latest supplied receipt capture time
  across all supplied receipt facts, regardless of lifecycle state, checked on
  admission (inclusive: exactly 30 seconds passes);
* a five-minute cooldown after ``last_attempt_at_seconds`` (inclusive: exactly
  300 seconds passes); ``None`` means no observed attempt;
* at most 20 selected inputs;
* at most 128 KiB (131,072 bytes) of selected input text;
* at most 32,000 selected estimated input tokens;
* at most a ten-minute (600-second) run deadline.

The minimum pending threshold, quiet period, and cooldown are tunable defaults,
not hard floors or ceilings: a policy may set them higher or lower within their
valid ranges (a positive receipt threshold and non-negative times), and the
contract does not require enforcing the
default values as limits. Only the snapshot bounds (inputs, bytes, estimated
tokens, and deadline) are hard ceilings: a policy may tighten them but cannot
widen them beyond the defaults above. The local token count is a caller-supplied
estimate and is not provider billing or a provider context limit. The deadline
is only a plan value returned for the host to enforce later; this module
enforces no deadline itself.

Eligible pending versions are ordered deterministically by
``(captured_at_seconds, input_id, digest)``. Selection takes the earliest
versions that fit the remaining input, byte, and token budgets, skipping a
version that does not fit so a later smaller version may be selected. A
version that is skipped or not reached remains pending; this module has no
store to mutate and never acknowledges, archives, deletes, or starts anything.
If fewer than the threshold number of versions fit within the budgets, the
evaluation is refused rather than dispatching a batch below the threshold.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

__all__ = [
    "DEFAULT_COOLDOWN_SECONDS",
    "DEFAULT_DEADLINE_SECONDS",
    "DEFAULT_MAX_ESTIMATED_TOKENS",
    "DEFAULT_MAX_INPUTS",
    "DEFAULT_MAX_INPUT_BYTES",
    "DEFAULT_MIN_PENDING_RECEIPTS",
    "DEFAULT_QUIET_SECONDS",
    "HARD_MAX_DEADLINE_SECONDS",
    "HARD_MAX_ESTIMATED_TOKENS",
    "HARD_MAX_INPUTS",
    "HARD_MAX_INPUT_BYTES",
    "LOCK_BUSY",
    "LOCK_FREE",
    "LOCK_UNKNOWN",
    "MAX_RECEIPT_FACTS",
    "MAX_TIMESTAMP_SECONDS",
    "REASON_BUDGET",
    "REASON_CANCELLED",
    "REASON_COOLDOWN",
    "REASON_INSUFFICIENT_RECEIPTS",
    "REASON_LOCK_BUSY",
    "REASON_LOCK_UNKNOWN",
    "REASON_MALFORMED_FACTS",
    "REASON_NOT_QUIET",
    "REASON_OPT_IN_DISABLED",
    "REASON_ROUTE_UNAVAILABLE",
    "REASON_TOO_MANY_FACTS",
    "RECEIPT_STATES",
    "ROUTE_UNAVAILABLE",
    "ROUTE_VERIFIED_ASYNC",
    "STATE_PENDING",
    "AdmissionDecision",
    "AdmissionFacts",
    "AdmissionPolicy",
    "ReceiptFact",
    "SelectedInput",
    "evaluate_worker_admission",
]

DEFAULT_MIN_PENDING_RECEIPTS = 5
DEFAULT_QUIET_SECONDS = 30
DEFAULT_COOLDOWN_SECONDS = 300
DEFAULT_MAX_INPUTS = 20
DEFAULT_MAX_INPUT_BYTES = 128 * 1024
DEFAULT_MAX_ESTIMATED_TOKENS = 32_000
DEFAULT_DEADLINE_SECONDS = 600

HARD_MAX_INPUTS = DEFAULT_MAX_INPUTS
HARD_MAX_INPUT_BYTES = DEFAULT_MAX_INPUT_BYTES
HARD_MAX_ESTIMATED_TOKENS = DEFAULT_MAX_ESTIMATED_TOKENS
HARD_MAX_DEADLINE_SECONDS = DEFAULT_DEADLINE_SECONDS

MAX_RECEIPT_FACTS = 5000
MAX_TIMESTAMP_SECONDS = 253_402_300_799

ROUTE_UNAVAILABLE = "unavailable"
ROUTE_VERIFIED_ASYNC = "verified-async"

LOCK_FREE = "free"
LOCK_BUSY = "busy"
LOCK_UNKNOWN = "unknown"

STATE_PENDING = "pending"
RECEIPT_STATES = (
    "pending",
    "processing",
    "blocked",
    "unresolved",
    "acknowledged",
    "archived",
)

REASON_MALFORMED_FACTS = "admission facts are malformed or incomplete"
REASON_TOO_MANY_FACTS = "admission facts exceed the input limit"
REASON_CANCELLED = "admission was cancelled"
REASON_OPT_IN_DISABLED = "worker opt-in is disabled"
REASON_ROUTE_UNAVAILABLE = "verified asynchronous route is unavailable"
REASON_LOCK_UNKNOWN = "project lock state is unknown"
REASON_LOCK_BUSY = "project lock is busy"
REASON_INSUFFICIENT_RECEIPTS = "insufficient valid pending receipts"
REASON_NOT_QUIET = "receipts are not quiet for the required period"
REASON_COOLDOWN = "worker cooldown is active"
REASON_BUDGET = "receipts within the admission budget are below the threshold"

_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_MAX_COUNT = 1_000_000_000


class _Invalid(Exception):
    """Internal marker for malformed or incomplete admission facts."""


class _TooMany(Exception):
    """Internal marker for facts beyond the bounded input limit."""


def _int_between(value: object, minimum: int, maximum: int) -> bool:
    return type(value) is int and minimum <= value <= maximum


@dataclass(frozen=True)
class AdmissionPolicy:
    """Tunable admission bounds.

    ``min_pending_receipts``, ``quiet_seconds``, and ``cooldown_seconds`` are
    tunable defaults with no contract hard floor or ceiling beyond validity.
    ``max_inputs``, ``max_input_bytes``, ``max_estimated_tokens``, and
    ``deadline_seconds`` are hard ceilings that may be tightened but not
    widened. Invalid values are refused by the evaluator, not repaired.
    """

    min_pending_receipts: int = DEFAULT_MIN_PENDING_RECEIPTS
    quiet_seconds: int = DEFAULT_QUIET_SECONDS
    cooldown_seconds: int = DEFAULT_COOLDOWN_SECONDS
    max_inputs: int = DEFAULT_MAX_INPUTS
    max_input_bytes: int = DEFAULT_MAX_INPUT_BYTES
    max_estimated_tokens: int = DEFAULT_MAX_ESTIMATED_TOKENS
    deadline_seconds: int = DEFAULT_DEADLINE_SECONDS


@dataclass(frozen=True)
class ReceiptFact:
    """Immutable metadata for one receipt version, with no path or content.

    ``input_id`` is a caller-supplied opaque identifier; the caller must not
    place paths, filenames, or sensitive content in it, and this module only
    validates identifier shape. ``digest`` is the exact version digest.
    ``size_bytes`` is the eligible text byte count and ``estimated_tokens`` is
    a caller-supplied local estimate, not provider billing or a provider
    context limit.
    """

    input_id: str
    digest: str
    state: str
    captured_at_seconds: int
    size_bytes: int
    estimated_tokens: int


@dataclass(frozen=True)
class AdmissionFacts:
    """Immutable caller-supplied facts for one pure admission evaluation.

    The defaults fail closed: opt-in is off, the verified asynchronous route
    is unavailable, and the project lock state is unknown. Timestamps are
    caller-supplied and non-authoritative. ``last_attempt_at_seconds`` is
    ``None`` when the caller observed no prior attempt.
    """

    now_seconds: int = 0
    last_attempt_at_seconds: int | None = None
    receipts: tuple[ReceiptFact, ...] = ()
    opt_in: bool = False
    route_support: str = ROUTE_UNAVAILABLE
    lock_state: str = LOCK_UNKNOWN
    cancelled: bool = False
    policy: AdmissionPolicy = field(default_factory=AdmissionPolicy)


@dataclass(frozen=True)
class SelectedInput:
    """One deterministically selected receipt version, without content."""

    input_id: str
    digest: str
    captured_at_seconds: int
    size_bytes: int
    estimated_tokens: int

    def manifest(self) -> dict[str, object]:
        return {
            "input_id": self.input_id,
            "digest": self.digest,
            "captured_at_seconds": self.captured_at_seconds,
            "size_bytes": self.size_bytes,
            "estimated_tokens": self.estimated_tokens,
        }


@dataclass(frozen=True)
class AdmissionDecision:
    """Immutable outcome of one pure admission evaluation.

    ``admitted`` is an evaluation result, never execution authorization, and
    not proof that a worker, route, lock, or snapshot exists. ``reason`` is
    always one of the fixed exported reason constants for a refusal, and empty
    on an admitted evaluation. On a refusal every metric is zero: ``selected``
    is empty and ``total_bytes``, ``estimated_tokens``, ``deadline_seconds``,
    and ``remaining_pending`` are all zero even when receipts remain pending,
    so a refusal never reports a partial selection or a pending count. On an
    admitted evaluation ``remaining_pending`` counts valid pending versions left
    unselected; they remain pending because this module changes nothing.
    """

    admitted: bool
    reason: str = ""
    selected: tuple[SelectedInput, ...] = ()
    total_bytes: int = 0
    estimated_tokens: int = 0
    deadline_seconds: int = 0
    remaining_pending: int = 0

    @property
    def blocked(self) -> bool:
        return not self.admitted

    @property
    def execution_authorization(self) -> bool:
        """Always false: admission evaluation is not execution permission."""
        return False

    def manifest(self) -> dict[str, object]:
        return {
            "admitted": self.admitted,
            "reason": self.reason,
            "selected": [item.manifest() for item in self.selected],
            "input_count": len(self.selected),
            "total_bytes": self.total_bytes,
            "estimated_tokens": self.estimated_tokens,
            "deadline_seconds": self.deadline_seconds,
            "remaining_pending": self.remaining_pending,
            "execution_authorization": False,
        }


def _refused(reason: str) -> AdmissionDecision:
    return AdmissionDecision(False, reason)


def _validate_policy(policy: object) -> AdmissionPolicy:
    if not isinstance(policy, AdmissionPolicy):
        raise _Invalid
    limits = (
        (policy.min_pending_receipts, 1, _MAX_COUNT),
        (policy.quiet_seconds, 0, _MAX_COUNT),
        (policy.cooldown_seconds, 0, _MAX_COUNT),
        (policy.max_inputs, 1, HARD_MAX_INPUTS),
        (policy.max_input_bytes, 1, HARD_MAX_INPUT_BYTES),
        (policy.max_estimated_tokens, 1, HARD_MAX_ESTIMATED_TOKENS),
        (policy.deadline_seconds, 1, HARD_MAX_DEADLINE_SECONDS),
    )
    for value, minimum, maximum in limits:
        if not _int_between(value, minimum, maximum):
            raise _Invalid
    if policy.min_pending_receipts > policy.max_inputs:
        raise _Invalid
    return policy


def _validate_facts(
    facts: object,
) -> tuple[
    AdmissionPolicy,
    int,
    int | None,
    tuple[ReceiptFact, ...],
    bool,
    str,
    str,
    bool,
]:
    if not isinstance(facts, AdmissionFacts):
        raise _Invalid
    policy = _validate_policy(facts.policy)
    if type(facts.opt_in) is not bool or type(facts.cancelled) is not bool:
        raise _Invalid
    if not _int_between(facts.now_seconds, 0, MAX_TIMESTAMP_SECONDS):
        raise _Invalid
    now = facts.now_seconds
    last = facts.last_attempt_at_seconds
    if last is not None and (
        not _int_between(last, 0, MAX_TIMESTAMP_SECONDS) or last > now
    ):
        raise _Invalid
    if facts.route_support not in (ROUTE_UNAVAILABLE, ROUTE_VERIFIED_ASYNC):
        raise _Invalid
    if facts.lock_state not in (LOCK_FREE, LOCK_BUSY, LOCK_UNKNOWN):
        raise _Invalid
    receipts = facts.receipts
    if not isinstance(receipts, tuple):
        raise _Invalid
    if len(receipts) > MAX_RECEIPT_FACTS:
        raise _TooMany
    seen: set[tuple[str, str]] = set()
    for item in receipts:
        if not isinstance(item, ReceiptFact):
            raise _Invalid
        if not isinstance(item.input_id, str) or not _ID.fullmatch(item.input_id):
            raise _Invalid
        if not isinstance(item.digest, str) or not _SHA256.fullmatch(item.digest):
            raise _Invalid
        if not isinstance(item.state, str) or item.state not in RECEIPT_STATES:
            raise _Invalid
        if not _int_between(item.captured_at_seconds, 0, now):
            raise _Invalid
        if not _int_between(item.size_bytes, 0, _MAX_COUNT):
            raise _Invalid
        if not _int_between(item.estimated_tokens, 0, _MAX_COUNT):
            raise _Invalid
        key = (item.input_id, item.digest)
        if key in seen:
            raise _Invalid
        seen.add(key)
    return (
        policy,
        now,
        last,
        receipts,
        facts.opt_in,
        facts.route_support,
        facts.lock_state,
        facts.cancelled,
    )


def evaluate_worker_admission(facts: AdmissionFacts) -> AdmissionDecision:
    """Evaluate admission from immutable facts without performing any action.

    The evaluation is deterministic and bounded. It returns an immutable
    decision whose refusal reasons and manifests are fixed and content-free.
    No lock is acquired, no snapshot is taken, no input is changed, and no
    worker or model is dispatched. A ``ROUTE_VERIFIED_ASYNC`` string is only a
    host assertion, not verified capability. An admitted decision never
    authorizes execution, and a refusal reports zeroed metrics.
    """
    try:
        (
            policy,
            now,
            last,
            receipts,
            opt_in,
            route_support,
            lock_state,
            cancelled,
        ) = _validate_facts(facts)
    except _TooMany:
        return _refused(REASON_TOO_MANY_FACTS)
    except _Invalid:
        return _refused(REASON_MALFORMED_FACTS)

    if cancelled:
        return _refused(REASON_CANCELLED)
    if not opt_in:
        return _refused(REASON_OPT_IN_DISABLED)
    if route_support != ROUTE_VERIFIED_ASYNC:
        return _refused(REASON_ROUTE_UNAVAILABLE)
    if lock_state == LOCK_UNKNOWN:
        return _refused(REASON_LOCK_UNKNOWN)
    if lock_state == LOCK_BUSY:
        return _refused(REASON_LOCK_BUSY)

    candidates = tuple(
        item for item in receipts if item.state == STATE_PENDING
    )
    if len(candidates) < policy.min_pending_receipts:
        return _refused(REASON_INSUFFICIENT_RECEIPTS)

    # Quiet is checked against every supplied receipt fact, not only pending
    # ones, so the refusal reason refers to receipts generally.
    latest_capture = max(item.captured_at_seconds for item in receipts)
    if now - latest_capture < policy.quiet_seconds:
        return _refused(REASON_NOT_QUIET)

    if last is not None and now - last < policy.cooldown_seconds:
        return _refused(REASON_COOLDOWN)

    ordered = sorted(
        candidates,
        key=lambda item: (
            item.captured_at_seconds,
            item.input_id,
            item.digest,
        ),
    )
    selected: list[SelectedInput] = []
    total_bytes = 0
    total_tokens = 0
    for item in ordered:
        if len(selected) >= policy.max_inputs:
            break
        if item.size_bytes > policy.max_input_bytes - total_bytes:
            continue
        if item.estimated_tokens > policy.max_estimated_tokens - total_tokens:
            continue
        selected.append(
            SelectedInput(
                input_id=item.input_id,
                digest=item.digest,
                captured_at_seconds=item.captured_at_seconds,
                size_bytes=item.size_bytes,
                estimated_tokens=item.estimated_tokens,
            )
        )
        total_bytes += item.size_bytes
        total_tokens += item.estimated_tokens

    if len(selected) < policy.min_pending_receipts:
        return _refused(REASON_BUDGET)

    return AdmissionDecision(
        admitted=True,
        reason="",
        selected=tuple(selected),
        total_bytes=total_bytes,
        estimated_tokens=total_tokens,
        deadline_seconds=policy.deadline_seconds,
        remaining_pending=len(candidates) - len(selected),
    )

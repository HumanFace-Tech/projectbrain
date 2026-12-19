"""Fail-closed intake hold for captured material (add-sensitivity-gate 1.1).

This module wires the bounded sensitivity primitives onto one route: the
capture route, which writes an operator-approved summary into the shared
knowledge inbox. Detected sensitive categories and uncertain or failed scans
hold the capture instead of writing it, so material that matches a category
and material whose sensitivity cannot be determined never reach the shared
knowledge path automatically.

The hold reasons and category names are fixed strings. Matched text is never
returned, logged, or written into a record, and a refusal never echoes the
captured material.

The scanned fields are the prose fields of a capture: summary, rationale,
claim status, receipt kind and provenance. Evidence paths are not prose: they
are validated separately as safe relative paths, and a path segment that
reads like a category word is not treated as sensitive content.

A capture with no detected category is written. That is not a safety finding.
The scanner cannot certify that content is safe, and the operator's own
explicit summary remains the basis for the receipt. The hold does not replace
human review of material that reaches a shelf, and it does not cover legacy
receipt admission, curation selection, private archival, publication or
native harness invocation.
"""

from __future__ import annotations

from dataclasses import dataclass

from . import sensitivity

__all__ = [
    "SENSITIVE_HOLD_REASON",
    "UNCERTAIN_HOLD_REASON",
    "IntakeHold",
    "capture_hold",
]

SENSITIVE_HOLD_REASON = "capture held: sensitive content requires private review"
UNCERTAIN_HOLD_REASON = (
    "capture held: sensitivity could not be determined; requires private review"
)


@dataclass(frozen=True)
class IntakeHold:
    """One content-free intake decision."""

    held: bool
    reason: str = ""
    categories: tuple[str, ...] = ()
    uncertain: bool = False

    def message(self) -> str:
        """Return the operator-facing refusal without any captured content."""
        if not self.held:
            return ""
        if self.categories:
            return f"{self.reason} [{', '.join(self.categories)}]"
        return self.reason

    def manifest(self) -> dict[str, object]:
        return {
            "held": self.held,
            "reason": self.reason,
            "categories": list(self.categories),
            "uncertain": self.uncertain,
            "authorized": False,
        }


def capture_hold(fields: object) -> IntakeHold:
    """Hold captured material when a category is detected or the scan is uncertain.

    ``fields`` holds the decoded prose values of one capture. An absent
    optional field is omitted, so a missing value is not an uncertain scan.
    Any failure of the bounded scanner is reported as uncertainty, and
    uncertainty holds.
    """
    if isinstance(fields, str):
        values: list[object] = [fields]
    elif fields is None or isinstance(fields, (bytes, bytearray)):
        return IntakeHold(True, UNCERTAIN_HOLD_REASON, (), True)
    else:
        try:
            values = [value for value in fields if value is not None]  # type: ignore[union-attr]
        except TypeError:
            return IntakeHold(True, UNCERTAIN_HOLD_REASON, (), True)
    result = sensitivity.assess_fields(values)
    if result.uncertain:
        return IntakeHold(
            True, UNCERTAIN_HOLD_REASON, tuple(result.categories), True
        )
    if result.categories:
        return IntakeHold(
            True, SENSITIVE_HOLD_REASON, tuple(result.categories), False
        )
    return IntakeHold(False)

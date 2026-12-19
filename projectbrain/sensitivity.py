"""Additive bounded sensitivity scanner primitives (add-sensitivity-gate 1.1).

This module is a standalone heuristic scanner, not a complete sensitivity
gate and not an authorization. It does not alter existing capture, inbox,
staging, curation, or publication paths. Every result requires human review:
a match reports categories, an uncertain or failed scan reports uncertainty,
and a no-match result is still unreviewed and cannot certify safety or
anonymity. Callers must not treat any result as approval to share content.

Results contain only fixed category names and reasons. Matched text is never
returned, logged, or written into a manifest.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass

__all__ = [
    "MAX_FIELDS",
    "MAX_SCAN_CHARS",
    "MAX_TOTAL_FIELD_CHARS",
    "SENSITIVE_REASON",
    "UNCERTAIN_REASON",
    "UNREVIEWED_REASON",
    "SensitivityResult",
    "assess_fields",
    "assess_text",
    "name_evaluation_detected",
]

SENSITIVE_REASON = "sensitive content requires private review"
UNCERTAIN_REASON = "sensitivity could not be determined; requires private review"
UNREVIEWED_REASON = (
    "unreviewed content is held; pattern checks cannot certify safety"
)
MAX_SCAN_CHARS = 1_000_000
MAX_TOTAL_FIELD_CHARS = 1_000_000
MAX_FIELDS = 128
MAX_NAME_MATCHES = 500

_CATEGORY_PATTERNS: tuple[tuple[str, tuple[re.Pattern[str], ...]], ...] = (
    (
        "personnel_performance",
        (
            re.compile(
                r"\bperformance\s+(?:review|evaluation|rating|appraisal|"
                r"improvement\s+plan|concerns?)\b",
                re.IGNORECASE,
            ),
            re.compile(r"\bunderperform(?:s|ed|ing|er)?\b", re.IGNORECASE),
            re.compile(
                r"\b(?:top|low|best|weak|strong|poor)\s+performer\b",
                re.IGNORECASE,
            ),
            re.compile(
                r"\b(?:meets|exceeds|below|above|fails?\s+to\s+meet)\s+"
                r"expectations\b",
                re.IGNORECASE,
            ),
            re.compile(r"\bneeds\s+improvement\b", re.IGNORECASE),
            re.compile(r"\bdisciplinary\b", re.IGNORECASE),
            re.compile(r"\bwritten\s+warning\b", re.IGNORECASE),
            re.compile(r"\b(?:was|were|got|being|is)\s+fired\b", re.IGNORECASE),
            re.compile(
                r"\b(?:was|were)\s+terminated\s+from\b", re.IGNORECASE
            ),
            re.compile(
                r"\btermination\s+(?:of\s+employment|letter|meeting|notice|"
                r"decision)\b",
                re.IGNORECASE,
            ),
            re.compile(r"\b(?:promoted|demoted)\b", re.IGNORECASE),
            re.compile(r"\bprobationary\s+period\b", re.IGNORECASE),
            re.compile(r"\b(?:annual|employee)\s+review\b", re.IGNORECASE),
            re.compile(r"\b(?:resignation|resigned|layoffs?)\b", re.IGNORECASE),
        ),
    ),
    (
        "compensation",
        (
            re.compile(r"\b(?:salary|salaries|wages?|payroll)\b", re.IGNORECASE),
            re.compile(r"\bcompensation\b", re.IGNORECASE),
            re.compile(r"\bstipend\b", re.IGNORECASE),
            re.compile(r"\bbonus(?:es)?\b", re.IGNORECASE),
            re.compile(r"\bseverance\b", re.IGNORECASE),
            re.compile(
                r"\b(?:equity|stock)\s+(?:grant|award|options?|compensation)\b",
                re.IGNORECASE,
            ),
            re.compile(r"\brsus?\b", re.IGNORECASE),
            re.compile(
                r"\bpay\s+(?:raise|rate|band|grade|scale)\b", re.IGNORECASE
            ),
            re.compile(
                r"\b(?:hourly|annual)\s+(?:salary|pay|wage|rate)\b",
                re.IGNORECASE,
            ),
            re.compile(r"\bbenefits\s+package\b", re.IGNORECASE),
        ),
    ),
    (
        "legal",
        (
            re.compile(r"\blegal\b", re.IGNORECASE),
            re.compile(
                r"\b(?:lawsuit|litigation|litigate|plaintiff|defendant|"
                r"subpoena|injunction|deposition)\b",
                re.IGNORECASE,
            ),
            re.compile(
                r"\b(?:attorney|lawyer|attorney-client\s+privilege|"
                r"legal\s+privilege)\b",
                re.IGNORECASE,
            ),
            re.compile(
                r"\b(?:settlement\s+(?:agreement|offer|terms)|"
                r"contract\s+dispute|breach\s+of\s+contract)\b",
                re.IGNORECASE,
            ),
            re.compile(
                r"\b(?:non-disclosure\s+agreement|nda)\b", re.IGNORECASE
            ),
            re.compile(
                r"\b(?:court\s+(?:order|case)|arbitration|mediation)\b",
                re.IGNORECASE,
            ),
            re.compile(
                r"\b(?:compliance|regulatory)\s+investigation\b",
                re.IGNORECASE,
            ),
        ),
    ),
    (
        "health",
        (
            re.compile(
                r"\b(?:medical|diagnosis|diagnosed|diagnoses|prognosis|"
                r"symptoms?|medication|prescription|treatment|therapy|"
                r"therapist|psychiatri(?:c|st)|surgery|hospitalized|"
                r"physician)\b",
                re.IGNORECASE,
            ),
            re.compile(
                r"\b(?:mental\s+health|chronic\s+illness|disability|"
                r"pregnan(?:cy|t)|sick\s+leave|medical\s+leave|"
                r"leave\s+of\s+absence)\b",
                re.IGNORECASE,
            ),
            re.compile(
                r"\bhealth\s+(?:condition|record|status|issue|leave|"
                r"insurance)\b",
                re.IGNORECASE,
            ),
            re.compile(
                r"\b(?:blood\s+(?:test|pressure)|lab\s+results?|biometric)\b",
                re.IGNORECASE,
            ),
            re.compile(r"\b(?:injury|injured|illness)\b", re.IGNORECASE),
        ),
    ),
    (
        "credentials_secrets",
        (
            re.compile(
                r"\b(?:password|passwd|passphrase|passcode)\b", re.IGNORECASE
            ),
            re.compile(
                r"\b(?:api\s*key|secret\s+key|private\s+key|client\s+secret|"
                r"shared\s+secret|access\s+token|auth(?:entication)?\s+token|"
                r"refresh\s+token|bearer\s+token|session\s+token|api\s+token)\b",
                re.IGNORECASE,
            ),
            re.compile(r"\bcredentials?\b", re.IGNORECASE),
            re.compile(
                r"\bBEGIN\s+(?:[A-Z]+\s+)?PRIVATE\s+KEY\b", re.IGNORECASE
            ),
            re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"),
            re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
            re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
            re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
            re.compile(
                r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\."
                r"[A-Za-z0-9_-]{10,}\b"
            ),
            re.compile(
                r"\b(?:authorization|bearer)\s*:\s*\S+", re.IGNORECASE
            ),
        ),
    ),
    (
        "customer_personal_data",
        (
            re.compile(
                r"\b(?:customer|client|patient|employee)\s+(?:names?|emails?|"
                r"phones?|address(?:es)?|contacts?|records?|accounts?|data|"
                r"details|list)\b",
                re.IGNORECASE,
            ),
            re.compile(
                r"\b(?:social\s+security|ssn|date\s+of\s+birth|dob|"
                r"passport\s+number|driver'?s\s+licen[cs]e|national\s+id|"
                r"tax\s+id|home\s+address|bank\s+account|credit\s+card|"
                r"debit\s+card|personal\s+(?:email|phone|address|data|"
                r"information|details))\b",
                re.IGNORECASE,
            ),
            re.compile(
                r"\b(?:phone|mobile|tel|telephone|cell)\s*(?:number|no\.?|#)?"
                r"\s*[:=]?\s*\+?\d[\d() .-]{6,}\d",
                re.IGNORECASE,
            ),
            re.compile(
                r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"
            ),
        ),
    ),
    (
        "confidentiality",
        (
            re.compile(
                r"\b(?:confidential|do\s+not\s+share|not\s+for\s+sharing|"
                r"internal\s+use\s+only|internal\s+only|off\s+the\s+record|"
                r"sensitive\s+(?:data|information|content|material|details|"
                r"issue|matter))\b",
                re.IGNORECASE,
            ),
        ),
    ),
)

_NAME_PATTERN = re.compile(
    r"\b[A-Z][a-z]+(?:\s+[A-Z][a-z]+){1,2}\b"
)
_EVALUATION_PATTERN = re.compile(
    r"\b(?:underperform(?:s|ed|ing)?|overperform(?:s|ed|ing)?|"
    r"(?:poor|weak|strong|excellent|outstanding|stellar|unsatisfactory|"
    r"exceptional|top|low)\s+(?:performer|performance|rating|review)|"
    r"(?:meets|exceeds|below|above|fails?\s+to\s+meet)\s+expectations|"
    r"needs\s+improvement|performance\s+(?:reviews?|evaluations?|"
    r"appraisals?|ratings?|issues?|concerns?|problems?|"
    r"improvement\s+plan)|"
    r"(?:annual|employee)\s+review|"
    r"(?:was|were|got|being|is)\s+(?:fired|terminated|demoted|promoted)|"
    r"written\s+warning|disciplinary|probationary|"
    r"incompetent|lazy|unreliable|dishonest|abrasive|insubordinate|"
    r"(?:rating|rated)\s*(?:of|=|:|is|was)?\s*\d(?:\.\d+)?"
    r"(?:\s*(?:/|out\s+of)\s*\d+)?)\b",
    re.IGNORECASE,
)
_UNCERTAIN_PATTERN = re.compile(
    r"\b(?:not\s+sure\s+(?:if|whether)|unclear\s+(?:if|whether)|"
    r"cannot\s+determine|can't\s+determine|unknown\s+sensitivity|"
    r"maybe\s+sensitive|might\s+be\s+sensitive|may\s+be\s+sensitive|"
    r"possibly\s+sensitive)\b",
    re.IGNORECASE,
)
_NAME_WINDOW = 160


class _ScanLimitExceeded(Exception):
    pass


@dataclass(frozen=True)
class SensitivityResult:
    held: bool
    reason: str = ""
    categories: tuple[str, ...] = ()
    uncertain: bool = False

    @property
    def requires_review(self) -> bool:
        return True

    def manifest(self) -> dict[str, object]:
        return {
            "held": self.held,
            "requires_review": self.requires_review,
            "authorized": False,
            "reason": self.reason,
            "categories": list(self.categories),
            "uncertain": self.uncertain,
        }


def _name_evaluation(text: str) -> bool:
    for matches, match in enumerate(_NAME_PATTERN.finditer(text), start=1):
        if matches > MAX_NAME_MATCHES:
            raise _ScanLimitExceeded
        start = max(0, match.start() - _NAME_WINDOW)
        end = min(len(text), match.end() + _NAME_WINDOW)
        if _EVALUATION_PATTERN.search(text[start:end]):
            return True
    return False


def _combined_result(
    categories: list[str], uncertain: bool
) -> SensitivityResult:
    if uncertain:
        return SensitivityResult(
            True, UNCERTAIN_REASON, tuple(categories), True
        )
    if categories:
        return SensitivityResult(
            True, SENSITIVE_REASON, tuple(categories), False
        )
    return SensitivityResult(True, UNREVIEWED_REASON, (), False)


def _assess_one(text: object) -> SensitivityResult:
    if not isinstance(text, str):
        return SensitivityResult(True, UNCERTAIN_REASON, (), True)
    if len(text) > MAX_SCAN_CHARS:
        return SensitivityResult(True, UNCERTAIN_REASON, (), True)
    categories: list[str] = []
    try:
        for category, patterns in _CATEGORY_PATTERNS:
            if any(pattern.search(text) for pattern in patterns):
                categories.append(category)
        if _name_evaluation(text):
            categories.append("name_evaluation")
        if _UNCERTAIN_PATTERN.search(text):
            return SensitivityResult(
                True, UNCERTAIN_REASON, tuple(categories), True
            )
    except Exception:  # noqa: BLE001 - fail closed on scanner failure
        return SensitivityResult(
            True, UNCERTAIN_REASON, tuple(categories), True
        )
    if categories:
        return SensitivityResult(True, SENSITIVE_REASON, tuple(categories), False)
    return SensitivityResult(True, UNREVIEWED_REASON, (), False)


def name_evaluation_detected(text: object) -> bool:
    """Report whether a person's name appears next to evaluation language.

    Fails closed: a value that is not bounded text, or a scan failure, is
    reported as a detection instead of as a clean result.
    """
    if not isinstance(text, str) or len(text) > MAX_SCAN_CHARS:
        return True
    try:
        return _name_evaluation(text)
    except Exception:  # noqa: BLE001 - fail closed on scanner failure
        return True


def assess_text(text: object) -> SensitivityResult:
    """Hold text unless a human review explicitly releases it.

    This bounded scanner never returns a safe result: detected categories and
    uncertainty use their fixed reasons, and unmatched text is still held as
    unreviewed because pattern checks cannot certify absence of sensitivity.
    """
    return _assess_one(text)


def assess_fields(fields: object) -> SensitivityResult:
    """Assess decoded field values independently and combine their findings.

    Callers pass decoded field strings, not only their serialized Markdown or
    JSON representation, so escaped newlines and quotes cannot hide a match.
    Iteration is bounded by field count and aggregate characters, mappings and
    non-text values fail closed, and any iteration exception becomes fixed
    uncertainty without leaking the exception text. Detected categories and
    uncertainty are both preserved in a mixed result.
    """
    if isinstance(fields, str):
        return _assess_one(fields)
    if isinstance(fields, (bytes, bytearray, Mapping)):
        return SensitivityResult(True, UNCERTAIN_REASON, (), True)
    try:
        iterator = iter(fields)  # type: ignore[arg-type]
    except Exception:  # noqa: BLE001 - fail closed on custom iterators
        return SensitivityResult(True, UNCERTAIN_REASON, (), True)
    categories: list[str] = []
    uncertain = False
    total_chars = 0
    count = 0
    while True:
        try:
            value = next(iterator)
        except StopIteration:
            break
        except Exception:  # noqa: BLE001 - fail closed on iteration failure
            return _combined_result(categories, True)
        count += 1
        if count > MAX_FIELDS:
            return _combined_result(categories, True)
        if not isinstance(value, str):
            uncertain = True
            continue
        if (
            len(value) > MAX_SCAN_CHARS
            or total_chars + len(value) > MAX_TOTAL_FIELD_CHARS
        ):
            return _combined_result(categories, True)
        total_chars += len(value)
        result = _assess_one(value)
        if result.uncertain:
            uncertain = True
        for category in result.categories:
            if category not in categories:
                categories.append(category)
    return _combined_result(categories, uncertain)

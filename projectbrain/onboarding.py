"""Display-only optional guidance for receipts and curation.

The text is copyable into project or global agent instructions. Printing it
never reads or writes instruction files or follows their symlinks, and it does
not promise an unavailable worker route.
"""

from __future__ import annotations

GUIDANCE_LINES: tuple[str, ...] = (
    "Optional Project Brain guidance for project or global agent instructions",
    "(copy if useful; no AGENTS.md, CLAUDE.md, or symlink was changed):",
    "  - Receipts (only with this project's documented operator opt-in): write",
    "    scoped, non-sensitive receipts with `pb capture` from the current task;",
    "    ask before sensitive, uncertain, or out-of-scope content. Receipt opt-in",
    "    is not curation or worker opt-in;",
    "    capture alone neither dispatches nor authorizes curation.",
    "  - Worker: automatic worker dispatch is unavailable in this release.",
    "    Manual fallback for supported CLI harnesses: preview `pb curate inbox`",
    "    (global `--root`: `pb --root . curate inbox`); a run needs separate",
    "    approval and `--run`.",
)


def guidance_lines() -> tuple[str, ...]:
    return GUIDANCE_LINES


def guidance_text() -> str:
    return "\n".join(guidance_lines())

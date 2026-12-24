"""Small terminal styling helpers for readable CLI output.

Colour is opt-in by terminal: it is used only on an interactive stdout, and
`NO_COLOR` disables it. `FORCE_COLOR` or `CLICOLOR_FORCE` can force colour for
logs or tests. Values derived from repository content must already be escaped
before they are passed to `paint`; styling only adds trusted ANSI sequences.
"""

from __future__ import annotations

import os
import sys
from typing import TextIO

RESET = "\x1b[0m"
CODES = {
    "bold": "\x1b[1m",
    "dim": "\x1b[2m",
    "red": "\x1b[31m",
    "green": "\x1b[32m",
    "yellow": "\x1b[33m",
    "blue": "\x1b[34m",
    "magenta": "\x1b[35m",
    "cyan": "\x1b[36m",
}


def color_enabled(stream: TextIO | None = None) -> bool:
    if os.environ.get("NO_COLOR"):
        return False
    force = os.environ.get("FORCE_COLOR") or os.environ.get("CLICOLOR_FORCE")
    if force:
        return force != "0"
    target = stream if stream is not None else sys.stdout
    try:
        return bool(target.isatty())
    except (AttributeError, ValueError):
        return False


def paint(text: str, *styles: str, stream: TextIO | None = None) -> str:
    if not styles or not color_enabled(stream):
        return text
    prefix = "".join(CODES[style] for style in styles if style in CODES)
    if not prefix:
        return text
    return f"{prefix}{text}{RESET}"

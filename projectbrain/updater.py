from __future__ import annotations

import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from . import __version__
from .errors import ProjectBrainError
from .installer import literal_text

UPSTREAM_SOURCE = "git+https://github.com/HumanFace-Tech/projectbrain@main"
UV_RECEIPT_NAME = "uv-receipt.toml"


@dataclass(frozen=True)
class UpdatePlan:
    source: str
    uv: str
    argv: list[str]
    current_version: str


def uv_receipt_path() -> Path:
    """Return the uv-tool receipt path for the active Python environment."""
    return Path(sys.prefix) / UV_RECEIPT_NAME


def is_uv_tool_install() -> bool:
    """Report whether the active environment was created by ``uv tool install``."""
    try:
        return uv_receipt_path().is_file()
    except OSError:
        return False


def find_uv() -> str:
    """Locate the uv executable without running it."""
    uv = shutil.which("uv")
    if uv is None:
        raise ProjectBrainError(
            "uv executable not found on PATH; install uv to update this Project Brain installation"
        )
    return uv


def validate_source(source: str) -> str:
    """Reject an empty or option-like update source."""
    if not source.strip():
        raise ProjectBrainError("update source must not be empty")
    if source.startswith("-"):
        raise ProjectBrainError(
            "update source must not start with '-'; pass a package or Git source"
        )
    if "\x00" in source:
        raise ProjectBrainError("update source must not contain a NUL byte")
    return source


def update_plan(source: str = UPSTREAM_SOURCE) -> UpdatePlan:
    """Build the exact uv command that would update a uv-tool installation."""
    if not is_uv_tool_install():
        raise ProjectBrainError(
            "this installation is not a uv tool (no "
            f"{UV_RECEIPT_NAME} in {literal_text(sys.prefix)}); "
            "pb update only supports installations created with `uv tool install`. "
            "Update a source checkout with Git or replace the PEX artifact manually."
        )
    uv = find_uv()
    validated = validate_source(source)
    argv = [uv, "tool", "install", "--force", "--reinstall", validated]
    return UpdatePlan(
        source=validated,
        uv=uv,
        argv=argv,
        current_version=__version__,
    )


def update_preview(plan: UpdatePlan) -> list[str]:
    """Render preview lines with control characters and formatting escaped."""
    return [
        f"Current version: {literal_text(plan.current_version)}",
        f"Target source: {literal_text(plan.source)}",
        f"Update command: {literal_text(shlex.join(plan.argv))}",
    ]


def apply_update(plan: UpdatePlan) -> None:
    """Run uv directly, without a shell, and reject a non-zero exit status."""
    try:
        result = subprocess.run(plan.argv, shell=False, check=False)
    except FileNotFoundError as exc:
        raise ProjectBrainError(
            f"uv executable disappeared before the update ran: {literal_text(plan.uv)}"
        ) from exc
    except OSError as exc:
        raise ProjectBrainError(f"could not run uv update command: {exc}") from exc
    if result.returncode != 0:
        raise ProjectBrainError(
            f"uv update command failed with exit code {result.returncode}"
        )

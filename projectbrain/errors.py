from __future__ import annotations

import os
import subprocess
from pathlib import Path

__all__ = ["NotAGitRepository", "ProjectBrainError", "git_root", "git_run"]


class ProjectBrainError(Exception):
    pass


class NotAGitRepository(ProjectBrainError):
    pass


def git_run(args: list[str], cwd: Path) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError as exc:
        raise ProjectBrainError("git executable not found on PATH") from exc
    return proc.returncode, proc.stdout.rstrip("\n"), proc.stderr.strip()


def git_root(start: Path) -> Path:
    start = Path(start).expanduser()
    if not start.exists():
        raise NotAGitRepository(f"path does not exist: {start}")
    probe = start if start.is_dir() else start.parent
    code, out, _ = git_run(["rev-parse", "--show-toplevel"], probe)
    if code != 0 or not out:
        raise NotAGitRepository(f"not inside a Git repository: {start}")
    return Path(os.path.realpath(out))

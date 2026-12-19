from __future__ import annotations

import os
import subprocess
from pathlib import Path

__all__ = [
    "GIT_TIMEOUT_SECONDS",
    "NotAGitRepository",
    "ProjectBrainError",
    "git_environment",
    "git_root",
    "git_run",
]

GIT_TIMEOUT_SECONDS = 15.0

_GIT_REDIRECT_VARS = frozenset({
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_ASKPASS",
    "GIT_CEILING_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_DIR",
    "GIT_DISCOVERY_ACROSS_FILESYSTEM",
    "GIT_EXEC_PATH",
    "GIT_GRAFT_FILE",
    "GIT_INDEX_FILE",
    "GIT_NAMESPACE",
    "GIT_NO_REPLACE_OBJECTS",
    "GIT_OBJECT_DIRECTORY",
    "GIT_REPLACE_REF_BASE",
    "GIT_SHALLOW_FILE",
    "GIT_WORK_TREE",
    "SSH_ASKPASS",
})


class ProjectBrainError(Exception):
    pass


class NotAGitRepository(ProjectBrainError):
    pass


def git_environment() -> dict[str, str]:
    """Return a Git environment that ignores ambient redirection and injection.

    The ambient environment is copied, so no process-global environment is
    changed. Every ``GIT_CONFIG_*`` variable is removed: the
    ``GIT_CONFIG_COUNT``/``GIT_CONFIG_KEY_*``/``GIT_CONFIG_VALUE_*`` and
    ``GIT_CONFIG_PARAMETERS`` families inject configuration values into every
    Git command, and ``GIT_CONFIG_GLOBAL``/``GIT_CONFIG_SYSTEM`` redirect the
    configuration files that are read. Global and system configuration from
    their default locations stay in effect, so a project that relies on a
    global ignore file keeps working.

    The variables that redirect Git at another repository, index or object
    store are removed as well, and the credential helpers that execute a
    program are removed, so an ambient ``GIT_ASKPASS`` cannot run one.
    """
    environment = {
        key: value
        for key, value in os.environ.items()
        if key not in _GIT_REDIRECT_VARS
        and not key.startswith("GIT_CONFIG_")
    }
    environment.update({
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_TERMINAL_PROMPT": "0",
        "LC_ALL": "C",
    })
    return environment


def git_run(args: list[str], cwd: Path) -> tuple[int, str, str]:
    """Run one Git command without ambient redirection or injection.

    The command runs with a copy of the ambient environment in which the
    variables that redirect Git or inject configuration are removed, and
    ``core.fsmonitor`` is disabled on the command line, so a hook that a
    global or repository configuration names is never executed by a status
    call. The value that disables it is empty rather than ``false``:
    Git 2.35.1 and earlier read the boolean values ``true`` and ``false``
    as hook pathnames and would run a hook named ``false``. The output is
    decoded with surrogate escapes, so a path that is not valid UTF-8 is
    reported instead of raising, and a command that runs longer than
    :data:`GIT_TIMEOUT_SECONDS` fails with a controlled error.
    """
    try:
        proc = subprocess.run(
            ["git", "-c", "core.fsmonitor=", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="surrogateescape",
            check=False,
            timeout=GIT_TIMEOUT_SECONDS,
            env=git_environment(),
        )
    except FileNotFoundError as exc:
        raise ProjectBrainError("git executable not found on PATH") from exc
    except subprocess.TimeoutExpired as exc:
        raise ProjectBrainError(
            f"git {args[0] if args else 'command'} timed out after "
            f"{GIT_TIMEOUT_SECONDS:g}s"
        ) from exc
    except OSError as exc:
        raise ProjectBrainError("git command failed") from exc
    return proc.returncode, proc.stdout.rstrip("\n"), proc.stderr.strip()


def git_root(start: Path) -> Path:
    """Return the Git worktree root that contains the requested path.

    The lookup runs with a copy of the ambient environment from which the
    variables that redirect Git at another repository are removed, so the
    repository that is found is the one that contains the requested path.
    The requested entry is resolved before the probe runs, so a symlinked
    entry cannot move the lookup into another repository, and the reported
    root has to contain both the resolved entry and the directory that holds
    it. The root is looked up a second time, so a repository that is
    redirected or replaced while it is inspected is refused instead of
    reported.
    """
    try:
        start = Path(start).expanduser()
    except RuntimeError as exc:
        raise NotAGitRepository(f"path does not exist: {start}") from exc
    if not start.exists():
        raise NotAGitRepository(f"path does not exist: {start}")
    resolved = Path(os.path.realpath(start))
    if resolved.is_dir():
        probe = resolved
        holder = resolved
    else:
        probe = resolved.parent
        holder = Path(os.path.realpath(start.parent))
    code, out, _ = git_run(["rev-parse", "--show-toplevel"], probe)
    if code != 0 or not out:
        raise NotAGitRepository(f"not inside a Git repository: {start}")
    root = Path(os.path.realpath(out))
    if not _contains(root, resolved) or not _contains(root, holder):
        raise NotAGitRepository(
            f"path is not inside the Git repository it resolves to: {start}"
        )
    code, again, _ = git_run(["rev-parse", "--show-toplevel"], probe)
    if code != 0 or not again or Path(os.path.realpath(again)) != root:
        raise NotAGitRepository(
            f"Git repository changed while it was inspected: {start}"
        )
    return root


def _contains(root: Path, target: Path) -> bool:
    """Report whether a resolved path is the root itself or below it."""
    return root == target or root in target.parents

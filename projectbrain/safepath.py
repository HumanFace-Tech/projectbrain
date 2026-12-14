from __future__ import annotations

import os
from pathlib import Path, PurePosixPath

from .errors import ProjectBrainError

__all__ = [
    "is_symlink",
    "path_is_escaping",
    "resolve_within",
    "safe_relative",
]


def path_is_escaping(candidate: str) -> bool:
    if not candidate:
        return True
    if candidate.startswith(("/", "\\")):
        return True
    if len(candidate) > 1 and candidate[1] == ":":
        return True
    if any(ord(c) < 32 or ord(c) == 127 for c in candidate):
        return True
    parts = PurePosixPath(candidate.replace("\\", "/")).parts
    return ".." in parts


def safe_relative(candidate: str, field: str = "path") -> Path:
    if path_is_escaping(candidate):
        raise ProjectBrainError(f"{field} escapes the repository root: {candidate!r}")
    text = candidate.replace("\\", "/").strip("/")
    if not text:
        raise ProjectBrainError(f"{field} must not be empty")
    return Path(*PurePosixPath(text).parts)


def is_symlink(path: Path) -> bool:
    return path.is_symlink()


def resolve_within(root: Path, candidate: Path) -> Path:
    root_resolved = Path(os.path.realpath(root))
    candidate_resolved = Path(os.path.realpath(candidate))
    try:
        candidate_resolved.relative_to(root_resolved)
    except ValueError as exc:
        raise ProjectBrainError(
            f"path escapes the repository root: {candidate}"
        ) from exc
    return candidate_resolved


def reject_symlinks(path: Path) -> None:
    for part in [path, *path.parents]:
        if part.is_symlink():
            raise ProjectBrainError(f"symlink is unsafe: {part}")


def preflight_file(path: Path) -> None:
    reject_symlinks(path)
    if path.exists() and not path.is_file():
        raise ProjectBrainError(f"expected a regular file: {path}")
    for parent in path.parents:
        if parent.exists() and not parent.is_dir():
            raise ProjectBrainError(f"expected a directory: {parent}")


def create_file(path: Path, content: bytes) -> bool:
    preflight_file(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with path.open("xb") as stream:
            stream.write(content)
    except FileExistsError:
        raise ProjectBrainError(f"file appeared during creation: {path}") from None
    return True

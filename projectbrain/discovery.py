"""Bounded, ignore-aware documentation-first discovery (PB-005).

The scanner is deterministic and reads no file content. It produces a compact
candidate map: canonical root documentation, known specification conventions,
and root folders whose eligible files are strictly more than 80% Markdown or
text.

Documentation density is not confidence, not ownership evidence, and never a
reason to include every descendant of a candidate folder. Every candidate still
needs an ownership and scope check before it is used.
"""

from __future__ import annotations

import os
import re
import stat as stat_module
import subprocess
from collections import Counter
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path, PurePosixPath

from .errors import ProjectBrainError
from .repository import secret_name

__all__ = [
    "Candidate",
    "DiscoveryMap",
    "FolderScan",
    "artifact_category",
    "discover_candidates",
]

DENSITY_THRESHOLD = Fraction(4, 5)
MAX_SCAN_ENTRIES = 5000
MAX_SCAN_DEPTH = 12
MAX_FILE_BYTES = 1_000_000
MAX_IGNORE_BATCH = 256
GIT_TIMEOUT_SECONDS = 15.0

BLOCKED_ALIAS_REASON = (
    "symlink target is not an eligible repository document; manual review required"
)

DOCUMENT_SUFFIXES = frozenset({".md", ".txt"})
SOURCE_SUFFIXES = frozenset({
    ".c", ".cc", ".cpp", ".cs", ".go", ".h", ".hpp", ".java", ".js", ".jsx",
    ".kt", ".php", ".py", ".rb", ".rs", ".sh", ".sql", ".ts", ".tsx",
})
CONFIG_SUFFIXES = frozenset({".cfg", ".ini", ".json", ".toml", ".yaml", ".yml"})

CONVENTION_FOLDERS = frozenset({
    ".specify", "adr", "adrs", "decision-records", "decisions", "doc", "docs",
    "documentation", "openspec", "plans", "spec", "specs", "tasks",
})

_DOCUMENT_TOKENS = {
    "adr": "adr",
    "decision": "decision",
    "decisions": "decision",
    "plan": "plan",
    "plans": "plan",
    "planning": "plan",
    "roadmap": "plan",
    "task": "tasks",
    "tasks": "tasks",
    "spec": "spec",
    "specs": "spec",
    "specification": "spec",
    "constitution": "spec",
}

EXCLUSION_REASONS = {
    ".git": "vcs",
    ".projectbrain-private": "private",
    "node_modules": "dependency",
    "dependencies": "dependency",
    "deps": "dependency",
    ".venv": "dependency",
    "venv": "dependency",
    "env": "dependency",
    ".tox": "dependency",
    "vendor": "vendor",
    "third_party": "vendor",
    "build": "generated",
    "dist": "generated",
    "out": "generated",
    "public": "generated",
    ".next": "generated",
    ".cache": "generated",
    "target": "generated",
    "coverage": "generated",
    "__pycache__": "generated",
    "secrets": "secret",
    ".secrets": "secret",
    "credentials": "secret",
    ".ssh": "secret",
    ".aws": "secret",
    ".gnupg": "secret",
}


@dataclass(frozen=True)
class FolderScan:
    """Density evidence for one root folder."""

    path: str
    numerator: int
    denominator: int
    ratio: float | None
    state: str
    reason: str


@dataclass(frozen=True)
class Candidate:
    """One reviewable location. Not a claim about ownership."""

    path: str
    kind: str
    category: str
    classes: tuple[str, ...]
    numerator: int | None = None
    denominator: int | None = None
    ratio: float | None = None
    state: str = "candidate"
    reason: str = ""
    resolved: str | None = None


@dataclass(frozen=True)
class DiscoveryMap:
    """Compact candidate source map for review."""

    root: str
    candidates: tuple[Candidate, ...]
    folders: tuple[FolderScan, ...]
    exclusions: dict[str, int] = field(default_factory=dict)
    unreadable: tuple[str, ...] = ()
    complete: bool = True
    truncated: bool = False
    reason: str = ""
    bounds: dict[str, int] = field(default_factory=dict)


def artifact_category(relative_path: str) -> str | None:
    """Classify one path by suffix only.

    Location never changes the category, so a JavaScript file under `docs/` is
    not documentation. The result is a suffix heuristic, not a claim that a
    documentation example is an implementation source; that needs review.
    """
    suffix = PurePosixPath(relative_path).suffix.lower()
    if suffix in DOCUMENT_SUFFIXES:
        return "document"
    if suffix in SOURCE_SUFFIXES:
        return "source"
    if suffix in CONFIG_SUFFIXES:
        return "config"
    return None


def discover_candidates(root: Path) -> DiscoveryMap:
    """Scan `root` and return the compact candidate map.

    All reported paths are relative to `root` and use `/` separators.
    """
    root = Path(os.path.realpath(root))
    if not root.is_dir():
        raise ProjectBrainError(f"discovery root is not a directory: {root}")
    if not os.access(root, os.R_OK | os.X_OK):
        return _unscannable(root)
    worktree = _worktree(root)
    exclusions: Counter[str] = Counter()
    unreadable: list[Path] = []
    files: list[tuple[str, int]] = []
    root_folders: list[str] = []
    root_links: list[Path] = []
    truncated = False
    visited = 0
    root_reason = ""
    frontier: list[tuple[Path, int]] = [(root, 0)]

    while frontier and not truncated:
        dir_probes: list[tuple[Path, int, str]] = []
        file_probes: list[tuple[Path, str, str]] = []
        for base, depth in frontier:
            try:
                with os.scandir(base) as iterator:
                    entries = sorted(iterator, key=lambda entry: entry.name)
            except OSError:
                unreadable.append(base)
                if base == root:
                    root_reason = "root inaccessible"
                continue
            for entry in entries:
                visited += 1
                if visited > MAX_SCAN_ENTRIES:
                    truncated = True
                    break
                path = Path(entry.path)
                if entry.is_symlink():
                    if secret_name(entry.name):
                        exclusions["secret"] += 1
                    elif depth == 0 and _is_document_name(entry.name):
                        root_links.append(path)
                    else:
                        exclusions["symlink"] += 1
                    continue
                if entry.is_dir(follow_symlinks=False):
                    reason = EXCLUSION_REASONS.get(entry.name.lower())
                    if reason is not None:
                        exclusions[reason] += 1
                        continue
                    dir_probes.append((path, depth + 1, _relative(worktree, path)))
                elif entry.is_file(follow_symlinks=False):
                    if secret_name(entry.name):
                        exclusions["secret"] += 1
                        continue
                    file_probes.append((path, path.relative_to(root).as_posix(),
                                        _relative(worktree, path)))
            if truncated:
                break
        if truncated:
            break
        ignored = _ignored(worktree, [probe for _, _, probe in dir_probes]
                           + [probe for _, _, probe in file_probes])
        next_frontier: list[tuple[Path, int]] = []
        for path, depth, probe in dir_probes:
            if probe in ignored:
                exclusions["ignored"] += 1
                continue
            if depth > MAX_SCAN_DEPTH:
                truncated = True
                continue
            if path.parent == root:
                root_folders.append(path.name)
            next_frontier.append((path, depth))
        for path, relative, probe in file_probes:
            if probe in ignored:
                exclusions["ignored"] += 1
                continue
            try:
                size = _stat_size(path)
            except OSError:
                unreadable.append(path)
                continue
            if size is None or not os.access(path, os.R_OK):
                unreadable.append(path)
                continue
            if size > MAX_FILE_BYTES:
                exclusions["oversized"] += 1
            files.append((relative, size))
        frontier = next_frontier

    grouped: dict[str, list[tuple[str, int]]] = {}
    root_files: list[tuple[str, int]] = []
    for relative, size in files:
        if "/" not in relative:
            root_files.append((relative, size))
        else:
            grouped.setdefault(relative.split("/", 1)[0], []).append((relative, size))

    blocked_folders: set[str] = set()
    unreadable_paths: list[str] = []
    for path in unreadable:
        relative = _root_relative(root, path)
        unreadable_paths.append(relative)
        parts = relative.split("/", 1)
        if len(parts) == 2 and parts[0] in root_folders:
            blocked_folders.add(parts[0])

    folders: list[FolderScan] = []
    for folder in sorted(root_folders):
        entries = grouped.get(folder, [])
        numerator = sum(
            1 for relative, size in entries
            if size <= MAX_FILE_BYTES and _is_document_name(relative)
        )
        denominator = len(entries)
        ratio: float | None = None
        if truncated:
            state, reason = "unknown", "scan truncated"
        elif folder in blocked_folders:
            state, reason = "unknown", "inaccessible"
        elif denominator == 0:
            state, reason = "unknown", "no eligible files"
        else:
            state, reason = "complete", ""
            ratio = float(Fraction(numerator, denominator))
        folders.append(FolderScan(folder, numerator, denominator, ratio, state, reason))

    candidates: list[Candidate] = []
    for relative, size in sorted(root_files):
        if size > MAX_FILE_BYTES:
            continue
        if artifact_category(relative) != "document":
            continue
        category = _document_category(relative)
        if category is None:
            continue
        candidates.append(Candidate(relative, "file", category, ("root-document",)))
    targets = {link: _alias_target(link) for link in root_links}
    probes: list[str] = []
    for link in root_links:
        probes.append(_relative(worktree, link))
        target = targets[link]
        if target is not None and _contains(worktree, target):
            probes.append(_relative(worktree, target))
    alias_ignored = _ignored(worktree, probes)
    for link in sorted(root_links):
        relative = _root_relative(root, link)
        category = _document_category(link.name) or "document"
        resolved = _resolve_alias(link, targets[link], root, worktree, alias_ignored)
        if resolved is None:
            candidates.append(Candidate(relative, "file", category, ("root-document",),
                                        state="blocked", reason=BLOCKED_ALIAS_REASON))
        else:
            candidates.append(Candidate(relative, "file", category, ("root-document",),
                                        resolved=resolved))
    for scan in folders:
        classes: list[str] = []
        reason = ""
        if scan.state == "complete" and scan.denominator:
            if Fraction(scan.numerator, scan.denominator) > DENSITY_THRESHOLD:
                classes.append("density")
        else:
            reason = f"folder scan {scan.reason}"
        if scan.path.lower() in CONVENTION_FOLDERS:
            classes.append("convention")
            if not reason and "density" not in classes:
                reason = "documentation density below threshold"
        if not classes:
            continue
        candidates.append(Candidate(scan.path, "folder", _folder_category(scan.path),
                                    tuple(classes), scan.numerator, scan.denominator,
                                    scan.ratio, reason=reason))

    reason = root_reason
    if not reason:
        if truncated:
            reason = "scan truncated"
        elif unreadable:
            reason = "inaccessible entries"
    return DiscoveryMap(
        root=str(root),
        candidates=tuple(sorted(candidates, key=lambda candidate: candidate.path)),
        folders=tuple(folders),
        exclusions=dict(sorted(exclusions.items())),
        unreadable=tuple(sorted(unreadable_paths)),
        complete=not reason,
        truncated=truncated,
        reason=reason,
        bounds=_bounds(),
    )


def _unscannable(root: Path) -> DiscoveryMap:
    return DiscoveryMap(
        root=str(root),
        candidates=(),
        folders=(),
        unreadable=(".",),
        complete=False,
        reason="root inaccessible",
        bounds=_bounds(),
    )


def _bounds() -> dict[str, int]:
    return {"entries": MAX_SCAN_ENTRIES, "depth": MAX_SCAN_DEPTH,
            "file_bytes": MAX_FILE_BYTES}


def _stat_size(path: Path) -> int | None:
    info = path.stat()
    if not stat_module.S_ISREG(info.st_mode):
        return None
    return info.st_size


def _git(args: list[str], cwd: Path,
         payload: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
    try:
        return subprocess.run(
            ["git", *args], cwd=str(cwd), input=payload,
            capture_output=True, check=False, timeout=GIT_TIMEOUT_SECONDS,
        )
    except FileNotFoundError as exc:
        raise ProjectBrainError("git executable not found on PATH") from exc
    except subprocess.TimeoutExpired as exc:
        raise ProjectBrainError(
            f"git {args[0]} timed out after {GIT_TIMEOUT_SECONDS:g}s"
        ) from exc


def _worktree(root: Path) -> Path:
    proc = _git(["rev-parse", "--show-toplevel"], root)
    out = proc.stdout.decode("utf-8", "replace").strip()
    if proc.returncode or not out:
        raise ProjectBrainError(f"discovery requires a Git repository: {root}")
    return Path(os.path.realpath(out))


def _git_ignored(worktree: Path, paths: list[str]) -> set[str]:
    if not paths:
        return set()
    payload = b"\0".join(os.fsencode(path) for path in paths) + b"\0"
    proc = _git(["check-ignore", "--stdin", "-z"], worktree, payload)
    if proc.returncode not in (0, 1):
        detail = proc.stderr.decode("utf-8", "replace").strip()
        raise ProjectBrainError(f"git check-ignore failed: {detail}")
    return {os.fsdecode(part) for part in proc.stdout.split(b"\0") if part}


def _ignored(worktree: Path, paths: list[str]) -> set[str]:
    ignored: set[str] = set()
    for start in range(0, len(paths), MAX_IGNORE_BATCH):
        ignored |= _git_ignored(worktree, paths[start:start + MAX_IGNORE_BATCH])
    return ignored


def _alias_target(link: Path) -> Path | None:
    try:
        return Path(os.path.realpath(link, strict=True))
    except OSError:
        return None


def _resolve_alias(link: Path, target: Path | None, root: Path, worktree: Path,
                   ignored: set[str]) -> str | None:
    if target is None or _relative(worktree, link) in ignored:
        return None
    try:
        relative = target.relative_to(root)
    except ValueError:
        return None
    if not relative.parts:
        return None
    if any(EXCLUSION_REASONS.get(part.lower()) for part in relative.parts):
        return None
    if secret_name(target.name) or not _is_document_name(target.name):
        return None
    if _relative(worktree, target) in ignored:
        return None
    try:
        size = _stat_size(target)
    except OSError:
        return None
    if size is None or size > MAX_FILE_BYTES or not os.access(target, os.R_OK):
        return None
    return relative.as_posix()


def _relative(worktree: Path, path: Path) -> str:
    try:
        return path.relative_to(worktree).as_posix()
    except ValueError:
        return path.as_posix()


def _root_relative(root: Path, path: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return str(path)


def _contains(base: Path, path: Path) -> bool:
    try:
        path.relative_to(base)
    except ValueError:
        return False
    return True


def _is_document_name(name: str) -> bool:
    return PurePosixPath(name).suffix.lower() in DOCUMENT_SUFFIXES


def _document_category(name: str) -> str | None:
    if not _is_document_name(name):
        return None
    stem = PurePosixPath(name).stem.lower()
    if stem.startswith("readme"):
        return "readme"
    if stem == "agents":
        return "agents"
    if stem == "claude":
        return "claude"
    tokens = {token for token in re.split(r"[^a-z0-9]+", stem) if token}
    for token in sorted(tokens):
        if token in _DOCUMENT_TOKENS:
            return _DOCUMENT_TOKENS[token]
    return "document"


def _folder_category(name: str) -> str:
    lower = name.lower()
    if lower in {"adr", "adrs"}:
        return "adr"
    if lower in {"decision-records", "decisions"}:
        return "decision"
    if lower == "plans":
        return "plan"
    if lower == "tasks":
        return "tasks"
    if lower in {".specify", "openspec", "spec", "specs"}:
        return "spec"
    if lower in {"doc", "docs", "documentation"}:
        return "docs"
    return "folder"

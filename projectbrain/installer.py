from __future__ import annotations

import os
import shutil
import sys
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from .errors import ProjectBrainError
from .safepath import create_file, preflight_file, reject_symlinks

ASSETS = Path(__file__).parent / "assets"
HARNESSES = ("opencode", "hermes")
INSTALL_HARNESSES = ("opencode", "hermes", "claude")


@dataclass(frozen=True)
class Detection:
    harness: str
    executable: str | None
    profile: Path
    profile_exists: bool
    profile_error: str | None = None


@dataclass(frozen=True)
class InstallPlan:
    harness: str
    files: list[tuple[Path, Path]]
    requested_profile: Path
    resolved_profile: Path


FileState = Literal["identical", "missing", "differing"]
HARNESS_NAMES = {"opencode": "OpenCode", "hermes": "Hermes", "claude": "Claude Code"}


@dataclass(frozen=True)
class InstallFile:
    source: Path
    destination: Path
    state: FileState


@dataclass(frozen=True)
class InstallGroup:
    label: str
    destination: Path
    count: int
    missing: int


@dataclass(frozen=True)
class InstallSummary:
    files: tuple[InstallFile, ...]
    groups: tuple[InstallGroup, ...]

    @property
    def counts(self) -> dict[FileState, int]:
        return {state: sum(item.state == state for item in self.files)
                for state in ("identical", "missing", "differing")}

    @property
    def up_to_date(self) -> bool:
        return all(item.state == "identical" for item in self.files)


def summarize_install(plan: InstallPlan) -> InstallSummary:
    """Inspect a pinned plan without rejecting ordinary content differences."""
    check_install_paths(plan)
    files = []
    grouped: dict[str, list[InstallFile]] = {}
    for source, destination in plan.files:
        state: FileState = "missing"
        if destination.exists():
            state = "identical" if destination.read_bytes() == source.read_bytes() else "differing"
        item = InstallFile(source, destination, state)
        files.append(item)
        relative = destination.relative_to(plan.resolved_profile)
        label = (Path(*relative.parts[:2]) if relative.parts[0] == "skills"
                 else Path(relative.parts[0])).as_posix() + "/"
        grouped.setdefault(label, []).append(item)
    groups = tuple(InstallGroup(label, plan.resolved_profile / label, len(items),
                                sum(item.state == "missing" for item in items))
                   for label, items in grouped.items())
    return InstallSummary(tuple(files), groups)


def literal_text(value: object) -> str:
    return "".join(c if not unicodedata.category(c).startswith("C") else f"\\u{ord(c):04x}"
                   for c in str(value))


def literal_multiline_text(value: object) -> str:
    """Escape control characters except newlines so multi-line prompts display."""
    return "".join(
        c if (c == "\n" or not unicodedata.category(c).startswith("C"))
        else f"\\u{ord(c):04x}"
        for c in str(value)
    )


def install_preview(plan: InstallPlan, summary: InstallSummary) -> list[str]:
    """Shared status output; encoding fallback is applied by the console caller."""
    name = HARNESS_NAMES[plan.harness]
    if summary.up_to_date:
        return [f"✅ {name} is already installed and up to date — nothing to do."]
    differing = summary.counts["differing"]
    if differing:
        return [f"⚠️ {name}: {differing} installed files differ from this version.",
                *(f"  {literal_text(item.destination)}" for item in summary.files
                  if item.state == "differing"),
                "Refusing to overwrite differing files; no files will be written for this harness."]
    return [f"  {group.label} → {literal_text(group.destination)} ({group.missing} files)"
            for group in summary.groups if group.missing]


def profile_path(harness: str, home: Path | None = None) -> Path:
    if harness not in INSTALL_HARNESSES:
        raise ProjectBrainError(f"unsupported harness: {harness}")
    if home is not None:
        base = home.absolute()
        if harness == "opencode":
            return base / ".config/opencode"
        if harness == "hermes":
            return base / ".hermes"
        return base / ".claude"
    if harness == "hermes":
        return Path(os.environ.get("HERMES_HOME") or str(Path.home() / ".hermes")).expanduser().absolute()
    if harness == "claude":
        override = os.environ.get("CLAUDE_CONFIG_DIR")
        if override:
            candidate = Path(override).expanduser()
            if not candidate.is_absolute():
                raise ProjectBrainError(
                    f"CLAUDE_CONFIG_DIR must be an absolute path: {override!r}"
                )
            return candidate.absolute()
        return Path.home() / ".claude"
    override = os.environ.get("OPENCODE_CONFIG_DIR")
    if override:
        return Path(override).expanduser().absolute()
    return Path(os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")).expanduser().absolute() / "opencode"


def detect(home: Path | None = None) -> list[Detection]:
    detections: list[Detection] = []
    for harness in INSTALL_HARNESSES:
        executable = shutil.which(harness)
        try:
            profile = profile_path(harness, home)
            profile_exists = profile.is_dir()
            error = None
        except (ProjectBrainError, OSError) as exc:
            raw = os.environ.get("CLAUDE_CONFIG_DIR") if harness == "claude" else None
            profile = Path(raw) if raw else Path(".")
            profile_exists = False
            error = str(exc)
        detections.append(
            Detection(harness, executable, profile, profile_exists, error)
        )
    return detections


def resolve_profile(profile: Path) -> Path:
    """Resolve the selected root only; missing ordinary directories are allowed."""
    try:
        for part in reversed([profile, *profile.parents]):
            if part.is_symlink():
                # strict=True rejects dangling links even when their target could be created.
                if not part.resolve(strict=True).is_dir():
                    raise ProjectBrainError(f"profile link must target a directory: {part}")
            elif part.exists() and not part.is_dir():
                raise ProjectBrainError(f"expected a profile directory: {part}")
        return profile.resolve()
    except (OSError, RuntimeError) as exc:
        raise ProjectBrainError(f"cannot resolve profile directory {profile}: {exc}") from exc


def console_text(text: str) -> str:
    encoding = sys.stdout.encoding or "utf-8"
    return text.encode(encoding, errors="backslashreplace").decode(encoding)


def profile_notice(plan: InstallPlan) -> str | None:
    if Path(os.path.normpath(plan.requested_profile)) == plan.resolved_profile:
        return None
    # repr keeps path control characters inert; callers print this as plain text.
    marker = "🔗" if console_text("🔗") == "🔗" else "[linked]"
    return console_text(f"{marker} Using linked profile: {str(plan.requested_profile)!r} -> "
                        f"{str(plan.resolved_profile)!r}")


def check_profile_mapping(plan: InstallPlan) -> None:
    if resolve_profile(plan.requested_profile) != plan.resolved_profile:
        raise ProjectBrainError(f"profile target changed since preview: {plan.requested_profile}")


def install_plan(harness: str, home: Path | None = None) -> InstallPlan:
    requested_profile = profile_path(harness, home)
    profile = resolve_profile(requested_profile)
    skill = ASSETS / "skills" / "project-brain"
    if not (skill / "SKILL.md").is_file():
        raise ProjectBrainError(f"bundled skill missing: {skill / 'SKILL.md'}")
    files: list[tuple[Path, Path]] = []
    for source in sorted(skill.rglob("*")):
        reject_symlinks(source)
        if source.is_file():
            files.append((source, profile / "skills" / "project-brain" / source.relative_to(skill)))
    adapters = {
        "opencode": (
            "commands/curate.md",
            "agents/project-brain-curator.md",
            "agents/project-brain.md",
        ),
        "claude": ("skills/curate/SKILL.md", "agents/project-brain-curator.md"),
    }.get(harness, ())
    for relative in adapters:
        source = ASSETS / harness / relative
        reject_symlinks(source)
        if not source.is_file():
            raise ProjectBrainError(f"bundled adapter missing: {source}")
        files.append((source, profile / relative))
    plan = InstallPlan(harness, files, requested_profile, profile)
    check_install_paths(plan)
    return plan


def check_install_paths(plan: InstallPlan) -> None:
    check_profile_mapping(plan)
    for source, destination in plan.files:
        reject_symlinks(source)
        if not source.is_file():
            raise ProjectBrainError(f"missing asset: {source}")
        preflight_file(destination)


def preflight_install(plan: InstallPlan) -> None:
    check_install_paths(plan)
    for source, destination in plan.files:
        if destination.exists() and destination.read_bytes() != source.read_bytes():
            raise ProjectBrainError(f"refusing to overwrite differing file: {destination}")


def _ensure_private_parents(directory: Path) -> None:
    missing: list[Path] = []
    current = directory
    while not current.exists():
        missing.append(current)
        if current.parent == current:
            break
        current = current.parent
    for item in reversed(missing):
        try:
            os.mkdir(item, 0o700)
        except FileExistsError:
            continue
        os.chmod(item, 0o700)


def _create_private_file(path: Path, content: bytes) -> bool:
    preflight_file(path)
    _ensure_private_parents(path.parent)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        fd = os.open(path, flags, 0o600)
    except FileExistsError:
        raise ProjectBrainError(f"file appeared during creation: {path}") from None
    with os.fdopen(fd, "wb") as stream:
        os.fchmod(stream.fileno(), 0o600)
        stream.write(content)
    return True


def apply_install(plan: InstallPlan) -> list[Path]:
    preflight_install(plan)
    contents = [(destination, source.read_bytes()) for source, destination in plan.files]
    created = []
    for destination, content in contents:
        check_profile_mapping(plan)
        preflight_file(destination)
        if destination.exists():
            if destination.read_bytes() != content:
                raise ProjectBrainError(f"destination changed during install: {destination}")
        elif plan.harness == "claude":
            _create_private_file(destination, content)
            created.append(destination)
        else:
            create_file(destination, content)
            created.append(destination)
    return created

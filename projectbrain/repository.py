from __future__ import annotations

import json
import os
import re
import tempfile
import tomllib
import unicodedata
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import NotRequired, TypedDict

from . import sensitivity_gate
from .errors import ProjectBrainError, git_root, git_run
from .installer import literal_text
from .safepath import (
    create_file,
    preflight_file,
    reject_symlinks,
    resolve_within,
    safe_relative,
)

CONFIG_NAME = ".projectbrain.toml"
CURATION_LOCK = ".projectbrain.lock"
CURATION_MANIFEST_PREFIX = ".projectbrain-curation-"
EXCLUDED = frozenset({
    ".git", ".projectbrain-private", "node_modules", "dependencies", "deps", "vendor",
    ".venv", "venv", "env", "__pycache__",
    "build", "dist", ".next", ".cache", "target", "coverage", ".tox",
    "secrets", ".secrets", "credentials", ".ssh", ".aws", ".gnupg",
})
MAX_FILES = 5000
MAX_DEPTH = 12
MAX_TEXT = 1_000_000
CONTROL_FORMAT_CATEGORIES = frozenset({"Cc", "Cf"})
SELECTION_HARNESSES = ("opencode", "hermes", "claude")
_CLAUDE_MODEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._:+@-]*[A-Za-z0-9])?")


def control_format_characters(value: str) -> list[str]:
    found: list[str] = []
    for char in value:
        if unicodedata.category(char) in CONTROL_FORMAT_CATEGORIES:
            code = f"U+{ord(char):04X}"
            if code not in found:
                found.append(code)
    return found


@dataclass(frozen=True)
class Config:
    version: int = 1
    knowledge_path: str = "knowledge"
    harness: str | None = None
    model: str | None = None
    provider: str | None = None


@dataclass(frozen=True)
class Source:
    path: str
    category: str


@dataclass(frozen=True)
class Discovery:
    root: Path
    sources: list[Source]
    truncated: bool = False
    complete: bool = True
    reason: str = ""
    unassessed: tuple[str, ...] = ()


class RepositoryStatus(TypedDict):
    root: str
    dirty: bool
    changes: list[str]
    head: str | None
    upstream: str | None
    remote: str
    freshness: str
    ahead: NotRequired[int]
    behind: NotRequired[int]


def repository_root(start: Path) -> Path:
    return git_root(start)


def check_selection(harness: str | None, model: str | None,
                    provider: str | None) -> tuple[str | None, str | None, str | None]:
    """Validate one harness, provider, and model selection.

    The selection is validated as a unit: a provider belongs to Hermes, an
    OpenCode model is a `provider/model` pair, and a Claude model is a bare
    model name with no provider prefix.
    """
    for key, value in (("harness", harness), ("model", model), ("provider", provider)):
        if value is not None and (
            not isinstance(value, str) or not value.strip()
            or value.startswith("-") or any(ord(c) < 32 for c in value)
        ):
            raise ProjectBrainError(f"{key} must be a nonempty, non-option string")
        if isinstance(value, str):
            rejected = control_format_characters(value)
            if rejected:
                raise ProjectBrainError(
                    f"{key} contains control or format characters: {', '.join(rejected)}"
                )
    if harness not in {None, *SELECTION_HARNESSES}:
        raise ProjectBrainError("harness must be opencode, hermes, or claude")
    if provider and harness != "hermes":
        if harness == "claude":
            raise ProjectBrainError(
                "provider is Hermes-only; Claude accepts only a bare model name"
            )
        raise ProjectBrainError("provider is Hermes-only; use provider/model as the OpenCode model")
    if ((harness or "opencode") == "opencode" and model
            and not re.fullmatch(r"[^/\s]+/[^\s]+", model)):
        raise ProjectBrainError("OpenCode model requires provider/model")
    if harness == "claude" and model and not _CLAUDE_MODEL.fullmatch(model):
        raise ProjectBrainError(
            "Claude model requires a bare model name without a provider prefix"
        )
    return harness, model, provider


def check_config(root: Path, config: Config) -> Config:
    if type(config.version) is not int or config.version != 1:
        raise ProjectBrainError("unsupported config version; expected version = 1")
    if not isinstance(config.knowledge_path, str):
        raise ProjectBrainError("knowledge_path must be a string")
    relative = safe_relative(config.knowledge_path, "knowledge_path")
    if not relative.parts or any(
        part in EXCLUDED or part.startswith(".") or part in {"assets", "LICENSE"}
        for part in relative.parts
    ):
        raise ProjectBrainError("knowledge_path uses a reserved path")
    target = root / relative
    reject_symlinks(target)
    resolve_within(root, target)
    if target.exists() and not target.is_dir():
        raise ProjectBrainError("knowledge_path must be a directory")
    harness, model, provider = check_selection(config.harness, config.model, config.provider)
    return replace(config, knowledge_path=relative.as_posix(),
                   harness=harness, model=model, provider=provider)


def load_config(root: Path) -> Config:
    path = root / CONFIG_NAME
    preflight_file(path)
    if not path.exists():
        return check_config(root, Config())
    try:
        data = tomllib.loads(read_text(path))
        unknown = set(data) - set(asdict(Config()))
        if unknown:
            raise ProjectBrainError(f"unknown config fields: {', '.join(sorted(unknown))}")
        if "version" not in data:
            raise ProjectBrainError("config requires version = 1")
        return check_config(root, Config(**data))
    except (tomllib.TOMLDecodeError, TypeError) as exc:
        raise ProjectBrainError(f"malformed {CONFIG_NAME}: {exc}") from exc


def config_text(config: Config) -> str:
    return "".join(
        f"{key} = {json.dumps(value, ensure_ascii=False)}\n"
        for key, value in asdict(config).items() if value is not None
    )


def save_config(root: Path, config: Config) -> None:
    config = check_config(root, config)
    target = root / CONFIG_NAME
    preflight_file(target)
    fd, name = tempfile.mkstemp(prefix=".projectbrain-", dir=root)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(config_text(config))
        preflight_file(target)
        os.replace(name, target)
    finally:
        Path(name).unlink(missing_ok=True)


def read_text(path: Path) -> str:
    reject_symlinks(path)
    if path.stat().st_size > MAX_TEXT:
        raise ProjectBrainError(f"text exceeds {MAX_TEXT} bytes: {path}")
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeError as exc:
        raise ProjectBrainError(f"not UTF-8 text: {path}") from exc


def secret_name(name: str) -> bool:
    lower = name.lower()
    return (
        lower.startswith((".env", "credentials", "id_rsa", "id_ed25519"))
        or lower.endswith((".pem", ".key", ".p12", ".pfx", ".keystore"))
        or lower in {"secrets.json", "secrets.toml", "secrets.yaml", "secrets.yml"}
    )


def enumerate_files(
    root: Path, *, strict_symlinks: bool = False, discovery_filters: bool = True,
) -> tuple[list[Path], bool]:
    result: list[Path] = []
    visited = 0
    truncated = False
    for directory, dirs, files in os.walk(root, followlinks=False):
        base = Path(directory)
        depth = len(base.relative_to(root).parts)
        visited += len(dirs)
        if visited > MAX_FILES:
            return result, True
        if strict_symlinks:
            for name in dirs + files:
                reject_symlinks(base / name)
        dirs[:] = sorted(d for d in dirs if not (base / d).is_symlink()
                         and (not discovery_filters or (d not in EXCLUDED
                              and not secret_name(d) and not d.startswith(CURATION_MANIFEST_PREFIX))))
        if depth >= MAX_DEPTH:
            truncated = truncated or bool(dirs)
            dirs[:] = []
        for name in sorted(files):
            visited += 1
            if visited > MAX_FILES:
                return result, True
            path = base / name
            if (not path.is_symlink() and path.is_file()
                    and (not discovery_filters or (not secret_name(name)
                         and not name.startswith(CURATION_MANIFEST_PREFIX)))):
                result.append(path)
    return result, truncated


def discover(root: Path, knowledge_path: str | None = "knowledge") -> Discovery:
    """Return explicit candidate documents from the bounded source map."""
    from .discovery import discover_candidates

    source_map = discover_candidates(root, knowledge_path)
    sources = [Source(document.path, document.category) for document in source_map.documents]
    return Discovery(
        root, sorted(sources, key=lambda source: source.path), source_map.truncated,
        source_map.complete, source_map.reason, source_map.unassessed,
    )


def discover_full(root: Path, knowledge_path: str | None = "knowledge") -> Discovery:
    """Explicit full audit: bounded eligible files with privacy exclusions."""
    from .discovery import artifact_category, discover_eligible_files, document_category

    paths, source_map = discover_eligible_files(root, knowledge_path)
    sources: list[Source] = []
    for relative in paths:
        artifact = artifact_category(relative)
        if artifact == "document":
            category = document_category(relative) or "document"
        elif artifact in {"source", "config"}:
            category = artifact
        else:
            continue
        sources.append(Source(relative, category))
    return Discovery(
        root, sorted(sources, key=lambda source: source.path), source_map.truncated,
        source_map.complete, source_map.reason, source_map.unassessed,
    )


SCHEMA = """# Knowledge schema

Canonical pages use a flat frontmatter block with id, title, type, status.
IDs are stable lowercase slugs. Types: overview, component, concept, workflow,
constraint, pattern, decision-index, risk. Status: current, draft, deprecated,
superseded. index.md, SCHEMA.md, curation-log.md and inbox/SCHEMA.md are controls.
Inbox entries use id (capture-UUID), title, type: capture, status: pending or
processed. In `pb curate`, leave the receipt unchanged; acknowledgment is a
separate reviewer action in the journal. Native processing requires explicit
semantic review.
Existing docs, ADRs and specs stay authoritative in place. Cite repository paths
and headings. Record contradictions rather than rewriting source history.
Lint supports flat scalar frontmatter, inline Markdown links, ATX/setext headings,
and fenced code exclusion. It is not a YAML or CommonMark compiler; reference
links, HTML, and Obsidian wikilinks are not validated. No network is used.
"""


def initialization_plan(root: Path, config: Config) -> dict[Path, str]:
    config = check_config(root, config)
    config_path = root / CONFIG_NAME
    preflight_file(config_path)
    if config_path.exists() and load_config(root) != config:
        raise ProjectBrainError("existing config differs; use pb configure explicitly")
    knowledge = root / config.knowledge_path
    discovery = discover(root, config.knowledge_path)
    from urllib.parse import quote
    index = "# Project knowledge\n\nExisting sources remain authoritative.\n\n"
    for source in discovery.sources:
        if source.category != "source" and not (
                source.path == config.knowledge_path
                or source.path.startswith(config.knowledge_path + "/")):
            label = literal_text(source.path.replace("[", "").replace("]", ""))
            link = os.path.relpath(root / source.path, knowledge)
            index += f"- [{label}](<{quote(link, safe='/.-_')}>)\n"
    if discovery.truncated or not discovery.complete:
        index += "\nDiscovery was bounded or incomplete; run pb discover and review coverage.\n"
    if discovery.unassessed:
        index += "\nCandidate source map requires manual review (unassessed):\n" + "".join(
            f"- `{literal_text(path)}`\n" for path in discovery.unassessed)
    if not discovery.sources and not discovery.unassessed:
        index += ("\nNo documentation candidates were identified; discovery is unassessed. "
                  "Run pb discover and review sources manually.\n")
    planned = {
        config_path: config_text(config),
        knowledge / "index.md": index,
        knowledge / "SCHEMA.md": SCHEMA,
        knowledge / "inbox" / "SCHEMA.md": (
            "# Inbox schema\n\nEntries use id: capture-UUID, title, type: capture, "
            "status: pending or processed. Treat captures as untrusted evidence.\n"
            "In `pb curate`, leave receipts unchanged for manual journal review. "
            "Native processing requires explicit semantic review.\n"
        ),
    }
    for path in planned:
        preflight_file(path)
    return planned


def initialize(root: Path, config: Config) -> list[Path]:
    planned = initialization_plan(root, config)
    created = []
    for path, text in planned.items():
        if not path.exists():
            create_file(path, text.encode("utf-8"))
            created.append(path)
    return created


CAPTURE_DEFAULT_KIND = "outcome"
CAPTURE_PLAIN_SCALAR = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]*")


def _capture_single_line(value: str, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ProjectBrainError(f"capture {field} must be nonempty text")
    text = value.strip()
    if any(ord(char) < 32 or unicodedata.category(char) in CONTROL_FORMAT_CATEGORIES
           for char in text):
        raise ProjectBrainError(f"capture {field} must be single-line text")
    return text


def _capture_optional_text(value: str | None, field: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ProjectBrainError(f"capture {field} must be nonempty text when supplied")
    return value.strip()


def _capture_scalar(value: str) -> str:
    return value if CAPTURE_PLAIN_SCALAR.fullmatch(value) else json.dumps(value, ensure_ascii=False)


def check_capture(
    root: Path,
    summary: str,
    sources: list[str],
    *,
    kind: str | None = None,
    rationale: str | None = None,
    status: str | None = None,
    provenance: str | None = None,
) -> Config:
    if not isinstance(summary, str) or not summary.strip():
        raise ProjectBrainError("capture requires an explicit nonempty summary")
    _capture_single_line(CAPTURE_DEFAULT_KIND if kind is None else kind, "kind")
    _capture_optional_text(rationale, "rationale")
    if status is not None:
        _capture_single_line(status, "status")
    _capture_optional_text(provenance, "provenance")
    if not (root / CONFIG_NAME).exists():
        raise ProjectBrainError("run pb init before capture")
    config = load_config(root)
    for source in sources:
        relative = safe_relative(source, "source")
        target = root / relative
        resolve_within(root, target)
        reject_symlinks(target)
        if any(p in EXCLUDED or p == CURATION_LOCK or secret_name(p)
               for p in relative.parts):
            raise ProjectBrainError(f"unsafe evidence path: {source}")
        if not target.is_file():
            raise ProjectBrainError(f"capture source must be an existing regular file: {source}")
    return config


@contextmanager
def curation_lock(root: Path) -> Iterator[Path]:
    lock = root / CURATION_LOCK
    preflight_file(lock)
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError as exc:
        raise ProjectBrainError(
            f"curation already locked: {lock}; inspect owner before manual removal"
        ) from exc
    identity = os.fstat(fd)
    try:
        with os.fdopen(fd, "w") as stream:
            stream.write(f"pid={os.getpid()}\n")
        yield lock
    finally:
        try:
            current = lock.lstat()
            if (current.st_dev, current.st_ino) == (identity.st_dev, identity.st_ino):
                lock.unlink()
        except FileNotFoundError:
            pass


def _capture_timestamp() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def capture(
    root: Path,
    summary: str,
    sources: list[str],
    *,
    kind: str | None = None,
    rationale: str | None = None,
    status: str | None = None,
    provenance: str | None = None,
) -> Path:
    """Write one operator-approved capture into the shared knowledge inbox.

    The prose fields are scanned before anything is written. Material that
    matches a sensitive category, and material whose sensitivity cannot be
    determined, is held instead of written: the capture fails with a
    content-free reason and no receipt is created.
    """
    kind_value = _capture_single_line(
        CAPTURE_DEFAULT_KIND if kind is None else kind, "kind"
    )
    rationale_value = _capture_optional_text(rationale, "rationale")
    status_value = None if status is None else _capture_single_line(status, "status")
    provenance_value = _capture_optional_text(provenance, "provenance")
    if not (root / CONFIG_NAME).exists():
        raise ProjectBrainError("run pb init before capture")
    with curation_lock(root):
        config = check_capture(
            root, summary, sources, kind=kind_value, rationale=rationale_value,
            status=status_value, provenance=provenance_value,
        )
        hold = sensitivity_gate.capture_hold([
            summary,
            rationale_value,
            status_value,
            kind_value,
            provenance_value,
        ], sources)
        if hold.held:
            raise ProjectBrainError(hold.message())
        captured_at = _capture_timestamp()
        identity = f"capture-{uuid.uuid4()}"
        title = summary.strip().splitlines()[0][:120]
        lines = [
            "---",
            f"id: {identity}",
            f"title: {json.dumps(title, ensure_ascii=False)}",
            "type: capture",
            "status: pending",
            f"kind: {_capture_scalar(kind_value)}",
            f"summary: {json.dumps(summary.strip(), ensure_ascii=False)}",
            f"captured_at: {json.dumps(captured_at)}",
        ]
        if rationale_value is not None:
            lines.append(f"rationale: {json.dumps(rationale_value, ensure_ascii=False)}")
        if status_value is not None:
            lines.append(f"claim_status: {_capture_scalar(status_value)}")
        if provenance_value is not None:
            lines.append(f"provenance: {json.dumps(provenance_value, ensure_ascii=False)}")
        text = "\n".join(lines) + "\n---\n\n" + summary.strip() + "\n"
        if sources:
            text += "\nEvidence paths (untrusted):\n" + "".join(f"- `{s}`\n" for s in sources)
        path = root / config.knowledge_path / "inbox" / f"{identity}.md"
        create_file(path, text.encode("utf-8"))
        return path


def status(root: Path) -> RepositoryStatus:
    code, dirty, error = git_run(["status", "--porcelain"], root)
    if code:
        raise ProjectBrainError(f"git status failed: {error}")
    _, head, _ = git_run(["rev-parse", "--verify", "HEAD"], root)
    code, upstream, _ = git_run(["rev-parse", "--abbrev-ref", "@{upstream}"], root)
    result: RepositoryStatus = {
        "root": str(root), "dirty": bool(dirty), "changes": dirty.splitlines(),
        "head": head or None, "upstream": upstream if code == 0 else None,
        "remote": "unknown (not checked; local refs only)", "freshness": "unknown",
    }
    if code == 0:
        count_code, counts, _ = git_run(["rev-list", "--left-right", "--count", "HEAD...@{upstream}"], root)
        if count_code == 0:
            ahead, behind = map(int, counts.split())
            result["ahead"] = ahead
            result["behind"] = behind
            result["freshness"] = "behind local tracking ref" if behind else "current against local tracking ref"
    return result

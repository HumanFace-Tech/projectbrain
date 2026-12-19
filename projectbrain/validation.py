from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlsplit

from .errors import ProjectBrainError
from .repository import enumerate_files, load_config, read_text
from .safepath import reject_symlinks, resolve_within

TYPES = {"overview", "component", "concept", "workflow", "constraint", "pattern", "decision-index", "risk"}
STATUSES = {"current", "draft", "deprecated", "superseded"}
LIMITS = (
    "Subset: flat scalar frontmatter; inline Markdown links; ATX/setext headings; "
    "name-plus-evaluation and private-archive overlap heuristics (not proof of "
    "semantic safety). Fenced code is excluded from link and heading checks "
    "only; sensitivity scans inspect full file text. Reference links, HTML and "
    "wikilinks are not checked. At most 5000 files, depth 12, 1 MB/text. "
    "Private archive scans are bounded and fail closed when unsafe or "
    "incomplete. No network checks."
)


@dataclass(frozen=True)
class Issue:
    path: str
    message: str
    severity: str = "error"


def metadata(text: str) -> dict[str, str]:
    lines = text.splitlines()
    if not lines or lines[0] != "---":
        raise ProjectBrainError("missing frontmatter")
    values: dict[str, str] = {}
    for line in lines[1:]:
        if line == "---":
            return values
        if not line.strip():
            continue
        match = re.fullmatch(r"([a-z_]+):\s*(.+)", line)
        if not match or match[1] in values:
            raise ProjectBrainError("frontmatter requires unique flat key: scalar lines")
        key, value = match.groups()
        if value.startswith('"'):
            try:
                value = json.loads(value)
            except json.JSONDecodeError as exc:
                raise ProjectBrainError("invalid quoted frontmatter scalar") from exc
        elif value.startswith("'") and value.endswith("'"):
            value = value[1:-1].replace("''", "'")
        elif value.startswith(("[", "{", "|", ">", "&", "*", "!")):
            raise ProjectBrainError("unsupported frontmatter scalar")
        if not isinstance(value, str) or not value.strip():
            raise ProjectBrainError("frontmatter values must be nonempty text")
        values[key] = value
    raise ProjectBrainError("unclosed frontmatter")


def prose(text: str) -> str:
    lines = text.splitlines()
    if lines and lines[0] == "---":
        end = next((i for i in range(1, len(lines)) if lines[i] == "---"), None)
        if end is not None:
            lines = lines[end + 1:]
    result = []
    fence = ""
    length = 0
    for line in lines:
        match = re.match(r"^ {0,3}(`{3,}|~{3,})", line)
        if fence:
            if match and match[1][0] == fence and len(match[1]) >= length and not line[match.end():].strip():
                fence = ""
            result.append("")
        elif match:
            fence, length = match[1][0], len(match[1])
            result.append("")
        else:
            result.append(line)
    return "\n".join(result)


def heading_anchors(text: str) -> set[str]:
    lines = prose(text).splitlines()
    counts: dict[str, int] = {}
    anchors: set[str] = set()
    for i, line in enumerate(lines):
        atx = re.match(r"^ {0,3}#{1,6}\s+(.+?)\s*#*\s*$", line)
        heading = atx[1] if atx else None
        if not heading and i + 1 < len(lines) and line.strip() and re.fullmatch(r" {0,3}(?:=+|-+)\s*", lines[i + 1]):
            heading = line.strip()
        if heading:
            heading = re.sub(r"\[([^]]+)\]\([^)]*\)", r"\1", heading)
            slug = re.sub(r"[^\w\- ]", "", heading.lower()).replace(" ", "-")
            count = counts.get(slug, 0)
            counts[slug] = count + 1
            anchors.add(f"{slug}-{count}" if count else slug)
    return anchors


def validate(root: Path) -> list[Issue]:
    config = load_config(root)
    knowledge = root / config.knowledge_path
    if not knowledge.is_dir():
        return [Issue(config.knowledge_path, "knowledge directory missing; run pb init")]
    try:
        files, truncated = enumerate_files(knowledge, strict_symlinks=True, discovery_filters=False)
    except ProjectBrainError as exc:
        return [Issue(config.knowledge_path, str(exc))]
    issues: list[Issue] = []
    if truncated:
        issues.append(Issue(config.knowledge_path, "validation limit reached; coverage incomplete"))
    from . import sensitivity_lint
    from .ingestion import classify_inbox

    scan = classify_inbox(root, config)
    if not scan.complete:
        issues.append(Issue(config.knowledge_path, "inbox validation coverage incomplete"))
    archive = sensitivity_lint.scan_private_archive(root)
    if archive.issue:
        issues.append(Issue(sensitivity_lint.ARCHIVE_PATH, archive.issue))
    receipts = {item.path for item in scan.inputs if item.kind == "receipt"}
    identities: dict[str, str] = {}
    controls = {"index.md", "SCHEMA.md", "curation-log.md", "inbox/SCHEMA.md"}
    for path in files:
        if path.suffix.lower() != ".md":
            continue
        name = path.relative_to(root).as_posix()
        if (path.relative_to(knowledge).parts[0] == "inbox"
                and path.relative_to(knowledge).as_posix() != "inbox/SCHEMA.md"
                and name not in receipts):
            continue
        try:
            text = read_text(path)
        except ProjectBrainError as exc:
            issues.append(Issue(name, str(exc)))
            continue
        name_issue = sensitivity_lint.name_evaluation_issue(text)
        if name_issue:
            issues.append(Issue(name, name_issue))
        if not archive.issue:
            overlap_issue = archive.overlap_issue(text)
            if overlap_issue:
                issues.append(Issue(name, overlap_issue))
        if path.relative_to(knowledge).as_posix() not in controls:
            try:
                meta = metadata(text)
                for key in ("id", "title", "type", "status"):
                    if key not in meta:
                        raise ProjectBrainError(f"missing frontmatter {key}")
                identity = meta["id"]
                if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", identity):
                    raise ProjectBrainError("id must be a lowercase slug")
                if identity in identities:
                    issues.append(Issue(name, f"duplicate id {identity}: {identities[identity]}"))
                identities[identity] = name
                inbox = path.relative_to(knowledge).parts[0] == "inbox"
                if meta["type"] not in ({"capture"} if inbox else TYPES):
                    raise ProjectBrainError("invalid type")
                if meta["status"] not in ({"pending", "processed"} if inbox else STATUSES):
                    raise ProjectBrainError("invalid status")
                if inbox and not re.fullmatch(r"capture-[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", identity):
                    raise ProjectBrainError("inbox id must be capture-UUID")
            except ProjectBrainError as exc:
                issues.append(Issue(name, str(exc)))
        body = re.sub(r"(`+).*?\1", "", prose(text))
        for match in re.finditer(r"!?\[[^]\n]*\]\(\s*(?:<([^>\n]*)>|([^\s)]+))(?:\s+\"[^\"]*\")?\s*\)", body):
            link = match[1] if match[1] is not None else match[2]
            try:
                if re.match(r"^[A-Za-z]:", unquote(link)):
                    raise ProjectBrainError(f"unsafe absolute link: {link}")
                parsed = urlsplit(link)
                if parsed.scheme or parsed.netloc:
                    if parsed.scheme.lower() == "file":
                        raise ProjectBrainError(f"unsafe absolute link: {link}")
                    continue
                target_name = unquote(parsed.path)
                if target_name.startswith(("/", "\\")) or "\\" in target_name or "\x00" in target_name:
                    raise ProjectBrainError(f"unsafe absolute link: {link}")
                target = path.parent / target_name if target_name else path
                resolve_within(root, target)
                reject_symlinks(target)
                if not target.exists():
                    raise ProjectBrainError(f"broken local link: {link}")
                if (parsed.fragment and target.is_file() and target.suffix.lower() == ".md"
                        and unquote(parsed.fragment) not in heading_anchors(read_text(target))):
                    raise ProjectBrainError(f"missing heading anchor: {link}")
            except (ProjectBrainError, ValueError) as exc:
                issues.append(Issue(name, str(exc)))
    return issues

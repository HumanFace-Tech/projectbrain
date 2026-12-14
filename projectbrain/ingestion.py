"""Bounded inbox input classification and stable ID/digest preflight (PB-008).

Legacy capture receipts keep their capture-UUID identity. Raw drops receive a
path-derived stable ID and a content digest, remain pending for a separate
consent and staging flow, and are never selected by the legacy receipt path.
Unsafe inputs are blocked individually with content-free reasons.
"""

from __future__ import annotations

import errno
import hashlib
import os
import re
import stat as stat_module
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path

from . import repository
from .errors import ProjectBrainError
from .repository import Config, check_config
from .safepath import path_is_escaping, preflight_file, safe_relative
from .validation import metadata

__all__ = [
    "MAX_INBOX_DEPTH",
    "MAX_INBOX_ENTRIES",
    "MAX_INPUT_BYTES",
    "InboxInput",
    "InboxPreflight",
    "classify_inbox",
    "preflight_inbox",
    "raw_input_id",
    "verify_input_digest",
]

MAX_INBOX_ENTRIES = 5000
MAX_INBOX_DEPTH = 12
MAX_INPUT_BYTES = 1_000_000
ALLOWED_SUFFIXES = frozenset({".md", ".txt"})
RECEIPT_ID = re.compile(r"capture-[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_DIR_FLAGS = ("O_DIRECTORY", "O_NOFOLLOW", "O_NONBLOCK", "O_CLOEXEC")


@dataclass(frozen=True)
class InboxInput:
    path: str
    kind: str
    status: str
    input_id: str | None
    digest: str | None
    reason: str = ""
    size: int | None = None

    @property
    def blocked(self) -> bool:
        return self.status == "blocked"

    @property
    def eligible_for_model(self) -> bool:
        return self.kind == "receipt" and self.status == "pending"


@dataclass(frozen=True)
class InboxPreflight:
    inputs: tuple[InboxInput, ...] = ()
    complete: bool = True
    truncated: bool = False
    reason: str = ""
    bounds: dict[str, int] = field(default_factory=dict)


def raw_input_id(relative_path: str) -> str:
    """Stable ID for a path-derived input; content changes keep this ID."""
    digest = hashlib.sha256(os.fsencode(relative_path)).hexdigest()
    return f"raw-{digest[:32]}"


def classify_inbox(
    root: Path,
    config: Config,
    expected_digests: Mapping[str, str] | None = None,
) -> InboxPreflight:
    """Classify bounded inbox entries without following containment escapes."""
    config = check_config(root, config)
    bounds = _bounds()
    if not _secure_io_supported():
        return InboxPreflight(
            complete=False,
            reason="secure directory traversal unsupported on this platform",
            bounds=bounds,
        )
    inbox = root / config.knowledge_path / "inbox"
    preflight_file(inbox / "SCHEMA.md")
    parts = (*Path(config.knowledge_path).parts, "inbox")
    inbox_fd, error = _open_directory_path(root, parts)
    if inbox_fd is None:
        if error == "missing":
            return InboxPreflight(bounds=bounds)
        return InboxPreflight(complete=False, reason=error, bounds=bounds)
    state: dict[str, object] = {
        "records": [],
        "visited": 0,
        "truncated": False,
        "reason": "",
        "stop": False,
    }
    try:
        _walk_directory(inbox_fd, parts, 0, bounds, state)
    finally:
        os.close(inbox_fd)
    records = state["records"]
    assert isinstance(records, list)
    if expected_digests:
        records = [_check_expected(record, expected_digests) for record in records]
    records = _mark_duplicates(records)
    truncated = bool(state["truncated"])
    reason = str(state["reason"])
    return InboxPreflight(
        inputs=tuple(sorted(records, key=lambda item: item.path)),
        complete=not truncated and not reason,
        truncated=truncated,
        reason=reason,
        bounds=bounds,
    )


def preflight_inbox(
    root: Path,
    config: Config,
    expected_digests: Mapping[str, str] | None = None,
) -> InboxPreflight:
    return classify_inbox(root, config, expected_digests)


def verify_input_digest(root: Path, relative_path: str, expected_digest: str) -> None:
    """Fail closed when a selected input changed or became unsafe."""
    relative = safe_relative(relative_path, "input")
    if not _secure_io_supported():
        raise ProjectBrainError("secure input verification unsupported on this platform")
    parts = relative.parts
    parent_fd, error = _open_directory_path(root, parts[:-1])
    if parent_fd is None:
        raise ProjectBrainError(
            f"input changed or unreadable since preflight: {relative.as_posix()}"
        )
    try:
        data, error = _read_entry_bytes(
            parent_fd, parts[-1], _bounds()["file_bytes"]
        )
    finally:
        os.close(parent_fd)
    if error or data is None:
        if error == "oversized input":
            raise ProjectBrainError(
                f"input changed or exceeds size limit: {relative.as_posix()}"
            )
        raise ProjectBrainError(
            f"input changed or unsafe since preflight: {relative.as_posix()}"
        )
    if hashlib.sha256(data).hexdigest() != expected_digest:
        raise ProjectBrainError(
            f"input digest changed since preflight: {relative.as_posix()}"
        )


def _bounds() -> dict[str, int]:
    return {
        "entries": min(MAX_INBOX_ENTRIES, repository.MAX_FILES),
        "depth": min(MAX_INBOX_DEPTH, repository.MAX_DEPTH),
        "file_bytes": min(MAX_INPUT_BYTES, repository.MAX_TEXT),
    }


def _secure_io_supported() -> bool:
    if not all(hasattr(os, name) for name in _DIR_FLAGS):
        return False
    return (
        os.open in os.supports_dir_fd
        and os.stat in os.supports_dir_fd
        and os.listdir in os.supports_fd
    )


def _directory_flags() -> int:
    return (os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)


def _file_flags() -> int:
    return (os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)


def _open_directory_path(
    root: Path,
    parts: tuple[str, ...],
) -> tuple[int | None, str]:
    flags = _directory_flags()
    try:
        fd = os.open(root, flags)
    except FileNotFoundError:
        return None, "missing"
    except OSError as exc:
        if exc.errno in {errno.ELOOP, errno.ENOTDIR}:
            return None, "inbox path contains a symlink or non-directory"
        return None, "inbox directory inaccessible"
    for part in parts:
        try:
            child = os.open(part, flags, dir_fd=fd)
        except FileNotFoundError:
            os.close(fd)
            return None, "missing"
        except OSError as exc:
            os.close(fd)
            if exc.errno == errno.ELOOP:
                return None, "inbox path contains a symlink"
            if exc.errno in {errno.ENOTDIR, errno.EACCES, errno.ENOENT}:
                return None, "inbox path is not an accessible directory"
            return None, "inbox directory inaccessible"
        os.close(fd)
        fd = child
    return fd, ""


def _open_child_directory(parent_fd: int, name: str) -> tuple[int | None, str]:
    try:
        return os.open(name, _directory_flags(), dir_fd=parent_fd), ""
    except OSError as exc:
        if exc.errno in {errno.ELOOP, errno.ENOTDIR}:
            return None, "symlinked input"
        if exc.errno in {errno.ENOENT, errno.EACCES}:
            return None, "unreadable input"
        return None, "directory inaccessible"


def _read_entry_bytes(
    parent_fd: int,
    name: str,
    max_bytes: int,
) -> tuple[bytes | None, str]:
    try:
        fd = os.open(name, _file_flags(), dir_fd=parent_fd)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return None, "symlinked input"
        return None, "unreadable input"
    try:
        info = os.fstat(fd)
        if not stat_module.S_ISREG(info.st_mode):
            return None, "unsupported file type"
        if info.st_size > max_bytes:
            return None, "oversized input"
        data = _read_fd(fd, max_bytes)
    except OSError:
        return None, "unreadable input"
    finally:
        os.close(fd)
    if len(data) > max_bytes:
        return None, "oversized input"
    return data, ""


def _read_fd(fd: int, max_bytes: int) -> bytes:
    chunks: list[bytes] = []
    remaining = max_bytes + 1
    while remaining > 0:
        chunk = os.read(fd, remaining)
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _walk_directory(
    dir_fd: int,
    prefix: tuple[str, ...],
    depth: int,
    bounds: dict[str, int],
    state: dict[str, object],
) -> None:
    if state["stop"]:
        return
    try:
        names = sorted(os.listdir(dir_fd))
    except OSError:
        state["truncated"] = True
        state["reason"] = "inbox directory inaccessible"
        state["stop"] = True
        return
    records = state["records"]
    assert isinstance(records, list)
    for name in names:
        if state["stop"]:
            return
        state["visited"] = int(state["visited"]) + 1
        if int(state["visited"]) > bounds["entries"]:
            state["truncated"] = True
            state["reason"] = "inbox entry limit reached"
            state["stop"] = True
            return
        relative_raw = "/".join((*prefix, name))
        display = _display_text(relative_raw)
        if depth == 0 and name == "SCHEMA.md":
            continue
        if _unsafe_name(relative_raw):
            records.append(_blocked_record(display, name, "unsafe input path"))
            continue
        try:
            info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        except OSError:
            records.append(_blocked_record(display, name, "unreadable input"))
            continue
        if stat_module.S_ISLNK(info.st_mode):
            records.append(_blocked_record(display, name, "symlinked input"))
            continue
        if stat_module.S_ISDIR(info.st_mode):
            if depth >= bounds["depth"]:
                state["truncated"] = True
                if not state["reason"]:
                    state["reason"] = "inbox depth limit reached"
                continue
            child_fd, error = _open_child_directory(dir_fd, name)
            if child_fd is None:
                records.append(_blocked_record(display, name, error))
                continue
            try:
                _walk_directory(
                    child_fd, (*prefix, name), depth + 1, bounds, state
                )
            finally:
                os.close(child_fd)
            continue
        if stat_module.S_ISREG(info.st_mode):
            if not _supported_extension(name):
                records.append(_blocked_record(
                    display, name, "unsupported file type", info.st_size
                ))
                continue
            if info.st_size > bounds["file_bytes"]:
                records.append(_blocked_record(
                    display, name, "oversized input", info.st_size
                ))
                continue
            records.append(_classify_file_at(
                dir_fd, name, display, bounds["file_bytes"]
            ))
            continue
        records.append(_blocked_record(display, name, "unsupported file type"))


def _classify_file_at(
    parent_fd: int,
    name: str,
    display: str,
    max_bytes: int,
) -> InboxInput:
    data, error = _read_entry_bytes(parent_fd, name, max_bytes)
    if error or data is None:
        return _blocked_record(display, name, error or "unreadable input")
    size = len(data)
    digest = hashlib.sha256(data).hexdigest()
    if data.startswith((b"\xff\xfe", b"\xfe\xff", b"\x00\x00\xfe\xff")):
        return InboxInput(display, "raw", "blocked", raw_input_id(display), digest,
                          "unsupported encoding", size)
    if b"\x00" in data:
        return InboxInput(display, "raw", "blocked", raw_input_id(display), digest,
                          "binary input", size)
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return InboxInput(display, "raw", "blocked", raw_input_id(display), digest,
                          "unsupported encoding", size)
    if _receipt_name_hint(name) == "receipt":
        return _classify_receipt(display, text, digest, size)
    if Path(name).suffix.lower() == ".md":
        try:
            meta = metadata(text)
        except ProjectBrainError:
            meta = None
        if meta is not None and meta.get("type") == "capture":
            return _classify_receipt(display, text, digest, size, meta)
        if meta is None and _explicit_capture_type(text):
            return _classify_receipt(display, text, digest, size)
    return InboxInput(display, "raw", "pending", raw_input_id(display), digest,
                      "", size)


def _classify_receipt(
    relative: str,
    text: str,
    digest: str,
    size: int,
    meta: dict[str, str] | None = None,
) -> InboxInput:
    if meta is None:
        try:
            meta = metadata(text)
        except ProjectBrainError:
            return InboxInput(relative, "receipt", "blocked", None, digest,
                              "malformed receipt metadata", size)
    raw_id = meta.get("id")
    input_id = raw_id if isinstance(raw_id, str) and RECEIPT_ID.fullmatch(raw_id) else None
    if not all(meta.get(key) for key in ("id", "title", "type", "status")):
        return InboxInput(relative, "receipt", "blocked", input_id, digest,
                          "missing receipt metadata", size)
    if meta.get("type") != "capture":
        return InboxInput(relative, "receipt", "blocked", input_id, digest,
                          "invalid receipt type", size)
    if input_id is None:
        return InboxInput(relative, "receipt", "blocked", None, digest,
                          "invalid receipt id", size)
    if meta.get("status") not in {"pending", "processed"}:
        return InboxInput(relative, "receipt", "blocked", input_id, digest,
                          "invalid receipt status", size)
    return InboxInput(relative, "receipt", meta["status"], input_id, digest, "", size)


def _blocked_record(
    display: str,
    name: str,
    reason: str,
    size: int | None = None,
) -> InboxInput:
    kind = _receipt_name_hint(name)
    input_id = None if kind == "receipt" else raw_input_id(display)
    return InboxInput(display, kind, "blocked", input_id, None, reason, size)


def _explicit_capture_type(text: str) -> bool:
    lines = text.splitlines()
    if not lines or lines[0] != "---":
        return False
    for line in lines[1:]:
        if line == "---":
            return False
        if re.fullmatch(r"""type:\s*(?:capture|"capture"|'capture')\s*""", line):
            return True
    return False


def _receipt_name_hint(name: str) -> str:
    if Path(name).suffix.lower() == ".md" and name.startswith("capture-"):
        return "receipt"
    return "raw"


def _supported_extension(name: str) -> bool:
    return Path(name).suffix.lower() in ALLOWED_SUFFIXES


def _check_expected(record: InboxInput, expected: Mapping[str, str]) -> InboxInput:
    if record.digest is None:
        return record
    expected_digest = expected.get(record.path)
    if expected_digest is None and record.input_id is not None:
        expected_digest = expected.get(record.input_id)
    if expected_digest is not None and record.digest != expected_digest:
        return replace(record, status="blocked",
                       reason="input digest changed since selection")
    return record


def _mark_duplicates(records: list[InboxInput]) -> list[InboxInput]:
    counts: dict[str, int] = {}
    for record in records:
        if record.kind == "receipt" and record.input_id:
            counts[record.input_id] = counts.get(record.input_id, 0) + 1
    result: list[InboxInput] = []
    for record in records:
        if (record.kind == "receipt" and record.input_id
                and counts.get(record.input_id, 0) > 1):
            record = replace(record, status="blocked", reason="duplicate receipt id")
        result.append(record)
    return result


def _display_text(relative: str) -> str:
    return "".join(
        char if not (ord(char) < 32 or ord(char) == 127)
        else f"\\u{ord(char):04x}"
        for char in relative
    )


def _unsafe_name(relative: str) -> bool:
    if any(ord(char) < 32 or ord(char) == 127 for char in relative):
        return True
    return path_is_escaping(relative)

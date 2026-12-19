"""Immutable, sealed snapshots of one approved repository file (PB-006).

This module is a narrow primitive. It captures the exact bytes of one approved
file into a sealed anonymous memory file so a later reader cannot observe a
different version than the one that was approved and digested. It does not
launch a harness, call a model, read or write a user profile, print anything,
or integrate with a command line surface.

The capture is fail closed. Every refusal returns an outcome with a
content-free reason; no raw bytes appear in a reason, a manifest, or an
exception. An unsupported platform is reported as `unsupported` and never
falls back to a writable or on-disk copy.

Approval is mandatory. `expected_digest` and `expected_size` are required
arguments, so a capture without a reviewed digest and size is not expressible.
The approval is validated before the repository is opened: an absent approval
is a caller error that raises `TypeError` without touching the filesystem, and
an invalid one is refused with a content-free reason. The captured bytes must
match both values, otherwise the capture is refused.

Traversal is descriptor relative. The root is opened once, every parent
directory is opened with `O_DIRECTORY|O_NOFOLLOW|O_CLOEXEC` relative to the
previous descriptor, and the final component is opened with
`O_NOFOLLOW|O_NONBLOCK|O_CLOEXEC`. Each step compares the `st_dev`/`st_ino`
seen by `stat` with the `fstat` of the descriptor that was actually opened, so
a component replaced between the two calls is refused instead of followed. For
the final file the comparison also covers size and the modification and change
timestamps, because a replacement can reuse the inode number of the file it
replaces.

The same sealed anonymous primitive is available on its own through
:func:`sealed_bytes_fd`. A caller that already holds approved bytes can hand
them to a child process as an inherited descriptor, which keeps them out of an
argument list and out of an environment.

The snapshot is not a lint result
---------------------------------

A sealed snapshot is a statement about bytes, not about the document. It
proves which bytes were read. It does not run the repository lint, it does
not resolve the links inside the file, and it does not check that an
identifier inside the file is unique in the tree. A file with a broken link
or a duplicated identifier can be captured. Whoever consumes the sealed bytes
owns those checks.

The reader is shared
--------------------

:func:`_read_approved` is the descriptor-relative reader that the capture
routes use. It takes two explicit options: ``require_single_link`` refuses a
file that carries more than one hard link, and ``recheck_entry`` compares the
entry name with the opened descriptor again after the read, so a file that
was replaced while it was read is refused. Both default to off, so the
existing capture behaviour is unchanged.

Known races that this primitive does not remove
-----------------------------------------------

* A file replaced *before* its descriptor is opened is indistinguishable from
  a file that was edited earlier. The snapshot then describes the new bytes.
  Only the caller-supplied `expected_digest` and `expected_size` can detect
  that, so approval must carry the digest of the reviewed version.
* A replacement that reuses the inode number and lands inside the same
  filesystem timestamp tick is not detected by the metadata comparison. The
  same holds for a rewrite that restores the modification time, because the
  change timestamp still moves. The digest comparison is the authority.
* A file rewritten in place while it is being read can yield a torn mixture
  of old and new bytes. The post-read `fstat` catches a changed size, inode
  or timestamp; an adversary who restores every timestamp is not detected by
  metadata alone. The digest comparison is the remaining authority.
* A hard link to a private file inside the repository is a regular file with a
  permitted name. Link targets are not resolved, so the path policy is the
  only control.
* The snapshot proves what was read. It does not prove that the file was
  authorized, that the review was semantic, or that any harness boundary holds.
"""

from __future__ import annotations

import errno
import hashlib
import os
import re
import stat as stat_module
import sys
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Self

from .discovery import EXCLUSION_REASONS
from .errors import ProjectBrainError
from .repository import CURATION_MANIFEST_PREFIX, EXCLUDED, secret_name
from .safepath import path_is_escaping

try:  # pragma: no cover - fcntl is absent on non-POSIX platforms
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]

__all__ = [
    "ALLOWED_SUFFIXES",
    "MAX_SNAPSHOT_BYTES",
    "ApprovedSnapshot",
    "SnapshotOutcome",
    "capture_approved_snapshot",
    "memfd_supported",
    "sealed_bytes_fd",
]

MAX_SNAPSHOT_BYTES = 1_000_000
ALLOWED_SUFFIXES = frozenset({".md", ".txt"})
SNAPSHOT_MEMFD_NAME = "projectbrain-snapshot"

_SHA256 = re.compile(r"[0-9a-f]{64}")
_EXCLUDED_PARTS = frozenset(
    {part.casefold() for part in EXCLUDED}
    | {part.casefold() for part in EXCLUSION_REASONS}
)
_MANIFEST_PREFIX = CURATION_MANIFEST_PREFIX.casefold()
_RESERVED_KNOWLEDGE_NAMES = frozenset({"assets", "LICENSE"})


class _Refusal(Exception):
    """Internal, content-free refusal reason."""


def _has_surrogate(value: str) -> bool:
    return any(0xD800 <= ord(char) <= 0xDFFF for char in value)


def _directory_flags() -> int:
    return os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def _file_flags() -> int:
    return os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC


def memfd_supported() -> bool:
    """Report whether sealed memory snapshots are available on this platform."""
    if not sys.platform.startswith("linux"):
        return False
    if fcntl is None:
        return False
    if not hasattr(os, "memfd_create"):
        return False
    if not all(hasattr(os, name) for name in ("MFD_ALLOW_SEALING", "MFD_CLOEXEC")):
        return False
    return all(
        hasattr(fcntl, name)
        for name in ("F_ADD_SEALS", "F_GET_SEALS", "F_SEAL_WRITE", "F_SEAL_SEAL")
    )


class ApprovedSnapshot:
    """One sealed snapshot of one approved file."""

    def __init__(
        self,
        path: str,
        digest: str,
        size: int,
        device: int,
        inode: int,
        fd: int,
    ) -> None:
        self._fd = fd
        self._path = path
        self._digest = digest
        self._size = size
        self._device = device
        self._inode = inode

    @property
    def path(self) -> str:
        return self._path

    @property
    def digest(self) -> str:
        return self._digest

    @property
    def size(self) -> int:
        return self._size

    @property
    def device(self) -> int:
        return self._device

    @property
    def inode(self) -> int:
        return self._inode

    @property
    def sealed(self) -> bool:
        """True while the sealed descriptor is open."""
        return self._fd >= 0

    def fileno(self) -> int:
        if self._fd < 0:
            raise ProjectBrainError("the snapshot is closed")
        return self._fd

    def read(self) -> bytes:
        """Return the captured bytes."""
        data = os.pread(self.fileno(), self._size, 0)
        if len(data) != self._size:
            raise ProjectBrainError("the snapshot could not be read")
        return data

    def close(self) -> None:
        """Release the snapshot descriptor."""
        fd, self._fd = self._fd, -1
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def __del__(self) -> None:
        self.close()


@dataclass(frozen=True)
class SnapshotOutcome:
    """Result of one capture attempt, without raw content."""

    status: str
    path: str
    digest: str | None = None
    size: int | None = None
    reason: str = ""
    snapshot: ApprovedSnapshot | None = None

    @property
    def ok(self) -> bool:
        return self.status == "captured"

    @property
    def blocked(self) -> bool:
        return self.status in {"blocked", "unsupported"}

    def manifest(self) -> dict[str, object]:
        return {
            "status": self.status,
            "path": self.path,
            "digest": self.digest,
            "size": self.size,
            "reason": self.reason,
            "sealed": bool(self.snapshot is not None and self.snapshot.sealed),
        }


def capture_approved_snapshot(
    root: Path,
    relative: str,
    *,
    expected_digest: str,
    expected_size: int,
    knowledge_path: str | None = "knowledge",
    allowed_suffixes: frozenset[str] = ALLOWED_SUFFIXES,
    max_bytes: int = MAX_SNAPSHOT_BYTES,
) -> SnapshotOutcome:
    """Capture one approved file into a sealed immutable snapshot.

    `expected_digest` is the SHA-256 hex digest of the reviewed version and
    `expected_size` its byte length. Both are required: an approval without
    them is not a reviewed approval, so the capture is refused instead of
    sealing bytes that were never approved.

    The refusal reasons are content-free. A refused capture never opens a
    descriptor that outlives the call and never returns partial content.
    """
    text = relative if isinstance(relative, str) else ""
    try:
        root_path = Path(root)
    except (TypeError, ValueError, OSError):
        return SnapshotOutcome(
            "blocked", text, reason="the repository root is invalid"
        )
    root_text = str(root_path)
    if "\0" in root_text or _has_surrogate(root_text):
        return SnapshotOutcome(
            "blocked", text, reason="the repository root is invalid"
        )
    try:
        parts = _policy_parts(text, knowledge_path, allowed_suffixes)
    except _Refusal as exc:
        return SnapshotOutcome("blocked", text, reason=str(exc))
    if not isinstance(expected_digest, str) or not _SHA256.fullmatch(expected_digest):
        return SnapshotOutcome("blocked", text, reason="the approved digest is invalid")
    if (
        not isinstance(expected_size, int)
        or isinstance(expected_size, bool)
        or expected_size < 0
    ):
        return SnapshotOutcome("blocked", text, reason="the approved size is invalid")
    if not memfd_supported():
        return SnapshotOutcome(
            "unsupported", text,
            reason="sealed snapshots are not supported on this platform",
        )
    if not isinstance(max_bytes, int) or isinstance(max_bytes, bool) or max_bytes < 0:
        return SnapshotOutcome("blocked", text, reason="the size limit is invalid")
    limit = min(max_bytes, MAX_SNAPSHOT_BYTES)

    data, info, reason = _read_approved(root_path, parts, limit)
    if data is None or info is None:
        return SnapshotOutcome("blocked", text, reason=reason or "the approved file is unavailable")
    refusal = _content_refusal(data)
    if refusal:
        return SnapshotOutcome("blocked", text, reason=refusal)

    digest = hashlib.sha256(data).hexdigest()
    if expected_digest != digest:
        return SnapshotOutcome(
            "blocked", text,
            reason="the approved file no longer matches the approved digest",
        )
    if expected_size != len(data):
        return SnapshotOutcome(
            "blocked", text,
            reason="the approved file no longer matches the approved size",
        )

    fd, seal_reason = _sealed_memfd(data)
    if fd is None:
        return SnapshotOutcome("unsupported", text, reason=seal_reason)
    snapshot = ApprovedSnapshot(
        text, digest, len(data), info.st_dev, info.st_ino, fd
    )
    return SnapshotOutcome("captured", text, digest, len(data), "", snapshot)


def _policy_parts(
    relative: str,
    knowledge_path: str | None,
    allowed_suffixes: frozenset[str],
) -> tuple[str, ...]:
    if not isinstance(relative, str) or not relative:
        raise _Refusal("the approved path is empty")
    if relative != relative.strip():
        raise _Refusal("the approved path has surrounding whitespace")
    if "\\" in relative:
        raise _Refusal("the approved path is not a POSIX relative path")
    if path_is_escaping(relative):
        raise _Refusal("the approved path escapes the repository root")
    if _has_surrogate(relative):
        raise _Refusal("the approved path contains invalid characters")
    parts = tuple(relative.split("/"))
    if any(part in {"", ".", ".."} for part in parts):
        raise _Refusal("the approved path is not normalized")
    if any(ord(char) < 32 or ord(char) == 127 for char in relative):
        raise _Refusal("the approved path contains control characters")
    for part in parts:
        folded = part.casefold()
        if folded in _EXCLUDED_PARTS:
            raise _Refusal("the approved path is excluded")
        if secret_name(part):
            raise _Refusal("the approved path is excluded")
        if folded.startswith(_MANIFEST_PREFIX):
            raise _Refusal("the approved path is excluded")
    knowledge = _knowledge_parts(knowledge_path)
    if knowledge is None:
        raise _Refusal("the knowledge path is invalid")
    if knowledge and parts[: len(knowledge)] == knowledge:
        raise _Refusal("the approved path is inside the knowledge directory")
    if PurePosixPath(relative).suffix.lower() not in allowed_suffixes:
        raise _Refusal("the approved file type is unknown")
    return parts


def _knowledge_parts(knowledge_path: object) -> tuple[str, ...] | None:
    if knowledge_path is None:
        return ()
    if not isinstance(knowledge_path, str) or path_is_escaping(knowledge_path):
        return None
    if _has_surrogate(knowledge_path):
        return None
    text = knowledge_path.replace("\\", "/").strip("/")
    if not text:
        return None
    parts = tuple(text.split("/"))
    if any(part in {"", ".", ".."} for part in parts):
        return None
    for part in parts:
        folded = part.casefold()
        if folded in _EXCLUDED_PARTS or secret_name(part):
            return None
        if folded.startswith(_MANIFEST_PREFIX):
            return None
        if part.startswith(".") or part in _RESERVED_KNOWLEDGE_NAMES:
            return None
    return parts


def _open_child(parent_fd: int, name: str, flags: int) -> int:
    return os.open(name, flags, dir_fd=parent_fd)


def _open_directory(parent_fd: int, name: str) -> tuple[int | None, str]:
    try:
        named = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None, "the approved path is missing"
    except (OSError, ValueError):
        return None, "the approved path is inaccessible"
    if stat_module.S_ISLNK(named.st_mode):
        return None, "the approved path contains a symlink"
    if not stat_module.S_ISDIR(named.st_mode):
        return None, "the approved path is not a directory"
    try:
        child = _open_child(parent_fd, name, _directory_flags())
    except FileNotFoundError:
        return None, "the approved path is missing"
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return None, "the approved path contains a symlink"
        if exc.errno == errno.ENOTDIR:
            return None, "the approved path is not a directory"
        return None, "the approved path is inaccessible"
    except ValueError:
        return None, "the approved path is inaccessible"
    try:
        opened = os.fstat(child)
    except OSError:
        os.close(child)
        return None, "the approved path changed during capture"
    if (named.st_dev, named.st_ino) != (opened.st_dev, opened.st_ino):
        os.close(child)
        return None, "the approved path changed during capture"
    return child, ""


def _read_regular(
    parent_fd: int,
    name: str,
    max_bytes: int,
    *,
    require_single_link: bool = False,
    recheck_entry: bool = False,
) -> tuple[bytes | None, os.stat_result | None, str]:
    try:
        named = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None, None, "the approved file is missing"
    except (OSError, ValueError):
        return None, None, "the approved file is inaccessible"
    if stat_module.S_ISLNK(named.st_mode):
        return None, None, "the approved file is a symlink"
    if not stat_module.S_ISREG(named.st_mode):
        return None, None, "the approved file is not a regular file"
    try:
        fd = _open_child(parent_fd, name, _file_flags())
    except FileNotFoundError:
        return None, None, "the approved file is missing"
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return None, None, "the approved file is a symlink"
        return None, None, "the approved file is inaccessible"
    except ValueError:
        return None, None, "the approved file is inaccessible"
    try:
        try:
            info = os.fstat(fd)
        except OSError:
            return None, None, "the approved file changed during capture"
        if not stat_module.S_ISREG(info.st_mode):
            return None, None, "the approved file is not a regular file"
        if _identity(named) != _identity(info):
            return None, None, "the approved file changed during capture"
        if require_single_link and info.st_nlink > 1:
            return None, None, "the approved file has multiple links"
        if info.st_size > max_bytes:
            return None, None, "the approved file exceeds the size limit"
        try:
            data = _read_bounded(fd, max_bytes)
        except OSError:
            return None, None, "the approved file is inaccessible"
        if len(data) > max_bytes:
            return None, None, "the approved file exceeds the size limit"
        try:
            after = os.fstat(fd)
        except OSError:
            return None, None, "the approved file changed during capture"
        if require_single_link and after.st_nlink > 1:
            return None, None, "the approved file has multiple links"
        if _identity(after) != _identity(info):
            return None, None, "the approved file changed during capture"
        if recheck_entry and not _entry_matches(
            parent_fd, name, info, require_single_link=require_single_link
        ):
            return None, None, "the approved file changed during capture"
        return data, info, ""
    finally:
        os.close(fd)


def _read_bounded(fd: int, limit: int) -> bytes:
    chunks: list[bytes] = []
    remaining = limit + 1
    while remaining > 0:
        chunk = os.read(fd, remaining)
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _identity(info: os.stat_result) -> tuple[int, int, int, int, int]:
    return (
        info.st_dev,
        info.st_ino,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def _entry_matches(
    parent_fd: int,
    name: str,
    info: os.stat_result,
    *,
    require_single_link: bool = False,
) -> bool:
    """Report whether the entry still names the file that was opened."""
    try:
        current = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except (OSError, ValueError):
        return False
    if not stat_module.S_ISREG(current.st_mode):
        return False
    if _identity(current) != _identity(info):
        return False
    return not (require_single_link and current.st_nlink > 1)


def _read_approved(
    root: Path,
    parts: tuple[str, ...],
    max_bytes: int,
    *,
    require_single_link: bool = False,
    recheck_entry: bool = False,
) -> tuple[bytes | None, os.stat_result | None, str]:
    """Read one file below `root` through a descriptor-relative traversal.

    `require_single_link` refuses a file that carries more than one hard
    link, before and after the read. `recheck_entry` compares the entry name
    with the opened descriptor after the read, so a file that was replaced
    while it was read is refused instead of sealed.
    """
    try:
        anchor = Path(os.path.realpath(root))
        root_fd = os.open(anchor, _directory_flags())
    except (OSError, ValueError):
        return None, None, "the repository root is inaccessible"
    descriptors = [root_fd]
    try:
        try:
            root_info = os.fstat(root_fd)
        except OSError:
            return None, None, "the repository root is inaccessible"
        if not stat_module.S_ISDIR(root_info.st_mode):
            return None, None, "the repository root is not a directory"
        parent_fd = root_fd
        for part in parts[:-1]:
            child, reason = _open_directory(parent_fd, part)
            if child is None:
                return None, None, reason
            descriptors.append(child)
            parent_fd = child
        return _read_regular(
            parent_fd, parts[-1], max_bytes,
            require_single_link=require_single_link, recheck_entry=recheck_entry,
        )
    finally:
        for fd in reversed(descriptors):
            try:
                os.close(fd)
            except OSError:
                pass


def _content_refusal(data: bytes) -> str:
    if data.startswith((b"\xff\xfe", b"\xfe\xff", b"\x00\x00\xfe\xff")):
        return "the approved file is not UTF-8 text"
    if b"\x00" in data:
        return "the approved file is binary"
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return "the approved file is not UTF-8 text"
    return ""


def sealed_bytes_fd(data: bytes, name: str = SNAPSHOT_MEMFD_NAME) -> int:
    """Return a sealed anonymous descriptor that holds `data`.

    The descriptor is an anonymous memory file, so the bytes never reach a
    host path. It is opened with `MFD_CLOEXEC`, so it is not inherited across
    `exec` by default; to share the approved bytes with a child process, pass
    the descriptor explicitly with `subprocess`'s `pass_fds=(fd,)`, which
    keeps the bytes out of an argument list and out of an environment. The
    descriptor is rewound, so the next read starts at the first byte.

    Raises `OSError` when the platform cannot provide a sealed descriptor.
    """
    fd, reason = _sealed_memfd(data, name)
    if fd is None:
        raise OSError(errno.EIO, reason)
    return fd


def _sealed_memfd(data: bytes, name: str = SNAPSHOT_MEMFD_NAME) -> tuple[int | None, str]:
    if fcntl is None:
        return None, "sealed snapshots are not supported on this platform"
    seals = (
        fcntl.F_SEAL_WRITE | fcntl.F_SEAL_GROW | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_SEAL
    )
    try:
        fd = os.memfd_create(name, os.MFD_ALLOW_SEALING | os.MFD_CLOEXEC)
    except OSError:
        return None, "sealed snapshots are unavailable on this platform"
    try:
        os.fchmod(fd, 0o600)
    except OSError:
        pass
    try:
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise OSError(errno.EIO, "short write")
            view = view[written:]
        fcntl.fcntl(fd, fcntl.F_ADD_SEALS, seals)
        applied = fcntl.fcntl(fd, fcntl.F_GET_SEALS)
    except OSError:
        os.close(fd)
        return None, "the snapshot could not be sealed"
    if not applied & fcntl.F_SEAL_WRITE or not applied & fcntl.F_SEAL_SEAL:
        os.close(fd)
        return None, "the snapshot could not be sealed"
    if os.pread(fd, len(data), 0) != data:
        os.close(fd)
        return None, "the sealed snapshot could not be verified"
    try:
        os.lseek(fd, 0, os.SEEK_SET)
    except OSError:
        os.close(fd)
        return None, "the sealed snapshot could not be rewound"
    return fd, ""

"""Bounded shelf sensitivity lint helpers (add-sensitivity-gate 3.1).

These checks detect obvious name-plus-evaluation patterns and long text copied
from the private archive using local, deterministic scanning. Passing them is
not proof that content is safe or anonymous, and diagnostics never include
matched shelf or archive text. Unsafe or incomplete private archive traversal
fails closed with a fixed reason.
"""

from __future__ import annotations

import errno
import os
import stat as stat_module
from collections import deque
from collections.abc import Iterator
from itertools import islice
from pathlib import Path

from . import ingestion, sensitivity

ARCHIVE_PATH = ingestion.PRIVATE_ARCHIVE_DIR
NAME_EVALUATION_REASON = (
    "name-plus-evaluation pattern detected; review required before sharing"
)
NAME_EVALUATION_INCOMPLETE_REASON = (
    "name-plus-evaluation scan incomplete; review required before sharing"
)
PRIVATE_OVERLAP_REASON = (
    "text overlaps private archive content; review required before sharing"
)
PRIVATE_COMPARISON_INCOMPLETE_REASON = (
    "private archive comparison incomplete; review required before sharing"
)

MAX_ARCHIVE_ENTRIES = 5000
MAX_ARCHIVE_DEPTH = 12
MAX_ARCHIVE_FILE_BYTES = 1_000_000
MAX_ARCHIVE_TOTAL_BYTES = 4_000_000
MAX_ARCHIVE_FINGERPRINTS = 500_000
MAX_OVERLAP_COMPARISONS = 10_000
MAX_SHELF_SCAN_CHARS = 8_000_000
MIN_OVERLAP_CHARS = 64

_ARCHIVE_PARTS = tuple(Path(ARCHIVE_PATH).parts)
_PRIVATE_MODE_MASK = 0o077
_MASK64 = (1 << 64) - 1
_BASE = 257

_REASON_SYMLINK = (
    "private archive path contains a symlink; comparison incomplete"
)
_REASON_NOT_DIR = (
    "private archive path is not a directory; comparison incomplete"
)
_REASON_NOT_PRIVATE = (
    "private archive path is not private; comparison incomplete"
)
_REASON_UNREADABLE = (
    "private archive content is unreadable; comparison incomplete"
)
_REASON_CHANGED = (
    "private archive changed during scan; comparison incomplete"
)
_REASON_LIMIT = (
    "private archive scan limit reached; comparison incomplete"
)
_REASON_TEXT = (
    "private archive content could not be inspected as text; "
    "comparison incomplete"
)
_REASON_ENTRY = (
    "private archive contains an unsupported entry; comparison incomplete"
)
_REASON_UNAVAILABLE = (
    "private archive is unavailable; comparison incomplete"
)
_REASON_PLATFORM = (
    "secure private archive traversal unsupported; comparison incomplete"
)
_REASON_GIT_IGNORED = (
    "private archive is not ignored by Git; comparison incomplete"
)
_REASON_GIT_TRACKED = (
    "private archive is tracked by Git; comparison incomplete"
)
_REASON_GIT = (
    "private archive Git privacy check failed; comparison incomplete"
)


def name_evaluation_issue(text: object) -> str:
    """Return a fixed issue reason for a name-plus-evaluation pattern."""
    if not isinstance(text, str) or len(text) > sensitivity.MAX_SCAN_CHARS:
        return NAME_EVALUATION_INCOMPLETE_REASON
    try:
        matched = sensitivity._name_evaluation(text)
    except Exception:  # noqa: BLE001 - fail closed without leaking text
        return NAME_EVALUATION_INCOMPLETE_REASON
    return NAME_EVALUATION_REASON if matched else ""


def _normalize(text: str) -> str:
    return " ".join(text.split()).casefold()


def _window_parameters() -> tuple[int, int]:
    threshold = max(2, int(MIN_OVERLAP_CHARS))
    kgram = max(1, min(16, threshold // 4))
    window = threshold - kgram + 1
    return kgram, window


def _kgram_hashes(text: str, kgram: int) -> Iterator[tuple[int, int]]:
    length = len(text)
    if length < kgram:
        return
    high = pow(_BASE, kgram - 1, 1 << 64)
    value = 0
    for char in text[:kgram]:
        value = (value * _BASE + ord(char)) & _MASK64
    yield 0, value
    for index in range(kgram, length):
        value = (
            value - (ord(text[index - kgram]) * high & _MASK64)
        ) & _MASK64
        value = (value * _BASE + ord(text[index])) & _MASK64
        yield index - kgram + 1, value


def _winnow(
    text: str, kgram: int, window_size: int
) -> Iterator[tuple[int, int]]:
    window: deque[tuple[int, int]] = deque()
    last = -1
    for index, value in _kgram_hashes(text, kgram):
        while window and window[-1][1] > value:
            window.pop()
        window.append((index, value))
        left = index - window_size + 1
        while window and window[0][0] < left:
            window.popleft()
        if left >= 0:
            position, minimum = window[0]
            if position != last:
                last = position
                yield position, minimum


def _same_metadata(first: os.stat_result, second: os.stat_result) -> bool:
    return (
        first.st_dev,
        first.st_ino,
        first.st_mode,
        first.st_nlink,
        first.st_size,
        first.st_mtime_ns,
        first.st_ctime_ns,
    ) == (
        second.st_dev,
        second.st_ino,
        second.st_mode,
        second.st_nlink,
        second.st_size,
        second.st_mtime_ns,
        second.st_ctime_ns,
    )


def _meets_overlap_threshold(
    shelf: str,
    shelf_position: int,
    archive: str,
    archive_position: int,
    kgram: int,
) -> bool:
    needed = max(0, int(MIN_OVERLAP_CHARS) - kgram)
    left = 0
    left_limit = min(needed, shelf_position, archive_position)
    while (
        left < left_limit
        and shelf[shelf_position - left - 1]
        == archive[archive_position - left - 1]
    ):
        left += 1
    right = 0
    right_limit = min(
        needed,
        len(shelf) - shelf_position - kgram,
        len(archive) - archive_position - kgram,
    )
    while (
        right < right_limit
        and shelf[shelf_position + kgram + right]
        == archive[archive_position + kgram + right]
    ):
        right += 1
    return left + kgram + right >= int(MIN_OVERLAP_CHARS)


class PrivateArchiveScanner:
    """Complete or failed comparison against the scanned private archive."""

    __slots__ = (
        "_comparisons",
        "_fingerprints",
        "_shelf_chars",
        "_shelf_incomplete",
        "_texts",
        "issue",
    )

    def __init__(
        self,
        issue: str = "",
        texts: tuple[str, ...] = (),
        fingerprints: dict[int, list[tuple[int, int]]] | None = None,
    ) -> None:
        self.issue = issue
        self._texts = texts
        self._fingerprints = fingerprints or {}
        self._comparisons = 0
        self._shelf_chars = 0
        self._shelf_incomplete = False

    def __repr__(self) -> str:
        return f"PrivateArchiveScanner(issue={self.issue!r})"

    def overlap_issue(self, text: object) -> str:
        """Return a fixed overlap or incomplete reason, or empty text."""
        if self.issue:
            return ""
        if self._shelf_incomplete:
            return PRIVATE_COMPARISON_INCOMPLETE_REASON
        if not isinstance(text, str) or len(text) > sensitivity.MAX_SCAN_CHARS:
            self._shelf_incomplete = True
            return PRIVATE_COMPARISON_INCOMPLETE_REASON
        self._shelf_chars += len(text)
        if self._shelf_chars > MAX_SHELF_SCAN_CHARS:
            self._shelf_incomplete = True
            return PRIVATE_COMPARISON_INCOMPLETE_REASON
        if not self._fingerprints:
            return ""
        normalized = _normalize(text)
        kgram, window_size = _window_parameters()
        if len(normalized) < kgram + window_size - 1:
            return ""
        try:
            for position, value in _winnow(normalized, kgram, window_size):
                entries = self._fingerprints.get(value)
                if not entries:
                    continue
                piece = normalized[position:position + kgram]
                for archive_index, archive_position in entries:
                    self._comparisons += 1
                    if self._comparisons > MAX_OVERLAP_COMPARISONS:
                        self._shelf_incomplete = True
                        return PRIVATE_COMPARISON_INCOMPLETE_REASON
                    archive_text = self._texts[archive_index]
                    if (
                        archive_text[archive_position:archive_position + kgram]
                        != piece
                    ):
                        continue
                    if _meets_overlap_threshold(
                        normalized,
                        position,
                        archive_text,
                        archive_position,
                        kgram,
                    ):
                        return PRIVATE_OVERLAP_REASON
        except Exception:  # noqa: BLE001 - fail closed without leaking text
            self._shelf_incomplete = True
            return PRIVATE_COMPARISON_INCOMPLETE_REASON
        return ""


class _Collector:
    __slots__ = ("entries", "reason", "texts", "total_bytes", "total_chars")

    def __init__(self) -> None:
        self.entries = 0
        self.total_bytes = 0
        self.total_chars = 0
        self.texts: list[str] = []
        self.reason = ""


def _directory_flags() -> int:
    return (
        os.O_RDONLY
        | os.O_DIRECTORY
        | os.O_NOFOLLOW
        | os.O_CLOEXEC
    )


def _file_flags() -> int:
    return (
        os.O_RDONLY
        | os.O_NOFOLLOW
        | os.O_NONBLOCK
        | os.O_CLOEXEC
    )


def _secure_io_supported() -> bool:
    if not all(
        hasattr(os, name)
        for name in ("O_DIRECTORY", "O_NOFOLLOW", "O_NONBLOCK", "O_CLOEXEC")
    ):
        return False
    return (
        os.open in os.supports_dir_fd
        and os.stat in os.supports_dir_fd
        and os.scandir in os.supports_fd
    )


def _open_archive_chain(
    root: Path,
) -> tuple[int | None, tuple[tuple[int, int], ...], str]:
    flags = _directory_flags()
    try:
        fd = os.open(root, flags)
    except OSError:
        return None, (), _REASON_UNAVAILABLE
    identities: list[tuple[int, int]] = []
    not_private = False
    for part in _ARCHIVE_PARTS:
        try:
            named = os.stat(part, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            os.close(fd)
            return None, (), "absent"
        except OSError as exc:
            os.close(fd)
            if exc.errno in {errno.EACCES, errno.EPERM}:
                return None, (), _REASON_UNREADABLE
            return None, (), _REASON_UNAVAILABLE
        if stat_module.S_ISLNK(named.st_mode):
            os.close(fd)
            return None, (), _REASON_SYMLINK
        if not stat_module.S_ISDIR(named.st_mode):
            os.close(fd)
            return None, (), _REASON_NOT_DIR
        if stat_module.S_IMODE(named.st_mode) & _PRIVATE_MODE_MASK:
            not_private = True
        try:
            child = os.open(part, flags, dir_fd=fd)
        except FileNotFoundError:
            os.close(fd)
            return None, (), _REASON_CHANGED
        except OSError as exc:
            os.close(fd)
            if exc.errno == errno.ELOOP:
                return None, (), _REASON_SYMLINK
            if exc.errno == errno.ENOTDIR:
                return None, (), _REASON_NOT_DIR
            if exc.errno in {errno.EACCES, errno.EPERM}:
                return None, (), _REASON_UNREADABLE
            return None, (), _REASON_UNAVAILABLE
        try:
            opened = os.fstat(child)
        except OSError:
            os.close(child)
            os.close(fd)
            return None, (), _REASON_CHANGED
        if (named.st_dev, named.st_ino) != (opened.st_dev, opened.st_ino):
            os.close(child)
            os.close(fd)
            return None, (), _REASON_CHANGED
        if not stat_module.S_ISDIR(opened.st_mode):
            os.close(child)
            os.close(fd)
            return None, (), _REASON_NOT_DIR
        if stat_module.S_IMODE(opened.st_mode) & _PRIVATE_MODE_MASK:
            not_private = True
        identities.append((opened.st_dev, opened.st_ino))
        os.close(fd)
        fd = child
    if not_private:
        os.close(fd)
        return None, (), _REASON_NOT_PRIVATE
    return fd, tuple(identities), ""


def _bounded_names(
    dir_fd: int, limit: int
) -> tuple[list[str] | None, str]:
    names: list[str] = []
    try:
        with os.scandir(dir_fd) as entries:
            for entry in islice(entries, limit):
                names.append(entry.name)
    except OSError:
        return None, _REASON_UNREADABLE
    names.sort()
    return names, ""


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


def _read_private_file(
    parent_fd: int,
    name: str,
    max_bytes: int,
    expected: os.stat_result,
) -> tuple[bytes | None, str]:
    try:
        fd = os.open(name, _file_flags(), dir_fd=parent_fd)
    except FileNotFoundError:
        return None, _REASON_CHANGED
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return None, _REASON_SYMLINK
        if exc.errno in {errno.EACCES, errno.EPERM}:
            return None, _REASON_UNREADABLE
        return None, _REASON_UNAVAILABLE
    try:
        try:
            before = os.fstat(fd)
        except OSError:
            return None, _REASON_CHANGED
        if not stat_module.S_ISREG(before.st_mode):
            return None, _REASON_ENTRY
        if not _same_metadata(expected, before):
            return None, _REASON_CHANGED
        if stat_module.S_IMODE(before.st_mode) & _PRIVATE_MODE_MASK:
            return None, _REASON_NOT_PRIVATE
        if before.st_size > max_bytes:
            return None, _REASON_LIMIT
        try:
            data = _read_fd(fd, max_bytes)
            after = os.fstat(fd)
        except OSError:
            return None, _REASON_UNREADABLE
    finally:
        os.close(fd)
    if not _same_metadata(before, after):
        return None, _REASON_CHANGED
    if stat_module.S_IMODE(after.st_mode) & _PRIVATE_MODE_MASK:
        return None, _REASON_NOT_PRIVATE
    if len(data) > max_bytes:
        return None, _REASON_LIMIT
    if len(data) != before.st_size or after.st_size != before.st_size:
        return None, _REASON_CHANGED
    try:
        named = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except OSError:
        return None, _REASON_CHANGED
    if not stat_module.S_ISREG(named.st_mode):
        return None, _REASON_CHANGED
    if not _same_metadata(before, named):
        return None, _REASON_CHANGED
    if stat_module.S_IMODE(named.st_mode) & _PRIVATE_MODE_MASK:
        return None, _REASON_NOT_PRIVATE
    return data, ""


def _verify_directory_snapshot(
    dir_fd: int,
    directory_before: os.stat_result,
    snapshot: list[tuple[str, os.stat_result]],
    collector: _Collector,
) -> None:
    try:
        current_dir = os.fstat(dir_fd)
    except OSError:
        collector.reason = _REASON_CHANGED
        return
    if not stat_module.S_ISDIR(current_dir.st_mode):
        collector.reason = _REASON_CHANGED
        return
    if not _same_metadata(directory_before, current_dir):
        collector.reason = _REASON_CHANGED
        return
    names, error = _bounded_names(dir_fd, len(snapshot) + 1)
    if names is None:
        collector.reason = error
        return
    if names != [name for name, _ in snapshot]:
        collector.reason = _REASON_CHANGED
        return
    for name, info in snapshot:
        try:
            current = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        except OSError:
            collector.reason = _REASON_CHANGED
            return
        if not _same_metadata(info, current):
            collector.reason = _REASON_CHANGED
            return


def _walk_archive(dir_fd: int, depth: int, collector: _Collector) -> None:
    if collector.reason:
        return
    try:
        directory_before = os.fstat(dir_fd)
    except OSError:
        collector.reason = _REASON_CHANGED
        return
    if not stat_module.S_ISDIR(directory_before.st_mode):
        collector.reason = _REASON_NOT_DIR
        return
    remaining = max(0, MAX_ARCHIVE_ENTRIES - collector.entries)
    names, error = _bounded_names(dir_fd, remaining + 1)
    if names is None:
        collector.reason = error
        return
    snapshot: list[tuple[str, os.stat_result]] = []
    for name in names:
        collector.entries += 1
        if collector.entries > MAX_ARCHIVE_ENTRIES:
            collector.reason = _REASON_LIMIT
            return
        try:
            info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        except OSError:
            collector.reason = _REASON_UNREADABLE
            return
        if stat_module.S_ISLNK(info.st_mode):
            collector.reason = _REASON_SYMLINK
            return
        if not (
            stat_module.S_ISDIR(info.st_mode)
            or stat_module.S_ISREG(info.st_mode)
        ):
            collector.reason = _REASON_ENTRY
            return
        snapshot.append((name, info))
    for name, info in snapshot:
        if collector.reason:
            return
        if stat_module.S_ISDIR(info.st_mode):
            if depth >= MAX_ARCHIVE_DEPTH:
                collector.reason = _REASON_LIMIT
                return
            if stat_module.S_IMODE(info.st_mode) & _PRIVATE_MODE_MASK:
                collector.reason = _REASON_NOT_PRIVATE
                return
            try:
                child = os.open(name, _directory_flags(), dir_fd=dir_fd)
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    collector.reason = _REASON_SYMLINK
                elif exc.errno in {errno.EACCES, errno.EPERM}:
                    collector.reason = _REASON_UNREADABLE
                else:
                    collector.reason = _REASON_CHANGED
                return
            try:
                opened = os.fstat(child)
                if not stat_module.S_ISDIR(opened.st_mode):
                    collector.reason = _REASON_NOT_DIR
                    return
                if not _same_metadata(info, opened):
                    collector.reason = _REASON_CHANGED
                    return
                if (
                    stat_module.S_IMODE(opened.st_mode)
                    & _PRIVATE_MODE_MASK
                ):
                    collector.reason = _REASON_NOT_PRIVATE
                    return
                _walk_archive(child, depth + 1, collector)
            except OSError:
                collector.reason = _REASON_CHANGED
            finally:
                os.close(child)
            continue
        if stat_module.S_IMODE(info.st_mode) & _PRIVATE_MODE_MASK:
            collector.reason = _REASON_NOT_PRIVATE
            return
        if info.st_size > MAX_ARCHIVE_FILE_BYTES:
            collector.reason = _REASON_LIMIT
            return
        if (
            collector.total_bytes + info.st_size
            > MAX_ARCHIVE_TOTAL_BYTES
        ):
            collector.reason = _REASON_LIMIT
            return
        data, error = _read_private_file(
            dir_fd, name, MAX_ARCHIVE_FILE_BYTES, info
        )
        if error or data is None:
            collector.reason = error or _REASON_UNREADABLE
            return
        collector.total_bytes += len(data)
        if collector.total_bytes > MAX_ARCHIVE_TOTAL_BYTES:
            collector.reason = _REASON_LIMIT
            return
        if b"\x00" in data:
            collector.reason = _REASON_TEXT
            return
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            collector.reason = _REASON_TEXT
            return
        normalized = _normalize(text)
        if (
            collector.total_chars + len(normalized)
            > MAX_ARCHIVE_TOTAL_BYTES
        ):
            collector.reason = _REASON_LIMIT
            return
        collector.total_chars += len(normalized)
        collector.texts.append(normalized)
    if not collector.reason:
        _verify_directory_snapshot(
            dir_fd, directory_before, snapshot, collector
        )


def _build_fingerprints(
    texts: list[str],
) -> tuple[dict[int, list[tuple[int, int]]] | None, str]:
    kgram, window_size = _window_parameters()
    fingerprints: dict[int, list[tuple[int, int]]] = {}
    count = 0
    for index, text in enumerate(texts):
        if len(text) < kgram + window_size - 1:
            continue
        for position, value in _winnow(text, kgram, window_size):
            count += 1
            if count > MAX_ARCHIVE_FINGERPRINTS:
                return None, _REASON_LIMIT
            fingerprints.setdefault(value, []).append((index, position))
    return fingerprints, ""


def _git_privacy_issue(root: Path) -> str:
    try:
        preflight = ingestion.preflight_private_storage(root)
    except Exception:  # noqa: BLE001 - fail closed without leaking content
        return _REASON_GIT
    if preflight.ok:
        return ""
    reason = preflight.reason
    if "tracked by Git" in reason:
        return _REASON_GIT_TRACKED
    if "not ignored by Git" in reason:
        return _REASON_GIT_IGNORED
    if reason == "secure directory traversal unsupported on this platform":
        return _REASON_PLATFORM
    return _REASON_GIT


def _collect_archive_texts(
    root: Path,
) -> tuple[list[str] | None, str]:
    if not _secure_io_supported():
        return None, _REASON_PLATFORM
    try:
        root_path = Path(os.path.realpath(root))
    except OSError:
        return None, _REASON_UNAVAILABLE
    fd, identities, status = _open_archive_chain(root_path)
    if fd is None:
        if status == "absent":
            return None, ""
        return None, status
    collector = _Collector()
    try:
        git_issue = _git_privacy_issue(root_path)
        if git_issue:
            return None, git_issue
        _walk_archive(fd, 0, collector)
    finally:
        os.close(fd)
    if collector.reason:
        return None, collector.reason
    verified_fd, after, reason = _open_archive_chain(root_path)
    if verified_fd is None:
        if reason == "absent":
            return None, _REASON_CHANGED
        return None, reason
    os.close(verified_fd)
    if after != identities:
        return None, _REASON_CHANGED
    return collector.texts, ""


def scan_private_archive(root: Path) -> PrivateArchiveScanner:
    """Scan the private archive with bounds and fail-closed traversal."""
    try:
        texts, issue = _collect_archive_texts(root)
        if issue:
            return PrivateArchiveScanner(issue)
        if texts is None:
            return PrivateArchiveScanner()
        fingerprints, issue = _build_fingerprints(texts)
        if issue or fingerprints is None:
            return PrivateArchiveScanner(issue or _REASON_LIMIT)
        return PrivateArchiveScanner("", tuple(texts), fingerprints)
    except Exception:  # noqa: BLE001 - fail closed without leaking paths
        return PrivateArchiveScanner(_REASON_UNAVAILABLE)

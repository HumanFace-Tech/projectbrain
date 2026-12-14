"""Synthetic-only PB-006 isolated assessment prototype.

This module is a test prototype, not product integration and not approved for
live assessment. It stages an explicit set of approved synthetic repository
files into a disposable read-only workspace and runs a fake harness executable
with bubblewrap using only minimal runtime mounts, no host home/worktree/private
paths, no network, and no writable filesystem. Every failure, refusal, timeout,
cancellation or unsafe result fails closed with no accepted assessments.

Unproven production boundaries: this prototype does not establish that the
staged approved snapshot is race-safe against concurrent host filesystem
changes, and the minimal runtime mount set is verified only on the current
Linux host, not for production portability. Host runtime directories such as
`/usr`, `/bin`, and `/lib` are visible read-only inside the sandbox, so this is
not a fully host-private guarantee. Nothing here claims production readiness.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import stat
import subprocess
import tempfile
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from projectbrain.discovery import EXCLUSION_REASONS, MAX_FILE_BYTES
from projectbrain.repository import CURATION_MANIFEST_PREFIX, secret_name
from projectbrain.safepath import path_is_escaping, safe_relative

MAX_INPUTS = 32
MAX_NOTE_CHARS = 4000
MAX_OUTPUT_BYTES = 1_000_000
POLL_SECONDS = 0.05
TERMINATE_WAIT_SECONDS = 1.0
POST_TERMINATE_SECONDS = 1.0
RUNTIME_DIRS = ("/usr", "/bin", "/lib", "/lib64")


@dataclass(frozen=True)
class Assessment:
    path: str
    note: str = ""


@dataclass(frozen=True)
class AssessmentResult:
    status: str
    assessments: tuple[Assessment, ...] = ()
    reason: str = ""


def _fail(status: str, reason: str) -> AssessmentResult:
    return AssessmentResult(status=status, assessments=(), reason=reason)


def _validate_relative(relative: str, knowledge_path: str | None) -> Path:
    if not isinstance(relative, str) or not relative or "\\" in relative:
        raise ValueError("unsafe input path")
    if path_is_escaping(relative):
        raise ValueError("unsafe input path")
    path = safe_relative(relative)
    if path.as_posix() != relative:
        raise ValueError("unsafe input path")
    knowledge_parts: tuple[str, ...] = ()
    if knowledge_path:
        knowledge_parts = PurePosixPath(
            knowledge_path.replace("\\", "/").strip("/")
        ).parts
    for index, part in enumerate(path.parts):
        if part.lower() in EXCLUSION_REASONS:
            raise ValueError("excluded input path")
        if secret_name(part) or part.startswith(CURATION_MANIFEST_PREFIX):
            raise ValueError("excluded input path")
        if knowledge_parts and path.parts[: len(knowledge_parts)] == knowledge_parts:
            raise ValueError("excluded input path")
    return path


def _read_source(root: Path, relative: Path) -> bytes:
    current = root
    parts = relative.parts
    for index, part in enumerate(parts):
        current = current / part
        try:
            info = os.lstat(current)
        except OSError as exc:
            raise ValueError("approved input unavailable") from exc
        if stat.S_ISLNK(info.st_mode):
            raise ValueError("symlink input rejected")
        if index < len(parts) - 1 and not stat.S_ISDIR(info.st_mode):
            raise ValueError("input parent is not a directory")
        if index == len(parts) - 1 and not stat.S_ISREG(info.st_mode):
            raise ValueError("input is not a regular file")
    root_real = Path(os.path.realpath(root))
    resolved = Path(os.path.realpath(root / relative))
    try:
        resolved.relative_to(root_real)
    except ValueError as exc:
        raise ValueError("input escapes repository") from exc
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(root / relative, flags)
    except OSError as exc:
        raise ValueError("approved input unavailable") from exc
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_FILE_BYTES:
            raise ValueError("unsafe input file")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(descriptor, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_FILE_BYTES:
                raise ValueError("input exceeds bound")
            chunks.append(chunk)
    finally:
        os.close(descriptor)
    return b"".join(chunks)


def _verify_staged(workspace: Path, expected: Sequence[str]) -> None:
    seen: list[str] = []
    for directory, dirs, files in os.walk(workspace, followlinks=False):
        base = Path(directory)
        for name in dirs:
            if (base / name).is_symlink():
                raise ValueError("staged symlink")
        for name in files:
            path = base / name
            info = os.lstat(path)
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("staged non-regular file")
            seen.append(path.relative_to(workspace).as_posix())
    if sorted(seen) != sorted(expected):
        raise ValueError("staged inputs differ from approved set")


def _stage_inputs(
    root: Path,
    approved: Sequence[str],
    workspace: Path,
    knowledge_path: str | None,
) -> tuple[str, ...]:
    if not root.is_dir():
        raise ValueError("repository root is not a directory")
    if not approved or len(approved) > MAX_INPUTS:
        raise ValueError("approved input count out of bounds")
    selected: list[str] = []
    for relative_text in sorted(set(approved)):
        relative = _validate_relative(relative_text, knowledge_path)
        content = _read_source(root, relative)
        target = workspace / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("xb") as stream:
            stream.write(content)
        selected.append(relative.as_posix())
    _verify_staged(workspace, selected)
    return tuple(selected)


def _validate_executable(executable: Path) -> Path:
    path = Path(os.path.abspath(executable))
    info = os.lstat(path)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise ValueError("executable must be a regular file")
    if not os.access(path, os.X_OK):
        raise ValueError("executable is not executable")
    return path


def _command(
    bwrap: str,
    executable: Path,
    workspace: Path,
    arguments: Sequence[str],
) -> list[str]:
    argv = [bwrap]
    for mount in RUNTIME_DIRS:
        if Path(mount).exists():
            argv += ["--ro-bind", mount, mount]
    argv += [
        "--ro-bind", str(executable), "/app/harness",
        "--ro-bind", str(workspace), "/work",
        "--remount-ro", "/",
        "--unshare-net",
        "--unshare-pid",
        "--unshare-ipc",
        "--unshare-uts",
        "--die-with-parent",
        "--new-session",
        "--clearenv",
        "--setenv", "PATH", "/usr/bin:/bin",
        "--setenv", "HOME", "/nonexistent",
        "--setenv", "LANG", "C.UTF-8",
        "--chdir", "/work",
        "--", "/app/harness", *arguments,
    ]
    return argv


def _close_pipes(process: subprocess.Popen[bytes]) -> None:
    for stream in (process.stdout, process.stderr):
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass


def _bounded_communicate(process: subprocess.Popen[bytes]) -> tuple[bytes, bytes]:
    try:
        return process.communicate(timeout=POST_TERMINATE_SECONDS)
    except subprocess.TimeoutExpired:
        _close_pipes(process)
        try:
            process.wait(timeout=POST_TERMINATE_SECONDS)
        except subprocess.TimeoutExpired:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            try:
                process.wait(timeout=POST_TERMINATE_SECONDS)
            except subprocess.TimeoutExpired:
                pass
        return b"", b""


def _terminate(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is None:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            try:
                process.kill()
            except ProcessLookupError:
                pass
        try:
            process.wait(timeout=TERMINATE_WAIT_SECONDS)
        except subprocess.TimeoutExpired:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            try:
                process.wait(timeout=TERMINATE_WAIT_SECONDS)
            except subprocess.TimeoutExpired:
                pass


def _stop_and_collect(process: subprocess.Popen[bytes]) -> tuple[bytes, bytes]:
    _terminate(process)
    return _bounded_communicate(process)


def _run(
    argv: Sequence[str], timeout: float, cancel: threading.Event | None,
) -> tuple[str, int | None, bytes, bytes]:
    process = subprocess.Popen(
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env={"PATH": "/usr/bin:/bin"},
        start_new_session=True,
    )
    deadline = time.monotonic() + timeout
    try:
        while True:
            if cancel is not None and cancel.is_set():
                out, err = _stop_and_collect(process)
                return "cancelled", process.returncode, out, err
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                out, err = _stop_and_collect(process)
                return "timed_out", process.returncode, out, err
            try:
                out, err = process.communicate(timeout=min(POLL_SECONDS, remaining))
                return "finished", process.returncode, out, err
            except subprocess.TimeoutExpired:
                continue
    except BaseException:
        _stop_and_collect(process)
        raise


def _parse_result(
    returncode: int | None,
    stdout: bytes,
    approved: tuple[str, ...],
) -> AssessmentResult:
    if len(stdout) > MAX_OUTPUT_BYTES:
        return _fail("rejected", "runner output exceeds bound")
    if returncode != 0:
        return _fail("failed", "runner failed")
    try:
        payload = json.loads(stdout.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return _fail("rejected", "runner output is not valid JSON")
    if not isinstance(payload, dict):
        return _fail("rejected", "runner output has invalid shape")
    status = payload.get("status")
    if status == "refused":
        return _fail("refused", "runner refused assessment")
    if status != "ok":
        return _fail("rejected", "runner output has invalid status")
    items = payload.get("assessments")
    if not isinstance(items, list) or len(items) > MAX_INPUTS:
        return _fail("rejected", "runner output has invalid assessments")
    approved_set = set(approved)
    seen: set[str] = set()
    assessments: list[Assessment] = []
    for item in items:
        if not isinstance(item, dict):
            return _fail("rejected", "runner output has invalid assessment")
        path = item.get("path")
        note = item.get("note", "")
        if not isinstance(path, str) or not isinstance(note, str):
            return _fail("rejected", "runner output has invalid assessment")
        if "\\" in path or path_is_escaping(path) or path not in approved_set:
            return _fail("rejected", "result path is outside approved inputs")
        if path in seen or len(note) > MAX_NOTE_CHARS:
            return _fail("rejected", "runner output has invalid assessment")
        seen.add(path)
        assessments.append(Assessment(path=path, note=note))
    return AssessmentResult(status="ok", assessments=tuple(assessments))


def assess(
    root: Path,
    approved: Sequence[str],
    executable: Path,
    *,
    arguments: Sequence[str] = (),
    timeout: float = 30.0,
    cancel: threading.Event | None = None,
    knowledge_path: str | None = "knowledge",
) -> AssessmentResult:
    """Assess approved synthetic inputs in an isolated read-only workspace."""
    if cancel is not None and cancel.is_set():
        return _fail("cancelled", "assessment cancelled before launch")
    bwrap = shutil.which("bwrap")
    if bwrap is None:
        return _fail("unavailable", "bubblewrap unavailable")
    if timeout <= 0:
        return _fail("failed", "invalid timeout")
    if not all(isinstance(argument, str) for argument in arguments):
        return _fail("failed", "invalid runner arguments")
    try:
        executable_path = _validate_executable(executable)
    except (OSError, ValueError):
        return _fail("blocked", "runner executable is invalid")
    try:
        with tempfile.TemporaryDirectory(prefix="pb-isolated-assessment-") as temp:
            workspace = Path(temp) / "work"
            workspace.mkdir(mode=0o700)
            try:
                staged = _stage_inputs(root, approved, workspace, knowledge_path)
            except (OSError, ValueError):
                return _fail("blocked", "approved inputs failed validation")
            argv = _command(bwrap, executable_path, workspace, arguments)
            state, returncode, stdout, _stderr = _run(argv, timeout, cancel)
            if state == "timed_out":
                return _fail("timed_out", "assessment timed out")
            if state == "cancelled":
                return _fail("cancelled", "assessment cancelled")
            return _parse_result(returncode, stdout, staged)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        return _fail("failed", "isolation runner failed")

"""Read-only adapter for the model catalog OpenCode advertises.

The adapter shells out to `opencode models` with no shell and no extra flags,
reads a bounded amount of stdout, and returns the exact `provider/model` IDs
that OpenCode advertises. It never queries a model, never writes native
configuration, and never surfaces raw subprocess diagnostics: every failure
mode resolves to an unavailable catalog with a fixed, safe reason.
"""

from __future__ import annotations

import os
import re
import selectors
import shutil
import signal
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import NamedTuple

from .repository import control_format_characters

__all__ = [
    "DEFAULT_EXECUTABLE",
    "DEFAULT_TIMEOUT_SECONDS",
    "MAX_MODELS",
    "MAX_MODEL_ID_LENGTH",
    "MAX_OUTPUT_BYTES",
    "MODEL_ID_PATTERN",
    "ModelCatalog",
    "REASONS",
    "REASON_AVAILABLE",
    "REASON_CANCELLED",
    "REASON_EMPTY",
    "REASON_FAILED",
    "REASON_LAUNCH",
    "REASON_MALFORMED",
    "REASON_MISSING",
    "REASON_TIMEOUT",
    "REASON_TOO_LARGE",
    "advertised_models",
    "is_valid_model_id",
]

DEFAULT_EXECUTABLE = "opencode"
DEFAULT_TIMEOUT_SECONDS = 10.0
MAX_OUTPUT_BYTES = 262_144
MAX_MODELS = 2_000
MAX_MODEL_ID_LENGTH = 200

REASON_MISSING = "opencode executable not found"
REASON_LAUNCH = "opencode models could not be launched"
REASON_FAILED = "opencode models exited with a nonzero status"
REASON_EMPTY = "opencode models returned no output"
REASON_MALFORMED = "opencode models returned no valid model identifiers"
REASON_TIMEOUT = "opencode models timed out"
REASON_TOO_LARGE = "opencode models output exceeded the supported limit"
REASON_CANCELLED = "opencode models read was cancelled"
REASON_AVAILABLE = "opencode models advertised a catalog"

REASONS = frozenset({
    REASON_AVAILABLE,
    REASON_MISSING,
    REASON_LAUNCH,
    REASON_FAILED,
    REASON_EMPTY,
    REASON_MALFORMED,
    REASON_TIMEOUT,
    REASON_TOO_LARGE,
    REASON_CANCELLED,
})

_SEGMENT = r"[@~]?[A-Za-z0-9][A-Za-z0-9._:+@-]*"
MODEL_ID_PATTERN = re.compile(rf"{_SEGMENT}/{_SEGMENT}(?:/{_SEGMENT})*")

_CHUNK_BYTES = 65_536
_POLL_SECONDS = 0.05
_REAP_SECONDS = 1.0


@dataclass(frozen=True)
class ModelCatalog:
    """Outcome of one catalog read.

    `models` holds exact advertised IDs in advertised order, deduplicated.
    `available` is True only when a non-empty catalog of valid IDs was read.
    `filtered` counts output lines that were not valid model identifiers.
    `reason` is a fixed safe string; it never contains subprocess output.
    """

    available: bool
    models: tuple[str, ...]
    reason: str
    status: int | None = None
    filtered: int = 0

    @property
    def empty(self) -> bool:
        return not self.models


def is_valid_model_id(value: str) -> bool:
    """Return True for a safe `provider/model` identifier.

    Safe means the shape OpenCode uses for models: no whitespace, because the
    CLI cannot address a model whose ID contains whitespace, no control or
    format characters, and no shell metacharacters. A segment may start with
    `@` or `~`.
    """
    if not isinstance(value, str) or not value or len(value) > MAX_MODEL_ID_LENGTH:
        return False
    if any(char.isspace() for char in value):
        return False
    if control_format_characters(value):
        return False
    return bool(MODEL_ID_PATTERN.fullmatch(value))


class _Run(NamedTuple):
    outcome: str
    status: int | None
    text: str


def advertised_models(
    executable: str | None = None,
    *,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    max_output_bytes: int = MAX_OUTPUT_BYTES,
    max_models: int = MAX_MODELS,
    cancel: threading.Event | None = None,
) -> ModelCatalog:
    """Read the models OpenCode advertises without changing any state.

    Returns an unavailable catalog for a missing executable, a launch failure,
    a nonzero exit status, empty output, output without any valid identifier,
    a timeout, a cancellation, or output larger than the supported bounds.
    """
    if timeout <= 0:
        return ModelCatalog(False, (), REASON_TIMEOUT)
    if max_output_bytes <= 0 or max_models <= 0:
        return ModelCatalog(False, (), REASON_TOO_LARGE)
    if cancel is not None and cancel.is_set():
        return ModelCatalog(False, (), REASON_CANCELLED)
    path = shutil.which(executable or DEFAULT_EXECUTABLE)
    if not path:
        return ModelCatalog(False, (), REASON_MISSING)
    run = _read_models(path, timeout, max_output_bytes, cancel)
    if run.outcome == "timeout":
        return ModelCatalog(False, (), REASON_TIMEOUT)
    if run.outcome == "too_large":
        return ModelCatalog(False, (), REASON_TOO_LARGE)
    if run.outcome == "cancelled":
        return ModelCatalog(False, (), REASON_CANCELLED)
    if run.outcome == "launch":
        return ModelCatalog(False, (), REASON_LAUNCH)
    if run.status != 0:
        return ModelCatalog(False, (), REASON_FAILED, status=run.status)
    if not run.text.strip():
        return ModelCatalog(False, (), REASON_EMPTY)
    models, filtered, overflow = _parse_models(run.text, max_models)
    if overflow:
        return ModelCatalog(False, (), REASON_TOO_LARGE)
    if not models:
        return ModelCatalog(False, (), REASON_MALFORMED, filtered=filtered)
    return ModelCatalog(True, models, REASON_AVAILABLE, status=run.status, filtered=filtered)


def _parse_models(text: str, max_models: int) -> tuple[tuple[str, ...], int, bool]:
    """Split LF-delimited output into valid IDs, filtered lines and overflow.

    Only LF separates records and at most one terminal CR is removed, so a
    line that is malformed stays malformed instead of being cleaned up.
    """
    models: list[str] = []
    seen: set[str] = set()
    filtered = 0
    for raw_line in text.split("\n"):
        line = raw_line[:-1] if raw_line.endswith("\r") else raw_line
        if not line:
            continue
        if not is_valid_model_id(line):
            filtered += 1
            continue
        if line in seen:
            continue
        seen.add(line)
        if len(models) >= max_models:
            return tuple(models), filtered, True
        models.append(line)
    return tuple(models), filtered, False


def _read_models(
    path: str,
    timeout: float,
    max_output_bytes: int,
    cancel: threading.Event | None,
) -> _Run:
    """Run `opencode models` and return the bounded outcome.

    The outcome is "ok", "timeout", "too_large", "cancelled" or "launch".
    Only stdout is read; stderr is discarded so raw diagnostics can never
    reach a caller.
    """
    if os.name != "posix" or not hasattr(os, "waitid") or not hasattr(os, "WNOWAIT"):
        return _Run("launch", None, "")
    deadline = time.monotonic() + timeout
    try:
        process = subprocess.Popen(
            [path, "models"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            shell=False,
            start_new_session=True,
        )
    except OSError:
        return _Run("launch", None, "")
    owns_child = True
    try:
        return _collect(process, deadline, max_output_bytes, cancel)
    except ChildProcessError:
        owns_child = False
        return _Run("launch", None, "")
    except (OSError, ValueError):
        return _Run("launch", None, "")
    finally:
        if owns_child and process.returncode is None:
            _kill_group(process)
            try:
                process.wait(timeout=_REAP_SECONDS)
            except subprocess.TimeoutExpired:
                pass


def _collect(
    process: subprocess.Popen[bytes],
    deadline: float,
    max_output_bytes: int,
    cancel: threading.Event | None,
) -> _Run:
    buffer = bytearray()
    leader_exited = False
    eof = False
    stream = process.stdout
    assert stream is not None
    with stream, selectors.DefaultSelector() as selector:
        fd = stream.fileno()
        os.set_blocking(fd, False)
        selector.register(fd, selectors.EVENT_READ)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return _Run("timeout", None, "")
            if cancel is not None and cancel.is_set():
                return _Run("cancelled", None, "")
            if not leader_exited and _leader_exited(process):
                leader_exited = True
                # Signal the group before wait() releases the leader's PID.
                _kill_group(process)
            interval = min(remaining, _POLL_SECONDS)
            if eof:
                if leader_exited:
                    break
                time.sleep(interval)
                continue
            if not selector.select(interval):
                continue
            try:
                data = os.read(fd, min(_CHUNK_BYTES, max_output_bytes - len(buffer) + 1))
            except (BlockingIOError, InterruptedError):
                continue
            if not data:
                selector.unregister(fd)
                eof = True
                continue
            if len(buffer) + len(data) > max_output_bytes:
                return _Run("too_large", None, "")
            buffer.extend(data)
    status = process.wait()
    text = bytes(buffer).decode("utf-8", errors="replace")
    return _Run("ok", status, text)


def _leader_exited(process: subprocess.Popen[bytes]) -> bool:
    """Report whether the child exited, without reaping it.

    Reaping first would free the process ID, and that ID is also the process
    group ID, so a later group kill could reach an unrelated group.
    """
    result = os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG)
    return result is not None


def _kill_group(process: subprocess.Popen[bytes]) -> None:
    """Kill the child's process group so no descendant keeps the pipe open.

    The child leads its own session, so its process group ID is its process
    ID and the group survives the leader. The kill therefore also reaches
    descendants that inherited stdout after the leader already exited.
    """
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass

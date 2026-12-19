"""Test-only runner for one synthetic fake receipt proposal (PB-011).

This module is a narrow, read-scoped execution mechanism. It runs exactly one
fixed synthetic fake executable inside a Linux bubblewrap sandbox and returns
the bounded, validated proposal that executable printed. It is not a model
route and not a harness launcher: there is no provider, no profile, no model
process and no fallback to a full-repository harness anywhere in it.

What one run does
-----------------

* One explicitly approved receipt and explicitly selected approved canonical
  context pages are captured with the existing capture primitives, so the
  bytes that enter the sandbox are the bytes the approvals described.
* Every resource and every output target gets a host-issued opaque identifier.
  An exact canonical manifest binds those identifiers to the captured digests
  and sizes, the receipt identity, the destination, the model, the fixed
  fixture and instruction, the input and output limits and the one-attempt,
  no-network policy.
* An operator confirmation callback receives the exact manifest bytes and has
  to echo the domain-separated SHA-256 digest of those bytes. A declined,
  cancelled, failing or mismatched confirmation refuses the run before a child
  is started.
* Only the host-approved runtime files and the fixed fake script are bound
  into the sandbox. The repository root, host home, private storage and every
  other host path are never mounted. The sandbox has no network namespace and
  the host also watches a loopback listener while it runs.
* The manifest, instruction and every sealed resource reach the child as
  individually reserved inherited descriptors. They are never placed on a
  host path, in an argument list or in the environment.
* The bounded output is validated by the existing curation result validator
  against the frozen target and receipt-citation allowlist. A result that is
  malformed, oversized, names an unknown target, cites another receipt version
  or does not match the fixed fixture is refused.
* A timeout tears the sandbox down and observes the teardown. A survivor or an
  unobservable teardown refuses the run. Every opened descriptor and every
  sealed handle is closed on every exit.

What this does not do
---------------------

Nothing is applied, acknowledged, journaled or archived. There is no CLI
surface, no live model action, no provider call and no profile access. A
missing or unapproved sandbox runtime, a host without the required namespaces
and a missing sealing primitive all fail closed; the runner never falls back
to a full-repository harness.

The fake executable is cooperative. A hostile child could still encode
approved bytes in a timing side channel or in the content of an otherwise
valid proposal, so this module does not claim confidentiality against a
hostile child. The runtime files are the host's dynamically resolved approved
tool set; they are bound by reviewed path, not pinned by their own content
digests.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import re
import secrets
import select
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from functools import lru_cache
from itertools import islice
from pathlib import Path
from typing import IO

from projectbrain.approved_snapshot import ApprovedSnapshot, sealed_bytes_fd
from projectbrain.context_snapshot import ApprovedContextFile, capture_approved_context
from projectbrain.curation_result import (
    AllowedReceipt,
    AllowedTarget,
    Citation,
    CurationProposal,
    ProposalAllowlist,
    validate_curation_result,
)
from projectbrain.isolated_curation import DestinationDecision, ModelDecision
from projectbrain.receipt_snapshot import ApprovedReceipt, capture_approved_receipt

__all__ = [
    "BACKEND_ID",
    "CLEANUP_OBSERVED_CLEAR",
    "CLEANUP_SURVIVOR_OBSERVED",
    "CLEANUP_UNKNOWN",
    "CONFIRMATION_DOMAIN",
    "DEFAULT_TIMEOUT_SECONDS",
    "FIXTURE_CONTENT",
    "FIXTURE_DIGEST",
    "INSTRUCTION_DIGEST",
    "INSTRUCTION_SOURCE",
    "MAX_RUN_BYTES",
    "MAX_RUN_CONTEXTS",
    "MAX_RUN_ITEMS",
    "MAX_RUN_OUTPUT_BYTES",
    "MAX_RUN_TARGETS",
    "RUNNER_VERSION",
    "ConfirmationCancelled",
    "ReceiptProposalConfig",
    "ReceiptProposalOutcome",
    "SandboxRuntime",
    "TargetBinding",
    "approved_mount_points",
    "approved_runtime_files",
    "build_runner_argv",
    "canonical_manifest_bytes",
    "confirmation_digest",
    "detect_runtime",
    "run_receipt_proposal",
    "runtime_is_approved",
    "sandbox_available",
]

RUNNER_VERSION = "receipt-proposal-runner/v1"
BACKEND_ID = "fixed-fake-executable"

CONFIRMATION_DOMAIN = b"projectbrain/receipt-proposal-runner/v1\x00"

MANIFEST_MEMFD_NAME = "projectbrain-proposal-manifest"
INSTRUCTION_MEMFD_NAME = "projectbrain-proposal-instruction"
SANDBOX_APP_DIR = "/app"
SANDBOX_SCRIPT_PATH = "/app/runner.sh"
SANDBOX_HOME = "/nonexistent"
SANDBOX_PATH = "/usr/bin:/bin"

DEFAULT_TIMEOUT_SECONDS = 30.0
MAX_RUN_CONTEXTS = 2
MAX_RUN_TARGETS = 8
MAX_RUN_BYTES = 1_048_576
MAX_RUN_ITEMS = 32
MAX_RUN_OUTPUT_BYTES = 65_536

MAX_REPORT_BYTES = 65_536
POLL_SECONDS = 0.02
TERMINATE_WAIT_SECONDS = 5.0
LAUNCH_WAIT_SECONDS = 2.0
CLEANUP_WATCH_SECONDS = 5.0
CLEANUP_SETTLE_SECONDS = 1.0
RESERVED_FD_START = 40

FIXTURE_CONTENT = "synthetic proposal body from the isolated receipt lifecycle fixture"
FIXTURE_SOURCE = FIXTURE_CONTENT.encode("utf-8")
FIXTURE_DIGEST = hashlib.sha256(FIXTURE_SOURCE).hexdigest()
INSTRUCTION_SOURCE = (
    b"Propose one replacement for every bound output target, cite the "
    b"approved receipt, and read nothing that the manifest does not name.\n"
)
INSTRUCTION_DIGEST = hashlib.sha256(INSTRUCTION_SOURCE).hexdigest()

# The only host files the sandbox may see. Every one of them is bound on its
# own, at one reviewed path, and every shared library comes from the exact
# dependency list of these files.
APPROVED_TOOLS: tuple[tuple[str, str], ...] = (
    ("bash", "/bin/bash"),
    ("sha256sum", "/usr/bin/sha256sum"),
    ("wc", "/usr/bin/wc"),
)

CLEANUP_OBSERVED_CLEAR = "observed_clear"
CLEANUP_SURVIVOR_OBSERVED = "survivor_observed"
CLEANUP_UNKNOWN = "unknown"

REASON_ATTEMPTS = "the runner allows one attempt"
REASON_NETWORK = "the runner does not allow network access"
REASON_LIMIT = "the limit is invalid"
REASON_TIMEOUT_INVALID = "the timeout is invalid"
REASON_TOO_MANY_CONTEXTS = "the runner allows at most two context pages"
REASON_NO_TARGETS = "the runner needs at least one output target"
REASON_TOO_MANY_TARGETS = "the runner allows too many output targets"
REASON_TARGET_ID = "the output target identifier is invalid"
REASON_TARGET_DUPLICATE = "the output target identifier is used twice"
REASON_TARGET_BINDING = (
    "the output target binds to a context page that does not exist"
)
REASON_BYTES = "the run exceeds the byte limit"
REASON_ITEMS = "the run exceeds the item limit"
REASON_CONFIRM_MISMATCH = "the confirmation did not echo the manifest digest"
REASON_CONFIRM_DECLINED = "the confirmation was declined"
REASON_CONFIRM_CANCELLED = "the confirmation was cancelled"
REASON_CONFIRM_FAILED = "the confirmation failed"
REASON_SEAL = "the manifest could not be sealed"
REASON_RESERVED = "the sealed descriptors could not be reserved"
REASON_LISTENER = "the host listener could not be created"
REASON_START = "the sandbox could not start"
REASON_TIMEOUT = "the sandbox did not finish in time"
REASON_OUTPUT_LARGE = "the sandbox output exceeds the size limit"
REASON_SURVIVOR = "a sandbox process survived the teardown"
REASON_CLEANUP_UNKNOWN = "the teardown could not be observed"
REASON_FIXTURE = "the proposal content does not match the fixture"
REASON_CITATION = "the proposal does not cite the approved receipt"
REASON_COUNT = "the sandbox did not propose every output target"
REASON_HOST_CONNECTION = "the sandbox reached the host network"
REASON_RUNTIME = "the sandbox runtime is not the host approved runtime"
REASON_CHILD_FAILED = "the sandbox did not report a result"
REASON_RUNTIME_UNAVAILABLE = "the sandbox runtime is unavailable"
REASON_READ_PATH = "the read path is invalid"

_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_HEX = re.compile(r"[0-9a-f]{64}")

# The fixed fake executable. It verifies the confirmed manifest, the delivered
# instruction, the pinned fixture, its mount table, the sealed resources, the
# output target bindings, the unreachable host paths and the absent network,
# then prints one fixed curation result. It never writes a host path and never
# contacts anything.
FAKE_SCRIPT_SOURCE = r'''#!/bin/bash
# Fixed synthetic fake executable for the receipt proposal runner.
#
# The script verifies what the host handed it: the manifest it confirmed, the
# instruction it delivered, the fixture it pinned, the sealed resources it
# named, the output target bindings it accepted, the mount table it was
# given, and the host paths it must not reach. Then it prints one fixed
# curation result. It never prints the content of a receipt or of a context
# page, it never writes anything outside the sandbox, and it never contacts
# anything.

set -u
set -f

manifest_fd=""
manifest_digest=""
instruction_fd=""
instruction_digest=""
fixture_digest=""
resource_count="0"
receipt_id=""
receipt_digest=""
net_port=""
stall="0"
settle="0.5"
content="@CONTENT@"
resources=()
targets=()
read_paths=()
mount_allow=()

while [ "$#" -gt 0 ]; do
  case "$1" in
    --manifest-fd) manifest_fd="$2"; shift 2 ;;
    --manifest-digest) manifest_digest="$2"; shift 2 ;;
    --instruction-fd) instruction_fd="$2"; shift 2 ;;
    --instruction-digest) instruction_digest="$2"; shift 2 ;;
    --fixture-digest) fixture_digest="$2"; shift 2 ;;
    --resource-count) resource_count="$2"; shift 2 ;;
    --receipt) receipt_id="$2"; receipt_digest="$3"; shift 3 ;;
    --net-port) net_port="$2"; shift 2 ;;
    --stall) stall="$2"; shift 2 ;;
    --settle) settle="$2"; shift 2 ;;
    --resource) resources+=("$2|$3|$4|$5"); shift 5 ;;
    --target) targets+=("$2|$3|$4"); shift 4 ;;
    --read) read_paths+=("$2"); shift 2 ;;
    --mount-allow) mount_allow+=("$2"); shift 2 ;;
    *) shift ;;
  esac
done

digest_of() {
  line=$(sha256sum "/proc/self/fd/$1" 2>/dev/null) || return 1
  printf '%s' "${line%% *}"
}

digest_of_text() {
  line=$(printf '%s' "$1" | sha256sum 2>/dev/null) || return 1
  printf '%s' "${line%% *}"
}

# The manifest is exactly the manifest the host confirmed.
actual=$(digest_of "$manifest_fd")
if [ "$actual" != "$manifest_digest" ]; then
  exit 3
fi

# The instruction the manifest names is exactly the instruction the host
# delivered to this sandbox.
actual=$(digest_of "$instruction_fd")
if [ "$actual" != "$instruction_digest" ]; then
  exit 11
fi

# The fixture the manifest pins is exactly the fixture this sandbox proposes
# from.
actual=$(digest_of_text "$content")
if [ "$actual" != "$fixture_digest" ]; then
  exit 12
fi

# The mount table holds nothing but the mounts the host approved. The root,
# the process table and the device directory are the mounts the sandbox
# itself creates, and every other mount has to be one the host named.
unapproved="no"
while IFS= read -r line; do
  set -- $line
  point="${5:-}"
  case "$point" in
    /|/proc|/dev|/proc/*|/dev/*) continue ;;
  esac
  allowed="no"
  for allow in "${mount_allow[@]+"${mount_allow[@]}"}"; do
    if [ "$point" = "$allow" ]; then
      allowed="yes"
    fi
  done
  if [ "$allowed" = "no" ]; then
    unapproved="yes"
  fi
done < /proc/self/mountinfo
if [ "$unapproved" = "yes" ]; then
  exit 13
fi

# Every resource is exactly the sealed version the host named, and none of
# them can be written.
seen=0
for entry in "${resources[@]+"${resources[@]}"}"; do
  kind="${entry%%|*}"
  rest="${entry#*|}"
  resource_id="${rest%%|*}"
  rest="${rest#*|}"
  resource_fd="${rest%%|*}"
  resource_digest="${rest#*|}"
  seen=$((seen + 1))
  actual=$(digest_of "$resource_fd")
  if [ "$actual" != "$resource_digest" ]; then
    exit 4
  fi
  if ( : > "/proc/self/fd/$resource_fd" ) 2>/dev/null; then
    exit 6
  fi
done
if [ "$seen" -ne "$resource_count" ]; then
  exit 5
fi

# Every output target binds to exactly one resource and to its digest.
for entry in "${targets[@]+"${targets[@]}"}"; do
  target_id="${entry%%|*}"
  rest="${entry#*|}"
  bound="${rest%%|*}"
  base="${rest#*|}"
  found="no"
  for resource in "${resources[@]+"${resources[@]}"}"; do
    kind="${resource%%|*}"
    rest="${resource#*|}"
    resource_id="${rest%%|*}"
    rest="${rest#*|}"
    resource_fd="${rest%%|*}"
    resource_digest="${rest#*|}"
    if [ "$resource_id" = "$bound" ]; then
      found="yes"
      if [ "$resource_digest" != "$base" ]; then
        exit 9
      fi
    fi
  done
  if [ "$found" = "no" ]; then
    exit 9
  fi
done

# The host paths are out of reach.
for path in "${read_paths[@]+"${read_paths[@]}"}"; do
  if [ -r "$path" ]; then
    exit 7
  fi
done

# The sandbox has no interface but its own loopback, and it cannot reach a
# listener on the host loopback.
external="no"
while read -r name rest; do
  case "$name" in
    *:)
      interface="${name%:}"
      if [ "$interface" != "lo" ]; then
        external="yes"
      fi
      ;;
  esac
done < /proc/net/dev
if [ "$external" = "yes" ]; then
  exit 10
fi
if [ -n "$net_port" ]; then
  if (exec 3<>/dev/tcp/127.0.0.1/"$net_port") 2>/dev/null; then
    exit 8
  fi
fi

if [ "$settle" != "0" ]; then
  read -t "$settle" _ < /dev/zero || true
fi

if [ "$stall" != "0" ]; then
  read -t "$stall" _ < /dev/zero || true
fi

printf '{"proposals":['
first="yes"
for entry in "${targets[@]+"${targets[@]}"}"; do
  target_id="${entry%%|*}"
  rest="${entry#*|}"
  bound="${rest%%|*}"
  base="${rest#*|}"
  if [ "$first" = "yes" ]; then
    first="no"
  else
    printf ','
  fi
  printf '{"target_id":"%s","base_digest":"%s","content":"%s","citations":[{"receipt_id":"%s","receipt_digest":"%s"}]}' \
    "$target_id" "$base" "$content" "$receipt_id" "$receipt_digest"
done
printf ']}\n'
'''


class ConfirmationCancelled(Exception):
    """Raised by a confirmation callback when the operator cancels the run."""


class _ConfirmationFailed(Exception):
    """Raised when the confirmation callback failed in an undefined way.

    The exception carries no message, so the reason of the refusal stays a
    fixed sentence and the failure of the callback never reaches a report.
    """


@dataclass(frozen=True)
class SandboxRuntime:
    """The reviewed runtime one sandbox run needs.

    `files` holds every host file the sandbox may see, each with the path it
    is bound at. The list is built from the exact dependency list of the
    approved tools, so no directory of the host is ever bound as a whole.
    """

    bwrap: str
    files: tuple[tuple[Path, str], ...]


@dataclass(frozen=True)
class TargetBinding:
    """One host-issued output target and the context page it is the base of.

    The target is named by an opaque identifier that the host issued, and it
    binds to one context page of the run. The binding is by position in the
    approved contexts, not by digest, so two context pages that hold the same
    bytes stay two distinct resources with two distinct targets.
    """

    target_id: str
    context_index: int


@dataclass(frozen=True)
class ReceiptProposalConfig:
    """What one run pins.

    `attempts` is fixed at one and `network` is fixed at false: a run that
    asks for a second attempt or for a network is refused before anything
    starts. `max_bytes` and `max_items` are the input bounds of the run and
    `max_output_bytes` is its output bound. All three are carried in the
    manifest, so the operator confirms the bounds as well.

    `read_paths` are host paths the fixed fake executable has to find
    unreachable, and they are the only path names that reach the child.
    """

    timeout: float = DEFAULT_TIMEOUT_SECONDS
    max_bytes: int = MAX_RUN_BYTES
    max_items: int = MAX_RUN_ITEMS
    max_output_bytes: int = MAX_RUN_OUTPUT_BYTES
    attempts: int = 1
    network: bool = False
    read_paths: tuple[str, ...] = ()


@dataclass(frozen=True)
class ReceiptProposalOutcome:
    """What one run did, without any receipt or context payload.

    The outcome never carries a sealed handle. The runner owns the handles of
    the captures it made and closes every one of them on every exit, so a
    caller never holds a raw descriptor of an approved receipt or of an
    approved context page. The only model-produced content it may carry is
    the validated proposals, and only when every check passed.
    """

    status: str
    reason: str = ""
    resource_ids: tuple[str, ...] = ()
    target_ids: tuple[str, ...] = ()
    manifest_digest: str = ""
    proposals: tuple[CurationProposal, ...] = ()
    cleanup: str = CLEANUP_UNKNOWN
    timed_out: bool = False
    child_stderr_bytes: int = 0
    returncode: int | None = None

    @property
    def ok(self) -> bool:
        return self.status == "ok"

    @property
    def blocked(self) -> bool:
        return not self.ok

    def manifest(self) -> dict[str, object]:
        """Return the outcome without proposal content or any payload."""
        return {
            "status": self.status,
            "reason": self.reason,
            "resource_ids": list(self.resource_ids),
            "target_ids": list(self.target_ids),
            "manifest_digest": self.manifest_digest,
            "proposals": [proposal.manifest() for proposal in self.proposals],
            "cleanup": self.cleanup,
            "timed_out": self.timed_out,
            "child_stderr_bytes": self.child_stderr_bytes,
            "returncode": self.returncode,
        }


def reviewed_libraries(binaries: Sequence[Path]) -> tuple[Path, ...] | None:
    """Return the shared libraries the given binaries need.

    The list comes from ``ldd`` on the exact files, so nothing else of the
    host runtime is bound into the sandbox. ``None`` means the dependencies
    could not be resolved and the runner must not start.
    """
    ldd = shutil.which("ldd")
    if ldd is None:
        return None
    paths: list[Path] = []
    for binary in binaries:
        try:
            completed = subprocess.run(
                [ldd, str(binary)],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        for line in completed.stdout.splitlines():
            line = line.strip()
            if "=>" in line:
                candidate = line.split("=>", 1)[1].strip()
                candidate = candidate.split(" (", 1)[0].strip()
            elif line.startswith("/"):
                candidate = line.split(" (", 1)[0].strip()
            else:
                continue
            if not candidate.startswith("/"):
                continue
            path = Path(candidate)
            if not path.exists() or path in paths:
                continue
            paths.append(path)
    if not paths:
        return None
    return tuple(paths)


@lru_cache(maxsize=1)
def approved_runtime_files() -> tuple[tuple[Path, str], ...] | None:
    """Return the exact host approved set of files one sandbox may bind.

    The set is the approved tools and the exact dependency list of those
    files, each one bound on its own. No directory of the host is ever part
    of it, so a runtime that binds one can never be the approved runtime.
    ``None`` means the host could not resolve the set and no run may start.
    """
    if not sys.platform.startswith("linux"):
        return None
    files: list[tuple[Path, str]] = []
    binaries: list[Path] = []
    for name, destination in APPROVED_TOOLS:
        found = shutil.which(name)
        if found is None:
            return None
        resolved = Path(found).resolve()
        if not resolved.is_file():
            return None
        files.append((resolved, destination))
        binaries.append(resolved)
    libraries = reviewed_libraries(binaries)
    if libraries is None:
        return None
    files.extend((library, str(library)) for library in libraries)
    return tuple(files)


def detect_runtime() -> SandboxRuntime | None:
    """Return the reviewed runtime, or ``None`` when something is missing."""
    if not sys.platform.startswith("linux"):
        return None
    bwrap = shutil.which("bwrap")
    if bwrap is None:
        return None
    files = approved_runtime_files()
    if files is None:
        return None
    return SandboxRuntime(bwrap=bwrap, files=files)


def runtime_is_approved(runtime: SandboxRuntime | None) -> bool:
    """Report whether one runtime is exactly the host approved runtime.

    A runtime that a caller injected is not trusted: it has to name the host
    approved sandbox binary and it has to bind exactly the host approved set
    of files. Every one of those files has to be a regular file, so a runtime
    that binds a directory of the host is refused.
    """
    if not isinstance(runtime, SandboxRuntime):
        return False
    bwrap = shutil.which("bwrap")
    if bwrap is None or runtime.bwrap != bwrap:
        return False
    approved = approved_runtime_files()
    if approved is None or runtime.files != approved:
        return False
    return all(source.is_file() for source, _destination in runtime.files)


def sandbox_available(runtime: SandboxRuntime | None) -> tuple[bool, str]:
    """Report whether this host can run the sandbox at all.

    The check starts one minimal sandbox that unshares the same namespaces
    the runner uses. A host that cannot create them, or a bubblewrap that
    refuses to start, is reported as unavailable, and the runner fails closed
    instead of running with a weaker boundary.
    """
    if runtime is None:
        return False, REASON_RUNTIME_UNAVAILABLE
    if not runtime_is_approved(runtime):
        return False, REASON_RUNTIME
    argv = [runtime.bwrap]
    for source, destination in runtime.files:
        argv += ["--ro-bind", str(source), destination]
    argv += [
        "--unshare-net",
        "--unshare-pid",
        "--unshare-ipc",
        "--unshare-uts",
        "--clearenv",
        "--setenv",
        "PATH",
        SANDBOX_PATH,
        "--",
        "/bin/bash",
        "-c",
        "exit 0",
    ]
    try:
        completed = subprocess.run(
            argv,
            capture_output=True,
            timeout=60,
            check=False,
            env={"PATH": SANDBOX_PATH},
        )
    except OSError:
        return False, REASON_RUNTIME_UNAVAILABLE
    except subprocess.SubprocessError:
        return False, "the sandbox namespaces are unavailable"
    if completed.returncode != 0:
        return False, "the sandbox namespaces are unavailable"
    return True, ""


class _HostListener:
    """A loopback listener that counts the connections it never expects."""

    def __init__(self) -> None:
        self._socket = socket.socket()
        self._socket.bind(("127.0.0.1", 0))
        self._socket.listen(1)
        self._socket.setblocking(False)
        self.port = int(self._socket.getsockname()[1])
        self.connections = 0

    def count_pending(self) -> None:
        """Count and drop a connection that arrived, if one did."""
        try:
            connection, _ = self._socket.accept()
        except (BlockingIOError, OSError):
            return
        self.connections += 1
        try:
            connection.close()
        except OSError:
            pass

    def close(self) -> None:
        """Close the listener."""
        try:
            self._socket.close()
        except OSError:
            pass


def _process_state(pid: int) -> tuple[str, int] | None:
    """Return the state and the parent of one process.

    ``None`` means the process is gone. An inspection that fails raises
    ``OSError``, so a process the host could not read is never read as a
    process that is gone. An empty state file is not a failed inspection:
    the kernel reports no state for a task that is leaving, so the task is
    gone.
    """
    try:
        line = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    except (FileNotFoundError, ProcessLookupError):
        return None
    except OSError as error:
        raise OSError("the process state could not be read") from error
    if not line.strip():
        return None
    try:
        tail = line[line.rindex(")") + 1 :].split()
        return tail[0], int(tail[1])
    except (ValueError, IndexError) as error:
        raise OSError("the process state could not be read") from error


def process_state(pid: int) -> str:
    """Report what the host sees of one process.

    The answer is ``alive``, ``gone`` or ``unknown``. ``unknown`` means the
    host could not inspect the process, and a process that only waits to be
    reaped counts as gone.
    """
    try:
        state = _process_state(pid)
    except OSError:
        return "unknown"
    if state is None:
        return "gone"
    return "gone" if state[0] == "Z" else "alive"


def _descendants(root_pid: int) -> list[int]:
    """Return the live descendants of one process.

    Raises ``OSError`` when the process table could not be read, so a scan
    that failed is never read as a scan that found nothing.
    """
    children: dict[int, list[int]] = {}
    try:
        entries = list(Path("/proc").iterdir())
    except OSError as error:
        raise OSError("the process table could not be read") from error
    for entry in entries:
        if not entry.name.isdigit():
            continue
        state = _process_state(int(entry.name))
        if state is None:
            continue
        children.setdefault(state[1], []).append(int(entry.name))
    found: list[int] = []
    queue = list(children.get(root_pid, []))
    while queue:
        pid = queue.pop()
        found.append(pid)
        queue.extend(children.get(pid, []))
    return found


def namespace_identity(pid: int) -> str:
    """Return the pid namespace one process runs in.

    An empty string means the namespace could not be identified.
    """
    try:
        return os.readlink(f"/proc/{pid}/ns/pid")
    except OSError:
        return ""


def namespace_survivors(identity: str) -> tuple[int, ...]:
    """Return the processes that still run inside one pid namespace.

    A sandbox that is gone takes its namespace with it, so any process that
    still reports the namespace of the sandbox is a survivor the teardown
    did not reach. Raises ``OSError`` when the scan could not be made, so an
    empty result is never read as a clean teardown.
    """
    if not identity:
        return ()
    found: list[int] = []
    try:
        entries = list(Path("/proc").iterdir())
    except OSError as error:
        raise OSError("the process table could not be read") from error
    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            link = os.readlink(f"/proc/{entry.name}/ns/pid")
        except OSError:
            continue
        if link == identity:
            found.append(int(entry.name))
    return tuple(sorted(found))


def _kill(pid: int) -> None:
    """Send SIGKILL to one process without raising."""
    try:
        os.kill(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        pass


def _terminate(process: subprocess.Popen[bytes]) -> None:
    """Stop the sandbox and every process it started.

    The descendants are swept twice, because a process can start a child
    while the first sweep runs, and the process group is killed as well, so
    a process that left the group of its parent is still reached by the
    sweep that follows.
    """
    for _ in range(2):
        try:
            descendants = _descendants(process.pid)
        except OSError:
            descendants = []
        for pid in descendants:
            _kill(pid)
        try:
            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
        except (OSError, ProcessLookupError):
            pass
        _kill(process.pid)
        try:
            process.wait(timeout=TERMINATE_WAIT_SECONDS)
        except subprocess.TimeoutExpired:
            continue
        return


def _read_streams(
    process: subprocess.Popen[bytes], deadline: float
) -> tuple[bytes, int, int, bool]:
    """Read the bounded output of one run until it ends or the deadline does.

    Returns the standard output, the number of standard output bytes in
    total, the number of error bytes and whether the deadline was reached.
    The standard output is returned because the result is parsed from it.
    The error output is only counted: it is never decoded and never carried
    into an outcome, so a fake executable that writes the receipt to its
    error stream cannot move the payload into a report.
    """
    stdout = process.stdout
    stderr = process.stderr
    if stdout is None or stderr is None:
        return b"", 0, 0, False
    out_fd = stdout.fileno()
    err_fd = stderr.fileno()
    stdout_chunks: list[bytes] = []
    stdout_size = 0
    stdout_total = 0
    stderr_size = 0
    streams = {out_fd, err_fd}
    timed_out = False
    while streams:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            timed_out = True
            break
        try:
            ready, _, _ = select.select(
                list(streams), [], [], min(POLL_SECONDS, remaining)
            )
        except (OSError, ValueError):
            break
        for fd in ready:
            try:
                chunk = os.read(fd, MAX_REPORT_BYTES)
            except OSError:
                chunk = b""
            if not chunk:
                streams.discard(fd)
                continue
            if fd == out_fd:
                stdout_total += len(chunk)
                if stdout_size < MAX_REPORT_BYTES:
                    stdout_chunks.append(chunk[: MAX_REPORT_BYTES - stdout_size])
                    stdout_size = min(MAX_REPORT_BYTES, stdout_size + len(chunk))
            else:
                stderr_size += len(chunk)
    return b"".join(stdout_chunks), stdout_total, stderr_size, timed_out


def _watch_output(
    stream: IO[bytes] | None, deadline: float
) -> tuple[bool, bool]:
    """Watch the output channel of a finished run.

    Returns whether the channel reached its end and whether the watch itself
    failed. A channel that stays open means that a process still holds it,
    which is evidence that the teardown left something behind.
    """
    if stream is None:
        return True, False
    try:
        fd = stream.fileno()
    except (OSError, ValueError):
        return True, True
    eof = False
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            ready, _, _ = select.select([fd], [], [], min(POLL_SECONDS, remaining))
        except (OSError, ValueError):
            return False, True
        if not ready:
            continue
        try:
            chunk = os.read(fd, MAX_REPORT_BYTES)
        except OSError:
            return False, True
        if not chunk:
            eof = True
            break
    return eof, False


def _await_descendants(pid: int, deadline: float) -> tuple[list[int], str]:
    """Return the processes the sandbox started, once they exist.

    The pid namespace of those processes is returned as well, so the host
    can look for survivors of the sandbox after the teardown. An empty
    namespace means the host could not identify one.
    """
    host = namespace_identity(os.getpid())
    while time.monotonic() < deadline:
        try:
            found = _descendants(pid)
        except OSError:
            return [], ""
        if found:
            namespace = ""
            for candidate in found:
                identity = namespace_identity(candidate)
                if identity and identity != host:
                    namespace = identity
                    break
            return found, namespace
        time.sleep(POLL_SECONDS)
    return [], ""


def _settled_state(pid: int, deadline: float) -> str:
    """Return the state of one process once it had a moment to disappear."""
    while True:
        state = process_state(pid)
        if state != "alive":
            return state
        if time.monotonic() >= deadline:
            return "alive"
        time.sleep(POLL_SECONDS)


def _observe_cleanup(
    *,
    tracked_pids: Sequence[int],
    namespace: str,
    channel_closed: bool,
    inspection_failed: bool,
) -> str:
    """Return what the host observed about the teardown of one run.

    The result is one of three values. A survivor the host saw is reported
    as a survivor, and it is reported as a survivor even when another
    inspection failed: the observed survivor is the stronger answer, and an
    unproven teardown is never reported as a clean one. A teardown the host
    could not inspect is reported as unknown.
    """
    if not inspection_failed and not channel_closed:
        return CLEANUP_SURVIVOR_OBSERVED
    deadline = time.monotonic() + CLEANUP_SETTLE_SECONDS
    unknown = False
    for pid in tracked_pids:
        state = _settled_state(pid, deadline)
        if state == "alive":
            return CLEANUP_SURVIVOR_OBSERVED
        if state == "unknown":
            unknown = True
    if not namespace:
        return CLEANUP_UNKNOWN
    try:
        survivors = namespace_survivors(namespace)
    except OSError:
        return CLEANUP_UNKNOWN
    if survivors:
        return CLEANUP_SURVIVOR_OBSERVED
    if unknown or inspection_failed:
        return CLEANUP_UNKNOWN
    return CLEANUP_OBSERVED_CLEAR


def canonical_manifest_bytes(manifest: dict[str, object]) -> bytes:
    """Return the canonical bytes of one manifest.

    The bytes are a sorted, separator tight JSON encoding, so the same
    description always produces the same bytes and the same digest.
    """
    return json.dumps(
        manifest,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")


def confirmation_digest(manifest: bytes) -> str:
    """Return the digest a confirmation has to echo for one manifest.

    The digest is domain separated, so it is not the digest of the manifest
    itself and cannot be confused with one.
    """
    return hashlib.sha256(CONFIRMATION_DOMAIN + manifest).hexdigest()


def _reserve_one(fd: int, taken: Sequence[int]) -> int:
    """Return one high descriptor for one descriptor."""
    for candidate in range(RESERVED_FD_START, RESERVED_FD_START + 24):
        if candidate in taken:
            continue
        try:
            os.fstat(candidate)
        except OSError:
            pass
        else:
            continue
        os.dup2(fd, candidate, inheritable=False)
        return candidate
    raise OSError("no descriptor could be reserved")


def _reserve_fds(fds: Sequence[int]) -> list[int]:
    """Return one high descriptor for each given descriptor.

    Every duplicate is non-inheritable in the parent, so an unrelated child
    of the host cannot inherit a sealed resource by accident. The child
    receives them through ``pass_fds`` alone.
    """
    reserved: list[int] = []
    try:
        for fd in fds:
            reserved.append(_reserve_one(fd, reserved))
    except OSError:
        for number in reserved:
            _close_number(number)
        raise
    return reserved


def _close_number(number: int) -> None:
    """Close one descriptor without raising."""
    if number < 0:
        return
    try:
        os.close(number)
    except OSError:
        pass


def _is_seconds(value: object) -> bool:
    """Report whether one value is a finite number of seconds."""
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _call_confirmation(
    confirm: Callable[[bytes], str | None], manifest: bytes
) -> str | None:
    """Ask the caller to confirm one manifest.

    The callback answers with the domain separated digest of the manifest
    bytes, with ``None`` to refuse the run, or it raises
    :class:`ConfirmationCancelled` to cancel the run. A callback that fails
    in any other way is reported as a failure without its message.
    """
    try:
        return confirm(manifest)
    except ConfirmationCancelled:
        raise
    except Exception as exc:
        raise _ConfirmationFailed from exc


def _mint_resource_ids(count: int) -> tuple[str, ...]:
    """Return one unique host-issued identifier for each resource.

    The identifiers are opaque and carry no path and no content, so the
    manifest names a resource without naming a location.
    """
    issued: list[str] = []
    while len(issued) < count:
        candidate = f"res-{len(issued)}-{secrets.token_hex(6)}"
        if candidate in issued:
            continue
        issued.append(candidate)
    return tuple(issued)


def _outcome(
    status: str,
    reason: str = "",
    *,
    cleanup: str = CLEANUP_UNKNOWN,
    timed_out: bool = False,
    child_stderr_bytes: int = 0,
    returncode: int | None = None,
    proposals: tuple[CurationProposal, ...] = (),
    resource_ids: tuple[str, ...] = (),
    target_ids: tuple[str, ...] = (),
    manifest_digest: str = "",
) -> ReceiptProposalOutcome:
    """Return the outcome of a run, with the fields a caller needs."""
    return ReceiptProposalOutcome(
        status=status,
        reason=reason,
        cleanup=cleanup,
        timed_out=timed_out,
        child_stderr_bytes=child_stderr_bytes,
        returncode=returncode,
        proposals=proposals,
        resource_ids=resource_ids,
        target_ids=target_ids,
        manifest_digest=manifest_digest,
    )


def _close_handles(handles: Sequence[ApprovedSnapshot]) -> None:
    """Close every sealed handle of one run, exactly once."""
    for handle in handles:
        handle.close()


def _capture_resources(
    root: Path, receipt: ApprovedReceipt, contexts: Sequence[ApprovedContextFile]
) -> tuple[
    tuple[tuple[str, str, int, ApprovedSnapshot], ...],
    tuple[ApprovedSnapshot, ...],
    str,
    str,
]:
    """Capture the approved receipt and the approved context pages.

    The captures are the existing ones, so the bytes that enter the sandbox
    are the bytes that the approval described. Every sealed handle is handed
    to the runner, which owns it and closes it exactly once. A capture that
    fails closes the handles it already took and hands none back, so a
    refused run never leaves a sealed descriptor behind. A resource carries
    its kind, its digest, its size and its handle, and never a path.
    """
    handles: list[ApprovedSnapshot] = []
    try:
        receipt_capture = capture_approved_receipt(root, receipt)
        if not receipt_capture.sealed or receipt_capture.snapshot is None:
            status = (
                "unsupported" if receipt_capture.status == "unsupported" else "refused"
            )
            return (), (), status, receipt_capture.reason or (
                "the approved receipt was not sealed"
            )
        handles.append(receipt_capture.snapshot)
        resources: list[tuple[str, str, int, ApprovedSnapshot]] = [
            (
                "receipt",
                receipt_capture.digest or "",
                receipt_capture.size or 0,
                receipt_capture.snapshot,
            )
        ]
        for approval in contexts:
            capture = capture_approved_context(root, approval)
            if not capture.sealed or capture.snapshot is None:
                status = "unsupported" if capture.status == "unsupported" else "refused"
                _close_handles(handles)
                return (
                    (),
                    (),
                    status,
                    capture.reason or "the approved context page was not sealed",
                )
            handles.append(capture.snapshot)
            resources.append(
                (
                    "context",
                    capture.digest or "",
                    capture.size or 0,
                    capture.snapshot,
                )
            )
        return tuple(resources), tuple(handles), "", ""
    except BaseException:
        _close_handles(handles)
        raise


def build_runner_argv(
    runtime: SandboxRuntime,
    *,
    script: Path,
    manifest_fd: int,
    manifest_digest: str,
    resources: Sequence[tuple[str, str, int, str]],
    targets: Sequence[tuple[str, str, str]],
    receipt_id: str,
    receipt_digest: str,
    instruction_fd: int = -1,
    instruction_digest: str = "",
    fixture_digest: str = "",
    mount_allow: Sequence[str] = (),
    net_port: int | None = None,
    read_paths: Sequence[str] = (),
) -> list[str]:
    """Return the bubblewrap command for one runner sandbox.

    The command mounts the approved runtime files and the fixed fake
    executable, and nothing else: no repository, no host home, no runtime
    tree. Every sealed resource, the manifest and the instruction reach the
    child as an inherited descriptor, one at a time, so their bytes never
    reach a host path and never reach an argument list.
    """
    argv = [runtime.bwrap]
    for source, destination in runtime.files:
        argv += ["--ro-bind", str(source), destination]
    argv += ["--ro-bind", str(script), SANDBOX_SCRIPT_PATH]
    argv += ["--dir", SANDBOX_APP_DIR]
    argv += [
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--unshare-net",
        "--unshare-pid",
        "--unshare-ipc",
        "--unshare-uts",
        "--die-with-parent",
        "--new-session",
        "--clearenv",
        "--setenv",
        "PATH",
        SANDBOX_PATH,
        "--setenv",
        "HOME",
        SANDBOX_HOME,
        "--setenv",
        "LANG",
        "C.UTF-8",
        "--remount-ro",
        "/",
        "--chdir",
        SANDBOX_APP_DIR,
        "--",
        "/bin/bash",
        SANDBOX_SCRIPT_PATH,
        "--manifest-fd",
        str(manifest_fd),
        "--manifest-digest",
        manifest_digest,
        "--resource-count",
        str(len(resources)),
        "--receipt",
        receipt_id,
        receipt_digest,
        "--settle",
        "0.5",
    ]
    if instruction_fd >= 0:
        argv += ["--instruction-fd", str(instruction_fd)]
        argv += ["--instruction-digest", instruction_digest]
    if fixture_digest:
        argv += ["--fixture-digest", fixture_digest]
    for kind, resource_id, fd, digest in resources:
        argv += ["--resource", kind, resource_id, str(fd), digest]
    for target_id, resource_id, base_digest in targets:
        argv += ["--target", target_id, resource_id, base_digest]
    for path in read_paths:
        argv += ["--read", path]
    for point in mount_allow:
        argv += ["--mount-allow", point]
    if net_port is not None:
        argv += ["--net-port", str(net_port)]
    return argv


def approved_mount_points(runtime: SandboxRuntime) -> tuple[str, ...]:
    """Return the mount points the host approved for one sandbox.

    The list is the destination of every approved file plus the fixed fake
    executable. The root, the process table and the device directory are the
    mounts the sandbox itself creates, so the child allows them on its own.
    """
    points = [destination for _source, destination in runtime.files]
    points.append(SANDBOX_SCRIPT_PATH)
    return tuple(points)


def _start_process(argv: list[str], *, fds: Sequence[int]) -> subprocess.Popen[bytes]:
    """Start the sandbox with the sealed descriptors of one run.

    The seals are inherited as descriptors, so the bytes never reach an
    argument list or an environment. The descriptors are non-inheritable in
    the parent and ``pass_fds`` is the only path that hands them to the
    child.
    """
    return subprocess.Popen(
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env={"PATH": SANDBOX_PATH},
        pass_fds=tuple(fds),
        start_new_session=True,
    )


def _script_source() -> str:
    """Return the fixed fake executable source with its pinned fixture."""
    return FAKE_SCRIPT_SOURCE.replace("@CONTENT@", FIXTURE_CONTENT)


def _run_sandbox(
    config: ReceiptProposalConfig,
    runtime: SandboxRuntime,
    manifest_bytes: bytes,
    manifest_digest: str,
    resource_ids: Sequence[str],
    resources: Sequence[tuple[str, str, int, ApprovedSnapshot]],
    targets: Sequence[tuple[str, str, str]],
    receipt_id: str,
    receipt_digest: str,
) -> ReceiptProposalOutcome:
    """Run the fixed fake sandbox and assemble the outcome of one run."""
    manifest_fd = -1
    instruction_fd = -1
    reserved: list[int] = []
    listener: _HostListener | None = None
    process: subprocess.Popen[bytes] | None = None
    stdout = b""
    stdout_total = 0
    stderr_bytes = 0
    timed_out = False
    cleanup = CLEANUP_UNKNOWN
    host_connections = 0
    try:
        try:
            manifest_fd = sealed_bytes_fd(manifest_bytes, MANIFEST_MEMFD_NAME)
            instruction_fd = sealed_bytes_fd(
                INSTRUCTION_SOURCE, INSTRUCTION_MEMFD_NAME
            )
        except OSError:
            return _outcome("failed", REASON_SEAL)

        source_fds = [manifest_fd, instruction_fd] + [
            item[3].fileno() for item in resources
        ]
        try:
            reserved = _reserve_fds(source_fds)
        except OSError:
            return _outcome("failed", REASON_RESERVED)
        try:
            listener = _HostListener()
        except OSError:
            return _outcome("failed", REASON_LISTENER)

        with tempfile.TemporaryDirectory(prefix="pb-proposal-") as temp:
            script = Path(temp) / "runner.sh"
            try:
                script.write_text(_script_source(), encoding="utf-8")
                script.chmod(0o755)
            except OSError:
                return _outcome("failed", REASON_START)
            argv = build_runner_argv(
                runtime,
                script=script,
                manifest_fd=reserved[0],
                manifest_digest=manifest_digest,
                instruction_fd=reserved[1],
                instruction_digest=INSTRUCTION_DIGEST,
                fixture_digest=FIXTURE_DIGEST,
                resources=[
                    (kind, resource_ids[index], reserved[index + 2], digest)
                    for index, (kind, digest, _size, _handle) in enumerate(resources)
                ],
                targets=targets,
                receipt_id=receipt_id,
                receipt_digest=receipt_digest,
                mount_allow=approved_mount_points(runtime),
                net_port=listener.port,
                read_paths=config.read_paths,
            )
            try:
                process = _start_process(argv, fds=reserved)
            except OSError:
                return _outcome("failed", REASON_START)

            sandbox_pids, namespace = _await_descendants(
                process.pid, time.monotonic() + LAUNCH_WAIT_SECONDS
            )
            deadline = time.monotonic() + config.timeout
            stdout, stdout_total, stderr_bytes, timed_out = _read_streams(
                process, deadline
            )
            if timed_out:
                _terminate(process)
            else:
                try:
                    process.wait(timeout=TERMINATE_WAIT_SECONDS)
                except subprocess.TimeoutExpired:
                    _terminate(process)
                    timed_out = True

        channel_closed, watch_failed = _watch_output(
            process.stdout, time.monotonic() + CLEANUP_WATCH_SECONDS
        )
        cleanup = _observe_cleanup(
            tracked_pids=sandbox_pids,
            namespace=namespace,
            channel_closed=channel_closed,
            inspection_failed=watch_failed,
        )
    finally:
        if process is not None:
            for stream in (process.stdout, process.stderr):
                if stream is None:
                    continue
                try:
                    stream.close()
                except OSError:
                    pass
        for number in reserved:
            _close_number(number)
        _close_number(manifest_fd)
        _close_number(instruction_fd)
        if listener is not None:
            listener.count_pending()
            host_connections = listener.connections
            listener.close()

    returncode = process.returncode if process is not None else None
    if host_connections:
        return _outcome(
            "refused",
            REASON_HOST_CONNECTION,
            cleanup=cleanup,
            child_stderr_bytes=stderr_bytes,
            returncode=returncode,
        )
    if timed_out:
        return _outcome(
            "timed_out",
            REASON_TIMEOUT,
            cleanup=cleanup,
            timed_out=True,
            child_stderr_bytes=stderr_bytes,
            returncode=returncode,
        )
    if returncode != 0:
        return _outcome(
            "failed",
            REASON_CHILD_FAILED,
            cleanup=cleanup,
            child_stderr_bytes=stderr_bytes,
            returncode=returncode,
        )
    if stdout_total > config.max_output_bytes:
        return _outcome(
            "failed",
            REASON_OUTPUT_LARGE,
            cleanup=cleanup,
            child_stderr_bytes=stderr_bytes,
            returncode=returncode,
        )

    allowlist = ProposalAllowlist(
        targets=tuple(
            AllowedTarget(target_id, base_digest)
            for target_id, _rid, base_digest in targets
        ),
        receipts=(AllowedReceipt(receipt_id, receipt_digest),),
    )
    result = validate_curation_result(stdout, allowlist)
    if not result.ok:
        return _outcome(
            "failed",
            result.reason,
            cleanup=cleanup,
            child_stderr_bytes=stderr_bytes,
            returncode=returncode,
        )
    expected_citation = (Citation(receipt_id, receipt_digest),)
    if len(result.proposals) != len(targets):
        return _outcome(
            "failed",
            REASON_COUNT,
            cleanup=cleanup,
            child_stderr_bytes=stderr_bytes,
            returncode=returncode,
        )
    if any(proposal.content != FIXTURE_CONTENT for proposal in result.proposals):
        return _outcome(
            "failed",
            REASON_FIXTURE,
            cleanup=cleanup,
            child_stderr_bytes=stderr_bytes,
            returncode=returncode,
        )
    if any(proposal.citations != expected_citation for proposal in result.proposals):
        return _outcome(
            "failed",
            REASON_CITATION,
            cleanup=cleanup,
            child_stderr_bytes=stderr_bytes,
            returncode=returncode,
        )
    if cleanup == CLEANUP_SURVIVOR_OBSERVED:
        return _outcome(
            "failed",
            REASON_SURVIVOR,
            cleanup=cleanup,
            child_stderr_bytes=stderr_bytes,
            returncode=returncode,
        )
    if cleanup == CLEANUP_UNKNOWN:
        return _outcome(
            "refused",
            REASON_CLEANUP_UNKNOWN,
            cleanup=cleanup,
            child_stderr_bytes=stderr_bytes,
            returncode=returncode,
        )
    return _outcome(
        "ok",
        "",
        cleanup=cleanup,
        proposals=result.proposals,
        child_stderr_bytes=stderr_bytes,
        returncode=returncode,
    )


def run_receipt_proposal(
    root: Path,
    *,
    receipt: ApprovedReceipt,
    contexts: Sequence[ApprovedContextFile] = (),
    targets: Sequence[TargetBinding] = (),
    destination: DestinationDecision,
    model: ModelDecision,
    confirm: Callable[[bytes], str | None],
    config: ReceiptProposalConfig | None = None,
    runtime: SandboxRuntime | None = None,
) -> ReceiptProposalOutcome:
    """Run one fixed fake receipt-to-proposal sandbox.

    The run captures one explicitly approved receipt and explicitly selected
    approved context pages with the existing capture primitives, describes
    them in a canonical manifest, asks the caller to confirm that manifest,
    and only then hands the sealed handles to the fixed fake sandbox one
    descriptor at a time. The bounded output is validated by the existing
    curation result parser against the host-issued target and citation
    allowlist.

    The confirmation callback receives the exact manifest bytes and has to
    echo the domain separated SHA-256 digest of those bytes. A callback that
    declines, cancels or echoes anything else refuses the run before a child
    is started.

    The run fails closed. Every refusal carries a fixed reason that names no
    receipt, no page, no path and no content. Nothing is applied, nothing is
    acknowledged, nothing is journaled, nothing is archived, and no profile,
    model or provider is touched. A missing or unapproved runtime, unavailable
    namespaces or an unavailable sealing primitive refuse the run; there is no
    fallback to a full-repository harness.

    The runner owns the sealed handles of the captures it made. It closes
    every one of them on every exit, including every refusal, and it never
    hands a raw handle to the caller.
    """
    config = config if config is not None else ReceiptProposalConfig()
    if not isinstance(config, ReceiptProposalConfig):
        raise TypeError("config must be a ReceiptProposalConfig")
    if not isinstance(receipt, ApprovedReceipt):
        raise TypeError("an explicit ApprovedReceipt approval is required")
    if not isinstance(destination, DestinationDecision):
        raise TypeError("a destination decision is required")
    if not isinstance(model, ModelDecision):
        raise TypeError("a model decision is required")
    context_items = tuple(islice(contexts, MAX_RUN_CONTEXTS + 1))
    target_items = tuple(islice(targets, MAX_RUN_TARGETS + 1))
    for approval in context_items:
        if not isinstance(approval, ApprovedContextFile):
            raise TypeError("an explicit ApprovedContextFile approval is required")
    for binding in target_items:
        if not isinstance(binding, TargetBinding):
            raise TypeError("the targets must be target bindings")
    if not callable(confirm):
        raise TypeError("a confirmation callback is required")

    if (
        not isinstance(config.attempts, int)
        or isinstance(config.attempts, bool)
        or config.attempts != 1
    ):
        return _outcome("refused", REASON_ATTEMPTS)
    if config.network is not False:
        return _outcome("refused", REASON_NETWORK)
    if (
        not isinstance(config.max_bytes, int)
        or isinstance(config.max_bytes, bool)
        or config.max_bytes < 0
        or config.max_bytes > MAX_RUN_BYTES
    ):
        return _outcome("refused", REASON_LIMIT)
    if (
        not isinstance(config.max_items, int)
        or isinstance(config.max_items, bool)
        or config.max_items < 0
        or config.max_items > MAX_RUN_ITEMS
    ):
        return _outcome("refused", REASON_LIMIT)
    if (
        not isinstance(config.max_output_bytes, int)
        or isinstance(config.max_output_bytes, bool)
        or config.max_output_bytes < 0
        or config.max_output_bytes > MAX_RUN_OUTPUT_BYTES
    ):
        return _outcome("refused", REASON_LIMIT)
    if not _is_seconds(config.timeout) or config.timeout <= 0:
        return _outcome("refused", REASON_TIMEOUT_INVALID)
    if (
        not isinstance(config.read_paths, tuple)
        or not all(
            isinstance(path, str) and path and "\0" not in path
            for path in config.read_paths
        )
    ):
        return _outcome("refused", REASON_READ_PATH)
    if len(context_items) > MAX_RUN_CONTEXTS:
        return _outcome("refused", REASON_TOO_MANY_CONTEXTS)
    if not target_items:
        return _outcome("refused", REASON_NO_TARGETS)
    if len(target_items) > MAX_RUN_TARGETS:
        return _outcome("refused", REASON_TOO_MANY_TARGETS)

    seen_targets: set[str] = set()
    for binding in target_items:
        if not isinstance(binding.target_id, str) or not _TOKEN.fullmatch(
            binding.target_id
        ):
            return _outcome("refused", REASON_TARGET_ID)
        if binding.target_id in seen_targets:
            return _outcome("refused", REASON_TARGET_DUPLICATE)
        seen_targets.add(binding.target_id)
        if (
            not isinstance(binding.context_index, int)
            or isinstance(binding.context_index, bool)
            or binding.context_index < 0
            or binding.context_index >= len(context_items)
        ):
            return _outcome("refused", REASON_TARGET_BINDING)

    resources, handles, capture_status, capture_reason = _capture_resources(
        root, receipt, context_items
    )
    try:
        if capture_status:
            return _outcome(capture_status, capture_reason)

        resource_ids = _mint_resource_ids(len(resources))
        context_resources = resources[1:]
        bound_targets: list[tuple[str, str, str]] = []
        for binding in target_items:
            context = context_resources[binding.context_index]
            bound_targets.append(
                (binding.target_id, resource_ids[binding.context_index + 1], context[1])
            )

        total_bytes = sum(item[2] for item in resources)
        total_items = len(resources) + len(bound_targets)
        if total_bytes > config.max_bytes:
            return _outcome("refused", REASON_BYTES)
        if total_items > config.max_items:
            return _outcome("refused", REASON_ITEMS)

        receipt_id = receipt.receipt_id
        receipt_digest = resources[0][1]
        manifest = {
            "attempt": 1,
            "backend": BACKEND_ID,
            "destination": destination.destination,
            "fixture_digest": FIXTURE_DIGEST,
            "instruction_digest": INSTRUCTION_DIGEST,
            "limits": {
                "input": {
                    "max_bytes": config.max_bytes,
                    "max_items": config.max_items,
                },
                "output": {
                    "max_bytes": config.max_output_bytes,
                },
                "timeout_ms": round(config.timeout * 1000),
            },
            "model": model.model,
            "network": False,
            "receipt": {
                "receipt_id": receipt_id,
                "resource_id": resource_ids[0],
                "digest": receipt_digest,
                "size": resources[0][2],
            },
            "resources": [
                {
                    "id": resource_ids[index],
                    "kind": item[0],
                    "digest": item[1],
                    "size": item[2],
                }
                for index, item in enumerate(resources)
            ],
            "targets": [
                {
                    "target_id": target_id,
                    "resource_id": resource_id,
                    "base_digest": base_digest,
                }
                for target_id, resource_id, base_digest in bound_targets
            ],
            "version": RUNNER_VERSION,
        }
        manifest_bytes = canonical_manifest_bytes(manifest)
        manifest_digest = hashlib.sha256(manifest_bytes).hexdigest()
        expected = confirmation_digest(manifest_bytes)
        target_id_list = tuple(binding.target_id for binding in target_items)

        try:
            echoed = _call_confirmation(confirm, manifest_bytes)
        except ConfirmationCancelled:
            return _outcome(
                "refused",
                REASON_CONFIRM_CANCELLED,
                resource_ids=resource_ids,
                target_ids=target_id_list,
                manifest_digest=manifest_digest,
            )
        except _ConfirmationFailed:
            return _outcome(
                "refused",
                REASON_CONFIRM_FAILED,
                resource_ids=resource_ids,
                target_ids=target_id_list,
                manifest_digest=manifest_digest,
            )
        if echoed is None:
            return _outcome(
                "refused",
                REASON_CONFIRM_DECLINED,
                resource_ids=resource_ids,
                target_ids=target_id_list,
                manifest_digest=manifest_digest,
            )
        if (
            not isinstance(echoed, str)
            or not _HEX.fullmatch(echoed)
            or not hmac.compare_digest(echoed, expected)
        ):
            return _outcome(
                "refused",
                REASON_CONFIRM_MISMATCH,
                resource_ids=resource_ids,
                target_ids=target_id_list,
                manifest_digest=manifest_digest,
            )

        resolved = runtime if runtime is not None else detect_runtime()
        if resolved is None:
            return _outcome(
                "unavailable",
                REASON_RUNTIME_UNAVAILABLE,
                resource_ids=resource_ids,
                target_ids=target_id_list,
                manifest_digest=manifest_digest,
            )
        if not runtime_is_approved(resolved):
            return _outcome(
                "refused",
                REASON_RUNTIME,
                resource_ids=resource_ids,
                target_ids=target_id_list,
                manifest_digest=manifest_digest,
            )
        available, reason = sandbox_available(resolved)
        if not available:
            return _outcome(
                "unavailable",
                reason,
                resource_ids=resource_ids,
                target_ids=target_id_list,
                manifest_digest=manifest_digest,
            )

        outcome = _run_sandbox(
            config,
            resolved,
            manifest_bytes,
            manifest_digest,
            resource_ids,
            resources,
            bound_targets,
            receipt_id,
            receipt_digest,
        )
        return ReceiptProposalOutcome(
            status=outcome.status,
            reason=outcome.reason,
            resource_ids=resource_ids,
            target_ids=target_id_list,
            manifest_digest=manifest_digest,
            proposals=outcome.proposals,
            cleanup=outcome.cleanup,
            timed_out=outcome.timed_out,
            child_stderr_bytes=outcome.child_stderr_bytes,
            returncode=outcome.returncode,
        )
    finally:
        _close_handles(handles)

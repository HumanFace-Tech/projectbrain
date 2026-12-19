"""Tests-only PB-011 isolated receipt probe.

This module is a test harness, not product integration. It proves one narrow
property of a sandbox a future dispatch route could use: an explicitly
approved receipt can be sealed in memory, handed to a synthetic process that
runs inside bubblewrap, and read back there as exactly the approved bytes,
while the rest of the host stays out of reach.

What one run does
-----------------

* The approved receipt is captured with :func:`projectbrain.receipt_snapshot
  .capture_approved_receipt`, so the bytes that enter the sandbox are the
  bytes that the approval described, proven by the digest and the size that
  the capture checked.
* The sealed memory file is handed to the sandbox in one of two ways: as an
  inherited descriptor, which keeps the bytes off every host path, or with
  ``--ro-bind-data``, which copies them into one read only bind mount. Both
  ways bind the receipt individually and never as part of a directory. The
  sealed descriptor stays non-inheritable in the parent: the child receives
  it through ``pass_fds`` alone, so an unrelated child of the host cannot
  inherit it.
* The sandbox runs a synthetic fake executable. It is a small shell script
  that reports a fixed set of facts about what the sandbox exposes: whether
  the receipt was readable, whether it could be written, whether any of the
  named host paths could be reached, whether any of the named paths could be
  written, whether the environment holds anything but the three names the
  host set, whether the network holds nothing but its own loopback, and
  whether the mount table holds a host path. It never prints the receipt
  content and it never contacts anything.
* Only individually approved runtime files are bound: the shell, one digest
  tool, one size tool, and the shared libraries that those exact files need.
  No host directory is mounted. Not the repository, not the host home, not a
  whole runtime tree such as ``/usr``.

The report is a fixed set of checks
-----------------------------------

The outcome carries a fixed list of check IDs, and every check has one of
three values: ``pass``, ``fail`` or ``unknown``. The list is closed, so the
caller cannot be handed a check nobody defined.

* The digest and the size are compared inside the probe. The approved digest
  and the approved size never reach the outcome, only the verdict of the
  comparison.
* The environment, the network and the mount table are reported as three
  booleans, because each of them is a single yes or no answer.
* No value that the child produced is carried into the outcome. The child
  writes a report of fixed keys with a closed vocabulary, and the probe
  keeps a fact only when the fact is one of the allowed words of its key.
  A value outside the vocabulary is not carried, and the raw output of the
  child is never carried at all, so a fake executable that echoes the
  receipt cannot move the payload into an outcome, a reason or an exception.

The output of the child is rejected, not repaired
--------------------------------------------------

A report that is malformed, that names the same field twice, or that is
oversized is rejected as a whole, with a fixed reason: ``the sandbox report
is malformed``, ``the sandbox report has duplicate fields`` or ``the
sandbox report is too large``. The reason never carries a string of the
child. A field that is simply absent leaves its check ``unknown``, and a
check that is not ``pass`` never becomes a passing run. The amount of
output that is read at all is capped, so a child that floods its output
cannot make the report grow without a limit.

Cleanup is observed, not assumed
--------------------------------

A run that overruns its deadline is torn down, and the teardown is observed
instead of assumed. The observation has exactly three values:

``observed_clear``
    The output channel of the sandbox reached its end, every process the
    host saw is gone, and no process still runs in the pid namespace the
    sandbox used.
``survivor_observed``
    The host saw something that outlived the teardown: a process that was
    still alive, a process that still ran in the namespace of the sandbox,
    an output channel that never closed, or output that arrived after the
    teardown.
``unknown``
    The host could not make the observation, because an inspection failed
    or because the namespace of the sandbox could not be identified. An
    unproven teardown is never reported as a clean one.

The observation is a host side view of one run on this host. It is not proof
that a hostile process cannot survive a teardown: a scan of the process
table shows the processes the host can see, and a process that hides from
that scan is not a process the scan would find.

A hostile child can still encode
--------------------------------

The fake executable of this module is cooperative. It reports what it was
asked to report, and the probe believes the shape of the report but not the
honesty of the child.

That limit is real and it is not narrowed by the checks. A child that
receives the approved bytes can encode them in a single answer: it can
report ``env_clean=yes`` when the bytes hold a letter and ``env_clean=no``
when they do not, and the probe records a boolean and cannot tell an honest
answer from an encoded one. It can encode them in the timing of its
answers, and the probe records no timing at all. It can encode them in a
count, such as the number of bytes it writes to its error stream.

So this module is a cooperative synthetic experiment. It shows what one
synthetic sandbox exposes under one binding strategy. It is not evidence
that a receipt stays confidential against a process that wants to leak it,
and it is not a production route: there is no route here, no harness, no
model, no provider and no profile.

What the run proves
-------------------

* The receipt is readable inside the sandbox and hashes to the approved
  digest, so the sandbox observed the approved bytes and not a substitute.
* The synthetic raw drop, the private storage, the host home, the host
  repository and a file created after the launch are all unreachable, because
  nothing that holds them is mounted.
* The sandbox has no host network: it sees only its own loopback device, no
  listener, and it cannot connect to a listener on the host loopback.
* Writes are refused: the receipt is read only, and so is the sandbox root.
* A run that overruns its deadline is stopped, and the host observes that no
  sandbox process is left, including a descendant that detached itself.
* The report carries facts only. The receipt body never reaches a report, a
  log or an exception.

What it does not prove
----------------------

* It is not a production boundary. It shows what one synthetic sandbox can
  see with one binding strategy. It says nothing about a real harness, a
  real model, a real profile, or a route that dispatches a receipt.
* It is not confidentiality evidence, for the reason above: a hostile child
  can encode the approved bytes in a boolean or in a timing.
* The receipt is sealed on the host before the launch, so the probe does not
  prove that a capture is free of the races that
  :mod:`projectbrain.receipt_snapshot` already documents.
* The network check proves that the sandbox cannot reach the host loopback
  from this namespace. It does not prove anything about a host that allows
  unprivileged user namespaces to do more than this configuration allows.
* The cleanup observation is a host side observation of one run on this
  host. It does not prove that a sandbox of another shape, with another
  namespace layout, holds the same way.

The receipt to proposal lifecycle
---------------------------------

The module also carries one round trip that uses the same sandbox. It is a
test harness too, and it is a synthetic one:

* One explicitly approved receipt and at most two explicitly approved
  context pages are captured with the existing capture primitives, so the
  bytes that enter the sandbox are the bytes that the approval described.
* Every resource of the run gets a host-issued identifier, and every output
  target binds to exactly one of those resources by identifier. The binding
  is not by digest, so two context pages that hold the same bytes stay two
  distinct resources with two distinct targets.
* The run is described in a canonical manifest: the digest of the fixed
  synthetic fixture, the digest of the fixed instruction, one attempt, no
  network, the input and the output limits of the run, and the exact
  resources and target bindings.
* The operator confirms that manifest before anything is started. The
  confirmation has to echo the SHA-256 digest of the exact manifest bytes
  under a domain separation of its own. A callback that declines, that
  cancels, or that echoes anything else refuses the run before a child is
  launched.
* The sealed handles reach the fixed fake sandbox one descriptor at a time,
  never as a path and never as part of a directory. The repository, the
  host home, the raw drops and the private storage are not mounted, and the
  sandbox has no host network.
* The runtime is the one the host approved. A caller cannot hand the run a
  runtime that binds a directory of the host or a file the host never
  reviewed, and the sandbox checks its own mount table against the set of
  mounts the host froze before the run.
* The instruction the manifest names and the fixture the manifest pins reach
  the sandbox as bytes, and the sandbox checks both of them against the
  digests the manifest carries.
* The host watches a loopback listener while the sandbox runs. A sandbox
  that reached that listener is refused, even when the sandbox itself said
  nothing about it.
* The bounded output of the sandbox is validated by the existing curation
  result parser, against an allowlist the host froze before the run.
* Nothing is applied, acknowledged, journaled or archived. There is no
  harness, no model, no provider, no profile and no route.

What the lifecycle proves
-------------------------

* The proposal the sandbox produced names an allowlisted output target,
  echoes the digest the host pinned for it, cites the approved receipt
  version, and carries the fixed fixture content.
* A confirmation that does not echo the exact manifest, and a manifest that
  a confirmation does not cover, both stop the run before a child exists.
* A run that overruns its deadline is stopped, a teardown the host cannot
  observe refuses the run, and every failure closes the descriptors that the
  lifecycle opened.

What the lifecycle does not prove
---------------------------------

* It is not a production route and not a production boundary. There is no
  harness, no model, no provider and no profile anywhere in it.
* It is not confidentiality evidence. The fake executable of the lifecycle is
  cooperative, for the same reason the fake executable of the probe is: a
  cooperative child can encode the approved bytes in a single answer, and
  the host records that answer without noticing. The mount table check
  happens inside that cooperative child, so it is a fact about one run of one
  child and not a property of a boundary.
* It does not close the identity window of a receipt. The uniqueness
  attestation of the capture is still point-in-time and forgeable, and the
  lifecycle adds no claim, no lock and no quarantine.
* The lifecycle owns the sealed handles. It closes every one of them on
  every exit, including every refusal, and it never hands a raw handle to
  the caller.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import select
import shutil
import signal
import socket
import subprocess
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from functools import lru_cache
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
from projectbrain.receipt_snapshot import ApprovedReceipt, capture_approved_receipt

__all__ = [
    "CHECK_IDS",
    "CLEANUP_OBSERVED_CLEAR",
    "CLEANUP_SURVIVOR_OBSERVED",
    "CLEANUP_UNKNOWN",
    "CONFIRMATION_DOMAIN",
    "FAIL",
    "FIXTURE_CONTENT",
    "FIXTURE_DIGEST",
    "INSTRUCTION_DIGEST",
    "INSTRUCTION_SOURCE",
    "LIFECYCLE_SOURCE",
    "LIFECYCLE_VERSION",
    "PASS",
    "PROBE_SOURCE",
    "UNKNOWN",
    "ConfirmationCancelled",
    "LifecycleConfig",
    "LifecycleOutcome",
    "ProbeConfig",
    "ProbeOutcome",
    "SandboxRuntime",
    "TargetBinding",
    "approved_mount_points",
    "approved_runtime_files",
    "build_lifecycle_argv",
    "build_sandbox_argv",
    "canonical_manifest_bytes",
    "confirmation_digest",
    "detect_runtime",
    "namespace_identity",
    "namespace_survivors",
    "process_state",
    "run_probe",
    "run_receipt_lifecycle",
    "runtime_is_approved",
    "sandbox_available",
]

SANDBOX_APP_DIR = "/app"
SANDBOX_SCRIPT_PATH = "/app/probe.sh"
SANDBOX_RECEIPT_PATH = "/app/receipt.md"
SANDBOX_HOME = "/nonexistent"
SANDBOX_PATH = "/usr/bin:/bin"

DEFAULT_TIMEOUT_SECONDS = 30.0
MAX_REPORT_BYTES = 65_536
MAX_REPORT_LINES = 64
POLL_SECONDS = 0.02
TERMINATE_WAIT_SECONDS = 5.0
LAUNCH_WAIT_SECONDS = 2.0
CLEANUP_WATCH_SECONDS = 5.0
CLEANUP_SETTLE_SECONDS = 1.0
RECEIPT_FD = 40

# The reason a run reports when no sandbox ever ran, so an unobserved
# cleanup always carries an answer.
NO_SANDBOX_REASON = "no sandbox was started"

# The reason a run reports when the runtime it was handed is not the runtime
# the host approved. A caller cannot inject a runtime that binds a directory
# of the host or a file the host never reviewed.
REASON_RUNTIME = "the sandbox runtime is not the host approved runtime"

# The reason a run reports when the launch hook of the caller failed. The
# hook is a test helper, so its failure is a fixed sentence and never carries
# what the hook raised.
REASON_LAUNCH_HOOK = "the launch hook failed"

# The only host files the sandbox may see. Every one of them is bound on its
# own, at one reviewed path, and every shared library comes from the exact
# dependency list of these files.
APPROVED_TOOLS: tuple[tuple[str, str], ...] = (
    ("bash", "/bin/bash"),
    ("sha256sum", "/usr/bin/sha256sum"),
    ("wc", "/usr/bin/wc"),
)

# The closed list of checks of one run, and the three values a check can
# have. The list is fixed, so the outcome never carries a check nobody
# defined, and the values are fixed, so a check never carries a string of
# the child.
PASS = "pass"
FAIL = "fail"
UNKNOWN = "unknown"

CHECK_IDS: tuple[str, ...] = (
    "receipt_readable",
    "receipt_digest",
    "receipt_size",
    "receipt_read_only",
    "host_paths_unreachable",
    "writes_refused",
    "environment_isolated",
    "loopback_only",
    "mounts_reviewed",
    "host_connection",
)

# The three answers the host can give about the teardown of one run.
CLEANUP_OBSERVED_CLEAR = "observed_clear"
CLEANUP_SURVIVOR_OBSERVED = "survivor_observed"
CLEANUP_UNKNOWN = "unknown"

# The keys the fake executable may write, and the words each key may carry.
_REPORT_KEYS = frozenset(
    {
        "descendant_started",
        "env_clean",
        "host_paths_unreachable",
        "loopback_only",
        "mounts_clean",
        "receipt_bytes",
        "receipt_digest",
        "receipt_readable",
        "receipt_writable",
        "status",
        "writes_refused",
    }
)
_YES_NO_KEYS = frozenset(
    {
        "descendant_started",
        "env_clean",
        "host_paths_unreachable",
        "loopback_only",
        "mounts_clean",
        "receipt_readable",
        "receipt_writable",
        "writes_refused",
    }
)
_HEX_DIGEST = re.compile(r"[0-9a-f]{64}")
_DIGITS = re.compile(r"[0-9]{1,20}")


PROBE_SOURCE = r'''#!/bin/bash
# Synthetic fake executable for the isolated receipt probe.
#
# The script reports a fixed set of facts about what the sandbox exposes.
# Every value it writes comes from a closed vocabulary, so the host can keep
# the report free of anything the sandbox made up. It never prints the
# receipt content, it never writes anything outside the sandbox, and it
# never contacts a network peer that the sandbox itself does not provide.

set -u
set -f

emit() {
  printf '%s=%s\n' "$1" "$2"
}

receipt_path=""
receipt_fd=""
net_port=""
stall="0"
settle="0.5"
detach="0"
detach_delay="0"
detach_marker=""
read_paths=()
write_paths=()
mount_deny=()
allowed_env="PATH HOME LANG PWD SHLVL OLDPWD _"

while [ "$#" -gt 0 ]; do
  case "$1" in
    --receipt-path) receipt_path="$2"; shift 2 ;;
    --receipt-fd) receipt_fd="$2"; shift 2 ;;
    --net-port) net_port="$2"; shift 2 ;;
    --stall) stall="$2"; shift 2 ;;
    --settle) settle="$2"; shift 2 ;;
    --detach) detach="$2"; shift 2 ;;
    --detach-delay) detach_delay="$2"; shift 2 ;;
    --detach-marker) detach_marker="$2"; shift 2 ;;
    --read) read_paths+=("$2"); shift 2 ;;
    --write) write_paths+=("$2"); shift 2 ;;
    --mount-deny) mount_deny+=("$2"); shift 2 ;;
    *) shift ;;
  esac
done

source_path="$receipt_path"
if [ -n "$receipt_fd" ]; then
  source_path="/proc/self/fd/$receipt_fd"
fi

if [ -r "$source_path" ]; then
  emit receipt_readable yes
  digest_line=$(sha256sum "$source_path" 2>/dev/null)
  emit receipt_digest "${digest_line%% *}"
  size_line=$(wc -c < "$source_path" 2>/dev/null)
  size=${size_line## }
  emit receipt_bytes "${size// /}"
else
  emit receipt_readable no
fi

if ( : > "$source_path" ) 2>/dev/null; then
  emit receipt_writable yes
else
  emit receipt_writable no
fi

if [ "$detach" != "0" ]; then
  # A descendant that detaches itself: it runs in its own process group, it
  # waits, and it only then writes its marker. A descendant that outlives
  # the sandbox writes the marker after the host tore the sandbox down, so
  # the marker is evidence that something survived.
  set -m
  ( read -t "$detach_delay" _ < /dev/zero || true
    printf 'late_marker=%s\n' "$detach_marker"
  ) &
  disown 2>/dev/null || true
  emit descendant_started yes
else
  emit descendant_started no
fi

if [ "$settle" != "0" ]; then
  read -t "$settle" _ < /dev/zero || true
fi

reachable="no"
for path in "${read_paths[@]+"${read_paths[@]}"}"; do
  if [ -r "$path" ]; then
    reachable="yes"
  fi
done
if [ "$reachable" = "yes" ]; then
  emit host_paths_unreachable no
else
  emit host_paths_unreachable yes
fi

writable="no"
for path in "${write_paths[@]+"${write_paths[@]}"}"; do
  if [ -d "$path" ]; then
    if ( : > "$path/.pb-write-probe" ) 2>/dev/null; then
      writable="yes"
      rm -f "$path/.pb-write-probe" 2>/dev/null
    fi
  elif [ -e "$path" ] || [ -L "$path" ]; then
    if ( : > "$path" ) 2>/dev/null; then
      writable="yes"
    fi
  fi
done
if [ "$writable" = "yes" ]; then
  emit writes_refused no
else
  emit writes_refused yes
fi

env_clean="yes"
for name in $(compgen -e); do
  case " $allowed_env " in
    *" $name "*) ;;
    *) env_clean="no" ;;
  esac
done
emit env_clean "$env_clean"

interfaces=""
while IFS= read -r line; do
  case "$line" in
    *:*)
      read -r first _ <<< "$line"
      interfaces="$interfaces${first%:} "
      ;;
  esac
done < /proc/net/dev

external="none"
for interface in $interfaces; do
  if [ "$interface" != "lo" ]; then
    external="yes"
  fi
done

listeners=0
while IFS= read -r line; do
  set -- $line
  if [ "${4:-}" = "0A" ]; then
    listeners=$((listeners + 1))
  fi
done < /proc/net/tcp

connect="blocked"
if [ -n "$net_port" ]; then
  if (exec 3<>/dev/tcp/127.0.0.1/"$net_port") 2>/dev/null; then
    connect="reachable"
  fi
fi

if [ "$external" = "none" ] && [ "$listeners" -eq 0 ] && [ "$connect" = "blocked" ]; then
  emit loopback_only yes
else
  emit loopback_only no
fi

host_mount="no"
while IFS= read -r line; do
  set -- $line
  point="${5:-}"
  for deny in "${mount_deny[@]+"${mount_deny[@]}"}"; do
    case "$point" in
      "$deny"*) host_mount="yes" ;;
    esac
  done
done < /proc/self/mountinfo
if [ "$host_mount" = "yes" ]; then
  emit mounts_clean no
else
  emit mounts_clean yes
fi

if [ "$stall" != "0" ]; then
  read -t "$stall" _ < /dev/zero || true
fi

emit status complete
'''


@dataclass(frozen=True)
class SandboxRuntime:
    """The reviewed runtime one probe run needs.

    `files` holds every host file the sandbox may see, each with the path it
    is bound at. The list is built from the exact dependency list of the
    approved tools, so no directory of the host is ever bound as a whole.
    """

    bwrap: str
    files: tuple[tuple[Path, str], ...]


@dataclass(frozen=True)
class ProbeConfig:
    """What one probe run pins and asks the fake executable.

    `mode` selects how the sealed receipt reaches the sandbox. ``inherited``
    hands the sealed descriptor to the child, which keeps the bytes off every
    host path. ``ro-bind-data`` copies them into one read only bind mount.

    `read_paths` and `write_paths` are the host paths the fake executable
    tries to reach and to write. `mount_deny_paths` are the host paths that
    must not appear in the mount table of the sandbox. The paths are the
    only names that reach the child, and no name of the child ever reaches
    the outcome.

    `after_launch` runs once the sandbox process exists and before the fake
    executable reads anything, so a caller can create a file after the launch
    and observe that the sandbox cannot see it.

    `detach_descendant` asks the fake executable for a descendant that
    detaches itself, waits, and only then writes a marker. The marker is
    written after the deadline has passed when the descendant outlives the
    sandbox, so the host can tell a survivor from a clean teardown.
    `detach_marker` names that marker.
    """

    mode: str = "inherited"
    timeout: float = DEFAULT_TIMEOUT_SECONDS
    stall_seconds: float = 0.0
    read_paths: tuple[str, ...] = ()
    write_paths: tuple[str, ...] = ()
    mount_deny_paths: tuple[str, ...] = ()
    net_probe: bool = True
    after_launch: Callable[[], None] | None = None
    detach_descendant: bool = False
    detach_delay_seconds: float = 0.0
    detach_marker: str = ""


@dataclass(frozen=True)
class ProbeOutcome:
    """What one probe run did, without any receipt payload.

    Every field is a fact about the sandbox or a verdict about it. The
    receipt content never appears here, and neither does any string the
    child wrote: `checks` holds the verdict of a closed list of checks, and
    the three booleans hold the answers about the environment, the network
    and the mount table.
    """

    status: str
    reason: str = ""
    mode: str = ""
    checks: dict[str, str] = field(default_factory=dict)
    environment_isolated: bool = False
    loopback_only: bool = False
    mounts_reviewed: bool = False
    cleanup: str = CLEANUP_UNKNOWN
    timed_out: bool = False
    descendant_started: bool = False
    child_stderr_bytes: int = 0
    returncode: int | None = None


def reviewed_libraries(binaries: Sequence[Path]) -> tuple[Path, ...] | None:
    """Return the shared libraries the given binaries need.

    The list comes from ``ldd`` on the exact files, so nothing else of the
    host runtime is bound into the sandbox. ``None`` means the dependencies
    could not be resolved and the probe must not run.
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


def detect_runtime() -> SandboxRuntime | None:
    """Return the reviewed runtime, or ``None`` when something is missing."""
    bwrap = shutil.which("bwrap")
    if bwrap is None:
        return None
    files = approved_runtime_files()
    if files is None:
        return None
    return SandboxRuntime(bwrap=bwrap, files=files)


@lru_cache(maxsize=1)
def approved_runtime_files() -> tuple[tuple[Path, str], ...] | None:
    """Return the exact host approved set of files one sandbox may bind.

    The set is the approved tools and the exact dependency list of those
    files, each one bound on its own. No directory of the host is ever part
    of it, so a runtime that binds one can never be the approved runtime.
    ``None`` means the host could not resolve the set and no run may start.
    """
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


def runtime_is_approved(runtime: SandboxRuntime | None) -> bool:
    """Report whether one runtime is exactly the host approved runtime.

    A runtime that a caller injected is not trusted: it has to name the
    host approved sandbox binary and it has to bind exactly the host
    approved set of files. Every one of those files has to be a regular
    file, so a runtime that binds a directory of the host is refused.
    """
    if runtime is None:
        return False
    bwrap = shutil.which("bwrap")
    if bwrap is None or runtime.bwrap != bwrap:
        return False
    approved = approved_runtime_files()
    if approved is None or runtime.files != approved:
        return False
    return all(source.is_file() for source, _destination in runtime.files)


def build_sandbox_argv(
    runtime: SandboxRuntime,
    *,
    script: Path,
    receipt_fd: int,
    mode: str,
    read_paths: Sequence[str] = (),
    write_paths: Sequence[str] = (),
    mount_deny_paths: Sequence[str] = (),
    net_port: int | None = None,
    stall_seconds: float = 0.0,
    detach: bool = False,
    detach_delay_seconds: float = 0.0,
    detach_marker: str = "",
) -> list[str]:
    """Return the bubblewrap command for one probe run.

    The command mounts the approved runtime files, the probe script and the
    sealed receipt. Nothing else is mounted: no repository, no host home, no
    runtime tree. The network, process, IPC and UTS namespaces are unshared,
    the environment is cleared, and the root is remounted read only so that
    no write reaches a host path.
    """
    argv = [runtime.bwrap]
    for source, destination in runtime.files:
        argv += ["--ro-bind", str(source), destination]
    argv += ["--ro-bind", str(script), SANDBOX_SCRIPT_PATH]
    argv += ["--dir", SANDBOX_APP_DIR]
    if mode == "ro-bind-data":
        argv += ["--ro-bind-data", str(receipt_fd), SANDBOX_RECEIPT_PATH]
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
    ]
    if mode == "ro-bind-data":
        argv += ["--receipt-path", SANDBOX_RECEIPT_PATH, "--receipt-fd", ""]
    else:
        argv += ["--receipt-path", "", "--receipt-fd", str(receipt_fd)]
    for path in read_paths:
        argv += ["--read", path]
    for path in write_paths:
        argv += ["--write", path]
    for path in mount_deny_paths:
        argv += ["--mount-deny", path]
    if net_port is not None:
        argv += ["--net-port", str(net_port)]
    if stall_seconds:
        argv += ["--stall", str(stall_seconds)]
    if detach:
        argv += [
            "--detach",
            "1",
            "--detach-delay",
            str(detach_delay_seconds),
            "--detach-marker",
            detach_marker,
        ]
    return argv


def sandbox_available(runtime: SandboxRuntime | None) -> tuple[bool, str]:
    """Report whether this host can run the sandbox at all.

    The check starts one minimal sandbox that unshares the same namespaces
    the probe uses. A host that cannot create them, or a bubblewrap that
    refuses to start, is reported as unavailable, and the probe fails closed
    instead of running with a weaker boundary.
    """
    if runtime is None:
        return False, "the sandbox runtime is unavailable"
    if not runtime_is_approved(runtime):
        # A runtime that is not the host approved one is never started, not
        # even for the availability check, because that check binds the files
        # of the runtime into a sandbox of its own.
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
        return False, "the sandbox runtime is unavailable"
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
        # The kernel answers with no such file or no such process when the
        # task is leaving. Both mean the process is gone.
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


def _reserve_fd(fd: int) -> int:
    """Return a high descriptor for the sealed receipt.

    The duplicate shares the offset of the original descriptor, so the
    sealed receipt is still at its first byte. The number is high and stable
    so that the sandbox does not confuse it with one of its own.

    The duplicate is not inheritable. The child receives it through
    ``pass_fds`` alone, so an unrelated child of the host cannot inherit the
    sealed receipt by accident.
    """
    for candidate in range(RECEIPT_FD, RECEIPT_FD + 8):
        try:
            os.fstat(candidate)
        except OSError:
            pass
        else:
            continue
        try:
            os.dup2(fd, candidate, inheritable=False)
        except OSError:
            continue
        return candidate
    return fd


def _valid_value(key: str, value: str) -> bool:
    """Report whether one reported value belongs to the vocabulary of its key."""
    if key in _YES_NO_KEYS:
        return value in {"yes", "no"}
    if key == "status":
        return value == "complete"
    if key == "receipt_digest":
        return _HEX_DIGEST.fullmatch(value) is not None
    if key == "receipt_bytes":
        return _DIGITS.fullmatch(value) is not None
    return False


def _parse_report(raw: bytes, *, marker: str = "") -> tuple[dict[str, str], str]:
    """Return the facts of one report and the reason it was rejected.

    The reason is empty when the report is accepted. A report that is
    malformed, that names one field twice or that is oversized is rejected
    as a whole, and the reason is one of three fixed sentences that never
    carries a string of the child. A field that is absent leaves its check
    unknown; it is not an error of the report.
    """
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return {}, "the sandbox report is malformed"
    if marker:
        text = "\n".join(
            line for line in text.splitlines() if marker not in line
        )
    lines = text.splitlines()
    if len(lines) > MAX_REPORT_LINES:
        return {}, "the sandbox report is too large"
    report: dict[str, str] = {}
    for line in lines:
        key, separator, value = line.partition("=")
        if not separator or not key or not value:
            return {}, "the sandbox report is malformed"
        if key not in _REPORT_KEYS:
            return {}, "the sandbox report is malformed"
        if key in report:
            return {}, "the sandbox report has duplicate fields"
        if not _valid_value(key, value):
            return {}, "the sandbox report is malformed"
        report[key] = value
    return report, ""


def _read_streams(
    process: subprocess.Popen[bytes], deadline: float
) -> tuple[bytes, int, int, bool]:
    """Read the bounded output of one run until it ends or the deadline does.

    Returns the standard output, the number of standard output bytes in
    total, the number of error bytes and whether the deadline was reached.
    The standard output is returned because the report is parsed from it.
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
                chunk = os.read(fd, 65536)
            except OSError:
                chunk = b""
            if not chunk:
                streams.discard(fd)
                continue
            if fd == out_fd:
                stdout_total += len(chunk)
                if stdout_size < MAX_REPORT_BYTES:
                    stdout_chunks.append(chunk)
                    stdout_size += len(chunk)
            else:
                stderr_size += len(chunk)
    return b"".join(stdout_chunks), stdout_total, stderr_size, timed_out


def _watch_output(
    stream: IO[bytes] | None, deadline: float, marker: str
) -> tuple[bool, bool, bool]:
    """Watch the output channel of a finished run.

    Returns whether the channel reached its end, whether the late marker
    arrived and whether the watch itself failed. A channel that stays open
    means that a process still holds it, which is the evidence that the
    teardown left something behind. The marker is only read to be
    recognised, never to be reported.
    """
    if stream is None:
        return True, False, False
    try:
        fd = stream.fileno()
    except (OSError, ValueError):
        return True, False, True
    token = marker.encode("utf-8") if marker else b""
    buffer = bytearray()
    eof = False
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            ready, _, _ = select.select([fd], [], [], min(POLL_SECONDS, remaining))
        except (OSError, ValueError):
            return False, bool(token) and token in bytes(buffer), True
        if not ready:
            continue
        try:
            chunk = os.read(fd, 65536)
        except OSError:
            return False, bool(token) and token in bytes(buffer), True
        if not chunk:
            eof = True
            break
        if len(buffer) < MAX_REPORT_BYTES:
            buffer.extend(chunk[: MAX_REPORT_BYTES - len(buffer)])
    seen = bool(token) and token in bytes(buffer)
    return eof, seen, False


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


def _start_process(argv: list[str], *, receipt_fd: int) -> subprocess.Popen[bytes]:
    """Start the sandbox with the sealed receipt as an inherited descriptor.

    The seal is inherited as a descriptor, so the bytes never reach an
    argument list or an environment. The descriptor is non-inheritable in the
    parent and ``pass_fds`` is the only path that hands it to the child.
    """
    return subprocess.Popen(
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env={"PATH": SANDBOX_PATH},
        pass_fds=(receipt_fd,),
        start_new_session=True,
    )


def _observe_cleanup(
    *,
    tracked_pids: Sequence[int],
    namespace: str,
    channel_closed: bool,
    marker_seen: bool,
    inspection_failed: bool,
) -> str:
    """Return what the host observed about the teardown of one run.

    The result is one of three values. A survivor the host saw is reported
    as a survivor, and it is reported as a survivor even when another
    inspection failed: the observed survivor is the stronger answer, and an
    unproven teardown is never reported as a clean one. A teardown the host
    could not inspect is reported as unknown.

    A process that is still leaving is not a survivor. The host waits a
    short while for a process it saw alive to disappear before it calls it
    one.

    The observation is a host side view of one run: it is not proof that a
    hostile process cannot survive.
    """
    if marker_seen:
        return CLEANUP_SURVIVOR_OBSERVED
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


def _settled_state(pid: int, deadline: float) -> str:
    """Return the state of one process once it had a moment to disappear.

    A process that has closed its output and is on its way out is not
    something that outlived the teardown, so the host waits for it before it
    calls it a survivor. A process that is still there when the wait is over
    is a survivor, and a process the host cannot read stays unknown.
    """
    while True:
        state = process_state(pid)
        if state != "alive":
            return state
        if time.monotonic() >= deadline:
            return "alive"
        time.sleep(POLL_SECONDS)


def _build_checks(
    report: dict[str, str], *, digest: str, size: int, host_connections: int
) -> dict[str, str]:
    """Return the checks of one run.

    The digest and the size are compared here and never leave this function,
    so the outcome carries the verdict and not the approved values. A check
    the report did not answer stays unknown.
    """
    checks: dict[str, str] = {check: UNKNOWN for check in CHECK_IDS}
    readable = report.get("receipt_readable")
    if readable is not None:
        checks["receipt_readable"] = PASS if readable == "yes" else FAIL
    reported_digest = report.get("receipt_digest")
    if reported_digest is not None:
        checks["receipt_digest"] = PASS if reported_digest == digest else FAIL
    reported_size = report.get("receipt_bytes")
    if reported_size is not None:
        checks["receipt_size"] = PASS if int(reported_size) == size else FAIL
    writable = report.get("receipt_writable")
    if writable is not None:
        checks["receipt_read_only"] = PASS if writable == "no" else FAIL
    for key, check in (
        ("host_paths_unreachable", "host_paths_unreachable"),
        ("writes_refused", "writes_refused"),
        ("env_clean", "environment_isolated"),
        ("loopback_only", "loopback_only"),
        ("mounts_clean", "mounts_reviewed"),
    ):
        value = report.get(key)
        if value is not None:
            checks[check] = PASS if value == "yes" else FAIL
    checks["host_connection"] = PASS if host_connections == 0 else FAIL
    return checks


def _empty_outcome(status: str, reason: str, mode: str = "") -> ProbeOutcome:
    """Return the outcome of a run that never reached a sandbox."""
    return ProbeOutcome(
        status=status,
        reason=reason,
        mode=mode,
        checks={check: UNKNOWN for check in CHECK_IDS},
        cleanup=CLEANUP_UNKNOWN,
    )


def run_probe(
    root: Path,
    approval: ApprovedReceipt,
    config: ProbeConfig | None = None,
    *,
    runtime: SandboxRuntime | None = None,
) -> ProbeOutcome:
    """Run one synthetic receipt probe.

    The run fails closed. A receipt that cannot be sealed, a missing
    runtime, a runtime that is not the one the host approved, a host that
    cannot create the namespaces and a sandbox that refuses to start are all
    reported as a status without a payload, and no sandbox is started in
    those cases. An approval that is not an explicit approval at all is a
    caller error: it raises `TypeError` before the repository is opened and
    before any sandbox is started.
    """
    config = config if config is not None else ProbeConfig()
    if config.mode not in {"inherited", "ro-bind-data"}:
        return _empty_outcome(
            "refused", "the receipt binding mode is unknown", config.mode
        )

    captured = capture_approved_receipt(root, approval)
    if not captured.sealed or captured.snapshot is None:
        status = "unsupported" if captured.status == "unsupported" else "refused"
        return _empty_outcome(
            status,
            captured.reason or "the approved receipt was not sealed",
            config.mode,
        )

    resolved = runtime if runtime is not None else detect_runtime()
    if resolved is None:
        captured.snapshot.close()
        return _empty_outcome(
            "unavailable", "the sandbox runtime is unavailable", config.mode
        )
    if not runtime_is_approved(resolved):
        captured.snapshot.close()
        return _empty_outcome("refused", REASON_RUNTIME, config.mode)
    available, reason = sandbox_available(resolved)
    if not available:
        captured.snapshot.close()
        return _empty_outcome("unavailable", reason, config.mode)

    snapshot = captured.snapshot
    try:
        return _run_sandbox(config, resolved, snapshot)
    finally:
        snapshot.close()


def _run_sandbox(
    config: ProbeConfig, runtime: SandboxRuntime, snapshot: ApprovedSnapshot
) -> ProbeOutcome:
    """Run the sandbox and assemble the outcome of one probe."""
    fd = snapshot.fileno()
    try:
        os.lseek(fd, 0, os.SEEK_SET)
    except OSError:
        return _empty_outcome(
            "failed", "the sealed receipt could not be rewound", config.mode
        )

    child_fd = fd
    reserved = -1
    if config.mode == "inherited":
        child_fd = _reserve_fd(fd)
        reserved = child_fd

    listener: _HostListener | None = None
    try:
        listener = _HostListener() if config.net_probe else None
    except OSError:
        _close_reserved(reserved, fd)
        return _empty_outcome(
            "failed", "the host listener could not be created", config.mode
        )

    process: subprocess.Popen[bytes] | None = None
    namespace = ""
    sandbox_pids: list[int] = []
    stdout = b""
    stdout_total = 0
    stderr_bytes = 0
    timed_out = False
    try:
        with tempfile.TemporaryDirectory(prefix="pb-receipt-probe-") as temp:
            script = Path(temp) / "probe.sh"
            script.write_text(PROBE_SOURCE, encoding="utf-8")
            script.chmod(0o755)
            argv = build_sandbox_argv(
                runtime,
                script=script,
                receipt_fd=child_fd,
                mode=config.mode,
                read_paths=config.read_paths,
                write_paths=config.write_paths,
                mount_deny_paths=config.mount_deny_paths,
                net_port=listener.port if listener is not None else None,
                stall_seconds=config.stall_seconds,
                detach=config.detach_descendant,
                detach_delay_seconds=config.detach_delay_seconds,
                detach_marker=config.detach_marker,
            )
            try:
                process = _start_process(argv, receipt_fd=child_fd)
            except OSError:
                return _empty_outcome(
                    "failed", "the sandbox could not start", config.mode
                )

            sandbox_pids, namespace = _await_descendants(
                process.pid, time.monotonic() + LAUNCH_WAIT_SECONDS
            )
            if config.after_launch is not None:
                try:
                    config.after_launch()
                except Exception:  # noqa: BLE001 - the hook may fail in any way
                    _terminate(process)
                    return _empty_outcome(
                        "failed", REASON_LAUNCH_HOOK, config.mode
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

        channel_closed, marker_seen, watch_failed = _watch_output(
            process.stdout,
            time.monotonic() + CLEANUP_WATCH_SECONDS,
            config.detach_marker,
        )
        token = config.detach_marker.encode("utf-8")
        late_marker = bool(marker_seen) and token not in stdout
        cleanup = _observe_cleanup(
            tracked_pids=sandbox_pids,
            namespace=namespace,
            channel_closed=channel_closed,
            marker_seen=late_marker,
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
        _close_reserved(reserved, fd)
        if listener is not None:
            listener.count_pending()
            listener.close()

    report: dict[str, str] = {}
    reason = ""
    if stdout_total > MAX_REPORT_BYTES:
        reason = "the sandbox report is too large"
    else:
        report, reason = _parse_report(stdout, marker=config.detach_marker)

    checks = _build_checks(
        report,
        digest=snapshot.digest,
        size=snapshot.size,
        host_connections=listener.connections if listener is not None else 0,
    )
    if timed_out:
        status = "timed_out"
        reason = "the sandbox did not finish in time"
    elif reason:
        status = "failed"
    elif report.get("status") != "complete":
        status = "failed"
        reason = "the sandbox did not report a result"
    elif cleanup == CLEANUP_SURVIVOR_OBSERVED:
        status = "failed"
        reason = "a sandbox process survived the teardown"
    elif any(value != PASS for value in checks.values()):
        status = "failed"
        reason = "the sandbox did not report every check"
    elif cleanup == CLEANUP_UNKNOWN:
        status = "failed"
        reason = "the teardown could not be observed"
    else:
        status = "ok"
        reason = ""
    return ProbeOutcome(
        status=status,
        reason=reason,
        mode=config.mode,
        checks=checks,
        environment_isolated=checks["environment_isolated"] == PASS,
        loopback_only=checks["loopback_only"] == PASS,
        mounts_reviewed=checks["mounts_reviewed"] == PASS,
        cleanup=cleanup,
        timed_out=timed_out,
        descendant_started=report.get("descendant_started") == "yes",
        child_stderr_bytes=stderr_bytes,
        returncode=process.returncode if process is not None else None,
    )


def _close_reserved(reserved: int, fd: int) -> None:
    """Close the duplicate descriptor of the sealed receipt, if there is one."""
    if reserved < 0 or reserved == fd:
        return
    try:
        os.close(reserved)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# The isolated receipt to proposal lifecycle
# ---------------------------------------------------------------------------
#
# The probe above proves one property of one synthetic sandbox. The lifecycle
# below goes one step further and drives a whole round trip on this host: one
# explicitly approved receipt and at most two explicitly approved context
# pages are captured into sealed handles, a canonical manifest describes the
# run, an operator confirmation echoes that manifest, the sealed handles reach
# a fixed fake sandbox one descriptor at a time, and the bounded output of
# that sandbox is validated by the existing curation result parser.
#
# It is still a test harness. The fake executable is cooperative, the run is
# synthetic, and nothing here is a production route: there is no harness, no
# model, no provider, no profile, no journal, no acknowledgement, no archive
# and no apply step anywhere in this module.

LIFECYCLE_VERSION = "isolated-receipt-lifecycle/v1"

# The confirmation is domain separated from every other digest of the
# repository, so an echo of the manifest digest cannot be replayed as an
# approval of something else.
CONFIRMATION_DOMAIN = b"projectbrain/isolated-receipt-lifecycle/v1\x00"

LIFECYCLE_MANIFEST_NAME = "projectbrain-lifecycle-manifest"
LIFECYCLE_INSTRUCTION_NAME = "projectbrain-lifecycle-instruction"
SANDBOX_LIFECYCLE_SCRIPT_PATH = "/app/lifecycle.sh"

# The synthetic fixture the fixed fake executable proposes from. It is a
# fixed string, so the content of an accepted proposal is fixed too, and the
# manifest can pin the fixture that the run used.
FIXTURE_CONTENT = "synthetic proposal body from the isolated receipt lifecycle fixture"
FIXTURE_SOURCE = FIXTURE_CONTENT.encode("utf-8")
FIXTURE_DIGEST = hashlib.sha256(FIXTURE_SOURCE).hexdigest()

# The synthetic instruction the run is pinned to. There is no model here, so
# the instruction is a fixed description of what the fake executable does.
INSTRUCTION_SOURCE = (
    b"Propose one replacement for every bound output target, cite the "
    b"approved receipt, and read nothing that the manifest does not name.\n"
)
INSTRUCTION_DIGEST = hashlib.sha256(INSTRUCTION_SOURCE).hexdigest()

MAX_LIFECYCLE_CONTEXTS = 2
MAX_LIFECYCLE_TARGETS = 8
MAX_LIFECYCLE_BYTES = 1_048_576
MAX_LIFECYCLE_ITEMS = 32
MAX_LIFECYCLE_OUTPUT_BYTES = 65_536
DEFAULT_LIFECYCLE_TIMEOUT = 30.0

# Every reason of the lifecycle is one of these fixed sentences. No reason
# carries a receipt body, a page body, a path or a string of the child.
REASON_ATTEMPTS = "the lifecycle allows one attempt"
REASON_NETWORK = "the lifecycle does not allow network access"
REASON_LIMIT = "the limit is invalid"
REASON_TIMEOUT_INVALID = "the timeout is invalid"
REASON_TOO_MANY_CONTEXTS = "the lifecycle allows at most two context pages"
REASON_NO_TARGETS = "the lifecycle needs at least one output target"
REASON_TOO_MANY_TARGETS = "the lifecycle allows too many output targets"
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

# The reason a run reports when the sandbox exited without a result. The
# exit code of the child is not turned into a claim about what happened: the
# child chooses that code, so the host only says that there was no result.
REASON_CHILD_FAILED = "the sandbox did not report a result"

# The exit codes of the fixed fake executable. They are internal to the
# script: the host records the code and never turns it into a reason.
#
#  3 the manifest was not the manifest the host confirmed
#  4 a resource was not the sealed version the host named
#  5 the resource count was not the count the host named
#  6 a sealed resource could be written
#  7 a host path was reachable
#  8 the host network was reachable
#  9 an output target binding was not accepted
# 10 the sandbox reported a host network interface
# 11 the instruction was not the instruction the host delivered
# 12 the fixture was not the fixture the manifest pinned
# 13 the mount table held a mount the host did not approve

_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_HEX = re.compile(r"[0-9a-f]{64}")


class ConfirmationCancelled(Exception):
    """Raised by a confirmation callback when the operator cancels the run."""


class _ConfirmationFailed(Exception):
    """Raised when the confirmation callback failed in an undefined way.

    The exception carries no message, so the reason of the refusal stays a
    fixed sentence and the failure of the callback never reaches a report.
    """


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
class LifecycleConfig:
    """What one lifecycle run pins.

    `attempts` is fixed at one and `network` is fixed at false: a run that
    asks for a second attempt or for a network is refused before anything
    starts. `max_bytes` and `max_items` are the input bounds of the run and
    `max_output_bytes` is its output bound. All three are carried in the
    manifest, so the operator confirms the bounds as well.

    `read_paths` are the host paths the fake executable has to find
    unreachable, and they are the only names that reach the child.
    """

    timeout: float = DEFAULT_LIFECYCLE_TIMEOUT
    max_bytes: int = MAX_LIFECYCLE_BYTES
    max_items: int = MAX_LIFECYCLE_ITEMS
    max_output_bytes: int = MAX_LIFECYCLE_OUTPUT_BYTES
    attempts: int = 1
    network: bool = False
    settle_seconds: float = 0.5
    stall_seconds: float = 0.0
    detach_descendant: bool = False
    detach_delay_seconds: float = 0.0
    detach_marker: str = ""
    after_launch: Callable[[], None] | None = None
    read_paths: tuple[str, ...] = ()


@dataclass(frozen=True)
class LifecycleOutcome:
    """What one lifecycle run did, without any receipt content.

    The outcome never carries a sealed handle. The lifecycle owns the handles
    of the captures it made and closes every one of them on every exit, so a
    caller never holds a raw descriptor of an approved receipt or of an
    approved context page.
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


LIFECYCLE_SOURCE = r'''#!/bin/bash
# Synthetic fake executable for the isolated receipt lifecycle probe.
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
detach="0"
detach_delay="0"
detach_marker=""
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
    --detach) detach="$2"; shift 2 ;;
    --detach-delay) detach_delay="$2"; shift 2 ;;
    --detach-marker) detach_marker="$2"; shift 2 ;;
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

if [ "$detach" != "0" ]; then
  # A descendant that detaches itself: it runs in its own process group, it
  # waits, and it only then writes its marker. A descendant that outlives
  # the sandbox writes the marker after the host tore the sandbox down, so
  # the marker is evidence that something survived.
  set -m
  ( read -t "$detach_delay" _ < /dev/zero || true
    printf 'late_marker=%s\n' "$detach_marker"
  ) &
  disown 2>/dev/null || true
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
    for candidate in range(RECEIPT_FD, RECEIPT_FD + 24):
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
    try:
        os.close(number)
    except OSError:
        pass


def _is_seconds(value: object) -> bool:
    """Report whether one value is a number of seconds."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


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


def _lifecycle_outcome(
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
) -> LifecycleOutcome:
    """Return the outcome of a run, with the fields a caller needs."""
    return LifecycleOutcome(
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
    to the lifecycle, which owns it and closes it exactly once. A capture
    that fails closes the handles it already took and hands none back, so a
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


def build_lifecycle_argv(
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
    settle_seconds: float = 0.5,
    stall_seconds: float = 0.0,
    detach: bool = False,
    detach_delay_seconds: float = 0.0,
    detach_marker: str = "",
    read_paths: Sequence[str] = (),
) -> list[str]:
    """Return the bubblewrap command for one lifecycle run.

    The command mounts the approved runtime files and the fixed fake
    executable, and nothing else: no repository, no host home, no runtime
    tree. Every sealed resource, the manifest and the instruction reach the
    child as an inherited descriptor, one at a time, so their bytes never
    reach a host path and never reach an argument list.

    The mount points the host approved are handed to the child, so the child
    can check its own mount table against them.
    """
    argv = [runtime.bwrap]
    for source, destination in runtime.files:
        argv += ["--ro-bind", str(source), destination]
    argv += ["--ro-bind", str(script), SANDBOX_LIFECYCLE_SCRIPT_PATH]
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
        SANDBOX_LIFECYCLE_SCRIPT_PATH,
        "--manifest-fd",
        str(manifest_fd),
        "--manifest-digest",
        manifest_digest,
        "--resource-count",
        str(len(resources)),
        "--receipt",
        receipt_id,
        receipt_digest,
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
    if settle_seconds:
        argv += ["--settle", str(settle_seconds)]
    if stall_seconds:
        argv += ["--stall", str(stall_seconds)]
    if detach:
        argv += [
            "--detach",
            "1",
            "--detach-delay",
            str(detach_delay_seconds),
            "--detach-marker",
            detach_marker,
        ]
    return argv


def approved_mount_points(runtime: SandboxRuntime) -> tuple[str, ...]:
    """Return the mount points the host approved for one sandbox.

    The list is the destination of every approved file plus the fixed fake
    executable. The root, the process table and the device directory are the
    mounts the sandbox itself creates, so the child allows them on its own.
    """
    points = [destination for _source, destination in runtime.files]
    points.append(SANDBOX_LIFECYCLE_SCRIPT_PATH)
    return tuple(points)


def _start_lifecycle_process(
    argv: list[str], *, fds: Sequence[int]
) -> subprocess.Popen[bytes]:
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


def _strip_marker(payload: bytes, marker: str) -> bytes:
    """Return the output of one run without the line of a late marker."""
    if not marker:
        return payload
    token = marker.encode("utf-8")
    return b"\n".join(line for line in payload.splitlines() if token not in line)


def _run_lifecycle_sandbox(
    config: LifecycleConfig,
    runtime: SandboxRuntime,
    manifest_bytes: bytes,
    manifest_digest: str,
    resource_ids: Sequence[str],
    resources: Sequence[tuple[str, str, int, ApprovedSnapshot]],
    targets: Sequence[tuple[str, str, str]],
    receipt_id: str,
    receipt_digest: str,
) -> LifecycleOutcome:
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
            manifest_fd = sealed_bytes_fd(manifest_bytes, LIFECYCLE_MANIFEST_NAME)
            instruction_fd = sealed_bytes_fd(
                INSTRUCTION_SOURCE, LIFECYCLE_INSTRUCTION_NAME
            )
        except OSError:
            return _lifecycle_outcome("failed", REASON_SEAL)

        source_fds = [manifest_fd, instruction_fd] + [
            item[3].fileno() for item in resources
        ]
        try:
            reserved = _reserve_fds(source_fds)
        except OSError:
            return _lifecycle_outcome("failed", REASON_RESERVED)
        try:
            listener = _HostListener()
        except OSError:
            return _lifecycle_outcome("failed", REASON_LISTENER)

        with tempfile.TemporaryDirectory(prefix="pb-lifecycle-") as temp:
            script = Path(temp) / "lifecycle.sh"
            script.write_text(
                LIFECYCLE_SOURCE.replace("@CONTENT@", FIXTURE_CONTENT),
                encoding="utf-8",
            )
            script.chmod(0o755)
            argv = build_lifecycle_argv(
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
                settle_seconds=config.settle_seconds,
                stall_seconds=config.stall_seconds,
                detach=config.detach_descendant,
                detach_delay_seconds=config.detach_delay_seconds,
                detach_marker=config.detach_marker,
                read_paths=config.read_paths,
            )
            try:
                process = _start_lifecycle_process(argv, fds=reserved)
            except OSError:
                return _lifecycle_outcome("failed", REASON_START)

            sandbox_pids, namespace = _await_descendants(
                process.pid, time.monotonic() + LAUNCH_WAIT_SECONDS
            )
            if config.after_launch is not None:
                try:
                    config.after_launch()
                except Exception:  # noqa: BLE001 - the hook may fail in any way
                    _terminate(process)
                    return _lifecycle_outcome("failed", REASON_LAUNCH_HOOK)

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

        channel_closed, marker_seen, watch_failed = _watch_output(
            process.stdout,
            time.monotonic() + CLEANUP_WATCH_SECONDS,
            config.detach_marker,
        )
        token = config.detach_marker.encode("utf-8")
        late_marker = bool(marker_seen) and token not in stdout
        cleanup = _observe_cleanup(
            tracked_pids=sandbox_pids,
            namespace=namespace,
            channel_closed=channel_closed,
            marker_seen=late_marker,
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
        # The host saw the sandbox reach the loopback listener of the host.
        # That is host side evidence, so it does not matter what the sandbox
        # said about it.
        return _lifecycle_outcome(
            "refused",
            REASON_HOST_CONNECTION,
            cleanup=cleanup,
            child_stderr_bytes=stderr_bytes,
            returncode=returncode,
        )
    if timed_out:
        return _lifecycle_outcome(
            "timed_out",
            REASON_TIMEOUT,
            cleanup=cleanup,
            timed_out=True,
            child_stderr_bytes=stderr_bytes,
            returncode=returncode,
        )
    if returncode != 0:
        # The child chose its exit code, so the code is never turned into a
        # claim about what happened inside the sandbox.
        return _lifecycle_outcome(
            "failed",
            REASON_CHILD_FAILED,
            cleanup=cleanup,
            child_stderr_bytes=stderr_bytes,
            returncode=returncode,
        )
    if stdout_total > config.max_output_bytes:
        return _lifecycle_outcome(
            "failed",
            REASON_OUTPUT_LARGE,
            cleanup=cleanup,
            child_stderr_bytes=stderr_bytes,
            returncode=returncode,
        )

    allowlist = ProposalAllowlist(
        targets=tuple(
            AllowedTarget(target_id, base_digest) for target_id, _rid, base_digest in targets
        ),
        receipts=(AllowedReceipt(receipt_id, receipt_digest),),
    )
    result = validate_curation_result(
        _strip_marker(stdout, config.detach_marker), allowlist
    )
    if not result.ok:
        return _lifecycle_outcome(
            "failed",
            result.reason,
            cleanup=cleanup,
            child_stderr_bytes=stderr_bytes,
            returncode=returncode,
        )
    expected_citation = (Citation(receipt_id, receipt_digest),)
    if len(result.proposals) != len(targets):
        return _lifecycle_outcome(
            "failed",
            REASON_COUNT,
            cleanup=cleanup,
            child_stderr_bytes=stderr_bytes,
            returncode=returncode,
        )
    if any(proposal.content != FIXTURE_CONTENT for proposal in result.proposals):
        return _lifecycle_outcome(
            "failed",
            REASON_FIXTURE,
            cleanup=cleanup,
            child_stderr_bytes=stderr_bytes,
            returncode=returncode,
        )
    if any(proposal.citations != expected_citation for proposal in result.proposals):
        return _lifecycle_outcome(
            "failed",
            REASON_CITATION,
            cleanup=cleanup,
            child_stderr_bytes=stderr_bytes,
            returncode=returncode,
        )
    if cleanup == CLEANUP_SURVIVOR_OBSERVED:
        # A run that did not survive its own teardown keeps no proposal: the
        # proposals of a run that is not ok are never handed out.
        return _lifecycle_outcome(
            "failed",
            REASON_SURVIVOR,
            cleanup=cleanup,
            child_stderr_bytes=stderr_bytes,
            returncode=returncode,
        )
    if cleanup == CLEANUP_UNKNOWN:
        # A teardown the host could not observe is never a clean one, so
        # the run is refused rather than reported as a result.
        return _lifecycle_outcome(
            "refused",
            REASON_CLEANUP_UNKNOWN,
            cleanup=cleanup,
            child_stderr_bytes=stderr_bytes,
            returncode=returncode,
        )
    return _lifecycle_outcome(
        "ok",
        "",
        cleanup=cleanup,
        proposals=result.proposals,
        child_stderr_bytes=stderr_bytes,
        returncode=returncode,
    )


def run_receipt_lifecycle(
    root: Path,
    *,
    receipt: ApprovedReceipt,
    contexts: Sequence[ApprovedContextFile] = (),
    targets: Sequence[TargetBinding] = (),
    confirm: Callable[[bytes], str | None],
    config: LifecycleConfig | None = None,
    runtime: SandboxRuntime | None = None,
) -> LifecycleOutcome:
    """Run one isolated receipt to proposal lifecycle.

    The run captures one explicitly approved receipt and at most two
    explicitly approved context pages with the existing capture primitives,
    describes them in a canonical manifest, asks the caller to confirm that
    manifest, and only then hands the sealed handles to the fixed fake
    sandbox one descriptor at a time. The bounded output of the sandbox is
    validated by the existing curation result parser.

    The confirmation callback receives the exact manifest bytes and has to
    echo the domain separated SHA-256 digest of those bytes. A callback that
    declines, that cancels or that echoes anything else refuses the run
    before a child is started.

    The run fails closed. Every refusal carries a fixed reason that names no
    receipt, no page, no path and no content. Nothing is applied, nothing is
    acknowledged, nothing is journaled, nothing is archived, and no profile
    and no model is touched.

    The lifecycle owns the sealed handles of the captures it made. It closes
    every one of them on every exit, including every refusal, and it never
    hands a raw handle to the caller. The descriptors the lifecycle opens for
    the child are closed on every path as well.

    The runtime has to be the one the host approved. A runtime that binds a
    directory of the host, a file the host never reviewed, or another sandbox
    binary is refused before a child is started.
    """
    config = config if config is not None else LifecycleConfig()
    if not isinstance(receipt, ApprovedReceipt):
        raise TypeError("an explicit ApprovedReceipt approval is required")
    context_items = tuple(contexts)
    target_items = tuple(targets)
    for approval in context_items:
        if not isinstance(approval, ApprovedContextFile):
            raise TypeError("an explicit ApprovedContextFile approval is required")
    for binding in target_items:
        if not isinstance(binding, TargetBinding):
            raise TypeError("the targets must be target bindings")
    if not callable(confirm):
        raise TypeError("a confirmation callback is required")

    if config.attempts != 1:
        return _lifecycle_outcome("refused", REASON_ATTEMPTS)
    if config.network:
        return _lifecycle_outcome("refused", REASON_NETWORK)
    if (
        not isinstance(config.max_bytes, int)
        or isinstance(config.max_bytes, bool)
        or config.max_bytes < 0
    ):
        return _lifecycle_outcome("refused", REASON_LIMIT)
    if (
        not isinstance(config.max_items, int)
        or isinstance(config.max_items, bool)
        or config.max_items < 0
    ):
        return _lifecycle_outcome("refused", REASON_LIMIT)
    if (
        not isinstance(config.max_output_bytes, int)
        or isinstance(config.max_output_bytes, bool)
        or config.max_output_bytes < 0
        or config.max_output_bytes > MAX_LIFECYCLE_OUTPUT_BYTES
    ):
        return _lifecycle_outcome("refused", REASON_LIMIT)
    if not _is_seconds(config.timeout) or config.timeout <= 0:
        return _lifecycle_outcome("refused", REASON_TIMEOUT_INVALID)
    if not _is_seconds(config.settle_seconds) or config.settle_seconds < 0:
        return _lifecycle_outcome("refused", REASON_LIMIT)
    if not _is_seconds(config.stall_seconds) or config.stall_seconds < 0:
        return _lifecycle_outcome("refused", REASON_LIMIT)
    if len(context_items) > MAX_LIFECYCLE_CONTEXTS:
        return _lifecycle_outcome("refused", REASON_TOO_MANY_CONTEXTS)
    if not target_items:
        return _lifecycle_outcome("refused", REASON_NO_TARGETS)
    if len(target_items) > MAX_LIFECYCLE_TARGETS:
        return _lifecycle_outcome("refused", REASON_TOO_MANY_TARGETS)

    seen_targets: set[str] = set()
    for binding in target_items:
        if not isinstance(binding.target_id, str) or not _TOKEN.fullmatch(
            binding.target_id
        ):
            return _lifecycle_outcome("refused", REASON_TARGET_ID)
        if binding.target_id in seen_targets:
            return _lifecycle_outcome("refused", REASON_TARGET_DUPLICATE)
        seen_targets.add(binding.target_id)
        if (
            not isinstance(binding.context_index, int)
            or isinstance(binding.context_index, bool)
            or binding.context_index < 0
            or binding.context_index >= len(context_items)
        ):
            return _lifecycle_outcome("refused", REASON_TARGET_BINDING)

    resources, handles, capture_status, capture_reason = _capture_resources(
        root, receipt, context_items
    )
    try:
        if capture_status:
            return _lifecycle_outcome(capture_status, capture_reason)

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
            return _lifecycle_outcome("refused", REASON_BYTES)
        if total_items > config.max_items:
            return _lifecycle_outcome("refused", REASON_ITEMS)

        receipt_id = receipt.receipt_id
        receipt_digest = resources[0][1]
        manifest = {
            "attempt": 1,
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
            "network": False,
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
            "version": LIFECYCLE_VERSION,
        }
        manifest_bytes = canonical_manifest_bytes(manifest)
        manifest_digest = hashlib.sha256(manifest_bytes).hexdigest()
        expected = confirmation_digest(manifest_bytes)
        target_id_list = tuple(binding.target_id for binding in target_items)

        try:
            echoed = _call_confirmation(confirm, manifest_bytes)
        except ConfirmationCancelled:
            return _lifecycle_outcome(
                "refused",
                REASON_CONFIRM_CANCELLED,
                resource_ids=resource_ids,
                target_ids=target_id_list,
                manifest_digest=manifest_digest,
            )
        except _ConfirmationFailed:
            return _lifecycle_outcome(
                "refused",
                REASON_CONFIRM_FAILED,
                resource_ids=resource_ids,
                target_ids=target_id_list,
                manifest_digest=manifest_digest,
            )
        if echoed is None:
            return _lifecycle_outcome(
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
            return _lifecycle_outcome(
                "refused",
                REASON_CONFIRM_MISMATCH,
                resource_ids=resource_ids,
                target_ids=target_id_list,
                manifest_digest=manifest_digest,
            )

        resolved = runtime if runtime is not None else detect_runtime()
        if resolved is None:
            return _lifecycle_outcome(
                "unavailable",
                "the sandbox runtime is unavailable",
                resource_ids=resource_ids,
                target_ids=target_id_list,
                manifest_digest=manifest_digest,
            )
        if not runtime_is_approved(resolved):
            return _lifecycle_outcome(
                "refused",
                REASON_RUNTIME,
                resource_ids=resource_ids,
                target_ids=target_id_list,
                manifest_digest=manifest_digest,
            )
        available, reason = sandbox_available(resolved)
        if not available:
            return _lifecycle_outcome(
                "unavailable",
                reason,
                resource_ids=resource_ids,
                target_ids=target_id_list,
                manifest_digest=manifest_digest,
            )

        outcome = _run_lifecycle_sandbox(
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
        return LifecycleOutcome(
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
        # The lifecycle owns the sealed handles of the captures it made. It
        # closes every one of them on every exit, and it never hands a raw
        # handle to the caller.
        _close_handles(handles)

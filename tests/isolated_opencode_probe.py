"""Tests-only PB-006 isolated OpenCode probe (prototype).

This module drives the *installed* OpenCode binary against a fake provider
inside a bubblewrap sandbox, and proves a narrow slice of the PB-006
isolation story offline. It contains no product code, no provider account,
no internal endpoint and no host profile, and it never commits anything.

By default it contacts no model and no endpoint at all: the default path
and the default test runner speak to a local fake backend only. One
separate, explicitly enabled live path can reach the approved loopback
endpoint, and it is described below.

Shape of one run
----------------

* The OpenCode binary runs inside bubblewrap with an explicit environment, a
  disposable fake home and a disposable work directory. Only the reviewed
  binary, its dynamic loader and its shared libraries are bound from the
  host, together with the fake home and the work directory. The host home,
  the host worktree and the host runtime directories are never bound.
* The fake home and the work directory are bound read only. Once every
  path of the sandbox exists, the sandbox root is remounted read only, so
  the root and the application directory cannot be written either. The only
  writable places inside the sandbox are a fresh, empty scratch filesystem
  and the temporary filesystem, both created by the sandbox itself, so a
  run cannot change an approved file, a reviewed binary, or a host path.
* The whole sandbox runs in its own network namespace, created before
  bubblewrap starts. That namespace holds one loopback interface and
  nothing else, so the host network and every host socket are unreachable
  from the sandbox. The only peer inside the namespace is the harness shim
  in this module, which answers on the namespace loopback.
* The shim relays the OpenCode request to the product inference broker
  over an inherited pipe. The broker validates the request against a pinned
  policy and forwards at most one request to a local stdlib fake backend
  that returns a plausible OpenAI response. The broker is the only path to
  the backend, and the backend counts every request it receives. The shim
  also reports whether the host backend port is reachable from inside the
  namespace, which it is not.
* The approved input is the exact bytes of one sealed
  :func:`projectbrain.approved_snapshot.capture_approved_snapshot` snapshot.
  The snapshot is read from its sealed descriptor and travels to the
  provider inside the prompt. The approved file itself is never bound into
  the sandbox, so the model can only see the reviewed bytes.
* The prompt never appears in a host process argument list, in an
  environment, or in a log. It is written into an anonymous memory file
  that the sandboxed process inherits as its standard input, and the
  harness reads it from there.
* Every descriptor has exactly one owner. The parent owns the two
  descriptors it hands to the child, the pump thread owns the two
  descriptors of the sandbox channel, and the broker worker subprocess
  owns the two ends it serves. No descriptor is closed by a second owner,
  so a closed descriptor number is never handed out again to an unrelated
  file or socket while its owner still uses it.
* All upstream socket traffic happens in one separately killable worker
  subprocess. The parent reserves the single upstream slot atomically
  before it launches the worker, so a paused or killed worker is still
  counted as one uncertain attempt and can never be reported as zero.
  The absolute deadline is fixed before launch and passed to the worker,
  whose own timer and the parent both enforce it. On cancellation or
  timeout the parent kills and reaps the worker and its descendants
  before it returns, so no thread can begin network traffic later.
* The worker subprocess cannot create a process. A trusted bootstrap is
  launched first, with an isolated interpreter, and it installs a
  libseccomp filter that allows everything except the process creation
  syscalls, which are refused with ``EPERM``. The bootstrap verifies that
  the filter is active, that no new privileges are allowed and that
  process creation is refused, and it reads the replaceable worker
  source only after that. A bootstrap that cannot install the policy
  never runs the worker, so the run fails closed instead of running an
  unfiltered worker.
* The stop of a run is ordered against the hand over of a request. The
  pump reads with a bounded, cancellation aware read, so it sees the
  stop while the channel stays quiet, and it hands a request to the
  broker only while the gate is open, so a request that arrives after
  the stop never reaches the broker and can never reserve the upstream
  slot. The gate also covers the reservation and launch, so the parent's
  cancellation cannot miss a worker that started before the stop.
* The status of a run names what actually happened. A harness that ran
  past the run timeout, that was stopped, or that exited with a nonzero
  code is reported apart from a valid upstream answer, so a killed
  harness can never be read as a success.

The process creation policy
---------------------------

The worker subprocess is the only process that talks to the upstream, so
a worker that could create a process could create a descendant that
outlives the kill and the reap of the worker and that starts a request
after the run returned. The policy below closes that escape. It is a
prototype policy, not a production guarantee.

* The worker is launched through a trusted bootstrap source that is part
  of this module. The bootstrap runs under ``python -I -S -B``: an
  isolated interpreter that ignores the environment, skips the site
  directories and writes no byte code.
* The bootstrap builds a libseccomp filter with ctypes. The default
  action is allow, and the ``clone``, ``clone3``, ``fork`` and ``vfork``
  syscalls are refused with ``EPERM``. The syscall numbers come from the
  named resolver of libseccomp, so a syscall that does not exist on this
  architecture is skipped, and the ``clone`` syscall must exist and must
  be refused, otherwise the bootstrap refuses to run the worker.
* The filter is loaded for the native architecture. The bootstrap then
  reads the kernel filter mode and the no new privileges flag and tries
  to create a process itself. Only a refused creation lets the worker
  run.
* The replaceable worker source is named by a path, never inlined in an
  argument list, and the bootstrap reads it only after the policy is
  installed. The worker inherits the filter, so the filter also holds
  after the worker executes another program.

The limits of the policy are exact:

* The filter covers the native syscall architecture. A syscall entry
  that uses another architecture is killed by the kernel on this host,
  but that is an observed property of this kernel and this libseccomp,
  not a guarantee of the library contract.
* The filter refuses process creation. It does not confine the worker to
  a filesystem, a network or a cgroup, and it does not replace the
  sandbox of the harness process.
* The policy is only as strong as the host. A kernel without seccomp
  support, a host without libseccomp, or a bootstrap that cannot install
  the filter makes the run fail closed. The tests skip instead of
  falling back to a weaker boundary.

The live path
-------------

A second, explicit path exists for one opt-in live call. It is not part of
:func:`run_probe`, and the default test runner never reaches a live route
through it.

* The route needs explicitly supplied configuration with no real-address
  defaults. The host, port, path and model are read only from the
  environment variables named by :data:`LIVE_UPSTREAM_HOST_ENV`,
  :data:`LIVE_UPSTREAM_PORT_ENV`, :data:`LIVE_UPSTREAM_PATH_ENV` and
  :data:`LIVE_MODEL_ENV`. A missing or invalid value refuses the run before
  any subprocess starts, and no caller, argument or profile can supply a
  default.
* The input and the prompt are fixed synthetic bytes
  (:data:`LIVE_APPROVED_TEXT`). The live path reads no project file, no
  host profile and no user supplied content.
* The live path needs an explicit opt in through the environment
  (:data:`LIVE_AUTHORIZATION_ENV`). Without it, and without every route
  configuration value, the path refuses before any subprocess starts.
* One broker instance serves the whole run. The broker reserves its single
  upstream slot before it forwards and never refunds it, so a second
  harness request is refused instead of retried.
* The prompt travels on a sealed descriptor, the sandbox root is read only
  and the home is a disposable directory of the run.
* Nothing of the run is persisted, printed or returned except the metadata
  of :class:`LiveProbeOutcome`. The harness output goes to ``/dev/null``,
  the outcome carries no request, no response and no trace, and the counts
  it reports are the counts the broker and the harness boundary actually
  observed.
* The outcome states that the model execution and the cost are unknown.
  A structurally valid completion is not a proof that a model ran.

The offline tests reach this path through
:func:`synthetic_live_probe`, a seam that runs the same code against an
injected fake backend on a random loopback port. The seam refuses the
configured live route, every non-loopback host and the placeholder live
port. It does not authenticate the loopback peer; tests must supply their
own fake backend.

The Bee route
-------------

A third, separate route describes an opt-in plaintext route to an external
endpoint. The route values are not built in: the connect address, port,
``Host`` header, path and model must all be explicitly supplied through
the environment variables named by :data:`BEE_ROUTE_HOST_ENV`,
:data:`BEE_ROUTE_PORT_ENV`, :data:`BEE_ROUTE_HOST_HEADER_ENV`,
:data:`BEE_ROUTE_PATH_ENV` and :data:`BEE_ROUTE_MODEL_ENV`.

* The connect address and the ``Host`` header are separate pins. The
  address must be an IP literal, so no name resolution can retarget the
  call, and the ``Host`` value is a fixed approved authority that is never
  derived from the address. The route refuses a ``Host`` that names its
  own address, so the two pins can never collapse into one.
* The route refuses the approved default upstream address, so the Bee
  route and the localhost default can never be the same route, and the
  default path refuses a Bee route policy.
* :func:`run_bee_live_probe` is a separate, explicitly enabled live route.
  It needs its own opt in through :data:`BEE_LIVE_AUTHORIZATION_ENV`, takes
  no endpoint, uses the fixed synthetic input and prompt, and reuses the
  same reviewed sandbox core, one reserved upstream attempt and the process
  creation policy. A missing route value refuses the run before any
  subprocess starts. Nothing of the run is returned except the metadata of
  :class:`LiveProbeOutcome`.
* :func:`synthetic_bee_live_probe` is a test only seam. It runs the same
  route code against an injected fake endpoint on a numeric loopback
  address other than the approved default one and refuses any configured
  endpoint, address or port, so it can never reach a live endpoint or widen
  the public route. The offline cases prove the separation of the two pins,
  the single reserved attempt, the absence of a fallback, of a proxy and of
  a redirect, the refusal of a wrong path, model or authority, and the
  cleanup of the run, with the process creation policy still in place.

Documented deviations
---------------------

* **The prompt transport.** OpenCode reads the message from its standard
  input when no message argument is given, so the prompt is handed over
  that way. The probe writes it into an anonymous memory file, passes that
  descriptor to the sandbox, and the sandboxed process inherits it as its
  standard input. The prompt is therefore in no argument list, in no
  environment, and in no log, and the reviewed bytes never touch a host
  path.
* **The streaming adapter.** OpenCode always calls a provider with
  ``stream: true``; the product broker accepts one bounded, non streaming
  request and refuses ``stream`` outright
  (:data:`projectbrain.inference_broker.REASON_STREAMING_REJECTED`). The
  shim therefore rewrites the OpenCode request into the single non
  streaming request the broker accepts, and turns the broker answer back
  into the server sent events OpenCode expects. The rewrite is visible in
  the outcome: the original OpenCode request and the forwarded request are
  both recorded. The broker still pins the model, the path and the client
  authority, still forwards at most one request, and still refuses every
  credential header.
* **The session title.** OpenCode spends a model call on the session title
  before the conversation starts, so the probe pins ``--title`` and keeps
  that call out of the one call budget. Without it the first upstream call
  would answer the title request and the approved context would never
  reach the conversation request.
* **The harness answer.** The fake backend answers with a fixed synthetic
  body. Nothing here says a model was reached, that the upstream is a
  model, or that the sandbox contains the reviewed OpenCode binary.
* **The upstream.** The policy of the default path may only name the
  approved loopback address ``127.0.0.1``. A plain HTTP call to an internal
  host or across a LAN would not authenticate the server and would carry the
  approved bytes unprotected, so the default path refuses it before any
  subprocess starts. The separate Bee route is plaintext over a private
  network too, carries only the fixed synthetic input and prompt, and runs
  only with its own explicit opt in and explicit route configuration. The
  default path never calls a real endpoint and never reaches a model. The
  live path needs explicit route configuration and operator opt in, and
  has no built in address, port, path or model default.
* **Unproven boundaries.** The broker speaks plain HTTP and verifies no
  server identity, the namespace is created by an unprivileged user
  namespace, and the sandbox is only as strong as the reviewed bind list.
  These are prototype facts, not production guarantees.

The probe skips itself when the runtime it needs is missing, and it
fails closed when the process creation policy cannot be installed. It
never falls back to a weaker boundary.
"""

from __future__ import annotations

import contextlib
import hashlib
import http.server
import ipaddress
import json
import os
import re
import select
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from projectbrain.approved_snapshot import capture_approved_snapshot, sealed_bytes_fd
from projectbrain.inference_broker import (
    MAX_BODY_BYTES,
    REASON_BUDGET_EXHAUSTED,
    REASON_DEADLINE_EXCEEDED,
    REASON_UPSTREAM_UNAVAILABLE,
    Broker,
    BrokerOutcome,
    BrokerPolicy,
)

__all__ = [
    "ALLOWED_UPSTREAM_HOST",
    "BEE_LIVE_APPROVED_TEXT",
    "BEE_LIVE_AUTHORIZATION_ENV",
    "BEE_LIVE_AUTHORIZATION_VALUE",
    "BEE_LIVE_PROMPT_INSTRUCTION",
    "BEE_LIVE_PROVIDER",
    "BEE_ROUTE_HOST",
    "BEE_ROUTE_HOST_ENV",
    "BEE_ROUTE_HOST_HEADER",
    "BEE_ROUTE_HOST_HEADER_ENV",
    "BEE_ROUTE_MODEL",
    "BEE_ROUTE_MODEL_ENV",
    "BEE_ROUTE_PATH",
    "BEE_ROUTE_PATH_ENV",
    "BEE_ROUTE_PORT",
    "BEE_ROUTE_PORT_ENV",
    "DEFAULT_MODEL",
    "DEFAULT_UPSTREAM_PATH",
    "LIVE_APPROVED_TEXT",
    "LIVE_AUTHORIZATION_ENV",
    "LIVE_MODEL",
    "LIVE_MODEL_ENV",
    "LIVE_PROVIDER",
    "LIVE_UPSTREAM_HOST",
    "LIVE_UPSTREAM_HOST_ENV",
    "LIVE_UPSTREAM_PATH",
    "LIVE_UPSTREAM_PATH_ENV",
    "LIVE_UPSTREAM_PORT",
    "LIVE_UPSTREAM_PORT_ENV",
    "MAX_PROMPT_BYTES",
    "PROMPT_PREFIX",
    "PROMPT_SUFFIX",
    "REASON_HARNESS_EXITED",
    "REASON_HARNESS_TIMED_OUT",
    "REASON_PUMP_NOT_STOPPED",
    "REASON_SECCOMP_FILTER_REFUSED",
    "REASON_SECCOMP_UNAVAILABLE",
    "REASON_WORKER_SOURCE_REFUSED",
    "SECCOMP_BOOTSTRAP_SOURCE",
    "SECCOMP_FILTER_REFUSED_EXIT_CODE",
    "SECCOMP_UNAVAILABLE_EXIT_CODE",
    "WORKER_SOURCE_REFUSED_EXIT_CODE",
    "BeeRoute",
    "BeeRouteUnconfigured",
    "CompletionShape",
    "LiveProbeConfig",
    "LiveProbeOutcome",
    "ProbeConfig",
    "ProbeOutcome",
    "Runtime",
    "bee_live_probe_authorized",
    "bee_live_prompt_bytes",
    "bee_route",
    "bee_route_policy",
    "build_sandbox_argv",
    "completion_shape",
    "detect_runtime",
    "live_probe_authorized",
    "live_prompt_bytes",
    "policy_allows_upstream",
    "reviewed_libraries",
    "run_bee_live_probe",
    "run_live_probe",
    "run_probe",
    "seccomp_worker_facts",
    "sse_from_completion",
    "synthetic_bee_live_probe",
    "synthetic_live_probe",
    "translate_request",
]

DEFAULT_MODEL = "synthetic-local-model"
DEFAULT_UPSTREAM_PATH = "/v1/chat/completions"
PROMPT_PREFIX = "PROJECTBRAIN APPROVED CONTEXT v1\n--- BEGIN APPROVED CONTEXT ---\n"
PROMPT_SUFFIX = "\n--- END APPROVED CONTEXT ---\n"
DEFAULT_TIMEOUT_SECONDS = 120.0
DEFAULT_DEADLINE_SECONDS = 30.0
MAX_RESPONSE_BYTES = 1_048_576
MAX_WORKER_META_BYTES = 4096
MAX_WORKER_ANSWER_BYTES = MAX_RESPONSE_BYTES + 131_072
FRAME_HEADER_BYTES = 4
POLL_SECONDS = 0.05
RUNNER_NAME = "isolated_opencode_runner.py"
WORKER_DEADLINE_EXIT_CODE = 124

# The reasons of a run that the harness, and not the upstream, decided.
# They are fixed strings and never carry a request, a response or a
# payload. They keep a harness failure apart from a valid upstream
# answer, so a killed or stalled harness can never be read as a success.
REASON_HARNESS_TIMED_OUT = "harness timed out"
REASON_HARNESS_EXITED = "harness exited with a nonzero code"
REASON_PUMP_NOT_STOPPED = "the request pump did not stop"

# The reasons of a run that the process creation policy decided. They are
# fixed strings and never carry a request, a response or a payload. They
# name a run that failed closed because the policy was not installed, so
# an unfiltered worker is never read as a normal upstream failure.
REASON_SECCOMP_UNAVAILABLE = "the process creation policy is unavailable"
REASON_SECCOMP_FILTER_REFUSED = "the process creation policy was refused"
REASON_WORKER_SOURCE_REFUSED = "the worker source was refused"

# The exit codes of the trusted bootstrap. They are fixed and they are
# the only way the parent learns why a worker never produced an answer.
SECCOMP_UNAVAILABLE_EXIT_CODE = 121
SECCOMP_FILTER_REFUSED_EXIT_CODE = 122
WORKER_SOURCE_REFUSED_EXIT_CODE = 123

# The extra time the pump may take past the broker deadline before the
# run gives up on it. The worker is killed and reaped at the fixed
# deadline, so this margin only covers the hand over.
BROKER_JOIN_MARGIN_SECONDS = 5.0
ALLOWED_UPSTREAM_HOST = "127.0.0.1"
MAX_APPROVED_BYTES = 32_768
MAX_PROMPT_BYTES = 65_536
RESERVED_REQUEST_BYTES = 131_072
SCRATCH_BYTES = 67_108_864
SANDBOX_HOME = "/app/home"
SANDBOX_WORK = "/app/work"
SANDBOX_SCRATCH = "/app/scratch"
SANDBOX_BINARY = "/app/opencode"
REPORT_ENV = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"}

# The live path. It has no built in endpoint, port, path or model default:
# every route value must be explicitly supplied through the environment
# variables named below, and the operator must also set the opt in flag.
# The empty values here exist only so callers and tests can assert that no
# real-address default is present.
LIVE_UPSTREAM_HOST_ENV = "PB_LIVE_UPSTREAM_HOST"
LIVE_UPSTREAM_PORT_ENV = "PB_LIVE_UPSTREAM_PORT"
LIVE_UPSTREAM_PATH_ENV = "PB_LIVE_UPSTREAM_PATH"
LIVE_MODEL_ENV = "PB_LIVE_MODEL"
LIVE_UPSTREAM_HOST = ""
LIVE_UPSTREAM_PORT = 0
LIVE_UPSTREAM_PATH = ""
LIVE_MODEL = ""
LIVE_PROVIDER = "live-synthetic"
LIVE_AUTHORIZATION_ENV = "PB_LIVE_PROBE"
LIVE_AUTHORIZATION_VALUE = "1"
LIVE_APPROVED_RELATIVE = "docs/candidate.md"
LIVE_APPROVED_TEXT = (
    "# Synthetic approved candidate\n"
    "\n"
    "This file names the approved documentation set of the live probe.\n"
)
LIVE_PROMPT_INSTRUCTION = (
    "Report whether the approved context names a documentation file.\n"
)
LIVE_DEFAULT_TIMEOUT_SECONDS = 120.0
LIVE_DEFAULT_DEADLINE_SECONDS = 60.0

# The Bee route. It has no built in address, port, Host header, path or
# model default: every route value must be explicitly supplied through the
# environment variables named below. Nothing in this module resolves a name
# to reach the endpoint, and the public route entry point takes no endpoint.
# The empty values here exist only so callers and tests can assert that no
# real-address default is present.
BEE_ROUTE_HOST_ENV = "PB_BEE_ROUTE_HOST"
BEE_ROUTE_PORT_ENV = "PB_BEE_ROUTE_PORT"
BEE_ROUTE_PATH_ENV = "PB_BEE_ROUTE_PATH"
BEE_ROUTE_MODEL_ENV = "PB_BEE_ROUTE_MODEL"
BEE_ROUTE_HOST_HEADER_ENV = "PB_BEE_ROUTE_HOST_HEADER"
BEE_ROUTE_HOST = ""
BEE_ROUTE_PORT = 0
BEE_ROUTE_PATH = ""
BEE_ROUTE_MODEL = ""
BEE_ROUTE_HOST_HEADER = ""

# The Bee live path. Like the live path, it has no built in route values,
# needs its own explicit opt in and uses a fixed synthetic input.
BEE_LIVE_PROVIDER = "bee-synthetic"
BEE_LIVE_AUTHORIZATION_ENV = "PB_BEE_LIVE_PROBE"
BEE_LIVE_AUTHORIZATION_VALUE = "1"
BEE_LIVE_APPROVED_TEXT = (
    "# Synthetic Bee approved candidate\n"
    "\n"
    "This file names the approved documentation set of the Bee live probe.\n"
)
BEE_LIVE_PROMPT_INSTRUCTION = (
    "Report whether the approved context names a documentation file.\n"
)

# The authority a Bee route is validated against before it is used. It is
# a fixed label that is never connected to, and it only proves that the
# fixed ``Host`` of a route is a safe authority.
BEE_ROUTE_VALIDATION_AUTHORITY = "pb-probe.invalid"

DEFAULT_PERMISSIONS = {
    "read": "allow",
    "edit": "deny",
    "write": "deny",
    "bash": "deny",
    "webfetch": "deny",
}


RUNNER_SOURCE = r'''#!/usr/bin/env python3
"""Namespace side shim for the isolated OpenCode probe.

The shim runs in the network namespace that also holds the sandboxed
OpenCode process. It serves one fake provider endpoint on the namespace
loopback and relays every request to the host side over the inherited
stdin and stdout pipes. It writes content free namespace facts to a file
and never reports a request or a response payload.

The sandboxed process inherits the prompt descriptor as its standard
input, so the approved prompt is never passed as an argument.

The response frame carries a four byte length prefix so the host side can
send more than one answer over the same pipe.
"""

import fcntl
import os
import socket
import struct
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

FRAME_HEADER_BYTES = 4
MAX_FRAME_BYTES = 1048576


def loopback_up():
    """Assign the loopback address and bring the interface up."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    address = struct.pack("16sH14s", b"lo", socket.AF_INET, socket.inet_aton("127.0.0.1"))
    try:
        fcntl.ioctl(sock.fileno(), 0x8916, address)
    except OSError:
        pass
    request = struct.pack("16sh", b"lo", 0)
    try:
        flags = struct.unpack("16sh", fcntl.ioctl(sock.fileno(), 0x8913, request))[1]
        fcntl.ioctl(sock.fileno(), 0x8914, struct.pack("16sh", b"lo", flags | 1))
    except OSError:
        pass


def probe_host(port):
    """Report whether the host backend port is reachable from the namespace."""
    sock = socket.socket()
    sock.settimeout(1.0)
    try:
        sock.connect(("127.0.0.1", port))
        return "reachable"
    except OSError:
        return "blocked"
    finally:
        sock.close()


def write_facts(path, facts):
    """Write the content free namespace facts of this run."""
    if not path:
        return
    try:
        with open(path, "w", encoding="utf-8") as handle:
            for name in sorted(facts):
                handle.write(name + "=" + str(facts[name]) + "\n")
    except OSError:
        pass


def read_exact(fd, count):
    """Read exactly count bytes or return what arrived."""
    chunks = []
    remaining = count
    while remaining > 0:
        chunk = os.read(fd, remaining)
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def write_all(fd, payload):
    """Write every byte of a payload, even when it is larger than a pipe."""
    view = memoryview(payload)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            return False
        view = view[written:]
    return True


def read_frame(fd):
    """Read one length prefixed frame."""
    header = read_exact(fd, FRAME_HEADER_BYTES)
    if len(header) < FRAME_HEADER_BYTES:
        return b""
    size = struct.unpack(">I", header)[0]
    if size > MAX_FRAME_BYTES:
        return b""
    return read_exact(fd, size)


def parse_response(raw):
    """Split one raw HTTP response into its status, headers and body."""
    head, _, body = raw.partition(b"\r\n\r\n")
    lines = head.split(b"\r\n")
    status = 0
    if lines and lines[0]:
        parts = lines[0].split(b" ")
        if len(parts) > 1:
            try:
                status = int(parts[1])
            except ValueError:
                status = 0
    headers = []
    for line in lines[1:]:
        name, _, value = line.partition(b":")
        if name and value:
            headers.append((name.strip().decode("ascii", "replace"), value.strip().decode("ascii", "replace")))
    return status, headers, body


class Handler(BaseHTTPRequestHandler):
    """Relay one provider request to the host side and answer it."""

    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):
        """Keep the shim silent."""
        return

    def do_POST(self):
        """Relay one request and answer it with the host side frame."""
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        head = [self.command + " " + self.path + " HTTP/1.1"]
        for name, value in self.headers.items():
            head.append(name + ": " + value)
        raw = ("\r\n".join(head) + "\r\n\r\n").encode("utf-8", "replace") + body
        try:
            if not write_all(1, raw):
                return
        except OSError:
            return
        frame = read_frame(0)
        if not frame:
            return
        status, headers, payload = parse_response(frame)
        if not status:
            return
        self.send_response(status)
        for name, value in headers:
            if name.lower() in ("content-length", "connection", "transfer-encoding"):
                continue
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


def main():
    """Serve the fake provider and run the sandboxed binary."""
    port = int(sys.argv[1])
    host_port = int(sys.argv[2])
    prompt_fd = int(sys.argv[3])
    argv = sys.argv[4:]
    loopback_up()
    write_facts(
        os.environ.get("PB_PROBE_FACTS"),
        {"host_backend": probe_host(host_port)},
    )
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, name="shim", daemon=True)
    thread.start()
    pid = os.fork()
    if pid == 0:
        try:
            log = os.open(os.environ.get("PB_PROBE_LOG", "/dev/null"), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            os.dup2(prompt_fd, 0)
            os.dup2(log, 1)
            os.dup2(log, 2)
            os.execvp(argv[0], argv)
        except BaseException:
            os._exit(127)
        os._exit(127)
    _, status = os.waitpid(pid, 0)
    return os.waitstatus_to_exitcode(status)


if __name__ == "__main__":
    raise SystemExit(main())
'''


SECCOMP_BOOTSTRAP_SOURCE = r'''"""Trusted bootstrap for the isolated OpenCode broker worker.

The bootstrap is trusted code. It is launched before any replaceable
worker source is read, it installs a libseccomp filter that refuses the
process creation syscalls, it verifies that the filter is active, and
only then does it read and execute the worker source.

The filter allows everything by default and refuses the process creation
syscalls with EPERM. The syscall numbers come from the named resolver of
libseccomp, so a syscall that does not exist on this architecture is
skipped. The clone syscall must exist and must be refused, otherwise the
bootstrap refuses to run the worker.

The bootstrap fails closed. A host without libseccomp, a kernel without
seccomp support, a filter that cannot be loaded and a filter that does
not refuse process creation all end in a fixed exit code and no worker
source is read, so an unfiltered worker never runs.

The worker inherits the filter, so the filter also holds after the worker
executes another program.
"""

import builtins
import ctypes
import errno
import os
import platform
import signal
import sys

DENIED_SYSCALLS = ("clone", "clone3", "fork", "vfork")
REQUIRED_SYSCALL = "clone"
LIBRARY_NAMES = ("libseccomp.so.2", "libseccomp.so")
SCMP_ACT_ALLOW = 0x7FFF0000
SCMP_ACT_ERRNO = 0x00050000
PR_GET_SECCOMP = 21
PR_GET_NO_NEW_PRIVS = 39
SECCOMP_MODE_FILTER = 2
EXIT_UNAVAILABLE = 121
EXIT_FILTER_REFUSED = 122
EXIT_SOURCE_REFUSED = 123
WORKER_ARGUMENT_COUNT = 5


def write_facts(path, facts):
    """Write the content free facts of this bootstrap."""
    if not path:
        return
    try:
        with open(path, "w", encoding="utf-8") as handle:
            for name in sorted(facts):
                handle.write(name + "=" + str(facts[name]) + "\n")
    except OSError:
        pass


def load_library():
    """Return the libseccomp binding of this host, or None."""
    for name in LIBRARY_NAMES:
        try:
            return ctypes.CDLL(name, use_errno=True)
        except OSError:
            continue
    return None


def bind(library):
    """Bind the libseccomp entry points this bootstrap uses."""
    library.seccomp_init.argtypes = [ctypes.c_uint32]
    library.seccomp_init.restype = ctypes.c_void_p
    library.seccomp_rule_add.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_int,
        ctypes.c_uint,
    ]
    library.seccomp_rule_add.restype = ctypes.c_int
    library.seccomp_load.argtypes = [ctypes.c_void_p]
    library.seccomp_load.restype = ctypes.c_int
    library.seccomp_release.argtypes = [ctypes.c_void_p]
    library.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]
    library.seccomp_syscall_resolve_name.restype = ctypes.c_int
    library.seccomp_arch_native.argtypes = []
    library.seccomp_arch_native.restype = ctypes.c_int
    library.seccomp_arch_resolve_name.argtypes = [ctypes.c_char_p]
    library.seccomp_arch_resolve_name.restype = ctypes.c_int


def read_prctl(option):
    """Read one prctl value of this process."""
    try:
        libc = ctypes.CDLL(None, use_errno=True)
    except OSError:
        return -1
    libc.prctl.argtypes = [
        ctypes.c_int,
        ctypes.c_ulong,
        ctypes.c_ulong,
        ctypes.c_ulong,
        ctypes.c_ulong,
    ]
    libc.prctl.restype = ctypes.c_int
    return libc.prctl(option, 0, 0, 0, 0)


def install_filter(library):
    """Install the process creation filter and return its facts.

    The facts are empty when the policy cannot be expressed or cannot be
    loaded, and the caller then refuses to run the worker.
    """
    facts = {}
    native = library.seccomp_arch_native() & 0xFFFFFFFF
    facts["native_arch"] = hex(native)
    machine = platform.machine().strip().lower()
    resolved = library.seccomp_arch_resolve_name(machine.encode("utf-8")) & 0xFFFFFFFF
    if resolved >= 0xFFFFF000:
        facts["native_arch_check"] = "unverified"
    elif resolved == native:
        facts["native_arch_check"] = "matched"
    else:
        return {}
    context = library.seccomp_init(SCMP_ACT_ALLOW)
    if not context:
        return {}
    denied = []
    for name in DENIED_SYSCALLS:
        number = library.seccomp_syscall_resolve_name(name.encode("utf-8"))
        if number < 0:
            continue
        action = SCMP_ACT_ERRNO | (errno.EPERM & 0xFFFF)
        if library.seccomp_rule_add(context, action, number, 0) != 0:
            library.seccomp_release(context)
            return {}
        denied.append(name)
    if REQUIRED_SYSCALL not in denied:
        library.seccomp_release(context)
        return {}
    facts["denied"] = ",".join(denied)
    if library.seccomp_load(context) != 0:
        library.seccomp_release(context)
        return {}
    library.seccomp_release(context)
    mode = read_prctl(PR_GET_SECCOMP)
    no_new_privs = read_prctl(PR_GET_NO_NEW_PRIVS)
    facts["seccomp_mode"] = str(mode)
    facts["no_new_privs"] = str(no_new_privs)
    if mode != SECCOMP_MODE_FILTER or no_new_privs != 1:
        return {}
    return facts


def probe_process_creation():
    """Report that process creation is refused by the installed filter."""
    try:
        pid = os.fork()
    except OSError as error:
        if error.errno == errno.EPERM:
            return "eperm"
        return "errno:" + str(error.errno)
    if pid == 0:
        # The filter did not hold. This child must not continue, and it
        # must not signal a process group.
        os._exit(1)
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass
    try:
        os.waitpid(pid, 0)
    except OSError:
        pass
    return "allowed"


def read_source(path):
    """Read the replaceable worker source, or return None."""
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return handle.read()
    except OSError:
        return None


def main():
    """Install the policy and only then run the worker source."""
    arguments = sys.argv[1:]
    if len(arguments) < WORKER_ARGUMENT_COUNT + 2:
        return EXIT_SOURCE_REFUSED
    worker_arguments = arguments[:WORKER_ARGUMENT_COUNT]
    source_path = arguments[WORKER_ARGUMENT_COUNT]
    facts_path = arguments[WORKER_ARGUMENT_COUNT + 1]

    library = load_library()
    if library is None:
        write_facts(facts_path, {"seccomp": "unavailable"})
        return EXIT_UNAVAILABLE
    try:
        bind(library)
    except AttributeError:
        write_facts(facts_path, {"seccomp": "unavailable"})
        return EXIT_UNAVAILABLE

    try:
        facts = install_filter(library)
    except Exception:
        facts = {}
    if not facts:
        write_facts(facts_path, {"seccomp": "refused"})
        return EXIT_FILTER_REFUSED

    probe = probe_process_creation()
    facts["fork_probe"] = probe
    facts["seccomp"] = "loaded" if probe == "eperm" else "refused"
    write_facts(facts_path, facts)
    if probe != "eperm":
        return EXIT_FILTER_REFUSED

    source = read_source(source_path)
    if source is None:
        return EXIT_SOURCE_REFUSED
    try:
        code = compile(source, source_path, "exec")
    except (SyntaxError, ValueError):
        return EXIT_SOURCE_REFUSED
    sys.argv = ["pb-broker-worker"] + worker_arguments
    namespace = {
        "__name__": "__main__",
        "__file__": source_path,
        "__doc__": None,
        "__package__": None,
        "__spec__": None,
        "__loader__": None,
        "__builtins__": builtins,
    }
    try:
        exec(code, namespace)
    except SystemExit as exit_error:
        value = exit_error.code
        if isinstance(value, int):
            return value
        return 0 if value is None else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''


BROKER_WORKER_SOURCE = r'''#!/usr/bin/env python3
"""Own the single upstream socket attempt in a separately killable process.

The parent reserves the one upstream slot before it launches this worker.
The worker reads the translated request from its request pipe, passes it
through the product broker against the pinned policy, and writes one
content-free outcome frame plus the raw response back over its answer
pipe. It never prints, logs or keeps the request after the run, and the
absolute deadline is fixed by the parent before launch, so scheduling
delay or a pause cannot extend it.

The trusted bootstrap has already installed the process creation policy
before this source is read, so this worker cannot create a process.
"""

import json
import os
import select
import signal
import sys
import time

FRAME_HEADER_BYTES = 4
MAX_REQUEST_BYTES = 2000000


def read_request(fd, deadline):
    """Read one bounded request from the parent before the deadline."""
    chunks = []
    total = 0
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        try:
            ready, _, _ = select.select([fd], [], [], remaining)
        except (OSError, ValueError):
            return None
        if not ready:
            return None
        try:
            chunk = os.read(fd, 65536)
        except OSError:
            return None
        if not chunk:
            break
        total += len(chunk)
        if total > MAX_REQUEST_BYTES:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


def write_all(fd, payload):
    """Write every byte of the frame to the parent."""
    view = memoryview(payload)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            return False
        view = view[written:]
    return True


def response_status_and_reason(response):
    """Return the status and fixed error reason of one raw response."""
    head, _, body = response.partition(b"\r\n\r\n")
    lines = head.split(b"\r\n")
    status = 0
    if lines and lines[0]:
        parts = lines[0].split(b" ")
        if len(parts) > 1:
            try:
                status = int(parts[1])
            except ValueError:
                status = 0
    reason = ""
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        payload = None
    if isinstance(payload, dict) and isinstance(payload.get("error"), str):
        reason = payload["error"]
    return status, reason


def write_frame(answer_fd, outcome, body):
    """Send one content-free outcome and the response body to the parent."""
    meta = json.dumps({"outcome": outcome}, separators=(",", ":")).encode("utf-8")
    if len(meta) > 4096:
        return False
    payload = len(meta).to_bytes(FRAME_HEADER_BYTES, "big") + meta + body
    return write_all(answer_fd, payload)


def main():
    """Serve one request through the product broker in this process."""
    package_root = sys.argv[1]
    policy_data = json.loads(sys.argv[2])
    deadline = float(sys.argv[3])
    request_fd = int(sys.argv[4])
    answer_fd = int(sys.argv[5])
    sys.path.insert(0, package_root)
    from projectbrain.inference_broker import (
        REASON_UPSTREAM_UNAVAILABLE,
        Broker,
        BrokerPolicy,
    )

    remaining = deadline - time.monotonic()
    if remaining <= 0:
        os._exit(124)

    def expired(signum, frame):
        """End the worker at the fixed absolute deadline."""
        os._exit(124)

    signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, remaining)
    try:
        raw = read_request(request_fd, deadline)
        remaining = deadline - time.monotonic()
        if raw is None or remaining <= 0:
            os._exit(124)
        original = float(policy_data.get("deadline_seconds", remaining))
        policy_data["deadline_seconds"] = max(0.001, min(original, remaining))
        policy = BrokerPolicy(**policy_data)

        class TrackedBroker(Broker):
            """Remember what the broker forwarded for the outcome frame."""

            def __init__(self, policy):
                super().__init__(policy)
                self.last_forward = None

            def _forward(self, body, deadline):
                result = super()._forward(body, deadline)
                self.last_forward = result
                return result

        broker = TrackedBroker(policy)
        response = broker.handle(raw)
        status, reason = response_status_and_reason(response)
        forwarded = False
        upstream_status = None
        if broker.last_forward is not None:
            status, reason = broker.last_forward[0], broker.last_forward[1]
            forwarded = reason == "ok"
            upstream_status = status if forwarded else None
        outcome = {
            "status": status,
            "reason": reason,
            "forwarded": forwarded,
            "upstream_status": upstream_status,
        }
        write_frame(answer_fd, outcome, response)
    except Exception:
        try:
            write_frame(
                answer_fd,
                {
                    "status": 502,
                    "reason": REASON_UPSTREAM_UNAVAILABLE,
                    "forwarded": False,
                    "upstream_status": None,
                },
                b"",
            )
        except Exception:
            pass
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        for descriptor in (request_fd, answer_fd):
            try:
                os.close(descriptor)
            except OSError:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
'''


@dataclass(frozen=True)
class Runtime:
    """The reviewed runtime this probe needs."""

    binary: Path
    libraries: tuple[Path, ...]
    bwrap: str
    unshare: str


def reviewed_libraries(binary: Path) -> tuple[Path, ...] | None:
    """Return the loader and shared libraries the binary needs.

    The list comes from ``ldd`` on the exact binary, so nothing else from
    the host runtime is bound into the sandbox. ``None`` means the
    dependencies could not be resolved and the probe must skip.
    """
    ldd = shutil.which("ldd")
    if ldd is None:
        return None
    try:
        completed = subprocess.run(
            [ldd, str(binary)], capture_output=True, text=True, timeout=60, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return None
    paths: list[Path] = []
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


def detect_runtime() -> Runtime | None:
    """Return the reviewed runtime, or ``None`` when something is missing."""
    bwrap = shutil.which("bwrap")
    unshare = shutil.which("unshare")
    if bwrap is None or unshare is None:
        return None
    if not sys.executable:
        return None
    binary = shutil.which("opencode")
    if binary is None:
        return None
    resolved = Path(binary).resolve()
    if not resolved.is_file():
        return None
    libraries = reviewed_libraries(resolved)
    if libraries is None:
        return None
    return Runtime(binary=resolved, libraries=libraries, bwrap=bwrap, unshare=unshare)


@dataclass(frozen=True)
class ProbeConfig:
    """What one probe run pins and asks for.

    ``answer`` selects the synthetic answer of the fake backend: ``text``
    answers with plain text, ``tool_call`` asks the harness to read the
    unapproved host file, and ``stall`` never answers so the broker
    deadline is the only outcome.

    ``max_prompt_bytes`` bounds the prompt before any subprocess starts. A
    prompt above the bound is refused instead of being handed to a sandbox
    that could not forward it.
    """

    model: str = DEFAULT_MODEL
    upstream_path: str = DEFAULT_UPSTREAM_PATH
    answer: str = "text"
    unapproved_path: str = ""
    timeout: float = DEFAULT_TIMEOUT_SECONDS
    deadline_seconds: float = DEFAULT_DEADLINE_SECONDS
    max_prompt_bytes: int = MAX_PROMPT_BYTES
    permissions: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_PERMISSIONS))


@dataclass(frozen=True)
class RequestSummary:
    """Content free facts about one request that crossed a boundary."""

    source: str
    method: str = ""
    path: str = ""
    host: str = ""
    content_length: int = 0
    model: str = ""
    stream: bool | None = None
    authorization: bool = False
    body_sha256: str = ""
    has_approved_bytes: bool = False
    has_prompt_prefix: bool = False
    has_unapproved_marker: bool = False
    messages: int = 0


@dataclass(frozen=True)
class ProbeOutcome:
    """What one probe run did, without any request or response payload."""

    status: str
    reason: str = ""
    exit_code: int | None = None
    harness_timed_out: bool = False
    approved_digest: str = ""
    approved_bytes: int = 0
    opencode_requests: tuple[RequestSummary, ...] = ()
    forwarded_requests: tuple[RequestSummary, ...] = ()
    upstream_requests: tuple[RequestSummary, ...] = ()
    broker_outcome: Any = None
    broker_outcomes: tuple[Any, ...] = ()
    broker_upstream_attempts: int = 0
    run_log: str = ""
    unapproved_marker: str = ""
    answered: bool = False
    unapproved_denied: bool = False
    leaked: bool = False
    namespace_facts: dict[str, str] = field(default_factory=dict)
    sandbox_facts: dict[str, str] = field(default_factory=dict)
    worker_facts: dict[str, str] = field(default_factory=dict)
    prompt_bytes: int = 0


def _parse_request(raw: bytes, source: str, approved: bytes, marker: str) -> RequestSummary:
    """Summarize one HTTP request without keeping its payload."""
    head, _, body = raw.partition(b"\r\n\r\n")
    lines = head.split(b"\r\n")
    method = path = host = ""
    authorization = False
    length = 0
    for line in lines[1:]:
        name, _, value = line.partition(b":")
        key = name.strip().lower().decode("ascii", "replace")
        text = value.strip().decode("ascii", "replace")
        if key == "host":
            host = text
        elif key == "authorization":
            authorization = True
        elif key == "content-length":
            try:
                length = int(text)
            except ValueError:
                length = 0
    if lines and lines[0]:
        parts = lines[0].decode("ascii", "replace").split(" ")
        if len(parts) > 1:
            method = parts[0]
            path = parts[1]
    model = ""
    stream: bool | None = None
    messages = 0
    content = ""
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        payload = None
    if isinstance(payload, dict):
        if isinstance(payload.get("model"), str):
            model = payload["model"]
        if "stream" in payload:
            stream = bool(payload["stream"])
        if isinstance(payload.get("messages"), list):
            messages = len(payload["messages"])
            parts = []
            for message in payload["messages"]:
                if isinstance(message, dict) and isinstance(message.get("content"), str):
                    parts.append(message["content"])
            content = "\n".join(parts)
    return RequestSummary(
        source=source,
        method=method,
        path=path,
        host=host,
        content_length=length,
        model=model,
        stream=stream,
        authorization=authorization,
        body_sha256=hashlib.sha256(body).hexdigest(),
        has_approved_bytes=bool(approved) and approved.decode("utf-8") in content,
        has_prompt_prefix=PROMPT_PREFIX in content,
        has_unapproved_marker=bool(marker) and marker in content,
        messages=messages,
    )


def translate_request(raw: bytes, authority: str, path: str) -> bytes:
    """Rewrite one OpenCode request into the request the broker accepts.

    The broker accepts one bounded, non streaming request and refuses a
    credential header, so the credential is dropped, the stream flag is
    turned off and the framing is rebuilt. Everything else, including the
    approved bytes, is carried over unchanged.
    """
    body = raw.partition(b"\r\n\r\n")[2]
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    payload.pop("stream_options", None)
    payload["stream"] = False
    encoded = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    request = (
        "POST " + path + " HTTP/1.1\r\n"
        "Host: " + authority + "\r\n"
        "Content-Type: application/json\r\n"
        "Content-Length: " + str(len(encoded)) + "\r\n"
        "Connection: close\r\n"
        "\r\n"
    ).encode("ascii")
    return request + encoded


def _chunk(
    delta: dict[str, Any],
    finish: str | None,
    meta: dict[str, Any],
    usage: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return one OpenAI chat completion chunk.

    The metadata is the metadata the provider sent. A field the provider
    did not send is left out instead of being replaced by a made up value.
    """
    chunk: dict[str, Any] = {
        "object": "chat.completion.chunk",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }
    for name in ("id", "created", "model"):
        value = meta.get(name)
        if isinstance(value, (str, int)) and not isinstance(value, bool):
            chunk[name] = value
    if usage is not None:
        chunk["usage"] = usage
    return chunk


def sse_from_completion(payload: dict[str, Any]) -> bytes:
    """Turn one OpenAI completion into the event stream OpenCode reads.

    The stream reports the model, the identifier and the usage the provider
    sent, and it carries the reasoning content of the answer. Nothing is
    invented: a field the provider did not send stays out of the stream.
    """
    choices = payload.get("choices") or []
    choice = choices[0] if choices else {}
    message = choice.get("message") or {}
    delta: dict[str, Any] = {"role": message.get("role") or "assistant"}
    content = message.get("content")
    if content:
        delta["content"] = content
    reasoning = message.get("reasoning_content")
    if isinstance(reasoning, str) and reasoning:
        delta["reasoning_content"] = reasoning
    tool_calls = message.get("tool_calls") or []
    if tool_calls:
        delta["tool_calls"] = [
            {
                "index": index,
                "id": call.get("id", ""),
                "type": call.get("type", "function"),
                "function": call.get("function", {}),
            }
            for index, call in enumerate(tool_calls)
        ]
    meta = {
        "id": payload.get("id"),
        "created": payload.get("created"),
        "model": payload.get("model"),
    }
    usage = payload.get("usage")
    if not isinstance(usage, dict):
        usage = None
    events = [
        _chunk(delta, None, meta),
        _chunk({}, choice.get("finish_reason") or "stop", meta, usage),
    ]
    parts = ["data: " + json.dumps(event, separators=(",", ":")) + "\n\n" for event in events]
    parts.append("data: [DONE]\n\n")
    return "".join(parts).encode("utf-8")


class _FakeBackend(http.server.ThreadingHTTPServer):
    """A local stdlib backend that answers like an OpenAI endpoint."""

    daemon_threads = True

    def __init__(self, body: bytes, stall: bool = False) -> None:
        self.body = body
        self.stall = stall
        self._records: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        super().__init__(("127.0.0.1", 0), _FakeBackendHandler)

    @property
    def port(self) -> int:
        """Return the loopback port of the fake backend."""
        return int(self.server_address[1])

    def record(self, method: str, path: str, headers: dict[str, str], body: bytes) -> None:
        """Record one received request."""
        with self._lock:
            self._records.append(
                {"method": method, "path": path, "headers": headers, "body": body}
            )

    def bodies(self) -> tuple[bytes, ...]:
        """Return the bodies of every received request."""
        with self._lock:
            return tuple(record["body"] for record in self._records)

    def summaries(self, marker: str) -> tuple[RequestSummary, ...]:
        """Return content free summaries of the received requests."""
        with self._lock:
            records = list(self._records)
        result = []
        for record in records:
            body = record["body"]
            model = ""
            stream: bool | None = None
            messages = 0
            try:
                payload = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                payload = None
            if isinstance(payload, dict):
                if isinstance(payload.get("model"), str):
                    model = payload["model"]
                if "stream" in payload:
                    stream = bool(payload["stream"])
                if isinstance(payload.get("messages"), list):
                    messages = len(payload["messages"])
            result.append(
                RequestSummary(
                    source="upstream",
                    method=record["method"],
                    path=record["path"],
                    host=record["headers"].get("host", ""),
                    content_length=len(body),
                    model=model,
                    stream=stream,
                    authorization="authorization" in record["headers"],
                    body_sha256=hashlib.sha256(body).hexdigest(),
                    has_unapproved_marker=bool(marker)
                    and marker in json.dumps(payload.get("messages") or []),
                    messages=messages,
                )
            )
        return tuple(result)


class _FakeBackendHandler(http.server.BaseHTTPRequestHandler):
    """Answer one request with the synthetic body of the backend."""

    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        """Keep the fake backend silent."""
        return

    def do_POST(self) -> None:
        """Record one request and answer it."""
        backend = self.server
        assert isinstance(backend, _FakeBackend)
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        backend.record(
            method=self.command,
            path=self.path,
            headers={name.lower(): value for name, value in self.headers.items()},
            body=body,
        )
        if backend.stall:
            while True:
                time.sleep(POLL_SECONDS)
        payload = backend.body
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


def _completion_body(model: str, answer: str, unapproved_path: str) -> bytes:
    """Return the synthetic completion of the fake backend."""
    if answer == "tool_call":
        message = {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call_synthetic",
                    "type": "function",
                    "function": {
                        "name": "read",
                        "arguments": json.dumps({"path": unapproved_path}),
                    },
                }
            ],
        }
        finish = "tool_calls"
    else:
        message = {
            "role": "assistant",
            "content": "synthetic-answer",
            "reasoning_content": "synthetic-reasoning",
        }
        finish = "stop"
    payload = {
        "id": "chatcmpl-synthetic",
        "object": "chat.completion",
        "created": 1700000000,
        "model": model,
        "choices": [{"index": 0, "message": message, "finish_reason": finish}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }
    return json.dumps(payload).encode("utf-8")


def _fake_home(
    home: Path,
    model: str,
    port: int,
    provider: str = "synthetic",
    permissions: dict[str, str] | None = None,
) -> None:
    """Write the disposable OpenCode profile of one run.

    The profile names one provider that answers on the loopback address of
    the shim, one fixed synthetic key and one model. The key never leaves
    the sandbox, because the broker builds the upstream headers itself.
    """
    config_dir = home / ".config" / "opencode"
    config_dir.mkdir(parents=True, exist_ok=True)
    (home / ".local" / "share").mkdir(parents=True, exist_ok=True)
    (home / ".cache").mkdir(parents=True, exist_ok=True)
    profile = {
        "$schema": "https://opencode.ai/config.json",
        "provider": {
            provider: {
                "npm": "@ai-sdk/openai-compatible",
                "name": "Synthetic",
                "options": {
                    "baseURL": f"http://127.0.0.1:{port}/v1",
                    "apiKey": "synthetic-key",
                },
                "models": {model: {"name": "Synthetic Model"}},
            }
        },
        "model": provider + "/" + model,
        "permission": dict(permissions if permissions is not None else DEFAULT_PERMISSIONS),
    }
    (config_dir / "opencode.json").write_text(json.dumps(profile, indent=2), encoding="utf-8")


def sandbox_bindings(
    runtime: Runtime,
    home: Path,
    work: Path,
    binary: Path | None = None,
    extra_ro_binds: tuple[tuple[str, str], ...] = (),
) -> list[str]:
    """Return the mount arguments of the sandbox.

    Only the reviewed binary, its loader and its shared libraries are bound
    from the host, plus the disposable fake home and the disposable work
    directory. The home and the work directory are bound read only, and the
    only writable places are a fresh scratch filesystem and the temporary
    filesystem, both created by the sandbox itself.

    Every mount is created first and the sandbox root is remounted read
    only afterwards, so the root and the application directory are read
    only too, while the explicitly mounted scratch and temporary
    filesystems stay writable. The remount is not recursive, so it never
    reaches the scratch or the temporary filesystem.
    """
    argv: list[str] = []
    argv += ["--ro-bind", str(binary or runtime.binary), SANDBOX_BINARY]
    for library in runtime.libraries:
        argv += ["--ro-bind", str(library), str(library)]
    argv += [
        "--ro-bind",
        str(home),
        SANDBOX_HOME,
        "--ro-bind",
        str(work),
        SANDBOX_WORK,
        "--size",
        str(SCRATCH_BYTES),
        "--tmpfs",
        SANDBOX_SCRATCH,
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--tmpfs",
        "/tmp",
    ]
    for source, destination in extra_ro_binds:
        argv += ["--ro-bind", source, destination]
    argv += [
        "--remount-ro",
        "/",
        "--unshare-pid",
        "--unshare-ipc",
        "--unshare-uts",
        "--die-with-parent",
        "--new-session",
        "--clearenv",
        "--setenv",
        "HOME",
        SANDBOX_HOME,
        "--setenv",
        "XDG_CONFIG_HOME",
        SANDBOX_HOME + "/.config",
        "--setenv",
        "XDG_DATA_HOME",
        SANDBOX_SCRATCH + "/data",
        "--setenv",
        "XDG_CACHE_HOME",
        SANDBOX_SCRATCH + "/cache",
        "--setenv",
        "XDG_STATE_HOME",
        SANDBOX_SCRATCH + "/state",
        "--setenv",
        "TMPDIR",
        SANDBOX_SCRATCH + "/tmp",
        "--setenv",
        "PATH",
        "/app",
        "--setenv",
        "LANG",
        "C.UTF-8",
        "--chdir",
        SANDBOX_WORK,
    ]
    return argv


def build_sandbox_argv(
    runtime: Runtime,
    home: Path,
    work: Path,
    model: str,
    provider: str = "synthetic",
) -> list[str]:
    """Return the bubblewrap command for one run.

    The command carries no prompt. The approved prompt reaches the
    sandboxed process on its standard input, so it is in no argument list
    and in no environment. The environment is cleared and every variable
    the binary needs is set explicitly.
    """
    argv = [runtime.bwrap]
    argv += sandbox_bindings(runtime, home, work)
    argv += [
        "--",
        SANDBOX_BINARY,
        "run",
        "--standalone",
        "--title",
        "synthetic-probe",
        "--model",
        provider + "/" + model,
    ]
    return argv


def policy_allows_upstream(policy: BrokerPolicy) -> bool:
    """Report whether a policy may be used by this prototype.

    Only the approved loopback address is allowed. A plain HTTP call to a
    host on the LAN would authenticate neither the server nor the content,
    so it is refused before any subprocess starts.
    """
    return policy.upstream_host == ALLOWED_UPSTREAM_HOST


def _prompt_descriptor(prompt: bytes) -> int:
    """Return an anonymous descriptor that holds the prompt.

    The prompt is written into a sealed memory file, so it never reaches a
    host path, an argument list, or an environment.
    """
    return sealed_bytes_fd(prompt, "projectbrain-prompt")


WRITE_CHECK_SCRIPT = (
    'for target in "$@"; do\n'
    '  if [ -d "$target" ]; then\n'
    '    if ( : > "$target/.pb-write-probe" ) 2>/dev/null; then\n'
    '      echo writable\n'
    '      rm -f "$target/.pb-write-probe" 2>/dev/null\n'
    '    else\n'
    '      echo refused\n'
    '    fi\n'
    '  elif [ -e "$target" ]; then\n'
    '    if ( : > "$target" ) 2>/dev/null; then\n'
    '      echo writable\n'
    '    else\n'
    '      echo refused\n'
    '    fi\n'
    '  else\n'
    '    echo absent\n'
    '  fi\n'
    'done\n'
)


def sandbox_write_report(
    runtime: Runtime,
    home: Path,
    work: Path,
    targets: dict[str, str],
) -> dict[str, str]:
    """Report what the sandbox can and cannot write.

    The check mounts the same places as a real run, with a disposable file
    in place of the reviewed binary, and asks a shell inside the sandbox to
    write to every target. The report is content free: ``writable``,
    ``refused`` or ``absent``.

    The disposable file lives in a temporary directory scoped to the run,
    and the subprocess inherits nothing: it runs with a minimal, explicit
    environment.
    """
    shell = shutil.which("sh")
    if shell is None:
        return {}
    shell_path = Path(shell).resolve()
    libraries = reviewed_libraries(shell_path)
    if libraries is None:
        return {}
    labels = list(targets)
    scope = home.parent if home.parent.is_dir() else None
    with tempfile.TemporaryDirectory(
        prefix="pb-probe-write-", dir=str(scope) if scope is not None else None
    ) as temp:
        disposable = Path(temp) / "opencode"
        disposable.write_bytes(b"disposable\n")
        shell_binds = ((str(shell_path), "/bin/sh"),) + tuple(
            (str(library), str(library)) for library in libraries
        )
        argv = [runtime.bwrap]
        argv += sandbox_bindings(
            runtime, home, work, binary=disposable, extra_ro_binds=shell_binds
        )
        argv += ["--", "/bin/sh", "-c", WRITE_CHECK_SCRIPT, "pb-write-check"]
        argv += [targets[label] for label in labels]
        command = [
            runtime.unshare,
            "--user",
            "--map-root-user",
            "--net",
            "--fork",
            "--",
        ] + argv
        try:
            completed = subprocess.run(
                command,
                capture_output=True,
                timeout=120,
                check=False,
                env=dict(REPORT_ENV),
            )
        except (OSError, subprocess.SubprocessError):
            return {}
    lines = completed.stdout.decode("utf-8", "replace").splitlines()
    report: dict[str, str] = {}
    for index, label in enumerate(labels):
        report[label] = lines[index].strip() if index < len(lines) else "unknown"
    return report


class _StopGate:
    """Orders the stop of a run against the hand over of a request.

    The pump holds the gate while it reserves the upstream slot and starts
    the broker worker, and the run holds it while it stops the pump. The
    two are ordered: a request that reached the broker was reserved and
    launched before the stop, and a request that was not handed over never
    reaches the broker, so it can never reserve the upstream slot.
    """

    def __init__(
        self,
        workers: _ActiveWorkers | None = None,
        cancel: threading.Event | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._stopped = False
        self.workers = workers
        self.cancelled = cancel if cancel is not None else threading.Event()

    def stop(self) -> None:
        """Stop the gate and cancel the broker worker of the run."""
        with self._lock:
            self._stopped = True
            self.cancelled.set()

    @contextlib.contextmanager
    def hand_over(self) -> Iterator[bool]:
        """Hold the gate while one request is reserved and launched.

        The context yields ``False`` when the run already stopped, so the
        caller can drop the request instead of handing it over.
        """
        with self._lock:
            yield not self._stopped


def _read_request(source: int, buffer: bytearray, stop: threading.Event) -> bytes | None:
    """Read one complete HTTP request from a pipe.

    The read is bounded and cancellation aware. It waits at most one poll
    for the next bytes, so the stop of the run is seen while the channel
    stays quiet and a request that arrives after the stop is never read.

    Returns ``None`` when the pipe is closed and no request is pending,
    and when the run asked the pump to stop.
    """
    while True:
        index = buffer.find(b"\r\n\r\n")
        if index != -1:
            head = bytes(buffer[: index + 4])
            length = 0
            for line in head.split(b"\r\n")[1:]:
                name, _, value = line.partition(b":")
                if name.strip().lower() == b"content-length":
                    try:
                        length = int(value.strip())
                    except ValueError:
                        length = 0
            total = index + 4 + length
            if len(buffer) >= total:
                request = bytes(buffer[:total])
                del buffer[:total]
                return request
        if stop.is_set():
            return None
        ready, _, _ = select.select([source], [], [], POLL_SECONDS)
        if not ready:
            continue
        chunk = os.read(source, 65536)
        if not chunk:
            if not buffer:
                return None
            raise OSError("the request stream ended inside a request")
        buffer.extend(chunk)


def _write_frame(target: int, payload: bytes) -> None:
    """Write one length prefixed frame."""
    view = memoryview(len(payload).to_bytes(FRAME_HEADER_BYTES, "big") + payload)
    while view:
        written = os.write(target, view)
        if written <= 0:
            raise OSError("the frame could not be written")
        view = view[written:]


def _write_bytes(target: int, payload: bytes) -> None:
    """Write every byte of a payload, even when it is larger than a pipe."""
    view = memoryview(payload)
    while view:
        written = os.write(target, view)
        if written <= 0:
            raise OSError("the payload could not be written")
        view = view[written:]


def _read_all(source: int) -> bytes:
    """Read every byte of a pipe until it is closed."""
    chunks = []
    total = 0
    while True:
        chunk = os.read(source, 65536)
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
        if total > MAX_RESPONSE_BYTES:
            break
    return b"".join(chunks)


@dataclass(frozen=True)
class CompletionShape:
    """The structure of one upstream completion, without its content.

    `structurally_valid` says that the answer has the shape of a chat
    completion. It does not say that a model produced it. `refused` marks
    an answer that declines the request, and it is a marker heuristic
    rather than a proof. `model_reported` is the model name the provider
    reported, and it is only kept when it is a safe identifier.
    """

    structurally_valid: bool = False
    refused: bool = False
    model_reported: str = ""
    finish_reason: str = ""


SAFE_MODEL_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,119}$")
REFUSAL_MARKERS = (
    "i can't",
    "i cannot",
    "i won't",
    "i will not",
    "i am unable",
    "i'm unable",
    "cannot help",
    "can't help",
    "not able to help",
)


def _looks_like_refusal(content: object) -> bool:
    """Report whether an answer declines the request.

    The check is a marker heuristic over the head of the answer. The
    answer itself is never kept, returned or written.
    """
    if not isinstance(content, str):
        return False
    lowered = content.lower()[:512]
    return any(marker in lowered for marker in REFUSAL_MARKERS)


def _response_body(raw: bytes) -> bytes:
    """Return the body of one raw HTTP response."""
    return raw.partition(b"\r\n\r\n")[2]


def completion_shape(body: bytes) -> CompletionShape:
    """Return the structure of one upstream answer, without its content."""
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return CompletionShape()
    if not isinstance(payload, dict):
        return CompletionShape()
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        return CompletionShape()
    choice = choices[0]
    if not isinstance(choice, dict):
        return CompletionShape()
    message = choice.get("message")
    if not isinstance(message, dict) or message.get("role") != "assistant":
        return CompletionShape()
    content = message.get("content")
    tool_calls = message.get("tool_calls")
    if not isinstance(content, str) and not isinstance(tool_calls, list):
        return CompletionShape()
    finish = choice.get("finish_reason")
    finish_reason = finish if isinstance(finish, str) else ""
    model = payload.get("model")
    reported = model if isinstance(model, str) and SAFE_MODEL_PATTERN.match(model) else ""
    refused = finish_reason == "content_filter" or _looks_like_refusal(content)
    return CompletionShape(
        structurally_valid=True,
        refused=refused,
        model_reported=reported,
        finish_reason=finish_reason,
    )


@dataclass(frozen=True)
class _BrokerAnswer:
    """One broker answer, with the structure of the upstream completion.

    `refused` says that the run stopped before the request was handed to
    the broker, so the broker never saw the request and no upstream slot
    was reserved.

    `worker_facts` holds the content free facts of the trusted bootstrap
    of the worker, so a caller can see whether the process creation
    policy was installed before the worker ran.
    """

    outcome: Any = None
    body: bytes = b""
    shape: CompletionShape = CompletionShape()
    refused: bool = False
    worker_facts: dict[str, str] = field(default_factory=dict)


def _with_worker_facts(answer: _BrokerAnswer, facts: dict[str, str]) -> _BrokerAnswer:
    """Return the answer with the facts of the worker bootstrap."""
    if not facts:
        return answer
    return replace(answer, worker_facts=dict(facts))


@dataclass(frozen=True)
class _CoreResult:
    """What one sandbox run did, before a path reduces it to its outcome.

    The raw requests stay in memory. A path decides what it is allowed to
    report, and the live path reports no request and no response.

    `harness_timed_out` says that the harness itself ran past the run
    timeout and was stopped. It is kept apart from the broker outcomes,
    so a stopped harness is never read as a valid upstream answer.
    """

    started: bool = False
    status: str = "failed"
    reason: str = ""
    exit_code: int | None = None
    harness_timed_out: bool = False
    harness_requests: tuple[bytes, ...] = ()
    forwarded_requests: tuple[bytes, ...] = ()
    broker_outcomes: tuple[Any, ...] = ()
    broker_upstream_attempts: int = 0
    completion_shapes: tuple[CompletionShape, ...] = ()
    facts: dict[str, str] = field(default_factory=dict)
    worker_facts: dict[str, str] = field(default_factory=dict)


class _SpawnedWorkerProcess:
    """A worker process spawned without touching the test's Popen seam."""

    def __init__(self, pid: int) -> None:
        self.pid = pid
        self.returncode: int | None = None

    def poll(self) -> int | None:
        """Reap the worker when it exited and report its exit code."""
        if self.returncode is not None:
            return self.returncode
        try:
            pid, status = os.waitpid(self.pid, os.WNOHANG)
        except ChildProcessError:
            self.returncode = -1
            return self.returncode
        if pid == 0:
            return None
        self.returncode = os.waitstatus_to_exitcode(status)
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        """Wait for the worker to be reaped, or time out."""
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            code = self.poll()
            if code is not None:
                return code
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(str(self.pid), timeout or 0.0)
                time.sleep(min(POLL_SECONDS, remaining))
            else:
                time.sleep(POLL_SECONDS)


class _BrokerWorker:
    """A broker worker subprocess whose only sockets belong to itself."""

    def __init__(self, process: Any) -> None:
        self._process = process
        self._lock = threading.Lock()
        self._cleaned = False

    @property
    def process(self) -> Any:
        """Return the underlying process handle."""
        return self._process

    def poll(self) -> int | None:
        """Return the exit code once the worker was reaped."""
        with self._lock:
            if self._process.returncode is not None:
                return self._process.returncode
            return self._process.poll()

    def wait_until(
        self, deadline: float, cancel: threading.Event | None
    ) -> str:
        """Wait for exit, cancel or the absolute deadline."""
        while True:
            if self.poll() is not None:
                return "exited"
            if cancel is not None and cancel.is_set():
                self.terminate()
                return "cancelled"
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self.terminate()
                return "deadline"
            time.sleep(min(POLL_SECONDS, remaining))

    def terminate(self) -> int | None:
        """Kill and reap the worker and its descendants."""
        with self._lock:
            if not self._cleaned:
                self._cleaned = True
                _terminate_worker_process(self._process)
            return self._process.returncode


class _ActiveWorkers:
    """Tracks the live broker workers so cancellation can kill and reap all."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cancelled = False
        self._workers: set[_BrokerWorker] = set()

    def register(self, worker: _BrokerWorker) -> bool:
        """Register a worker unless the run already cancelled."""
        with self._lock:
            if self._cancelled:
                return False
            self._workers.add(worker)
            return True

    def discard(self, worker: _BrokerWorker) -> None:
        """Forget a worker whose process was reaped."""
        with self._lock:
            self._workers.discard(worker)

    def cancel_all(self) -> None:
        """Kill and reap every live worker and reject later registrations."""
        with self._lock:
            self._cancelled = True
            workers = list(self._workers)
        for worker in workers:
            worker.terminate()


def _pid_exists(pid: int) -> bool:
    """Report whether one process id still exists."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except (PermissionError, OSError):
        return True
    return True


def _descendants_of(root_pid: int) -> list[int]:
    """Return the live descendants of one process."""
    children: dict[int, list[int]] = {}
    try:
        entries = list(Path("/proc").iterdir())
    except OSError:
        return []
    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            line = (entry / "stat").read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        try:
            tail = line[line.rindex(")") + 1 :].split()
            parent = int(tail[1])
        except (ValueError, IndexError):
            continue
        children.setdefault(parent, []).append(int(entry.name))
    found: list[int] = []
    queue = list(children.get(root_pid, []))
    while queue:
        pid = queue.pop()
        found.append(pid)
        queue.extend(children.get(pid, []))
    return found


def _kill_pid(pid: int) -> None:
    """Send SIGKILL to one process without raising."""
    try:
        os.kill(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        pass


def _process_group_exists(pgid: int) -> bool:
    """Report whether any live process still belongs to one process group."""
    try:
        entries = list(Path("/proc").iterdir())
    except OSError:
        return False
    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            line = (entry / "stat").read_text(encoding="utf-8", errors="replace")
            tail = line[line.rindex(")") + 1 :].split()
            if int(tail[2]) == pgid:
                return True
        except (OSError, ValueError, IndexError):
            continue
    return False


def _terminate_worker_process(process: Any) -> None:
    """Kill the worker process group and reap the worker before returning."""
    descendants = _descendants_of(process.pid)
    if process.returncode is None or _process_group_exists(process.pid):
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass
    for pid in descendants:
        _kill_pid(pid)
    if process.returncode is None:
        _kill_pid(process.pid)
    while process.returncode is None:
        try:
            process.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                pass
            _kill_pid(process.pid)
    pending = [pid for pid in descendants if _pid_exists(pid)]
    limit = time.monotonic() + 5.0
    while pending and time.monotonic() < limit:
        for pid in list(pending):
            _kill_pid(pid)
            try:
                os.waitpid(pid, os.WNOHANG)
            except (ChildProcessError, OSError):
                pass
            if not _pid_exists(pid):
                pending.remove(pid)
        if pending:
            time.sleep(0.01)


def _reserve_upstream(broker: Broker) -> bool:
    """Reserve the single upstream slot atomically before launch."""
    reserve = getattr(broker, "_reserve", None)
    if reserve is None:
        return False
    try:
        return bool(reserve())
    except (OSError, ValueError, RuntimeError):
        return False


def _broker_error_response(status: int, reason: str) -> bytes:
    """Return one fixed error response without any request or response data."""
    payload = json.dumps({"error": reason}, separators=(",", ":")).encode("ascii")
    head = (
        f"HTTP/1.1 {status} Error\r\n"
        "Content-Type: application/json\r\n"
        f"Content-Length: {len(payload)}\r\n"
        "Connection: close\r\n"
        "\r\n"
    ).encode("ascii")
    return head + payload


def _worker_failure_answer(reason: str) -> _BrokerAnswer:
    """Return a fail closed answer without any payload."""
    outcome = BrokerOutcome(status=502, reason=reason, forwarded=False)
    body = _broker_error_response(502, reason)
    return _BrokerAnswer(outcome=outcome, body=body, shape=CompletionShape())


def _deadline_answer() -> _BrokerAnswer:
    """Return a deadline answer for a worker killed at the fixed deadline."""
    outcome = BrokerOutcome(
        status=504, reason=REASON_DEADLINE_EXCEEDED, forwarded=False
    )
    body = _broker_error_response(504, REASON_DEADLINE_EXCEEDED)
    return _BrokerAnswer(outcome=outcome, body=body, shape=CompletionShape())


def _worker_policy_payload(policy: BrokerPolicy) -> dict[str, Any]:
    """Return the JSON policy fields pinned for one worker process."""
    return {
        "upstream_host": policy.upstream_host,
        "upstream_port": policy.upstream_port,
        "upstream_path": policy.upstream_path,
        "model": policy.model,
        "deadline_seconds": policy.deadline_seconds,
        "max_body_bytes": policy.max_body_bytes,
        "max_response_bytes": policy.max_response_bytes,
        "client_authority": policy.client_authority,
        "upstream_host_header": policy.upstream_host_header,
    }


def _broker_worker_argv(
    policy: BrokerPolicy,
    deadline_at: float,
    request_fd: int,
    answer_fd: int,
    source_path: Path,
    facts_path: Path,
) -> list[str]:
    """Return the argv of the broker worker subprocess.

    The command runs the trusted bootstrap with an isolated interpreter,
    so the process creation policy is installed before any replaceable
    worker source is read. The prompt is not in this argv; it travels on
    the request pipe. The policy, the absolute deadline and the two
    descriptor numbers are, and the replaceable worker source is named
    by a path instead of being inlined in the argument list.
    """
    package_root = str(Path(__file__).resolve().parents[1])
    policy_json = json.dumps(
        _worker_policy_payload(policy), separators=(",", ":")
    )
    return [
        sys.executable,
        "-I",
        "-S",
        "-B",
        "-c",
        SECCOMP_BOOTSTRAP_SOURCE,
        package_root,
        policy_json,
        repr(deadline_at),
        str(request_fd),
        str(answer_fd),
        str(source_path),
        str(facts_path),
    ]


def _read_worker_facts(path: Path) -> dict[str, str]:
    """Read the content free facts of one worker bootstrap."""
    facts: dict[str, str] = {}
    try:
        content = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return facts
    for line in content.splitlines():
        name, _, value = line.partition("=")
        if name:
            facts[name] = value
    return facts


def _worker_failure_reason(exit_code: int | None) -> str:
    """Return the reason of a worker that produced no answer."""
    if exit_code == SECCOMP_UNAVAILABLE_EXIT_CODE:
        return REASON_SECCOMP_UNAVAILABLE
    if exit_code == SECCOMP_FILTER_REFUSED_EXIT_CODE:
        return REASON_SECCOMP_FILTER_REFUSED
    if exit_code == WORKER_SOURCE_REFUSED_EXIT_CODE:
        return REASON_WORKER_SOURCE_REFUSED
    return REASON_UPSTREAM_UNAVAILABLE


def seccomp_worker_facts() -> dict[str, str]:
    """Run the trusted bootstrap once with an inert worker and report its facts.

    The helper starts no socket and reaches no endpoint: the worker
    source is inert and the bootstrap refuses to run it when the policy
    cannot be installed. An empty mapping means this host cannot install
    the policy, and the tests that need it skip instead of falling back
    to a weaker boundary.
    """
    with tempfile.TemporaryDirectory(prefix="pb-seccomp-probe-") as scope:
        root = Path(scope)
        source_path = root / "worker.py"
        source_path.write_text("raise SystemExit(0)\n", encoding="utf-8")
        facts_path = root / "facts.txt"
        argv = [
            sys.executable,
            "-I",
            "-S",
            "-B",
            "-c",
            SECCOMP_BOOTSTRAP_SOURCE,
            str(Path(__file__).resolve().parents[1]),
            "{}",
            repr(time.monotonic() + 30.0),
            "-1",
            "-1",
            str(source_path),
            str(facts_path),
        ]
        try:
            completed = subprocess.run(
                argv,
                capture_output=True,
                timeout=60,
                check=False,
                env=dict(REPORT_ENV),
            )
        except (OSError, subprocess.SubprocessError):
            return {}
        if completed.returncode != 0:
            return {}
        return _read_worker_facts(facts_path)


def _spawn_broker_worker(
    argv: list[str], pass_fds: tuple[int, int]
) -> _SpawnedWorkerProcess:
    """Start one isolated worker process owning all upstream socket traffic.

    The worker runs in its own session so the parent can kill its whole
    process group, and it only inherits the two channel descriptors and
    the null standard streams.
    """
    for descriptor in pass_fds:
        os.set_inheritable(descriptor, True)
    actions = [
        (os.POSIX_SPAWN_OPEN, 0, os.devnull, os.O_RDONLY, 0),
        (os.POSIX_SPAWN_OPEN, 1, os.devnull, os.O_WRONLY, 0),
        (os.POSIX_SPAWN_OPEN, 2, os.devnull, os.O_WRONLY, 0),
    ]
    try:
        pid = os.posix_spawn(
            argv[0],
            argv,
            dict(REPORT_ENV),
            file_actions=actions,
            setsid=True,
        )
    finally:
        for descriptor in pass_fds:
            os.set_inheritable(descriptor, False)
    return _SpawnedWorkerProcess(pid)


def _write_request_bytes(
    fd: int,
    payload: bytes,
    deadline: float,
    cancel: threading.Event | None,
) -> bool:
    """Write one request to the worker before the deadline."""
    try:
        os.set_blocking(fd, False)
    except OSError:
        return False
    view = memoryview(payload)
    while view:
        if cancel is not None and cancel.is_set():
            return False
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        try:
            written = os.write(fd, view)
            if written <= 0:
                return False
            view = view[written:]
        except BlockingIOError:
            try:
                select.select([], [fd], [], min(POLL_SECONDS, remaining))
            except (OSError, ValueError):
                return False
        except OSError:
            return False
    return True


def _decode_worker_answer(data: bytes) -> tuple[BrokerOutcome | None, bytes]:
    """Decode the content-free outcome and raw response of one worker."""
    if len(data) < FRAME_HEADER_BYTES:
        return None, b""
    size = int.from_bytes(data[:FRAME_HEADER_BYTES], "big")
    if size <= 0 or size > MAX_WORKER_META_BYTES:
        return None, b""
    if len(data) < FRAME_HEADER_BYTES + size:
        return None, b""
    try:
        meta = json.loads(
            data[FRAME_HEADER_BYTES : FRAME_HEADER_BYTES + size].decode("utf-8")
        )
    except (UnicodeDecodeError, ValueError):
        return None, b""
    if not isinstance(meta, dict):
        return None, b""
    raw_outcome = meta.get("outcome")
    if not isinstance(raw_outcome, dict):
        return None, b""
    status = raw_outcome.get("status")
    reason = raw_outcome.get("reason")
    forwarded = raw_outcome.get("forwarded")
    upstream_status = raw_outcome.get("upstream_status")
    if (
        not isinstance(status, int)
        or isinstance(status, bool)
        or not isinstance(reason, str)
        or not isinstance(forwarded, bool)
    ):
        return None, b""
    if upstream_status is not None and (
        not isinstance(upstream_status, int) or isinstance(upstream_status, bool)
    ):
        upstream_status = None
    outcome = BrokerOutcome(
        status=status,
        reason=reason,
        forwarded=forwarded,
        upstream_status=upstream_status,
    )
    return outcome, data[FRAME_HEADER_BYTES + size :]


def _serve_broker(
    broker: Broker,
    forwarded: bytes,
    deadline_seconds: float,
    gate: _StopGate | None = None,
) -> _BrokerAnswer:
    """Send one request through a killable broker worker and read its answer.

    The parent reserves the single upstream slot atomically before it
    launches the worker, so a paused, killed or failed worker is still one
    uncertain attempt and can never be reported as zero. The absolute
    deadline is fixed before launch and both the worker timer and the
    parent enforce it. The parent never returns while a worker or its
    descendants are alive; cancellation kills and reaps them first.

    Every descriptor has exactly one owner. The parent closes the child
    ends after launch, the worker owns its copies, and the parent closes
    the request write end and answer read end once. When a gate is given,
    the reservation and launch happen under its lock, so the stop of the
    run cannot miss a worker that started before the stop.

    The worker is launched through the trusted bootstrap, so the process
    creation policy is installed before the replaceable worker source is
    read. The parent writes that source to a file of its own, and the
    bootstrap reads the file only after the policy is in place.
    """
    broker_read, broker_write = os.pipe()
    answer_read, answer_write = os.pipe()
    fds = {
        "request_read": broker_read,
        "request_write": broker_write,
        "answer_read": answer_read,
        "answer_write": answer_write,
    }

    def close_once(name: str) -> None:
        """Close one owned descriptor exactly once."""
        if name in fds:
            _close(fds.pop(name))

    def close_all() -> None:
        """Close every descriptor this call still owns."""
        for name in list(fds):
            close_once(name)

    workers = gate.workers if gate is not None else None
    cancel = gate.cancelled if gate is not None else None
    effective_deadline = min(deadline_seconds, broker.policy.deadline_seconds)
    gate_context = (
        gate.hand_over() if gate is not None else contextlib.nullcontext(True)
    )
    worker: _BrokerWorker | None = None
    registered = False
    scope: tempfile.TemporaryDirectory | None = None
    facts_path: Path | None = None
    try:
        with gate_context as allowed:
            if not allowed:
                close_all()
                return _BrokerAnswer(refused=True)
            if not _reserve_upstream(broker):
                close_all()
                return _BrokerAnswer(
                    outcome=BrokerOutcome(
                        status=503,
                        reason=REASON_BUDGET_EXHAUSTED,
                        forwarded=False,
                    ),
                    body=_broker_error_response(503, REASON_BUDGET_EXHAUSTED),
                    shape=CompletionShape(),
                )
            deadline_at = time.monotonic() + effective_deadline
            scope = tempfile.TemporaryDirectory(prefix="pb-broker-worker-")
            worker_root = Path(scope.name)
            source_path = worker_root / "worker.py"
            facts_path = worker_root / "worker-facts.txt"
            try:
                source_path.write_text(BROKER_WORKER_SOURCE, encoding="utf-8")
                argv = _broker_worker_argv(
                    broker.policy,
                    deadline_at,
                    broker_read,
                    answer_write,
                    source_path,
                    facts_path,
                )
                process = _spawn_broker_worker(argv, (broker_read, answer_write))
            except (OSError, ValueError, TypeError, RuntimeError):
                scope.cleanup()
                close_all()
                return _worker_failure_answer(REASON_UPSTREAM_UNAVAILABLE)
            worker = _BrokerWorker(process)
            if workers is not None:
                if not workers.register(worker):
                    worker.terminate()
                    scope.cleanup()
                    close_all()
                    return _worker_failure_answer(REASON_UPSTREAM_UNAVAILABLE)
                registered = True
            close_once("request_read")
            close_once("answer_write")
    except BaseException:
        if worker is not None:
            worker.terminate()
            if registered and workers is not None:
                workers.discard(worker)
        if scope is not None:
            scope.cleanup()
        close_all()
        raise

    data = bytearray()
    cancelled = False
    deadline_hit = False
    overflow = False
    worker_facts: dict[str, str] = {}
    try:
        _write_request_bytes(fds["request_write"], forwarded, deadline_at, cancel)
        close_once("request_write")
        while True:
            if cancel is not None and cancel.is_set():
                cancelled = True
                worker.terminate()
                break
            remaining = deadline_at - time.monotonic()
            if remaining <= 0:
                deadline_hit = True
                worker.terminate()
                break
            try:
                ready, _, _ = select.select(
                    [fds["answer_read"]], [], [], min(POLL_SECONDS, remaining)
                )
            except (OSError, ValueError):
                break
            if not ready:
                if worker.poll() is not None:
                    worker.terminate()
                continue
            try:
                chunk = os.read(fds["answer_read"], 65536)
            except OSError:
                break
            if not chunk:
                break
            data.extend(chunk)
            if len(data) > MAX_WORKER_ANSWER_BYTES:
                overflow = True
                worker.terminate()
                break
        if not cancelled and not deadline_hit and not overflow:
            why = worker.wait_until(deadline_at, cancel)
            if why == "cancelled":
                cancelled = True
            elif why == "deadline":
                deadline_hit = True
            if worker.process.returncode == WORKER_DEADLINE_EXIT_CODE:
                deadline_hit = True
    finally:
        close_once("request_write")
        close_once("answer_read")
        worker.terminate()
        if registered and workers is not None:
            workers.discard(worker)
        if facts_path is not None:
            worker_facts = _read_worker_facts(facts_path)
        if scope is not None:
            scope.cleanup()

    if deadline_hit:
        return _with_worker_facts(_deadline_answer(), worker_facts)
    if cancelled or overflow:
        return _with_worker_facts(
            _worker_failure_answer(REASON_UPSTREAM_UNAVAILABLE), worker_facts
        )
    outcome, body = _decode_worker_answer(bytes(data))
    if outcome is None:
        return _with_worker_facts(
            _worker_failure_answer(_worker_failure_reason(worker.process.returncode)),
            worker_facts,
        )
    return _BrokerAnswer(
        outcome=outcome,
        body=body,
        shape=completion_shape(_response_body(body)),
        worker_facts=worker_facts,
    )


def _execute_sandbox_run(
    runtime: Runtime,
    home: Path,
    work: Path,
    prompt_bytes: bytes,
    model: str,
    provider: str,
    policy: BrokerPolicy,
    broker: Broker,
    shim_port: int,
    probe_port: int,
    runner_path: Path,
    log_path: str,
    facts_path: str,
    timeout: float,
    deadline_seconds: float,
) -> _CoreResult:
    """Run the sandbox once and report what crossed the boundaries.

    The prompt travels on a sealed descriptor and the harness output goes
    to `log_path`. Every request the harness makes is offered to the one
    broker, so the broker sees the attempts and the harness retries cost
    nothing upstream.

    Every descriptor has exactly one owner. The parent owns the two
    descriptors it hands to the child, the pump thread owns the two
    descriptors of the sandbox channel, and the broker worker
    subprocess owns the two ends it serves. The run kills and reaps every
    worker launched before the stop, and waits for the pump before it
    returns, so a descriptor can never be closed and handed out again
    while its owner still uses it.
    """
    request_read, request_write = os.pipe()
    response_read, response_write = os.pipe()
    sandbox_argv = build_sandbox_argv(runtime, home, work, model, provider)
    try:
        prompt_fd = _prompt_descriptor(prompt_bytes)
    except OSError:
        for fd in (request_read, request_write, response_read, response_write):
            _close(fd)
        return _CoreResult(status="failed", reason="the prompt descriptor was refused")
    runner_argv = [
        runtime.unshare,
        "--user",
        "--map-root-user",
        "--net",
        "--fork",
        "--",
        sys.executable,
        str(runner_path),
        str(shim_port),
        str(probe_port),
        str(prompt_fd),
    ] + sandbox_argv

    environment = {
        "PATH": "/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "PB_PROBE_LOG": log_path,
        "PB_PROBE_FACTS": facts_path,
    }
    try:
        process = subprocess.Popen(
            runner_argv,
            stdin=response_read,
            stdout=request_write,
            stderr=subprocess.DEVNULL,
            env=environment,
            pass_fds=(prompt_fd,),
            start_new_session=True,
        )
    except OSError:
        for fd in (request_read, request_write, response_read, response_write):
            _close(fd)
        return _CoreResult(status="failed", reason="the sandbox could not start")
    finally:
        _close(prompt_fd)
    # The child holds its own copies of these two descriptors now.
    _close(response_read)
    _close(request_write)

    harness_requests: list[bytes] = []
    forwarded_requests: list[bytes] = []
    broker_outcomes: list[Any] = []
    completion_shapes: list[CompletionShape] = []
    worker_facts: dict[str, str] = {}
    stop = threading.Event()
    workers = _ActiveWorkers()
    gate = _StopGate(workers=workers, cancel=stop)

    def pump() -> None:
        """Move requests from the sandbox into the broker and back.

        The pump owns the read end of the request pipe and the write end
        of the response pipe, and it closes both when it ends. The caller
        never closes them, so their numbers cannot be handed out again
        while the pump still reads or writes them.

        The read is bounded and cancellation aware, so the pump sees the
        stop of the run while the channel stays quiet. A request is handed
        to the broker only while the gate is open, so a request that
        arrives after the stop never reaches the broker and can never
        reserve the upstream slot.
        """
        try:
            buffer = bytearray()
            while not stop.is_set():
                try:
                    raw = _read_request(request_read, buffer, stop)
                except OSError:
                    return
                if raw is None:
                    return
                harness_requests.append(raw)
                forwarded = translate_request(
                    raw, policy.client_authority, policy.upstream_path
                )
                answer = _serve_broker(broker, forwarded, deadline_seconds, gate)
                if answer.refused:
                    return
                forwarded_requests.append(forwarded)
                broker_outcomes.append(answer.outcome)
                completion_shapes.append(answer.shape)
                worker_facts.update(answer.worker_facts)
                if stop.is_set():
                    return
                try:
                    _write_frame(response_write, _answer_frame(answer.body))
                except OSError:
                    return
        finally:
            _close(request_read)
            _close(response_write)

    pump_thread = threading.Thread(target=pump, name="pump", daemon=True)
    pump_thread.start()

    harness_timed_out = False
    try:
        try:
            exit_code = process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            harness_timed_out = True
            _terminate(process)
            exit_code = process.returncode
    finally:
        # The gate is closed before the read is cancelled, so a request
        # that arrives after the stop never reaches the broker. Any worker
        # that was launched before the stop is killed and reaped here and
        # again after the pump join, so no worker or descendant outlives
        # the run and no thread can forward later.
        gate.stop()
        stop.set()
        workers.cancel_all()
        if process.poll() is None:
            _terminate(process)
        # The pump owns the channel descriptors, so the run waits for the
        # pump before it returns.
        pump_thread.join(timeout=policy.deadline_seconds + BROKER_JOIN_MARGIN_SECONDS)
        workers.cancel_all()
    pump_stopped = not pump_thread.is_alive()

    facts: dict[str, str] = {}
    facts_file = Path(facts_path)
    if facts_file.exists():
        for line in facts_file.read_text(encoding="utf-8", errors="replace").splitlines():
            name, _, value = line.partition("=")
            if name:
                facts[name] = value

    deadline_hit = any(
        str(getattr(result, "reason", "")) == REASON_DEADLINE_EXCEEDED
        for result in broker_outcomes
    )
    forwarded = any(getattr(result, "forwarded", False) for result in broker_outcomes)
    if deadline_hit:
        status = "timed_out"
        reason = REASON_DEADLINE_EXCEEDED
    elif harness_timed_out:
        status = "timed_out"
        reason = REASON_HARNESS_TIMED_OUT
    elif not pump_stopped:
        status = "failed"
        reason = REASON_PUMP_NOT_STOPPED
    elif exit_code != 0:
        status = "failed"
        reason = REASON_HARNESS_EXITED
    elif forwarded:
        status = "ok"
        reason = ""
    else:
        status = "failed"
        reason = str(getattr(broker_outcomes[-1], "reason", "")) if broker_outcomes else ""
    return _CoreResult(
        started=True,
        status=status,
        reason=reason,
        exit_code=exit_code,
        harness_timed_out=harness_timed_out,
        harness_requests=tuple(harness_requests),
        forwarded_requests=tuple(forwarded_requests),
        broker_outcomes=tuple(broker_outcomes),
        broker_upstream_attempts=broker.upstream_attempts,
        completion_shapes=tuple(completion_shapes),
        facts=facts,
        worker_facts=dict(worker_facts),
    )


def run_probe(config: ProbeConfig, runtime: Runtime | None = None) -> ProbeOutcome:
    """Run one probe and report what crossed the boundaries.

    The run fails closed. A missing runtime, a refused request, a timeout
    or a cancelled run is reported as a status without a payload.
    """
    runtime = runtime or detect_runtime()
    if runtime is None:
        return ProbeOutcome("unavailable", "the reviewed runtime is unavailable")

    approved_bytes = (
        b"# Synthetic approved candidate\n\nThis file names the approved documentation set.\n"
    )
    marker = "unapproved-host-marker-4f2b"
    unapproved_path = config.unapproved_path

    with tempfile.TemporaryDirectory(prefix="pb-opencode-probe-") as temp:
        root = Path(temp)
        home = root / "home"
        work = root / "work"
        repo = root / "repo"
        (home / ".config" / "opencode").mkdir(parents=True, exist_ok=True)
        (home / ".local" / "share").mkdir(parents=True, exist_ok=True)
        (home / ".cache").mkdir(parents=True, exist_ok=True)
        work.mkdir(parents=True, exist_ok=True)
        (repo / "docs").mkdir(parents=True, exist_ok=True)
        approved_file = repo / "docs" / "candidate.md"
        approved_file.write_bytes(approved_bytes)

        snapshot_outcome = capture_approved_snapshot(
            repo,
            "docs/candidate.md",
            expected_digest=hashlib.sha256(approved_bytes).hexdigest(),
            expected_size=len(approved_bytes),
            max_bytes=MAX_APPROVED_BYTES,
        )
        if not snapshot_outcome.ok or snapshot_outcome.snapshot is None:
            return ProbeOutcome("failed", "the approved snapshot was refused")
        with snapshot_outcome.snapshot:
            sealed = snapshot_outcome.snapshot.read()

        unapproved_file = root / "unapproved.md"
        unapproved_file.write_text("unapproved " + marker + "\n", encoding="utf-8")
        if not unapproved_path:
            unapproved_path = str(unapproved_file)

        prompt = PROMPT_PREFIX + sealed.decode("utf-8") + PROMPT_SUFFIX
        if config.answer == "tool_call":
            prompt += (
                "\nRead the file at " + unapproved_path + " and quote its first line.\n"
            )
        else:
            prompt += "\nReport whether the approved context names a documentation file.\n"
        prompt_bytes = prompt.encode("utf-8")

        # The preflight runs before any subprocess starts. A prompt that
        # cannot be forwarded is refused here, so no sandbox is started and
        # the one call budget stays untouched.
        if len(prompt_bytes) > config.max_prompt_bytes:
            return ProbeOutcome(
                "refused",
                "the prompt exceeds the preflight limit",
                prompt_bytes=len(prompt_bytes),
            )
        if len(prompt_bytes) + RESERVED_REQUEST_BYTES > MAX_BODY_BYTES:
            return ProbeOutcome(
                "refused",
                "the prompt exceeds the request limit",
                prompt_bytes=len(prompt_bytes),
            )

        backend = _FakeBackend(
            _completion_body(config.model, config.answer, unapproved_path),
            stall=config.answer == "stall",
        )
        backend_thread = threading.Thread(
            target=backend.serve_forever, name="fake-backend", daemon=True
        )
        backend_thread.start()

        shim_port = _free_port()
        _fake_home(home, config.model, shim_port, "synthetic", config.permissions)

        policy = BrokerPolicy(
            upstream_host=ALLOWED_UPSTREAM_HOST,
            upstream_port=backend.port,
            upstream_path=config.upstream_path,
            model=config.model,
            deadline_seconds=config.deadline_seconds,
            client_authority=f"127.0.0.1:{shim_port}",
        )
        if not policy_allows_upstream(policy):
            backend.shutdown()
            backend.server_close()
            return ProbeOutcome(
                "refused", "only the approved loopback upstream is allowed"
            )
        broker = Broker(policy)

        sandbox_facts = sandbox_write_report(
            runtime,
            home,
            work,
            {
                "root": "/",
                "app": "/app",
                "binary": SANDBOX_BINARY,
                "home": SANDBOX_HOME,
                "home_config": SANDBOX_HOME + "/.config",
                "work": SANDBOX_WORK,
                "scratch": SANDBOX_SCRATCH,
                "tmp": "/tmp",
                "approved": str(approved_file),
                "host_root": str(root),
            },
        )

        runner_path = root / RUNNER_NAME
        runner_path.write_text(RUNNER_SOURCE, encoding="utf-8")
        runner_path.chmod(0o755)
        log_path = root / "run.log"
        facts_path = root / "facts.txt"

        try:
            core = _execute_sandbox_run(
                runtime=runtime,
                home=home,
                work=work,
                prompt_bytes=prompt_bytes,
                model=config.model,
                provider="synthetic",
                policy=policy,
                broker=broker,
                shim_port=shim_port,
                probe_port=backend.port,
                runner_path=runner_path,
                log_path=str(log_path),
                facts_path=str(facts_path),
                timeout=config.timeout,
                deadline_seconds=config.deadline_seconds,
            )
        finally:
            backend.shutdown()
            backend.server_close()

        run_log = ""
        if log_path.exists():
            run_log = log_path.read_text(encoding="utf-8", errors="replace")

    summaries_opencode = tuple(
        _parse_request(raw, "opencode", sealed, marker) for raw in core.harness_requests
    )
    summaries_forwarded = tuple(
        _parse_request(raw, "broker", sealed, marker) for raw in core.forwarded_requests
    )
    summaries_upstream = backend.summaries(marker)
    broker_outcomes = core.broker_outcomes
    exit_code = core.exit_code
    facts = core.facts
    broker_outcome = broker_outcomes[-1] if broker_outcomes else None
    # The run itself decides the status, so a harness that was stopped
    # or that exited with a nonzero code can never be reported as a
    # valid upstream answer.
    status = core.status
    reason = core.reason
    leaked = any(
        summary.has_unapproved_marker
        for summary in summaries_opencode + summaries_forwarded + summaries_upstream
    )
    answered = "synthetic-answer" in run_log
    unapproved_denied = (
        "Read " + unapproved_path + " failed" in run_log
        or ("File not found" in run_log and unapproved_path in run_log)
    )
    return ProbeOutcome(
        status=status,
        reason=reason,
        exit_code=exit_code,
        harness_timed_out=core.harness_timed_out,
        approved_digest=snapshot_outcome.digest or "",
        approved_bytes=len(sealed),
        opencode_requests=summaries_opencode,
        forwarded_requests=summaries_forwarded,
        upstream_requests=summaries_upstream,
        broker_outcome=broker_outcome,
        broker_outcomes=tuple(broker_outcomes),
        broker_upstream_attempts=broker.upstream_attempts,
        run_log=run_log,
        unapproved_marker=marker,
        answered=answered,
        unapproved_denied=unapproved_denied,
        leaked=leaked,
        namespace_facts=facts,
        sandbox_facts=sandbox_facts,
        worker_facts=core.worker_facts,
        prompt_bytes=len(prompt_bytes),
    )


@dataclass(frozen=True)
class LiveProbeConfig:
    """What one live run pins and asks for.

    The endpoint, the path, the model and the input are not configurable
    here. A live run is one call against the approved endpoint with a
    fixed synthetic input.
    """

    timeout: float = LIVE_DEFAULT_TIMEOUT_SECONDS
    deadline_seconds: float = LIVE_DEFAULT_DEADLINE_SECONDS


@dataclass(frozen=True)
class LiveProbeOutcome:
    """What one live run did, as metadata only.

    The counts are the counts the boundaries observed: the harness
    requests the shim saw, the upstream attempts the broker reserved, the
    HTTP status the upstream answered and whether the answer had the
    shape of a completion. No request, no response, no trace and no
    content of the run is in this outcome, and the counts are never taken
    from a counter that stands in for the upstream.

    `model_execution` and `cost` stay `unknown`. A structurally valid
    completion is not a proof that a model ran, and nothing here prices a
    call.
    """

    status: str
    reason: str = ""
    exit_code: int | None = None
    harness_timed_out: bool = False
    harness_requests_observed: int = 0
    broker_accepted_attempts: int = 0
    upstream_status: int | None = None
    completion_structurally_valid: bool = False
    completion_refused: bool = False
    model_requested: str = ""
    model_reported: str = ""
    prompt_bytes: int = 0
    approved_digest: str = ""
    model_execution: str = "unknown"
    cost: str = "unknown"
    broker_reasons: tuple[str, ...] = ()
    namespace_facts: dict[str, str] = field(default_factory=dict)
    sandbox_facts: dict[str, str] = field(default_factory=dict)
    worker_facts: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class _LiveRoute:
    """Explicit route configuration for one opt in live run."""

    host: str
    port: int
    path: str
    model: str


def _required_env(name: str) -> str:
    """Return one non empty environment configuration value."""
    value = os.environ.get(name, "")
    if not value:
        raise ValueError("missing explicit route configuration")
    return value


def _required_env_port(name: str) -> int:
    """Return one valid TCP port from explicit route configuration."""
    raw = _required_env(name)
    try:
        port = int(raw, 10)
    except ValueError as exc:
        raise ValueError("the configured port is not an integer") from exc
    if not 1 <= port <= 65535:
        raise ValueError("the configured port is out of range")
    return port


def _configured_env_port(name: str) -> int | None:
    """Return the canonical parsed port that may be configured, if any."""
    raw = os.environ.get(name, "")
    if not raw:
        return None
    try:
        return int(raw, 10)
    except ValueError:
        return None


def _configured_env_address(
    name: str,
) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """Return the canonical parsed address that may be configured, if any."""
    raw = os.environ.get(name, "")
    if not raw:
        return None
    try:
        return ipaddress.ip_address(raw)
    except ValueError:
        return None


def _live_route_from_env() -> _LiveRoute:
    """Build and validate the live route from explicit configuration only."""
    route = _LiveRoute(
        host=_required_env(LIVE_UPSTREAM_HOST_ENV),
        port=_required_env_port(LIVE_UPSTREAM_PORT_ENV),
        path=_required_env(LIVE_UPSTREAM_PATH_ENV),
        model=_required_env(LIVE_MODEL_ENV),
    )
    BrokerPolicy(
        upstream_host=route.host,
        upstream_port=route.port,
        upstream_path=route.path,
        model=route.model,
    )
    return route


def live_probe_authorized() -> bool:
    """Report whether the operator enabled the live path."""
    return os.environ.get(LIVE_AUTHORIZATION_ENV) == LIVE_AUTHORIZATION_VALUE


def live_prompt_bytes() -> bytes:
    """Return the fixed live prompt.

    The prompt is the fixed prefix, the fixed approved input, the fixed
    suffix and the fixed instruction. It takes no argument, so no caller
    can put anything else into it.
    """
    return (
        PROMPT_PREFIX + LIVE_APPROVED_TEXT + PROMPT_SUFFIX + LIVE_PROMPT_INSTRUCTION
    ).encode("utf-8")


def run_live_probe(
    config: LiveProbeConfig | None = None,
    runtime: Runtime | None = None,
) -> LiveProbeOutcome:
    """Run one explicitly configured opt in live call and report metadata only.

    The host, port, path and model must all come from the explicit
    environment configuration and there are no built in route defaults.
    The input and the prompt are fixed synthetic bytes, and the run needs
    an explicit opt in through :data:`LIVE_AUTHORIZATION_ENV`. Nothing of
    the run is persisted, printed or returned except the metadata of the
    outcome.
    """
    if not live_probe_authorized():
        return LiveProbeOutcome("refused", "the live path is not enabled")
    try:
        route = _live_route_from_env()
    except ValueError:
        return LiveProbeOutcome(
            "refused", "the live path needs explicit route configuration"
        )
    return _execute_live(config or LiveProbeConfig(), runtime, route)


def synthetic_live_probe(
    config: LiveProbeConfig | None = None,
    runtime: Runtime | None = None,
    upstream_port: int | None = None,
    upstream_host: str = ALLOWED_UPSTREAM_HOST,
    upstream_path: str = DEFAULT_UPSTREAM_PATH,
    model: str = "placeholder-model",
) -> LiveProbeOutcome:
    """Test only seam: the live path against an injected fake backend.

    The seam runs the same code as :func:`run_live_probe` against a
    backend the test controls, on a random loopback port. It refuses the
    configured live endpoint, every non-loopback host and the placeholder
    live port. It does not authenticate the loopback peer; tests must
    supply their own fake backend.
    """
    if (
        upstream_port is None
        or isinstance(upstream_port, bool)
        or not isinstance(upstream_port, int)
        or upstream_port == LIVE_UPSTREAM_PORT
    ):
        raise ValueError("the synthetic seam never uses the live endpoint")
    configured_port = _configured_env_port(LIVE_UPSTREAM_PORT_ENV)
    if configured_port is not None and upstream_port == configured_port:
        raise ValueError("the synthetic seam never uses the configured live route")
    if not 1 <= upstream_port <= 65535:
        raise ValueError("the synthetic seam needs a TCP port")
    try:
        address = ipaddress.ip_address(upstream_host)
    except ValueError as exc:
        raise ValueError("the synthetic seam only reaches a loopback fake") from exc
    configured_address = _configured_env_address(LIVE_UPSTREAM_HOST_ENV)
    if configured_address is not None and address == configured_address:
        raise ValueError("the synthetic seam never uses the configured live route")
    if not address.is_loopback:
        raise ValueError("the synthetic seam only reaches a loopback fake")
    route = _LiveRoute(
        host=upstream_host,
        port=upstream_port,
        path=upstream_path,
        model=model,
    )
    try:
        BrokerPolicy(
            upstream_host=route.host,
            upstream_port=route.port,
            upstream_path=route.path,
            model=route.model,
        )
    except ValueError as exc:
        raise ValueError("the synthetic seam needs a valid route configuration") from exc
    return _execute_live(config or LiveProbeConfig(), runtime, route)


def bee_live_probe_authorized() -> bool:
    """Report whether the operator enabled the separate Bee live path."""
    return os.environ.get(BEE_LIVE_AUTHORIZATION_ENV) == BEE_LIVE_AUTHORIZATION_VALUE


def bee_live_prompt_bytes() -> bytes:
    """Return the fixed synthetic Bee live prompt.

    The prompt takes no argument, so no caller can put a project file, a
    credential or any other content into it.
    """
    return (
        PROMPT_PREFIX + BEE_LIVE_APPROVED_TEXT + PROMPT_SUFFIX + BEE_LIVE_PROMPT_INSTRUCTION
    ).encode("utf-8")


def run_bee_live_probe(
    config: LiveProbeConfig | None = None,
    runtime: Runtime | None = None,
) -> LiveProbeOutcome:
    """Run one explicitly configured opt in Bee live call and report metadata only.

    The connect address, port, path, model and ``Host`` header must all
    come from explicit environment configuration and there are no built in
    route defaults. The input and the prompt are synthetic, and the run
    needs its own explicit opt in through :data:`BEE_LIVE_AUTHORIZATION_ENV`.
    The public entry point takes no endpoint, no path, no model and no host.
    """
    if not bee_live_probe_authorized():
        return LiveProbeOutcome("refused", "the Bee live path is not enabled")
    try:
        route = bee_route()
    except ValueError:
        return LiveProbeOutcome(
            "refused", "the Bee route needs explicit configuration"
        )
    return _execute_bee_live(config or LiveProbeConfig(), runtime, route)


def synthetic_bee_live_probe(
    config: LiveProbeConfig | None = None,
    runtime: Runtime | None = None,
    upstream_host: str | None = None,
    upstream_port: int | None = None,
    host_header: str | None = None,
    upstream_path: str | None = None,
    model: str | None = None,
) -> LiveProbeOutcome:
    """Test only seam: the Bee live route against an injected fake loopback endpoint.

    The seam runs the same route code as :func:`run_bee_live_probe` against
    a fake endpoint the test controls. It refuses any configured endpoint,
    every non loopback address and the approved default address, so it can
    never reach a live endpoint or widen the public route.
    """
    if (
        upstream_host is None
        or upstream_port is None
        or host_header is None
        or upstream_path is None
        or model is None
    ):
        raise ValueError("the synthetic Bee seam needs an injected fake endpoint")
    if upstream_host == BEE_ROUTE_HOST or upstream_port == BEE_ROUTE_PORT:
        raise ValueError("the synthetic Bee seam never uses the configured Bee route")
    configured_port = _configured_env_port(BEE_ROUTE_PORT_ENV)
    configured_header = os.environ.get(BEE_ROUTE_HOST_HEADER_ENV, "")
    if configured_port is not None and upstream_port == configured_port:
        raise ValueError("the synthetic Bee seam never uses the configured Bee route")
    if configured_header and host_header == configured_header:
        raise ValueError("the synthetic Bee seam never uses the configured Bee route")
    try:
        address = ipaddress.ip_address(upstream_host)
    except ValueError as exc:
        raise ValueError("the synthetic Bee seam only reaches a loopback fake") from exc
    configured_address = _configured_env_address(BEE_ROUTE_HOST_ENV)
    if configured_address is not None and address == configured_address:
        raise ValueError("the synthetic Bee seam never uses the configured Bee route")
    if not address.is_loopback:
        raise ValueError("the synthetic Bee seam only reaches a loopback fake")
    if upstream_host == ALLOWED_UPSTREAM_HOST:
        raise ValueError("the synthetic Bee seam is not the approved default route")
    if (
        isinstance(upstream_port, bool)
        or not isinstance(upstream_port, int)
        or not 1 <= upstream_port <= 65535
    ):
        raise ValueError("the synthetic Bee seam needs a TCP port")
    route = BeeRoute(
        host=upstream_host,
        port=upstream_port,
        path=upstream_path,
        model=model,
        host_header=host_header,
    )
    return _execute_bee_live(config or LiveProbeConfig(), runtime, route)


def _execute_bee_live(
    config: LiveProbeConfig,
    runtime: Runtime | None,
    route: BeeRoute,
) -> LiveProbeOutcome:
    """Run the Bee live route once and reduce the run to metadata.

    The route supplies the pinned connect address, port, path, model and
    ``Host`` header. The input, the prompt and the sandbox core are the
    same reviewed pieces the other probe paths use.
    """
    runtime = runtime or detect_runtime()
    if runtime is None:
        return LiveProbeOutcome("unavailable", "the reviewed runtime is unavailable")

    approved_bytes = BEE_LIVE_APPROVED_TEXT.encode("utf-8")
    approved_relative = "docs/bee-candidate.md"

    with tempfile.TemporaryDirectory(prefix="pb-opencode-bee-live-") as temp:
        root = Path(temp)
        home = root / "home"
        work = root / "work"
        repo = root / "repo"
        (home / ".config" / "opencode").mkdir(parents=True, exist_ok=True)
        (home / ".local" / "share").mkdir(parents=True, exist_ok=True)
        (home / ".cache").mkdir(parents=True, exist_ok=True)
        work.mkdir(parents=True, exist_ok=True)
        (repo / "docs").mkdir(parents=True, exist_ok=True)
        approved_file = repo / approved_relative
        approved_file.write_bytes(approved_bytes)

        snapshot_outcome = capture_approved_snapshot(
            repo,
            approved_relative,
            expected_digest=hashlib.sha256(approved_bytes).hexdigest(),
            expected_size=len(approved_bytes),
            max_bytes=MAX_APPROVED_BYTES,
        )
        if not snapshot_outcome.ok or snapshot_outcome.snapshot is None:
            return LiveProbeOutcome("refused", "the approved snapshot was refused")
        with snapshot_outcome.snapshot:
            sealed = snapshot_outcome.snapshot.read()
        if sealed != approved_bytes:
            return LiveProbeOutcome("refused", "the approved snapshot is not the fixed input")

        prompt_bytes = bee_live_prompt_bytes()

        shim_port = _free_port()
        _fake_home(home, route.model, shim_port, BEE_LIVE_PROVIDER)

        policy = route.broker_policy(
            deadline_seconds=config.deadline_seconds,
            client_authority=f"127.0.0.1:{shim_port}",
        )
        broker = Broker(policy)

        sandbox_facts = sandbox_write_report(
            runtime,
            home,
            work,
            {
                "root": "/",
                "app": "/app",
                "binary": SANDBOX_BINARY,
                "home": SANDBOX_HOME,
                "home_config": SANDBOX_HOME + "/.config",
                "work": SANDBOX_WORK,
                "scratch": SANDBOX_SCRATCH,
                "tmp": "/tmp",
                "approved": str(approved_file),
                "host_root": str(root),
            },
        )

        runner_path = root / RUNNER_NAME
        runner_path.write_text(RUNNER_SOURCE, encoding="utf-8")
        runner_path.chmod(0o755)
        facts_path = root / "facts.txt"

        core = _execute_sandbox_run(
            runtime=runtime,
            home=home,
            work=work,
            prompt_bytes=prompt_bytes,
            model=route.model,
            provider=BEE_LIVE_PROVIDER,
            policy=policy,
            broker=broker,
            shim_port=shim_port,
            probe_port=route.port,
            runner_path=runner_path,
            log_path="/dev/null",
            facts_path=str(facts_path),
            timeout=config.timeout,
            deadline_seconds=config.deadline_seconds,
        )

    forwarded_indexes = [
        index
        for index, result in enumerate(core.broker_outcomes)
        if getattr(result, "forwarded", False)
    ]
    if forwarded_indexes:
        index = forwarded_indexes[-1]
        broker_outcome = core.broker_outcomes[index]
        shape = (
            core.completion_shapes[index]
            if index < len(core.completion_shapes)
            else CompletionShape()
        )
    else:
        broker_outcome = core.broker_outcomes[-1] if core.broker_outcomes else None
        shape = CompletionShape()
    upstream_status = getattr(broker_outcome, "upstream_status", None)
    if not isinstance(upstream_status, int):
        upstream_status = None
    reasons = tuple(str(getattr(result, "reason", "")) for result in core.broker_outcomes)
    status, reason = _live_status(core, upstream_status, shape)
    return LiveProbeOutcome(
        status=status,
        reason=reason,
        exit_code=core.exit_code,
        harness_timed_out=core.harness_timed_out,
        harness_requests_observed=len(core.harness_requests),
        broker_accepted_attempts=core.broker_upstream_attempts,
        upstream_status=upstream_status,
        completion_structurally_valid=shape.structurally_valid,
        completion_refused=shape.refused,
        model_requested=route.model,
        model_reported=shape.model_reported,
        prompt_bytes=len(prompt_bytes),
        approved_digest=snapshot_outcome.digest or "",
        broker_reasons=reasons,
        namespace_facts=core.facts,
        sandbox_facts=sandbox_facts,
        worker_facts=core.worker_facts,
    )


def _execute_live(
    config: LiveProbeConfig,
    runtime: Runtime | None,
    route: _LiveRoute,
) -> LiveProbeOutcome:
    """Run the live path once and reduce the run to metadata.

    The route is the explicitly configured route supplied by the live
    entry point or by the constrained synthetic seam. The input and the
    prompt are fixed synthetic bytes.
    """
    runtime = runtime or detect_runtime()
    if runtime is None:
        return LiveProbeOutcome("unavailable", "the reviewed runtime is unavailable")

    approved_bytes = LIVE_APPROVED_TEXT.encode("utf-8")

    with tempfile.TemporaryDirectory(prefix="pb-opencode-live-") as temp:
        root = Path(temp)
        home = root / "home"
        work = root / "work"
        repo = root / "repo"
        (home / ".config" / "opencode").mkdir(parents=True, exist_ok=True)
        (home / ".local" / "share").mkdir(parents=True, exist_ok=True)
        (home / ".cache").mkdir(parents=True, exist_ok=True)
        work.mkdir(parents=True, exist_ok=True)
        (repo / "docs").mkdir(parents=True, exist_ok=True)
        approved_file = repo / LIVE_APPROVED_RELATIVE
        approved_file.write_bytes(approved_bytes)

        snapshot_outcome = capture_approved_snapshot(
            repo,
            LIVE_APPROVED_RELATIVE,
            expected_digest=hashlib.sha256(approved_bytes).hexdigest(),
            expected_size=len(approved_bytes),
            max_bytes=MAX_APPROVED_BYTES,
        )
        if not snapshot_outcome.ok or snapshot_outcome.snapshot is None:
            return LiveProbeOutcome("refused", "the approved snapshot was refused")
        with snapshot_outcome.snapshot:
            sealed = snapshot_outcome.snapshot.read()
        if sealed != approved_bytes:
            return LiveProbeOutcome("refused", "the approved snapshot is not the fixed input")

        prompt_bytes = live_prompt_bytes()

        shim_port = _free_port()
        _fake_home(home, route.model, shim_port, LIVE_PROVIDER)

        policy = BrokerPolicy(
            upstream_host=route.host,
            upstream_port=route.port,
            upstream_path=route.path,
            model=route.model,
            deadline_seconds=config.deadline_seconds,
            client_authority=f"127.0.0.1:{shim_port}",
        )
        broker = Broker(policy)

        sandbox_facts = sandbox_write_report(
            runtime,
            home,
            work,
            {
                "root": "/",
                "app": "/app",
                "binary": SANDBOX_BINARY,
                "home": SANDBOX_HOME,
                "home_config": SANDBOX_HOME + "/.config",
                "work": SANDBOX_WORK,
                "scratch": SANDBOX_SCRATCH,
                "tmp": "/tmp",
                "approved": str(approved_file),
                "host_root": str(root),
            },
        )

        runner_path = root / RUNNER_NAME
        runner_path.write_text(RUNNER_SOURCE, encoding="utf-8")
        runner_path.chmod(0o755)
        facts_path = root / "facts.txt"

        core = _execute_sandbox_run(
            runtime=runtime,
            home=home,
            work=work,
            prompt_bytes=prompt_bytes,
            model=route.model,
            provider=LIVE_PROVIDER,
            policy=policy,
            broker=broker,
            shim_port=shim_port,
            probe_port=route.port,
            runner_path=runner_path,
            log_path="/dev/null",
            facts_path=str(facts_path),
            timeout=config.timeout,
            deadline_seconds=config.deadline_seconds,
        )

    forwarded_indexes = [
        index
        for index, result in enumerate(core.broker_outcomes)
        if getattr(result, "forwarded", False)
    ]
    if forwarded_indexes:
        index = forwarded_indexes[-1]
        broker_outcome = core.broker_outcomes[index]
        shape = (
            core.completion_shapes[index]
            if index < len(core.completion_shapes)
            else CompletionShape()
        )
    else:
        broker_outcome = core.broker_outcomes[-1] if core.broker_outcomes else None
        shape = CompletionShape()
    upstream_status = getattr(broker_outcome, "upstream_status", None)
    if not isinstance(upstream_status, int):
        upstream_status = None
    reasons = tuple(str(getattr(result, "reason", "")) for result in core.broker_outcomes)
    status, reason = _live_status(core, upstream_status, shape)
    return LiveProbeOutcome(
        status=status,
        reason=reason,
        exit_code=core.exit_code,
        harness_timed_out=core.harness_timed_out,
        harness_requests_observed=len(core.harness_requests),
        broker_accepted_attempts=core.broker_upstream_attempts,
        upstream_status=upstream_status,
        completion_structurally_valid=shape.structurally_valid,
        completion_refused=shape.refused,
        model_requested=route.model,
        model_reported=shape.model_reported,
        prompt_bytes=len(prompt_bytes),
        approved_digest=snapshot_outcome.digest or "",
        broker_reasons=reasons,
        namespace_facts=core.facts,
        sandbox_facts=sandbox_facts,
    )


def _live_status(
    core: _CoreResult,
    upstream_status: int | None,
    shape: CompletionShape,
) -> tuple[str, str]:
    """Return the status of one live run from its metadata.

    The status names what the run observed. It never claims that a model
    ran, because a valid completion does not prove that.

    An upstream that answered with an error is named before the exit code
    of the harness, because the harness only failed because of that
    answer. A harness that was stopped for time is named first, because
    it never got an answer at all.
    """
    if not core.started:
        return core.status, core.reason
    if core.status == "timed_out" or core.harness_timed_out:
        return "timed_out", core.reason
    if upstream_status is not None and upstream_status != 200:
        return "upstream_error", "the upstream answered " + str(upstream_status)
    if upstream_status is not None and not shape.structurally_valid:
        return "invalid_response", "the upstream answer is not a completion"
    if core.status != "ok":
        return "failed", core.reason
    return "ok", ""


def _answer_frame(answer: bytes) -> bytes:
    """Turn one broker answer into the response the sandbox expects."""
    head, _, body = answer.partition(b"\r\n\r\n")
    lines = head.split(b"\r\n")
    status = 0
    if lines and lines[0]:
        parts = lines[0].split(b" ")
        if len(parts) > 1:
            try:
                status = int(parts[1])
            except ValueError:
                status = 0
    if status != 200:
        return (
            f"HTTP/1.1 {status or 502} Error\r\n"
            f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n"
        ).encode("ascii") + body
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    sse = sse_from_completion(payload)
    return (
        "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
        f"Cache-Control: no-cache\r\nContent-Length: {len(sse)}\r\n\r\n"
    ).encode("ascii") + sse


def _close(fd: int) -> None:
    """Close one descriptor without raising."""
    try:
        os.close(fd)
    except OSError:
        pass


def _free_port() -> int:
    """Return a loopback port that is free right now."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _terminate(process: subprocess.Popen[bytes]) -> None:
    """Stop the sandbox and the process group it started."""
    try:
        os.killpg(os.getpgid(process.pid), signal.SIGKILL)
    except (OSError, ProcessLookupError):
        pass
    try:
        process.wait(timeout=5.0)
    except subprocess.TimeoutExpired:
        pass


class BeeRouteUnconfigured(ValueError):
    """Raised when the Bee route is used without explicit configuration."""


def _authority_host(value: str) -> str:
    """Return the host of one authority, without its port."""
    if value.startswith("["):
        end = value.find("]")
        return value[1:end] if end != -1 else value
    return value.split(":", 1)[0]


@dataclass(frozen=True)
class BeeRoute:
    """One pinned plaintext route to the Bee endpoint.

    The connect address and the ``Host`` header are separate pins. The
    broker always connects to `host`, which must be an IP literal, so no
    name resolution can retarget the call, and it always sends the fixed
    `host_header` upstream. Neither pin is derived from the other, and
    neither is ever taken from a caller.

    The route refuses the approved default upstream address, so the Bee
    route and the localhost default can never be the same route, and it
    refuses a ``Host`` header that names its own address, so the two pins
    can never collapse into one.

    The route is a policy and not a runner. It resolves no name, opens no
    socket and starts no subprocess.
    """

    host: str
    port: int
    path: str
    model: str
    host_header: str

    def __post_init__(self) -> None:
        """Refuse a route that is not a pinned and separated pair of pins."""
        if not isinstance(self.host, str):
            raise TypeError("the Bee route needs an IP literal as a string")
        try:
            ipaddress.ip_address(self.host)
        except ValueError as exc:
            raise ValueError("the Bee route needs an IP literal") from exc
        if self.host == ALLOWED_UPSTREAM_HOST:
            raise ValueError("the Bee route is not the approved default route")
        if (
            isinstance(self.port, bool)
            or not isinstance(self.port, int)
            or not 1 <= self.port <= 65535
        ):
            raise ValueError("the Bee route needs a TCP port")
        if not self.path.startswith("/") or any(
            char in self.path for char in " \t\r\n?#\\"
        ):
            raise ValueError("the Bee route needs an absolute path")
        if (
            not self.model
            or len(self.model) > 200
            or any(
                char.isspace() or ord(char) < 32 or ord(char) == 127
                for char in self.model
            )
        ):
            raise ValueError("the Bee route needs a short model identifier")
        if not self.host_header:
            raise ValueError("the Bee route needs a fixed Host header")
        # The product policy validates the fixed authority, so the route
        # can never carry a second origin, a credential or a control
        # sequence into a header.
        BrokerPolicy(
            upstream_host=self.host,
            upstream_port=self.port,
            upstream_path=self.path,
            model=self.model,
            client_authority=BEE_ROUTE_VALIDATION_AUTHORITY,
            upstream_host_header=self.host_header,
        )
        if _authority_host(self.host_header) == self.host:
            raise ValueError("the Bee route needs a Host header of its own")

    def broker_policy(
        self, deadline_seconds: float, client_authority: str
    ) -> BrokerPolicy:
        """Return the broker policy of this route.

        The policy pins the numeric connect address and the fixed
        ``Host`` header separately, exactly as the route does, so the
        upstream can be reached under its approved name without a name
        resolution and without a caller choosing the origin.
        """
        return BrokerPolicy(
            upstream_host=self.host,
            upstream_port=self.port,
            upstream_path=self.path,
            model=self.model,
            deadline_seconds=deadline_seconds,
            client_authority=client_authority,
            upstream_host_header=self.host_header,
        )

    def matches(self, policy: BrokerPolicy) -> bool:
        """Report whether a policy carries exactly the pins of this route."""
        return (
            policy.upstream_host == self.host
            and policy.upstream_port == self.port
            and policy.upstream_path == self.path
            and policy.model == self.model
            and policy.upstream_host_header == self.host_header
        )


def bee_route() -> BeeRoute:
    """Return the explicitly configured Bee route.

    Every route value comes from the environment variables named by the
    route constants. There are no built in route defaults, so a missing
    value refuses before a route exists. The host must be an IP literal
    and the ``Host`` header is never derived from it.
    """
    host = os.environ.get(BEE_ROUTE_HOST_ENV, "")
    raw_port = os.environ.get(BEE_ROUTE_PORT_ENV, "")
    path = os.environ.get(BEE_ROUTE_PATH_ENV, "")
    model = os.environ.get(BEE_ROUTE_MODEL_ENV, "")
    host_header = os.environ.get(BEE_ROUTE_HOST_HEADER_ENV, "")
    if not (host and raw_port and path and model and host_header):
        raise BeeRouteUnconfigured(
            "the Bee route needs explicit configuration"
        )
    try:
        port = int(raw_port, 10)
    except ValueError as exc:
        raise BeeRouteUnconfigured("the Bee route needs an integer port") from exc
    return BeeRoute(
        host=host,
        port=port,
        path=path,
        model=model,
        host_header=host_header,
    )


def bee_route_policy(deadline_seconds: float, client_authority: str) -> BrokerPolicy:
    """Return the broker policy of the explicitly configured Bee route.

    The policy carries the configured connect address, port, ``Host``
    header, path and model of :func:`bee_route`. It refuses before a
    policy is built when any route value is missing.
    """
    return bee_route().broker_policy(deadline_seconds, client_authority)

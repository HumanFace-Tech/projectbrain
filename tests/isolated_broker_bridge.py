"""Tests-only PB-006 isolated broker bridge prototype.

This module is a test prototype, not product integration. It wires one fake
sandboxed client, the product inference broker, and one fake loopback
backend together so that the broker can be exercised from inside a
bubblewrap network namespace. It contains no product code, contacts no model
and no profile, and reads no real repository.

Shape of one run
----------------

* The fake client runs under ``bwrap --unshare-net``. It binds and connects
  only to the loopback of its own network namespace, so the host network is
  unreachable from it, and it exchanges bytes with the host only through the
  inherited stdin and stdout pipes.
* The host bridge carries the client request over an anonymous pipe into the
  broker, carries the broker answer back over a second anonymous pipe, and
  lets the broker forward at most one request to the fake loopback backend.
* The broker connects to a pinned numeric address and sends a fixed
  operator-approved ``Host`` value upstream, so the fake backend can be
  addressed by an approved name such as ``bee`` without resolving that name
  and without letting the caller choose the upstream origin.

Unproven boundaries
-------------------

* The broker speaks plain HTTP and verifies no server identity, so a pinned
  upstream must be a trusted local endpoint.
* The ``bee`` authority in this prototype is a label on a fake loopback
  backend inside the test process. No real ``bee`` host is contacted, no name
  is resolved to reach the upstream, and no model is called.
* This prototype does not prove that the sandboxed client is contained, that
  the upstream is a model, or that an approved snapshot is race-safe.
"""

from __future__ import annotations

import hashlib
import http.server
import json
import os
import select
import shutil
import signal
import socket
import subprocess
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

from projectbrain.inference_broker import Broker, BrokerPolicy

__all__ = [
    "HARNESS_SOURCE",
    "RUNTIME_DIRS",
    "BridgeConfig",
    "BridgeOutcome",
    "FakeUpstream",
    "UpstreamSummary",
    "expected_request_body",
    "run_bridge",
]

RUNTIME_DIRS = ("/usr", "/bin", "/lib", "/lib64")
DEFAULT_UPSTREAM_PATH = "/v1/chat/completions"
DEFAULT_MODEL = "synthetic-local-model"
POLL_SECONDS = 0.02
TERMINATE_WAIT_SECONDS = 2.0
JOIN_WAIT_SECONDS = 5.0
MAX_BRIDGE_BYTES = 1_048_576
MAX_STDERR_BYTES = 65_536

HARNESS_SOURCE = r'''#!/usr/bin/env python3
"""Fake sandboxed client for the isolated broker bridge prototype.

The process runs inside a bubblewrap network namespace. It binds and
connects only to the loopback of its own namespace, so the host network is
unreachable from it, and it exchanges bytes with the host bridge only
through the inherited stdin and stdout pipes. It reports content-free facts
on stderr and never reports a request or a response payload.
"""

import json
import os
import socket
import sys
import time

MAX_BYTES = 65536
SOCKET_TIMEOUT = 30.0
PROBE_TIMEOUT = 2.0


def report(payload):
    """Write one content-free report line to stderr."""
    sys.stderr.write(json.dumps(payload, separators=(",", ":")) + "\n")
    sys.stderr.flush()


def build_request(path, model, client_host, marker):
    """Build one bounded HTTP request."""
    body = json.dumps(
        {
            "model": model,
            "messages": [{"role": "user", "content": marker}],
            "stream": False,
        },
        separators=(",", ":"),
    ).encode("utf-8")
    head = (
        "POST " + path + " HTTP/1.1\r\n"
        "Host: " + client_host + "\r\n"
        "Content-Type: application/json\r\n"
        "Content-Length: " + str(len(body)) + "\r\n"
        "Connection: close\r\n"
        "\r\n"
    ).encode("ascii")
    return head + body


def probe(address, port):
    """Report whether one address is reachable from the sandbox."""
    sock = socket.socket()
    sock.settimeout(PROBE_TIMEOUT)
    try:
        sock.connect((address, port))
        return "reachable"
    except Exception:
        return "blocked"
    finally:
        sock.close()


def read_response(sock):
    """Read one bounded HTTP response and return its status and its size."""
    buffer = b""
    while b"\r\n\r\n" not in buffer:
        chunk = sock.recv(4096)
        if not chunk:
            break
        buffer += chunk
        if len(buffer) > MAX_BYTES:
            break
    if b"\r\n\r\n" not in buffer:
        return 0, 0
    head, _, rest = buffer.partition(b"\r\n\r\n")
    try:
        status = int(head.split(b" ")[1])
    except (IndexError, ValueError):
        status = 0
    length = 0
    for line in head.split(b"\r\n")[1:]:
        name, _, value = line.partition(b":")
        if name.strip().lower() == b"content-length":
            try:
                length = int(value.strip())
            except ValueError:
                length = 0
    while len(rest) < length:
        chunk = sock.recv(4096)
        if not chunk:
            break
        rest += chunk
    return status, len(rest)


def client(port, request_bytes, repeat, mode, facts):
    """Send the request and report the answer without its payload."""
    sock = socket.socket()
    sock.settimeout(SOCKET_TIMEOUT)
    try:
        sock.connect(("127.0.0.1", port))
    except Exception:
        report(dict(facts, status="failed", reason="connect_failed"))
        raise SystemExit(1)
    try:
        if mode == "stall":
            time.sleep(SOCKET_TIMEOUT)
            return
        for _ in range(repeat):
            sock.sendall(request_bytes)
        sock.shutdown(socket.SHUT_WR)
        status, size = read_response(sock)
        report(
            dict(facts, status="completed", http_status=status, response_bytes=size)
        )
    finally:
        sock.close()


def main():
    """Relay one request between the sandbox loopback and the host pipes."""
    mode = sys.argv[1]
    path = sys.argv[2]
    model = sys.argv[3]
    client_host = sys.argv[4]
    marker = sys.argv[5]
    probe_port = int(sys.argv[6])
    token = sys.argv[7]
    repeat = 2 if mode == "double" else 1

    facts = {
        "mode": mode,
        "token": token,
        "env_names": sorted(os.environ),
        "host_loopback": probe("127.0.0.1", probe_port),
        "external_network": probe("1.1.1.1", 80),
    }

    listener = socket.socket()
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]

    pid = os.fork()
    if pid == 0:
        try:
            listener.close()
            os.close(0)
            client(
                port,
                build_request(path, model, client_host, marker),
                repeat,
                mode,
                facts,
            )
        except SystemExit:
            raise
        except Exception:
            report(dict(facts, status="failed", reason="client_error"))
            raise SystemExit(1)
        raise SystemExit(0)

    conn, _ = listener.accept()
    listener.close()
    conn.settimeout(SOCKET_TIMEOUT)
    request = b""
    while len(request) <= MAX_BYTES:
        try:
            chunk = conn.recv(4096)
        except Exception:
            break
        if not chunk:
            break
        request += chunk
    try:
        os.write(1, request)
        os.close(1)
    except OSError:
        pass
    response = b""
    while len(response) <= MAX_BYTES:
        try:
            chunk = os.read(0, 4096)
        except OSError:
            break
        if not chunk:
            break
        response += chunk
    try:
        conn.sendall(response)
    except OSError:
        pass
    conn.close()
    os.close(0)
    _, wait_status = os.waitpid(pid, 0)
    raise SystemExit(os.waitstatus_to_exitcode(wait_status))


main()
'''


def expected_request_body(model: str, marker: str) -> bytes:
    """Return the body the fake client sends for a model and a marker."""
    return json.dumps(
        {
            "model": model,
            "messages": [{"role": "user", "content": marker}],
            "stream": False,
        },
        separators=(",", ":"),
    ).encode("utf-8")


@dataclass(frozen=True)
class UpstreamSummary:
    """Content-free facts about one request the broker forwarded."""

    method: str
    path: str
    host: str
    peer: str
    content_length: int
    body_sha256: str
    model: str


class _FakeHandler(http.server.BaseHTTPRequestHandler):
    """A fake loopback backend that records what the broker forwarded."""

    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        """Keep the fake backend silent."""
        return

    def handle_error(self, request: Any, client_address: Any) -> None:
        """Count a failed request instead of writing a traceback."""
        server = self.server
        if isinstance(server, FakeUpstream):
            server.count_error()

    def do_POST(self) -> None:
        """Record one request and answer it with a fixed synthetic body."""
        server = self.server
        assert isinstance(server, FakeUpstream)
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        server.record(
            method=self.command,
            path=self.path,
            headers={name.lower(): value for name, value in self.headers.items()},
            body=body,
            peer=f"{self.client_address[0]}:{self.client_address[1]}",
        )
        payload = server.body
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


class FakeUpstream(http.server.ThreadingHTTPServer):
    """A local loopback backend that records the forwarded requests."""

    daemon_threads = True

    def __init__(self, body: bytes = b'{"id":"synthetic-upstream"}') -> None:
        self.body = body
        self._records: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        self._errors = 0
        super().__init__(("127.0.0.1", 0), _FakeHandler)
        self._thread = threading.Thread(
            target=self.serve_forever, name="fake-upstream", daemon=True
        )
        self._thread.start()

    @property
    def port(self) -> int:
        """Return the loopback port of the fake backend."""
        return int(self.server_address[1])

    @property
    def errors(self) -> int:
        """Return how many requests the fake backend failed to answer."""
        with self._lock:
            return self._errors

    def count_error(self) -> None:
        """Count one failed request."""
        with self._lock:
            self._errors += 1

    def record(
        self,
        *,
        method: str,
        path: str,
        headers: dict[str, str],
        body: bytes,
        peer: str,
    ) -> None:
        """Record one forwarded request."""
        with self._lock:
            self._records.append(
                {
                    "method": method,
                    "path": path,
                    "headers": headers,
                    "body": body,
                    "peer": peer,
                }
            )

    def summaries(self) -> tuple[UpstreamSummary, ...]:
        """Return content-free summaries of the recorded requests."""
        with self._lock:
            records = list(self._records)
        result: list[UpstreamSummary] = []
        for record in records:
            body = record["body"]
            model = ""
            try:
                payload = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                payload = None
            if isinstance(payload, dict) and isinstance(payload.get("model"), str):
                model = payload["model"]
            result.append(
                UpstreamSummary(
                    method=record["method"],
                    path=record["path"],
                    host=record["headers"].get("host", ""),
                    peer=record["peer"],
                    content_length=len(body),
                    body_sha256=hashlib.sha256(body).hexdigest(),
                    model=model,
                )
            )
        return tuple(result)

    def close(self) -> None:
        """Stop the fake backend."""
        self.shutdown()
        self.server_close()
        self._thread.join(timeout=TERMINATE_WAIT_SECONDS)


@dataclass(frozen=True)
class BridgeConfig:
    """What one bridge run pins and what the fake client asks for.

    `client_authority` is the one ``Host`` authority the broker accepts from
    the client and `upstream_host_header` is the fixed ``Host`` value the
    broker sends to the backend. An empty value leaves the broker default,
    which is the pinned numeric authority. `request_host` is the ``Host`` the
    fake client actually presents, so a run can present an authority that the
    policy does not allow.
    """

    mode: str = "request"
    upstream_path: str = DEFAULT_UPSTREAM_PATH
    model: str = DEFAULT_MODEL
    request_path: str | None = None
    request_model: str | None = None
    client_authority: str = ""
    upstream_host_header: str = ""
    request_host: str | None = None
    timeout: float = 20.0
    deadline_seconds: float = 30.0
    marker: str = "synthetic-payload-marker"


@dataclass(frozen=True)
class BridgeOutcome:
    """What one bridge run did, without any request or response payload."""

    status: str
    reason: str = ""
    http_status: int | None = None
    forwarded: bool = False
    broker_reason: str = ""
    upstream: tuple[UpstreamSummary, ...] = ()
    client_report: dict[str, Any] = field(default_factory=dict)
    extra_request: bool = False
    upstream_attempts: int = 0
    resolved_hosts: tuple[str, ...] = ()
    run_token: str = ""
    returncode: int | None = None


def _close(fd: int) -> None:
    """Close one descriptor without raising."""
    try:
        os.close(fd)
    except OSError:
        pass


@contextmanager
def _record_resolutions() -> Iterator[list[str]]:
    """Record every host that is handed to the resolver during a run."""
    hosts: list[str] = []
    resolver: Any = socket.getaddrinfo

    def recording(host: Any, port: Any, *args: Any, **kwargs: Any) -> Any:
        hosts.append(str(host))
        return resolver(host, port, *args, **kwargs)

    with patch.object(socket, "getaddrinfo", recording):
        yield hosts


def _split_request(buffer: bytes) -> tuple[bytes | None, bytes]:
    """Split one complete request from the bytes that follow it."""
    index = buffer.find(b"\r\n\r\n")
    if index == -1:
        return None, buffer
    head = buffer[: index + 4]
    length = -1
    for line in head.split(b"\r\n")[1:]:
        name, _, value = line.partition(b":")
        if name.strip().lower() == b"content-length":
            try:
                length = int(value.strip())
            except ValueError:
                length = -1
    if length < 0:
        return head, b""
    total = index + 4 + length
    if len(buffer) < total:
        return None, buffer
    return buffer[:total], buffer[total:]


def _write_with_deadline(fd: int, payload: bytes, deadline: float) -> bool:
    """Write every byte of a payload before the deadline."""
    written = 0
    while written < len(payload):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        try:
            _, ready, _ = select.select([], [fd], [], min(POLL_SECONDS, remaining))
        except (OSError, ValueError):
            return False
        if not ready:
            continue
        try:
            written += os.write(fd, payload[written:])
        except OSError:
            return False
    return True


def _pump_request(
    read_fd: int, write_fd: int, deadline: float, state: dict[str, Any]
) -> None:
    """Move at most one request from the client pipe into the broker pipe.

    The pump owns both descriptors and closes each exactly once when it ends.
    """
    try:
        buffer = bytearray()
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                ready, _, _ = select.select(
                    [read_fd], [], [], min(POLL_SECONDS, remaining)
                )
            except (OSError, ValueError):
                break
            if not ready:
                continue
            try:
                chunk = os.read(read_fd, 65536)
            except OSError:
                break
            if not chunk:
                break
            buffer.extend(chunk)
            if not state["forwarded"]:
                request, rest = _split_request(bytes(buffer))
                if request is None:
                    continue
                state["forwarded"] = True
                try:
                    os.write(write_fd, request)
                except OSError:
                    pass
                buffer = bytearray(rest)
            if buffer:
                state["extra"] = True
                break
    finally:
        _close(read_fd)
        _close(write_fd)


def _pump_response(
    read_fd: int, write_fd: int, deadline: float, state: dict[str, Any]
) -> None:
    """Move the broker answer from the broker pipe into the client pipe.

    The pump owns both descriptors and closes each exactly once when it ends.
    """
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                ready, _, _ = select.select(
                    [read_fd], [], [], min(POLL_SECONDS, remaining)
                )
            except (OSError, ValueError):
                break
            if not ready:
                continue
            try:
                chunk = os.read(read_fd, 65536)
            except OSError:
                break
            if not chunk:
                break
            _write_with_deadline(write_fd, chunk, deadline)
    finally:
        _close(read_fd)
        _close(write_fd)


def _descendants(root_pid: int) -> list[int]:
    """Return the live descendants of one process."""
    children: dict[int, list[int]] = {}
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            line = (entry / "stat").read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        try:
            tail = line[line.rindex(")") + 1 :].split()
            children.setdefault(int(tail[1]), []).append(int(entry.name))
        except (ValueError, IndexError):
            continue
    found: list[int] = []
    queue = list(children.get(root_pid, []))
    while queue:
        pid = queue.pop()
        found.append(pid)
        queue.extend(children.get(pid, []))
    return found


def _kill(pid: int) -> None:
    """Send SIGKILL to one process without raising."""
    try:
        os.kill(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def _terminate(process: subprocess.Popen[bytes]) -> None:
    """Stop the sandbox and every process it started."""
    if process.poll() is None:
        for pid in _descendants(process.pid):
            _kill(pid)
        try:
            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass
        _kill(process.pid)
    try:
        process.wait(timeout=TERMINATE_WAIT_SECONDS)
    except subprocess.TimeoutExpired:
        _kill(process.pid)
        try:
            process.wait(timeout=TERMINATE_WAIT_SECONDS)
        except subprocess.TimeoutExpired:
            pass


def _read_stderr(process: subprocess.Popen[bytes], deadline: float) -> bytes:
    """Read the bounded stderr of a finished process."""
    stream = process.stderr
    if stream is None:
        return b""
    try:
        fd = stream.fileno()
    except (OSError, ValueError):
        return b""
    chunks: list[bytes] = []
    total = 0
    while total < MAX_STDERR_BYTES:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            ready, _, _ = select.select([fd], [], [], min(POLL_SECONDS, remaining))
        except (OSError, ValueError):
            break
        if not ready:
            continue
        try:
            chunk = os.read(fd, 65536)
        except OSError:
            break
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
    return b"".join(chunks)


def _parse_report(stderr: bytes) -> dict[str, Any]:
    """Return the content-free report of the fake client."""
    for line in reversed(stderr.decode("utf-8", errors="replace").splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            payload = json.loads(line)
        except ValueError:
            continue
        if isinstance(payload, dict):
            return payload
    return {}


def _command(
    bwrap: str,
    harness: Path,
    config: BridgeConfig,
    *,
    request_path: str,
    request_model: str,
    client_host: str,
    probe_port: int,
    token: str,
) -> list[str]:
    """Build the sandbox command for one run."""
    argv = [bwrap]
    for mount in RUNTIME_DIRS:
        if Path(mount).exists():
            argv += ["--ro-bind", mount, mount]
    argv += [
        "--ro-bind",
        str(harness),
        "/app/harness",
        "--remount-ro",
        "/",
        "--unshare-net",
        "--unshare-pid",
        "--unshare-ipc",
        "--unshare-uts",
        "--die-with-parent",
        "--new-session",
        "--clearenv",
        "--setenv",
        "PATH",
        "/usr/bin:/bin",
        "--setenv",
        "HOME",
        "/nonexistent",
        "--setenv",
        "LANG",
        "C.UTF-8",
        "--chdir",
        "/app",
        "--",
        "/app/harness",
        config.mode,
        request_path,
        request_model,
        client_host,
        config.marker,
        str(probe_port),
        token,
    ]
    return argv


def run_bridge(
    config: BridgeConfig, *, cancel: threading.Event | None = None
) -> BridgeOutcome:
    """Run one sandboxed client request through the broker.

    The run fails closed. A missing sandbox, a timeout, a cancellation, a
    second request, or any broker refusal is reported as a status without a
    payload, and no accepted result is produced in those cases.
    """
    if cancel is not None and cancel.is_set():
        return BridgeOutcome("cancelled", "cancelled before launch")
    bwrap = shutil.which("bwrap")
    if bwrap is None:
        return BridgeOutcome("unavailable", "bubblewrap unavailable")
    token = f"pb-bridge-{os.getpid()}-{time.time_ns()}"
    with _record_resolutions() as resolutions:
        upstream = FakeUpstream()
        try:
            outcome = _run(config, token, bwrap, upstream, cancel)
        finally:
            upstream.close()
    return replace(outcome, resolved_hosts=tuple(resolutions))


def _run(
    config: BridgeConfig,
    token: str,
    bwrap: str,
    upstream: FakeUpstream,
    cancel: threading.Event | None,
) -> BridgeOutcome:
    """Run one bridge and assemble its outcome."""
    policy = BrokerPolicy(
        upstream_host="127.0.0.1",
        upstream_port=upstream.port,
        upstream_path=config.upstream_path,
        model=config.model,
        deadline_seconds=config.deadline_seconds,
        client_authority=config.client_authority,
        upstream_host_header=config.upstream_host_header,
    )
    broker = Broker(policy)
    request_host = config.request_host or policy.client_authority
    request_path = config.request_path or config.upstream_path
    request_model = config.request_model or config.model

    client_read, client_write = os.pipe()
    answer_read, answer_write = os.pipe()
    stdin_read, stdin_write = os.pipe()
    broker_read, broker_write = os.pipe()

    state: dict[str, Any] = {
        "forwarded": False,
        "extra": False,
        "broker": None,
    }
    broker_thread = threading.Thread(
        target=_serve, args=(broker, broker_read, answer_write, state), daemon=True
    )

    with tempfile.TemporaryDirectory(prefix="pb-bridge-") as temp:
        harness = Path(temp) / "harness"
        harness.write_text(HARNESS_SOURCE, encoding="utf-8")
        harness.chmod(0o755)
        argv = _command(
            bwrap,
            harness,
            config,
            request_path=request_path,
            request_model=request_model,
            client_host=request_host,
            probe_port=upstream.port,
            token=token,
        )
        try:
            process = subprocess.Popen(
                argv,
                stdin=stdin_read,
                stdout=client_write,
                stderr=subprocess.PIPE,
                env={"PATH": "/usr/bin:/bin"},
                start_new_session=True,
            )
        except OSError:
            for fd in (
                client_read,
                client_write,
                answer_read,
                answer_write,
                stdin_read,
                stdin_write,
                broker_read,
                broker_write,
            ):
                _close(fd)
            return BridgeOutcome("failed", "the sandbox could not start", run_token=token)

        _close(stdin_read)
        _close(client_write)

        request_thread = threading.Thread(
            target=_pump_request,
            args=(client_read, broker_write, time.monotonic() + config.timeout, state),
            daemon=True,
        )
        response_thread = threading.Thread(
            target=_pump_response,
            args=(answer_read, stdin_write, time.monotonic() + config.timeout, state),
            daemon=True,
        )
        owners = (
            (broker_thread, (broker_read, answer_write)),
            (request_thread, (client_read, broker_write)),
            (response_thread, (answer_read, stdin_write)),
        )
        started: list[threading.Thread] = []
        try:
            for thread, _ in owners:
                thread.start()
                started.append(thread)
        except (OSError, RuntimeError):
            _terminate(process)
            for thread, fds in owners:
                if thread not in started:
                    for fd in fds:
                        _close(fd)
            if process.stderr is not None:
                try:
                    process.stderr.close()
                except OSError:
                    pass
            for thread in reversed(started):
                thread.join(timeout=JOIN_WAIT_SECONDS)
            return BridgeOutcome(
                "failed",
                "a bridge worker could not start",
                run_token=token,
            )

        deadline = time.monotonic() + config.timeout
        run_state = "finished"
        while True:
            if cancel is not None and cancel.is_set():
                run_state = "cancelled"
                break
            if time.monotonic() >= deadline:
                run_state = "timed_out"
                break
            if process.poll() is not None:
                run_state = "finished"
                break
            time.sleep(POLL_SECONDS)

        if run_state != "finished":
            _terminate(process)
        stderr = _read_stderr(process, time.monotonic() + JOIN_WAIT_SECONDS)
        returncode = process.returncode

        request_thread.join(timeout=JOIN_WAIT_SECONDS)
        response_thread.join(timeout=JOIN_WAIT_SECONDS)
        broker_thread.join(timeout=JOIN_WAIT_SECONDS)
        # The pumps and the broker own and close every pipe end handed to
        # them, including when a join times out, so main closes none of them.

        if process.stderr is not None:
            try:
                process.stderr.close()
            except OSError:
                pass

    summaries = upstream.summaries()
    client_report = _parse_report(stderr)
    broker_outcome = state["broker"]
    base = BridgeOutcome(
        "failed",
        "",
        upstream=summaries,
        client_report=client_report,
        extra_request=bool(state["extra"]),
        upstream_attempts=broker.upstream_attempts,
        run_token=token,
        returncode=returncode,
    )
    if run_state == "cancelled":
        return replace(base, status="cancelled", reason="the run was cancelled")
    if run_state == "timed_out":
        return replace(base, status="timed_out", reason="the run timed out")
    if base.extra_request:
        return replace(
            base,
            status="rejected",
            reason="the sandbox sent more than one request",
        )
    if broker_outcome is None:
        return replace(base, reason="the broker did not answer")
    reason = str(getattr(broker_outcome, "reason", ""))
    status = int(getattr(broker_outcome, "status", 0))
    forwarded = bool(getattr(broker_outcome, "forwarded", False))
    if forwarded:
        outcome_status = "ok"
    elif 400 <= status < 500:
        outcome_status = "refused"
    else:
        outcome_status = "failed"
    return replace(
        base,
        status=outcome_status,
        reason=reason,
        http_status=status,
        forwarded=forwarded,
        broker_reason=reason,
    )


def _serve(
    broker: Broker, reader_fd: int, writer_fd: int, state: dict[str, Any]
) -> None:
    """Serve the broker on one pipe and record its outcome.

    The broker owns both descriptors and closes each when serve ends.
    """
    try:
        state["broker"] = broker.serve(reader_fd, writer_fd)
    except (OSError, ValueError, RuntimeError):
        state["broker"] = None

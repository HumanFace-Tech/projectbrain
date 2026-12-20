"""Approved Claude Code dispatch through a CLI-owned loopback proxy (2.3).

This module runs Claude Code headlessly only after a prepared standing-policy
binding has been checked. The child process does not receive the approved
endpoint. It receives a loopback URL and a per-run bearer token, and the CLI
runs the only route that accepts that token.

The route pins the approved destination: it forwards only ``POST
/v1/messages`` (optionally with ``beta=true``) to the policy endpoint plus
``/messages``, requires the per-run token, requires the request ``model``
field to equal the approved model, and refuses every other method, path or
model without forwarding. Upstream responses are relayed and their reported
model name is recorded. After the harness exits, dispatch is reported as
failed unless at least one approved request was forwarded, every upstream
status was a 2xx, and the upstream reported a model name.

The child runs with a disposable HOME and Claude configuration directory, a
minimal explicit environment and ``--bare -p --model --allowedTools
--permission-mode dontAsk --output-format json``. The allowlist names the
tools the installed Claude Code build exposes and curation needs: Bash, Read
and Edit. Bash can run commands in the repository and write new pages, so it
is the same trust assumption as the OpenCode and Hermes harnesses; the
allowlist is a narrowing of the tool list, not a sandbox. No profile from the
operator's home is read or written, and no ambient credential variable is
passed. The proxy and the allowlist are cooperating-process safeguards in the
trusted same-UID model, not isolation: a process can still open other
sockets, and Claude Code itself is not confined by this module.
"""

from __future__ import annotations

import http.client
import http.server
import json
import os
import secrets
import selectors
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

__all__ = [
    "ALLOWED_TOOLS",
    "DISPATCH_TIMEOUT_SECONDS",
    "MAX_REQUEST_BYTES",
    "MAX_RESPONSE_BYTES",
    "UPSTREAM_TIMEOUT_SECONDS",
    "DispatchOutcome",
    "PinningProxy",
    "run_dispatch",
]

ALLOWED_TOOLS = "Bash,Read,Edit"
MAX_REQUEST_BYTES = 8_000_000
MAX_RESPONSE_BYTES = 8_000_000
UPSTREAM_TIMEOUT_SECONDS = 600.0
DISPATCH_TIMEOUT_SECONDS = 900.0
_ALLOWED_PATH = "/v1/messages"
_ALLOWED_QUERIES = ("", "beta=true")
_FORWARD_HEADERS = (
    "content-type",
    "accept",
    "anthropic-version",
    "anthropic-beta",
)
_ENV_PASSTHROUGH = ("PATH", "LANG", "LC_ALL", "TZ")


@dataclass(frozen=True)
class DispatchOutcome:
    """Result of one guarded Claude dispatch; `report` is bounded model text."""

    ok: bool
    reason: str = ""
    exit_code: int | None = None
    forwarded: int = 0
    refused: int = 0
    refusal_reasons: tuple[str, ...] = ()
    upstream_statuses: tuple[int, ...] = ()
    reported_models: tuple[str, ...] = ()
    usage: dict[str, object] = field(default_factory=dict)
    report: str = ""

    def manifest(self) -> dict[str, object]:
        return {
            "ok": self.ok,
            "reason": self.reason,
            "exit_code": self.exit_code,
            "forwarded": self.forwarded,
            "refused": self.refused,
            "refusal_reasons": list(self.refusal_reasons),
            "upstream_statuses": list(self.upstream_statuses),
            "reported_models": list(self.reported_models),
            "report": self.report[:6000],
            "usage": dict(self.usage),
            "authoritative": False,
        }


class _Evidence:
    """Thread-safe content-free record of what the proxy forwarded or refused."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._forwarded = 0
        self._refused: list[str] = []
        self._statuses: list[int] = []
        self._models: list[str] = []

    def refuse(self, reason: str) -> None:
        with self._lock:
            self._refused.append(reason)

    def forward(self, status: int, reported_model: str | None) -> None:
        with self._lock:
            self._forwarded += 1
            self._statuses.append(status)
            if reported_model:
                self._models.append(reported_model)

    def snapshot(self) -> tuple[int, tuple[str, ...], tuple[int, ...], tuple[str, ...]]:
        with self._lock:
            return (
                self._forwarded,
                tuple(self._refused),
                tuple(self._statuses),
                tuple(dict.fromkeys(self._models)),
            )


def _reported_model(payload: bytes, content_type: str) -> str | None:
    """Return the upstream-reported model name from a JSON or SSE response."""
    text = payload[:200_000].decode("utf-8", errors="replace")
    candidates: list[str] = []
    if "text/event-stream" in content_type.lower():
        for line in text.splitlines():
            if not line.startswith("data:"):
                continue
            candidates.append(line[len("data:"):].strip())
    else:
        candidates.append(text.strip())
    for candidate in candidates:
        if not candidate or candidate == "[DONE]":
            continue
        try:
            parsed = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            model = parsed.get("model")
            if model is None and isinstance(parsed.get("message"), dict):
                model = parsed["message"].get("model")
            if isinstance(model, str) and model and len(model) <= 200:
                return model
    return None


def _make_handler(
    endpoint_path: str,
    model: str,
    token: str,
    evidence: _Evidence,
):
    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args: object) -> None:
            return

        def _refuse(self, status: int, reason: str, code: str) -> None:
            evidence.refuse(reason)
            body = json.dumps({
                "type": "error",
                "error": {"type": code, "message": "refused by project brain"},
            }).encode("utf-8")
            self.send_response(status)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _authorized(self) -> bool:
            supplied = self.headers.get("x-api-key")
            if supplied is None:
                authorization = self.headers.get("authorization", "")
                if authorization.lower().startswith("bearer "):
                    supplied = authorization[7:].strip()
            if not supplied:
                return False
            try:
                return secrets.compare_digest(
                    supplied.encode("utf-8", "surrogateescape"), token.encode("ascii")
                )
            except (UnicodeError, TypeError):
                return False

        def do_POST(self) -> None:
            try:
                self._post()
            except (ValueError, OSError, TypeError):
                self._refuse(400, "malformed", "invalid_request_error")

        def _post(self) -> None:
            parts = urlsplit(self.path)
            if parts.path != _ALLOWED_PATH or parts.query not in _ALLOWED_QUERIES:
                self._refuse(403, "path", "permission_error")
                return
            if not self._authorized():
                self._refuse(401, "unauthorized", "authentication_error")
                return
            try:
                length = int(self.headers.get("content-length") or 0)
            except ValueError:
                self._refuse(400, "length", "invalid_request_error")
                return
            if length <= 0 or length > MAX_REQUEST_BYTES:
                self._refuse(413, "size", "invalid_request_error")
                return
            body = self.rfile.read(length)
            try:
                parsed = json.loads(body)
            except ValueError:
                self._refuse(400, "body", "invalid_request_error")
                return
            if not isinstance(parsed, dict) or parsed.get("model") != model:
                self._refuse(403, "model", "permission_error")
                return
            upstream_path = f"{endpoint_path}/messages"
            if parts.query:
                upstream_path = f"{upstream_path}?{parts.query}"
            status, payload, content_type = self._forward(upstream_path, body)
            evidence.forward(
                status, _reported_model(payload, content_type)
            )
            self.send_response(status)
            self.send_header("content-type", content_type)
            self.send_header("content-length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def _forward(self, path: str, body: bytes) -> tuple[int, bytes, str]:
            destination = self.server.destination  # type: ignore[attr-defined]
            scheme, host, port = destination
            connection_class = (
                http.client.HTTPSConnection
                if scheme == "https"
                else http.client.HTTPConnection
            )
            connection = connection_class(
                host, port, timeout=getattr(self.server, "request_timeout", UPSTREAM_TIMEOUT_SECONDS)
            )
            try:
                headers = {"content-type": "application/json"}
                for name in _FORWARD_HEADERS:
                    value = self.headers.get(name)
                    if value and name != "content-type":
                        headers[name] = value
                connection.request("POST", path, body=body, headers=headers)
                response = connection.getresponse()
                payload = response.read(MAX_RESPONSE_BYTES + 1)
                if len(payload) > MAX_RESPONSE_BYTES:
                    return 502, b'{"error":"upstream response too large"}', "application/json"
                content_type = response.getheader("content-type", "application/json")
                return response.status, payload, content_type
            except (OSError, http.client.HTTPException):
                return 502, b'{"error":"upstream unavailable"}', "application/json"
            finally:
                connection.close()

        def do_GET(self) -> None:
            self._refuse(403, "method", "permission_error")

        def do_PUT(self) -> None:
            self._refuse(403, "method", "permission_error")

        def do_DELETE(self) -> None:
            self._refuse(403, "method", "permission_error")

    return Handler


class _LoopbackServer(http.server.HTTPServer):
    """Single-threaded loopback server, served from the dispatch loop."""

    allow_reuse_address = False
    timeout = 0.05
    request_queue_size = 16


class PinningProxy:
    """Loopback-only route that pins the approved endpoint and model."""

    def __init__(self, endpoint: str, model: str, token: str) -> None:
        parts = urlsplit(endpoint)
        if parts.scheme not in {"http", "https"} or not parts.hostname:
            raise ValueError("approved endpoint is invalid")
        self._evidence = _Evidence()
        handler = _make_handler(parts.path, model, token, self._evidence)
        self._server = _LoopbackServer(("127.0.0.1", 0), handler)
        self._server.destination = (  # type: ignore[attr-defined]
            parts.scheme,
            parts.hostname,
            parts.port or (443 if parts.scheme == "https" else 80),
        )
    def handle_one(self) -> None:
        self._server.handle_request()

    def drain(self, idle_limit: int = 5) -> None:
        """Serve requests already sent by the child after it exited."""
        for _ in range(idle_limit):
            before = self.evidence()
            self._server.handle_request()
            if self.evidence() == before:
                return

    def close(self) -> None:
        self._server.server_close()

    @property
    def url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    def evidence(self) -> tuple[int, tuple[str, ...], tuple[int, ...], tuple[str, ...]]:
        return self._evidence.snapshot()


def _parse_result(stdout: str) -> dict[str, object] | None:
    for line in reversed(stdout.splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            parsed = json.loads(line)
        except ValueError:
            continue
        if isinstance(parsed, dict) and parsed.get("type") == "result":
            return parsed
    return None


def run_dispatch(
    root: Path,
    prompt: str,
    policy,
    *,
    executable: str,
    timeout: float = DISPATCH_TIMEOUT_SECONDS,
) -> DispatchOutcome:
    """Run one headless Claude dispatch under the prepared policy binding."""
    from .errors import ProjectBrainError

    requested = policy.requested
    if requested.transport not in {"https", "local-http"}:
        return DispatchOutcome(False, "approved transport is invalid")
    token = secrets.token_urlsafe(32)
    try:
        proxy = PinningProxy(requested.endpoint, requested.model, token)
    except ValueError:
        return DispatchOutcome(False, "approved endpoint is invalid")
    scratch = tempfile.mkdtemp(prefix="projectbrain-claude-")
    try:
        os.chmod(scratch, 0o700)
        home = Path(scratch) / "home"
        config = home / ".claude"
        config.mkdir(parents=True)
        temp = Path(scratch) / "tmp"
        temp.mkdir()
        environment = {
            name: value
            for name in _ENV_PASSTHROUGH
            if (value := os.environ.get(name))
        }
        environment.update({
            "HOME": str(home),
            "CLAUDE_CONFIG_DIR": str(config),
            "XDG_CONFIG_HOME": str(home / ".config"),
            "TMPDIR": str(temp),
            "ANTHROPIC_BASE_URL": proxy.url,
            "ANTHROPIC_API_KEY": token,
        })
        argv = [
            executable,
            "--bare",
            "-p",
            prompt,
            "--model",
            requested.model,
            "--allowedTools",
            ALLOWED_TOOLS,
            "--permission-mode",
            "dontAsk",
            "--output-format",
            "json",
        ]
        try:
            policy.revalidate()
            revalidate = getattr(policy, "revalidate_requested", None)
            if revalidate is not None:
                revalidate()
        except ProjectBrainError as exc:
            proxy.close()
            return DispatchOutcome(False, str(exc))
        try:
            process = subprocess.Popen(
                argv,
                cwd=root,
                env=environment,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
        except OSError:
            proxy.close()
            return _outcome(False, "Claude executable could not be started", proxy, None)
        deadline = time.monotonic() + timeout
        selector = selectors.DefaultSelector()
        buffers = {process.stdout.fileno(): bytearray(), process.stderr.fileno(): bytearray()}
        for stream in (process.stdout, process.stderr):
            os.set_blocking(stream.fileno(), False)
            selector.register(stream.fileno(), selectors.EVENT_READ)

        def drain_output(wait: float) -> None:
            for key, _mask in selector.select(timeout=wait):
                try:
                    chunk = os.read(key.fd, 65536)
                except BlockingIOError:
                    continue
                if not chunk:
                    selector.unregister(key.fd)
                else:
                    buffers[key.fd].extend(chunk)

        def stop_child() -> None:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                pass

        try:
            while process.poll() is None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    stop_child()
                    proxy.close()
                    return _outcome(False, "Claude dispatch timed out", proxy, None)
                proxy._server.request_timeout = max(0.05, remaining)
                proxy.handle_one()
                drain_output(0)
            proxy.drain()
            drain_output(0.2)
            code = process.returncode
        except BaseException:
            stop_child()
            proxy.close()
            raise
        finally:
            selector.close()
        proxy.close()
        stdout = bytes(buffers[process.stdout.fileno()]).decode("utf-8", "replace")
        forwarded, refused, statuses, models = proxy.evidence()
        parsed = _parse_result(stdout)
        usage: dict[str, object] = {}
        report = ""
        if parsed is not None:
            raw_result = parsed.get("result")
            if isinstance(raw_result, str):
                report = " ".join(raw_result.split())[:6000]
            raw_usage = parsed.get("usage")
            if isinstance(raw_usage, dict):
                for key in ("input_tokens", "output_tokens"):
                    value = raw_usage.get(key)
                    if isinstance(value, int) and value >= 0:
                        usage[key] = value
        base: dict[str, object] = {
            "exit_code": code,
            "forwarded": forwarded,
            "refused": len(refused),
            "refusal_reasons": tuple(dict.fromkeys(refused)),
            "upstream_statuses": statuses,
            "reported_models": models,
            "usage": usage,
            "report": report,
        }
        if code != 0:
            return DispatchOutcome(False, "Claude exited with a failure", **base)
        if parsed is None or parsed.get("is_error") is True:
            return DispatchOutcome(False, "Claude did not return a clean result", **base)
        if forwarded == 0:
            return DispatchOutcome(
                False, "no approved request reached the bound endpoint", **base
            )
        if any(status < 200 or status > 299 for status in statuses):
            return DispatchOutcome(
                False, "the bound endpoint refused a request", **base
            )
        if not models:
            return DispatchOutcome(
                False, "the bound endpoint did not report a model", **base
            )
        return DispatchOutcome(True, "", **base)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def _outcome(
    ok: bool, reason: str, proxy: PinningProxy, exit_code: int | None
) -> DispatchOutcome:
    forwarded, refused, statuses, models = proxy.evidence()
    return DispatchOutcome(
        ok,
        reason,
        exit_code=exit_code,
        forwarded=forwarded,
        refused=len(refused),
        refusal_reasons=tuple(dict.fromkeys(refused)),
        upstream_statuses=statuses,
        reported_models=models,
    )
